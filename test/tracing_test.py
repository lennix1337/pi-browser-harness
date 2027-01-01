import base64
import gzip
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import tracing
from tracing import (
    TraceRecorder,
    analyze_trace_events,
    analyze_trace_file,
    resolve_trace_path,
    validate_categories,
    validate_max_duration,
)


def sample_trace_payload():
    """Synthetic Chromium trace with navigationStart, TTFB, FCP, LCP, CLS, INP, and long tasks."""
    nav_ts = 1_000_000  # 1.0s
    return {
        'traceEvents': [
            {
                'name': 'thread_name',
                'cat': '__metadata',
                'ph': 'M',
                'pid': 100,
                'tid': 1,
                'args': {'name': 'CrRendererMain'},
            },
            {
                'name': 'thread_name',
                'cat': '__metadata',
                'ph': 'M',
                'pid': 100,
                'tid': 2,
                'args': {'name': 'Compositor'},
            },
            {
                'name': 'TracingStartedInBrowser',
                'cat': 'disabled-by-default-devtools.timeline',
                'ph': 'I',
                'ts': nav_ts - 50_000,
                'pid': 10,
                'tid': 10,
                'args': {
                    'data': {
                        'frames': [
                            {'frame': 'MAIN_FRAME', 'url': 'http://127.0.0.1/page'},
                            {'frame': 'SUB_FRAME', 'parent': 'MAIN_FRAME', 'url': 'http://127.0.0.1/sub'},
                        ]
                    }
                },
            },
            {
                'name': 'navigationStart',
                'cat': 'blink.user_timing',
                'ph': 'R',
                'ts': nav_ts,
                'pid': 100,
                'tid': 1,
                'args': {
                    'frame': 'MAIN_FRAME',
                    'data': {'isLoadingMainFrame': True, 'navigationId': 'nav-1'},
                },
            },
            {
                'name': 'ResourceSendRequest',
                'cat': 'devtools.timeline',
                'ph': 'I',
                'ts': nav_ts + 5_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'requestId': 'req-doc', 'frame': 'MAIN_FRAME', 'url': 'http://127.0.0.1/page'}},
            },
            {
                'name': 'ResourceReceiveResponse',
                'cat': 'devtools.timeline',
                'ph': 'I',
                'ts': nav_ts + 45_000,
                'pid': 100,
                'tid': 1,
                'args': {
                    'data': {
                        'requestId': 'req-doc',
                        'frame': 'MAIN_FRAME',
                        'mimeType': 'text/html',
                        'statusCode': 200,
                        'timing': {'receiveHeadersStart': 38.5, 'receiveHeadersEnd': 40.2},
                    }
                },
            },
            {
                'name': 'firstContentfulPaint',
                'cat': 'loading,rail,devtools.timeline',
                'ph': 'R',
                'ts': nav_ts + 120_000,
                'pid': 100,
                'tid': 1,
                'args': {
                    'frame': 'MAIN_FRAME',
                    'data': {'navigationId': 'nav-1', 'isOutermostMainFrame': True},
                },
            },
            {
                'name': 'largestContentfulPaint::Candidate',
                'cat': 'loading,rail,devtools.timeline',
                'ph': 'R',
                'ts': nav_ts + 180_000,
                'pid': 100,
                'tid': 1,
                'args': {
                    'frame': 'MAIN_FRAME',
                    'data': {'navigationId': 'nav-1', 'candidateIndex': 1, 'isOutermostMainFrame': True},
                },
            },
            {
                'name': 'largestContentfulPaint::Candidate',
                'cat': 'loading,rail,devtools.timeline',
                'ph': 'R',
                'ts': nav_ts + 350_000,
                'pid': 100,
                'tid': 1,
                'args': {
                    'frame': 'MAIN_FRAME',
                    'data': {'navigationId': 'nav-1', 'candidateIndex': 2, 'isOutermostMainFrame': True},
                },
            },
            # Subframe LCP should be ignored
            {
                'name': 'largestContentfulPaint::Candidate',
                'cat': 'loading,rail,devtools.timeline',
                'ph': 'R',
                'ts': nav_ts + 900_000,
                'pid': 100,
                'tid': 1,
                'args': {
                    'frame': 'SUB_FRAME',
                    'data': {'navigationId': 'nav-sub', 'candidateIndex': 1, 'isOutermostMainFrame': False},
                },
            },
            # CLS window 1: 0.05 + 0.07 = 0.12
            {
                'name': 'LayoutShift',
                'cat': 'loading',
                'ph': 'I',
                'ts': nav_ts + 200_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'score': 0.05, 'had_recent_input': False, 'is_main_frame': True}},
            },
            {
                'name': 'LayoutShift',
                'cat': 'loading',
                'ph': 'I',
                'ts': nav_ts + 500_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'score': 0.07, 'had_recent_input': False, 'is_main_frame': True}},
            },
            # Ignored shift: had_recent_input=True
            {
                'name': 'LayoutShift',
                'cat': 'loading',
                'ph': 'I',
                'ts': nav_ts + 600_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'score': 0.5, 'had_recent_input': True, 'is_main_frame': True}},
            },
            # CLS window 2 (> 1s gap): 0.04
            {
                'name': 'LayoutShift',
                'cat': 'loading',
                'ph': 'I',
                'ts': nav_ts + 2_000_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'score': 0.04, 'had_recent_input': False, 'is_main_frame': True}},
            },
            # INP interactions: id=1 (64ms, 40ms -> 64ms), id=2 (128ms)
            {
                'name': 'EventTiming',
                'cat': 'devtools.timeline',
                'ph': 'b',
                'ts': nav_ts + 700_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'interactionId': 1, 'duration': 40}},
            },
            {
                'name': 'EventTiming',
                'cat': 'devtools.timeline',
                'ph': 'b',
                'ts': nav_ts + 705_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'interactionId': 1, 'duration': 64}},
            },
            {
                'name': 'EventTiming',
                'cat': 'devtools.timeline',
                'ph': 'b',
                'ts': nav_ts + 800_000,
                'pid': 100,
                'tid': 1,
                'args': {'data': {'interactionId': 2, 'duration': 128}},
            },
            # Main-thread long tasks: 80ms and 120ms; short task 30ms; compositor task 90ms (ignored)
            {
                'name': 'RunTask',
                'cat': 'devtools.timeline',
                'ph': 'X',
                'ts': nav_ts + 100_000,
                'dur': 80_000,
                'pid': 100,
                'tid': 1,
                'args': {},
            },
            {
                'name': 'RunTask',
                'cat': 'devtools.timeline',
                'ph': 'X',
                'ts': nav_ts + 250_000,
                'dur': 120_000,
                'pid': 100,
                'tid': 1,
                'args': {},
            },
            {
                'name': 'RunTask',
                'cat': 'devtools.timeline',
                'ph': 'X',
                'ts': nav_ts + 400_000,
                'dur': 30_000,
                'pid': 100,
                'tid': 1,
                'args': {},
            },
            {
                'name': 'RunTask',
                'cat': 'devtools.timeline',
                'ph': 'X',
                'ts': nav_ts + 450_000,
                'dur': 90_000,
                'pid': 100,
                'tid': 2,
                'args': {},
            },
        ]
    }


