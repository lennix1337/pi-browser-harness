import base64
import gzip
import json
import os
from pathlib import Path
import queue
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
        read_delay_s=0.0,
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
        self.read_delay_s = read_delay_s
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
            if self.read_delay_s > 0:
                time.sleep(self.read_delay_s)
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

    def test_gzip_4mib_chunk_reduces_reads_and_latency_on_10mib_trace(self):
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
        self.assertLess(len(gz), tracing.IO_READ_CHUNK_SIZE)
        gz_chunks = [gz[i : i + tracing.IO_READ_CHUNK_SIZE] for i in range(0, len(gz), tracing.IO_READ_CHUNK_SIZE)]
        for ext in ('.json', '.json.gz'):
            with self.subTest(ext=ext):
                socket = MockTraceSocket(chunks=gz_chunks, stream_compression='gzip', read_delay_s=0.05)
                with tempfile.TemporaryDirectory() as home:
                    out_path = Path(home) / 'traces' / f'bench{ext}'
                    with patch('websockets.sync.client.connect', return_value=socket):
                        recorder = TraceRecorder('ws://127.0.0.1:9222/devtools/browser/1', 'TARGET1')
                        started = time.monotonic()
                        result = recorder.stop(out_path)
                        elapsed = time.monotonic() - started
                    read_calls = sum(1 for m in socket.sent if m['method'] == 'IO.read')
                    self.assertEqual(read_calls, 1)
                    self.assertLess(elapsed, 2.0)
                    self.assertEqual(result['eventCount'], len(payload['traceEvents']))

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


if __name__ == '__main__':
    unittest.main()
