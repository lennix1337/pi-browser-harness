"""Dedicated WebSocket Chromium trace recorder with IO.read streaming and trace-parsed Core Web Vitals."""
import base64
import codecs
from concurrent.futures import Future
import gzip
import json
import math
from pathlib import Path
import re
import threading
import time
import zlib

from cdp_session import DedicatedCDPSession, _cdp_error, cdp_error_info, is_valid_text as _is_valid_text
from harness_paths import resolve_artifact_path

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


def resolve_trace_path(file_path=None, target='trace', home_dir=None):
    """Validate and resolve a trace output path inside allowed directories."""
    return resolve_artifact_path(
        file_path,
        subdir='traces',
        target=target,
        default_target='trace',
        extensions=('.json', '.json.gz'),
        home_dir=home_dir,
        require_path=False,
        allow_home_root=True,
    )


class TraceRecorder(DedicatedCDPSession):
    """Tab-scoped Chromium performance trace recorder on a dedicated WebSocket connection."""

    _backlog_limit = 64
    _backlog_error = 'Trace recorder backlog exceeded'
    _detach_error = 'Owned target detached; trace recording aborted'
    _transport_error = 'Trace recorder transport lost; connection released'

    def __init__(
        self,
        ws_url,
        target,
        categories=None,
        max_duration_s=DEFAULT_MAX_DURATION_S,
        max_bytes=DEFAULT_MAX_TRACE_BYTES,
        default_file_path=None,
    ):
        self.categories, self.trace_config = validate_categories(categories)
        self.max_duration_s = validate_max_duration(max_duration_s)
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1024:
            raise ValueError('max_bytes must be an integer >= 1024')
        self.max_bytes = max_bytes
        self.default_file_path = default_file_path

        super().__init__()
        self.recording = False
        self.stopped = False
        self.timed_out = False
        self.started_at = None
        self.complete_future = Future()
        self._timer = None

        step = 'Target.attachToTarget'
        try:
            self._connect(ws_url, target, max_size=16 * 1024 * 1024, setup_timeout=SETUP_TIMEOUT)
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

    def _format_cdp_error(self, method, error):
        code, cdp_msg = cdp_error_info(error)
        if 'tracing' in cdp_msg.lower() and ('already' in cdp_msg.lower() or 'started' in cdp_msg.lower()):
            reason = f'another browser-wide trace is already running: {cdp_msg}'
        elif code is not None and cdp_msg:
            reason = f'CDP error {code}: {cdp_msg}'
        elif code is not None:
            reason = f'CDP error code {code}'
        else:
            reason = cdp_msg or 'CDP error'
        return _cdp_error(f'CDP {method} failed ({reason})', reason)

    def _on_event(self, message):
        if message.get('method') == 'Tracing.tracingComplete' and (
            message.get('sessionId') in (None, self.session)
        ):
            params = message.get('params') or {}
            if not self.complete_future.done():
                self.complete_future.set_result(params)

    def _on_detached(self):
        with self.lock:
            self.error = self._detach_error
            self.recording = False

    def _on_transport_error(self, _exc):
        with self.lock:
            if not self.stopped and self.error is None:
                self.error = self._transport_error
            self.recording = False

    def _before_receive_close(self):
        self._cancel_timer()

    def _on_receive_closed_locked(self):
        self.recording = False

    def _close_error_detail(self):
        return self.error or 'trace connection closed'

    def _after_receive_closed(self, close_detail):
        if not self.complete_future.done():
            self.complete_future.set_exception(RuntimeError(close_detail))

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
            analyzer = _TraceAnalyzer()
            parser = _TraceJsonStreamParser(
                analyzer.feed_event,
                relevant_names=_RELEVANT_EVENT_NAMES,
                on_skipped_event=analyzer.feed_skipped_event,
            )
            utf8_decoder = codecs.getincrementaldecoder('utf-8')()

            with writer_cm as fh:
                read_params = {'handle': stream_handle, 'size': IO_READ_CHUNK_SIZE}
                next_read = self.send('IO.read', read_params)
                while True:
                    read_timeout = STOP_TIMEOUT if deadline is None else max(1.0, min(STOP_TIMEOUT, deadline - time.monotonic()))
                    chunk_res = next_read.result(timeout=read_timeout)
                    is_eof = not isinstance(chunk_res, dict) or bool(chunk_res.get('eof'))
                    if not is_eof:
                        next_read = self.send('IO.read', read_params)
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
                            if decompressed:
                                text = utf8_decoder.decode(decompressed, final=False)
                                if text:
                                    parser.feed(text)
                        else:
                            total_bytes += len(chunk)
                            if total_bytes > self.max_bytes:
                                raise RuntimeError(f'Trace exceeded max_bytes limit ({self.max_bytes} bytes); partial file removed')
                            fh.write(chunk)
                            text = utf8_decoder.decode(chunk, final=False)
                            if text:
                                parser.feed(text)
                    if is_eof:
                        break
                if decompressor is not None:
                    flushed = decompressor.flush()
                    if flushed:
                        total_bytes += len(flushed)
                        if total_bytes > self.max_bytes:
                            raise RuntimeError(f'Trace exceeded max_bytes limit ({self.max_bytes} bytes); partial file removed')
                        if not want_gzip:
                            fh.write(flushed)
                        text = utf8_decoder.decode(flushed, final=False)
                        if text:
                            parser.feed(text)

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

        tail = utf8_decoder.decode(b'', final=True)
        if tail:
            parser.feed(tail)
        parser.finish()
        summary = analyzer.finalize()
        summary['path'] = str(output)
        summary['sizeBytes'] = size_bytes
        summary['dataLossOccurred'] = data_loss
        return summary

    def _disconnect(self, deadline=None):
        self._cancel_timer()
        super()._disconnect(deadline=deadline)

    def close(self, deadline=None):
        self._cancel_timer()
        try:
            future = None
            end_timeout = 3.0 if deadline is None else min(3.0, deadline - time.monotonic())
            with self.lock:
                should_end = (
                    self.thread is not None
                    and self.thread.is_alive()
                    and self.session is not None
                    and self.recording
                    and not self.stopped
                )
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