class MockTraceSocket:
    def __init__(
        self,
        chunks=None,
        base64_chunks=False,
        refuse_start=None,
        data_loss=False,
        omit_stream=False,
        stream_compression=None,
    ):
        self.incoming = queue.Queue()
        self.sent = []
        self.closed = False
        self.chunks = list(chunks) if chunks is not None else [json.dumps(sample_trace_payload())]
        self.base64_chunks = base64_chunks
        self.refuse_start = refuse_start
        self.data_loss = data_loss
        self.omit_stream = omit_stream
        self.stream_compression = stream_compression
        self._chunk_idx = 0
        self.io_closed = []

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        method = msg['method']
        if method == 'Target.attachToTarget':
            self.incoming.put(json.dumps({'id': msg['id'], 'result': {'sessionId': 'trace-session'}}))
        elif method == 'Tracing.start':
            if self.refuse_start is not None:
                self.incoming.put(json.dumps({'id': msg['id'], 'error': self.refuse_start}))
            else:
                self.incoming.put(json.dumps({'id': msg['id'], 'result': {}}))
        elif method == 'Tracing.end':
            self.incoming.put(json.dumps({'id': msg['id'], 'result': {}}))
            params = {'dataLossOccurred': self.data_loss}
            if not self.omit_stream:
                params['stream'] = 'stream-42'
            if self.stream_compression is not None:
                params['streamCompression'] = self.stream_compression
            self.incoming.put(json.dumps({
                'method': 'Tracing.tracingComplete',
                'sessionId': 'trace-session',
                'params': params,
            }))
        elif method == 'IO.read':
            if self._chunk_idx < len(self.chunks):
                raw_chunk = self.chunks[self._chunk_idx]
                self._chunk_idx += 1
                eof = self._chunk_idx >= len(self.chunks)
                if isinstance(raw_chunk, bytes):
                    data = base64.b64encode(raw_chunk).decode('ascii')
                    self.incoming.put(json.dumps({'id': msg['id'], 'result': {'data': data, 'base64Encoded': True, 'eof': eof}}))
                elif self.base64_chunks:
                    data = base64.b64encode(raw_chunk.encode('utf-8')).decode('ascii')
                    self.incoming.put(json.dumps({'id': msg['id'], 'result': {'data': data, 'base64Encoded': True, 'eof': eof}}))
                else:
                    self.incoming.put(json.dumps({'id': msg['id'], 'result': {'data': raw_chunk, 'eof': eof}}))
            else:
                self.incoming.put(json.dumps({'id': msg['id'], 'result': {'data': '', 'eof': True}}))
        elif method == 'IO.close':
            self.io_closed.append(msg['params'].get('handle'))
            self.incoming.put(json.dumps({'id': msg['id'], 'result': {}}))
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


