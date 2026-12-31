"""Dedicated WebSocket V8 heap snapshot streaming and live tab memory metrics."""
import math
from pathlib import Path
import time

from cdp_session import DedicatedCDPSession, _cdp_error, cdp_error_info
from harness_paths import resolve_artifact_path

DEFAULT_MAX_SNAPSHOT_BYTES = 268_435_456
MIN_MAX_SNAPSHOT_BYTES = 1024
SETUP_TIMEOUT = 5.0
CAPTURE_TIMEOUT = 60.0


def validate_max_bytes(max_bytes):
    """Validate the max_bytes cap for heap snapshot streaming."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < MIN_MAX_SNAPSHOT_BYTES:
        raise ValueError(f"max_bytes must be an integer >= {MIN_MAX_SNAPSHOT_BYTES}")
    return max_bytes


def validate_collect_gc(collect_gc, helper_name):
    """Validate the collect_gc boolean flag."""
    if not isinstance(collect_gc, bool):
        raise ValueError(f"{helper_name}(collect_gc=...) must be a boolean")
    return collect_gc


def resolve_heap_snapshot_path(file_path=None, target="heap", home_dir=None):
    """Validate and resolve a .heapsnapshot output path inside allowed directories."""
    return resolve_artifact_path(
        file_path,
        subdir="heap-snapshots",
        target=target,
        default_target="heap",
        extensions=(".heapsnapshot",),
        home_dir=home_dir,
        require_path=False,
        allow_home_root=False,
    )


def _remaining_timeout(deadline, default_timeout, step):
    if deadline is None:
        return default_timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"cell deadline reached before {step}")
    return min(default_timeout, remaining)


class HeapSnapshotCapture(DedicatedCDPSession):
    """Tab-scoped V8 heap snapshot streamer running on a dedicated WebSocket connection."""

    _backlog_limit = 64
    _backlog_error = "Heap snapshot backlog exceeded"
    _detach_error = "Owned target detached; heap snapshot aborted"
    _transport_error = "Heap snapshot transport lost; connection released"

    def __init__(self, max_bytes=DEFAULT_MAX_SNAPSHOT_BYTES):
        self.max_bytes = validate_max_bytes(max_bytes)
        super().__init__()
        self._fh = None
        self._size_bytes = 0
        self._chunk_count = 0
        self._closing = False

    def _format_cdp_error(self, method, error):
        code, cdp_msg = cdp_error_info(error)
        if code is not None and cdp_msg:
            reason = f"CDP error {code}: {cdp_msg}"
        elif code is not None:
            reason = f"CDP error code {code}"
        else:
            reason = cdp_msg or "CDP error"
        return _cdp_error(f"CDP {method} failed ({reason})", reason)

    def _close_file_locked(self):
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass

    def _close_file(self):
        with self.lock:
            self._close_file_locked()

    def _abort_stream(self, message):
        with self.lock:
            if self.error is None:
                self.error = message
            self._close_file_locked()
            ws = self.ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _on_event(self, message):
        if message.get("method") != "HeapProfiler.addHeapSnapshotChunk":
            return
        if message.get("sessionId") not in (None, self.session):
            return
        chunk = (message.get("params") or {}).get("chunk")
        if not isinstance(chunk, str) or not chunk:
            return
        chunk_bytes = chunk.encode("utf-8")
        with self.lock:
            if self._fh is None or self.error is not None:
                return
            next_size = self._size_bytes + len(chunk_bytes)
            if next_size > self.max_bytes:
                limit_error = f"Heap snapshot exceeded max_bytes limit ({self.max_bytes} bytes); partial file removed"
                self.error = limit_error
                self._close_file_locked()
                ws = self.ws
            else:
                try:
                    self._fh.write(chunk_bytes)
                except OSError as exc:
                    self.error = f"Heap snapshot write failed ({exc}); partial file removed"
                    self._close_file_locked()
                    ws = self.ws
                else:
                    self._size_bytes = next_size
                    self._chunk_count += 1
                    return
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _on_transport_error(self, _exc):
        with self.lock:
            if not self._closing and self.error is None:
                self.error = self._transport_error

    def _close_error_detail(self):
        return self.error or "heap snapshot connection closed"

    def capture(self, ws_url, target, output_path, *, collect_gc=False, deadline=None):
        """Capture a V8 heap snapshot and stream chunks directly to output_path."""
        validate_collect_gc(collect_gc, "heap_snapshot")
        output = Path(output_path)
        started_at = time.monotonic()
        step = "Target.attachToTarget"
        written_path = None
        failed = True

        try:
            setup_timeout = _remaining_timeout(deadline, SETUP_TIMEOUT, step)
            self._connect(ws_url, target, max_size=16 * 1024 * 1024, setup_timeout=setup_timeout)

            step = "HeapProfiler.enable"
            self.send(step, {}).result(timeout=_remaining_timeout(deadline, SETUP_TIMEOUT, step))

            if collect_gc:
                step = "HeapProfiler.collectGarbage"
                self.send(step, {}).result(timeout=_remaining_timeout(deadline, CAPTURE_TIMEOUT, step))

            output.parent.mkdir(parents=True, exist_ok=True)
            written_path = output
            fh = open(output, "wb")
            with self.lock:
                self._fh = fh
                self._size_bytes = 0
                self._chunk_count = 0

            step = "HeapProfiler.takeHeapSnapshot"
            self.send(step, {"reportProgress": False}).result(
                timeout=_remaining_timeout(deadline, CAPTURE_TIMEOUT, step)
            )

            with self.lock:
                self._closing = True
            self._disconnect(deadline=deadline)
            self._close_file()

            with self.lock:
                stream_error = self.error
                chunk_count = self._chunk_count
                size_bytes = self._size_bytes

            if stream_error is not None:
                raise RuntimeError(stream_error)

            if output.is_file():
                size_bytes = output.stat().st_size

            failed = False
            return {
                "path": str(output),
                "sizeBytes": size_bytes,
                "chunkCount": chunk_count,
                "durationMs": round((time.monotonic() - started_at) * 1000.0, 2),
                "gcCollected": collect_gc,
            }
        except TimeoutError:
            raise RuntimeError(f"Heap snapshot timed out during {step}; partial file removed") from None
        except RuntimeError:
            raise
        except KeyError:
            raise RuntimeError(f"Heap snapshot failed during {step} (missing sessionId); connection released") from None
        except Exception as exc:
            reason = getattr(exc, "_safe_reason", str(exc) or "transport error")
            raise RuntimeError(f"Heap snapshot failed during {step} ({reason}); partial file removed") from None
        finally:
            with self.lock:
                self._closing = True
            self._disconnect(deadline=deadline)
            self._close_file()
            if failed and written_path is not None:
                try:
                    written_path.unlink(missing_ok=True)
                except OSError:
                    pass


def take_heap_snapshot(
    ws_url,
    target,
    output_path,
    *,
    collect_gc=False,
    max_bytes=DEFAULT_MAX_SNAPSHOT_BYTES,
    deadline=None,
):
    """Stream a tab-scoped V8 heap snapshot to disk and return capture metadata."""
    recorder = HeapSnapshotCapture(max_bytes=max_bytes)
    return recorder.capture(ws_url, target, output_path, collect_gc=collect_gc, deadline=deadline)


def _as_int_metric(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    return int(value)


def collect_memory_metrics(tab, collect_gc=False):
    """Query live JS heap and DOM counter metrics on the owned tab's existing CDP session."""
    validate_collect_gc(collect_gc, "memory_metrics")
    if collect_gc:
        tab._read("HeapProfiler.collectGarbage")

    tab._read("Performance.enable")
    perf_res = tab._read("Performance.getMetrics")
    dom_res = tab._read("Memory.getDOMCounters")

    perf_map = {}
    if isinstance(perf_res, dict) and isinstance(perf_res.get("metrics"), list):
        for entry in perf_res["metrics"]:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                perf_map[entry["name"]] = entry.get("value")

    dom_map = dom_res if isinstance(dom_res, dict) else {}

    def _pick_dom(dom_key, perf_key):
        val = _as_int_metric(dom_map.get(dom_key))
        if val is not None:
            return val
        return _as_int_metric(perf_map.get(perf_key))

    return {
        "jsHeapUsedSize": _as_int_metric(perf_map.get("JSHeapUsedSize")),
        "jsHeapTotalSize": _as_int_metric(perf_map.get("JSHeapTotalSize")),
        "nodes": _pick_dom("nodes", "Nodes"),
        "documents": _pick_dom("documents", "Documents"),
        "jsEventListeners": _pick_dom("jsEventListeners", "JSEventListeners"),
        "gcCollected": collect_gc,
    }
