import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from memory import (
    DEFAULT_MAX_SNAPSHOT_BYTES,
    HeapSnapshotCapture,
    collect_memory_metrics,
    resolve_heap_snapshot_path,
    take_heap_snapshot,
    validate_collect_gc,
    validate_max_bytes,
)


class _StubSocket:
    def __init__(
        self,
        *,
        attach_session="s-heap",
        chunks=None,
        detach_after_chunks=None,
        detach_method="Target.detachedFromTarget",
        transport_error_after_chunks=None,
        cdp_error_on=None,
        hang_on=None,
        close_error=None,
    ):
        self.incoming = queue.Queue()
        self.sent = []
        self.closed = False
        self.attach_session = attach_session
        self.chunks = list(chunks) if chunks is not None else ['{"snapshot":{"meta":{}},', '"nodes":[],"edges":[]}']
        self.detach_after_chunks = detach_after_chunks
        self.detach_method = detach_method
        self.transport_error_after_chunks = transport_error_after_chunks
        self.cdp_error_on = cdp_error_on or {}
        self.hang_on = hang_on
        self.close_error = close_error

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        method = msg["method"]
        if method in self.cdp_error_on:
            self.incoming.put(json.dumps({"id": msg["id"], "error": self.cdp_error_on[method]}))
            return
        if method == self.hang_on:
            return
        if method == "Target.attachToTarget":
            self.incoming.put(json.dumps({"id": msg["id"], "result": {"sessionId": self.attach_session}}))
            return
        if method == "HeapProfiler.takeHeapSnapshot":
            for index, chunk in enumerate(self.chunks, start=1):
                self.incoming.put(
                    json.dumps(
                        {
                            "method": "HeapProfiler.addHeapSnapshotChunk",
                            "sessionId": self.attach_session,
                            "params": {"chunk": chunk},
                        }
                    )
                )
                if self.detach_after_chunks == index:
                    if self.detach_method == "Inspector.detached":
                        self.incoming.put(
                            json.dumps(
                                {
                                    "method": "Inspector.detached",
                                    "sessionId": self.attach_session,
                                    "params": {"reason": "target_closed"},
                                }
                            )
                        )
                    else:
                        self.incoming.put(
                            json.dumps(
                                {
                                    "method": "Target.detachedFromTarget",
                                    "params": {"sessionId": self.attach_session},
                                }
                            )
                        )
                    return
                if self.transport_error_after_chunks == index:
                    self.incoming.put(RuntimeError("simulated socket disconnect"))
                    return
            self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))
            return
        self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))

    def __iter__(self):
        while True:
            item = self.incoming.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    def close(self):
        self.closed = True
        self.incoming.put(None)
        if self.close_error is not None:
            raise self.close_error


class PathAndValidationTests(unittest.TestCase):
    def test_resolve_heap_snapshot_path_default_relative_and_temp(self):
        with tempfile.TemporaryDirectory() as home:
            default_path = resolve_heap_snapshot_path(None, target="TAB1234567890", home_dir=home)
            expected_dir = (Path(home) / "heap-snapshots").resolve()
            self.assertEqual(default_path.parent, expected_dir)
            self.assertTrue(default_path.name.startswith("TAB123456789-"))
            self.assertTrue(default_path.name.endswith(".heapsnapshot"))

            rel_path = resolve_heap_snapshot_path("leak-before.heapsnapshot", home_dir=home)
            self.assertEqual(rel_path, expected_dir / "leak-before.heapsnapshot")

            tmp_target = Path(tempfile.gettempdir()) / "custom-capture.heapsnapshot"
            self.assertEqual(resolve_heap_snapshot_path(str(tmp_target), home_dir=home), tmp_target.resolve())

    def test_resolve_heap_snapshot_path_rejects_bad_extension_and_escape(self):
        with tempfile.TemporaryDirectory() as home:
            with self.assertRaisesRegex(ValueError, r"\.heapsnapshot"):
                resolve_heap_snapshot_path("capture.json", home_dir=home)
            with self.assertRaisesRegex(ValueError, r"cannot escape"):
                resolve_heap_snapshot_path("../escape.heapsnapshot", home_dir=home)
            outside = Path(__file__).resolve().parent / "outside.heapsnapshot"
            with self.assertRaisesRegex(ValueError, r"must stay within"):
                resolve_heap_snapshot_path(str(outside), home_dir=home)

    def test_validate_parameters(self):
        self.assertEqual(validate_max_bytes(DEFAULT_MAX_SNAPSHOT_BYTES), DEFAULT_MAX_SNAPSHOT_BYTES)
        self.assertEqual(validate_max_bytes(1024), 1024)
        for bad in (True, False, 1023, 0, -5, 1024.5, "1024", None):
            with self.assertRaises(ValueError):
                validate_max_bytes(bad)

        self.assertIs(validate_collect_gc(True, "heap_snapshot"), True)
        self.assertIs(validate_collect_gc(False, "heap_snapshot"), False)
        for bad in (1, 0, "true", None):
            with self.assertRaises(ValueError):
                validate_collect_gc(bad, "heap_snapshot")