_WHITESPACE_RE = re.compile(r'[ \t\n\r]*')
_OBJ_STEP_RE = re.compile(r'(?:[^"{}\[\]]++|"[^"\\\x00-\x1f]*+(?:\\.[^"\\\x00-\x1f]*+)*+")*+([{}[\]]|")')
_NUM_FIELD_RE = re.compile(r'[ \t\n\r]*:[ \t\n\r]*(-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)[ \t\n\r]*[,}]')
_TRAILING_COMMA_RE = re.compile(r',[ \t\n\r]*[}\]]')
_BATCH_TS_DUR_COMPACT_RE = re.compile(r',"ts":(\d+)(?:,"dur":(\d+))?[,}]')
_BATCH_TS_DUR_REQ_COMPACT_RE = re.compile(r',"ts":(\d+),"dur":(\d+)[,}]')
_BATCH_TS_DUR_SPACED_RE = re.compile(r', "ts": (\d+)(?:, "dur": (\d+))?[,}]')
_BATCH_TS_DUR_REQ_SPACED_RE = re.compile(r', "ts": (\d+), "dur": (\d+)[,}]')


def _find_json_object_end(buf, start):
    """Scan a JSON object starting at buf[start] == '{', tracking strings, escapes, and nested braces/brackets."""
    step_match = _OBJ_STEP_RE.match
    pos = start + 1
    stack = ['}']
    while True:
        m = step_match(buf, pos)
        if m is None:
            return -1
        tok = m.group(1)
        pos = m.end()
        if tok == '{':
            stack.append('}')
        elif tok == '[':
            stack.append(']')
        elif tok == '}' or tok == ']':
            if stack[-1] != tok:
                return -2
            stack.pop()
            if not stack:
                return pos
        else:
            return -1


def _extract_top_level_number(raw_obj, quoted_key, first_brace):
    """Extract a unique, unambiguous top-level numeric field from a raw JSON object slice."""
    idx = raw_obj.find(quoted_key)
    if idx == -1:
        return True, None
    key_len = len(quoted_key)
    if raw_obj.find(quoted_key, idx + key_len) != -1:
        return False, None
    if first_brace != -1 and idx > first_brace:
        return False, None
    if idx == 0 or raw_obj[idx - 1] not in '{, \t\n\r':
        return False, None
    m = _NUM_FIELD_RE.match(raw_obj, idx + key_len)
    if m is None:
        return False, None
    num_str = m.group(1)
    if '.' in num_str or 'e' in num_str or 'E' in num_str:
        return True, float(num_str)
    return True, int(num_str)

