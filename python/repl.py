"""REPL cells on one owned tab: a namespace per tab that survives between cells, a CDP handle that cannot leave the tab,
compact accessibility state, dialog policy and per-session event routing.

This is a mistake guard (in-process AST checks and guarded CDP helpers), not an OS sandbox: it stops a cell from driving
another tab or the browser by accident. Tab ownership itself stays in the TypeScript controller, which only ever sends
this worker the target/session it owns.
"""
import ast
import base64
import builtins
import contextlib
import io
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import traceback
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ax  # noqa: E402  vendored from browser-use 1.0.12, never edited
from harness_paths import harness_home  # noqa: E402
from interception import CDP_RESOURCE_TYPES, CDP_RESOURCE_TYPES_BY_LOWER  # noqa: E402

OUTPUT_LIMIT = 1_000_000
PROGRESS_FLUSH_CHARS = 8192
PROGRESS_FLUSH_INTERVAL = 0.05
PAGE_TIMEOUT = 40.0
NETWORK_LIMIT = 256
NETWORK_HEADER_LIMIT = 64
NETWORK_HEADER_NAME_LIMIT = 256
NETWORK_HEADER_VALUE_LIMIT = 4096
NETWORK_BODY_DEFAULT_LIMIT = 65536
WS_CONNECTION_LIMIT = 64
WS_FRAME_LIMIT = 256
SSE_STREAM_LIMIT = 64
SSE_EVENT_LIMIT = 256
STREAM_PAYLOAD_STORE_LIMIT = 65536
STREAM_PAYLOAD_TAB_BYTES = WS_FRAME_LIMIT * STREAM_PAYLOAD_STORE_LIMIT
STREAM_PAYLOAD_DEFAULT_LIMIT = 4096
STREAM_LIST_DEFAULT_LIMIT = 100
WS_STATES = frozenset({"open", "closed", "error"})
WS_DIRECTIONS = frozenset({"sent", "received"})
WS_EVENTS = frozenset({
    "Network.webSocketCreated",
    "Network.webSocketWillSendHandshakeRequest",
    "Network.webSocketHandshakeResponseReceived",
    "Network.webSocketFrameSent",
    "Network.webSocketFrameReceived",
    "Network.webSocketFrameError",
    "Network.webSocketClosed",
})
STREAMING_ACTIVITY_EVENTS = frozenset({
    "Network.webSocketFrameSent",
    "Network.webSocketFrameReceived",
    "Network.webSocketFrameError",
    "Network.eventSourceMessageReceived",
})
SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key"})
NETWORK_DETAIL_ONLY_KEYS = frozenset({"requestHeaders", "responseHeaders", "childSession", "_seq", "_request_seq", "_response_seq"})
DOWNLOAD_STATES = frozenset({"inProgress", "completed", "canceled", "failed"})
_DOWNLOAD_UNSAFE_CHARS = re.compile(r'[<>:"|?*]')
_DOWNLOAD_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DOWNLOAD_FS_LOCK = threading.RLock()
_DOWNLOAD_NEXT_COUNTER = {}
CAPTURE_TIMEOUT = 4.0
CAPTURE_RETRY_TIMEOUT = 60.0
SETTLE_MS, ACTION_SETTLE_MS = 3000, 800
AX_POOL_WORKERS = 32
# A script that clicks, submits or navigates is an action too: a quarter of the real cells act this way.
JS_ACTION = re.compile(r"\.click\(|\.(?:requestS|s)ubmit\(|dispatchEvent\(|\blocation(?:\.href)?\s*=(?!=)|\blocation\.(?:assign|replace|reload)\(|\bhistory\.(?:back|forward|go)\(")

SESSION_ENDED = "Session with given id not found"
_CDP_DETACHED_NODE = re.compile(
    r"No node with given id found|Could not find (?:node|object) with given id|Node is detached from document",
    re.IGNORECASE,
)
_CDP_NO_LAYOUT = re.compile(
    r"Node does not have a layout object|Could not compute (?:content quads|box model)",
    re.IGNORECASE,
)


def _format_cdp_error(error):
    text = str(error)
    if text.startswith("{"):
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            parsed = None
        if isinstance(parsed, dict) and "code" in parsed:
            return f'CDP {parsed["code"]}: {parsed.get("message")}'
    return text
BLOCKED_MODULES = {"browser_harness", "websockets", "cdp_use", "socket", "subprocess", "ctypes", "importlib", "multiprocessing", "pty"}
BLOCKED_OS = {"system", "popen", "startfile", "execv", "execve", "execl", "execle", "execlp", "execlpe", "execvp", "execvpe",
              "spawnv", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnve", "spawnvp", "spawnvpe", "fork", "forkpty", "kill", "killpg",
              "posix_spawn", "posix_spawnp"}
BLOCKED_NAMES = {"_send", "__import__"}
BLOCKED_METHODS = {"Storage.getCookies", "Network.getAllCookies"}
READ_METHOD = re.compile(r"^[A-Za-z]+\.(get\w*|query\w*|describe\w*|resolve\w*|search\w*|captureScreenshot|printToPDF|enable|disable)$")
AX_MUTATING_METHODS = frozenset({"Input.dispatchMouseEvent", "Input.dispatchKeyEvent", "Input.insertText", "DOM.focus"})
AX_MUTATING_SCRIPTS = frozenset({ax.SELECT_JS, ax.DATE_JS})
CHILD_DOMAINS = ("Page", "Network", "DOM", "Runtime")
MAX_IFRAME_DEPTH = 8
CHILD_INIT_TIMEOUT = 3.0
CHILD_QUERY_TIMEOUT = 3.0
CHILD_PROBE_TIMEOUT = 1.5
CHILD_ID_STRIDE = 1_000_000
_PENDING_ATTACH_LIMIT = 64
ATTACH_POOL_WORKERS = 4


class Refused(Exception):
    """A cell the guard stops before it runs."""


def _called_from_cell():
    frame = sys._getframe(2)
    while frame is not None:
        filename = frame.f_code.co_filename
        if filename == __file__:
            return False
        if filename == "<cell>":
            return True
        frame = frame.f_back
    return False


def _guard_helper(fn, label):
    raw = getattr(fn, "_pi_raw_helper", fn)

    def guarded(*args, **kwargs):
        if _called_from_cell():
            raise Refused(f"refused: cell calls {label} directly; cells reach the browser only through the helpers and cdp()")
        return raw(*args, **kwargs)

    guarded._pi_raw_helper = raw
    return guarded