class HeapSnapshotStreamingTests(unittest.TestCase):
    def test_streams_chunks_to_disk_and_returns_metadata(self):
        chunks = [
            '{"snapshot":{"meta":{"node_fields":["type"]},"node_count":1},',
            '"nodes":[0],',
            '"edges":[],',
            '"strings":["root"]}',
        ]
        sock = _StubSocket(chunks=chunks)
        with tempfile.TemporaryDirectory() as home:
            out = resolve_heap_snapshot_path("stream.heapsnapshot", home_dir=home)
            with patch("websockets.sync.client.connect", return_value=sock) as connect_mock:
                result = take_heap_snapshot(
                    "ws://127.0.0.1:9222/devtools/browser/1",
                    "T1",
                    out,
                    collect_gc=False,
                )

            self.assertEqual(connect_mock.call_args.kwargs["max_size"], 16 * 1024 * 1024)
            self.assertTrue(sock.closed)
            self.assertTrue(out.is_file())
            parsed = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(parsed["strings"], ["root"])

            expected_bytes = sum(len(c.encode("utf-8")) for c in chunks)
            self.assertEqual(result["path"], str(out))
            self.assertEqual(result["sizeBytes"], expected_bytes)
            self.assertEqual(result["chunkCount"], len(chunks))
            self.assertIsInstance(result["durationMs"], float)
            self.assertGreaterEqual(result["durationMs"], 0.0)
            self.assertIs(result["gcCollected"], False)

            methods = [m["method"] for m in sock.sent]
            self.assertEqual(
                methods,
                ["Target.attachToTarget", "HeapProfiler.enable", "HeapProfiler.takeHeapSnapshot"],
            )
            self.assertEqual(sock.sent[0]["params"], {"targetId": "T1", "flatten": True})
            self.assertEqual(sock.sent[2]["sessionId"], "s-heap")

    def test_collect_gc_runs_before_take_heap_snapshot(self):
        sock = _StubSocket(chunks=['{"snapshot":{}}'])
        with tempfile.TemporaryDirectory() as home:
            out = resolve_heap_snapshot_path("gc.heapsnapshot", home_dir=home)
            with patch("websockets.sync.client.connect", return_value=sock):
                result = take_heap_snapshot(
                    "ws://127.0.0.1:9222/devtools/browser/1",
                    "T1",
                    out,
                    collect_gc=True,
                )
            self.assertIs(result["gcCollected"], True)
            methods = [m["method"] for m in sock.sent]
            self.assertEqual(
                methods,
                [
                    "Target.attachToTarget",
                    "HeapProfiler.enable",
                    "HeapProfiler.collectGarbage",
                    "HeapProfiler.takeHeapSnapshot",
                ],
            )
            self.assertLess(
                methods.index("HeapProfiler.collectGarbage"),
                methods.index("HeapProfiler.takeHeapSnapshot"),
            )

    def test_max_bytes_overflow_removes_partial_file_and_closes_socket(self):
        sock = _StubSocket(chunks=["a" * 600, "b" * 600])
        with tempfile.TemporaryDirectory() as home:
            out = resolve_heap_snapshot_path("overflow.heapsnapshot", home_dir=home)
            with patch("websockets.sync.client.connect", return_value=sock):
                with self.assertRaisesRegex(RuntimeError, r"max_bytes limit \(1024 bytes\)"):
                    take_heap_snapshot(
                        "ws://127.0.0.1:9222/devtools/browser/1",
                        "T1",
                        out,
                        max_bytes=1024,
                    )
            self.assertFalse(out.exists())
            self.assertTrue(sock.closed)

    def test_target_detach_removes_partial_file_and_closes_socket(self):
        for method in ("Target.detachedFromTarget", "Inspector.detached"):
            with self.subTest(detach_method=method):
                sock = _StubSocket(
                    chunks=['{"partial":', "true}"],
                    detach_after_chunks=1,
                    detach_method=method,
                )
                with tempfile.TemporaryDirectory() as home:
                    out = resolve_heap_snapshot_path("detached.heapsnapshot", home_dir=home)
                    with patch("websockets.sync.client.connect", return_value=sock):
                        with self.assertRaisesRegex(RuntimeError, r"detached"):
                            take_heap_snapshot("ws://127.0.0.1:9222/devtools/browser/1", "T1", out)
                    self.assertFalse(out.exists())
                    self.assertTrue(sock.closed)

    def test_transport_error_removes_partial_file_and_closes_socket(self):
        sock = _StubSocket(
            chunks=['{"partial":', "true}"],
            transport_error_after_chunks=1,
        )
        with tempfile.TemporaryDirectory() as home:
            out = resolve_heap_snapshot_path("transport.heapsnapshot", home_dir=home)
            with patch("websockets.sync.client.connect", return_value=sock):
                with self.assertRaisesRegex(RuntimeError, r"transport lost"):
                    take_heap_snapshot("ws://127.0.0.1:9222/devtools/browser/1", "T1", out)
            self.assertFalse(out.exists())
            self.assertTrue(sock.closed)

    def test_deadline_timeout_removes_partial_file_and_closes_socket(self):
        sock = _StubSocket(hang_on="HeapProfiler.takeHeapSnapshot")
        with tempfile.TemporaryDirectory() as home:
            out = resolve_heap_snapshot_path("timeout.heapsnapshot", home_dir=home)
            with patch("websockets.sync.client.connect", return_value=sock):
                with self.assertRaisesRegex(RuntimeError, r"timed out"):
                    take_heap_snapshot(
                        "ws://127.0.0.1:9222/devtools/browser/1",
                        "T1",
                        out,
                        deadline=time.monotonic() + 0.15,
                    )
            self.assertFalse(out.exists())
            self.assertTrue(sock.closed)

    def test_cdp_error_cleans_up_partial_file(self):
        sock = _StubSocket(
            cdp_error_on={"HeapProfiler.takeHeapSnapshot": {"code": -32000, "message": "Snapshot failed"}}
        )
        with tempfile.TemporaryDirectory() as home:
            out = resolve_heap_snapshot_path("cdp-err.heapsnapshot", home_dir=home)
            with patch("websockets.sync.client.connect", return_value=sock):
                with self.assertRaisesRegex(RuntimeError, r"HeapProfiler\.takeHeapSnapshot failed"):
                    take_heap_snapshot("ws://127.0.0.1:9222/devtools/browser/1", "T1", out)
            self.assertFalse(out.exists())
            self.assertTrue(sock.closed)