_RELEVANT_EVENT_NAMES = frozenset({
    'thread_name',
    'TracingStartedInBrowser',
    'CommitLoad',
    'navigationStart',
    'firstContentfulPaint',
    'MarkFCP',
    'largestContentfulPaint::Candidate',
    'MarkLCPCandidate',
    'LayoutShift',
    'EventTiming',
    'ResourceSendRequest',
    'ResourceReceiveResponse',
    'RunTask',
})


class _TraceJsonStreamParser:
    """Chunked stdlib JSON stream parser for Chromium trace arrays and {"traceEvents": [...]} objects."""

    _STATE_ROOT = 0
    _STATE_OBJ_FIRST = 1
    _STATE_OBJ_KEY = 2
    _STATE_OBJ_COLON = 3
    _STATE_OBJ_VALUE = 4
    _STATE_OBJ_AFTER_VALUE = 5
    _STATE_ARRAY_FIRST = 6
    _STATE_ARRAY_ELEM = 7
    _STATE_ARRAY_AFTER_ELEM = 8
    _STATE_DONE = 9

    def __init__(self, on_event, relevant_names=None, on_skipped_event=None):
        self._on_event = on_event
        self._on_skipped_event = on_skipped_event
        self._relevant_re = None
        self._relevant_name_field_re = None
        self._batch_analyzer = None
        self._detected_sep = None
        if relevant_names and on_skipped_event is not None:
            escaped = [re.escape(name) for name in sorted(relevant_names)]
            alt = '|'.join(escaped)
            self._relevant_re = re.compile('|'.join(f'"{name}"' for name in escaped))
            self._relevant_name_compact_re = re.compile(r'"name":"(?:' + alt + r')"')
            self._relevant_name_spaced_re = re.compile(r'"name": "(?:' + alt + r')"')
            bound_self = getattr(on_skipped_event, '__self__', None)
            bound_func = getattr(on_skipped_event, '__func__', None)
            if isinstance(bound_self, _TraceAnalyzer) and bound_func is _TraceAnalyzer.feed_skipped_event:
                self._batch_analyzer = bound_self
        self._decoder = json.JSONDecoder()
        self._buf = ''
        self._pos = 0
        self._state = self._STATE_ROOT
        self._root_is_object = False
        self._current_key = None

    def _try_skip_clean_batch(self, buf, pos, buf_len):
        """Fast-path batch processor for large clean regions of traceEvents."""
        sep = self._detected_sep
        if sep is None or (buf_len - pos) < 2048:
            return -1
        lim = buf_len
        for bad_ch in ('\\', '[', ']'):
            idx = buf.find(bad_ch, pos, lim)
            if idx != -1:
                lim = idx
        last_sep = buf.rfind(sep, pos, lim)
        if last_sep <= pos or (last_sep - pos) < 2048:
            return -1
        batch_end = last_sep + 1
        n_ev = buf.count(sep, pos, batch_end) + 1
        if n_ev < 16:
            return -1
        is_spaced = buf.find('": ', pos, min(pos + 64, batch_end)) != -1
        ts_dur_req_re = _BATCH_TS_DUR_REQ_SPACED_RE if is_spaced else _BATCH_TS_DUR_REQ_COMPACT_RE
        ms = ts_dur_req_re.findall(buf, pos, batch_end)
        if len(ms) == n_ev:
            dur_present = n_ev
            need_dur_count = False
        else:
            ts_dur_re = _BATCH_TS_DUR_SPACED_RE if is_spaced else _BATCH_TS_DUR_COMPACT_RE
            ms = ts_dur_re.findall(buf, pos, batch_end)
            if len(ms) != n_ev:
                return -1
            dur_present = buf.count('"dur"', pos, batch_end)
            need_dur_count = True

        _int = int
        _len = len
        t0_len = _len(ms[0][0])
        min_pair = min(ms)
        max_pair = max(ms)
        if _len(min_pair[0]) == t0_len and _len(max_pair[0]) == t0_len and min_pair[0][0] != '0':
            bmin = _int(min_pair[0])
            bmax = _int(max_pair[0])
            if need_dur_count:
                dur_matched = sum(1 for _, d in ms if d)
                if dur_matched != dur_present:
                    return -1
            if dur_present:
                cur_max = self._batch_analyzer.max_ts
                if cur_max is None or bmax > cur_max:
                    cur_max = bmax
                thresh = cur_max - 9999
                thresh_s = str(thresh).zfill(t0_len) if thresh > 0 else ''
                cands = [(t, d) for t, d in ms if t > thresh_s or _len(d) > 4 or _len(t) != t0_len]
                for ts_s, dur_s in cands:
                    if _len(ts_s) != t0_len:
                        return -1
                    if dur_s:
                        if _len(dur_s) > 1 and dur_s[0] == '0':
                            return -1
                        ev_end = _int(ts_s) + _int(dur_s)
                        if ev_end > bmax:
                            bmax = ev_end
            elif any(_len(t) != t0_len for t, _ in ms):
                return -1
        else:
            bmin = None
            bmax = None
            dur_matched = 0
            for ts_s, dur_s in ms:
                if _len(ts_s) > 1 and ts_s[0] == '0':
                    return -1
                tv = _int(ts_s)
                if dur_s:
                    dur_matched += 1
                    if _len(dur_s) > 1 and dur_s[0] == '0':
                        return -1
                if tv > 0:
                    if bmin is None or tv < bmin:
                        bmin = tv
                    ev_end = tv + _int(dur_s) if dur_s else tv
                    if bmax is None or ev_end > bmax:
                        bmax = ev_end
            if need_dur_count and dur_matched != dur_present:
                return -1

        raw_decode = self._decoder.raw_decode
        on_event = self._on_event
        sep_skip = len(sep) - 1
        rel_re = self._relevant_name_spaced_re if is_spaced else self._relevant_name_compact_re
        rel_decoded = 0
        last_ev_end = -1
        for m in rel_re.finditer(buf, pos, batch_end):
            ms_pos = m.start()
            if ms_pos < last_ev_end:
                continue
            ev_start = buf.rfind(sep, pos, ms_pos)
            ev_start = (ev_start + sep_skip) if ev_start != -1 else pos
            ev, last_ev_end = raw_decode(buf, ev_start)
            on_event(ev)
            rel_decoded += 1

        self._batch_analyzer._feed_skipped_batch(n_ev - rel_decoded, bmin, bmax)
        return last_sep + sep_skip

    def feed(self, text):
        if not text:
            return
        self._buf = text if not self._buf else self._buf + text
        self._drain(final=False)

    def finish(self):
        self._drain(final=True)
        if self._state != self._STATE_DONE:
            raise json.JSONDecodeError('Unexpected end of JSON trace', self._buf, self._pos)

    def _drain(self, final):
        buf = self._buf
        pos = self._pos
        buf_len = len(buf)
        state = self._state
        raw_decode = self._decoder.raw_decode
        on_event = self._on_event
        on_skipped_event = self._on_skipped_event
        relevant_re = self._relevant_re
        relevant_search = relevant_re.search if relevant_re is not None else None
        batch_analyzer = self._batch_analyzer
        ws_match = _WHITESPACE_RE.match

        while True:
            if pos < buf_len and buf[pos] in ' \t\n\r':
                pos = ws_match(buf, pos).end()

            if state == self._STATE_ARRAY_ELEM:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError('Expecting value', buf, pos)
                    break
                ch = buf[pos]
                if ch == '{' and relevant_search is not None:
                    if batch_analyzer is not None and self._detected_sep is not None:
                        next_pos = self._try_skip_clean_batch(buf, pos, buf_len)
                        if next_pos != -1:
                            pos = next_pos
                            continue
                    end = _find_json_object_end(buf, pos)
                    if end == -1:
                        if not final:
                            break
                    elif end > pos:
                        raw_obj = buf[pos:end]
                        if (
                            '\\u' not in raw_obj
                            and relevant_search(raw_obj) is None
                            and _TRAILING_COMMA_RE.search(raw_obj) is None
                        ):
                            first_brace = raw_obj.find('{', 1)
                            ts_ok, ts_val = _extract_top_level_number(raw_obj, '"ts"', first_brace)
                            if ts_ok:
                                dur_ok, dur_val = _extract_top_level_number(raw_obj, '"dur"', first_brace)
                                if dur_ok:
                                    obj_end = end
                                    pos = end
                                    on_skipped_event(ts_val, dur_val)
                                    if pos < buf_len and buf[pos] in ' \t\n\r':
                                        pos = ws_match(buf, pos).end()
                                    if pos < buf_len:
                                        sep = buf[pos]
                                        if sep == ',':
                                            pos += 1
                                            if self._detected_sep is None and batch_analyzer is not None:
                                                next_ws = ws_match(buf, pos).end() if (pos < buf_len and buf[pos] in ' \t\n\r') else pos
                                                if next_ws < buf_len and buf[next_ws] == '{':
                                                    cand_sep = buf[obj_end - 1 : next_ws + 1]
                                                    if len(cand_sep) <= 8:
                                                        self._detected_sep = cand_sep
                                            continue
                                        if sep == ']':
                                            pos += 1
                                            state = self._STATE_OBJ_AFTER_VALUE if self._root_is_object else self._STATE_DONE
                                            continue
                                        raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)
                                    state = self._STATE_ARRAY_AFTER_ELEM
                                    if final:
                                        raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)
                                    break
                try:
                    val, end = raw_decode(buf, pos)
                except json.JSONDecodeError:
                    if final:
                        raise
                    break
                if not final and ch not in '{"[' and (end == buf_len or buf[end] in '.eE+-'):
                    break
                obj_end = end
                pos = end
                on_event(val)
                if pos < buf_len and buf[pos] in ' \t\n\r':
                    pos = ws_match(buf, pos).end()
                if pos < buf_len:
                    sep = buf[pos]
                    if sep == ',':
                        pos += 1
                        if ch == '{' and self._detected_sep is None and batch_analyzer is not None:
                            next_ws = ws_match(buf, pos).end() if (pos < buf_len and buf[pos] in ' \t\n\r') else pos
                            if next_ws < buf_len and buf[next_ws] == '{':
                                cand_sep = buf[obj_end - 1 : next_ws + 1]
                                if len(cand_sep) <= 8:
                                    self._detected_sep = cand_sep
                        continue
                    if sep == ']':
                        pos += 1
                        state = self._STATE_OBJ_AFTER_VALUE if self._root_is_object else self._STATE_DONE
                        continue
                    raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)
                state = self._STATE_ARRAY_AFTER_ELEM
                if final:
                    raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)
                break

            if state == self._STATE_ARRAY_AFTER_ELEM:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)
                    break
                ch = buf[pos]
                if ch == ',':
                    pos += 1
                    state = self._STATE_ARRAY_ELEM
                    continue
                if ch == ']':
                    pos += 1
                    state = self._STATE_OBJ_AFTER_VALUE if self._root_is_object else self._STATE_DONE
                    continue
                raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)

            if state == self._STATE_ARRAY_FIRST:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError('Expecting value', buf, pos)
                    break
                if buf[pos] == ']':
                    pos += 1
                    state = self._STATE_OBJ_AFTER_VALUE if self._root_is_object else self._STATE_DONE
                    continue
                state = self._STATE_ARRAY_ELEM
                continue

            if state == self._STATE_ROOT:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError('Expecting value', buf, pos)
                    break
                ch = buf[pos]
                if ch == '[':
                    pos += 1
                    self._root_is_object = False
                    state = self._STATE_ARRAY_FIRST
                    continue
                if ch == '{':
                    pos += 1
                    self._root_is_object = True
                    state = self._STATE_OBJ_FIRST
                    continue
                try:
                    _, end = raw_decode(buf, pos)
                except json.JSONDecodeError:
                    if final:
                        raise
                    break
                if not final and ch not in '{"[' and (end == buf_len or buf[end] in '.eE+-'):
                    break
                pos = end
                state = self._STATE_DONE
                continue

            if state == self._STATE_OBJ_FIRST:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError('Expecting property name enclosed in double quotes', buf, pos)
                    break
                ch = buf[pos]
                if ch == '}':
                    pos += 1
                    state = self._STATE_DONE
                    continue
                if ch != '"':
                    raise json.JSONDecodeError('Expecting property name enclosed in double quotes', buf, pos)
                try:
                    key, end = raw_decode(buf, pos)
                except json.JSONDecodeError:
                    if final:
                        raise
                    break
                pos = end
                self._current_key = key
                state = self._STATE_OBJ_COLON
                continue

            if state == self._STATE_OBJ_KEY:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError('Expecting property name enclosed in double quotes', buf, pos)
                    break
                if buf[pos] != '"':
                    raise json.JSONDecodeError('Expecting property name enclosed in double quotes', buf, pos)
                try:
                    key, end = raw_decode(buf, pos)
                except json.JSONDecodeError:
                    if final:
                        raise
                    break
                pos = end
                self._current_key = key
                state = self._STATE_OBJ_COLON
                continue

            if state == self._STATE_OBJ_COLON:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError("Expecting ':' delimiter", buf, pos)
                    break
                if buf[pos] != ':':
                    raise json.JSONDecodeError("Expecting ':' delimiter", buf, pos)
                pos += 1
                state = self._STATE_OBJ_VALUE
                continue

            if state == self._STATE_OBJ_VALUE:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError('Expecting value', buf, pos)
                    break
                ch = buf[pos]
                if self._current_key == 'traceEvents' and ch == '[':
                    pos += 1
                    state = self._STATE_ARRAY_FIRST
                    continue
                try:
                    _, end = raw_decode(buf, pos)
                except json.JSONDecodeError:
                    if final:
                        raise
                    break
                if not final and ch not in '{"[' and (end == buf_len or buf[end] in '.eE+-'):
                    break
                pos = end
                state = self._STATE_OBJ_AFTER_VALUE
                continue

            if state == self._STATE_OBJ_AFTER_VALUE:
                if pos >= buf_len:
                    if final:
                        raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)
                    break
                ch = buf[pos]
                if ch == ',':
                    pos += 1
                    state = self._STATE_OBJ_KEY
                    continue
                if ch == '}':
                    pos += 1
                    state = self._STATE_DONE
                    continue
                raise json.JSONDecodeError("Expecting ',' delimiter", buf, pos)

            if state == self._STATE_DONE:
                if pos < buf_len:
                    raise json.JSONDecodeError('Extra data', buf, pos)
                break

        self._state = state
        if pos >= buf_len:
            self._buf = ''
            self._pos = 0
        elif pos > 0:
            self._buf = buf[pos:]
            self._pos = 0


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


