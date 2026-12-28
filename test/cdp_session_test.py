import json
from pathlib import Path
import queue
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from cdp_session import DedicatedCDPSession, _cdp_error, cdp_error_info, is_valid_text
from interception import Interceptor
from tracing import TraceRecorder


class _StubSocket:
    def __init__(self, attach_session='s1', close_error=None):
        self.incoming = queue.Queue()
        self.sent = []
        self.closed = False
        self.attach_session = attach_session
        self.close_error = close_error

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        method = msg['method']
        if method == 'Target.attachToTarget':
            self.incoming.put(json.dumps({'id': msg['id'], 'result': {'sessionId': self.attach_session}}))
        else:
            self.incoming.put(json.dumps({'id': msg['id'], 'result': {}}))

    def __iter__(self):
        while True:
            item = self.incoming.get()
            if item is None:
                return
            yield item

    def close(self):
        self.closed = True
        self.incoming.put(None)
        if self.close_error is not None:
            raise self.close_error


class SharedHelpersTests(unittest.TestCase):
    def test_is_valid_text_bounds_and_control_chars(self):
        self.assertTrue(is_valid_text('hello'))
        self.assertFalse(is_valid_text(''))
        self.assertTrue(is_valid_text('', empty=True))
        self.assertFalse(is_valid_text('a' * 11, maximum=10))
        self.assertTrue(is_valid_text('a' * 10, maximum=10))
        for bad in ('a\nb', 'a\rb', 'a\0b', None, 123):
            self.assertFalse(is_valid_text(bad))

    def test_cdp_error_info_and_cdp_error(self):
        self.assertEqual(cdp_error_info({'code': -32000, 'message': 'boom'}), (-32000, 'boom'))
        self.assertEqual(cdp_error_info({'code': True, 'message': 42}), (None, ''))
        self.assertEqual(cdp_error_info('not-a-dict'), (None, ''))
        err = _cdp_error('outer message', 'safe reason')
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(str(err), 'outer message')
        self.assertEqual(err._safe_reason, 'safe reason')


class DedicatedCDPSessionTests(unittest.TestCase):
    def test_interceptor_and_trace_recorder_inherit_shared_transport_and_preserve_limits(self):
        self.assertTrue(issubclass(Interceptor, DedicatedCDPSession))
        self.assertTrue(issubclass(TraceRecorder, DedicatedCDPSession))

        intercept_sock = _StubSocket(attach_session='s-int')
        with patch('websockets.sync.client.connect', return_value=intercept_sock) as connect_mock:
            editor = Interceptor(
                'ws://127.0.0.1:9222/devtools/browser/1',
                'T1',
                [{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}],
            )
            try:
                self.assertEqual(connect_mock.call_args.kwargs['max_size'], 8 * 1024 * 1024)
                with editor.lock:
                    for i in range(256):
                        editor.pending[i + 1000] = ('Test.method', None)
                with self.assertRaisesRegex(RuntimeError, 'Interception backlog exceeded'):
                    editor.send('Test.overflow', {})
                with editor.lock:
                    editor.pending.clear()
            finally:
                editor.close()

        trace_sock = _StubSocket(attach_session='s-trace')
        with patch('websockets.sync.client.connect', return_value=trace_sock) as connect_mock:
            recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'T1')
            try:
                self.assertEqual(connect_mock.call_args.kwargs['max_size'], 16 * 1024 * 1024)
                with recorder.lock:
                    for i in range(64):
                        recorder.pending[i + 1000] = ('Test.method', None)
                with self.assertRaisesRegex(RuntimeError, 'Trace recorder backlog exceeded'):
                    recorder.send('Test.overflow', {})
                with recorder.lock:
                    recorder.pending.clear()
            finally:
                recorder.close()

    def test_interceptor_close_suppresses_ws_close_errors_and_skips_self_thread_join(self):
        sock = _StubSocket(close_error=OSError('socket already broken'))
        with patch('websockets.sync.client.connect', return_value=sock):
            editor = Interceptor(
                'ws://127.0.0.1:9222/devtools/browser/1',
                'T1',
                [{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}],
            )
        editor.close()
        self.assertTrue(sock.closed)
        self.assertFalse(editor.thread.is_alive())

        # Verify self-thread join guard does not raise RuntimeError when close() runs on self.thread.
        called_on_self = []

        class _SelfClosingInterceptor(Interceptor):
            def _on_event(self, message):
                if message.get('method') == 'Custom.closeSelf':
                    self.close(deadline=time.monotonic())
                    called_on_self.append(True)
                    return
                super()._on_event(message)

        sock2 = _StubSocket()
        with patch('websockets.sync.client.connect', return_value=sock2):
            editor2 = _SelfClosingInterceptor(
                'ws://127.0.0.1:9222/devtools/browser/1',
                'T1',
                [{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}],
            )
        sock2.incoming.put(json.dumps({'method': 'Custom.closeSelf', 'sessionId': 's1', 'params': {}}))
        editor2.thread.join(2)
        self.assertFalse(editor2.thread.is_alive())
        self.assertEqual(called_on_self, [True])
        self.assertTrue(sock2.closed)

    def test_inspector_detached_releases_both_subclasses(self):
        sock1 = _StubSocket(attach_session='s-int')
        with patch('websockets.sync.client.connect', return_value=sock1):
            editor = Interceptor(
                'ws://127.0.0.1:9222/devtools/browser/1',
                'T1',
                [{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}],
            )
        sock1.incoming.put(json.dumps({'method': 'Inspector.detached', 'sessionId': 's-int', 'params': {}}))
        editor.thread.join(2)
        self.assertFalse(editor.status()['active'])
        self.assertIn('detached', editor.status()['error'])

        sock2 = _StubSocket(attach_session='s-trace')
        with patch('websockets.sync.client.connect', return_value=sock2):
            recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'T1')
        sock2.incoming.put(json.dumps({'method': 'Inspector.detached', 'sessionId': 's-trace', 'params': {}}))
        recorder.thread.join(2)
        self.assertFalse(recorder.status()['active'])
        self.assertIn('detached', recorder.status()['error'])


if __name__ == '__main__':
    unittest.main()
