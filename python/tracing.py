"""Dedicated WebSocket Chromium trace recorder with IO.read streaming and trace-parsed Core Web Vitals."""
import base64
from concurrent.futures import Future
import gzip
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import zlib

DEFAULT_CATEGORIES = (
    '-*',
    'blink.console',
    'blink.user_timing',
    'devtools.timeline',
    'disabled-by-default-devtools.timeline',
    'disabled-by-default-devtools.timeline.frame',
    'disabled-by-default-devtools.timeline.stack',
    'disabled-by-default-lighthouse',
    'disabled-by-default-v8.cpu_profiler',
    'latencyInfo',
    'loading',
    'v8',
    'v8.execute',
)

DEFAULT_MAX_DURATION_S = 30.0
MAX_DURATION_CAP_S = 300.0
DEFAULT_MAX_TRACE_BYTES = 100 * 1024 * 1024
IO_READ_CHUNK_SIZE = 4 * 1024 * 1024
SETUP_TIMEOUT = 5.0
STOP_TIMEOUT = 20.0
LONG_TASK_THRESHOLD_US = 50_000.0
TOP_LONG_TASKS_LIMIT = 10


def _cdp_error_info(error):
    if isinstance(error, dict):
        code = error.get('code')
        message = error.get('message')
        return code if type(code) is int else None, message if isinstance(message, str) else ''
    return None, ''


def _cdp_error(message, reason):
    err = RuntimeError(message)
    err._safe_reason = reason
    return err


def _is_valid_text(value, maximum=2048):
    return isinstance(value, str) and 0 < len(value) <= maximum and not any(c in value for c in '\r\n\0')


def validate_categories(categories=None):
    """Validate and split trace categories into CDP traceConfig included/excluded lists."""
    if categories is None:
        raw = list(DEFAULT_CATEGORIES)
    elif isinstance(categories, str):
        if not _is_valid_text(categories, 8192):
            raise ValueError('categories must be a non-empty string (<= 8192 chars, no CR/LF/NUL)')
        raw = [part.strip() for part in categories.split(',') if part.strip()]
    elif isinstance(categories, (list, tuple)):
        raw = list(categories)
    else:
        raise ValueError('categories must be None, a comma-separated string, or a list of category strings')

    if not raw or len(raw) > 128:
        raise ValueError('categories must contain between 1 and 128 category names')

    included = []
    excluded = []
    normalized = []
    for index, item in enumerate(raw):
        if not _is_valid_text(item, 256) or ',' in item:
            raise ValueError(f'categories[{index}] must be a non-empty string (<= 256 chars, no commas or control chars)')
        item = item.strip()
        if not item:
            raise ValueError(f'categories[{index}] must be a non-empty string')
        normalized.append(item)
        if item.startswith('-'):
            name = item[1:]
            if not name:
                raise ValueError(f'categories[{index}] cannot be a bare "-"')
            if name not in excluded:
                excluded.append(name)
        else:
            if item not in included:
                included.append(item)

    if not included:
        raise ValueError('categories must include at least one non-excluded category')

    return normalized, {'recordMode': 'recordUntilFull', 'includedCategories': included, 'excludedCategories': excluded}


def validate_max_duration(max_duration_s):
    if isinstance(max_duration_s, bool) or not isinstance(max_duration_s, (int, float)):
        raise ValueError(f'max_duration_s must be a number between 0.5 and {MAX_DURATION_CAP_S}')
    value = float(max_duration_s)
    if not math.isfinite(value) or value < 0.5 or value > MAX_DURATION_CAP_S:
        raise ValueError(f'max_duration_s must be a number between 0.5 and {MAX_DURATION_CAP_S}')
    return value


def _harness_home(home_dir=None):
    if home_dir is not None:
        return Path(home_dir).expanduser().resolve()
    env_home = os.environ.get('PI_BROWSER_HARNESS_HOME')
    base = Path(env_home) if env_home else Path.home() / '.cache' / 'pi-browser-harness'
    return base.expanduser().resolve()