def check_code(code, namespace=None):
    """Refuse cells that import the transport or processes, or reach the daemon directly. Syntax errors pass: compiling reports them."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    nodes = list(ast.walk(tree))
    os_aliases = {"os"}
    if namespace:
        os_aliases.update(k for k, v in namespace.items() if v is os)
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os" and alias.asname:
                    os_aliases.add(alias.asname)
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in os_aliases:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in os_aliases:
                        os_aliases.add(target.id)
                        changed = True
    for node in nodes:
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
            if (node.module or "").split(".")[0] == "os":
                if any(alias.name == "*" for alias in node.names):
                    raise Refused("refused: cell imports os.*; cells cannot start processes")
                blocked = [alias.name for alias in node.names if alias.name in BLOCKED_OS]
                if blocked:
                    raise Refused(f"refused: cell imports os.{blocked[0]}; cells cannot start processes")
        for name in names:
            if name.split(".")[0] in BLOCKED_MODULES:
                raise Refused(f"refused: cell imports {name}; cells reach the browser only through the helpers and cdp()")
        if isinstance(node, ast.Name) and node.id in BLOCKED_NAMES:
            raise Refused(f"refused: cell uses {node.id}; cells reach the browser only through the helpers and cdp()")
        if isinstance(node, ast.Attribute) and (node.attr in BLOCKED_NAMES or (node.attr in BLOCKED_OS and isinstance(node.value, ast.Name) and node.value.id in os_aliases)):
            raise Refused(f"refused: cell uses {node.attr}; cells reach the browser only through the helpers and cdp()")


def _type_dispatch(helper, *args, **kwargs):
    """Dispatch `type(...)` to builtins.type for 1-arg or 3-arg class creation, otherwise to the tab helper."""
    if not kwargs:
        if len(args) == 1:
            return builtins.type(args[0])
        if len(args) == 3 and isinstance(args[0], str) and isinstance(args[1], tuple):
            return builtins.type(*args)
    return helper(*args, **kwargs)


def is_effect(method):
    """Whether a CDP method can change the page or the server. Reads and domain enables are not effects."""
    return READ_METHOD.match(method) is None


def _merge_headers(existing, incoming):
    if not isinstance(incoming, dict):
        return existing
    merged = dict(existing) if isinstance(existing, dict) else {}
    by_lower = {k.lower(): k for k in merged}
    for raw_name, raw_value in incoming.items():
        if not isinstance(raw_name, str) or not raw_name:
            continue
        name = raw_name[:NETWORK_HEADER_NAME_LIMIT]
        lower = name.lower()
        if lower not in by_lower and len(merged) >= NETWORK_HEADER_LIMIT:
            continue
        if lower in by_lower and by_lower[lower] != name:
            del merged[by_lower[lower]]
        merged[name] = "" if raw_value is None else str(raw_value)[:NETWORK_HEADER_VALUE_LIMIT]
        by_lower[lower] = name
    return merged


def _format_headers(headers, redact_sensitive=True):
    if not isinstance(headers, dict):
        return {}
    if not redact_sensitive:
        return dict(headers)
    return {name: "[redacted]" if name.lower() in SENSITIVE_HEADERS else value for name, value in headers.items()}


def _validate_request_id(request_id, helper_name):
    if not isinstance(request_id, str) or not 0 < len(request_id) <= 512:
        raise ValueError(f"{helper_name}(request_id, ...) requires a string of 1-512 characters")
    return request_id


def _validate_body_limit(limit, param_name, helper_name):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= OUTPUT_LIMIT:
        raise ValueError(f"{helper_name}({param_name}=...) must be an integer between 1 and {OUTPUT_LIMIT}")
    return limit


def _validate_finite_number(value, param_name, helper_name, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        requirement = "finite non-negative number (>= 0)" if allow_zero else "finite positive number (> 0)"
        raise ValueError(f"{helper_name}({param_name}=...) must be a {requirement}")
    if (value < 0) if allow_zero else (value <= 0):
        requirement = "finite non-negative number (>= 0)" if allow_zero else "finite positive number (> 0)"
        raise ValueError(f"{helper_name}({param_name}=...) must be a {requirement}")
    return float(value)


def downloads_dir():
    directory = harness_home() / "downloads"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def sanitize_download_filename(name):
    if not isinstance(name, str):
        return "download"
    cleaned = _DOWNLOAD_CTRL_CHARS.sub("", name)
    parts = [part for part in re.split(r"[/\\]+", cleaned) if part and part not in (".", "..")]
    base = parts[-1] if parts else ""
    while ".." in base:
        base = base.replace("..", "")
    base = _DOWNLOAD_UNSAFE_CHARS.sub("_", base).strip(" .")
    if not base or base in (".", ".."):
        return "download"
    if len(base) > 200:
        stem, suffix = os.path.splitext(base)
        suffix = suffix[:32]
        base = (stem[: 200 - len(suffix)].rstrip(" .") or "download") + suffix
    return base


def _unique_download_path(directory, suggested_filename, claimed=None):
    root = Path(directory).resolve()
    root_str = str(root)
    sanitized = sanitize_download_filename(suggested_filename)
    stem = Path(sanitized).stem or "download"
    suffix = Path(sanitized).suffix
    claimed_set = claimed or ()
    first = root / sanitized
    if first.parent != root:
        raise ValueError("download path escaped managed downloads directory")
    first_str = str(first)
    key = (root_str, stem, suffix)
    with _DOWNLOAD_FS_LOCK:
        if not os.path.lexists(first_str) and first_str not in claimed_set:
            return first
        counter = _DOWNLOAD_NEXT_COUNTER.get(key)
        if counter is None:
            prefix = f"{stem}-"
            prefix_len = len(prefix)
            suffix_len = len(suffix)
            min_len = prefix_len + suffix_len
            max_n = 0
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        name = entry.name
                        if len(name) > min_len and name.startswith(prefix) and (not suffix_len or name.endswith(suffix)):
                            middle = name[prefix_len: len(name) - suffix_len if suffix_len else None]
                            if middle.isascii() and middle.isdigit():
                                n = int(middle)
                                if n > max_n:
                                    max_n = n
            except FileNotFoundError:
                pass
            counter = max_n + 1
        while True:
            candidate = root / f"{stem}-{counter}{suffix}"
            if candidate.parent != root:
                raise ValueError("download path escaped managed downloads directory")
            candidate_str = str(candidate)
            if not os.path.lexists(candidate_str) and candidate_str not in claimed_set:
                _DOWNLOAD_NEXT_COUNTER[key] = counter + 1
                return candidate
            counter += 1


def apply_network_event(entries, event):
    method, params = event.get("method", ""), event.get("params") or {}
    rid = str(params.get("requestId", ""))
    if not rid:
        return
    entry = entries.setdefault(rid, {"requestId": rid, "method": "", "url": "", "resourceType": ""})
    if params.get("type"):
        entry["resourceType"] = params["type"]
    if method == "Network.requestWillBeSent":
        req = params.get("request") or {}
        entry.update(method=req.get("method", entry["method"]), url=req.get("url", entry["url"]))
        if isinstance(req.get("postData"), str):
            entry["postData"] = req["postData"][:4096]
        if isinstance(req.get("headers"), dict):
            entry["requestHeaders"] = _merge_headers(entry.get("requestHeaders"), req["headers"])
    elif method == "Network.requestWillBeSentExtraInfo":
        if isinstance(params.get("headers"), dict):
            entry["requestHeaders"] = _merge_headers(entry.get("requestHeaders"), params["headers"])
    elif method == "Network.responseReceived":
        resp = params.get("response") or {}
        entry.update(url=entry["url"] or resp.get("url", ""), status=resp.get("status"), mimeType=resp.get("mimeType", ""))
        if isinstance(resp.get("headers"), dict):
            entry["responseHeaders"] = _merge_headers(entry.get("responseHeaders"), resp["headers"])
    elif method == "Network.responseReceivedExtraInfo":
        if isinstance(params.get("headers"), dict):
            entry["responseHeaders"] = _merge_headers(entry.get("responseHeaders"), params["headers"])
    elif method == "Network.loadingFinished":
        entry["finished"] = True
        if "encodedDataLength" in params and params["encodedDataLength"] is not None:
            entry["encodedDataLength"] = params["encodedDataLength"]
    elif method == "Network.loadingFailed":
        entry["errorText"] = params.get("errorText", "loadingFailed")
    while len(entries) > NETWORK_LIMIT:
        entries.pop(next(iter(entries)))


class _StreamPayloads:
    """Retain payloads across all WebSocket and SSE queues within one tab budget."""

    def __init__(self):
        self._records = OrderedDict()
        self._bytes = 0

    def keep(self, record, key):
        if record[key]:
            size = sys.getsizeof(record[key])
            self._records[id(record)] = (record, key, size)
            self._bytes += size
        while self._bytes > STREAM_PAYLOAD_TAB_BYTES:
            _, (old, field, size) = self._records.popitem(last=False)
            old[field] = ""
            old["evicted"] = True
            self._bytes -= size

    def discard(self, record):
        entry = self._records.pop(id(record), None)
        if entry is not None:
            self._bytes -= entry[2]


def _append_stream_record(stream, record, items_key, dropped_key, payload_key, limit, payloads):
    items = stream[items_key]
    items.append(record)
    while len(items) > limit:
        payloads.discard(items.popleft())
        stream[dropped_key] += 1
    payloads.keep(record, payload_key)


def _evict_oldest_streams(entries, limit, items_key, payloads):
    while len(entries) > limit:
        for record in entries.pop(next(iter(entries)))[items_key]:
            payloads.discard(record)


def apply_websocket_event(entries, event, payloads):
    method, params = event.get("method", ""), event.get("params") or {}
    if method not in WS_EVENTS:
        return
    rid = str(params.get("requestId", ""))
    if not rid:
        return
    entry = entries.setdefault(rid, {
        "requestId": rid,
        "url": "",
        "state": "open",
        "status": None,
        "requestHeaders": {},
        "responseHeaders": {},
        "sentCount": 0,
        "receivedCount": 0,
        "droppedFrames": 0,
        "errorMessage": None,
        "nextSeq": 1,
        "frames": deque(),
    })
    if method == "Network.webSocketCreated":
        if isinstance(params.get("url"), str):
            entry["url"] = params["url"]
    elif method == "Network.webSocketWillSendHandshakeRequest":
        req = params.get("request") or {}
        if isinstance(req.get("headers"), dict):
            entry["requestHeaders"] = _merge_headers(entry.get("requestHeaders"), req["headers"])
    elif method == "Network.webSocketHandshakeResponseReceived":
        resp = params.get("response") or {}
        if "status" in resp:
            entry["status"] = resp.get("status")
        if isinstance(resp.get("requestHeaders"), dict):
            entry["requestHeaders"] = _merge_headers(entry.get("requestHeaders"), resp["requestHeaders"])
        if isinstance(resp.get("headers"), dict):
            entry["responseHeaders"] = _merge_headers(entry.get("responseHeaders"), resp["headers"])
    elif method in ("Network.webSocketFrameSent", "Network.webSocketFrameReceived"):
        direction = "sent" if method == "Network.webSocketFrameSent" else "received"
        if direction == "sent":
            entry["sentCount"] += 1
        else:
            entry["receivedCount"] += 1
        frame_obj = params.get("response") or {}
        raw_payload = frame_obj.get("payloadData")
        payload = raw_payload if isinstance(raw_payload, str) else ""
        seq = entry["nextSeq"]
        entry["nextSeq"] = seq + 1
        frame = {
            "seq": seq,
            "direction": direction,
            "opcode": frame_obj.get("opcode"),
            "timestamp": params.get("timestamp"),
            "payloadData": payload[:STREAM_PAYLOAD_STORE_LIMIT],
            "totalLength": len(payload),
            "evicted": False,
        }
        _append_stream_record(entry, frame, "frames", "droppedFrames", "payloadData", WS_FRAME_LIMIT, payloads)
    elif method == "Network.webSocketFrameError":
        entry["state"] = "error"
        raw_err = params.get("errorMessage")
        entry["errorMessage"] = raw_err if isinstance(raw_err, str) and raw_err else "webSocketFrameError"
    elif method == "Network.webSocketClosed":
        entry["state"] = "closed"
    _evict_oldest_streams(entries, WS_CONNECTION_LIMIT, "frames", payloads)


def _ensure_sse_stream(entries, rid):
    return entries.setdefault(rid, {
        "requestId": rid,
        "url": "",
        "state": "open",
        "status": None,
        "droppedEvents": 0,
        "errorMessage": None,
        "events": deque(),
    })


def _enrich_sse_stream(stream, rid, network_entries):
    if network_entries is not None:
        net_entry = network_entries.get(rid)
        if isinstance(net_entry, dict):
            if not stream["url"] and isinstance(net_entry.get("url"), str):
                stream["url"] = net_entry["url"]
            if stream["status"] is None and net_entry.get("status") is not None:
                stream["status"] = net_entry["status"]


def apply_sse_event(entries, event, next_seq_fn, payloads, network_entries=None):
    method, params = event.get("method", ""), event.get("params") or {}
    rid = str(params.get("requestId", ""))
    if not rid:
        return
    if method == "Network.requestWillBeSent":
        if params.get("type") != "EventSource" and rid not in entries:
            return
        req = params.get("request") or {}
        stream = _ensure_sse_stream(entries, rid)
        if isinstance(req.get("url"), str) and req["url"]:
            stream["url"] = req["url"]
    elif method == "Network.responseReceived":
        if params.get("type") != "EventSource" and rid not in entries:
            return
        resp = params.get("response") or {}
        stream = _ensure_sse_stream(entries, rid)
        if not stream["url"] and isinstance(resp.get("url"), str) and resp["url"]:
            stream["url"] = resp["url"]
        if "status" in resp:
            stream["status"] = resp.get("status")
    elif method == "Network.eventSourceMessageReceived":
        stream = _ensure_sse_stream(entries, rid)
        _enrich_sse_stream(stream, rid, network_entries)
        raw_data = params.get("data")
        data = raw_data if isinstance(raw_data, str) else ""
        event_name = params.get("eventName")
        event_id = params.get("eventId")
        message = {
            "seq": next_seq_fn(),
            "eventName": event_name if isinstance(event_name, str) else "",
            "eventId": event_id if isinstance(event_id, str) else "",
            "timestamp": params.get("timestamp"),
            "data": data[:STREAM_PAYLOAD_STORE_LIMIT],
            "totalLength": len(data),
            "evicted": False,
        }
        _append_stream_record(stream, message, "events", "droppedEvents", "data", SSE_EVENT_LIMIT, payloads)
    elif method == "Network.loadingFinished":
        if rid not in entries:
            return
        entries[rid]["state"] = "closed"
    elif method == "Network.loadingFailed":
        if params.get("type") != "EventSource" and rid not in entries:
            return
        stream = _ensure_sse_stream(entries, rid)
        _enrich_sse_stream(stream, rid, network_entries)
        stream["state"] = "error"
        raw_err = params.get("errorText")
        if isinstance(raw_err, str) and raw_err:
            stream["errorMessage"] = raw_err
        elif params.get("canceled"):
            stream["errorMessage"] = "canceled"
        else:
            stream["errorMessage"] = "loadingFailed"
    else:
        return
    _evict_oldest_streams(entries, SSE_STREAM_LIMIT, "events", payloads)


def _validate_optional_filter_str(value, param_name, helper_name):
    if value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value) <= 512:
        raise ValueError(f"{helper_name}({param_name}=...) must be a string of 1-512 characters")
    return value


def _validate_optional_since(value, helper_name):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{helper_name}(since=...) must be a non-negative integer")
    return value


_UNSET = object()
CDP_RESOURCE_TYPES_LIST = ", ".join(sorted(CDP_RESOURCE_TYPES))


def _normalize_resource_type(value, param_name, helper_name):
    if value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value) <= 512:
        raise ValueError(f"{helper_name}({param_name}=...) must be a string of 1-512 characters")
    canonical = CDP_RESOURCE_TYPES_BY_LOWER.get(value.lower())
    if canonical is None:
        raise ValueError(f"{helper_name}({param_name}=...) must be a valid CDP resource type; one of: {CDP_RESOURCE_TYPES_LIST}")
    return canonical


def _public_network_entry(entry):
    return {k: v for k, v in entry.items() if k not in NETWORK_DETAIL_ONLY_KEYS}


def _validate_network_wait_args(helper_name, *, url_or_predicate, timeout, method, resource_type, action, status=_UNSET, include_body=_UNSET, max_body=_UNSET):
    _validate_finite_number(timeout, "timeout", helper_name)
    if url_or_predicate is not None:
        if isinstance(url_or_predicate, str):
            if not 0 < len(url_or_predicate) <= 512:
                raise ValueError(f"{helper_name}(url_or_predicate=...) string must be 1-512 characters")
        elif isinstance(url_or_predicate, re.Pattern):
            if not isinstance(url_or_predicate.pattern, str):
                raise ValueError(f"{helper_name}(url_or_predicate=...) regex pattern must be a str pattern")
        elif not callable(url_or_predicate):
            raise ValueError(f"{helper_name}(url_or_predicate=...) must be a string, compiled regex, callable, or None")
    _validate_optional_filter_str(method, "method", helper_name)
    canonical_resource_type = _normalize_resource_type(resource_type, "resource_type", helper_name)
    if action is not None and not callable(action):
        raise ValueError(f"{helper_name}(action=...) must be callable or None")
    if status is not _UNSET and status is not None:
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise ValueError(f"{helper_name}(status=...) must be an HTTP status, 100-599")
    if include_body is not _UNSET and not isinstance(include_body, bool):
        raise ValueError(f"{helper_name}(include_body=...) must be a boolean")
    if max_body is not _UNSET:
        _validate_body_limit(max_body, "max_body", helper_name)
    return canonical_resource_type


def _match_url_or_predicate(url_or_predicate, snapshot):
    if url_or_predicate is None:
        return True
    if isinstance(url_or_predicate, str):
        return url_or_predicate in snapshot.get("url", "")
    if isinstance(url_or_predicate, re.Pattern):
        return bool(url_or_predicate.search(snapshot.get("url", "")))
    return bool(url_or_predicate(dict(snapshot)))


def _wait_suffix(url_or_predicate):
    if isinstance(url_or_predicate, str):
        return f" matching {url_or_predicate!r}"
    if isinstance(url_or_predicate, re.Pattern):
        return f" matching /{url_or_predicate.pattern}/"
    return ""


def network_filter(criteria):
    unknown = set(criteria) - {"method", "urlContains", "resourceType", "status"}
    if unknown:
        raise ValueError(f"network() takes method, urlContains, resourceType, status; got {sorted(unknown)[0]}")
    for key in ("method", "urlContains"):
        if key in criteria and (not isinstance(criteria[key], str) or not 0 < len(criteria[key]) <= 512):
            raise ValueError(f"network({key}=...) must be a string of 1-512 characters")
    if "resourceType" in criteria:
        if criteria["resourceType"] is None:
            raise ValueError("network(resourceType=...) must be a string of 1-512 characters")
        criteria["resourceType"] = _normalize_resource_type(criteria["resourceType"], "resourceType", "network")
    status = criteria.get("status")
    if status is not None and (isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599):
        raise ValueError("network(status=...) must be an HTTP status, 100-599")
    return criteria


def page_url(value):
    if value == "about:blank":
        return value
    u = urlparse(value) if isinstance(value, str) and len(value) <= 8192 else None
    if u is None or u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
        raise ValueError("goto() takes an http(s) URL without credentials, up to 8192 characters, or about:blank")
    return value


VIEWPORT_MAX = 16384
SCALE_FACTOR_MAX = 10.0
USER_AGENT_MAX = 2048
EXTRA_HEADERS_MAX = 32
TIMEZONE_MAX = 128
LOCALE_MAX = 128
COLOR_SCHEMES = frozenset({"light", "dark", "no-preference"})
REDUCED_MOTIONS = frozenset({"reduce", "no-preference"})
FORCED_COLORS = frozenset({"active", "none"})
CONTRASTS = frozenset({"more", "less", "custom", "no-preference"})
MEDIA_TYPES = frozenset({"screen", "print", ""})
CONNECTION_TYPES = frozenset({"none", "cellular2g", "cellular3g", "cellular4g", "bluetooth", "ethernet", "wifi", "wimax", "other"})
NETWORK_PRESETS = {
    "online": {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
    "offline": {"offline": True, "latency": 0, "downloadThroughput": 0, "uploadThroughput": 0},
    "slow-3g": {"offline": False, "latency": 2000, "downloadThroughput": 500 * 1024 / 8, "uploadThroughput": 500 * 1024 / 8},
    "fast-3g": {"offline": False, "latency": 562.5, "downloadThroughput": 1.6 * 1024 * 1024 / 8, "uploadThroughput": 750 * 1024 / 8},
    "4g": {"offline": False, "latency": 170, "downloadThroughput": 9 * 1024 * 1024 / 8, "uploadThroughput": 9 * 1024 * 1024 / 8},
}
_MEDIA_KEYS = ("media", "color_scheme", "reduced_motion", "forced_colors", "contrast")
_MEDIA_FEATURES = (
    ("color_scheme", "prefers-color-scheme"),
    ("reduced_motion", "prefers-reduced-motion"),
    ("forced_colors", "forced-colors"),
    ("contrast", "prefers-contrast"),
)


def _finite_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _positive_int(value, limit=VIEWPORT_MAX):
    return not isinstance(value, bool) and isinstance(value, int) and 1 <= value <= limit


def validate_viewport(width=None, height=None, device_scale_factor=_UNSET, mobile=_UNSET, reset=False):
    if not isinstance(reset, bool):
        raise ValueError("resize(reset=...) must be a boolean")
    if reset:
        if width is not None or height is not None or device_scale_factor is not _UNSET or mobile is not _UNSET:
            raise ValueError("resize(reset=True) cannot be combined with width or height")
        return {"reset": True}
    if width is None and height is None and device_scale_factor is _UNSET and mobile is _UNSET:
        return {}
    if device_scale_factor is _UNSET:
        device_scale_factor = 1
    if mobile is _UNSET:
        mobile = False
    if not _positive_int(width) or not _positive_int(height):
        raise ValueError(f"resize(width, height, ...) requires positive integer width and height (1..{VIEWPORT_MAX}), or reset=True")
    if not _finite_number(device_scale_factor) or not 0 < device_scale_factor <= SCALE_FACTOR_MAX:
        raise ValueError(f"resize(device_scale_factor=...) must be a finite number in (0, {int(SCALE_FACTOR_MAX)}]")
    if not isinstance(mobile, bool):
        raise ValueError("resize(mobile=...) must be a boolean")
    return {"width": width, "height": height, "deviceScaleFactor": device_scale_factor, "mobile": mobile}


def validate_viewport_dict(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("viewport must be an object with width and height")
    unknown = set(value) - {"width", "height", "deviceScaleFactor", "mobile"}
    if unknown:
        raise ValueError(f"viewport has unknown field {sorted(unknown)[0]!r}")
    return validate_viewport(
        width=value.get("width"),
        height=value.get("height"),
        device_scale_factor=value.get("deviceScaleFactor", 1),
        mobile=value.get("mobile", False),
    )


def _validate_network(value):
    if isinstance(value, str):
        if value not in NETWORK_PRESETS:
            raise ValueError(f"emulate(network=...) preset must be one of {', '.join(NETWORK_PRESETS)}, or a dict")
        return value, dict(NETWORK_PRESETS[value])
    if not isinstance(value, dict):
        raise ValueError(f"emulate(network=...) must be one of {', '.join(NETWORK_PRESETS)}, or a dict")
    unknown = set(value) - {"offline", "latency", "downloadThroughput", "uploadThroughput", "connectionType"}
    if unknown:
        raise ValueError(f"emulate(network=...) has unknown key {sorted(unknown)[0]!r}")
    offline = value.get("offline", False)
    if not isinstance(offline, bool):
        raise ValueError("emulate(network={'offline': ...}) must be a boolean")
    latency = value.get("latency", 0)
    if not _finite_number(latency) or latency < 0:
        raise ValueError("emulate(network={'latency': ...}) must be a non-negative finite number")
    down = value.get("downloadThroughput", -1)
    if not _finite_number(down) or down < -1:
        raise ValueError("emulate(network={'downloadThroughput': ...}) must be a finite number >= -1")
    up = value.get("uploadThroughput", -1)
    if not _finite_number(up) or up < -1:
        raise ValueError("emulate(network={'uploadThroughput': ...}) must be a finite number >= -1")
    params = {"offline": offline, "latency": latency, "downloadThroughput": down, "uploadThroughput": up}
    if "connectionType" in value:
        conn = value["connectionType"]
        if not isinstance(conn, str) or conn not in CONNECTION_TYPES:
            raise ValueError(f"emulate(network={{'connectionType': ...}}) must be one of {', '.join(sorted(CONNECTION_TYPES))}")
        params["connectionType"] = conn
    return dict(params), params


def _validate_geolocation(value):
    if value is False:
        return False
    if not isinstance(value, dict):
        raise ValueError("emulate(geolocation=...) must be a dict with latitude and longitude (or False to clear)")
    unknown = set(value) - {"latitude", "longitude", "accuracy"}
    if unknown:
        raise ValueError(f"emulate(geolocation=...) has unknown key {sorted(unknown)[0]!r}")
    lat, lon = value.get("latitude"), value.get("longitude")
    if not _finite_number(lat) or not -90 <= lat <= 90:
        raise ValueError("emulate(geolocation={'latitude': ...}) must be a finite number in [-90, 90]")
    if not _finite_number(lon) or not -180 <= lon <= 180:
        raise ValueError("emulate(geolocation={'longitude': ...}) must be a finite number in [-180, 180]")
    accuracy = value.get("accuracy", 1.0)
    if not _finite_number(accuracy) or accuracy <= 0:
        raise ValueError("emulate(geolocation={'accuracy': ...}) must be a positive finite number")
    return {"latitude": float(lat), "longitude": float(lon), "accuracy": float(accuracy)}


def _validate_extra_headers(value):
    if not isinstance(value, dict):
        raise ValueError(f"emulate(extra_headers=...) must be a dict of 0-{EXTRA_HEADERS_MAX} headers")
    if not value:
        return {}
    if len(value) > EXTRA_HEADERS_MAX:
        raise ValueError(f"emulate(extra_headers=...) must be a dict of 0-{EXTRA_HEADERS_MAX} headers")
    from interception import _validate_headers
    _validate_headers(value, "emulate(extra_headers=...)")
    return dict(value)


def _validate_bounded_emulation_str(value, param_name, max_len):
    if not isinstance(value, str) or len(value) > max_len or any(c in value for c in "\r\n\0"):
        raise ValueError(f"emulate({param_name}=...) must be a string up to {max_len} characters without CR/LF/NUL")
    return value


def validate_emulate_args(
    color_scheme=None,
    reduced_motion=None,
    forced_colors=None,
    contrast=None,
    media=None,
    network=None,
    cpu_throttling_rate=None,
    geolocation=None,
    user_agent=None,
    has_touch=None,
    extra_headers=None,
    timezone=None,
    locale=None,
    reset=False,
):
    if not isinstance(reset, bool):
        raise ValueError("emulate(reset=...) must be a boolean")
    supplied = any(v is not None for v in (
        color_scheme, reduced_motion, forced_colors, contrast, media,
        network, cpu_throttling_rate, geolocation, user_agent, has_touch,
        extra_headers, timezone, locale,
    ))
    if reset:
        if supplied:
            raise ValueError("emulate(reset=True) cannot be combined with other emulation options")
        return {"reset": True}
    if not supplied:
        return {}
    plan = {}
    if color_scheme is not None:
        if not isinstance(color_scheme, str) or color_scheme not in COLOR_SCHEMES:
            raise ValueError(f"emulate(color_scheme=...) must be one of {', '.join(sorted(COLOR_SCHEMES))}")
        plan["color_scheme"] = color_scheme
    if reduced_motion is not None:
        if not isinstance(reduced_motion, str) or reduced_motion not in REDUCED_MOTIONS:
            raise ValueError(f"emulate(reduced_motion=...) must be one of {', '.join(sorted(REDUCED_MOTIONS))}")
        plan["reduced_motion"] = reduced_motion
    if forced_colors is not None:
        if not isinstance(forced_colors, str) or forced_colors not in FORCED_COLORS:
            raise ValueError(f"emulate(forced_colors=...) must be one of {', '.join(sorted(FORCED_COLORS))}")
        plan["forced_colors"] = forced_colors
    if contrast is not None:
        if not isinstance(contrast, str) or contrast not in CONTRASTS:
            raise ValueError(f"emulate(contrast=...) must be one of {', '.join(sorted(CONTRASTS))}")
        plan["contrast"] = contrast
    if media is not None:
        if not isinstance(media, str) or media not in MEDIA_TYPES:
            raise ValueError("emulate(media=...) must be 'screen', 'print', or ''")
        plan["media"] = media
    if network is not None:
        plan["network"] = _validate_network(network)
    if cpu_throttling_rate is not None:
        if not _finite_number(cpu_throttling_rate) or cpu_throttling_rate < 1:
            raise ValueError("emulate(cpu_throttling_rate=...) must be a finite number >= 1")
        plan["cpu_throttling_rate"] = cpu_throttling_rate
    if geolocation is not None:
        plan["geolocation"] = _validate_geolocation(geolocation)
    if user_agent is not None:
        if not isinstance(user_agent, str) or len(user_agent) > USER_AGENT_MAX:
            raise ValueError(f"emulate(user_agent=...) must be a string up to {USER_AGENT_MAX} characters")
        plan["user_agent"] = user_agent
    if has_touch is not None:
        if not isinstance(has_touch, bool):
            raise ValueError("emulate(has_touch=...) must be a boolean")
        plan["has_touch"] = has_touch
    if extra_headers is not None:
        plan["extra_headers"] = _validate_extra_headers(extra_headers)
    if timezone is not None:
        plan["timezone"] = _validate_bounded_emulation_str(timezone, "timezone", TIMEZONE_MAX)
    if locale is not None:
        plan["locale"] = _validate_bounded_emulation_str(locale, "locale", LOCALE_MAX)
    return plan


SCREENSHOT_FORMATS = frozenset({"jpeg", "png", "webp"})
SCREENSHOT_EXTENSIONS = {"jpeg": "jpg", "png": "png", "webp": "webp"}
SCREENSHOT_MAX_WIDTH_MIN = 100
SCREENSHOT_MAX_WIDTH_MAX = 4096
SELECTOR_MAX = 4096

def validate_screenshot_args(
    full=False,
    max_width=1280,
    id=None,
    selector=None,
    format=None,
    quality=None,
    omit_background=False,
):
    if not isinstance(full, bool):
        raise ValueError("screenshot(full=...) must be a boolean")
    if isinstance(max_width, bool) or not isinstance(max_width, int) or not SCREENSHOT_MAX_WIDTH_MIN <= max_width <= SCREENSHOT_MAX_WIDTH_MAX:
        raise ValueError(f"screenshot(max_width=...) must be an integer in {SCREENSHOT_MAX_WIDTH_MIN}..{SCREENSHOT_MAX_WIDTH_MAX}")
    if id is not None and (isinstance(id, bool) or not isinstance(id, int) or id < 1):
        raise ValueError("screenshot(id=...) must be a positive integer")
    if selector is not None and (not isinstance(selector, str) or not selector.strip() or len(selector) > SELECTOR_MAX):
        raise ValueError(f"screenshot(selector=...) must be a non-empty string up to {SELECTOR_MAX} characters")
    if id is not None and selector is not None:
        raise ValueError("screenshot() accepts either id or selector, not both")
    if full and (id is not None or selector is not None):
        raise ValueError("screenshot(full=True) cannot be combined with id or selector")
    if not isinstance(omit_background, bool):
        raise ValueError("screenshot(omit_background=...) must be a boolean")
    if format is None:
        format = "png" if omit_background else "jpeg"
    elif omit_background and format == "jpeg":
        raise ValueError("screenshot(omit_background=True) needs format 'png' or 'webp': JPEG has no transparency")
    if not isinstance(format, str) or format not in SCREENSHOT_FORMATS:
        raise ValueError("screenshot(format=...) must be 'jpeg', 'png', or 'webp'")
    if quality is not None:
        if format == "png":
            raise ValueError("screenshot(quality=...) is not supported for png format")
        if isinstance(quality, bool) or not isinstance(quality, int) or not 0 <= quality <= 100:
            raise ValueError("screenshot(quality=...) must be an integer in 0..100")
    return {
        "full": full,
        "max_width": max_width,
        "id": id,
        "selector": selector,
        "format": format,
        "quality": quality,
        "omit_background": omit_background,
    }


def validate_scroll_args(dy=0, dx=0, id=None, selector=None, x=None, y=None):
    for name, value in (("dy", dy), ("dx", dx)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"scroll({name}=...) must be a finite number")
    if id is not None and (isinstance(id, bool) or not isinstance(id, int) or id < 1):
        raise ValueError("scroll(id=...) must be a positive integer")
    if selector is not None and (not isinstance(selector, str) or not selector.strip() or len(selector) > SELECTOR_MAX):
        raise ValueError(f"scroll(selector=...) must be a non-empty string up to {SELECTOR_MAX} characters")
    if (x is None) != (y is None):
        raise ValueError("scroll() requires both x and y when scrolling at coordinates")
    if x is not None:
        for name, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"scroll({name}=...) must be a finite number")
    targets = sum(bool(flag) for flag in (id is not None, selector is not None, x is not None))
    if targets > 1:
        raise ValueError("scroll() accepts at most one of id, selector, or (x, y)")
    if x is not None and float(dx) == 0.0 and float(dy) == 0.0:
        raise ValueError("scroll(x=..., y=...) requires a non-zero dy or dx")
    return {
        "dy": float(dy),
        "dx": float(dx),
        "id": id,
        "selector": selector,
        "x": float(x) if x is not None else None,
        "y": float(y) if y is not None else None,
    }


_SCROLL_CHAIN_COLLECT_JS = (
    "(startEl) => {"
    " const root = document.scrollingElement || document.documentElement || document.body;"
    " const chain = [];"
    " const seen = new Set();"
    " let hitCrossOriginIframe = false;"
    " if (startEl && startEl.tagName === 'IFRAME') {"
    "  try { if (!startEl.contentDocument) hitCrossOriginIframe = true; }"
    "  catch (_) { hitCrossOriginIframe = true; }"
    " }"
    " const isScrollable = (el) => {"
    "  const cs = typeof getComputedStyle === 'function' ? getComputedStyle(el) : null;"
    "  const ox = cs ? cs.overflowX : '';"
    "  const oy = cs ? cs.overflowY : '';"
    "  const canOverflow = /(auto|scroll|overlay)/.test(ox) || /(auto|scroll|overlay)/.test(oy);"
    "  return canOverflow || el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1 || el.scrollTop !== 0 || el.scrollLeft !== 0;"
    " };"
    " let cur = startEl;"
    " while (cur && cur.nodeType === 1) {"
    "  if (cur !== root && !seen.has(cur)) {"
    "   seen.add(cur);"
    "   if (isScrollable(cur)) {"
    "    chain.push({"
    "     x: Number(cur.scrollLeft) || 0,"
    "     y: Number(cur.scrollTop) || 0,"
    "     maxX: Math.max(0, (Number(cur.scrollWidth) || 0) - (Number(cur.clientWidth) || 0)),"
    "     maxY: Math.max(0, (Number(cur.scrollHeight) || 0) - (Number(cur.clientHeight) || 0)),"
    "     isWindow: false,"
    "    });"
    "   }"
    "  }"
    "  if (cur.parentElement) {"
    "   cur = cur.parentElement;"
    "  } else {"
    "   const rootNode = typeof cur.getRootNode === 'function' ? cur.getRootNode() : null;"
    "   cur = rootNode && rootNode.host ? rootNode.host : null;"
    "  }"
    " }"
    " const wx = typeof window.scrollX === 'number' ? window.scrollX : (root ? Number(root.scrollLeft) || 0 : 0);"
    " const wy = typeof window.scrollY === 'number' ? window.scrollY : (root ? Number(root.scrollTop) || 0 : 0);"
    " const wMaxX = root ? Math.max(0, (Number(root.scrollWidth) || 0) - (Number(root.clientWidth) || 0)) : 0;"
    " const wMaxY = root ? Math.max(0, (Number(root.scrollHeight) || 0) - (Number(root.clientHeight) || 0)) : 0;"
    " chain.push({ x: wx, y: wy, maxX: wMaxX, maxY: wMaxY, isWindow: true });"
    " return { chain, hitCrossOriginIframe, connected: !startEl || !!startEl.isConnected };"
    "}"
)

_SCROLL_RAF_WAIT_JS = (
    "await new Promise(r => {"
    " if (typeof requestAnimationFrame === 'function') requestAnimationFrame(() => r());"
    " else r();"
    "});"
)

_SCROLL_CHAIN_BEFORE_FN = f"function() {{ return ({_SCROLL_CHAIN_COLLECT_JS})(this); }}"
_SCROLL_CHAIN_AFTER_FN = f"async function() {{ {_SCROLL_RAF_WAIT_JS} return ({_SCROLL_CHAIN_COLLECT_JS})(this); }}"


def _valid_scroll_chain(snapshot):
    if not isinstance(snapshot, dict):
        return None
    chain = snapshot.get("chain")
    if not isinstance(chain, list) or not chain:
        return None
    cleaned = []
    for entry in chain:
        if not isinstance(entry, dict):
            return None
        coords = {}
        for key in ("x", "y", "maxX", "maxY"):
            val = entry.get(key)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                return None
            coords[key] = float(val)
        coords["isWindow"] = bool(entry.get("isWindow"))
        cleaned.append(coords)
    return cleaned


def _scroll_entry_delta(before_entry, after_entry):
    mx = after_entry["x"] - before_entry["x"]
    my = after_entry["y"] - before_entry["y"]
    if mx == 0:
        mx = 0
    if my == 0:
        my = 0
    return mx, my


def _summarize_scroll_probe(before, after, fdx, fdy):
    before_chain = _valid_scroll_chain(before)
    after_chain = _valid_scroll_chain(after)
    if before_chain is None or after_chain is None:
        return "(movement not measured)"

    connected = bool(after.get("connected", True))
    hit_xorigin = bool(before.get("hitCrossOriginIframe") or after.get("hitCrossOriginIframe"))

    if connected and len(before_chain) == len(after_chain):
        for b_entry, a_entry in zip(before_chain, after_chain):
            mx, my = _scroll_entry_delta(b_entry, a_entry)
            if mx != 0 or my != 0:
                return f"(moved dx={mx:g} dy={my:g}, scroll=({a_entry['x']:g}, {a_entry['y']:g}))"
    else:
        b_win = next((e for e in reversed(before_chain) if e["isWindow"]), None)
        a_win = next((e for e in reversed(after_chain) if e["isWindow"]), None)
        if b_win is not None and a_win is not None:
            mx, my = _scroll_entry_delta(b_win, a_win)
            if mx != 0 or my != 0:
                return f"(moved dx={mx:g} dy={my:g}, scroll=({a_win['x']:g}, {a_win['y']:g}))"
        if not connected:
            return "(target detached during scroll; movement not measured)"
        if hit_xorigin:
            return "(target is over a cross-origin iframe; movement not measured — use scroll(dy, id=...) for iframe containers)"
        return "(movement not measured)"

    if hit_xorigin:
        return "(target is over a cross-origin iframe; movement not measured — use scroll(dy, id=...) for iframe containers)"

    primary = next(
        (entry for entry in after_chain if entry["maxX"] > 0 or entry["maxY"] > 0),
        after_chain[0],
    )
    boundaries = []
    if fdy > 0 and primary["maxY"] > 0 and primary["y"] >= primary["maxY"] - 1:
        boundaries.append("bottom")
    elif fdy < 0 and primary["maxY"] > 0 and primary["y"] <= 1:
        boundaries.append("top")
    if fdx > 0 and primary["maxX"] > 0 and primary["x"] >= primary["maxX"] - 1:
        boundaries.append("right")
    elif fdx < 0 and primary["maxX"] > 0 and primary["x"] <= 1:
        boundaries.append("left")
    if boundaries:
        return f"(did not move; scroll=({primary['x']:g}, {primary['y']:g}); at {'/'.join(boundaries)} scroll boundary)"
    return f"(did not move; scroll=({primary['x']:g}, {primary['y']:g}); target may be at its scroll boundary or not scrollable)"


def validate_pdf_args(
    landscape=False,
    display_header_footer=False,
    print_background=False,
    scale=1.0,
    paper_width=None,
    paper_height=None,
    margin_top=None,
    margin_bottom=None,
    margin_left=None,
    margin_right=None,
    page_ranges=None,
    prefer_css_page_size=False,
):
    for name, value in (
        ("landscape", landscape),
        ("display_header_footer", display_header_footer),
        ("print_background", print_background),
        ("prefer_css_page_size", prefer_css_page_size),
    ):
        if not isinstance(value, bool):
            raise ValueError(f"pdf({name}=...) must be a boolean")
    if not _finite_number(scale) or not 0.1 <= scale <= 2.0:
        raise ValueError("pdf(scale=...) must be a finite number in [0.1, 2.0]")
    params = {
        "landscape": landscape,
        "displayHeaderFooter": display_header_footer,
        "printBackground": print_background,
        "scale": float(scale),
        "preferCSSPageSize": prefer_css_page_size,
    }
    for py_name, cdp_name in (("paper_width", "paperWidth"), ("paper_height", "paperHeight")):
        value = paper_width if py_name == "paper_width" else paper_height
        if value is not None:
            if not _finite_number(value) or value <= 0:
                raise ValueError(f"pdf({py_name}=...) must be a positive finite number")
            params[cdp_name] = float(value)
    for py_name, cdp_name, value in (
        ("margin_top", "marginTop", margin_top),
        ("margin_bottom", "marginBottom", margin_bottom),
        ("margin_left", "marginLeft", margin_left),
        ("margin_right", "marginRight", margin_right),
    ):
        if value is not None:
            if not _finite_number(value) or value < 0:
                raise ValueError(f"pdf({py_name}=...) must be a non-negative finite number")
            params[cdp_name] = float(value)
    if page_ranges is not None:
        if not isinstance(page_ranges, str) or len(page_ranges) > 256:
            raise ValueError("pdf(page_ranges=...) must be a string up to 256 characters")
        params["pageRanges"] = page_ranges
    return params


# The web names Browser.setPermission accepts. It adds one permission at a time;
# Browser.grantPermissions would reject every permission it does not list.
PERMISSION_NAMES = (
    "geolocation", "clipboard-read", "clipboard-write", "notifications", "camera", "microphone",
    "midi", "background-sync", "background-fetch", "periodic-background-sync",
    "ambient-light-sensor", "accelerometer", "gyroscope", "magnetometer", "payment-handler",
    "storage-access", "window-management", "local-fonts", "idle-detection", "screen-wake-lock",
    "system-wake-lock", "persistent-storage", "display-capture", "speaker-selection", "nfc",
    "keyboard-lock", "pointer-lock",
)
PERMISSION_ALIASES = {
    "midi-sysex": ({"name": "midi", "sysex": True},),
    "durable-storage": ({"name": "persistent-storage"},),
    "sensors": tuple({"name": name} for name in ("ambient-light-sensor", "accelerometer", "gyroscope", "magnetometer")),
}


def validate_permissions(permissions):
    if isinstance(permissions, str) or not isinstance(permissions, (list, tuple)) or not permissions:
        raise ValueError(
            "grant_permissions(permissions) requires a non-empty list of permission names, e.g. ['geolocation']"
        )
    requested = {}
    for item in permissions:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("grant_permissions(permissions) entries must be non-empty strings")
        name = item.strip()
        descriptors = PERMISSION_ALIASES.get(name) or (({"name": name},) if name in PERMISSION_NAMES else None)
        if descriptors is None:
            raise ValueError(
                f"Unsupported permission {item!r}; supported names include geolocation, clipboard-read, clipboard-write, notifications, camera, and microphone"
            )
        requested[name] = descriptors
    return requested


def validate_permission_origin(origin):
    if origin is None:
        return None
    if not isinstance(origin, str) or not origin.strip() or any(ch in origin for ch in "\r\n\0"):
        raise ValueError("grant_permissions(origin=...) must be a valid http(s) origin string")
    raw = origin.strip()
    parsed = urlparse(raw)
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError(f"grant_permissions(origin={origin!r}) has an invalid port") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"grant_permissions(origin={origin!r}) must be an http(s) origin without path, query, fragment, or credentials"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
KEYS = {"Enter": (13, "\r"), "Tab": (9, None), "Escape": (27, None), "Backspace": (8, None), "Delete": (46, None),
        "ArrowUp": (38, None), "ArrowDown": (40, None), "ArrowLeft": (37, None), "ArrowRight": (39, None),
        "Home": (36, None), "End": (35, None), "PageUp": (33, None), "PageDown": (34, None), "Space": (32, " ")}

# Tiny W3C WebMCP shim installed at document start only when navigator.modelContext is absent; never overrides native.
WEBMCP_SHIM_JS = r"""(() => {
  if (typeof navigator === "undefined" || navigator.modelContext) return;
  const KEY = Symbol.for("__pi_webmcp__");
  const tools = new Map();
  const add = (tool) => {
    if (!tool || typeof tool !== "object") throw new TypeError("WebMCP tool must be an object");
    const name = tool.name;
    if (typeof name !== "string" || !name) throw new TypeError("WebMCP tool requires a non-empty string name");
    if (typeof tool.execute !== "function") throw new TypeError(`WebMCP tool "${name}" requires an execute function`);
    const entry = {
      name,
      description: typeof tool.description === "string" ? tool.description : "",
      inputSchema: tool.inputSchema && typeof tool.inputSchema === "object" ? tool.inputSchema : {},
      execute: tool.execute,
    };
    tools.set(name, entry);
    return entry;
  };
  const mc = {
    registerTool(tool, options) {
      const entry = add(tool);
      const remove = () => { if (tools.get(entry.name) === entry) tools.delete(entry.name); };
      const signal = options && options.signal;
      if (signal && typeof signal.addEventListener === "function") {
        if (signal.aborted) remove();
        else signal.addEventListener("abort", remove, { once: true });
      }
      return { unregister: remove };
    },
    unregisterTool(name) { tools.delete(String(name)); },
    provideContext(context) {
      tools.clear();
      const list = Array.isArray(context) ? context : (context && Array.isArray(context.tools) ? context.tools : []);
      for (const tool of list) add(tool);
    },
    clearContext() { tools.clear(); },
  };
  Object.defineProperty(mc, KEY, {
    value: {
      list() {
        return Array.from(tools.values(), (t) => ({ name: t.name, description: t.description, inputSchema: t.inputSchema }));
      },
      async call(name, args) {
        if (!tools.has(name)) return { ok: false, kind: "unknown", available: Array.from(tools.keys()) };
        const tool = tools.get(name);
        const client = { requestUserInteraction: (cb) => (typeof cb === "function" ? Promise.resolve(cb()) : Promise.resolve()) };
        try {
          const raw = await tool.execute(args, client);
          const value = raw === undefined ? null : JSON.parse(JSON.stringify(raw));
          return { ok: true, value };
        } catch (err) {
          return { ok: false, kind: "tool_error", error: err && err.message ? String(err.message) : String(err) };
        }
      },
    },
  });
  Object.defineProperty(navigator, "modelContext", { value: mc, configurable: true, writable: true, enumerable: true });
})();"""

WEBMCP_LIST_JS = r"""(() => {
  if (typeof navigator === "undefined") return [];
  const parseSchema = (s) => {
    if (typeof s === "string") { try { return JSON.parse(s); } catch { return {}; } }
    if (s && typeof s === "object") { try { return JSON.parse(JSON.stringify(s)); } catch { return {}; } }
    return {};
  };
  const norm = (list) => Array.isArray(list) ? list.map((t) => ({
    name: String((t && t.name) || ""),
    description: typeof (t && t.description) === "string" ? t.description : "",
    inputSchema: parseSchema(t && t.inputSchema),
  })).filter((t) => t.name) : [];
  const mc = navigator.modelContext;
  const shim = mc && mc[Symbol.for("__pi_webmcp__")];
  if (shim) return norm(shim.list());
  const testing = navigator.modelContextTesting;
  if (testing && typeof testing.listTools === "function") return norm(testing.listTools());
  if (mc && typeof mc.listTools === "function") return norm(mc.listTools());
  if (mc && typeof mc.getTools === "function") return norm(mc.getTools());
  return [];
})()"""

WEBMCP_CALL_JS = r"""async (name, args) => {
  if (typeof navigator === "undefined") return { ok: false, kind: "unknown", available: [] };
  const mc = navigator.modelContext;
  const shim = mc && mc[Symbol.for("__pi_webmcp__")];
  if (shim) return await shim.call(name, args);
  const testing = navigator.modelContextTesting;
  if (testing && typeof testing.executeTool === "function") {
    const tools = typeof testing.listTools === "function" ? testing.listTools() : [];
    const names = Array.isArray(tools) ? tools.map((t) => t && t.name).filter(Boolean) : [];
    if (names.length && !names.includes(name)) return { ok: false, kind: "unknown", available: names };
    try {
      const raw = await testing.executeTool(name, JSON.stringify(args));
      let value = raw === undefined ? null : raw;
      if (typeof value === "string") { try { value = JSON.parse(value); } catch {} }
      else value = JSON.parse(JSON.stringify(value));
      return { ok: true, value };
    } catch (err) {
      return { ok: false, kind: "tool_error", error: err && err.message ? String(err.message) : String(err) };
    }
  }
  const runner = mc && (typeof mc.executeTool === "function" ? mc.executeTool.bind(mc) : typeof mc.callTool === "function" ? mc.callTool.bind(mc) : null);
  if (runner) {
    const tools = typeof mc.listTools === "function" ? mc.listTools() : (typeof mc.getTools === "function" ? mc.getTools() : []);
    const names = Array.isArray(tools) ? tools.map((t) => t && t.name).filter(Boolean) : [];
    if (names.length && !names.includes(name)) return { ok: false, kind: "unknown", available: names };
    try {
      const raw = await runner(name, args);
      const value = raw === undefined ? null : JSON.parse(JSON.stringify(raw));
      return { ok: true, value };
    } catch (err) {
      return { ok: false, kind: "tool_error", error: err && err.message ? String(err.message) : String(err) };
    }
  }
  return { ok: false, kind: "unknown", available: [] };
}"""


def free_tab(cdp, session):
    """Whether a tab that did not answer answers again, stopping its load if that is what holds it.

    external: While a server has not answered a navigation, Chromium holds every call to the page, for as long as it takes.
    Stopping the load frees the tab with the page it had. A page that still answers is only busy with the call: it keeps its load.
    """
    def answers():
        try:
            cdp("Runtime.evaluate", session_id=session, expression="1", _response_timeout=1)
            return True
        except TimeoutError:
            return False
    if answers():
        return "busy"
    with contextlib.suppress(TimeoutError):
        cdp("Page.stopLoading", session_id=session, _response_timeout=1)
    return "stopped" if answers() else "hung"


FREED = {"busy": "the page still answers: only this call took too long",
         "stopped": "the site gave no answer, so its load was stopped; the tab still shows the page it had",
         "hung": "the page does not answer at all: close this tab and open a new one"}


class Router:
    """Drains the daemon's event buffer once and hands each event to the tab that owns its session."""

    def __init__(self, min_interval=0.025, max_interval=1.0, on_target_event=None, async_attaches=False):
        from browser_harness import helpers
        helpers.cdp = _guard_helper(helpers.cdp, "browser_harness.helpers.cdp")
        helpers._send = _guard_helper(helpers._send, "browser_harness.helpers._send")
        self.helpers = helpers
        self.tabs = {}
        self._targets = {}
        self._child_sessions = {}
        self._pending_attaches = {}
        self._inflight_frame_attaches = set()
        self._frames = {}
        self._download_owners = {}
        self._on_target_event = on_target_event
        self._tabs_lock = threading.Lock()
        self._cond = threading.Condition(self._tabs_lock)
        self._drain_lock = threading.Lock()
        self._resting = set()
        self._active_requests = 0
        self._stop = False
        self._wake_seq = 0
        self.min_interval = min_interval
        self.max_interval = max_interval
        self._async_attaches = bool(async_attaches)
        self._attach_pool = None
        self.thread = None

    def _use_async_attaches_locked(self):
        return self._async_attaches or (self.thread is not None and self.thread.is_alive())

    def submit_attach(self, fn):
        pool = None
        with self._cond:
            if self._stop:
                return False
            if self._use_async_attaches_locked():
                if self._attach_pool is None:
                    self._attach_pool = ThreadPoolExecutor(
                        max_workers=ATTACH_POOL_WORKERS,
                        thread_name_prefix="pi-attach-worker",
                    )
                pool = self._attach_pool
        if pool is not None:
            def _run():
                with contextlib.suppress(Exception):
                    fn()
            try:
                pool.submit(_run)
                return True
            except RuntimeError:
                return False
        fn()
        return True

    def register(self, tab):
        pending_actions = []
        with self._cond:
            self.tabs[tab.session] = tab
            if tab.target:
                self._targets[tab.target] = tab
            for frame_id in tab.frame_ids:
                self._frames[frame_id] = tab
            self._resting.discard(tab.session)
            self._wake_seq += 1
            buffered = self._pending_attaches.pop(tab.session, [])
            for event in buffered:
                action = self._attach_child_locked(tab, tab.session, event.get("params") or {})
                if action is not None:
                    pending_actions.append(action)
            self._cond.notify_all()
        for action in pending_actions:
            with contextlib.suppress(Exception):
                self.submit_attach(action)

    def unregister(self, session):
        with self._cond:
            removed = self.tabs.pop(session, None)
            self._resting.discard(session)
            self._pending_attaches.pop(session, None)
            if removed is not None:
                removed_id = id(removed)
                for key in [k for k in self._inflight_frame_attaches if k[0] == removed_id]:
                    self._inflight_frame_attaches.discard(key)
                if removed.target and self._targets.get(removed.target) is removed:
                    self._targets.pop(removed.target, None)
                for sid in [k for k, v in self._child_sessions.items() if v is removed]:
                    self._child_sessions.pop(sid, None)
                    self._pending_attaches.pop(sid, None)
                for fid in [k for k, v in self._frames.items() if v is removed]:
                    self._frames.pop(fid, None)
                for guid in [k for k, v in self._download_owners.items() if v is removed]:
                    self._download_owners.pop(guid, None)
            self._cond.notify_all()

    def get_target(self, target_id):
        with self._tabs_lock:
            return self._targets.get(target_id)

    def handle_target_event(self, method, params):
        if self._on_target_event is not None:
            self._on_target_event(method, params)

    def register_child(self, child_session, tab):
        if not isinstance(child_session, str) or not child_session:
            return
        with self._tabs_lock:
            if self.tabs.get(tab.session) is tab:
                self._child_sessions[child_session] = tab

    def unregister_child(self, child_session):
        if not isinstance(child_session, str) or not child_session:
            return
        with self._tabs_lock:
            self._child_sessions.pop(child_session, None)
            self._pending_attaches.pop(child_session, None)

    def _attach_child_locked(self, tab, parent_session, params):
        child_session = params.get("sessionId")
        target_info = params.get("targetInfo") or {}
        if not isinstance(child_session, str) or not child_session:
            return None
        if target_info.get("type") != "iframe":
            return None
        depth = tab.child_depth(parent_session) + 1
        if depth > MAX_IFRAME_DEPTH:
            return lambda sid=child_session: self._detach_excess_child(sid)
        self._child_sessions[child_session] = tab
        target_id = target_info.get("targetId") or ""
        url = target_info.get("url") or ""
        tab.on_child_attached(child_session, parent_session, target_id, url, depth)
        if isinstance(target_id, str) and target_id:
            self._frames[target_id] = tab
        return lambda t=tab, sid=child_session, d=depth: t._init_child_session(sid, d)

    def _detach_excess_child(self, child_session):
        with contextlib.suppress(Exception):
            self.helpers.cdp("Target.detachFromTarget", sessionId=child_session, _response_timeout=2)

    def track_frame(self, frame_id, tab):
        if not isinstance(frame_id, str) or not frame_id:
            return
        with self._tabs_lock:
            if self.tabs.get(tab.session) is tab:
                self._frames[frame_id] = tab

    def _resolve_download_tab(self, method, params):
        guid = params.get("guid")
        if method == "Browser.downloadWillBegin":
            frame_id = params.get("frameId")
            tab = self._frames.get(frame_id) if isinstance(frame_id, str) and frame_id else None
            if tab is None and isinstance(frame_id, str) and frame_id:
                tab = next((t for t in self.tabs.values() if t.target == frame_id or frame_id in t.frame_ids), None)
            if tab is not None and isinstance(guid, str) and guid:
                self._download_owners[guid] = tab
            return tab
        if method == "Browser.downloadProgress":
            tab = self._download_owners.get(guid) if isinstance(guid, str) and guid else None
            if params.get("state") in ("completed", "canceled") and isinstance(guid, str):
                self._download_owners.pop(guid, None)
            return tab
        return None

    def set_resting(self, session, resting):
        with self._cond:
            if resting:
                if session in self.tabs:
                    self._resting.add(session)
            else:
                self._resting.discard(session)
                self._wake_seq += 1
            self._cond.notify_all()

    def get(self, session):
        with self._tabs_lock:
            return self.tabs.get(session) or self._child_sessions.get(session)

    def snapshot(self):
        with self._tabs_lock:
            return list(self.tabs.values())

    @contextlib.contextmanager
    def request_active(self):
        with self._cond:
            self._active_requests += 1
            self._wake_seq += 1
            self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._active_requests = max(0, self._active_requests - 1)

    def _has_active_tabs(self):
        return any(session not in self._resting for session in self.tabs)

    def pump(self):
        attaches = []
        ax_pumps = []
        seen_ax = set()
        dialogs = []
        downloads = []
        target_events = []
        with self._drain_lock:
            events = self.helpers._send({"meta": "drain_events"}).get("events", [])
            for event in events:
                method = event.get("method", "")
                params = event.get("params") or {}
                event_session = event.get("session_id")
                param_session = params.get("sessionId")
                if method == "Target.attachedToTarget":
                    with self._tabs_lock:
                        tab = (self.tabs.get(event_session) or self._child_sessions.get(event_session)) if event_session else None
                        if tab is not None:
                            action = self._attach_child_locked(tab, event_session, params)
                            if action is not None:
                                attaches.append((action, None))
                        elif isinstance(event_session, str) and event_session and (params.get("targetInfo") or {}).get("type") == "iframe":
                            if len(self._pending_attaches) >= _PENDING_ATTACH_LIMIT and event_session not in self._pending_attaches:
                                self._pending_attaches.pop(next(iter(self._pending_attaches)), None)
                            self._pending_attaches.setdefault(event_session, []).append(event)
                    continue
                if method == "Target.detachedFromTarget":
                    gone = param_session
                    with self._tabs_lock:
                        tab = self._child_sessions.pop(gone, None) if gone else None
                        if tab is None and event_session:
                            tab = self.tabs.get(event_session) or self._child_sessions.get(event_session)
                        if gone:
                            self._pending_attaches.pop(gone, None)
                            for pending in self._pending_attaches.values():
                                pending[:] = [e for e in pending if (e.get("params") or {}).get("sessionId") != gone]
                        if tab is not None and gone:
                            removed_ids = tab.on_child_detached(gone)
                            for sid in removed_ids:
                                self._child_sessions.pop(sid, None)
                                self._pending_attaches.pop(sid, None)
                    if tab is not None:
                        pending = tab.on_event(event)
                        if pending is not None and pending[0] == "ax":
                            key = id(getattr(pending[1], "__self__", pending[1]))
                            if key not in seen_ax:
                                seen_ax.add(key)
                                ax_pumps.append(pending[1])
                    continue
                if method == "Page.frameDetached":
                    reason = params.get("reason")
                    frame_id = params.get("frameId")
                    with self._tabs_lock:
                        tab = (self.tabs.get(event_session) or self._child_sessions.get(event_session)) if event_session else None
                        if tab is not None and isinstance(frame_id, str) and frame_id:
                            if reason == "swap":
                                inflight_key = (id(tab), frame_id)
                                if inflight_key not in self._inflight_frame_attaches:
                                    self._inflight_frame_attaches.add(inflight_key)
                                    parent_sid = event_session

                                    def _attach_frame(t=tab, p=parent_sid, fid=frame_id, key=inflight_key):
                                        try:
                                            t._attach_oopif_frame(p, fid)
                                        finally:
                                            with self._tabs_lock:
                                                self._inflight_frame_attaches.discard(key)

                                    attaches.append((_attach_frame, inflight_key))
                            elif reason == "remove":
                                removed_ids = tab.on_frame_removed(frame_id)
                                for sid in removed_ids:
                                    self._child_sessions.pop(sid, None)
                                    self._pending_attaches.pop(sid, None)
                    if tab is not None:
                        pending = tab.on_event(event)
                        if pending is not None and pending[0] == "ax":
                            key = id(getattr(pending[1], "__self__", pending[1]))
                            if key not in seen_ax:
                                seen_ax.add(key)
                                ax_pumps.append(pending[1])
                    continue
                if not (event_session or param_session) and method in ("Target.targetCreated", "Target.targetInfoChanged", "Target.targetDestroyed"):
                    if self._on_target_event is not None:
                        target_events.append((method, params))
                    continue
                session = event_session or param_session
                with self._tabs_lock:
                    tab = (self.tabs.get(session) or self._child_sessions.get(session)) if session else None
                    if tab is None and method in ("Browser.downloadWillBegin", "Browser.downloadProgress"):
                        tab = self._resolve_download_tab(method, params)
                    elif tab is not None and method in ("Browser.downloadWillBegin", "Page.downloadWillBegin"):
                        guid = params.get("guid")
                        if isinstance(guid, str) and guid:
                            self._download_owners[guid] = tab
                if tab is not None:
                    pending = tab.on_event(event)
                    if pending is not None:
                        kind, action = pending
                        if kind == "dialog":
                            dialogs.append(action)
                        elif kind == "download":
                            downloads.append(action)
                        elif kind == "ax":
                            key = id(getattr(action, "__self__", action))
                            if key not in seen_ax:
                                seen_ax.add(key)
                                ax_pumps.append(action)
        # A download is marked in flight when its event is read, so one failed action must not drop the ones after it.
        failures = []
        for action in (*ax_pumps, *dialogs, *downloads):
            try:
                action()
            except Exception as exc:
                failures.append(exc)
        for method, params in target_events:
            try:
                self._on_target_event(method, params)
            except Exception as exc:
                failures.append(exc)
        for action, inflight_key in attaches:
            try:
                if not self.submit_attach(action) and inflight_key is not None:
                    with self._tabs_lock:
                        self._inflight_frame_attaches.discard(inflight_key)
            except Exception as exc:
                failures.append(exc)
        if failures:
            raise failures[0]
        return len(events)

    def _loop(self):
        interval = self.min_interval
        while True:
            with self._cond:
                while not self._stop and not self._has_active_tabs():
                    interval = self.min_interval
                    self._cond.wait()
                if self._stop:
                    return
                seq = self._wake_seq
            try:
                drained = self.pump()
            except Exception:  # daemon not up yet or restarting
                with self._cond:
                    if self._stop:
                        return
                    if self._wake_seq == seq:
                        self._cond.wait(timeout=0.5)
                    if self._wake_seq != seq:
                        interval = self.min_interval
                continue
            with self._cond:
                if self._stop:
                    return
                if not self._has_active_tabs():
                    interval = self.min_interval
                    continue
                if drained > 0 or self._active_requests > 0 or self._wake_seq != seq:
                    interval = self.min_interval
                    sleep_for = interval
                else:
                    sleep_for = interval
                    interval = min(max(interval * 2, self.min_interval), self.max_interval)
                if self._wake_seq == seq:
                    self._cond.wait(timeout=sleep_for)
                if self._wake_seq != seq:
                    interval = self.min_interval

    def start(self):
        with self._cond:
            if self.thread is not None and self.thread.is_alive():
                return
            self._stop = False
            thread = threading.Thread(target=self._loop, daemon=True, name="pi-event-router")
            self.thread = thread
        thread.start()

    def stop(self, timeout=1.0):
        with self._cond:
            self._stop = True
            thread = self.thread
            pool = self._attach_pool
            self._attach_pool = None
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if pool is not None:
            # No wait: an attach stuck in the browser must not keep the worker from ending its daemon in time.
            pool.shutdown(wait=False, cancel_futures=True)
        with self._cond:
            if self.thread is thread and (thread is None or not thread.is_alive()):
                self.thread = None