class ValidationAndPaths(unittest.TestCase):
    def test_validate_categories_defaults_and_splits_exclusions(self):
        names, cfg = validate_categories(None)
        self.assertIn('-*', names)
        self.assertIn('*', cfg['excludedCategories'])
        self.assertIn('devtools.timeline', cfg['includedCategories'])
        self.assertEqual(cfg['recordMode'], 'recordUntilFull')

        names2, cfg2 = validate_categories('-*, loading, devtools.timeline')
        self.assertEqual(names2, ['-*', 'loading', 'devtools.timeline'])
        self.assertEqual(cfg2['excludedCategories'], ['*'])
        self.assertEqual(cfg2['includedCategories'], ['loading', 'devtools.timeline'])

    def test_validate_categories_rejects_invalid_inputs(self):
        for bad in ([], '', ['-*'], [123], ['a,b'], ['good\nline'], {'a': 1}, ['cat'] * 129):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_categories(bad)

    def test_validate_max_duration_bounds(self):
        self.assertEqual(validate_max_duration(15), 15.0)
        for bad in (True, False, 0, -1, 0.1, 301, float('inf'), '10'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_max_duration(bad)

    def test_resolve_trace_path_defaults_and_guards(self):
        with tempfile.TemporaryDirectory() as home:
            default_path = resolve_trace_path(None, target='TARGET1234567890', home_dir=home)
            self.assertEqual(default_path.parent, (Path(home) / 'traces').resolve())
            self.assertTrue(default_path.name.startswith('TARGET123456-'))
            self.assertTrue(default_path.name.endswith('.json'))

            rel_path = resolve_trace_path('sub/custom.json.gz', target='T1', home_dir=home)
            self.assertEqual(rel_path, (Path(home) / 'traces' / 'sub' / 'custom.json.gz').resolve())

            in_temp = Path(tempfile.gettempdir()) / 'ok-trace.json'
            self.assertEqual(resolve_trace_path(str(in_temp), target='T1', home_dir=home), in_temp.resolve())

            for bad in ('', 'bad.txt', '../escape.json', '/etc/passwd.json', 'bad\nname.json'):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    resolve_trace_path(bad, target='T1', home_dir=home)


class WebVitalsAnalysis(unittest.TestCase):
    def test_extracts_lcp_fcp_ttfb_cls_inp_and_long_tasks(self):
        summary = analyze_trace_events(sample_trace_payload()['traceEvents'])
        self.assertEqual(summary['eventCount'], len(sample_trace_payload()['traceEvents']))
        self.assertGreater(summary['durationMs'], 0)
        vitals = summary['webVitals']
        self.assertEqual(vitals['ttfb_ms'], 38.5)
        self.assertEqual(vitals['fcp_ms'], 120.0)
        self.assertEqual(vitals['lcp_ms'], 350.0)
        self.assertEqual(vitals['cls'], 0.12)
        self.assertEqual(vitals['inp_ms'], 128.0)

        long_tasks = summary['longTasks']
        self.assertEqual(long_tasks['count'], 2)
        self.assertEqual(long_tasks['totalDurationMs'], 200.0)
        self.assertEqual(long_tasks['totalBlockingTimeMs'], 100.0)
        self.assertEqual(long_tasks['maxDurationMs'], 120.0)
        self.assertEqual([t['durationMs'] for t in long_tasks['top']], [120.0, 80.0])

    def test_ttfb_falls_back_to_timestamp_delta_and_empty_inp_is_none(self):
        events = [
            {'name': 'navigationStart', 'ph': 'R', 'ts': 100_000, 'args': {'frame': 'F1', 'data': {'isLoadingMainFrame': True}}},
            {'name': 'ResourceReceiveResponse', 'ph': 'I', 'ts': 162_500, 'args': {'data': {'frame': 'F1', 'mimeType': 'text/html'}}},
        ]
        summary = analyze_trace_events(events)
        self.assertEqual(summary['webVitals']['ttfb_ms'], 62.5)
        self.assertEqual(summary['webVitals']['cls'], 0.0)
        self.assertIsNone(summary['webVitals']['inp_ms'])
        self.assertIsNone(summary['webVitals']['lcp_ms'])
        self.assertIsNone(summary['webVitals']['fcp_ms'])
        self.assertEqual(summary['longTasks']['count'], 0)

    def test_top_long_tasks_is_bounded_to_10(self):
        events = [
            {'name': 'RunTask', 'ph': 'X', 'ts': 100_000 + i * 200_000, 'dur': (60 + i) * 1000, 'pid': 1, 'tid': 1}
            for i in range(15)
        ]
        summary = analyze_trace_events(events)
        self.assertEqual(summary['longTasks']['count'], 15)
        self.assertEqual(len(summary['longTasks']['top']), 10)
        self.assertEqual(summary['longTasks']['top'][0]['durationMs'], 74.0)


class RecorderLifecycle(unittest.TestCase):
    def test_start_stream_multichunk_and_stop_writes_json_and_closes_io(self):
        raw = json.dumps(sample_trace_payload())
        mid = len(raw) // 2
        socket = MockTraceSocket(chunks=[raw[:mid], raw[mid:]])
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'run.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1', max_duration_s=10)
                status = recorder.status()
                self.assertTrue(status['active'])
                self.assertTrue(status['recording'])
                result = recorder.stop(out_path)

            self.assertTrue(out_path.is_file())
            self.assertEqual(result['path'], str(out_path))
            self.assertEqual(result['sizeBytes'], out_path.stat().st_size)
            self.assertEqual(result['webVitals']['lcp_ms'], 350.0)
            self.assertEqual(result['webVitals']['fcp_ms'], 120.0)
            self.assertEqual(result['webVitals']['cls'], 0.12)
            self.assertEqual(result['webVitals']['inp_ms'], 128.0)
            self.assertEqual(result['webVitals']['ttfb_ms'], 38.5)
            self.assertEqual(result['longTasks']['count'], 2)
            self.assertEqual(socket.io_closed, ['stream-42'])
            self.assertTrue(socket.closed)

            methods = [m['method'] for m in socket.sent]
            self.assertEqual(methods[:3], ['Target.attachToTarget', 'Tracing.start', 'Tracing.end'])
            self.assertEqual(methods.count('IO.read'), 2)
            self.assertEqual(methods[-1], 'IO.close')

    def test_base64_chunks_and_gzip_output(self):
        raw = json.dumps(sample_trace_payload())
        socket = MockTraceSocket(chunks=[raw], base64_chunks=True)
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'run.json.gz'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                result = recorder.stop(out_path)
            self.assertTrue(out_path.is_file())
            with gzip.open(out_path, 'rt', encoding='utf-8') as fh:
                parsed = json.load(fh)
            self.assertEqual(len(parsed['traceEvents']), result['eventCount'])
            self.assertEqual(analyze_trace_file(out_path)['webVitals']['lcp_ms'], 350.0)

    def test_start_refused_by_existing_browser_trace_releases_socket(self):
        socket = MockTraceSocket(refuse_start={'code': -32000, 'message': 'Tracing has already been started'})
        with patch('websockets.sync.client.connect', return_value=socket):
            with self.assertRaisesRegex(RuntimeError, 'another browser-wide trace is already running'):
                TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
        self.assertTrue(socket.closed)

    def test_max_bytes_limit_aborts_cleans_partial_file_and_closes_io(self):
        socket = MockTraceSocket(chunks=['x' * 2048])
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'oversize.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1', max_bytes=1024)
                with self.assertRaisesRegex(RuntimeError, 'max_bytes'):
                    recorder.stop(out_path)
            self.assertFalse(out_path.exists())
            self.assertEqual(socket.io_closed, ['stream-42'])
            self.assertTrue(socket.closed)

    def test_start_requests_gzip_and_4mib_io_read_chunk_size(self):
        raw = json.dumps(sample_trace_payload()).encode('utf-8')
        gz = gzip.compress(raw)
        socket = MockTraceSocket(chunks=[gz], stream_compression='gzip')
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'run.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                recorder.stop(out_path)
        start_msg = next(m for m in socket.sent if m['method'] == 'Tracing.start')
        self.assertEqual(start_msg['params']['streamCompression'], 'gzip')
        read_msgs = [m for m in socket.sent if m['method'] == 'IO.read']
        self.assertEqual(len(read_msgs), 1)
        self.assertEqual(read_msgs[0]['params']['size'], 4 * 1024 * 1024)
        self.assertEqual(tracing.IO_READ_CHUNK_SIZE, 4 * 1024 * 1024)

    def test_gzip_stream_passthrough_to_json_gz(self):
        raw = json.dumps(sample_trace_payload()).encode('utf-8')
        gz = gzip.compress(raw)
        mid = len(gz) // 2
        socket = MockTraceSocket(chunks=[gz[:mid], gz[mid:]], stream_compression='gzip')
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'run.json.gz'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                result = recorder.stop(out_path)
            self.assertEqual(out_path.read_bytes(), gz)
            self.assertEqual(result['sizeBytes'], len(gz))
            with gzip.open(out_path, 'rt', encoding='utf-8') as fh:
                parsed = json.load(fh)
            self.assertEqual(len(parsed['traceEvents']), result['eventCount'])
            self.assertEqual(result['webVitals']['lcp_ms'], 350.0)

    def test_gzip_stream_streaming_decompression_to_json(self):
        raw = json.dumps(sample_trace_payload()).encode('utf-8')
        gz = gzip.compress(raw)
        part = max(1, len(gz) // 3)
        chunks = [gz[:part], gz[part : part * 2], gz[part * 2 :]]
        socket = MockTraceSocket(chunks=chunks, stream_compression='gzip')
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'run.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                result = recorder.stop(out_path)
            self.assertEqual(out_path.read_bytes(), raw)
            self.assertEqual(result['sizeBytes'], len(raw))
            self.assertEqual(result['webVitals']['lcp_ms'], 350.0)
            self.assertEqual(result['longTasks']['count'], 2)

    def test_fallback_when_stream_compression_is_none(self):
        raw = json.dumps(sample_trace_payload())
        for ext in ('.json', '.json.gz'):
            with self.subTest(ext=ext):
                socket = MockTraceSocket(chunks=[raw], stream_compression='none')
                with tempfile.TemporaryDirectory() as home:
                    out_path = Path(home) / 'traces' / f'fallback{ext}'
                    with patch('websockets.sync.client.connect', return_value=socket):
                        recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                        result = recorder.stop(out_path)
                    self.assertEqual(result['webVitals']['lcp_ms'], 350.0)
                    if ext == '.json.gz':
                        with gzip.open(out_path, 'rt', encoding='utf-8') as fh:
                            self.assertEqual(json.load(fh)['traceEvents'], sample_trace_payload()['traceEvents'])
                    else:
                        self.assertEqual(out_path.read_text(encoding='utf-8'), raw)

    def test_max_bytes_enforced_during_gzip_streaming_decompression(self):
        gz = gzip.compress(b'a' * 8192)
        self.assertLess(len(gz), 1024)
        for ext in ('.json', '.json.gz'):
            socket = MockTraceSocket(chunks=[gz], stream_compression='gzip')
            with self.subTest(ext=ext), tempfile.TemporaryDirectory() as home:
                out_path = Path(home) / 'traces' / f'oversize-gz{ext}'
                with patch('websockets.sync.client.connect', return_value=socket):
                    recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1', max_bytes=1024)
                    with self.assertRaisesRegex(RuntimeError, 'max_bytes'):
                        recorder.stop(out_path)
                self.assertFalse(out_path.exists())
                self.assertEqual(socket.io_closed, ['stream-42'])
                self.assertTrue(socket.closed)

    def test_max_duration_timer_stops_recording_automatically(self):
        socket = MockTraceSocket()
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'late.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1', max_duration_s=0.5)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not recorder.status()['timedOut']:
                    time.sleep(0.05)
                status = recorder.status()
                self.assertFalse(status['active'])
                self.assertTrue(status['timedOut'])
                self.assertIn('max_duration_s', status['error'])
                with self.assertRaisesRegex(RuntimeError, 'max_duration_s'):
                    recorder.stop(out_path)
                recorder.close()
            self.assertTrue(socket.closed)

    def test_target_detach_marks_error_and_aborts_stop(self):
        socket = MockTraceSocket()
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'detached.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                socket.incoming.put(json.dumps({
                    'method': 'Target.detachedFromTarget',
                    'params': {'sessionId': 'trace-session'},
                }))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and recorder.status()['active']:
                    time.sleep(0.02)
                self.assertFalse(recorder.status()['active'])
                self.assertIn('detached', recorder.status()['error'])
                with self.assertRaisesRegex(RuntimeError, 'detached'):
                    recorder.stop(out_path)

    def test_stop_handles_mid_utf8_split_across_base64_chunks(self):
        payload = sample_trace_payload()
        payload['traceEvents'].append({
            'name': 'ConsoleMessage',
            'cat': 'blink.console',
            'ph': 'I',
            'ts': 1_500_000,
            'pid': 100,
            'tid': 1,
            'args': {'message': 'café 日本語 🚀 trace'},
        })
        expected = analyze_trace_events(payload['traceEvents'])
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        emoji_idx = raw_bytes.index('🚀'.encode('utf-8'))
        cjk_idx = raw_bytes.index('日'.encode('utf-8'))
        chunks = [
            raw_bytes[:cjk_idx + 1],
            raw_bytes[cjk_idx + 1:emoji_idx + 2],
            raw_bytes[emoji_idx + 2:],
        ]
        socket = MockTraceSocket(chunks=chunks, base64_chunks=True)
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'utf8_split.json'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                result = recorder.stop(out_path)
            for key in ('eventCount', 'durationMs', 'webVitals', 'longTasks'):
                self.assertEqual(result[key], expected[key])
            self.assertEqual(out_path.read_bytes(), raw_bytes)

    def test_stop_falls_back_to_analyze_trace_file_when_stream_is_gzip_compressed(self):
        payload = sample_trace_payload()
        expected = analyze_trace_events(payload['traceEvents'])
        gz_bytes = gzip.compress(json.dumps(payload).encode('utf-8'))
        mid = len(gz_bytes) // 2
        socket = MockTraceSocket(
            chunks=[gz_bytes[:mid], gz_bytes[mid:]],
            base64_chunks=True,
            stream_compression='gzip',
        )
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'stream_gz.json.gz'
            with patch('websockets.sync.client.connect', return_value=socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                result = recorder.stop(out_path)
            for key in ('eventCount', 'durationMs', 'webVitals', 'longTasks'):
                self.assertEqual(result[key], expected[key])

    def test_stop_parses_inline_without_calling_analyze_trace_file(self):
        payload = sample_trace_payload()
        payload['traceEvents'].append({
            'name': 'ConsoleMessage',
            'cat': 'blink.console',
            'ph': 'I',
            'ts': 1_500_000,
            'pid': 100,
            'tid': 1,
            'args': {'message': 'café 日本語 🚀 trace'},
        })
        expected = analyze_trace_events(payload['traceEvents'])
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        gz_bytes = gzip.compress(raw_bytes)
        emoji_idx = raw_bytes.index('🚀'.encode('utf-8'))
        cjk_idx = raw_bytes.index('日'.encode('utf-8'))
        uncompressed_chunks = [
            raw_bytes[:cjk_idx + 1],
            raw_bytes[cjk_idx + 1:emoji_idx + 2],
            raw_bytes[emoji_idx + 2:],
        ]
        gz_part = max(1, len(gz_bytes) // 3)
        gzip_chunks = [gz_bytes[:gz_part], gz_bytes[gz_part:gz_part * 2], gz_bytes[gz_part * 2:]]

        cases = [
            ('gzip', '.json', gzip_chunks),
            ('gzip', '.json.gz', gzip_chunks),
            ('none', '.json', uncompressed_chunks),
            ('none', '.json.gz', uncompressed_chunks),
        ]
        for compression, ext, chunks in cases:
            with self.subTest(compression=compression, ext=ext), tempfile.TemporaryDirectory() as home:
                out_path = Path(home) / 'traces' / f'inline-{compression}{ext}'
                socket = MockTraceSocket(chunks=chunks, base64_chunks=True, stream_compression=compression)
                with (
                    patch('websockets.sync.client.connect', return_value=socket),
                    patch.object(tracing, 'analyze_trace_file', side_effect=AssertionError('analyze_trace_file should not be called')),
                ):
                    recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                    result = recorder.stop(out_path)
                for key in ('eventCount', 'durationMs', 'webVitals', 'longTasks'):
                    self.assertEqual(result[key], expected[key])
                self.assertEqual(result['path'], str(out_path))
                self.assertEqual(result['sizeBytes'], out_path.stat().st_size)
                # Offline analyze_trace_file still produces identical metrics on the saved artifact.
                self.assertEqual(analyze_trace_file(out_path), expected)

    def test_inline_parse_10mib_gzip_trace_skips_second_pass(self):
        payload = sample_trace_payload()
        filler = {
            'name': 'FunctionCall',
            'cat': 'devtools.timeline',
            'ph': 'X',
            'ts': 2_000_000,
            'dur': 100,
            'pid': 100,
            'tid': 1,
            'args': {'data': {'functionName': 'renderRow', 'scriptId': '42', 'url': 'https://example.com/app.js'}},
        }
        filler_len = len(json.dumps(filler)) + 2
        payload['traceEvents'].extend([filler] * ((10 * 1024 * 1024) // filler_len))
        raw = json.dumps(payload).encode('utf-8')
        gz = gzip.compress(raw)
        self.assertGreaterEqual(len(raw), 10 * 1024 * 1024)
        gz_chunks = [gz[i : i + tracing.IO_READ_CHUNK_SIZE] for i in range(0, len(gz), tracing.IO_READ_CHUNK_SIZE)]
        for ext in ('.json', '.json.gz'):
            with self.subTest(ext=ext), tempfile.TemporaryDirectory() as home:
                out_path = Path(home) / 'traces' / f'inline_10m{ext}'
                socket = MockTraceSocket(chunks=gz_chunks, stream_compression='gzip')
                with (
                    patch('websockets.sync.client.connect', return_value=socket),
                    patch.object(tracing, 'analyze_trace_file', side_effect=AssertionError('analyze_trace_file should not be called')),
                ):
                    recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                    started = time.monotonic()
                    result = recorder.stop(out_path)
                    elapsed = time.monotonic() - started
                self.assertLess(elapsed, 2.0)
                self.assertEqual(result['eventCount'], len(payload['traceEvents']))
                self.assertEqual(result['webVitals']['lcp_ms'], 350.0)


class StreamingTraceParserTests(unittest.TestCase):
    def _parse_chunks(self, chunks):
        analyzer = tracing._TraceAnalyzer()
        parser = tracing._TraceJsonStreamParser(analyzer.feed_event)
        for chunk in chunks:
            parser.feed(chunk)
        parser.finish()
        return analyzer.finalize()

    def test_chunk_splits_mid_header_mid_object_and_metadata_before_trace_events(self):
        events = sample_trace_payload()['traceEvents']
        expected = analyze_trace_events(events)
        payload = {
            'metadata': {
                'clock-domain': 'LINUX_CLOCK_MONOTONIC',
                'traceEvents': [{'name': 'RunTask', 'ph': 'X', 'ts': 1000, 'dur': 999_999}],
            },
            'displayTimeUnit': 'ms',
            'traceEvents': events,
            'otherData': {'version': 1, 'flags': [True, False, None, 123456]},
        }
        raw = json.dumps(payload, indent=2)

        # Split specifically inside the "traceEvents" header, colon, and array body
        te_pos = raw.index('"traceEvents"', raw.index('displayTimeUnit'))
        targeted_splits = [
            raw[:te_pos + 6],
            raw[te_pos + 6:te_pos + 13],
            raw[te_pos + 13:te_pos + 15],
            raw[te_pos + 15:te_pos + 50],
            raw[te_pos + 50:],
        ]
        self.assertEqual(self._parse_chunks(targeted_splits), expected)

        for step in (1, 3, 7, 19, 128):
            with self.subTest(step=step):
                chunks = [raw[i:i + step] for i in range(0, len(raw), step)]
                self.assertEqual(self._parse_chunks(chunks), expected)

    def test_top_level_array_and_empty_or_non_list_trace_events(self):
        events = sample_trace_payload()['traceEvents']
        expected = analyze_trace_events(events)
        raw_array = json.dumps(events)
        for step in (5, 37, len(raw_array)):
            with self.subTest(step=step):
                chunks = [raw_array[i:i + step] for i in range(0, len(raw_array), step)]
                self.assertEqual(self._parse_chunks(chunks), expected)

        zero_summary = analyze_trace_events([])
        for doc in (
            '[]',
            '{}',
            '{"traceEvents": []}',
            '{"traceEvents": null}',
            '{"traceEvents": {"nested": 1}}',
            '{"metadata": {"k": "v"}}',
            '12345',
            '"scalar"',
        ):
            with self.subTest(doc=doc):
                chunks = [doc[i:i + 2] for i in range(0, len(doc), 2)]
                self.assertEqual(self._parse_chunks(chunks), zero_summary)

    def test_parser_accepts_a_number_split_at_the_decimal_point_or_exponent(self):
        raw = '{"traceEvents": [1.5, -3e+5], "version": 7.25}'
        for cut in range(len(raw) + 1):
            events = []
            parser = tracing._TraceJsonStreamParser(events.append)
            parser.feed(raw[:cut])
            parser.feed(raw[cut:])
            parser.finish()
            self.assertEqual(events, [1.5, -3e5], cut)

    def test_parser_chunk_splits_across_first_object_key_and_empty_object(self):
        cases = [
            ('{"traceEvents": [{"name": "RunTask", "ts": 1000}]}', [{'name': 'RunTask', 'ts': 1000}]),
            ('{  "traceEvents" : [{"ts": 1}]}', [{'ts': 1}]),
            ('{"first\\"key": 1, "traceEvents": [{"ts": 2}]}', [{'ts': 2}]),
            ('{}', []),
            ('{   }', []),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                for cut in range(len(raw) + 1):
                    events = []
                    parser = tracing._TraceJsonStreamParser(events.append)
                    parser.feed(raw[:cut])
                    parser.feed(raw[cut:])
                    parser.finish()
                    self.assertEqual(events, expected, cut)
                events = []
                parser = tracing._TraceJsonStreamParser(events.append)
                for ch in raw:
                    parser.feed(ch)
                parser.finish()
                self.assertEqual(events, expected)

        for chunks in (['{123: 1}'], ['{', '123: 1}'], ['{ ', '123: 1}']):
            with self.subTest(invalid_chunks=chunks):
                parser = tracing._TraceJsonStreamParser(lambda _: None)
                with self.assertRaisesRegex(json.JSONDecodeError, 'Expecting property name enclosed in double quotes'):
                    for chunk in chunks:
                        parser.feed(chunk)
                    parser.finish()

    def test_parser_chunk_splits_across_root_and_object_primitive_boundaries(self):
        root_primitives = ('123.45', '-6.25e+3', '9E-2', '0.125', 'true', 'false', 'null', '"scalar"')
        for raw in root_primitives:
            with self.subTest(root=raw):
                for cut in range(len(raw) + 1):
                    events = []
                    parser = tracing._TraceJsonStreamParser(events.append)
                    parser.feed(raw[:cut])
                    parser.feed(raw[cut:])
                    parser.finish()
                    self.assertEqual(events, [], cut)
                events = []
                parser = tracing._TraceJsonStreamParser(events.append)
                for ch in raw:
                    parser.feed(ch)
                parser.finish()
                self.assertEqual(events, [])

        obj_docs = [
            ('{"a": 12.5, "b": -3e+4, "c": 7E-2, "d": true, "e": null, "traceEvents": [1, 2]}', [1, 2]),
            ('{"traceEvents": 42.5e-1, "after": -0.75E+2}', []),
        ]
        for raw, expected in obj_docs:
            with self.subTest(obj=raw):
                for cut in range(len(raw) + 1):
                    events = []
                    parser = tracing._TraceJsonStreamParser(events.append)
                    parser.feed(raw[:cut])
                    parser.feed(raw[cut:])
                    parser.finish()
                    self.assertEqual(events, expected, cut)
                events = []
                parser = tracing._TraceJsonStreamParser(events.append)
                for ch in raw:
                    parser.feed(ch)
                parser.finish()
                self.assertEqual(events, expected)

        parser = tracing._TraceJsonStreamParser(lambda _: None)
        with self.assertRaisesRegex(json.JSONDecodeError, 'Extra data'):
            parser.feed('123.')
            parser.feed('45 extra')
            parser.finish()

    def test_prefilter_detected_sep_learning_for_skipped_decoded_and_non_object_elements(self):
        # Learned after a skipped object followed by '{' within 8 bytes.
        analyzer = tracing._TraceAnalyzer()
        parser = tracing._TraceJsonStreamParser(
            analyzer.feed_event,
            relevant_names=tracing._RELEVANT_EVENT_NAMES,
            on_skipped_event=analyzer.feed_skipped_event,
        )
        parser.feed('{"traceEvents":[{"name":"Other","ts":1000},{"name":"Other2","ts":2000}]}')
        parser.finish()
        self.assertEqual(parser._detected_sep, '},{')

        # Learned after a decoded relevant object followed by '{' within 8 bytes.
        analyzer = tracing._TraceAnalyzer()
        parser = tracing._TraceJsonStreamParser(
            analyzer.feed_event,
            relevant_names=tracing._RELEVANT_EVENT_NAMES,
            on_skipped_event=analyzer.feed_skipped_event,
        )
        parser.feed('{"traceEvents":[{"name":"RunTask","ts":1000}, {"name":"Other","ts":2000}]}')
        parser.finish()
        self.assertEqual(parser._detected_sep, '}, {')

        # Not learned when the preceding element is not an object or separator exceeds 8 bytes.
        analyzer = tracing._TraceAnalyzer()
        parser = tracing._TraceJsonStreamParser(
            analyzer.feed_event,
            relevant_names=tracing._RELEVANT_EVENT_NAMES,
            on_skipped_event=analyzer.feed_skipped_event,
        )
        parser.feed('{"traceEvents":[1,{"name":"Other","ts":1000},         {"name":"Other2","ts":2000}]}')
        parser.finish()
        self.assertIsNone(parser._detected_sep)

    def test_analyze_trace_events_accepts_generator(self):
        events = sample_trace_payload()['traceEvents']
        self.assertEqual(analyze_trace_events(ev for ev in events), analyze_trace_events(events))

    def test_analyze_trace_file_mid_utf8_chunk_boundary_oversized_event_and_gzip_roundtrip(self):
        events = list(sample_trace_payload()['traceEvents'])
        # Place a multi-byte UTF-8 sequence across the 256 KiB IO_READ_CHUNK_SIZE boundary
        # and include a single event larger than 256 KiB.
        padding_len = tracing.IO_READ_CHUNK_SIZE - 50
        events.append({
            'name': 'BigEvent',
            'cat': 'devtools.timeline',
            'ph': 'I',
            'ts': 1_500_000,
            'pid': 100,
            'tid': 1,
            'args': {'blob': ('a' * padding_len) + ('🚀日本語é' * 20) + ('b' * 30_000)},
        })
        expected = analyze_trace_events(events)
        raw_bytes = json.dumps({'metadata': {'m': 1}, 'traceEvents': events}, ensure_ascii=False).encode('utf-8')
        self.assertGreater(len(raw_bytes), tracing.IO_READ_CHUNK_SIZE)

        with tempfile.TemporaryDirectory() as home:
            json_path = Path(home) / 'utf8_big.json'
            gz_path = Path(home) / 'utf8_big.json.gz'
            json_path.write_bytes(raw_bytes)
            with gzip.open(gz_path, 'wb') as fh:
                fh.write(raw_bytes)

            self.assertEqual(analyze_trace_file(json_path), expected)
            self.assertEqual(analyze_trace_file(gz_path), expected)

    def test_analyze_trace_file_raises_on_truncated_or_malformed_json(self):
        bad_docs = [
            '',
            '   ',
            '{',
            '{"traceEvents": [',
            '{"traceEvents": [{"name": "RunTask"',
            '{"traceEvents" []}',
            '{"traceEvents": [1,]}',
            '[] trailing',
            '{"traceEvents": []} extra',
            'not-json',
        ]
        with tempfile.TemporaryDirectory() as home:
            for idx, doc in enumerate(bad_docs):
                with self.subTest(doc=doc):
                    path = Path(home) / f'bad_{idx}.json'
                    path.write_text(doc, encoding='utf-8')
                    with self.assertRaises(json.JSONDecodeError):
                        analyze_trace_file(path)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux /proc/self/status VmHWM memory bound check')
    def test_analyze_trace_file_peak_rss_stays_bounded_on_large_trace(self):
        base_events = sample_trace_payload()['traceEvents']
        filler = json.dumps({
            'name': 'FunctionCall',
            'cat': 'devtools.timeline,disabled-by-default-devtools.timeline.stack',
            'ph': 'X',
            'ts': 1_500_000,
            'dur': 120,
            'pid': 100,
            'tid': 1,
            'args': {'data': {'functionName': 'render', 'url': 'https://example.com/app.js', 'lineNumber': 42}},
        })
        target_bytes = 15 * 1024 * 1024
        with tempfile.TemporaryDirectory() as home:
            trace_path = Path(home) / 'large_15m.json'
            written = 0
            with open(trace_path, 'w', encoding='utf-8') as fh:
                fh.write('{"traceEvents":[')
                for idx, ev in enumerate(base_events):
                    if idx > 0:
                        fh.write(',')
                    s = json.dumps(ev)
                    fh.write(s)
                    written += len(s) + 1
                while written < target_bytes:
                    fh.write(',')
                    fh.write(filler)
                    written += len(filler) + 1
                fh.write(']}')

            python_dir = str(Path(__file__).resolve().parents[1] / 'python')
            probe = (
                'import json, sys\n'
                f'sys.path.insert(0, {python_dir!r})\n'
                'import tracing\n'
                f'res = tracing.analyze_trace_file({str(trace_path)!r})\n'
                'vmhwm_kb = None\n'
                'with open("/proc/self/status", encoding="utf-8") as status_fh:\n'
                '    for line in status_fh:\n'
                '        if line.startswith("VmHWM:"):\n'
                '            vmhwm_kb = int(line.split()[1])\n'
                '            break\n'
                'rss_mb = (vmhwm_kb / 1024.0) if vmhwm_kb is not None else None\n'
                'print(json.dumps({"rss_mb": rss_mb, "lcp_ms": res["webVitals"]["lcp_ms"], "eventCount": res["eventCount"]}))\n'
            )
            out = subprocess.check_output([sys.executable, '-c', probe], text=True)
            stats = json.loads(out.strip())
            self.assertEqual(stats['lcp_ms'], 350.0)
            self.assertGreater(stats['eventCount'], 40_000)
            self.assertIsNotNone(stats['rss_mb'])
            self.assertLess(stats['rss_mb'], 45.0)

    def _parse_chunks_prefiltered(self, chunks):
        analyzer = tracing._TraceAnalyzer()
        parser = tracing._TraceJsonStreamParser(
            analyzer.feed_event,
            relevant_names=tracing._RELEVANT_EVENT_NAMES,
            on_skipped_event=analyzer.feed_skipped_event,
        )
        for chunk in chunks:
            parser.feed(chunk)
        parser.finish()
        return analyzer.finalize()

    def test_prefilter_escaped_quotes_backslashes_and_braces_in_strings(self):
        events = list(sample_trace_payload()['traceEvents'])
        events.extend([
            {
                'name': 'CustomEvent',
                'ph': 'X',
                'ts': 1_250_000,
                'dur': 400,
                'args': {
                    'msg': 'escaped \\"quote\\" and {braces} and },{"fake":1} and trailing slash \\\\',
                    'nested': {'text': 'still } inside "string" {'},
                },
            },
            {
                'name': 'AnotherSkipped',
                'ph': 'I',
                'ts': 2_500_000,
                'args': {'pattern': '}}}]}}}', 'quote': '\\"ts\\": 999999999'},
            },
        ])
        expected = analyze_trace_events(events)
        raw = json.dumps({'traceEvents': events})

        decoded = []
        skipped = []
        analyzer = tracing._TraceAnalyzer()

        def on_event(ev):
            decoded.append(ev)
            analyzer.feed_event(ev)

        def on_skipped(ts=None, dur=None):
            skipped.append((ts, dur))
            analyzer.feed_skipped_event(ts, dur)

        parser = tracing._TraceJsonStreamParser(
            on_event,
            relevant_names=tracing._RELEVANT_EVENT_NAMES,
            on_skipped_event=on_skipped,
        )
        parser.feed(raw)
        parser.finish()
        self.assertEqual(analyzer.finalize(), expected)
        self.assertEqual(len(skipped), 2)
        self.assertEqual(skipped[0], (1_250_000, 400))
        self.assertEqual(skipped[1], (2_500_000, None))
        self.assertEqual(len(decoded), len(events) - 2)

    def test_prefilter_unicode_escaped_relevant_names_and_keys(self):
        raw = (
            '{"traceEvents":['
            '{"name":"thread_name","ph":"M","pid":1,"tid":1,"args":{"name":"CrRendererMain"}},'
            '{"name":"\\u0052unTask","ph":"X","ts":1000000,"dur":85000,"pid":1,"tid":1,"args":{}},'
            '{"name":"\\u004cayoutShift","ph":"I","ts":1200000,"pid":1,"tid":1,'
            '"args":{"data":{"score":0.25,"had_recent_input":false,"is_main_frame":true}}},'
            '{"name":"Other","ph":"X","\\u0074s":1500000,"\\u0064ur":25000}'
            ']}'
        )
        expected = analyze_trace_events(json.loads(raw)['traceEvents'])
        summary = self._parse_chunks_prefiltered([raw])
        self.assertEqual(summary, expected)
        self.assertEqual(summary['longTasks']['count'], 1)
        self.assertEqual(summary['longTasks']['maxDurationMs'], 85.0)
        self.assertEqual(summary['webVitals']['cls'], 0.25)
        self.assertEqual(summary['durationMs'], 525.0)

    def test_prefilter_relevant_name_inside_nested_args(self):
        events = list(sample_trace_payload()['traceEvents'])
        events.append({
            'name': 'HarmlessEvent',
            'ph': 'X',
            'ts': 1_600_000,
            'dur': 100_000,
            'pid': 100,
            'tid': 1,
            'args': {'name': 'RunTask', 'data': {'score': 0.9, 'label': 'LayoutShift'}},
        })
        expected = analyze_trace_events(events)
        raw = json.dumps({'traceEvents': events})
        summary = self._parse_chunks_prefiltered([raw])
        self.assertEqual(summary, expected)
        self.assertEqual(summary['longTasks']['count'], 2)
        self.assertEqual(summary['webVitals']['cls'], 0.12)

    def test_prefilter_duplicate_nested_and_non_numeric_ts_dur(self):
        raw = (
            '{"traceEvents":['
            '{"name":"Base","ts":1000000,"dur":1000},'
            '{"name":"DupKeys","ts":1000500,"ts":1100000,"dur":500,"dur":20000},'
            '{"name":"NestedOnly","args":{"ts":99999999,"dur":88888888}},'
            '{"name":"NestedAndTop","ts":1050000,"dur":5000,"args":{"ts":1,"dur":99999999}},'
            '{"name":"FloatSci","ts":1020000.5,"dur":1.5e4},'
            '{"name":"ZeroNeg","ts":0,"dur":5000000},'
            '{"name":"NegTs","ts":-100,"dur":5000000},'
            '{"name":"NullBoolStr","ts":null,"dur":true},'
            '{"name":"BoolDur","ts":1150000,"dur":true},'
            '{"name":"StrTs","ts":"1200000","dur":"500"}'
            ']}'
        )
        expected = analyze_trace_events(json.loads(raw)['traceEvents'])
        summary = self._parse_chunks_prefiltered([raw])
        self.assertEqual(summary, expected)
        self.assertEqual(summary['eventCount'], 10)
        # Max ts must come from BoolDur (1150000 + True = 1150001) or DupKeys (1120000), never from NestedOnly (99999999)
        self.assertLess(summary['durationMs'], 1000.0)

    def test_prefilter_chunk_splits_at_every_byte_offset(self):
        raw = (
            '{"traceEvents":['
            '{"name":"thread_name","ph":"M","pid":1,"tid":1,"args":{"name":"CrRendererMain"}},'
            '{"name":"Skipped1","ts":1000000,"dur":500,"args":{"s":"a \\" { } b"}},'
            '{"name":"\\u0052unTask","ph":"X","ts":1100000,"dur":60000,"pid":1,"tid":1},'
            '{"name":"Skipped2","args":{"ts":99999999,"name":"RunTask"},"ts":1200000,"dur":250}'
            ']}'
        )
        expected = analyze_trace_events(json.loads(raw)['traceEvents'])
        for cut in range(len(raw) + 1):
            with self.subTest(cut=cut):
                self.assertEqual(self._parse_chunks_prefiltered([raw[:cut], raw[cut:]]), expected)

    def test_prefilter_malformed_skipped_objects_raise_json_decode_error(self):
        bad_docs = [
            '{"traceEvents":[{"name":"Other","ts":100',
            '{"traceEvents":[{"name":"Other","s":"unterminated}]}',
            '{"traceEvents":[{"name":"Other","s":"raw\nnewline","ts":100}]}',
            '{"traceEvents":[{"name":"Other","args":[1,2}}]}',
            '{"traceEvents":[{"name":"Other","ts": }]}',
            '{"traceEvents":[{"name":"Other","ts":100,"dur":nope}]}',
            '{"traceEvents":[{"name":"Other","ts":1.2.3}]}',
            '{"traceEvents":[{"name":"Other","ts":100,}]}',
        ]
        for doc in bad_docs:
            with self.subTest(doc=doc):
                with self.assertRaises(json.JSONDecodeError):
                    self._parse_chunks_prefiltered([doc])

    def test_prefilter_large_batch_fast_path_parity_compact_and_spaced(self):
        base = list(sample_trace_payload()['traceEvents'])
        for i in range(400):
            if i % 50 == 0:
                base.append({
                    'name': 'RunTask',
                    'ph': 'X',
                    'ts': 999_900 + i * 500,
                    'dur': 55_000,
                    'pid': 100,
                    'tid': 1,
                    'args': {},
                })
            else:
                base.append({
                    'name': 'FunctionCall',
                    'cat': 'devtools.timeline',
                    'ph': 'X',
                    'ts': 999_900 + i * 500,
                    'dur': 120 + (i % 40),
                    'pid': 100,
                    'tid': 1,
                    'args': {'data': {'functionName': 'renderRow', 'lineNumber': i}},
                })
        expected = analyze_trace_events(base)
        for compact in (True, False):
            with self.subTest(compact=compact):
                raw = json.dumps(
                    {'traceEvents': base},
                    separators=(',', ':') if compact else None,
                )
                self.assertGreater(len(raw), 10_000)
                mid = len(raw) // 2
                self.assertEqual(self._parse_chunks_prefiltered([raw[:mid], raw[mid:]]), expected)

    def test_multichunk_io_read_pipelining(self):
        payload = sample_trace_payload()
        expected = analyze_trace_events(payload['traceEvents'])
        raw = json.dumps(payload)
        third = max(1, len(raw) // 3)
        chunks = [raw[:third], raw[third : third * 2], raw[third * 2 :]]
        socket = MockTraceSocket(chunks=chunks)
        io_reads_during_feed = []

        orig_feed = tracing._TraceJsonStreamParser.feed

        def spy_feed(parser_self, text):
            io_reads_during_feed.append(sum(1 for m in socket.sent if m['method'] == 'IO.read'))
            return orig_feed(parser_self, text)

        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'pipelined.json'
            with (
                patch('websockets.sync.client.connect', return_value=socket),
                patch.object(tracing._TraceJsonStreamParser, 'feed', spy_feed),
            ):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                result = recorder.stop(out_path)

            for key in ('eventCount', 'durationMs', 'webVitals', 'longTasks'):
                self.assertEqual(result[key], expected[key])
            # When chunk 1 is fed to the parser, IO.read #2 must already have been sent.
            self.assertGreaterEqual(len(io_reads_during_feed), 3)
            self.assertEqual(io_reads_during_feed[0], 2)
            self.assertEqual(io_reads_during_feed[1], 3)
            self.assertEqual(io_reads_during_feed[2], 3)
            methods = [m['method'] for m in socket.sent]
            self.assertEqual(methods.count('IO.read'), 3)
            self.assertEqual(methods[-1], 'IO.close')
            self.assertEqual(socket.io_closed, ['stream-42'])
            self.assertTrue(socket.closed)

        # Also verify max_bytes error on chunk 1 while chunk 2 IO.read is in flight cleans up cleanly.
        oversize_socket = MockTraceSocket(chunks=['x' * 2048, 'y' * 2048])
        with tempfile.TemporaryDirectory() as home:
            out_path = Path(home) / 'traces' / 'pipelined_oversize.json'
            with patch('websockets.sync.client.connect', return_value=oversize_socket):
                recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1', max_bytes=1024)
                with self.assertRaisesRegex(RuntimeError, 'max_bytes'):
                    recorder.stop(out_path)
            self.assertFalse(out_path.exists())
            self.assertEqual(oversize_socket.io_closed, ['stream-42'])
            self.assertTrue(oversize_socket.closed)


if __name__ == '__main__':
    unittest.main()