class _TraceAnalyzer:
    """Incremental accumulator for Core Web Vitals, long tasks (>50ms), and trace metadata."""

    def __init__(self):
        self.event_count = 0
        self.min_ts = None
        self.max_ts = None

        self.main_frames = set()
        self.main_threads = set()  # (pid, tid) of CrRendererMain
        self.nav_starts_by_id = {}  # navigationId -> ts
        self.nav_starts = []  # list of (ts, frame_id, nav_id, is_main)

        self.fcp_candidates = []  # (ts, frame_id, nav_id, is_main)
        self.lcp_candidates = []  # (ts, frame_id, nav_id, candidate_index, is_main)
        self.layout_shifts = []  # (ts, score)
        self.interaction_durations = {}  # interactionId -> max duration_ms
        self.doc_requests = {}  # requestId -> (ts, frame_id, url)
        self.ttfb_candidates = []  # (ts, frame_id, ttfb_ms)
        self.run_tasks = []  # (pid, tid, ts, dur)

    def feed_skipped_event(self, ts=None, dur=None):
        self.event_count += 1
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            if self.min_ts is None or ts < self.min_ts:
                self.min_ts = ts
            end_ts = ts + (dur or 0) if isinstance(dur, (int, float)) and not isinstance(dur, bool) else ts
            if self.max_ts is None or end_ts > self.max_ts:
                self.max_ts = end_ts

    def _feed_skipped_batch(self, count, min_ts, max_ts):
        self.event_count += count
        if min_ts is not None and (self.min_ts is None or min_ts < self.min_ts):
            self.min_ts = min_ts
        if max_ts is not None and (self.max_ts is None or max_ts > self.max_ts):
            self.max_ts = max_ts

    def feed_event(self, ev):
        self.event_count += 1
        if not isinstance(ev, dict):
            return

        ts = ev.get('ts')
        ts_valid = isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0
        if ts_valid:
            if self.min_ts is None or ts < self.min_ts:
                self.min_ts = ts
            dur = ev.get('dur')
            end_ts = ts + (dur or 0) if isinstance(dur, (int, float)) else ts
            if self.max_ts is None or end_ts > self.max_ts:
                self.max_ts = end_ts

        name = ev.get('name')
        if name not in _RELEVANT_EVENT_NAMES:
            return

        ph = ev.get('ph')
        if name == 'RunTask':
            if ph == 'X':
                dur = ev.get('dur')
                if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > LONG_TASK_THRESHOLD_US:
                    if ts_valid:
                        self.run_tasks.append((ev.get('pid'), ev.get('tid'), float(ts), float(dur)))
            return

        raw_args = ev.get('args')
        args = raw_args if isinstance(raw_args, dict) else {}

        if ph == 'M' and name == 'thread_name':
            if args.get('name') == 'CrRendererMain':
                self.main_threads.add((ev.get('pid'), ev.get('tid')))
            return

        raw_data = args.get('data')
        data = raw_data if isinstance(raw_data, dict) else {}

        if name == 'TracingStartedInBrowser':
            frames = data.get('frames')
            if isinstance(frames, list):
                for frame in frames:
                    if isinstance(frame, dict) and frame.get('frame') and not frame.get('parent'):
                        self.main_frames.add(frame['frame'])
            return

        if name == 'CommitLoad':
            if data.get('isMainFrame') or data.get('isOutermostMainFrame'):
                frame_id = data.get('frame') or args.get('frame')
                if frame_id:
                    self.main_frames.add(frame_id)
            return

        if name == 'navigationStart':
            if ts_valid:
                frame_id = args.get('frame') or data.get('frame')
                nav_id = data.get('navigationId')
                is_main = data.get('isLoadingMainFrame')
                if is_main is None:
                    is_main = data.get('isOutermostMainFrame')
                if is_main is True and frame_id:
                    self.main_frames.add(frame_id)
                self.nav_starts.append((ts, frame_id, nav_id, is_main))
                if nav_id and (is_main is not False):
                    self.nav_starts_by_id[nav_id] = ts
            return

        if name in ('firstContentfulPaint', 'MarkFCP'):
            if ts_valid:
                frame_id = args.get('frame') or data.get('frame')
                nav_id = data.get('navigationId')
                is_main = data.get('isOutermostMainFrame', data.get('isMainFrame'))
                self.fcp_candidates.append((ts, frame_id, nav_id, is_main))
            return

        if name in ('largestContentfulPaint::Candidate', 'MarkLCPCandidate'):
            if ts_valid:
                frame_id = args.get('frame') or data.get('frame')
                nav_id = data.get('navigationId')
                is_main = data.get('isOutermostMainFrame', data.get('isMainFrame'))
                cand_idx = data.get('candidateIndex', 0)
                self.lcp_candidates.append((ts, frame_id, nav_id, cand_idx, is_main))
            return

        if name == 'LayoutShift':
            if ts_valid:
                if data.get('had_recent_input'):
                    return
                if data.get('is_main_frame') is False:
                    return
                score = data.get('score')
                if isinstance(score, (int, float)) and not isinstance(score, bool) and score > 0:
                    self.layout_shifts.append((ts, float(score)))
            return

        if name == 'EventTiming':
            interaction_id = data.get('interactionId')
            if isinstance(interaction_id, int) and not isinstance(interaction_id, bool) and interaction_id > 0:
                duration_ms = data.get('duration')
                if not isinstance(duration_ms, (int, float)) or isinstance(duration_ms, bool):
                    dur = ev.get('dur')
                    duration_ms = (dur / 1000.0) if isinstance(dur, (int, float)) and not isinstance(dur, bool) else None
                if duration_ms is not None and duration_ms >= 0:
                    prev = self.interaction_durations.get(interaction_id, 0.0)
                    if duration_ms > prev:
                        self.interaction_durations[interaction_id] = float(duration_ms)
            return

        if name == 'ResourceSendRequest':
            req_id = data.get('requestId')
            if req_id and ts_valid:
                self.doc_requests[req_id] = (ts, data.get('frame'), data.get('url', ''))
            return

        if name == 'ResourceReceiveResponse':
            if ts_valid:
                req_id = data.get('requestId')
                mime = (data.get('mimeType') or '').lower()
                frame_id = data.get('frame') or (self.doc_requests.get(req_id)[1] if req_id in self.doc_requests else None)
                if mime == 'text/html' or (frame_id and frame_id in self.main_frames and not mime):
                    timing = data.get('timing') if isinstance(data.get('timing'), dict) else None
                    ttfb_ms = None
                    if timing is not None:
                        hdr = timing.get('receiveHeadersStart')
                        if not isinstance(hdr, (int, float)) or hdr < 0:
                            hdr = timing.get('receiveHeadersEnd')
                        if isinstance(hdr, (int, float)) and hdr >= 0:
                            ttfb_ms = float(hdr)
                    self.ttfb_candidates.append((ts, frame_id, ttfb_ms))

    def finalize(self):
        main_frames = self.main_frames
        nav_starts = self.nav_starts
        nav_starts_by_id = self.nav_starts_by_id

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
        main_fcp = [c for c in self.fcp_candidates if _is_main_frame_event(c[1], c[3])]
        if main_fcp:
            ts, frame_id, nav_id, _ = main_fcp[-1]
            nav_ts = _find_nav_start(ts, frame_id, nav_id)
            if nav_ts is not None and ts >= nav_ts:
                fcp_ms = _round_ms((ts - nav_ts) / 1000.0)

        # LCP: latest candidate for the latest main-frame navigation
        lcp_ms = None
        main_lcp = [c for c in self.lcp_candidates if _is_main_frame_event(c[1], c[4])]
        if main_lcp:
            ts, frame_id, nav_id, _, _ = sorted(main_lcp, key=lambda item: (item[0], item[3]))[-1]
            nav_ts = _find_nav_start(ts, frame_id, nav_id)
            if nav_ts is not None and ts >= nav_ts:
                lcp_ms = _round_ms((ts - nav_ts) / 1000.0)

        # TTFB: main-frame HTML document response timing
        ttfb_ms = None
        main_ttfb = [c for c in self.ttfb_candidates if _is_main_frame_event(c[1], None)]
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

        cls_score = _compute_cls(self.layout_shifts)
        inp_ms = _compute_inp(self.interaction_durations)

        # Long tasks (> 50ms) on renderer main thread (or all RunTask if no thread_name metadata)
        if self.main_threads:
            filtered_tasks = [(ts, dur) for pid, tid, ts, dur in self.run_tasks if (pid, tid) in self.main_threads]
        else:
            filtered_tasks = [(ts, dur) for _, _, ts, dur in self.run_tasks]

        base_ts = self.min_ts if self.min_ts is not None else 0.0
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

        duration_ms = (
            _round_ms((self.max_ts - self.min_ts) / 1000.0)
            if (self.min_ts is not None and self.max_ts is not None and self.max_ts >= self.min_ts)
            else 0.0
        )

        return {
            'eventCount': self.event_count,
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


def analyze_trace_events(events):
    """Extract Core Web Vitals, long tasks (>50ms), and metadata from Chromium trace events."""
    analyzer = _TraceAnalyzer()
    for ev in events:
        analyzer.feed_event(ev)
    return analyzer.finalize()


def analyze_trace_file(path):
    """Stream-parse a saved Chromium trace (.json or .json.gz) and return its parsed summary."""
    file_path = Path(path)
    analyzer = _TraceAnalyzer()
    parser = _TraceJsonStreamParser(
        analyzer.feed_event,
        relevant_names=_RELEVANT_EVENT_NAMES,
        on_skipped_event=analyzer.feed_skipped_event,
    )
    utf8_decoder = codecs.getincrementaldecoder('utf-8')()
    opener = gzip.open if str(file_path).lower().endswith('.gz') else open
    with opener(file_path, 'rb') as fh:
        while True:
            chunk = fh.read(IO_READ_CHUNK_SIZE)
            if not chunk:
                break
            text = utf8_decoder.decode(chunk, final=False)
            if text:
                parser.feed(text)
    tail = utf8_decoder.decode(b'', final=True)
    if tail:
        parser.feed(tail)
    parser.finish()
    return analyzer.finalize()