_SEND_LOCK = threading.Lock()

# A styled checkbox or radio hides its input. A person clicks what is drawn for it: the input when it lies transparent on
# top, else its label, beside any link inside it.
DRAWN_JS = r"""function() {
  const e = this;
  if (e.tagName !== 'INPUT' || !['checkbox', 'radio'].includes(e.type) || e.matches(':disabled') || e.closest('[inert]')) return null;
  for (const box of [e, ...e.labels]) {
    if (!box.checkVisibility({checkVisibilityCSS: true, checkOpacity: box !== e})) continue;
    box.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    for (const r of box.getClientRects()) for (const part of [0.5, 0.1, 0.9]) {
      let x = r.x + r.width * part, y = r.y + r.height / 2;
      const hit = e.getRootNode().elementFromPoint(x, y), inner = hit?.closest('a[href], button, input, select, textarea');
      if (!hit || !box.contains(hit) || (inner && inner !== e && box.contains(inner))) continue;
      for (let w = e.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
        const f = w.frameElement, fr = f.getBoundingClientRect(), cs = getComputedStyle(f);
        x += fr.x + f.clientLeft + parseFloat(cs.paddingLeft);
        y += fr.y + f.clientTop + parseFloat(cs.paddingTop);
      }
      return {x, y};
    }
  }
  return null;
}"""


_VISIBLE_JS = r"""() => {
  const out = [];
  const shown = new Map();
  const roots = [document];
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
  const filter = {
    acceptNode(n) {
      if (n.nodeType === Node.ELEMENT_NODE) {
        if (skip.has(n.tagName.toUpperCase())) return NodeFilter.FILTER_REJECT;
        if (n.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
          shown.set(n, true);
          return NodeFilter.FILTER_ACCEPT;
        }
        if (n.checkVisibility({checkOpacity: true})) {
          shown.set(n, false);
          return NodeFilter.FILTER_ACCEPT;
        }
        if (getComputedStyle(n).display === 'contents') {
          let p = n.parentElement;
          while (p && !shown.has(p)) p = p.parentElement;
          shown.set(n, p ? shown.get(p) : false);
          return NodeFilter.FILTER_ACCEPT;
        }
        return NodeFilter.FILTER_REJECT;
      }
      return /\S/.test(n.data) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
    },
  };
  for (let i = 0; i < roots.length; i++) {
    const walk = document.createTreeWalker(roots[i], NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, filter);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      if (n.nodeType === Node.ELEMENT_NODE) {
        if (n.shadowRoot) roots.push(n.shadowRoot);
        if (n.contentDocument) roots.push(n.contentDocument); // same-origin iframe
        continue;
      }
      let e = n.parentElement;
      if (!e) continue;
      if (!shown.has(e)) {
        while (e.parentElement && getComputedStyle(e).display === 'contents') e = e.parentElement;
        if (!shown.has(e)) shown.set(e, e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}));
      }
      if (shown.get(e)) out.push(n.data);
    }
  }
  return out.join(' ').replace(/\s+/g, ' ').toLowerCase();
}"""


_VISIBLE_MATCH_JS = r"""(needle) => {
  if (!needle || !document) return false;
  const normNeedle = needle.replace(/\s+/g, ' ');
  const tailLen = Math.max(0, normNeedle.length - 1);
  const shown = new Map();
  const blockByElement = new Map();
  const roots = [document];
  const seen = new Set([document]);
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
  const styleOf = (el) => ((el.ownerDocument && el.ownerDocument.defaultView) || window).getComputedStyle(el);
  const parentOf = (n) => n.parentElement || (n.parentNode && n.parentNode.host) || null;
  function textBlock(el) {
    if (blockByElement.has(el)) return blockByElement.get(el);
    const display = styleOf(el).display;
    const parent = parentOf(el);
    const block = parent && (display === 'contents' || display.startsWith('inline')) ? textBlock(parent) : el;
    blockByElement.set(el, block);
    return block;
  }
  const filter = {
    acceptNode(n) {
      if (n.parentElement?.shadowRoot && !n.assignedSlot) return NodeFilter.FILTER_REJECT;
      if (n.nodeType === Node.ELEMENT_NODE) {
        const tag = n.tagName.toUpperCase();
        if (skip.has(tag)) return NodeFilter.FILTER_REJECT;
        if (tag === 'SLOT' && typeof n.assignedNodes === 'function' && n.assignedNodes().length > 0) {
          return NodeFilter.FILTER_REJECT;
        }
        if (n.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
          shown.set(n, true);
          return NodeFilter.FILTER_ACCEPT;
        }
        if (n.checkVisibility({checkOpacity: true})) {
          shown.set(n, false);
          return NodeFilter.FILTER_ACCEPT;
        }
        if (styleOf(n).display === 'contents') {
          let p = parentOf(n);
          while (p && !shown.has(p)) p = parentOf(p);
          shown.set(n, p ? shown.get(p) : false);
          return NodeFilter.FILTER_ACCEPT;
        }
        return NodeFilter.FILTER_REJECT;
      }
      return NodeFilter.FILTER_ACCEPT;
    },
  };
  for (let i = 0; i < roots.length; i++) {
    const root = roots[i];
    const owner = root.ownerDocument || root;
    const walk = owner.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, filter);
    let buf = '';
    let block = null;
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      if (n.nodeType === Node.ELEMENT_NODE) {
        if (n.tagName === 'BR' && shown.get(n)) buf = `${buf.trimEnd()} `;
        if (n.shadowRoot && !seen.has(n.shadowRoot)) {
          seen.add(n.shadowRoot);
          roots.push(n.shadowRoot);
        }
        if (shown.get(n)) {
          let doc = null;
          try { doc = n.contentDocument; } catch {}
          if (doc && !seen.has(doc)) {
            seen.add(doc);
            roots.push(doc);
          }
        }
        continue;
      }
      let e = parentOf(n);
      if (!e) continue;
      if (!shown.has(e)) {
        while (e && !shown.has(e) && styleOf(e).display === 'contents') e = parentOf(e);
        if (!e) continue;
        if (!shown.has(e)) shown.set(e, e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}));
      }
      if (!shown.get(e)) continue;
      if (n.data.includes(needle)) return true;
      const nextBlock = textBlock(e);
      const separator = block && block !== nextBlock ? ' ' : '';
      block = nextBlock;
      buf = `${buf}${separator}${n.data}`.replace(/\s+/g, ' ');
      if (buf.includes(normNeedle)) return true;
      buf = tailLen > 0 ? buf.slice(-tailLen) : '';
    }
  }
  return false;
}"""


class _VisibleTextMatcher:
    """Cursor-assisted substring matcher for flattened VISIBLE_JS text with exact str.__contains__ semantics."""

    __slots__ = ("_text", "_cursor", "_words", "_misses")

    def __init__(self, text):
        self._text = text
        self._cursor = 0
        self._words = None
        self._misses = set()

    def _missing_interior_word(self, needle):
        parts = needle.split(" ")
        return len(parts) > 2 and any(word not in self._words for word in parts[1:-1])

    def __contains__(self, needle):
        if not isinstance(needle, str):
            return needle in self._text
        if not needle:
            return True
        if len(needle) > len(self._text) or needle in self._misses:
            return False
        if self._words is not None and self._missing_interior_word(needle):
            self._misses.add(needle)
            return False
        pos = self._text.find(needle, self._cursor)
        if pos != -1:
            self._cursor = pos + len(needle)
            return True
        if self._words is None:
            self._words = set(self._text.split(" "))
            if self._missing_interior_word(needle):
                self._misses.add(needle)
                return False
        if self._cursor > 0:
            end = min(len(self._text), self._cursor + len(needle) - 1)
            if self._text.find(needle, 0, end) != -1:
                return True
        self._misses.add(needle)
        return False