def _is_within(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_trace_path(file_path=None, target='trace', home_dir=None):
    """Validate and resolve a trace output path inside allowed directories."""
    home = _harness_home(home_dir)
    traces_dir = (home / 'traces').resolve()

    if file_path is None:
        safe_target = ''.join(ch for ch in str(target)[:12] if ch.isalnum() or ch in '-_') or 'trace'
        return traces_dir / f'{safe_target}-{int(time.time() * 1000)}.json'

    if not _is_valid_text(file_path, 4096):
        raise ValueError('file_path must be a non-empty string (<= 4096 chars, no CR/LF/NUL)')

    lower = file_path.lower()
    if not (lower.endswith('.json') or lower.endswith('.json.gz')):
        raise ValueError('file_path must end with .json or .json.gz')

    candidate = Path(file_path).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        if not (_is_within(resolved, home) or _is_within(resolved, temp_root)):
            raise ValueError(
                f'file_path must stay within {home} or the system temp directory; pass a relative filename to save under {traces_dir}'
            )
    else:
        resolved = (traces_dir / candidate).resolve()
        if not _is_within(resolved, traces_dir):
            raise ValueError(f'relative file_path cannot escape {traces_dir}')

    return resolved


class TraceRecorder:
    """Tab-scoped Chromium performance trace recorder on a dedicated WebSocket connection."""

    def __init__(
        self,
        ws_url,
        target,
        categories=None,
        max_duration_s=DEFAULT_MAX_DURATION_S,
        max_bytes=DEFAULT_MAX_TRACE_BYTES,
        default_file_path=None,
    ):
        from websockets.sync.client import connect

        self.categories, self.trace_config = validate_categories(categories)
        self.max_duration_s = validate_max_duration(max_duration_s)
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1024:
            raise ValueError('max_bytes must be an integer >= 1024')
        self.max_bytes = max_bytes
        self.default_file_path = default_file_path

        self.lock = threading.RLock()
        self.pending = {}
        self.sequence = 0
        self.session = None
        self.recording = False
        self.stopped = False
        self.timed_out = False
        self.error = None
        self.started_at = None
        self.complete_future = Future()
        self._timer = None

        self.ws = connect(ws_url, open_timeout=3, close_timeout=2, max_size=16 * 1024 * 1024, proxy=None)
        self.thread = threading.Thread(target=self.receive, daemon=True)
        self.thread.start()

        step = 'Target.attachToTarget'
        try:
            attached = self.send(step, {'targetId': target, 'flatten': True}).result(timeout=SETUP_TIMEOUT)
            self.session = attached['sessionId']
            step = 'Tracing.start'
            params = {
                'transferMode': 'ReturnAsStream',
                'streamFormat': 'json',
                'streamCompression': 'gzip',
                'traceConfig': self.trace_config,
            }
            self.send(step, params).result(timeout=SETUP_TIMEOUT)
            with self.lock:
                self.recording = True
                self.started_at = time.monotonic()
                self._timer = threading.Timer(self.max_duration_s, self._on_max_duration)
                self._timer.daemon = True
                self._timer.start()
        except Exception as exc:
            self.close()
            if isinstance(exc, TimeoutError):
                reason = 'timed out'
            elif isinstance(exc, KeyError):
                reason = 'missing sessionId'
            else:
                reason = getattr(exc, '_safe_reason', str(exc) or 'transport error')
            raise RuntimeError(f'Could not start trace during {step} ({reason}); connection released') from None

    def send(self, method, params):
        future = Future()
        with self.lock:
            if len(self.pending) >= 64:
                raise RuntimeError('Trace recorder backlog exceeded')
            self.sequence += 1
            message = {'id': self.sequence, 'method': method, 'params': params}
            if self.session:
                message['sessionId'] = self.session
            self.pending[self.sequence] = (method, future)
            try:
                self.ws.send(json.dumps(message))
            except Exception:
                self.pending.pop(self.sequence, None)
                raise
        return future

    def receive(self):
        try:
            for raw in self.ws:
                message = json.loads(raw)
                if 'id' in message:
                    with self.lock:
                        entry = self.pending.pop(message['id'], None)
                    if entry is not None:
                        method, future = entry
                        if 'error' in message:
                            code, cdp_msg = _cdp_error_info(message['error'])
                            if 'tracing' in cdp_msg.lower() and ('already' in cdp_msg.lower() or 'started' in cdp_msg.lower()):
                                reason = f'another browser-wide trace is already running: {cdp_msg}'
                            elif code is not None and cdp_msg:
                                reason = f'CDP error {code}: {cdp_msg}'
                            elif code is not None:
                                reason = f'CDP error code {code}'
                            else:
                                reason = cdp_msg or 'CDP error'
                            future.set_exception(_cdp_error(f'CDP {method} failed ({reason})', reason))
                        else:
                            future.set_result(message.get('result', {}))
                elif message.get('method') == 'Tracing.tracingComplete' and (
                    message.get('sessionId') in (None, self.session)
                ):
                    params = message.get('params') or {}
                    if not self.complete_future.done():
                        self.complete_future.set_result(params)
                elif (
                    (message.get('method') == 'Target.detachedFromTarget' and message.get('params', {}).get('sessionId') == self.session)
                    or (message.get('method') == 'Inspector.detached' and message.get('sessionId') == self.session)
                ):
                    with self.lock:
                        self.error = 'Owned target detached; trace recording aborted'
                        self.recording = False
                    break
        except Exception:
            with self.lock:
                if not self.stopped and self.error is None:
                    self.error = 'Trace recorder transport lost; connection released'
                self.recording = False
        finally:
            self._cancel_timer()
            try:
                self.ws.close()
            except Exception:
                pass
            with self.lock:
                self.recording = False
                waiting = list(self.pending.values())
                self.pending.clear()
                err_msg = self.error or 'trace connection closed'
            for method, future in waiting:
                if not future.done():
                    future.set_exception(_cdp_error(f'CDP {method} failed: {err_msg}', 'connection closed'))
            if not self.complete_future.done():
                self.complete_future.set_exception(RuntimeError(err_msg))

    def _cancel_timer(self):
        with self.lock:
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()

    def _on_max_duration(self):
        with self.lock:
            if not self.recording or self.stopped:
                return
            self.timed_out = True
            self.recording = False
            self.error = f'Trace exceeded max_duration_s ({self.max_duration_s}s) and was stopped automatically'
            session = self.session
        try:
            if session:
                self.send('Tracing.end', {}).result(timeout=3)
                complete = self.complete_future.result(timeout=3)
                stream = complete.get('stream') if isinstance(complete, dict) else None
                if stream:
                    self.send('IO.close', {'handle': stream}).result(timeout=2)
        except Exception:
            pass
        finally:
            try:
                self.ws.close()
            except Exception:
                pass

    def status(self):
        with self.lock:
            active = self.thread.is_alive() and self.recording and self.error is None and not self.stopped
            elapsed_ms = round((time.monotonic() - self.started_at) * 1000.0, 2) if self.started_at is not None else 0.0
            return {
                'active': active,
                'recording': self.recording,
                'categories': list(self.categories),
                'elapsedMs': elapsed_ms,
                'maxDurationS': self.max_duration_s,
                'timedOut': self.timed_out,
                'error': self.error,
            }

    def stop(self, output_path, deadline=None):
        """End tracing, stream chunks via IO.read to output_path, close the stream, and parse metrics."""
        self._cancel_timer()
        output = Path(output_path)
        with self.lock:
            if self.timed_out:
                err = self.error or f'Trace exceeded max_duration_s ({self.max_duration_s}s)'
                self.stopped = True
                raise RuntimeError(err)
            if self.error is not None:
                err = self.error
                self.stopped = True
                raise RuntimeError(err)
            if not self.recording or self.stopped:
                raise RuntimeError('No active trace recording to stop')
            self.recording = False
            self.stopped = True

        stream_handle = None
        written_path = None
        try:
            timeout = STOP_TIMEOUT if deadline is None else max(1.0, min(STOP_TIMEOUT, deadline - time.monotonic()))
            self.send('Tracing.end', {}).result(timeout=timeout)

            remaining = STOP_TIMEOUT if deadline is None else max(1.0, min(STOP_TIMEOUT, deadline - time.monotonic()))
            complete = self.complete_future.result(timeout=remaining)
            if not isinstance(complete, dict) or not complete.get('stream'):
                raise RuntimeError('Tracing.tracingComplete did not return a stream handle')

            stream_handle = complete['stream']
            data_loss = bool(complete.get('dataLossOccurred', False))
            stream_compression = (complete.get('streamCompression') or 'none').lower()
            want_gzip = str(output).lower().endswith('.gz')

            output.parent.mkdir(parents=True, exist_ok=True)
            total_bytes = 0
            written_path = output

            if want_gzip and stream_compression != 'gzip':
                writer_cm = gzip.open(output, 'wb')
            else:
                writer_cm = open(output, 'wb')
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS) if stream_compression == 'gzip' else None

            with writer_cm as fh:
                while True:
                    read_timeout = STOP_TIMEOUT if deadline is None else max(1.0, min(STOP_TIMEOUT, deadline - time.monotonic()))
                    chunk_res = self.send('IO.read', {'handle': stream_handle, 'size': IO_READ_CHUNK_SIZE}).result(timeout=read_timeout)
                    raw_data = chunk_res.get('data', '') if isinstance(chunk_res, dict) else ''
                    if raw_data:
                        if chunk_res.get('base64Encoded'):
                            chunk = base64.b64decode(raw_data)
                        else:
                            chunk = raw_data.encode('utf-8')
                        if decompressor is not None:
                            remaining_limit = self.max_bytes - total_bytes + 1
                            decompressed = decompressor.decompress(chunk, remaining_limit)
                            total_bytes += len(decompressed)
                            if total_bytes > self.max_bytes or decompressor.unconsumed_tail:
                                raise RuntimeError(f'Trace exceeded max_bytes limit ({self.max_bytes} bytes); partial file removed')
                            fh.write(chunk if want_gzip else decompressed)
                        else:
                            total_bytes += len(chunk)
                            if total_bytes > self.max_bytes:
                                raise RuntimeError(f'Trace exceeded max_bytes limit ({self.max_bytes} bytes); partial file removed')
                            fh.write(chunk)
                    if not isinstance(chunk_res, dict) or chunk_res.get('eof'):
                        break
                if decompressor is not None:
                    flushed = decompressor.flush()
                    if flushed:
                        total_bytes += len(flushed)
                        if total_bytes > self.max_bytes:
                            raise RuntimeError(f'Trace exceeded max_bytes limit ({self.max_bytes} bytes); partial file removed')
                        if not want_gzip:
                            fh.write(flushed)

            written_path = None
            size_bytes = output.stat().st_size
        except BaseException:
            if written_path is not None:
                try:
                    written_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        finally:
            if stream_handle is not None:
                try:
                    close_timeout = 3.0 if deadline is None else max(0.5, min(3.0, deadline - time.monotonic()))
                    self.send('IO.close', {'handle': stream_handle}).result(timeout=close_timeout)
                except Exception:
                    pass
            self._disconnect(deadline=deadline)

        summary = analyze_trace_file(output)
        summary['path'] = str(output)
        summary['sizeBytes'] = size_bytes
        summary['dataLossOccurred'] = data_loss
        return summary

    def _disconnect(self, deadline=None):
        self._cancel_timer()
        try:
            self.ws.close()
        except Exception:
            pass
        join_timeout = 3.0 if deadline is None else max(0.0, min(3.0, deadline - time.monotonic()))
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=join_timeout)

    def close(self, deadline=None):
        self._cancel_timer()
        try:
            future = None
            end_timeout = 3.0 if deadline is None else min(3.0, deadline - time.monotonic())
            with self.lock:
                should_end = self.thread.is_alive() and self.session is not None and self.recording and not self.stopped
                self.recording = False
                self.stopped = True
                if should_end and end_timeout > 0:
                    try:
                        future = self.send('Tracing.end', {})
                    except Exception:
                        future = None
            if future is not None:
                try:
                    future.result(timeout=end_timeout)
                except Exception:
                    pass
        finally:
            self._disconnect(deadline=deadline)