class MemoryMetricsTests(unittest.TestCase):
    def test_collect_memory_metrics_normalizes_perf_and_dom_counters(self):
        calls = []

        class _FakeTab:
            def _read(self, method, session_id=None, **params):
                calls.append((method, session_id, params))
                if method == "Performance.getMetrics":
                    return {
                        "metrics": [
                            {"name": "JSHeapUsedSize", "value": 12_345_678.0},
                            {"name": "JSHeapTotalSize", "value": 24_000_000.0},
                            {"name": "Nodes", "value": 999},
                        ]
                    }
                if method == "Memory.getDOMCounters":
                    return {"documents": 3, "nodes": 412, "jsEventListeners": 27}
                return {}

        result = collect_memory_metrics(_FakeTab(), collect_gc=False)
        self.assertEqual(
            result,
            {
                "jsHeapUsedSize": 12_345_678,
                "jsHeapTotalSize": 24_000_000,
                "nodes": 412,
                "documents": 3,
                "jsEventListeners": 27,
                "gcCollected": False,
            },
        )
        self.assertEqual(
            [c[0] for c in calls],
            ["Performance.enable", "Performance.getMetrics", "Memory.getDOMCounters"],
        )

    def test_collect_memory_metrics_with_gc_and_perf_fallback(self):
        calls = []

        class _FakeTab:
            def _read(self, method, session_id=None, **params):
                calls.append(method)
                if method == "Performance.getMetrics":
                    return {
                        "metrics": [
                            {"name": "JSHeapUsedSize", "value": 1000},
                            {"name": "JSHeapTotalSize", "value": 2000},
                            {"name": "Nodes", "value": 55},
                            {"name": "Documents", "value": 2},
                            {"name": "JSEventListeners", "value": 9},
                        ]
                    }
                if method == "Memory.getDOMCounters":
                    return {}
                return {}

        result = collect_memory_metrics(_FakeTab(), collect_gc=True)
        self.assertEqual(
            result,
            {
                "jsHeapUsedSize": 1000,
                "jsHeapTotalSize": 2000,
                "nodes": 55,
                "documents": 2,
                "jsEventListeners": 9,
                "gcCollected": True,
            },
        )
        self.assertEqual(
            calls,
            [
                "HeapProfiler.collectGarbage",
                "Performance.enable",
                "Performance.getMetrics",
                "Memory.getDOMCounters",
            ],
        )


if __name__ == "__main__":
    unittest.main()