class _TabAxHelpers(ax.AxHelpers):
    """Tab-scoped AxHelpers: Router already polls events, so skip the per-tab watch loop, support OOPIF child sessions, and shut down the pool on close."""

    def __init__(self, cdp, log=print, on_event=None, tab=None):
        self._closed = False
        self._tab = tab
        self._node_map = {}
        self._session_slots = {}
        self._next_slot = 1
        self._last_url = ""
        self.waited = 0.0
        self.waited_for = None
        super().__init__(cdp, log, on_event)
        old_pool = self._pool
        self._pool = ThreadPoolExecutor(max_workers=AX_POOL_WORKERS)
        old_pool.shutdown(wait=False)

    def _watch(self):
        return

    def clear_sessions(self):
        with self._lock:
            self._node_map.clear()
            self._session_slots.clear()
            self._next_slot = 1
            self.last.clear()

    def on_child_detached(self, session_ids):
        with self._lock:
            for sid in session_ids:
                self._session_slots.pop(sid, None)
                self.inflight.pop(sid, None)
                self.last_net.pop(sid, None)
                self.nav_errors.pop(sid, None)
            stale = [pid for pid, (sid, _) in self._node_map.items() if sid in session_ids]
            for pid in stale:
                self._node_map.pop(pid, None)
                self.last.pop(pid, None)

    def _main_session(self):
        return self._tab.session if self._tab is not None else None

    def _child_sessions(self):
        return self._tab.child_sessions_snapshot() if self._tab is not None else []

    def _owned_sessions(self):
        if self._tab is not None:
            return self._tab.owned_sessions()
        try:
            session = self._track_network()
        except Exception:
            session = None
        return [session] if session else []

    def _resolve_target(self, id):
        with self._lock:
            mapped = self._node_map.get(id)
        if mapped is not None:
            return mapped
        return (None, id)

    def _slot_for(self, session_id):
        with self._lock:
            slot = self._session_slots.get(session_id)
            if slot is None:
                slot = self._next_slot
                self._next_slot += 1
                self._session_slots[session_id] = slot
            return slot

    def _alloc_id(self, session_id, backend_id, used_ids):
        if session_id is None or session_id == self._main_session():
            used_ids.add(backend_id)
            return backend_id
        slot = self._slot_for(session_id)
        candidate = slot * CHILD_ID_STRIDE + backend_id
        while candidate in used_ids:
            candidate += 1
        used_ids.add(candidate)
        return candidate

    def _evaluate(self, fn, session_id=None, timeout_s=None):
        params = {
            "expression": f"({fn})()",
            "timeout": ax.CDP_TIMEOUT_MS,
            "awaitPromise": True,
            "returnByValue": True,
            "userGesture": True,
        }
        if timeout_s is not None:
            params["_response_timeout"] = timeout_s
        r = self.cdp("Runtime.evaluate", session_id=session_id, **params)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise RuntimeError((d.get("exception") or {}).get("description") or d.get("text"))
        return (r.get("result") or {}).get("value")

    def _visible_text(self, session_id=None, timeout_s=None):
        if session_id is None and timeout_s is None:
            raw = self._evaluate(_VISIBLE_JS)
        else:
            raw = self._evaluate(_VISIBLE_JS, session_id=session_id, timeout_s=timeout_s)
        return _VisibleTextMatcher(raw) if isinstance(raw, str) else raw

    def _probe(self):
        main_probe = self._evaluate(ax.PROBE_JS)
        if self._tab is None:
            return main_probe
        with contextlib.suppress(Exception):
            self._tab.router.pump()
        children = self._child_sessions()
        if not children:
            return main_probe

        def probe_child(info):
            sid = info["session_id"]
            init_done = info.get("init_done")
            if init_done is not None and not init_done.is_set():
                init_done.wait(timeout=min(CHILD_PROBE_TIMEOUT, CHILD_INIT_TIMEOUT))
            if not self._tab.is_owned_session(sid):
                return None
            try:
                return sid, self._evaluate(ax.PROBE_JS, session_id=sid, timeout_s=CHILD_PROBE_TIMEOUT)
            except Exception:
                return None

        child_docs = {}
        ready = main_probe.get("ready")
        idle = main_probe.get("idle", 0)
        total_n = main_probe.get("n", 0)
        has_files = bool(main_probe.get("files"))
        for item in self._pool.map(probe_child, children):
            if not item:
                continue
            sid, cprobe = item
            if not isinstance(cprobe, dict):
                continue
            child_docs[sid] = cprobe.get("doc")
            if cprobe.get("ready") == "loading":
                ready = "loading"
            idle = min(idle, cprobe.get("idle", idle))
            total_n += cprobe.get("n", 0)
            has_files = has_files or bool(cprobe.get("files"))
        return {
            **main_probe,
            "ready": ready,
            "idle": idle,
            "n": total_n,
            "files": has_files,
            "_children": child_docs,
        }

    def _change(self, before, after=None):
        if after is None:
            try:
                after = self._probe()
            except Exception:
                after = None
        result = super()._change(before, after)
        if result == "no change" and before and after:
            if before.get("_children") != after.get("_children"):
                return "page changed"
        return result

    def _settle_multi(self, cap_ms=800, quiet_ms=80, since=0):
        cap, quiet, start = cap_ms, quiet_ms, ax.now()
        try:
            self._track_network()
        except Exception:
            pass
        limit, pending, probe = cap, 0, None

        def inflight():
            sessions = self._owned_sessions()
            if not sessions:
                return 0
            now_ms = ax.now()
            with self._lock:
                return sum(
                    now_ms - t < 1500
                    for sid in sessions
                    for t in self.inflight.get(sid, {}).values()
                )

        def net_busy():
            nonlocal pending
            if self._tab is not None:
                with contextlib.suppress(Exception):
                    self._tab.router.pump()
            try:
                self._pump()
            except Exception:
                pass
            sessions = self._owned_sessions()
            pending = inflight()
            if pending > 0:
                return True
            if not sessions:
                return False
            now_ms = ax.now()
            with self._lock:
                recent = max((self.last_net.get(sid, 0) for sid in sessions), default=0)
            return (now_ms - recent) < quiet

        while ax.now() - start < limit:
            try:
                probe = self._probe()
                if probe["ready"] == "loading":
                    limit = max(cap, 3000)
                probe["idle"] = min(probe["idle"], ax.now() - (since or start))
                if probe["ready"] != "loading" and probe["idle"] >= quiet and not net_busy():
                    return {"why": "quiet", "pending": pending, "ms": ax.now() - start, "probe": probe}
            except Exception as e:
                if not ax.is_context_loss(e):
                    return {"why": "error", "pending": pending, "ms": ax.now() - start}
                probe = None
            time.sleep((max(20, quiet - probe["idle"]) if probe and probe["ready"] != "loading" else 40) / 1000)
            while probe and probe["idle"] >= quiet and net_busy() and ax.now() - start < limit:
                time.sleep(0.02)
        return {"why": "cap", "pending": inflight(), "ms": ax.now() - start}

    def settle(self, cap_ms=800, quiet_ms=80, since=0):
        """One action has one wait of up to SETTLE_MS, however many reads follow it: on a page that never stops moving, each
        read waited its whole limit again."""
        if self.waited_for != self.acted_at:
            self.waited_for, self.waited = self.acted_at, 0.0
        budget = max(1, min(cap_ms, SETTLE_MS - self.waited))
        if self._tab is None:
            settled = super().settle(budget, quiet_ms, since)
        else:
            settled = self._settle_multi(budget, quiet_ms, since)
        self.waited = self.waited + settled["ms"] if settled["why"] == "cap" else 0.0
        return settled

    def _prep_capture(self):
        if self._tab is not None:
            with contextlib.suppress(Exception):
                self._tab.router.pump()
            if self._tab._needs_oopif_scan:
                self._tab._needs_oopif_scan = False
                self._tab._discover_child_oopifs(self._tab.session)
        children = self._child_sessions()
        for info in children:
            init_done = info.get("init_done")
            if init_done is not None and not init_done.is_set():
                init_done.wait(timeout=CHILD_INIT_TIMEOUT)
        children = self._child_sessions()
        oopif_target_ids = {info["target_id"] for info in children if info.get("target_id")}
        return children, oopif_target_ids

    def _fetch_main_subframe(self, url, fid):
        try:
            return {"url": url, "nodes": self.cdp("Accessibility.getFullAXTree", frameId=fid)["nodes"], "session_id": None}
        except Exception:
            if self._tab is not None and fid:
                sid = self._tab._attach_oopif_frame(self._tab.session, fid, url=url)
                if sid:
                    return None
            return {"url": url, "nodes": [], "session_id": None}

    def _fetch_child_subframe(self, sid, sub_url, sub_fid, vis):
        try:
            sub_nodes = self.cdp(
                "Accessibility.getFullAXTree",
                session_id=sid,
                frameId=sub_fid,
                _response_timeout=CHILD_QUERY_TIMEOUT,
            )["nodes"]
            return {"url": sub_url, "nodes": sub_nodes, "session_id": sid, "visible": vis}
        except Exception:
            attached_sid = self._tab._attach_oopif_frame(sid, sub_fid, url=sub_url) if (self._tab is not None and sub_fid) else None
            if not attached_sid and self._tab is not None and sub_fid:
                for anc_sid, _ in self._tab._ancestor_chain(sid):
                    try:
                        anc_nodes = self.cdp(
                            "Accessibility.getFullAXTree",
                            session_id=anc_sid,
                            frameId=sub_fid,
                            _response_timeout=CHILD_QUERY_TIMEOUT,
                        )["nodes"]
                        anc_session = None if anc_sid == self._main_session() else anc_sid
                        return {"url": sub_url, "nodes": anc_nodes, "session_id": anc_session}
                    except Exception:
                        continue
            return None

    def _submit_child_wave1(self, children, captured_sids):
        entries = []
        for info in children:
            sid = info["session_id"]
            captured_sids.add(sid)
            if self._tab is not None and not self._tab.is_owned_session(sid):
                continue
            init_done = info.get("init_done")
            if init_done is not None and not init_done.is_set():
                init_done.wait(timeout=CHILD_INIT_TIMEOUT)
            if self._tab is not None and not self._tab.is_owned_session(sid):
                continue
            ax_fut = self._pool.submit(
                self.cdp,
                "Accessibility.getFullAXTree",
                session_id=sid,
                _response_timeout=CHILD_QUERY_TIMEOUT,
            )
            ft_fut = self._pool.submit(
                self.cdp,
                "Page.getFrameTree",
                session_id=sid,
                _response_timeout=CHILD_QUERY_TIMEOUT,
            )
            vis_fut = self._pool.submit(
                self._visible_text,
                session_id=sid,
                timeout_s=CHILD_QUERY_TIMEOUT,
            )
            entries.append((info, sid, ax_fut, ft_fut, vis_fut))
        return entries

    def _collect_child_wave1_and_submit_wave2(self, wave1_entries):
        wave2_entries = []
        known_targets = {c["target_id"] for c in self._child_sessions() if c.get("target_id")}
        for info, sid, ax_fut, ft_fut, vis_fut in wave1_entries:
            try:
                nodes = ax_fut.result()["nodes"]
            except Exception:
                ft_fut.cancel()
                vis_fut.cancel()
                continue
            url = info.get("url") or ""
            subframes = []
            try:
                ft = ft_fut.result()["frameTree"]
                url = (ft.get("frame") or {}).get("url") or url

                def walk_sub(tree):
                    for child in tree.get("childFrames") or []:
                        fid = child["frame"]["id"]
                        if fid not in known_targets:
                            subframes.append((child["frame"].get("url", ""), fid))
                        walk_sub(child)

                walk_sub(ft)
            except Exception:
                pass
            try:
                vis = vis_fut.result()
            except Exception:
                vis = None
            root_frame = {"url": url, "nodes": nodes, "session_id": sid, "visible": vis}
            sub_futs = [
                self._pool.submit(self._fetch_child_subframe, sid, sub_url, sub_fid, vis)
                for sub_url, sub_fid in subframes
            ]
            wave2_entries.append((root_frame, sub_futs))
        return wave2_entries

    def _finish_child_wave2(self, wave2_entries):
        out = []
        for root_frame, sub_futs in wave2_entries:
            out.append(root_frame)
            for fut in sub_futs:
                frame = fut.result()
                if frame is not None:
                    out.append(frame)
        return out

    def _resolve_main_wave1_and_submit_wave2(self, main_ax_fut, main_ft_fut, oopif_target_ids):
        for i in range(21):
            try:
                nodes = main_ax_fut.result()["nodes"]
                ft = main_ft_fut.result()["frameTree"]
                same_proc = []

                def walk(tree):
                    for child in tree.get("childFrames") or []:
                        fid = child["frame"]["id"]
                        if fid not in oopif_target_ids:
                            same_proc.append((child["frame"].get("url", ""), fid))
                        walk(child)

                walk(ft)
                sub_futs = [
                    self._pool.submit(self._fetch_main_subframe, sub_url, sub_fid)
                    for sub_url, sub_fid in same_proc
                ]
                return nodes, sub_futs
            except Exception as e:
                main_ax_fut.cancel()
                main_ft_fut.cancel()
                if i >= 20 or not ax.is_context_loss(e):
                    raise
                time.sleep(0.05)
                main_ax_fut = self._pool.submit(self.cdp, "Accessibility.getFullAXTree")
                main_ft_fut = self._pool.submit(self.cdp, "Page.getFrameTree")
        raise AssertionError("unreachable")

    def _capture(self):
        children, oopif_target_ids = self._prep_capture()
        captured_sids = set()
        main_ax_fut = self._pool.submit(self.cdp, "Accessibility.getFullAXTree")
        main_ft_fut = self._pool.submit(self.cdp, "Page.getFrameTree")
        child_wave1 = self._submit_child_wave1(children, captured_sids)
        pending_futs = [main_ax_fut, main_ft_fut] + [
            f for _, _, ax_f, ft_f, vis_f in child_wave1 for f in (ax_f, ft_f, vis_f)
        ]
        try:
            main_nodes, main_sub_futs = self._resolve_main_wave1_and_submit_wave2(main_ax_fut, main_ft_fut, oopif_target_ids)
            child_wave2 = self._collect_child_wave1_and_submit_wave2(child_wave1)
            pending_futs.extend(main_sub_futs)
            pending_futs.extend(f for _, sub_futs in child_wave2 for f in sub_futs)

            mapped = [f for f in (fut.result() for fut in main_sub_futs) if f is not None]
            main_frames = [{"url": "", "nodes": main_nodes, "session_id": None}, *mapped]
            child_frames = self._finish_child_wave2(child_wave2)

            while True:
                pending_children = [c for c in self._child_sessions() if c["session_id"] not in captured_sids]
                if not pending_children:
                    break
                batch_wave1 = self._submit_child_wave1(pending_children, captured_sids)
                batch_wave2 = self._collect_child_wave1_and_submit_wave2(batch_wave1)
                child_frames.extend(self._finish_child_wave2(batch_wave2))
            return [*main_frames, *child_frames]
        except BaseException:
            for fut in pending_futs:
                fut.cancel()
            raise

    def _file_input_ids_for(self, session_id=None, timeout_s=None):
        extra = {"_response_timeout": timeout_s} if timeout_s is not None else {}
        root = self.cdp("DOM.getDocument", session_id=session_id, depth=0, **extra)["root"]
        ids = self.cdp("DOM.querySelectorAll", session_id=session_id, nodeId=root["nodeId"], selector="input[type=file]", **extra)["nodeIds"]
        return list(ids)

    def _submit_file_input_ids(self, children):
        sessions = [(None, None), *((info["session_id"], CHILD_QUERY_TIMEOUT) for info in children)]
        return [
            (sid, timeout_s, self._pool.submit(self._file_input_ids_for, sid, timeout_s))
            for sid, timeout_s in sessions
        ]

    def _finish_file_inputs(self, id_futs):
        describe_groups = []
        for sid, timeout_s, fut in id_futs:
            try:
                ids = fut.result()
            except Exception:
                continue
            if not ids:
                continue
            extra = {"_response_timeout": timeout_s} if timeout_s is not None else {}
            node_futs = [
                self._pool.submit(self.cdp, "DOM.describeNode", session_id=sid, nodeId=node_id, **extra)
                for node_id in ids
            ]
            describe_groups.append((sid, node_futs))
        results = []
        for sid, node_futs in describe_groups:
            session_nodes = []
            try:
                for fut in node_futs:
                    session_nodes.append((sid, fut.result()["node"]))
            except Exception:
                session_nodes = []
            results.extend(session_nodes)
        return results

    def state(self, max=3000, post_settle=None):
        """The page as one list in page order, including attached cross-origin iframe sessions."""
        self._last_url = ""
        since = self.acted_at if self.acted else 0
        self.acted = False
        settled = self.settle(cap_ms=3000, since=since)
        probe = settled.get("probe")
        need_files = not (probe and probe.get("files") is False)
        custom_capture = "_capture" in self.__dict__ or type(self)._capture is not _TabAxHelpers._capture
        pending_futs = []
        try:
            if custom_capture:
                info_fut = None if probe else self._pool.submit(self._info)
                visible_fut = self._pool.submit(self._visible_text)
                post_settle_fut = self._pool.submit(post_settle) if post_settle is not None else None
                file_id_futs = self._submit_file_input_ids(self._child_sessions()) if need_files else []
                pending_futs = [f for f in (info_fut, visible_fut, post_settle_fut) if f is not None] + [f for _, _, f in file_id_futs]
                frames = self._capture()
            else:
                children, oopif_target_ids = self._prep_capture()
                captured_sids = set()
                main_ax_fut = self._pool.submit(self.cdp, "Accessibility.getFullAXTree")
                main_ft_fut = self._pool.submit(self.cdp, "Page.getFrameTree")
                info_fut = None if probe else self._pool.submit(self._info)
                visible_fut = self._pool.submit(self._visible_text)
                post_settle_fut = self._pool.submit(post_settle) if post_settle is not None else None
                file_id_futs = self._submit_file_input_ids(children) if need_files else []
                child_wave1 = self._submit_child_wave1(children, captured_sids)
                pending_futs = (
                    [main_ax_fut, main_ft_fut]
                    + [f for f in (info_fut, visible_fut, post_settle_fut) if f is not None]
                    + [f for _, _, f in file_id_futs]
                    + [f for _, _, ax_f, ft_f, vis_f in child_wave1 for f in (ax_f, ft_f, vis_f)]
                )

                main_nodes, main_sub_futs = self._resolve_main_wave1_and_submit_wave2(main_ax_fut, main_ft_fut, oopif_target_ids)
                child_wave2 = self._collect_child_wave1_and_submit_wave2(child_wave1)
                pending_futs.extend(main_sub_futs)
                pending_futs.extend(f for _, sub_futs in child_wave2 for f in sub_futs)

                mapped = [f for f in (fut.result() for fut in main_sub_futs) if f is not None]
                main_frames = [{"url": "", "nodes": main_nodes, "session_id": None}, *mapped]
                child_frames = self._finish_child_wave2(child_wave2)

                while True:
                    pending_children = [c for c in self._child_sessions() if c["session_id"] not in captured_sids]
                    if not pending_children:
                        break
                    batch_wave1 = self._submit_child_wave1(pending_children, captured_sids)
                    batch_wave2 = self._collect_child_wave1_and_submit_wave2(batch_wave1)
                    child_frames.extend(self._finish_child_wave2(batch_wave2))

                frames = [*main_frames, *child_frames]

            info = probe or info_fut.result()
            url = info.get("url") if isinstance(info, dict) else ""
            self._last_url = url if isinstance(url, str) else ""
            try:
                main_visible = visible_fut.result()
            except Exception:
                main_visible = None
            try:
                files = self._finish_file_inputs(file_id_futs) if file_id_futs else []
            except Exception:
                files = []
            if post_settle_fut is not None:
                post_settle_fut.result()
        except BaseException:
            for fut in pending_futs:
                fut.cancel()
            raise
        previous = self.last
        self.last = {}
        new_node_map = {}
        used_ids = set()
        seen_raw = set()
        lines = []
        text = []

        def flush():
            if text:
                lines.append(" ".join(text))
                text.clear()

        for frame in frames:
            by_id = {n["nodeId"]: n for n in frame["nodes"]}
            frame_session = frame.get("session_id")
            visible = frame.get("visible") if "visible" in frame else main_visible
            start = len(lines)

            def walk(n, inside):
                if not n:
                    return
                role = ax.val(n.get("role"))
                role = "" if role is None else str(role)
                name = ax.norm(ax.val(n.get("name")))
                kids = n.get("childIds") or []
                if n.get("ignored"):
                    for c in kids:
                        walk(by_id.get(c), inside)
                    return
                if role == "StaticText":
                    t = ax.fold(name)
                    if t and t not in inside and (visible is None or t in visible):
                        text.append(name)
                    return
                if role == "heading" and name:
                    flush()
                    lines.append(f"## {name}")
                    for c in kids:
                        walk(by_id.get(c), ax.fold(name))
                    return
                raw_id = n.get("backendDOMNodeId")
                focusable = (
                    ax.prop(n, "focusable") and role != "RootWebArea" and (name or ax.val(n.get("value")) or ax.prop(n, "editable"))
                )
                if not raw_id or not (role in ax.CONTROLS or focusable):
                    if role not in ax.BLOCKS:
                        for c in kids:
                            walk(by_id.get(c), inside)
                        return
                    flush()
                    for c in kids:
                        walk(by_id.get(c), inside)
                    return flush()
                flush()
                if lines and lines[-1].lower() == name.lower():
                    lines.pop()
                value = ax.norm(ax.val(n.get("value")))
                checked, expanded = ax.prop(n, "checked"), ax.prop(n, "expanded")
                states = [
                    s
                    for s in [
                        "" if checked is None else "unchecked" if checked == "false" else "checked",
                        "" if expanded is None else "expanded" if expanded else "collapsed",
                        "selected" if ax.prop(n, "selected") else "",
                        "disabled" if ax.prop(n, "disabled") and not ax.prop(n, "focusable") else "",
                        "focused" if ax.prop(n, "focused") else "",
                    ]
                    if s
                ]
                popup = next((c for c in map(by_id.get, kids) if c and ax.val(c.get("role")) == "MenuListPopup"), None)
                options = []

                def collect(c):
                    if not c:
                        return
                    if ax.val(c.get("role")) == "option":
                        options.append(ax.norm(ax.val(c.get("name"))))
                    else:
                        for k in c.get("childIds") or []:
                            collect(by_id.get(k))

                collect(popup)
                shown = (
                    "select"
                    if popup
                    else "file"
                    if role == "button" and value
                    else "textbox"
                    if role == "generic" and ax.prop(n, "editable")
                    else role
                )
                pid = self._alloc_id(frame_session, raw_id, used_ids)
                new_node_map[pid] = (frame_session, raw_id)
                seen_raw.add((frame_session, raw_id))
                self.last[pid] = (shown, name)
                more = f" | … {len(options) - 5} more" if len(options) > 5 else ""
                lines.append(
                    ("*" if previous and pid not in previous else "")
                    + f"[{pid}] {shown}"
                    + (f' "{ax.clip(name, 150)}"' if name else "")
                    + (f" = {ax.quote(ax.clip(value, 100))}" if value else "")
                    + (" " + " ".join(states) if states else "")
                    + ("  options: " + " | ".join(options[:5]) + more if options else "")
                )
                if popup or role in ax.NATIVE_INPUTS:
                    return
                inside = ax.fold(f"{inside} {ax.clip(name, 150)} {value}")
                for c in kids:
                    walk(by_id.get(c), inside)
                flush()

            walk(frame["nodes"][0] if frame["nodes"] else None, "")
            flush()
            if frame["url"] and len(lines) > start:
                lines.insert(start, f'--- frame {frame["url"]} ---')

        hidden = []
        for f_session, f in files:
            raw_id = f["backendNodeId"]
            if (f_session, raw_id) in seen_raw:
                continue
            attrs = f.get("attributes") or []

            def at(k):
                return next((attrs[i] for i in range(1, len(attrs), 2) if attrs[i - 1] == k), None)

            name = next((v for v in (at("aria-label"), at("name"), at("id")) if v is not None), "")
            pid = self._alloc_id(f_session, raw_id, used_ids)
            new_node_map[pid] = (f_session, raw_id)
            seen_raw.add((f_session, raw_id))
            self.last[pid] = ("file", name)
            hidden.append(f'[{pid}] file "{name}" (hidden)')
        lines[:0] = hidden

        with self._lock:
            self._node_map = new_node_map

        pending = settled["pending"]
        header = (
            f'[state] {info["title"]} | {info["url"]}' + (f" | loading: {pending}" if pending else "") + self._flush_dialogs()
        )

        def fit(src, budget):
            size = 0
            for i, line in enumerate(src):
                size += len(line) + 1
                if size > budget:
                    return i
            return len(src)

        failed = self._nav_error(info["url"])
        body = lines or [
            f"(the page did not load: {failed})"
            if failed
            else "(nothing in the accessibility tree: the page is blank, or a popup, often in a cross-origin iframe, hides it; screenshot() to see it)"
        ]
        if fit(lines, max) < len(lines):
            head = fit(lines, max * 0.8)
            tail = fit(lines[::-1], max * 0.2)
            body = [
                *lines[:head],
                f"... {len(lines) - head - tail} lines cut here (bu.state(max=30000) or js(...))",
                *lines[len(lines) - tail :],
            ]
        out = ax.well_formed(f"{header}\n" + "\n".join(body) + "\n[/state]")
        self.log(out)
        return ax.Printed(out)

    def _on_node(self, id, fn, argument=None):
        session_id, backend_id = self._resolve_target(id)
        obj = self.cdp("DOM.resolveNode", session_id=session_id, backendNodeId=backend_id)["object"]
        if not obj.get("objectId"):
            raise RuntimeError("Node unavailable.")
        try:
            r = self.cdp(
                "Runtime.callFunctionOn",
                session_id=session_id,
                objectId=obj["objectId"],
                functionDeclaration=fn,
                arguments=[{} if argument is None else {"value": argument}],
                returnByValue=True,
                awaitPromise=True,
            )
            if r.get("exceptionDetails"):
                d = (r["exceptionDetails"].get("exception") or {}).get("description")
                raise RuntimeError(("Node operation failed." if d is None else d).split("\n    at ")[0])
            return (r.get("result") or {}).get("value")
        finally:
            try:
                self.cdp("Runtime.releaseObject", session_id=session_id, objectId=obj["objectId"])
            except Exception:
                pass

    def _point_local(self, id, session_id, backend_id, editable_cover=False):
        try:
            self.cdp("DOM.scrollIntoViewIfNeeded", session_id=session_id, backendNodeId=backend_id)
        except Exception:
            pass
        p = self._on_node(id, ax.POINT_JS, editable_cover)
        if not p["covered"]:
            return p
        try:
            self._on_node(id, ax.CENTER_JS)
            p = self._on_node(id, ax.POINT_JS, editable_cover)
        except Exception:
            pass
        if not p["covered"]:
            return p
        try:
            hit = self.cdp("DOM.getNodeForLocation", session_id=session_id, x=math.floor(p["x"] + 0.5), y=math.floor(p["y"] + 0.5))
        except Exception:
            hit = None
        try:
            tree = self.cdp("Accessibility.getPartialAXTree", session_id=session_id, backendNodeId=hit["backendNodeId"]) if hit else None
        except Exception:
            tree = None
        nodes = (tree or {}).get("nodes") or []
        by_id = {a["nodeId"]: a for a in nodes}
        top = next((a for a in nodes if hit and a.get("backendDOMNodeId") == hit.get("backendNodeId")), None)
        n = top
        while (
            n
            and ax.val(n.get("role")) != "RootWebArea"
            and (n.get("ignored") or not (ax.norm(ax.val(n.get("name"))) or "dialog" in str(ax.val(n.get("role")))))
        ):
            n = by_id.get(n["parentId"]) if n.get("parentId") else None

        def text(x):
            x = x or {}
            first = next((c for c in map(by_id.get, x.get("childIds") or []) if c and ax.val(c.get("role")) == "StaticText"), {})
            return ax.norm(ax.val(x.get("name"))) or ax.norm(ax.val(first.get("name")))

        if not n or ax.val(n.get("role")) == "RootWebArea":
            n = top
        who = (
            f'[{n.get("backendDOMNodeId")}] {ax.val(n.get("role"))} "{ax.clip(text(n), 60)}"'
            if n
            else f'[{hit["backendNodeId"]}]'
            if hit
            else "another element"
        )
        raise RuntimeError(f"Target covered by {who}; nothing was clicked")

    def _point(self, id, editable_cover=False):
        session_id, backend_id = self._resolve_target(id)
        is_child = session_id is not None and session_id != self._main_session() and self._tab is not None
        if is_child:
            self._tab._scroll_ancestors(session_id)
        try:
            p = self._point_local(id, session_id, backend_id, editable_cover)
        except RuntimeError:
            drawn = self._on_node(id, DRAWN_JS)
            if not drawn:
                raise
            p = drawn
        if is_child:
            tx, ty = self._tab._translate_point(session_id, p["x"], p["y"])
            return {**p, "x": tx, "y": ty}
        return p

    def _click_at_target(self, x, y, is_child=False):
        if is_child:
            with contextlib.suppress(Exception):
                self.cdp("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y, _response_timeout=2)
        self._click_at(x, y)

    def _click_at(self, x, y):
        if not all(math.isfinite(v) for v in (x, y)):
            raise ValueError("Coordinates must be finite.")
        event = {"x": x, "y": y, "button": "left", "clickCount": 1}
        self.cdp("Input.dispatchMouseEvent", type="mousePressed", **event)
        try:
            self.cdp("Input.dispatchMouseEvent", type="mouseReleased", **event)
        except RuntimeError as error:
            # A page that closes itself on this click can be gone before Chrome answers the release.
            if SESSION_ENDED not in str(error):
                raise

    def click(self, id):
        session_id, _ = self._resolve_target(id)
        is_child = session_id is not None and session_id != self._main_session()

        def body():
            p = self._point(id)
            self._click_at_target(p["x"], p["y"], is_child=is_child)
            return ""

        return self._act("click", id, body)

    def type(self, id, text, enter=False):
        if not isinstance(text, str):
            raise TypeError("type needs a string.")
        session_id, backend_id = self._resolve_target(id)
        is_child = session_id is not None and session_id != self._main_session()

        def body():
            kind = self._on_node(id, ax.KIND_JS)
            if kind["tag"] == "SELECT":
                return f" = {ax.quote(self._on_node(id, ax.SELECT_JS, text))}"
            if kind["tag"] == "INPUT" and kind["type"] in ("date", "time", "datetime-local", "month", "week"):
                self._on_node(id, ax.DATE_JS, text)
                return f" = {ax.quote(text)}"
            p = self._point(id, True)
            self._click_at_target(p["x"], p["y"], is_child=is_child)
            try:
                moved = bool(self._on_node(id, ax.MOVED_JS))
            except Exception:
                moved = False
            if not moved:
                try:
                    self.cdp("DOM.focus", session_id=session_id, backendNodeId=backend_id)
                except Exception:
                    pass
            a = {"key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2}
            self.cdp("Input.dispatchKeyEvent", type="rawKeyDown", **a, commands=["selectAll"])
            self.cdp("Input.dispatchKeyEvent", type="keyUp", **a)
            if text == "":
                self._key("Backspace", 8)
            else:
                *chars, last = text
                if chars:
                    self.cdp("Input.insertText", text="".join(chars))
                self.cdp("Input.dispatchKeyEvent", type="keyDown", key=last, text=last)
                self.cdp("Input.dispatchKeyEvent", type="keyUp", key=last)
            try:
                actual = self._evaluate(ax.ACTIVE_VALUE_JS, session_id=session_id) if moved else self._on_node(id, ax.VALUE_JS)
            except Exception:
                actual = None
            if enter:
                self._key("Enter", 13, "\r")
            secret = kind["tag"] == "INPUT" and kind["type"] == "password"
            shown = (lambda v: f"<{len(v)} characters, hidden>") if secret else (lambda v: ax.quote(ax.clip(v, 60)))
            return (
                f" = {shown(text)}"
                + (" (into the focused overlay input)" if moved else "")
                + (f" (field now shows {shown(actual)})" if actual is not None and actual != text else "")
                + (" +Enter" if enter else "")
            )

        return self._act("type", id, body)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._pool.shutdown(wait=True, cancel_futures=True)


class Tab:
    """One owned tab: its namespace, its event record and the guarded CDP handle its cells use."""

    def __init__(self, router, endpoint, target, session, ax_factory=None, ws_url=None, away=False, browser_context_id=None, captures_downloads=True, host=None, opener_id=None):
        self.router, self.endpoint, self.target, self.session = router, endpoint, target, session
        self.host = host
        self.opener_id = opener_id
        self.away = away or bool(host)  # in the browser of another PC, where someone may be looking and this disk is not there
        self.browser_context_id = browser_context_id
        self.captures_downloads = captures_downloads and not self.away
        self.ended = False
        self.helpers = router.helpers
        self.ws_url = ws_url
        self.frame_ids = {target} if target else set()
        self._child_sessions = {}
        self._child_seq = 0
        self._needs_oopif_scan = False
        self.ax_queue = deque(maxlen=ax.EVENT_BUFFER)
        self.network_entries = {}
        self.websocket_entries = {}
        self.sse_entries = {}
        self._sse_next_seq = 1
        self._stream_payloads = _StreamPayloads()
        self._network_seq = 0
        self._turn_network_seq = 0
        self._waited_requests = set()
        self._waited_responses = set()
        self.download_entries = {}
        self.download_reports = []
        self._waited_downloads = set()
        self._finalizing_downloads = set()
        self.inflight = {}
        self.last_net = 0.0
        self.dialog_accept = False
        self.dialog_reports = []
        self.interceptor = None
        self.tracer = None
        self._viewport = None
        self._emulation = {}
        self._cleared = []
        self.url = None
        self.effect = False
        self.buffer = []
        self.lock = threading.RLock()
        self._ax_factory = ax_factory
        self._ax = None
        self._probe_pool = None
        self.scripted_at = 0.0
        self.awaited = 0.0
        self.deadline = math.inf
        self.namespace = self._namespace()
        router.register(self)

    def join(self, session):
        """The same tab on a new session, with the cells' variables."""
        self._cleared = list(dict.fromkeys([*self._cleared, *self.overrides()]))
        self.stop_interceptor()
        self.stop_tracer()
        self._viewport = None
        self._emulation.clear()
        self.router.unregister(self.session)
        with self.lock:
            for info in self._child_sessions.values():
                info["init_done"].set()
            self._child_sessions.clear()
            self.frame_ids = {self.target} if self.target else set()
            helpers = self._ax
        if helpers is not None and hasattr(helpers, "clear_sessions"):
            helpers.clear_sessions()
        self.session, self.ended, self.inflight = session, False, {}
        self._needs_oopif_scan = True
        self.router.register(self)

    def _tracer_active(self):
        recorder = self.tracer
        if recorder is None:
            return False
        status = getattr(recorder, "status", None)
        if callable(status):
            snapshot = status()
            if isinstance(snapshot, dict):
                return bool(snapshot.get("active", True))
        return True

    def child_depth(self, session_id):
        with self.lock:
            if session_id == self.session:
                return 0
            info = self._child_sessions.get(session_id)
            return info["depth"] if info is not None else 0

    def on_child_attached(self, child_session, parent_session, target_id, url, depth):
        with self.lock:
            if child_session in self._child_sessions:
                return
            self._child_seq += 1
            self._child_sessions[child_session] = {
                "session_id": child_session,
                "parent_session": parent_session,
                "target_id": target_id,
                "url": url,
                "depth": depth,
                "order": self._child_seq,
                "init_done": threading.Event(),
            }
            if isinstance(target_id, str) and target_id:
                self.frame_ids.add(target_id)

    def _attach_oopif_frame(self, parent_session, frame_id, url=""):
        if not isinstance(frame_id, str) or not frame_id:
            return None
        with self.lock:
            for existing_sid, info in self._child_sessions.items():
                if info.get("target_id") == frame_id:
                    return existing_sid
            depth = self.child_depth(parent_session) + 1
        if depth > MAX_IFRAME_DEPTH:
            return None
        try:
            attached = self.helpers.cdp(
                "Target.attachToTarget",
                targetId=frame_id,
                flatten=True,
                _response_timeout=CHILD_INIT_TIMEOUT,
            )
        except Exception:
            return None
        child_session = attached.get("sessionId") if isinstance(attached, dict) else None
        if not isinstance(child_session, str) or not child_session:
            return None
        self.on_child_attached(child_session, parent_session, frame_id, url, depth)
        self.router.register_child(child_session, self)
        self._init_child_session(child_session, depth)
        return child_session

    def on_frame_removed(self, frame_id):
        with self.lock:
            matches = [sid for sid, info in self._child_sessions.items() if info.get("target_id") == frame_id]
        removed = set()
        for sid in matches:
            removed.update(self.on_child_detached(sid))
        return removed

    def _discover_child_oopifs(self, parent_session):
        depth = self.child_depth(parent_session) + 1
        if depth > MAX_IFRAME_DEPTH:
            return
        try:
            targets = self.helpers.cdp("Target.getTargets", _response_timeout=CHILD_INIT_TIMEOUT).get("targetInfos") or []
        except Exception:
            return
        with self.lock:
            known = {info.get("target_id") for info in self._child_sessions.values() if info.get("target_id")}
        for info in targets:
            if info.get("type") != "iframe":
                continue
            tid = info.get("targetId")
            if not isinstance(tid, str) or not tid or tid in known:
                continue
            try:
                owner = self._raw("DOM.getFrameOwner", {"frameId": tid, "_response_timeout": CHILD_INIT_TIMEOUT}, session_id=parent_session)
            except Exception:
                continue
            if not owner.get("backendNodeId"):
                continue
            known.add(tid)
            self._attach_oopif_frame(parent_session, tid, url=info.get("url") or "")

    def _init_child_session(self, child_session, depth):
        with self.lock:
            info = self._child_sessions.get(child_session)
        if info is None:
            return
        init_done = info["init_done"]
        try:
            # external: browser_harness 0.1.16 strips session_id on Target.* calls, so nested OOPIFs attach via
            # Page.frameDetached(reason="swap") and DOM.getFrameOwner-verified discovery rather than session-level Target.setAutoAttach.
            for domain in CHILD_DOMAINS:
                self.helpers.cdp(domain + ".enable", session_id=child_session, _response_timeout=CHILD_INIT_TIMEOUT)
            if depth < MAX_IFRAME_DEPTH:
                self._discover_child_oopifs(child_session)
        except Exception as error:
            if SESSION_ENDED in str(error):
                removed = self.on_child_detached(child_session)
                for sid in removed:
                    self.router.unregister_child(sid)
        finally:
            init_done.set()

    def on_child_detached(self, child_session):
        removed = set()
        with self.lock:
            queue = [child_session]
            while queue:
                sid = queue.pop()
                if sid in removed:
                    continue
                info = self._child_sessions.pop(sid, None)
                if info is not None:
                    info["init_done"].set()
                    removed.add(sid)
                    for child_sid, child_info in list(self._child_sessions.items()):
                        if child_info["parent_session"] == sid:
                            queue.append(child_sid)
            if removed:
                for key in [k for k in self.inflight if isinstance(k, tuple) and k[0] in removed]:
                    self.inflight.pop(key, None)
            helpers = self._ax
        if removed and helpers is not None and hasattr(helpers, "on_child_detached"):
            helpers.on_child_detached(removed)
        return removed

    def child_sessions_snapshot(self):
        with self.lock:
            items = list(self._child_sessions.values())
        items.sort(key=lambda item: (item["depth"], item["order"]))
        return items

    def owned_sessions(self):
        with self.lock:
            return [self.session, *self._child_sessions.keys()]

    def is_owned_session(self, session_id):
        if session_id == self.session:
            return True
        with self.lock:
            return session_id in self._child_sessions

    def _ancestor_chain(self, session_id):
        """Return [(parent_session, child_frame_id), ...] walking from session_id up to self.session."""
        chain = []
        seen = set()
        current = session_id
        with self.lock:
            while current and current != self.session and current not in seen:
                seen.add(current)
                info = self._child_sessions.get(current)
                if info is None:
                    break
                parent = info["parent_session"]
                frame_id = info["target_id"]
                chain.append((parent, frame_id))
                current = parent
        return chain

    def _resolve_node(self, id):
        helpers = self._ax
        if helpers is not None and hasattr(helpers, "_resolve_target"):
            session_id, backend_id = helpers._resolve_target(id)
            return (session_id or self.session, backend_id)
        return (self.session, id)

    def _scroll_ancestors(self, session_id):
        chain = self._ancestor_chain(session_id)
        for parent_session, frame_id in reversed(chain):
            if not frame_id:
                continue
            with contextlib.suppress(Exception):
                owner = self._raw("DOM.getFrameOwner", {"frameId": frame_id}, session_id=parent_session)
                owner_backend_id = owner.get("backendNodeId")
                if owner_backend_id:
                    # Inside another frame the outer one can scroll later, in its own process, so an unmoved quad proves nothing.
                    before = self._frame_owner_quad_or_none(parent_session, frame_id) if parent_session == self.session else None
                    self._raw("DOM.scrollIntoViewIfNeeded", {"backendNodeId": owner_backend_id}, session_id=parent_session)
                    # Only a scroll needs a new frame before the click lands, and a background tab draws about one a second.
                    if before is not None and self._frame_owner_quad_or_none(parent_session, frame_id) == before:
                        continue
                    self._raw(
                        "Runtime.evaluate",
                        {
                            "expression": "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))",
                            "awaitPromise": True,
                            "_response_timeout": 1.0,
                        },
                        session_id=parent_session,
                    )

    def _frame_owner_quad(self, parent_session, frame_id):
        """The corners of a frame's content in its parent, as CSS transforms draw them: top left, clockwise."""
        owner = self._raw("DOM.getFrameOwner", {"frameId": frame_id}, session_id=parent_session)
        owner_backend_id = owner.get("backendNodeId")
        if not owner_backend_id:
            raise RuntimeError(f"Frame owner unavailable for {frame_id}")
        content = None
        with contextlib.suppress(Exception):
            model = self._raw("DOM.getBoxModel", {"backendNodeId": owner_backend_id}, session_id=parent_session).get("model") or {}
            content = model.get("content")
        if content and len(content) >= 8:
            return content
        quads = self._raw("DOM.getContentQuads", {"backendNodeId": owner_backend_id}, session_id=parent_session).get("quads")
        if not quads:
            raise RuntimeError("Target frame is hidden or has zero size")
        return quads[0]

    def _frame_owner_quad_or_none(self, parent_session, frame_id):
        with contextlib.suppress(Exception):
            return self._frame_owner_quad(parent_session, frame_id)
        return None

    def _into_parent(self, session_id, quad, points):
        """Maps points of a frame's viewport onto its quad, so a scaled or rotated frame is hit where it is drawn."""
        size = self._raw("Runtime.evaluate", {"expression": "[innerWidth, innerHeight]", "returnByValue": True}, session_id=session_id)
        width, height = size["result"]["value"]
        if not width or not height:
            raise RuntimeError("Target frame is hidden or has zero size")
        x0, y0, x1, y1, x3, y3 = quad[0], quad[1], quad[2], quad[3], quad[6], quad[7]
        return [(x0 + (x1 - x0) * x / width + (x3 - x0) * y / height,
                 y0 + (y1 - y0) * x / width + (y3 - y0) * y / height) for x, y in points]

    def _translate_point(self, session_id, x, y):
        point = (float(x), float(y))
        for parent_session, frame_id in self._ancestor_chain(session_id):
            point = self._into_parent(session_id, self._frame_owner_quad(parent_session, frame_id), [point])[0]
            session_id = parent_session
        return point

    def _translate_box(self, session_id, x1, y1, x2, y2):
        left, top, right, bottom = float(x1), float(y1), float(x2), float(y2)
        for parent_session, frame_id in self._ancestor_chain(session_id):
            quad = self._frame_owner_quad(parent_session, frame_id)
            corners = self._into_parent(session_id, quad, [(left, top), (right, top), (right, bottom), (left, bottom)])
            left = max(min(x for x, _ in corners), min(quad[::2]))
            top = max(min(y for _, y in corners), min(quad[1::2]))
            right = min(max(x for x, _ in corners), max(quad[::2]))
            bottom = min(max(y for _, y in corners), max(quad[1::2]))
            if right <= left or bottom <= top:
                raise RuntimeError("Target is outside the visible page")
            session_id = parent_session
        return left, top, right, bottom

    def overrides(self):
        """What this worker holds on the tab and a new session starts without."""
        active = {
            "viewport": self._viewport is not None,
            "emulation": bool(self._emulation),
            "interception": self.interceptor is not None,
            "tracing": self._tracer_active(),
        }
        return [name for name, on in active.items() if on]

    def take_cleared(self):
        cleared, self._cleared = self._cleared, []
        return cleared

    # --- events ---

    def on_event(self, event):
        method, params = event.get("method", ""), event.get("params") or {}
        event_session = event.get("session_id") or self.session
        discovered_frame = None
        if method in ("Browser.downloadWillBegin", "Browser.downloadProgress", "Page.downloadWillBegin", "Page.downloadProgress"):
            return self._on_download_event(method, params)
        with self.lock:
            frame_id = params.get("frameId")
            if not frame_id and method == "Page.frameNavigated" and isinstance(params.get("frame"), dict):
                frame = params["frame"]
                frame_id = frame.get("id")
                child = self._child_sessions.get(event_session)
                if child is not None and not frame.get("parentId"):
                    if frame.get("url"):
                        child["url"] = frame["url"]
                    if isinstance(frame_id, str) and frame_id:
                        child["target_id"] = frame_id
            if isinstance(frame_id, str) and frame_id and frame_id not in self.frame_ids:
                self.frame_ids.add(frame_id)
                discovered_frame = frame_id
            if method == "Page.javascriptDialogOpening":
                result = self._prepare_dialog(params, session_id=event_session)
            else:
                if method.startswith("Network."):
                    if method in WS_EVENTS:
                        apply_websocket_event(self.websocket_entries, event, self._stream_payloads)
                    elif method == "Network.eventSourceMessageReceived":
                        apply_sse_event(self.sse_entries, event, self._next_sse_seq, self._stream_payloads, self.network_entries)
                    else:
                        apply_network_event(self.network_entries, event)
                        if method in (
                            "Network.requestWillBeSent",
                            "Network.responseReceived",
                            "Network.loadingFinished",
                            "Network.loadingFailed",
                        ):
                            apply_sse_event(self.sse_entries, event, self._next_sse_seq, self._stream_payloads, self.network_entries)
                        rid_str = str(params.get("requestId", ""))
                        entry = self.network_entries.get(rid_str) if rid_str else None
                        if entry is not None:
                            if event_session != self.session:
                                entry["childSession"] = event_session  # Chromium keeps the body in the session that made the request.
                            if method == "Network.requestWillBeSent":
                                self._network_seq += 1
                                entry["_seq"] = self._network_seq
                                entry["_request_seq"] = self._network_seq
                            elif method in ("Network.responseReceived", "Network.loadingFinished", "Network.loadingFailed"):
                                self._network_seq += 1
                                entry["_seq"] = self._network_seq
                                entry["_response_seq"] = self._network_seq
                    rid = params.get("requestId")
                    key = (event_session, rid)
                    if method == "Network.requestWillBeSent" and params.get("type") not in ("WebSocket", "EventSource", "Media", "Ping", "Manifest"):
                        self.inflight[key] = time.monotonic()
                    elif method in ("Network.loadingFinished", "Network.loadingFailed"):
                        self.inflight.pop(key, None)
                    if method not in STREAMING_ACTIVITY_EVENTS:
                        self.last_net = time.monotonic()
                self.ax_queue.append(event)
                helpers = self._ax
                pump = getattr(helpers, "_pump", None)
                result = ("ax", pump) if callable(pump) else None
        if discovered_frame is not None:
            self.router.track_frame(discovered_frame, self)
        return result

    def _next_sse_seq(self):
        seq = self._sse_next_seq
        self._sse_next_seq = seq + 1
        return seq

    def _on_download_event(self, method, params):
        guid = params.get("guid")
        if not isinstance(guid, str) or not guid:
            return None
        if method in ("Browser.downloadWillBegin", "Page.downloadWillBegin"):
            with self.lock:
                self.download_entries[guid] = {
                    "guid": guid,
                    "url": params.get("url") or "",
                    "suggestedFilename": params.get("suggestedFilename") or "download",
                    "state": "inProgress",
                    "receivedBytes": 0,
                    "totalBytes": 0,
                    "path": None,
                }
            return None
        if method in ("Browser.downloadProgress", "Page.downloadProgress"):
            state = params.get("state") or "inProgress"
            file_path = params.get("filePath")
            with self.lock:
                entry = self.download_entries.get(guid)
                if entry is None:
                    entry = {
                        "guid": guid,
                        "url": "",
                        "suggestedFilename": "download",
                        "state": "inProgress",
                        "receivedBytes": 0,
                        "totalBytes": 0,
                        "path": None,
                    }
                    self.download_entries[guid] = entry
                prev_state = entry["state"]
                if "receivedBytes" in params and params["receivedBytes"] is not None:
                    entry["receivedBytes"] = params["receivedBytes"]
                if "totalBytes" in params and params["totalBytes"] is not None:
                    entry["totalBytes"] = params["totalBytes"]
                if state == "completed":
                    if entry["state"] in ("completed", "failed") or entry["path"] is not None or guid in self._finalizing_downloads:
                        return None
                    self._finalizing_downloads.add(guid)
                    suggested = entry["suggestedFilename"]
                    return ("download", lambda: self._complete_download(guid, entry, suggested, file_path))
                entry["state"] = state
                if state == "canceled" and prev_state != "canceled":
                    self.download_reports.append(f"[download canceled] {entry['suggestedFilename']}")
        return None

    def _complete_download(self, guid, entry, suggested, file_path=None):
        try:
            with self.lock:
                claimed = {e["path"] for e in self.download_entries.values() if e.get("path")}
            final_path = self._finalize_download(guid, suggested, file_path, claimed)
            with self.lock:
                if final_path is None:
                    entry["path"] = None
                    entry["state"] = "failed"
                    self.download_reports.append(f"[download failed] {entry['suggestedFilename']}")
                else:
                    entry["path"] = final_path
                    entry["state"] = "completed"
                    self.download_reports.append(f"[download completed] {entry['suggestedFilename']} -> {final_path}")
        finally:
            with self.lock:
                self._finalizing_downloads.discard(guid)

    def _finalize_download(self, guid, suggested_filename, file_path=None, claimed=None):
        directory = downloads_dir()
        with _DOWNLOAD_FS_LOCK:
            src = None
            if isinstance(file_path, str) and file_path:
                candidate = Path(file_path)
                if candidate.is_file():
                    src = candidate
            if src is None:
                guid_path = directory / guid
                if guid_path.is_file():
                    src = guid_path
            if src is None:
                return None
            dest = _unique_download_path(directory, suggested_filename, claimed=claimed)
            if src.resolve() != dest.resolve():
                try:
                    os.replace(src, dest)
                except OSError:
                    shutil.move(str(src), str(dest))
            return str(dest)

    def _prepare_dialog(self, params, session_id=None):
        kind = params.get("type")
        accept = kind in ("alert", "beforeunload") or self.dialog_accept
        self.dialog_reports.append(f"[dialog {kind}] {ax.quote(ax.clip(params.get('message', ''), 300))} ({'accepted' if accept else 'dismissed'})")
        prompt_text = params.get("defaultPrompt", "")
        target_session = session_id or self.session
        return ("dialog", lambda: self._handle_dialog(accept, prompt_text, target_session))

    def _handle_dialog(self, accept, prompt_text, session_id=None):
        try:
            self.helpers.cdp("Page.handleJavaScriptDialog", session_id=session_id or self.session, accept=accept,
                             promptText=prompt_text, _response_timeout=5)
        except Exception:
            pass

    # --- the AX helpers, fed this tab's events only ---

    def _ipc(self, request, response_timeout=5.0):
        if request == {"meta": "drain_events"}:
            with self.lock:
                events = list(self.ax_queue)
                self.ax_queue.clear()
            return {"events": events}
        if request == {"meta": "session"}:
            return {"session_id": self.session}
        return self._original_send(request, response_timeout)

    def _make_ax(self, cdp, log, on_event):
        # AxHelpers binds helpers._send when built and drains the daemon's shared buffer from its own thread. Give it a
        # send that answers from this tab's events, and keep the dialog policy here (it accepts every dialog).
        with _SEND_LOCK:
            self._original_send = self.helpers._send
            self.helpers._send = self._ipc
            try:
                return _TabAxHelpers(cdp, log, on_event, tab=self)
            finally:
                self.helpers._send = self._original_send

    @property
    def ax(self):
        if self._ax is None:
            factory = self._ax_factory or self._make_ax
            self._ax = factory(self._ax_cdp, self._emit, None)
        return self._ax

    def _get_probe_pool(self):
        with self.lock:
            if self._probe_pool is None:
                self._probe_pool = ThreadPoolExecutor(max_workers=AX_POOL_WORKERS)
            return self._probe_pool

    # --- CDP ---

    def _raw(self, method, params, session_id=None):
        chosen = params.pop("_response_timeout", None)
        if method == "Target.getTargetInfo":
            try:
                return self.helpers.cdp(method, _response_timeout=chosen or PAGE_TIMEOUT, targetId=self.target)
            except RuntimeError as error:
                formatted = _format_cdp_error(error)
                if formatted != str(error):
                    raise RuntimeError(formatted) from None
                raise
        target_session = session_id or self.session
        is_main = target_session == self.session
        # The host kills the worker a moment after the cell's time: a call that ends first keeps the variables and says why.
        timeout = min(chosen or PAGE_TIMEOUT, max(1.0, self.deadline - time.monotonic()))
        try:
            return self.helpers.cdp(method, session_id=target_session, _response_timeout=timeout, **params)
        except RuntimeError as error:
            raw_text = str(error)
            formatted = _format_cdp_error(error)
            if is_main:
                self.ended = self.ended or SESSION_ENDED in raw_text or SESSION_ENDED in formatted
            if formatted != raw_text:
                raise RuntimeError(formatted) from None
            raise
        except TimeoutError:
            if timeout == chosen or not is_main:
                raise
            freed = free_tab(self.helpers.cdp, self.session)
            if freed == "stopped":
                self._emit(f"[load stopped after {timeout:.0f} s: the site gave no answer]")
            raise TimeoutError(f"{method} had no answer in {timeout:.0f} s: {FREED[freed]}") from None
        except (FileNotFoundError, ConnectionError):  # the daemon ends with its browser connection
            self.ended = True
            raise RuntimeError("the connection to the browser ended") from None

    def _guard(self, method):
        if method.split(".")[0] in ("Target", "Browser") and method != "Target.getTargetInfo":
            raise Refused(f"refused: {method} would act outside the owned tab (new tabs only through the open action)")
        if method in BLOCKED_METHODS:
            raise Refused(f"refused: {method} reads profile-wide cookies outside the owned tab")

    def _allows_permission_changes(self):
        return bool(self.browser_context_id is not None or self.captures_downloads)

    def _guard_permissions(self, helper_name):
        if not self._allows_permission_changes():
            raise Refused(
                f"refused: {helper_name}() cannot change permissions in an external personal browser's default context; open a tab with isolatedContext first"
            )

    def _browser_cdp(self, method, **params):
        timeout = min(PAGE_TIMEOUT, max(1.0, self.deadline - time.monotonic()))
        try:
            return self.helpers.cdp(method, _response_timeout=timeout, **params)
        except RuntimeError as error:
            formatted = _format_cdp_error(error)
            if formatted != str(error):
                raise RuntimeError(formatted) from None
            raise
        except (FileNotFoundError, ConnectionError):
            self.ended = True
            raise RuntimeError("the connection to the browser ended") from None

    def _grant(self, descriptor, origin=None):
        params = {"permission": descriptor, "setting": "granted"}
        if origin is not None:
            params["origin"] = origin
        if self.browser_context_id is not None:
            params["browserContextId"] = self.browser_context_id
        self._browser_cdp("Browser.setPermission", **params)

    def grant_permissions(self, permissions, origin=None):
        self._guard_permissions("grant_permissions")
        requested = validate_permissions(permissions)
        normalized_origin = validate_permission_origin(origin)
        self.effect = True
        for descriptors in requested.values():
            for descriptor in descriptors:
                self._grant(descriptor, normalized_origin)
        result = {"permissions": list(requested)}
        if normalized_origin is not None:
            result["origin"] = normalized_origin
        if self.browser_context_id is not None:
            result["browserContextId"] = self.browser_context_id
        return result

    def clear_permissions(self):
        self._guard_permissions("clear_permissions")
        params = {}
        if self.browser_context_id is not None:
            params["browserContextId"] = self.browser_context_id
        self.effect = True
        self._browser_cdp("Browser.resetPermissions", **params)
        result = {"cleared": True}
        if self.browser_context_id is not None:
            result["browserContextId"] = self.browser_context_id
        return result

    def _ax_cdp(self, method, session_id=None, **params):
        self._guard(method)
        target_session = self.session
        if session_id is not None:
            if not self.is_owned_session(session_id):
                raise RuntimeError(f"Session {session_id} is not attached to this tab")
            target_session = session_id
        if method in AX_MUTATING_METHODS:
            self.effect = True
        if method == "Runtime.callFunctionOn" and params.get("functionDeclaration") in AX_MUTATING_SCRIPTS:
            try:
                result = self._raw(method, params, session_id=target_session)
            except BaseException:
                self.effect = True
                raise
            if not (isinstance(result, dict) and result.get("exceptionDetails")):
                self.effect = True
            return result
        return self._raw(method, params, session_id=target_session)

    def cdp(self, method, session_id=None, **params):
        """The cell's CDP handle. The session is always the owned tab's, whatever the cell passes."""
        self._guard(method)
        if method == "Page.navigate":
            page_url(params.get("url"))
        params.pop("targetId", None) if method == "Target.getTargetInfo" else None
        if is_effect(method):
            self.effect = True
            if method != "Runtime.evaluate":
                self._wait_again()
        if method == "Page.captureScreenshot" and "_response_timeout" not in params:
            return self._capture(params)
        return self._raw(method, params)

    def _wait_again(self):
        """An effect the helpers did not make gets its own wait at the next read."""
        if isinstance(self._ax, _TabAxHelpers):
            self._ax.waited = 0.0

    def _emit(self, text):
        self.buffer.append(str(text) + "\n")

    def _await_action(self):
        """The first read after an action waits for it: a short while for the page to be quiet, longer only while a request it
        started has no answer. A page that never stops moving costs no more than the action itself allows."""
        helpers = self._ax
        acted_at = max(self.scripted_at, helpers.acted_at if helpers is not None and helpers.acted else 0)
        if acted_at <= self.awaited:
            return
        self.awaited = acted_at
        for cap in (ACTION_SETTLE_MS, SETTLE_MS):
            left = cap - (ax.now() - acted_at)
            if left > 0 and (cap == ACTION_SETTLE_MS or self._requesting()):
                self.ax.settle(cap_ms=left, since=acted_at)

    def _requesting(self):
        """Whether a request is in flight; one older than 1.5 s is a long poll."""
        self.router.pump()
        with self.lock:
            return any(time.monotonic() - t < 1.5 for t in self.inflight.values())

    def _poll_until(self, check, *, timeout, interval, helper_name, suffix=""):
        timeout_s = _validate_finite_number(timeout, "timeout", helper_name)
        start = time.monotonic()
        requested_deadline = start + timeout_s
        deadline = min(requested_deadline, self.deadline)
        while True:
            result = check()
            if result is not None:
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if self.deadline < requested_deadline:
                    raise TimeoutError(f"{helper_name} timed out at cell deadline{suffix}")
                raise TimeoutError(f"{helper_name} timed out after {timeout}s{suffix}")
            time.sleep(min(interval, remaining))

    def _acted(self):
        self.effect = True
        self.ax.acted = True
        self.ax.acted_at = ax.now()

    # --- helpers available to cells ---

    def _namespace(self):
        tab = self

        def echo(value):
            if value is not None and not isinstance(value, ax.Printed):
                print(repr(value))
            return None

        def goto(url, settle_ms=SETTLE_MS):
            page_url(url)
            started = ax.now()
            result = tab.cdp("Page.navigate", url=url)
            if result.get("errorText"):
                raise RuntimeError(f"goto failed: {result['errorText']}")
            tab._acted()
            tab.ax.settle(cap_ms=settle_ms, since=started)
            print(f"[ok] goto {url}")
            return ax.Printed(url)

        def _history_step(delta, name, settle_ms):
            history = tab.cdp("Page.getNavigationHistory") or {}
            entries = history.get("entries")
            idx = history.get("currentIndex")
            target = idx + delta if isinstance(idx, int) and not isinstance(idx, bool) else -1
            if not isinstance(entries, list) or not 0 <= target < len(entries):
                direction = "previous" if delta < 0 else "next"
                raise RuntimeError(f"{name} failed: no {direction} history entry")
            entry = entries[target]
            if not isinstance(entry, dict) or "id" not in entry:
                raise RuntimeError(f"{name} failed: history entry missing id")
            started = ax.now()
            tab.cdp("Page.navigateToHistoryEntry", entryId=entry["id"])
            tab._acted()
            tab.ax.settle(cap_ms=settle_ms, since=started)
            url = entry.get("url", "")
            print(f"[ok] {name} {url}".rstrip())
            return ax.Printed(url)

        def back(settle_ms=SETTLE_MS):
            return _history_step(-1, "back", settle_ms)

        def forward(settle_ms=SETTLE_MS):
            return _history_step(1, "forward", settle_ms)

        def reload(ignore_cache=False, settle_ms=SETTLE_MS):
            if not isinstance(ignore_cache, bool):
                raise ValueError("reload(ignore_cache=...) must be a boolean")
            started = ax.now()
            tab.cdp("Page.reload", ignoreCache=ignore_cache)
            tab._acted()
            tab.ax.settle(cap_ms=settle_ms, since=started)
            print("[ok] reload (ignore_cache=True)" if ignore_cache else "[ok] reload")
            return ax.Printed("reload")

        def state(max=3000):
            return tab._state(max=max)

        def find(query, regex=False, context=2, max=3000):
            return tab._find(query, regex=regex, context=context, max=max)

        def unprinted(name, helper):
            def text_only(*args, **kwargs):
                current = tab.namespace.get(name)
                if current is not helper:
                    return current(*args, **kwargs)
                text = helper(*args, **kwargs)
                if tab.buffer and tab.buffer[-1] == f"{text}\n":
                    tab.buffer.pop()
                return text
            return text_only

        def click(id):
            result = tab.ax.click(id)
            tab.effect = True
            return result

        def _type_helper(id, text, enter=False):
            result = tab.ax.type(id, text, enter=enter)
            tab.effect = True
            return result

        def type_(*args, **kwargs):
            return _type_dispatch(_type_helper, *args, **kwargs)

        def press(key):
            *held, base = key.split("+") if isinstance(key, str) and len(key) > 1 else [key]
            if not all(name in MODIFIERS for name in held):
                raise ValueError(f"press() modifiers are {', '.join(MODIFIERS)}, as in Control+a")
            modifiers = sum(MODIFIERS[name] for name in set(held))
            code, text = KEYS.get(base, (None, None))
            if code is None:
                if not isinstance(base, str) or len(base) != 1:
                    raise ValueError(f"press() takes {', '.join(KEYS)} or one character, alone or after modifiers, as in Control+a")
                if "Shift" in held:
                    base = base.upper()
                code, text = ord(base.upper()), base
            fields = {"key": base if base != "Space" else " ", "code": base, "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code, "modifiers": modifiers}
            tab.cdp("Input.dispatchKeyEvent", type="rawKeyDown", **fields)
            if text and not modifiers & ~MODIFIERS["Shift"]:
                tab.cdp("Input.dispatchKeyEvent", type="char", text=text, unmodifiedText=text, **fields)
            tab.cdp("Input.dispatchKeyEvent", type="keyUp", **fields)
            tab._acted()
            print(f"[ok] press {key}")
            return ax.Printed(key)

        def scroll(dy=0, dx=0, id=None, selector=None, x=None, y=None):
            opts = validate_scroll_args(dy=dy, dx=dx, id=id, selector=selector, x=x, y=y)
            fdy, fdx = opts["dy"], opts["dx"]
            if id is not None or selector is not None:
                if fdx == 0.0 and fdy == 0.0:
                    tab._scroll_into_view(id=id, selector=selector)
                    tab._acted()
                    label = f"[{id}]" if id is not None else f"selector={selector!r}"
                    print(f"[ok] scroll into view {label}")
                    return ax.Printed("scroll")
                vx, vy, vw, vh, target_session, object_id = tab._element_box(
                    id=id, selector=selector, viewport=True, helper_name="scroll", keep_object=True
                )
                try:
                    px, py = vx + vw / 2.0, vy + vh / 2.0
                    before = tab._probe_scroll_chain(session_id=target_session, object_id=object_id, after=False)
                    if target_session != tab.session:
                        with contextlib.suppress(Exception):
                            tab.cdp("Input.dispatchMouseEvent", type="mouseMoved", x=px, y=py, _response_timeout=2)
                    tab.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=px, y=py, deltaX=fdx, deltaY=fdy)
                    after = tab._probe_scroll_chain(session_id=target_session, object_id=object_id, after=True)
                finally:
                    with contextlib.suppress(Exception):
                        tab._read("Runtime.releaseObject", session_id=target_session, objectId=object_id)
                tab._acted()
                label = f"[{id}]" if id is not None else f"selector={selector!r}"
                summary = _summarize_scroll_probe(before, after, fdx, fdy)
                print(f"[ok] scroll {label} at ({px:g}, {py:g}) dx={dx} dy={dy} {summary}")
                return ax.Printed("scroll")
            if opts["x"] is not None:
                px, py = opts["x"], opts["y"]
                before = tab._probe_scroll_chain(x=px, y=py, after=False)
                tab.cdp("Input.dispatchMouseEvent", type="mouseWheel", x=px, y=py, deltaX=fdx, deltaY=fdy)
                after = tab._probe_scroll_chain(x=px, y=py, after=True)
                tab._acted()
                summary = _summarize_scroll_probe(before, after, fdx, fdy)
                print(f"[ok] scroll at ({px:g}, {py:g}) dx={dx} dy={dy} {summary}")
                return ax.Printed("scroll")
            expr = f"(() => {{ const bx = window.scrollX, by = window.scrollY; window.scrollBy({fdx},{fdy}); return [bx, by, window.scrollX, window.scrollY]; }})()"
            result = tab.cdp("Runtime.evaluate", expression=expr, returnByValue=True)
            details = result.get("exceptionDetails") if isinstance(result, dict) else None
            if details:
                raise RuntimeError((details.get("exception") or {}).get("description") or details.get("text", "exception"))
            tab._acted()
            pos = ((result or {}).get("result") or {}).get("value") if isinstance(result, dict) else None
            if isinstance(pos, list) and len(pos) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in pos):
                bx, by, ax_, ay_ = pos
                moved_x, moved_y = ax_ - bx, ay_ - by
                if (fdx != 0.0 or fdy != 0.0) and moved_x == 0 and moved_y == 0:
                    print(
                        f"[ok] scroll dx={dx} dy={dy} (window did not move; scroll=({ax_:g}, {ay_:g}); "
                        "page may be at its scroll boundary or inside a scrollable container — "
                        "try scroll(dy, id=...) or scroll(dy, selector=...))"
                    )
                elif fdx == 0.0 and fdy == 0.0:
                    print(f"[ok] scroll dx={dx} dy={dy} (scroll=({ax_:g}, {ay_:g}))")
                else:
                    print(f"[ok] scroll dx={dx} dy={dy} (moved dx={moved_x:g} dy={moved_y:g}, scroll=({ax_:g}, {ay_:g}))")
            else:
                print(f"[ok] scroll dx={dx} dy={dy}")
            return ax.Printed("scroll")

        def upload(id, *paths):
            if tab.away:
                raise ValueError("this tab is in another PC's browser, which reads its own disk: copy the file there (scp), then cdp('DOM.setFileInputFiles', backendNodeId=id, files=[its full path on that PC])")
            files = [os.path.abspath(p) for p in paths]
            if not files or not all(os.path.isfile(p) for p in files):
                raise ValueError("upload(id, path, ...) needs existing files")
            session_id, backend_id = tab._resolve_node(id)
            if session_id == tab.session:
                tab.cdp("DOM.setFileInputFiles", backendNodeId=backend_id, files=files)
            else:
                tab.effect = True
                tab._wait_again()
                tab._raw("DOM.setFileInputFiles", {"backendNodeId": backend_id, "files": files}, session_id=session_id)
            tab._acted()
            print(f"[ok] upload [{id}] {len(files)} file(s)")
            return ax.Printed("upload")

        def _require_download_capture():
            if tab.away:
                raise ValueError("this tab is in another PC's browser, which writes downloads to its own disk: local download capture requires a local browser (without host)")
            if not tab.captures_downloads:
                raise ValueError("downloads of this browser are left alone: capture requires the browser this package starts, or a tab opened with isolatedContext")

        def downloads(state=None):
            _require_download_capture()
            if state is not None and state not in DOWNLOAD_STATES:
                raise ValueError("downloads(state=...) must be 'inProgress', 'completed', 'canceled', 'failed', or None")
            tab.router.pump()
            with tab.lock:
                entries = [dict(entry) for entry in tab.download_entries.values() if state is None or entry["state"] == state]
            return entries

        def wait_for_download(timeout=30.0, filename=None):
            _require_download_capture()
            _validate_finite_number(timeout, "timeout", "wait_for_download")
            if filename is not None and (not isinstance(filename, str) or not filename):
                raise ValueError("wait_for_download(filename=...) must be a non-empty string")
            suffix = f" matching {filename!r}" if filename is not None else ""

            def check():
                tab.router.pump()
                with tab.lock:
                    for guid, entry in tab.download_entries.items():
                        state = entry["state"]
                        if state not in ("completed", "canceled", "failed") or guid in tab._waited_downloads:
                            continue
                        if filename is not None:
                            suggested = entry.get("suggestedFilename") or ""
                            saved = os.path.basename(entry.get("path") or "")
                            if filename not in suggested and filename not in saved:
                                continue
                        tab._waited_downloads.add(guid)
                        if state == "completed":
                            return dict(entry)
                        name = entry.get("suggestedFilename") or guid
                        if state == "canceled":
                            raise RuntimeError(f"download canceled: {name}")
                        raise RuntimeError(f"download failed: {name}")
                return None

            return tab._poll_until(check, timeout=timeout, interval=0.05, helper_name="wait_for_download", suffix=suffix)

        def js(expression):
            tab._await_action()
            if JS_ACTION.search(expression):
                tab.scripted_at = ax.now()
                tab._wait_again()
            result = tab.cdp("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True, userGesture=True)
            failed = result.get("exceptionDetails") or {}
            thrown = (failed.get("exception") or {}).get("description") or ""
            # A function body: as a script, none of it ran. The same error with a stack came from an eval of a script that did run.
            if thrown.startswith("SyntaxError: Illegal return") and not failed.get("stackTrace"):
                result = tab.cdp("Runtime.evaluate", expression=f"(async () => {{{expression}\n}})()", returnByValue=True, awaitPromise=True, userGesture=True)
            if result.get("exceptionDetails"):
                details = result["exceptionDetails"]
                raise RuntimeError("JavaScript failed: " + ((details.get("exception") or {}).get("description") or details.get("text", "exception")))
            remote = result.get("result") or {}
            return remote.get("value", remote.get("unserializableValue", remote.get("description")))

        def webmcp_tools():
            return tab._webmcp_list()

        def webmcp_call(name, args=None):
            return tab._webmcp_call(name, args)

        def _visible(text, deadline=None):
            if not isinstance(text, str) or not text:
                raise ValueError("visible(text) requires a non-empty string")
            expr = f"({_VISIBLE_MATCH_JS})({json.dumps(text)})"
            effective_deadline = tab.deadline if deadline is None else min(deadline, tab.deadline)
            options = {}
            if deadline is not None:
                remaining = effective_deadline - time.monotonic()
                if remaining <= 0:
                    return None
                options["_response_timeout"] = min(PAGE_TIMEOUT, remaining)
            try:
                found = tab._read("Runtime.evaluate", expression=expr, returnByValue=True, **options)
            except TimeoutError:
                if deadline is not None:
                    return None
                raise
            if bool((found.get("result") or {}).get("value")):
                return True
            with contextlib.suppress(Exception):
                tab.router.pump()
            children = tab.child_sessions_snapshot()
            if not children:
                return False

            def probe_child(info):
                sid = info["session_id"]
                init_done = info.get("init_done")
                if init_done is not None and not init_done.is_set():
                    remaining = effective_deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    wait_s = min(CHILD_PROBE_TIMEOUT, CHILD_INIT_TIMEOUT, remaining)
                    init_done.wait(timeout=wait_s)
                    if not init_done.is_set() and effective_deadline - time.monotonic() <= 0:
                        return None
                if not tab.is_owned_session(sid):
                    return False
                remaining = effective_deadline - time.monotonic()
                if remaining <= 0:
                    return None
                timeout_s = min(CHILD_PROBE_TIMEOUT, remaining)
                try:
                    child_found = tab._read(
                        "Runtime.evaluate",
                        session_id=sid,
                        _response_timeout=timeout_s,
                        expression=expr,
                        returnByValue=True,
                    )
                except TimeoutError:
                    return None if deadline is not None else False
                except Exception:
                    return False
                return bool((child_found.get("result") or {}).get("value"))

            if len(children) == 1:
                if effective_deadline - time.monotonic() <= 0:
                    return None
                return probe_child(children[0])

            if effective_deadline - time.monotonic() <= 0:
                return None
            pool = tab._get_probe_pool()
            futures = [pool.submit(probe_child, info) for info in children]
            as_completed_timeout = (
                max(0.0, effective_deadline - time.monotonic())
                if math.isfinite(effective_deadline)
                else None
            )
            incomplete = False
            try:
                for future in as_completed(futures, timeout=as_completed_timeout):
                    result = future.result()
                    if result is True:
                        for pending in futures:
                            pending.cancel()
                        return True
                    if result is None:
                        incomplete = True
            except TimeoutError:
                for pending in futures:
                    pending.cancel()
                return None
            return None if incomplete else False

        def visible(text):
            return bool(_visible(text))

        def wait_for(condition, timeout=10.0, gone=False):
            if not isinstance(gone, bool):
                raise ValueError("wait_for(gone=...) must be a boolean")
            if not callable(condition) and (not isinstance(condition, str) or not condition):
                raise ValueError("wait_for(condition, ...) requires a callable or a non-empty string")
            timeout_s = _validate_finite_number(timeout, "timeout", "wait_for")
            poll_deadline = min(time.monotonic() + timeout_s, tab.deadline)
            if callable(condition):
                name = getattr(condition, "__name__", None) or type(condition).__name__
                suffix = f" waiting for {name} to become falsy (gone=True)" if gone else f" waiting for {name} to become truthy"
            else:
                suffix = f" waiting for {condition!r} to disappear (gone=True)" if gone else f" waiting for {condition!r} to appear"

            def check():
                if callable(condition):
                    ok = bool(condition())
                else:
                    ok = _visible(condition, deadline=poll_deadline)
                    if ok is None:
                        return None
                matched = (not ok) if gone else ok
                return True if matched else None

            return tab._poll_until(check, timeout=timeout, interval=0.1, helper_name="wait_for", suffix=suffix)

        def wait_for_network_idle(timeout=10.0, idle_ms=500):
            _validate_finite_number(timeout, "timeout", "wait_for_network_idle")
            idle_limit_ms = _validate_finite_number(idle_ms, "idle_ms", "wait_for_network_idle", allow_zero=True)

            def check():
                busy = tab._requesting()
                if not busy and (time.monotonic() - tab.last_net) * 1000 >= idle_limit_ms:
                    return True
                return None

            return tab._poll_until(check, timeout=timeout, interval=0.05, helper_name="wait_for_network_idle")

        def _wait_for_network_entry(
            helper_name,
            waited_set,
            seq_key,
            *,
            url_or_predicate,
            timeout,
            method,
            resource_type,
            action,
            require_response=False,
            status=None,
            include_body=False,
            max_body=NETWORK_BODY_DEFAULT_LIMIT,
        ):
            method_upper = method.upper() if method is not None else None
            if action is not None:
                tab.router.pump()
                with tab.lock:
                    cursor = tab._network_seq
                action()
            else:
                with tab.lock:
                    cursor = tab._turn_network_seq

            def mark_waited(rid):
                with tab.lock:
                    waited_set.add(rid)
                    if len(waited_set) > NETWORK_LIMIT * 2:
                        waited_set.intersection_update(tab.network_entries)

            def check():
                tab.router.pump()
                with tab.lock:
                    candidates = []
                    for rid, entry in tab.network_entries.items():
                        if rid in waited_set:
                            continue
                        if entry.get(seq_key, 0) <= cursor:
                            continue
                        failed = False
                        if require_response:
                            failed = "errorText" in entry
                            if not entry.get("finished") and not failed:
                                continue
                        if method_upper and entry.get("method", "").upper() != method_upper:
                            continue
                        if resource_type and entry.get("resourceType") != resource_type:
                            continue
                        if require_response and status is not None:
                            entry_status = entry.get("status")
                            if failed:
                                if entry_status is not None and entry_status != status:
                                    continue
                            elif entry_status != status:
                                continue
                        candidates.append((rid, failed, _public_network_entry(entry)))
                for rid, failed, snapshot in candidates:
                    if _match_url_or_predicate(url_or_predicate, snapshot):
                        if failed:
                            mark_waited(rid)
                            target = snapshot.get("url") or rid
                            raise RuntimeError(f"{helper_name} failed for {target}: {snapshot.get('errorText', 'loadingFailed')}")
                        if include_body:
                            try:
                                snapshot["responseBody"] = network_body(rid, max_chars=max_body)
                            except RuntimeError as error:
                                snapshot["responseBody"] = None
                                snapshot["responseBodyError"] = str(error)
                        mark_waited(rid)
                        return snapshot
                return None

            return tab._poll_until(
                check,
                timeout=timeout,
                interval=0.05,
                helper_name=helper_name,
                suffix=_wait_suffix(url_or_predicate),
            )

        def wait_for_request(url_or_predicate=None, timeout=10.0, method=None, resource_type=None, action=None):
            canonical_resource_type = _validate_network_wait_args(
                "wait_for_request",
                url_or_predicate=url_or_predicate,
                timeout=timeout,
                method=method,
                resource_type=resource_type,
                action=action,
            )
            return _wait_for_network_entry(
                "wait_for_request",
                tab._waited_requests,
                "_request_seq",
                url_or_predicate=url_or_predicate,
                timeout=timeout,
                method=method,
                resource_type=canonical_resource_type,
                action=action,
            )

        def wait_for_response(
            url_or_predicate=None,
            timeout=10.0,
            method=None,
            status=None,
            resource_type=None,
            include_body=False,
            max_body=NETWORK_BODY_DEFAULT_LIMIT,
            action=None,
        ):
            canonical_resource_type = _validate_network_wait_args(
                "wait_for_response",
                url_or_predicate=url_or_predicate,
                timeout=timeout,
                method=method,
                status=status,
                resource_type=resource_type,
                include_body=include_body,
                max_body=max_body,
                action=action,
            )
            return _wait_for_network_entry(
                "wait_for_response",
                tab._waited_responses,
                "_request_seq" if action is not None else "_response_seq",
                url_or_predicate=url_or_predicate,
                timeout=timeout,
                method=method,
                resource_type=canonical_resource_type,
                action=action,
                require_response=True,
                status=status,
                include_body=include_body,
                max_body=max_body,
            )

        def network(urlContains=None, **criteria):
            if urlContains is not None:
                criteria["urlContains"] = urlContains
            criteria = network_filter(criteria)
            tab.router.pump()
            with tab.lock:
                entries = list(tab.network_entries.values())
            return [_public_network_entry(item)
                    for item in entries
                    if (not criteria.get("method") or item.get("method", "").upper() == criteria["method"].upper())
                    and (not criteria.get("urlContains") or criteria["urlContains"] in item.get("url", ""))
                    and (not criteria.get("resourceType") or item.get("resourceType") == criteria["resourceType"])
                    and (criteria.get("status") is None or item.get("status") == criteria["status"])]

        def network_body(request_id, max_chars=NETWORK_BODY_DEFAULT_LIMIT):
            _validate_request_id(request_id, "network_body")
            _validate_body_limit(max_chars, "max_chars", "network_body")
            try:
                with tab.lock:
                    child = tab.network_entries.get(request_id, {}).get("childSession")
                result = tab._read("Network.getResponseBody", session_id=child, requestId=request_id)
            except Exception as error:
                raise RuntimeError(f"network_body failed for {request_id!r}: {error}") from None
            raw_body = result.get("body") if isinstance(result, dict) else ""
            body = raw_body if isinstance(raw_body, str) else ""
            base64_encoded = bool(result.get("base64Encoded", False)) if isinstance(result, dict) else False
            total_length = len(body)
            return {
                "requestId": request_id,
                "body": body[:max_chars],
                "base64Encoded": base64_encoded,
                "truncated": total_length > max_chars,
                "totalLength": total_length,
            }

        def network_detail(request_id, include_body=False, redact_sensitive=True, max_body=NETWORK_BODY_DEFAULT_LIMIT):
            _validate_request_id(request_id, "network_detail")
            _validate_body_limit(max_body, "max_body", "network_detail")
            tab.router.pump()
            with tab.lock:
                entry = tab.network_entries.get(request_id)
                if entry is None:
                    raise ValueError(f"Unknown network requestId: {request_id!r}")
                snapshot = dict(entry)
                req_headers = dict(entry.get("requestHeaders") or {})
                resp_headers = dict(entry.get("responseHeaders") or {})
            detail = _public_network_entry(snapshot)
            redact = bool(redact_sensitive)
            detail["requestHeaders"] = _format_headers(req_headers, redact_sensitive=redact)
            detail["responseHeaders"] = _format_headers(resp_headers, redact_sensitive=redact)
            if include_body:
                try:
                    detail["responseBody"] = network_body(request_id, max_chars=max_body)
                except RuntimeError as error:
                    detail["responseBody"] = None
                    detail["responseBodyError"] = str(error)
            return detail

        def websockets(urlContains=None, state=None):
            _validate_optional_filter_str(urlContains, "urlContains", "websockets")
            if state is not None and (not isinstance(state, str) or state not in WS_STATES):
                raise ValueError(f"websockets(state=...) must be one of: {', '.join(sorted(WS_STATES))}")
            tab.router.pump()
            with tab.lock:
                entries = list(tab.websocket_entries.values())
                result = []
                for item in entries:
                    if urlContains is not None and urlContains not in item["url"]:
                        continue
                    if state is not None and item["state"] != state:
                        continue
                    result.append({
                        "requestId": item["requestId"],
                        "url": item["url"],
                        "state": item["state"],
                        "status": item["status"],
                        "sentCount": item["sentCount"],
                        "receivedCount": item["receivedCount"],
                        "droppedFrames": item["droppedFrames"],
                        "errorMessage": item["errorMessage"],
                    })
            return result

        def websocket_frames(
            request_id,
            direction=None,
            limit=STREAM_LIST_DEFAULT_LIMIT,
            since=None,
            max_payload=STREAM_PAYLOAD_DEFAULT_LIMIT,
            include_handshake=False,
            redact_sensitive=True,
        ):
            _validate_request_id(request_id, "websocket_frames")
            if direction is not None and (not isinstance(direction, str) or direction not in WS_DIRECTIONS):
                raise ValueError("websocket_frames(direction=...) must be 'sent' or 'received'")
            _validate_body_limit(limit, "limit", "websocket_frames")
            _validate_optional_since(since, "websocket_frames")
            _validate_body_limit(max_payload, "max_payload", "websocket_frames")
            tab.router.pump()
            with tab.lock:
                entry = tab.websocket_entries.get(request_id)
                if entry is None:
                    raise ValueError(f"Unknown WebSocket requestId: {request_id!r}")
                snapshot = {
                    "requestId": entry["requestId"],
                    "url": entry["url"],
                    "state": entry["state"],
                    "status": entry["status"],
                    "sentCount": entry["sentCount"],
                    "receivedCount": entry["receivedCount"],
                    "droppedFrames": entry["droppedFrames"],
                    "errorMessage": entry["errorMessage"],
                }
                req_headers = dict(entry.get("requestHeaders") or {})
                resp_headers = dict(entry.get("responseHeaders") or {})
                raw_frames = [dict(frame) for frame in entry["frames"]]
            frames = []
            total_matched = 0
            for frame in raw_frames:
                if since is not None and frame["seq"] <= since:
                    continue
                if direction is not None and frame["direction"] != direction:
                    continue
                total_matched += 1
                if len(frames) < limit:
                    payload = frame["payloadData"][:max_payload]
                    total_len = frame["totalLength"]
                    evicted = bool(frame.get("evicted", False))
                    frames.append({
                        "seq": frame["seq"],
                        "direction": frame["direction"],
                        "opcode": frame["opcode"],
                        "timestamp": frame["timestamp"],
                        "payloadData": payload,
                        "truncated": (not evicted) and (total_len > len(payload)),
                        "evicted": evicted,
                        "totalLength": total_len,
                    })
            has_more = total_matched > len(frames)
            if has_more:
                print(
                    f"[websocket_frames] warning: output truncated (returned={len(frames)}, totalMatched={total_matched}, limit={limit})"
                )
            snapshot["frames"] = frames
            snapshot["hasMore"] = has_more
            snapshot["totalMatched"] = total_matched
            if include_handshake:
                redact = bool(redact_sensitive)
                snapshot["requestHeaders"] = _format_headers(req_headers, redact_sensitive=redact)
                snapshot["responseHeaders"] = _format_headers(resp_headers, redact_sensitive=redact)
            return snapshot

        def sse_events(
            request_id=None,
            urlContains=None,
            event_name=None,
            limit=STREAM_LIST_DEFAULT_LIMIT,
            since=None,
            max_data=STREAM_PAYLOAD_DEFAULT_LIMIT,
            include_meta=False,
        ):
            if request_id is not None:
                _validate_request_id(request_id, "sse_events")
            _validate_optional_filter_str(urlContains, "urlContains", "sse_events")
            _validate_optional_filter_str(event_name, "event_name", "sse_events")
            _validate_body_limit(limit, "limit", "sse_events")
            _validate_optional_since(since, "sse_events")
            _validate_body_limit(max_data, "max_data", "sse_events")
            if not isinstance(include_meta, bool):
                raise ValueError("sse_events(include_meta=...) must be a boolean")
            tab.router.pump()
            matched = []
            stream_summaries = []
            with tab.lock:
                if request_id is not None:
                    stream = tab.sse_entries.get(request_id)
                    if stream is None:
                        raise ValueError(f"Unknown SSE requestId: {request_id!r}")
                    streams = [stream]
                else:
                    streams = list(tab.sse_entries.values())
                for stream in streams:
                    if urlContains is not None and urlContains not in stream["url"]:
                        continue
                    rid = stream["requestId"]
                    url = stream["url"]
                    state = stream["state"]
                    status = stream["status"]
                    dropped = stream["droppedEvents"]
                    error_message = stream["errorMessage"]
                    stream_summaries.append({
                        "requestId": rid,
                        "url": url,
                        "state": state,
                        "status": status,
                        "eventCount": len(stream["events"]),
                        "droppedEvents": dropped,
                        "errorMessage": error_message,
                    })
                    for ev in stream["events"]:
                        if since is not None and ev["seq"] <= since:
                            continue
                        if event_name is not None and ev["eventName"] != event_name:
                            continue
                        data = ev["data"][:max_data]
                        total_len = ev["totalLength"]
                        evicted = bool(ev.get("evicted", False))
                        matched.append({
                            "requestId": rid,
                            "url": url,
                            "state": state,
                            "status": status,
                            "seq": ev["seq"],
                            "eventName": ev["eventName"],
                            "eventId": ev["eventId"],
                            "timestamp": ev["timestamp"],
                            "data": data,
                            "truncated": (not evicted) and (total_len > len(data)),
                            "evicted": evicted,
                            "totalLength": total_len,
                            "droppedEvents": dropped,
                            "errorMessage": error_message,
                        })
            matched.sort(key=lambda item: item["seq"])
            total_matched = len(matched)
            events = matched[:limit]
            has_more = total_matched > len(events)
            if has_more:
                print(
                    f"[sse_events] warning: output truncated (returned={len(events)}, totalMatched={total_matched}, limit={limit})"
                )
            if include_meta:
                return {
                    "events": events,
                    "hasMore": has_more,
                    "totalMatched": total_matched,
                    "streams": stream_summaries,
                }
            return events

        def dialog(accept=True):
            tab.dialog_accept = bool(accept)
            return ax.Printed(f"[dialog policy] confirm/prompt will be {'accepted' if accept else 'dismissed'}")

        def intercept(rules):
            from interception import Interceptor, validate_rules
            validate_rules(rules)
            if tab.interceptor is not None:
                raise ValueError("an interceptor is already registered; intercept_status() then intercept_stop() before replacing rules")
            if tab.ws_url is None:
                raise RuntimeError("interception needs the browser WebSocket; reopen through the bridge")
            tab.interceptor = Interceptor(tab.ws_url(), tab.target, rules)
            tab.effect = True
            return tab.interceptor.status()

        def intercept_status():
            if tab.interceptor:
                return tab.interceptor.status()
            return {
                "active": False,
                "fetchEnabled": False,
                "exhausted": False,
                "events": [],
                "matches": [],
                "maxMatches": [],
                "warnings": [],
            }

        def intercept_stop():
            snapshot = intercept_status()
            tab.stop_interceptor()
            snapshot["active"] = False
            snapshot["fetchEnabled"] = False
            return snapshot

        def trace_start(
            reload=False,
            ignore_cache=False,
            auto_stop=False,
            categories=None,
            max_duration_s=30.0,
            file_path=None,
            settle_ms=SETTLE_MS,
        ):
            from tracing import TraceRecorder, resolve_trace_path, validate_categories, validate_max_duration
            if not isinstance(reload, bool):
                raise ValueError("trace_start(reload=...) must be a boolean")
            if not isinstance(ignore_cache, bool):
                raise ValueError("trace_start(ignore_cache=...) must be a boolean")
            if not isinstance(auto_stop, bool):
                raise ValueError("trace_start(auto_stop=...) must be a boolean")
            validate_categories(categories)
            validate_max_duration(max_duration_s)
            validated_path = resolve_trace_path(file_path, target=tab.target) if file_path is not None else None
            if tab._tracer_active():
                raise ValueError("a trace is already active on this tab; call trace_stop() before starting another")
            if tab.ws_url is None:
                raise RuntimeError("tracing needs the browser WebSocket; reopen through the bridge")
            if tab.tracer is not None:
                deadline = None if math.isinf(tab.deadline) else tab.deadline
                with contextlib.suppress(Exception):
                    tab.stop_tracer(deadline=deadline)
            tab.tracer = TraceRecorder(
                tab.ws_url(),
                tab.target,
                categories=categories,
                max_duration_s=max_duration_s,
                default_file_path=validated_path,
            )
            tab.effect = True
            try:
                if reload:
                    started = ax.now()
                    tab.cdp("Page.reload", ignoreCache=ignore_cache)
                    tab._acted()
                    tab.ax.settle(cap_ms=settle_ms, since=started)
                if auto_stop:
                    if not reload:
                        tab.ax.settle(cap_ms=settle_ms, since=ax.now())
                    return trace_stop(file_path=file_path)
            except BaseException:
                with contextlib.suppress(Exception):
                    tab.stop_tracer()
                raise
            return tab.tracer.status()

        def trace_status():
            if tab.tracer is not None:
                return tab.tracer.status()
            return {
                "active": False,
                "recording": False,
                "categories": [],
                "elapsedMs": 0.0,
                "maxDurationS": 0.0,
                "timedOut": False,
                "error": None,
            }

        def trace_stop(file_path=None):
            from tracing import resolve_trace_path
            recorder = tab.tracer
            if recorder is None:
                raise ValueError("no active trace on this tab; call trace_start() first")
            if file_path is not None:
                output_path = resolve_trace_path(file_path, target=tab.target)
            elif getattr(recorder, "default_file_path", None) is not None:
                output_path = recorder.default_file_path
            else:
                output_path = resolve_trace_path(None, target=tab.target)
            tab.tracer = None
            deadline = None if math.isinf(tab.deadline) else tab.deadline
            try:
                result = recorder.stop(output_path, deadline=deadline)
            except BaseException:
                with contextlib.suppress(Exception):
                    recorder.close(deadline=deadline)
                raise
            print(f"[trace] {result['path']}")
            return result

        def heap_snapshot(file_path=None, collect_gc=False, max_bytes=268435456):
            from memory import resolve_heap_snapshot_path, take_heap_snapshot, validate_collect_gc, validate_max_bytes
            validate_collect_gc(collect_gc, "heap_snapshot")
            validate_max_bytes(max_bytes)
            output_path = resolve_heap_snapshot_path(file_path, target=tab.target)
            if tab.ws_url is None:
                raise RuntimeError("heap_snapshot needs the browser WebSocket; reopen through the bridge")
            ws_url = tab.ws_url()
            if not ws_url:
                raise RuntimeError("heap_snapshot needs the browser WebSocket; reopen through the bridge")
            deadline = None if math.isinf(tab.deadline) else tab.deadline
            result = take_heap_snapshot(
                ws_url,
                tab.target,
                output_path,
                collect_gc=collect_gc,
                max_bytes=max_bytes,
                deadline=deadline,
            )
            print(f"[heap-snapshot] {result['path']}")
            return result

        def memory_metrics(collect_gc=False):
            from memory import collect_memory_metrics
            return collect_memory_metrics(tab, collect_gc=collect_gc)

        def resize(width=None, height=None, device_scale_factor=_UNSET, mobile=_UNSET, reset=False):
            return tab.apply_viewport(width=width, height=height, device_scale_factor=device_scale_factor, mobile=mobile, reset=reset)

        def emulate(
            color_scheme=None,
            reduced_motion=None,
            forced_colors=None,
            contrast=None,
            media=None,
            network=None,
            cpu_throttling_rate=None,
            geolocation=None,
            user_agent=None,
            has_touch=None,
            extra_headers=None,
            timezone=None,
            locale=None,
            reset=False,
        ):
            return tab.apply_emulation(
                color_scheme=color_scheme,
                reduced_motion=reduced_motion,
                forced_colors=forced_colors,
                contrast=contrast,
                media=media,
                network=network,
                cpu_throttling_rate=cpu_throttling_rate,
                geolocation=geolocation,
                user_agent=user_agent,
                has_touch=has_touch,
                extra_headers=extra_headers,
                timezone=timezone,
                locale=locale,
                reset=reset,
            )

        def screenshot(
            full=False,
            max_width=1280,
            id=None,
            selector=None,
            format=None,
            quality=None,
            omit_background=False,
        ):
            shot = tab.screenshot(
                full=full,
                max_width=max_width,
                id=id,
                selector=selector,
                format=format,
                quality=quality,
                omit_background=omit_background,
            )
            directory = harness_home() / "shots"
            directory.mkdir(parents=True, exist_ok=True)
            ext = SCREENSHOT_EXTENSIONS[shot["format"]]
            path = directory / f"{tab.target[:12]}-{int(time.time() * 1000)}.{ext}"
            path.write_bytes(base64.b64decode(shot["data"]))
            print(f"[screenshot] {path}")
            return ax.Printed(str(path))

        def pdf(
            landscape=False,
            display_header_footer=False,
            print_background=False,
            scale=1.0,
            paper_width=None,
            paper_height=None,
            margin_top=None,
            margin_bottom=None,
            margin_left=None,
            margin_right=None,
            page_ranges=None,
            prefer_css_page_size=False,
        ):
            doc = tab.pdf(
                landscape=landscape,
                display_header_footer=display_header_footer,
                print_background=print_background,
                scale=scale,
                paper_width=paper_width,
                paper_height=paper_height,
                margin_top=margin_top,
                margin_bottom=margin_bottom,
                margin_left=margin_left,
                margin_right=margin_right,
                page_ranges=page_ranges,
                prefer_css_page_size=prefer_css_page_size,
            )
            directory = harness_home() / "pdfs"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{tab.target[:12]}-{int(time.time() * 1000)}.pdf"
            path.write_bytes(base64.b64decode(doc["data"]))
            print(f"[pdf] {path}")
            return ax.Printed(str(path))

        def cookies(name=None, redact=None, include_meta=False):
            import storage
            return storage.list_cookies(tab, name=name, redact=redact, include_meta=include_meta)

        def cookie_set(name, value, path=None, domain=None, secure=None, http_only=None, same_site=None, expires=None):
            import storage
            return storage.set_cookie(
                tab,
                name,
                value,
                path=path,
                domain=domain,
                secure=secure,
                http_only=http_only,
                same_site=same_site,
                expires=expires,
            )

        def cookie_delete(name, path=None, domain=None):
            import storage
            return storage.delete_cookie(tab, name, path=path, domain=domain)

        def cookie_clear():
            import storage
            return storage.clear_cookies(tab)

        def local_storage(key=None, redact=None, include_meta=False):
            import storage
            return storage.read_storage(tab, "localStorage", key=key, redact=redact, include_meta=include_meta)

        def local_storage_set(key, value):
            import storage
            return storage.set_storage_item(tab, "localStorage", key, value)

        def local_storage_delete(key):
            import storage
            return storage.delete_storage_item(tab, "localStorage", key)

        def local_storage_clear():
            import storage
            return storage.clear_storage(tab, "localStorage")

        def session_storage(key=None, redact=None, include_meta=False):
            import storage
            return storage.read_storage(tab, "sessionStorage", key=key, redact=redact, include_meta=include_meta)

        def session_storage_set(key, value):
            import storage
            return storage.set_storage_item(tab, "sessionStorage", key, value)

        def session_storage_delete(key):
            import storage
            return storage.delete_storage_item(tab, "sessionStorage", key)

        def session_storage_clear():
            import storage
            return storage.clear_storage(tab, "sessionStorage")

        def storage_state_save(file_path=None):
            import storage
            return storage.save_storage_state(tab, file_path=file_path, refused_cls=Refused)

        def storage_state_load(file_path, clear=True, allow_mismatch=False):
            import storage
            return storage.load_storage_state(tab, file_path, clear=clear, allow_mismatch=allow_mismatch, refused_cls=Refused)

        def grant_permissions(permissions, origin=None):
            return tab.grant_permissions(permissions, origin=origin)

        def clear_permissions():
            return tab.clear_permissions()

        def cdp(method, session_id=None, **params):
            return tab.cdp(method, session_id=session_id, **params)

        return {"__name__": "__cell__", "__builtins__": __builtins__, "__bu_echo": echo, "__bu_state": unprinted("state", state), "__bu_find": unprinted("find", find), "json": json, "re": re, "time": time,
                "math": math, "cdp": cdp, "goto": goto, "back": back, "forward": forward, "reload": reload,
                "state": state, "find": find, "click": click, "type": type_, "press": press,
                "scroll": scroll, "upload": upload, "downloads": downloads, "wait_for_download": wait_for_download,
                "js": js, "webmcp_tools": webmcp_tools, "webmcp_call": webmcp_call,
                "visible": visible, "wait_for": wait_for, "wait_for_network_idle": wait_for_network_idle,
                "wait_for_response": wait_for_response, "wait_for_request": wait_for_request, "network": network,
                "network_detail": network_detail, "network_body": network_body,
                "websockets": websockets, "websocket_frames": websocket_frames, "sse_events": sse_events, "dialog": dialog,
                "intercept": intercept, "intercept_status": intercept_status, "intercept_stop": intercept_stop,
                "trace_start": trace_start, "trace_stop": trace_stop, "trace_status": trace_status,
                "heap_snapshot": heap_snapshot, "memory_metrics": memory_metrics,
                "cookies": cookies, "cookie_set": cookie_set, "cookie_delete": cookie_delete, "cookie_clear": cookie_clear,
                "local_storage": local_storage, "local_storage_set": local_storage_set,
                "local_storage_delete": local_storage_delete, "local_storage_clear": local_storage_clear,
                "session_storage": session_storage, "session_storage_set": session_storage_set,
                "session_storage_delete": session_storage_delete, "session_storage_clear": session_storage_clear,
                "storage_state_save": storage_state_save, "storage_state_load": storage_state_load,
                "grant_permissions": grant_permissions, "clear_permissions": clear_permissions,
                "resize": resize, "emulate": emulate, "screenshot": screenshot, "pdf": pdf}

    def _read(self, method, session_id=None, **params):
        return self._raw(method, params, session_id=session_id)

    def _webmcp_list(self, quiet=False):
        try:
            result = self._read("Runtime.evaluate", expression=WEBMCP_LIST_JS, returnByValue=True, awaitPromise=True)
        except Exception:
            if quiet:
                return []
            raise
        if result.get("exceptionDetails"):
            if quiet:
                return []
            details = result["exceptionDetails"]
            raise RuntimeError("webmcp_tools failed: " + ((details.get("exception") or {}).get("description") or details.get("text", "exception")))
        value = (result.get("result") or {}).get("value")
        return value if isinstance(value, list) else []

    def _webmcp_call(self, name, args=None):
        if not isinstance(name, str) or not name:
            raise ValueError("webmcp_call(name, args) requires a non-empty string tool name")
        payload = {} if args is None else args
        try:
            args_json = json.dumps(payload)
        except (TypeError, ValueError) as error:
            raise ValueError(f"webmcp_call args must be JSON-serializable: {error}") from None
        prev_effect = self.effect
        expr = f"({WEBMCP_CALL_JS})({json.dumps(name)}, {args_json})"
        result = self.cdp("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True, userGesture=True)
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            msg = (details.get("exception") or {}).get("description") or details.get("text", "exception")
            raise RuntimeError(f"WebMCP tool {name!r} failed: {msg}")
        outcome = (result.get("result") or {}).get("value")
        if not isinstance(outcome, dict):
            raise RuntimeError(f"WebMCP tool {name!r} returned an unexpected response")
        if outcome.get("ok") is True:
            return outcome.get("value")
        if outcome.get("kind") == "unknown":
            self.effect = prev_effect
            available = outcome.get("available") or []
            hint = f"; available: {', '.join(available)}" if available else "; page exposes no WebMCP tools"
            raise ValueError(f"Unknown WebMCP tool {name!r}{hint}")
        raise RuntimeError(f"WebMCP tool {name!r} failed: {outcome.get('error') or 'tool error'}")

    def _state(self, max=3000):
        if isinstance(self.ax, _TabAxHelpers):
            tools_box = []

            def fetch_webmcp():
                tools_box.append(self._webmcp_list(quiet=True))

            out = self.ax.state(max=max, post_settle=fetch_webmcp)
            tools = tools_box[0] if tools_box else []
        else:
            out = self.ax.state(max=max)
            tools = self._webmcp_list(quiet=True)
        names = [ax.norm(t.get("name")) for t in tools if isinstance(t, dict) and ax.norm(t.get("name"))]
        if not names:
            return out
        line = "webmcp: " + ", ".join(names)
        text = str(out)
        if text.startswith("[state] ") and "\n" in text:
            head, rest = text.split("\n", 1)
            updated = f"{head}\n{line}\n{rest}"
        else:
            updated = f"{text}\n{line}" if text else line
        if self.buffer and self.buffer[-1] == f"{text}\n":
            self.buffer[-1] = f"{updated}\n"
        else:
            self._emit(line)
        return ax.Printed(updated)

    def _find(self, query, regex=False, context=2, max=3000):
        """The lines of the whole state() that match, with their neighbours: the ids are state()'s own, so click(id) works."""
        if not isinstance(query, str) or not query:
            raise ValueError("find(query) needs a non-empty string")
        pattern = re.compile(query if regex else re.escape(query), re.IGNORECASE)
        mark = len(self.buffer)
        lines = str(self.ax.state(max=sys.maxsize)).split("\n")[:-1]  # without [/state]
        del self.buffer[mark:]
        top = 1
        while top < len(lines) and lines[top].startswith("[dialog "):
            top += 1
        head, body = lines[:top], lines[top:]
        hits = {i for i, line in enumerate(body) if pattern.search(line)}
        shown = sorted({j for i in hits for j in range(i - context, i + context + 1) if 0 <= j < len(body)} | hits)
        out, size, last = [], 0, None
        for i in shown:
            line = body[i]
            # Text between controls is joined into one line, which can be most of a page: keep what is around the match.
            if len(line) > 400 and not re.match(r"\*?\[\d+\]", line):
                match = pattern.search(line)
                start = builtins.max(0, match.start() - 150) if match else 0
                line = f"{'…' if start else ''}{line[start:start + 400]}{'…' if start + 400 < len(line) else ''}"
            if last is not None and i > last + 1:
                line = f"---\n{line}"
            size += len(line) + 1
            if out and size > max:
                out.append(f"... {sum(h >= i for h in hits)} more matching lines (narrow the query or raise max)")
                break
            out.append(line)
            last = i
        text = ax.well_formed("\n".join([*head, *(out or [f"(no matches for {query!r})"]), "[/state]"]))
        self._emit(text)
        return ax.Printed(text)

    def stop_interceptor(self, deadline=None):
        editor, self.interceptor = self.interceptor, None
        if editor is not None:
            if deadline is None:
                editor.close()
            else:
                editor.close(deadline=deadline)

    def stop_tracer(self, deadline=None):
        recorder, self.tracer = self.tracer, None
        if recorder is not None:
            if deadline is None:
                recorder.close()
            else:
                recorder.close(deadline=deadline)

    # --- running cells ---

    def _compile(self, code):
        tree = ast.parse(code, "<cell>", "exec")
        # state() and find() print when they stand alone; a cell that stores or searches one gets the text, not the print.
        alone = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("state", "find") and id(node) not in alone:
                node.func.id = f"__bu_{node.func.id}"
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = tree.body[-1]
            call = ast.Call(ast.Name("__bu_echo", ast.Load()), [last.value], [])
            tree.body[-1] = ast.copy_location(ast.Expr(ast.copy_location(call, last)), last)
        return compile(ast.fix_missing_locations(tree), "<cell>", "exec")

    def _page_url(self):
        try:
            self.url = self.helpers.cdp("Target.getTargetInfo", targetId=self.target, _response_timeout=5)["targetInfo"].get("url", "")
        except Exception:
            pass
        return self.url or ""

    def _flush_dialogs(self):
        with self.lock:
            reports, self.dialog_reports = self.dialog_reports, []
        return reports

    def _flush_downloads(self):
        with self.lock:
            reports, self.download_reports = self.download_reports, []
        return reports

    def _fresh_state_url(self):
        url = getattr(self._ax, "_last_url", None) if self._ax is not None else None
        return url if isinstance(url, str) and url else None

    def _finish(self, status, error=None, state_url=None):
        # A cell that acted ends with the page, so the next step starts from what is there now.
        if self._ax is not None and getattr(self._ax, "acted", False):
            try:
                if time.monotonic() >= self.deadline:
                    raise TimeoutError("the cell used its whole time")
                self._state()
                state_url = self._fresh_state_url()
            except Exception as failure:
                self._emit(f"[state unavailable: {str(failure)[:200]}]")
        with contextlib.suppress(Exception):
            self.router.pump()
        for report in self._flush_dialogs():
            self._emit(report)
        for report in self._flush_downloads():
            self._emit(report)
        output = "".join(self.buffer)
        if len(output) > OUTPUT_LIMIT:
            output = output[:OUTPUT_LIMIT // 2] + "\n... output cut ...\n" + output[-OUTPUT_LIMIT // 2:]
        if isinstance(state_url, str) and state_url:
            self.url = state_url
            url = state_url
        else:
            url = self._page_url()
        result = {"status": status, "output": output, "url": url}
        if error:
            result["error"] = error
        return result

    def run(self, code, on_output=None):
        """`on_output` is told each piece of text the cell prints as it happens, so a cell that never ends still shows where it was."""
        self.effect = False
        self.buffer = []
        with self.lock:
            self._turn_network_seq = self._network_seq
        stdout = _Writer(self.buffer, on_output)
        try:
            check_code(code, self.namespace)
            compiled = self._compile(code)
        except Refused as refusal:
            return self._finish("error", str(refusal))
        except SyntaxError as failure:
            return self._finish("error", f"SyntaxError: {failure.msg} (line {failure.lineno})")
        failure = None
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stdout):
            try:
                exec(compiled, self.namespace)
            except BaseException as error:  # SystemExit and KeyboardInterrupt end the cell, never the REPL
                failure = error
            finally:
                stdout.flush()
        if failure is None:
            return self._finish("ok")
        text = self._describe(failure)
        return self._finish("outcome_uncertain" if self.effect else "error", text)

    def _describe(self, failure):
        if isinstance(failure, Refused):
            return str(failure)
        frames = [f for f in traceback.extract_tb(failure.__traceback__) if f.filename == "<cell>"]
        where = f" (cell line {frames[-1].lineno})" if frames else ""
        ended = ". The next action joins the tab again, or says that it is closed" if self.ended else ""
        return f"{type(failure).__name__}: {str(failure)[:1500]}{where}{ended}"

    def state(self, max=3000):
        self.effect = False
        self.buffer = []
        stdout = _Writer(self.buffer)
        failure = None
        state_url = None
        with contextlib.redirect_stdout(stdout):
            try:
                self._state(max=max)
                state_url = self._fresh_state_url()
            except BaseException as error:
                failure = error
        return self._finish("error", self._describe(failure)) if failure else self._finish("ok", state_url=state_url)

    def _resolve_element_object(self, id=None, selector=None, *, helper_name="screenshot"):
        if helper_name == "screenshot":
            detached_msg = (
                f"Element [{id}] is detached or could not be resolved; run state() for a fresh ID, or use screenshot(full=True)"
                if id is not None
                else f"Element matching selector: {selector} is detached; retry or run state() to inspect the page"
            )
            missing_selector_msg = (
                f"No element matches selector: {selector} (selector searches only the top document; "
                "run state() and use screenshot(id=...) for elements inside iframes, or screenshot(full=True))"
            )
        else:
            detached_msg = (
                f"Element [{id}] is detached or could not be resolved; run state() for a fresh ID"
                if id is not None
                else f"Element matching selector: {selector} is detached; retry or run state() to inspect the page"
            )
            missing_selector_msg = (
                f"No element matches selector: {selector} (selector searches only the top document; "
                f"run state() and use {helper_name}(id=...) for elements inside iframes)"
            )
        target_session = self.session
        if id is not None:
            target_session, backend_id = self._resolve_node(id)
            if target_session != self.session:
                self._scroll_ancestors(target_session)
            try:
                resolved = self._read("DOM.resolveNode", session_id=target_session, backendNodeId=backend_id)
            except RuntimeError as error:
                if _CDP_DETACHED_NODE.search(str(error)):
                    raise RuntimeError(detached_msg) from None
                raise
            object_id = (resolved.get("object") or {}).get("objectId")
            if not object_id:
                raise RuntimeError(detached_msg)
        else:
            result = self._read("Runtime.evaluate", expression=f"document.querySelector({json.dumps(selector)})")
            details = result.get("exceptionDetails")
            if details:
                raise RuntimeError((details.get("exception") or {}).get("description") or details.get("text", "exception"))
            object_id = (result.get("result") or {}).get("objectId")
            if not object_id:
                raise RuntimeError(missing_selector_msg)
        return target_session, object_id, detached_msg

    def _scroll_into_view(self, id=None, selector=None):
        hidden_msg = "Target is hidden or has zero size"
        target_session, object_id, detached_msg = self._resolve_element_object(id=id, selector=selector, helper_name="scroll")
        try:
            self._read("DOM.scrollIntoViewIfNeeded", session_id=target_session, objectId=object_id)
        except RuntimeError as error:
            message = str(error)
            if _CDP_NO_LAYOUT.search(message):
                raise RuntimeError(hidden_msg) from None
            if _CDP_DETACHED_NODE.search(message):
                raise RuntimeError(detached_msg) from None
            self.effect = True
            raise
        except BaseException:
            self.effect = True
            raise
        finally:
            with contextlib.suppress(Exception):
                self._read("Runtime.releaseObject", session_id=target_session, objectId=object_id)
        self._wait_again()

    def _probe_scroll_chain(self, *, session_id=None, object_id=None, x=None, y=None, after=False):
        """Snapshot scrollable offsets along the target's ancestor chain and window; strictly non-fatal."""
        try:
            if object_id is not None:
                params = {
                    "objectId": object_id,
                    "functionDeclaration": _SCROLL_CHAIN_AFTER_FN if after else _SCROLL_CHAIN_BEFORE_FN,
                    "returnByValue": True,
                    "_response_timeout": 2.0,
                }
                if after:
                    params["awaitPromise"] = True
                result = self._read("Runtime.callFunctionOn", session_id=session_id, **params)
            elif x is not None and y is not None:
                px_js, py_js = json.dumps(float(x)), json.dumps(float(y))
                if after:
                    expr = f"(async () => {{ {_SCROLL_RAF_WAIT_JS} return ({_SCROLL_CHAIN_COLLECT_JS})(document.elementFromPoint({px_js}, {py_js})); }})()"
                else:
                    expr = f"({_SCROLL_CHAIN_COLLECT_JS})(document.elementFromPoint({px_js}, {py_js}))"
                params = {"expression": expr, "returnByValue": True, "_response_timeout": 2.0}
                if after:
                    params["awaitPromise"] = True
                result = self._read("Runtime.evaluate", **params)
            else:
                return None
        except Exception:
            return None
        if not isinstance(result, dict) or result.get("exceptionDetails"):
            return None
        return (result.get("result") or {}).get("value")

    def _element_box(self, id=None, selector=None, *, viewport=False, helper_name="screenshot", keep_object=False):
        """The page or viewport rectangle the screen shows for the element: its content quads, limited to the visible area."""
        hidden_msg = "Target is hidden or has zero size"
        target_session, object_id, detached_msg = self._resolve_element_object(id=id, selector=selector, helper_name=helper_name)
        release = True
        try:
            try:
                self._read("DOM.scrollIntoViewIfNeeded", session_id=target_session, objectId=object_id)
                quads = self._read("DOM.getContentQuads", session_id=target_session, objectId=object_id).get("quads")
            except RuntimeError as error:
                message = str(error)
                if _CDP_NO_LAYOUT.search(message):
                    raise RuntimeError(hidden_msg) from None
                if _CDP_DETACHED_NODE.search(message):
                    raise RuntimeError(detached_msg) from None
                raise
            if not quads:
                raise RuntimeError(hidden_msg)
            xs, ys = [x for quad in quads for x in quad[::2]], [y for quad in quads for y in quad[1::2]]
            if not xs or not ys or max(xs) <= min(xs) or max(ys) <= min(ys):
                raise RuntimeError(hidden_msg)
            box_left, box_top, box_right, box_bottom = min(xs), min(ys), max(xs), max(ys)
            if target_session != self.session:
                box_left, box_top, box_right, box_bottom = self._translate_box(target_session, box_left, box_top, box_right, box_bottom)
            view = self._read("Page.getLayoutMetrics")["cssVisualViewport"]
            offset_x = view.get("offsetX") or 0
            offset_y = view.get("offsetY") or 0
            left, top = max(box_left, offset_x), max(box_top, offset_y)
            width = min(box_right, offset_x + view["clientWidth"]) - left
            height = min(box_bottom, offset_y + view["clientHeight"]) - top
            if width <= 0 or height <= 0:
                raise RuntimeError("Target is outside the visible page")
            if viewport:
                if keep_object:
                    release = False
                    return left - offset_x, top - offset_y, width, height, target_session, object_id
                return left - offset_x, top - offset_y, width, height
            page_x = view.get("pageX") or 0
            page_y = view.get("pageY") or 0
            if keep_object:
                release = False
                return left - offset_x + page_x, top - offset_y + page_y, width, height, target_session, object_id
            return left - offset_x + page_x, top - offset_y + page_y, width, height
        finally:
            if release:
                with contextlib.suppress(Exception):
                    self._read("Runtime.releaseObject", session_id=target_session, objectId=object_id)

    def screenshot(
        self,
        full=False,
        max_width=1280,
        id=None,
        selector=None,
        format=None,
        quality=None,
        omit_background=False,
    ):
        opts = validate_screenshot_args(
            full=full,
            max_width=max_width,
            id=id,
            selector=selector,
            format=format,
            quality=quality,
            omit_background=omit_background,
        )
        if opts["id"] is not None or opts["selector"] is not None:
            x, y, width, height = self._element_box(id=opts["id"], selector=opts["selector"])
            capture_beyond = False
        else:
            metrics = self._read("Page.getLayoutMetrics")
            viewport = metrics.get("cssVisualViewport") or {}
            content = metrics.get("cssContentSize") or {}
            x = 0.0 if opts["full"] else float(viewport.get("pageX") or 0.0)
            y = 0.0 if opts["full"] else float(viewport.get("pageY") or 0.0)
            width = float(content.get("width") or viewport.get("clientWidth") or 1280) if opts["full"] else float(viewport.get("clientWidth") or 1280)
            height = float(content.get("height") or viewport.get("clientHeight") or 800) if opts["full"] else float(viewport.get("clientHeight") or 800)
            capture_beyond = bool(opts["full"])
        scale = min(1.0, opts["max_width"] / max(width, height))
        params = {
            "format": opts["format"],
            "captureBeyondViewport": capture_beyond,
            "clip": {"x": x, "y": y, "width": width, "height": height, "scale": scale},
        }
        if opts["quality"] is not None:
            params["quality"] = opts["quality"]
        elif opts["format"] == "jpeg":
            params["quality"] = 80
        if opts["omit_background"]:
            self._read("Emulation.setDefaultBackgroundColorOverride", color={"r": 0, "g": 0, "b": 0, "a": 0})
            try:
                shot = self._capture(params)
            finally:
                with contextlib.suppress(Exception):
                    self._read("Emulation.setDefaultBackgroundColorOverride")
        else:
            shot = self._capture(params)
        return {"data": shot["data"], "format": opts["format"], "width": round(width * scale), "height": round(height * scale), "url": self._page_url()}

    def pdf(
        self,
        landscape=False,
        display_header_footer=False,
        print_background=False,
        scale=1.0,
        paper_width=None,
        paper_height=None,
        margin_top=None,
        margin_bottom=None,
        margin_left=None,
        margin_right=None,
        page_ranges=None,
        prefer_css_page_size=False,
    ):
        params = validate_pdf_args(
            landscape=landscape,
            display_header_footer=display_header_footer,
            print_background=print_background,
            scale=scale,
            paper_width=paper_width,
            paper_height=paper_height,
            margin_top=margin_top,
            margin_bottom=margin_bottom,
            margin_left=margin_left,
            margin_right=margin_right,
            page_ranges=page_ranges,
            prefer_css_page_size=prefer_css_page_size,
        )
        try:
            result = self._read("Page.printToPDF", _response_timeout=CAPTURE_RETRY_TIMEOUT, **params)
        except Exception as error:
            msg = str(error)
            if any(token in msg.lower() for token in ("not implemented", "headless", "printtopdf")):
                raise RuntimeError(f"Page.printToPDF failed (PDF export requires a headless browser): {msg}") from None
            raise
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, str) or not data:
            raise RuntimeError("Page.printToPDF returned no PDF data")
        return {"data": data, "url": self._page_url()}

    def _capture(self, params):
        """A capture waits for a frame, and Chromium draws none for a tab that is not the front tab of its window: every second
        capture there waited for ever. A running screencast keeps the frames coming, and nobody sees the tab move. If there is
        still none, the tab is brought forward and the capture asked again, once; not on another PC, where someone may look."""
        self._read("Page.startScreencast", format="jpeg", quality=1, maxWidth=16, maxHeight=16)
        try:
            return self._read("Page.captureScreenshot", _response_timeout=CAPTURE_TIMEOUT, **params)
        except TimeoutError:
            if self.away:
                raise TimeoutError("that PC draws no picture of this tab now; read the page with state() or js()") from None
            self._read("Page.bringToFront")
            return self._read("Page.captureScreenshot", _response_timeout=CAPTURE_RETRY_TIMEOUT, **params)
        finally:
            with contextlib.suppress(Exception):
                self._read("Page.stopScreencast", _response_timeout=2)

    def apply_viewport(self, width=None, height=None, device_scale_factor=_UNSET, mobile=_UNSET, reset=False):
        spec = validate_viewport(width=width, height=height, device_scale_factor=device_scale_factor, mobile=mobile, reset=reset)
        if not spec:
            if self._viewport is not None:
                return dict(self._viewport)
            expression = "[Math.round(visualViewport.width), Math.round(visualViewport.height), devicePixelRatio]"  # a pinch zoom shrinks it
            width, height, scale = self._read("Runtime.evaluate", expression=expression, returnByValue=True)["result"]["value"]
            return {"width": width, "height": height, "deviceScaleFactor": scale, "mobile": False}
        if spec.get("reset"):
            self.cdp("Emulation.clearDeviceMetricsOverride")
            self._viewport = None
            return {"viewport": None}
        self.cdp(
            "Emulation.setDeviceMetricsOverride",
            width=spec["width"],
            height=spec["height"],
            deviceScaleFactor=float(spec["deviceScaleFactor"]),
            mobile=spec["mobile"],
        )
        self._viewport = dict(spec)
        return dict(spec)

    def _emulation_summary(self):
        summary = {}
        for k, v in self._emulation.items():
            if k == "extra_headers":
                summary[k] = _format_headers(v, redact_sensitive=True)
            elif isinstance(v, dict):
                summary[k] = dict(v)
            else:
                summary[k] = v
        return summary

    def _emulated_media_params(self, state):
        features = [{"name": css_name, "value": state[key]} for key, css_name in _MEDIA_FEATURES if key in state]
        return {"media": state.get("media", ""), "features": features}

    def apply_emulation(
        self,
        color_scheme=None,
        reduced_motion=None,
        forced_colors=None,
        contrast=None,
        media=None,
        network=None,
        cpu_throttling_rate=None,
        geolocation=None,
        user_agent=None,
        has_touch=None,
        extra_headers=None,
        timezone=None,
        locale=None,
        reset=False,
    ):
        plan = validate_emulate_args(
            color_scheme=color_scheme,
            reduced_motion=reduced_motion,
            forced_colors=forced_colors,
            contrast=contrast,
            media=media,
            network=network,
            cpu_throttling_rate=cpu_throttling_rate,
            geolocation=geolocation,
            user_agent=user_agent,
            has_touch=has_touch,
            extra_headers=extra_headers,
            timezone=timezone,
            locale=locale,
            reset=reset,
        )
        if not plan:
            return self._emulation_summary()
        if plan.get("reset"):
            self._reset_emulation(via_cdp=self.cdp, suppress_errors=False)
            return {}
        if any(key in plan for key in _MEDIA_KEYS):
            next_state = dict(self._emulation)
            if "color_scheme" in plan:
                if plan["color_scheme"] == "no-preference":
                    next_state.pop("color_scheme", None)
                else:
                    next_state["color_scheme"] = plan["color_scheme"]
            for key in ("reduced_motion", "forced_colors", "contrast"):
                if key in plan:
                    next_state[key] = plan[key]
            if "media" in plan:
                if plan["media"] == "":
                    next_state.pop("media", None)
                else:
                    next_state["media"] = plan["media"]
            self.cdp("Emulation.setEmulatedMedia", **self._emulated_media_params(next_state))
            for key in _MEDIA_KEYS:
                if key in next_state:
                    self._emulation[key] = next_state[key]
                else:
                    self._emulation.pop(key, None)
        if "network" in plan:
            stored, params = plan["network"]
            self.cdp("Network.emulateNetworkConditions", **params)
            if stored == "online":
                self._emulation.pop("network", None)
            else:
                self._emulation["network"] = stored
        if "cpu_throttling_rate" in plan:
            rate = plan["cpu_throttling_rate"]
            self.cdp("Emulation.setCPUThrottlingRate", rate=float(rate))
            if rate == 1:
                self._emulation.pop("cpu_throttling_rate", None)
            else:
                self._emulation["cpu_throttling_rate"] = rate
        if "geolocation" in plan:
            geo = plan["geolocation"]
            if geo is False:
                self.cdp("Emulation.clearGeolocationOverride")
                self._emulation.pop("geolocation", None)
            else:
                self.cdp("Emulation.setGeolocationOverride", **geo)
                self._emulation["geolocation"] = dict(geo)
                if self._allows_permission_changes():
                    self._grant({"name": "geolocation"})
                else:
                    self._emit(
                        "[warning] emulate(geolocation=...) did not auto-grant geolocation on an external personal browser's default context; open a tab with isolatedContext to auto-grant permissions"
                    )
        if "user_agent" in plan:
            ua = plan["user_agent"]
            self.cdp("Emulation.setUserAgentOverride", userAgent=ua)
            if ua == "":
                self._emulation.pop("user_agent", None)
            else:
                self._emulation["user_agent"] = ua
        if "has_touch" in plan:
            enabled = plan["has_touch"]
            self.cdp("Emulation.setTouchEmulationEnabled", enabled=enabled)
            if enabled:
                self._emulation["has_touch"] = True
            else:
                self._emulation.pop("has_touch", None)
        if "extra_headers" in plan:
            headers = plan["extra_headers"]
            self.cdp("Network.setExtraHTTPHeaders", headers=dict(headers))
            if headers:
                self._emulation["extra_headers"] = dict(headers)
            else:
                self._emulation.pop("extra_headers", None)
        if "timezone" in plan:
            tz = plan["timezone"]
            self.cdp("Emulation.setTimezoneOverride", timezoneId=tz)
            if tz == "":
                self._emulation.pop("timezone", None)
            else:
                self._emulation["timezone"] = tz
        if "locale" in plan:
            loc = plan["locale"]
            self.cdp("Emulation.setLocaleOverride", locale=loc)
            if loc == "":
                self._emulation.pop("locale", None)
            else:
                self._emulation["locale"] = loc
        return self._emulation_summary()

    def _reset_emulation(self, via_cdp, suppress_errors=True, include_viewport=False, deadline=None):
        timed_out = False

        def call(method, **params):
            nonlocal timed_out
            if timed_out:
                return
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    if not suppress_errors:
                        raise TimeoutError(f"{method} timed out")
                    return
                params["_response_timeout"] = min(2.0, remaining)
            if suppress_errors:
                try:
                    via_cdp(method, **params)
                except TimeoutError:
                    timed_out = True
                except Exception:
                    pass
            else:
                try:
                    via_cdp(method, **params)
                except TimeoutError:
                    timed_out = True
                    raise
        if include_viewport and self._viewport is not None:
            call("Emulation.clearDeviceMetricsOverride")
            self._viewport = None
        if any(key in self._emulation for key in _MEDIA_KEYS):
            call("Emulation.setEmulatedMedia", media="", features=[])
        if "network" in self._emulation:
            call("Network.emulateNetworkConditions", **NETWORK_PRESETS["online"])
        if "cpu_throttling_rate" in self._emulation:
            call("Emulation.setCPUThrottlingRate", rate=1)
        if "geolocation" in self._emulation:
            call("Emulation.clearGeolocationOverride")
        if "user_agent" in self._emulation:
            call("Emulation.setUserAgentOverride", userAgent="")
        if "has_touch" in self._emulation:
            call("Emulation.setTouchEmulationEnabled", enabled=False)
        if "extra_headers" in self._emulation:
            call("Network.setExtraHTTPHeaders", headers={})
        if "timezone" in self._emulation:
            call("Emulation.setTimezoneOverride", timezoneId="")
        if "locale" in self._emulation:
            call("Emulation.setLocaleOverride", locale="")
        self._emulation.clear()

    def clear_emulation(self, deadline=None):
        self._reset_emulation(
            via_cdp=lambda method, _response_timeout=2, **params: self.helpers.cdp(
                method, session_id=self.session, _response_timeout=_response_timeout, **params
            ),
            suppress_errors=True,
            include_viewport=True,
            deadline=deadline,
        )

    def close(self, deadline=None):
        try:
            self.stop_interceptor(deadline=deadline)
        finally:
            try:
                self.stop_tracer(deadline=deadline)
            finally:
                try:
                    self.clear_emulation(deadline=deadline)
                finally:
                    self.router.unregister(self.session)
                    with self.lock:
                        for info in self._child_sessions.values():
                            info["init_done"].set()
                        self._child_sessions.clear()
                        helpers, self._ax = self._ax, None
                        probe_pool, self._probe_pool = self._probe_pool, None
                        self.ax_queue.clear()
                    try:
                        if helpers is not None:
                            if hasattr(helpers, "clear_sessions"):
                                helpers.clear_sessions()
                            close = getattr(helpers, "close", None)
                            if callable(close):
                                close()
                            else:
                                pool = getattr(helpers, "_pool", None)
                                if pool is not None:
                                    pool.shutdown(wait=True, cancel_futures=True)
                    finally:
                        try:
                            if probe_pool is not None:
                                probe_pool.shutdown(wait=False, cancel_futures=True)
                        finally:
                            self.namespace.clear()


class _Writer(io.TextIOBase):
    def __init__(self, sink, notify=None):
        self.sink = sink
        self.notify = notify
        self._pending = []
        self._pending_chars = 0
        self._last_flush = time.monotonic()

    def writable(self):
        return True

    def write(self, text):
        self.sink.append(text)
        if self.notify is not None and text:
            self._pending.append(text)
            self._pending_chars += len(text)
            if self._pending_chars >= PROGRESS_FLUSH_CHARS or (time.monotonic() - self._last_flush) >= PROGRESS_FLUSH_INTERVAL:
                self.flush()
        return len(text)

    def flush(self):
        if self.notify is not None and self._pending:
            chunk = "".join(self._pending)
            self._pending.clear()
            self._pending_chars = 0
            self._last_flush = time.monotonic()
            self.notify(chunk)