# --- Trace Parsing & Core Web Vitals Extraction ---


def _load_trace_events(path):
    file_path = Path(path)
    if str(file_path).lower().endswith('.gz'):
        with gzip.open(file_path, 'rt', encoding='utf-8') as fh:
            payload = json.load(fh)
    else:
        with open(file_path, 'r', encoding='utf-8') as fh:
            payload = json.load(fh)
    if isinstance(payload, dict):
        events = payload.get('traceEvents', [])
        return events if isinstance(events, list) else []
    if isinstance(payload, list):
        return payload
    return []


def _round_ms(value):
    return round(float(value), 2)


def _compute_cls(shifts):
    """Compute session-window CLS (max 1s gap between shifts, max 5s window duration)."""
    if not shifts:
        return 0.0
    ordered = sorted(shifts, key=lambda item: item[0])
    max_score = 0.0
    window_score = 0.0
    window_start = None
    prev_ts = None
    for ts, score in ordered:
        if (
            window_start is None
            or (ts - prev_ts) > 1_000_000.0
            or (ts - window_start) > 5_000_000.0
        ):
            window_start = ts
            window_score = score
        else:
            window_score += score
        prev_ts = ts
        if window_score > max_score:
            max_score = window_score
    return round(max_score, 4)


def _compute_inp(interaction_durations):
    """Compute INP (worst interaction, or 98th percentile when >= 50 interactions)."""
    if not interaction_durations:
        return None
    durations = sorted(interaction_durations.values(), reverse=True)
    # Standard Web Vitals INP drops 1 worst interaction per 50 interactions.
    idx = min(len(durations) - 1, len(durations) // 50)
    return _round_ms(durations[idx])


def analyze_trace_events(events):
    """Extract Core Web Vitals, long tasks (>50ms), and metadata from Chromium trace events."""
    event_count = len(events)
    min_ts = None
    max_ts = None

    main_frames = set()
    main_threads = set()  # (pid, tid) of CrRendererMain
    nav_starts_by_id = {}  # navigationId -> ts
    nav_starts = []  # list of (ts, frame_id, nav_id, is_main)

    fcp_candidates = []  # (ts, frame_id, nav_id, is_main)
    lcp_candidates = []  # (ts, frame_id, nav_id, candidate_index, is_main)
    layout_shifts = []  # (ts, score)
    interaction_durations = {}  # interactionId -> max duration_ms
    doc_requests = {}  # requestId -> (ts, frame_id, url)
    ttfb_candidates = []  # (ts, frame_id, ttfb_ms)
    run_tasks = []  # (pid, tid, ts, dur)

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts = ev.get('ts')
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            if min_ts is None or ts < min_ts:
                min_ts = ts
            end_ts = ts + (ev.get('dur') or 0) if isinstance(ev.get('dur'), (int, float)) else ts
            if max_ts is None or end_ts > max_ts:
                max_ts = end_ts

        name = ev.get('name')
        ph = ev.get('ph')
        args = ev.get('args') if isinstance(ev.get('args'), dict) else {}
        data = args.get('data') if isinstance(args.get('data'), dict) else {}

        if ph == 'M' and name == 'thread_name':
            if args.get('name') == 'CrRendererMain':
                main_threads.add((ev.get('pid'), ev.get('tid')))
            continue

        if name == 'TracingStartedInBrowser':
            frames = data.get('frames')
            if isinstance(frames, list):
                for frame in frames:
                    if isinstance(frame, dict) and frame.get('frame') and not frame.get('parent'):
                        main_frames.add(frame['frame'])
            continue

        if name == 'CommitLoad':
            if data.get('isMainFrame') or data.get('isOutermostMainFrame'):
                frame_id = data.get('frame') or args.get('frame')
                if frame_id:
                    main_frames.add(frame_id)
            continue

        if name == 'navigationStart':
            if isinstance(ts, (int, float)) and ts > 0:
                frame_id = args.get('frame') or data.get('frame')
                nav_id = data.get('navigationId')
                is_main = data.get('isLoadingMainFrame')
                if is_main is None:
                    is_main = data.get('isOutermostMainFrame')
                if is_main is True and frame_id:
                    main_frames.add(frame_id)
                nav_starts.append((ts, frame_id, nav_id, is_main))
                if nav_id and (is_main is not False):
                    nav_starts_by_id[nav_id] = ts
            continue

        if name in ('firstContentfulPaint', 'MarkFCP'):
            if isinstance(ts, (int, float)) and ts > 0:
                frame_id = args.get('frame') or data.get('frame')
                nav_id = data.get('navigationId')
                is_main = data.get('isOutermostMainFrame', data.get('isMainFrame'))
                fcp_candidates.append((ts, frame_id, nav_id, is_main))
            continue

        if name in ('largestContentfulPaint::Candidate', 'MarkLCPCandidate'):
            if isinstance(ts, (int, float)) and ts > 0:
                frame_id = args.get('frame') or data.get('frame')
                nav_id = data.get('navigationId')
                is_main = data.get('isOutermostMainFrame', data.get('isMainFrame'))
                cand_idx = data.get('candidateIndex', 0)
                lcp_candidates.append((ts, frame_id, nav_id, cand_idx, is_main))
            continue

        if name == 'LayoutShift':
            if isinstance(ts, (int, float)) and ts > 0:
                if data.get('had_recent_input'):
                    continue
                if data.get('is_main_frame') is False:
                    continue
                score = data.get('score')
                if isinstance(score, (int, float)) and not isinstance(score, bool) and score > 0:
                    layout_shifts.append((ts, float(score)))
            continue

        if name == 'EventTiming':
            interaction_id = data.get('interactionId')
            if isinstance(interaction_id, int) and not isinstance(interaction_id, bool) and interaction_id > 0:
                duration_ms = data.get('duration')
                if not isinstance(duration_ms, (int, float)) or isinstance(duration_ms, bool):
                    dur = ev.get('dur')
                    duration_ms = (dur / 1000.0) if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None
                if duration_ms is not None and duration_ms >= 0:
                    prev = interaction_durations.get(interaction_id, 0.0)
                    if duration_ms > prev:
                        interaction_durations[interaction_id] = float(duration_ms)
            continue

        if name == 'ResourceSendRequest':
            req_id = data.get('requestId')
            if req_id and isinstance(ts, (int, float)) and ts > 0:
                doc_requests[req_id] = (ts, data.get('frame'), data.get('url', ''))
            continue

        if name == 'ResourceReceiveResponse':
            if isinstance(ts, (int, float)) and ts > 0:
                req_id = data.get('requestId')
                mime = (data.get('mimeType') or '').lower()
                frame_id = data.get('frame') or (doc_requests.get(req_id)[1] if req_id in doc_requests else None)
                if mime == 'text/html' or (frame_id and frame_id in main_frames and not mime):
                    timing = data.get('timing') if isinstance(data.get('timing'), dict) else None
                    ttfb_ms = None
                    if timing is not None:
                        hdr = timing.get('receiveHeadersStart')
                        if not isinstance(hdr, (int, float)) or hdr < 0:
                            hdr = timing.get('receiveHeadersEnd')
                        if isinstance(hdr, (int, float)) and hdr >= 0:
                            ttfb_ms = float(hdr)
                    ttfb_candidates.append((ts, frame_id, ttfb_ms))
            continue

        if name == 'RunTask' and ph == 'X':
            dur = ev.get('dur')
            if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > LONG_TASK_THRESHOLD_US:
                if isinstance(ts, (int, float)) and ts > 0:
                    run_tasks.append((ev.get('pid'), ev.get('tid'), float(ts), float(dur)))

    # Helper to find the navigationStart timestamp for a paint/response event
    def _is_main_frame_event(frame_id, is_main):
        if is_main is False:
            return False
        if is_main is True:
            return True
        if main_frames and frame_id:
            return frame_id in main_frames
        return True

    main_nav_starts = [
        (ts, frame_id, nav_id)
        for ts, frame_id, nav_id, is_main in nav_starts
        if _is_main_frame_event(frame_id, is_main)
    ]
    if not main_nav_starts and nav_starts:
        main_nav_starts = [(ts, frame_id, nav_id) for ts, frame_id, nav_id, _ in nav_starts]
    main_nav_starts.sort(key=lambda item: item[0])

    def _find_nav_start(event_ts, frame_id, nav_id):
        if nav_id and nav_id in nav_starts_by_id:
            return nav_starts_by_id[nav_id]
        matching = [ts for ts, fid, _ in main_nav_starts if ts <= event_ts and (not frame_id or not fid or fid == frame_id)]
        if matching:
            return matching[-1]
        earlier = [ts for ts, _, _ in main_nav_starts if ts <= event_ts]
        return earlier[-1] if earlier else None

    # FCP: prefer the latest main-frame navigation's FCP
    fcp_ms = None
    main_fcp = [c for c in fcp_candidates if _is_main_frame_event(c[1], c[3])]
    if main_fcp:
        ts, frame_id, nav_id, _ = main_fcp[-1]
        nav_ts = _find_nav_start(ts, frame_id, nav_id)
        if nav_ts is not None and ts >= nav_ts:
            fcp_ms = _round_ms((ts - nav_ts) / 1000.0)

    # LCP: latest candidate for the latest main-frame navigation
    lcp_ms = None
    main_lcp = [c for c in lcp_candidates if _is_main_frame_event(c[1], c[4])]
    if main_lcp:
        ts, frame_id, nav_id, _, _ = sorted(main_lcp, key=lambda item: (item[0], item[3]))[-1]
        nav_ts = _find_nav_start(ts, frame_id, nav_id)
        if nav_ts is not None and ts >= nav_ts:
            lcp_ms = _round_ms((ts - nav_ts) / 1000.0)

    # TTFB: main-frame HTML document response timing
    ttfb_ms = None
    main_ttfb = [c for c in ttfb_candidates if _is_main_frame_event(c[1], None)]
    if main_ttfb:
        # Pick the first response after the latest main navigationStart, or fallback to latest candidate
        latest_nav_ts = main_nav_starts[-1][0] if main_nav_starts else None
        chosen = None
        if latest_nav_ts is not None:
            after_nav = [c for c in main_ttfb if c[0] >= latest_nav_ts]
            if after_nav:
                chosen = after_nav[0]
        if chosen is None:
            chosen = main_ttfb[0]
        resp_ts, frame_id, explicit_ms = chosen
        if explicit_ms is not None:
            ttfb_ms = _round_ms(explicit_ms)
        else:
            nav_ts = _find_nav_start(resp_ts, frame_id, None)
            if nav_ts is not None and resp_ts >= nav_ts:
                ttfb_ms = _round_ms((resp_ts - nav_ts) / 1000.0)

    cls_score = _compute_cls(layout_shifts)
    inp_ms = _compute_inp(interaction_durations)

    # Long tasks (> 50ms) on renderer main thread (or all RunTask if no thread_name metadata)
    if main_threads:
        filtered_tasks = [(ts, dur) for pid, tid, ts, dur in run_tasks if (pid, tid) in main_threads]
    else:
        filtered_tasks = [(ts, dur) for _, _, ts, dur in run_tasks]

    base_ts = min_ts if min_ts is not None else 0.0
    total_dur_ms = sum(dur / 1000.0 for _, dur in filtered_tasks)
    tbt_ms = sum((dur - LONG_TASK_THRESHOLD_US) / 1000.0 for _, dur in filtered_tasks)
    max_task_ms = max((dur / 1000.0 for _, dur in filtered_tasks), default=0.0)
    top_tasks = [
        {
            'startMs': _round_ms((ts - base_ts) / 1000.0),
            'durationMs': _round_ms(dur / 1000.0),
        }
        for ts, dur in sorted(filtered_tasks, key=lambda item: item[1], reverse=True)[:TOP_LONG_TASKS_LIMIT]
    ]

    duration_ms = _round_ms((max_ts - min_ts) / 1000.0) if (min_ts is not None and max_ts is not None and max_ts >= min_ts) else 0.0

    return {
        'eventCount': event_count,
        'durationMs': duration_ms,
        'webVitals': {
            'lcp_ms': lcp_ms,
            'cls': cls_score,
            'inp_ms': inp_ms,
            'fcp_ms': fcp_ms,
            'ttfb_ms': ttfb_ms,
        },
        'longTasks': {
            'count': len(filtered_tasks),
            'totalDurationMs': _round_ms(total_dur_ms),
            'totalBlockingTimeMs': _round_ms(tbt_ms),
            'maxDurationMs': _round_ms(max_task_ms),
            'top': top_tasks,
        },
    }


def analyze_trace_file(path):
    """Load a saved Chromium trace (.json or .json.gz) and return its parsed summary."""
    events = _load_trace_events(path)
    return analyze_trace_events(events)
