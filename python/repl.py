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
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ax  # noqa: E402  vendored from browser-use 1.0.12, never edited

OUTPUT_LIMIT = 1_000_000
PROGRESS_FLUSH_CHARS = 8192
PROGRESS_FLUSH_INTERVAL = 0.05
PAGE_TIMEOUT = 40.0
NETWORK_LIMIT = 256
NETWORK_HEADER_LIMIT = 64
NETWORK_HEADER_NAME_LIMIT = 256
NETWORK_HEADER_VALUE_LIMIT = 4096
NETWORK_BODY_DEFAULT_LIMIT = 65536
SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key"})
NETWORK_DETAIL_ONLY_KEYS = frozenset({"requestHeaders", "responseHeaders"})
DOWNLOAD_STATES = frozenset({"inProgress", "completed", "canceled", "failed"})
_DOWNLOAD_UNSAFE_CHARS = re.compile(r'[<>:"|?*]')
_DOWNLOAD_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DOWNLOAD_FS_LOCK = threading.RLock()
_DOWNLOAD_NEXT_COUNTER = {}
CAPTURE_TIMEOUT = 4.0
CAPTURE_RETRY_TIMEOUT = 60.0
SETTLE_MS, ACTION_SETTLE_MS = 3000, 800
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


def downloads_dir():
    directory = Path(os.environ.get("PI_BROWSER_HARNESS_HOME", Path.home() / ".cache" / "pi-browser-harness")) / "downloads"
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
    elif method == "Network.loadingFailed":
        entry["errorText"] = params.get("errorText", "loadingFailed")
    while len(entries) > NETWORK_LIMIT:
        entries.pop(next(iter(entries)))


def network_filter(criteria):
    unknown = set(criteria) - {"method", "urlContains", "resourceType", "status"}
    if unknown:
        raise ValueError(f"network() takes method, urlContains, resourceType, status; got {sorted(unknown)[0]}")
    for key in ("method", "urlContains", "resourceType"):
        if key in criteria and (not isinstance(criteria[key], str) or not 0 < len(criteria[key]) <= 512):
            raise ValueError(f"network({key}=...) must be a string of 1-512 characters")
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


_UNSET = object()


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

    def __init__(self, min_interval=0.025, max_interval=1.0, on_target_event=None):
        from browser_harness import helpers
        helpers.cdp = _guard_helper(helpers.cdp, "browser_harness.helpers.cdp")
        helpers._send = _guard_helper(helpers._send, "browser_harness.helpers._send")
        self.helpers = helpers
        self.tabs = {}
        self._targets = {}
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
        self.thread = None

    def register(self, tab):
        with self._cond:
            self.tabs[tab.session] = tab
            if tab.target:
                self._targets[tab.target] = tab
            for frame_id in tab.frame_ids:
                self._frames[frame_id] = tab
            self._resting.discard(tab.session)
            self._wake_seq += 1
            self._cond.notify_all()

    def unregister(self, session):
        with self._cond:
            removed = self.tabs.pop(session, None)
            self._resting.discard(session)
            if removed is not None:
                if removed.target and self._targets.get(removed.target) is removed:
                    self._targets.pop(removed.target, None)
                for fid in [k for k, v in self._frames.items() if v is removed]:
                    self._frames.pop(fid, None)
                for guid in [k for k, v in self._download_owners.items() if v is removed]:
                    self._download_owners.pop(guid, None)
            self._cond.notify_all()

    def get_target(self, target_id):
        with self._tabs_lock:
            return self._targets.get(target_id)

    def has_target(self, target_id):
        with self._tabs_lock:
            return target_id in self._targets

    def handle_target_event(self, method, params):
        if self._on_target_event is not None:
            self._on_target_event(method, params)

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
            return self.tabs.get(session)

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
                session = event.get("session_id") or params.get("sessionId")
                if not session and method in ("Target.targetCreated", "Target.targetInfoChanged", "Target.targetDestroyed"):
                    if self._on_target_event is not None:
                        target_events.append((method, params))
                    continue
                with self._tabs_lock:
                    tab = self.tabs.get(session) if session else None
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
        for method, params in target_events:
            try:
                self._on_target_event(method, params)
            except Exception as exc:
                failures.append(exc)
        for action in (*ax_pumps, *dialogs, *downloads):
            try:
                action()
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
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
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
    """Tab-scoped AxHelpers: Router already polls events, so skip the per-tab watch loop and shut down the pool on close."""

    def __init__(self, cdp, log=print, on_event=None):
        self._closed = False
        self.waited = 0.0
        self.waited_for = None
        super().__init__(cdp, log, on_event)

    def _watch(self):
        return

    def _visible_text(self):
        raw = super()._visible_text()
        return _VisibleTextMatcher(raw) if isinstance(raw, str) else raw

    def _point(self, id, editable_cover=False):
        try:
            return super()._point(id, editable_cover)
        except RuntimeError:
            drawn = self._on_node(id, DRAWN_JS)
            if not drawn:
                raise
            return drawn

    def settle(self, cap_ms=800, quiet_ms=80, since=0):
        """One action has one wait of up to SETTLE_MS, however many reads follow it: on a page that never stops moving, each
        read waited its whole limit again."""
        if self.waited_for != self.acted_at:
            self.waited_for, self.waited = self.acted_at, 0.0
        settled = super().settle(max(1, min(cap_ms, SETTLE_MS - self.waited)), quiet_ms, since)
        self.waited = self.waited + settled["ms"] if settled["why"] == "cap" else 0.0
        return settled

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
        self.ax_queue = deque(maxlen=ax.EVENT_BUFFER)
        self.network_entries = {}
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
        self.session, self.ended, self.inflight = session, False, {}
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
        discovered_frame = None
        if method in ("Browser.downloadWillBegin", "Browser.downloadProgress", "Page.downloadWillBegin", "Page.downloadProgress"):
            return self._on_download_event(method, params)
        with self.lock:
            frame_id = params.get("frameId")
            if not frame_id and method == "Page.frameNavigated" and isinstance(params.get("frame"), dict):
                frame_id = params["frame"].get("id")
            if isinstance(frame_id, str) and frame_id and frame_id not in self.frame_ids:
                self.frame_ids.add(frame_id)
                discovered_frame = frame_id
            if method == "Page.javascriptDialogOpening":
                result = self._prepare_dialog(params)
            else:
                if method.startswith("Network."):
                    apply_network_event(self.network_entries, event)
                    rid = params.get("requestId")
                    if method == "Network.requestWillBeSent" and params.get("type") not in ("WebSocket", "EventSource", "Media", "Ping", "Manifest"):
                        self.inflight[rid] = time.monotonic()
                    elif method in ("Network.loadingFinished", "Network.loadingFailed"):
                        self.inflight.pop(rid, None)
                    self.last_net = time.monotonic()
                self.ax_queue.append(event)
                helpers = self._ax
                pump = getattr(helpers, "_pump", None)
                result = ("ax", pump) if callable(pump) else None
        if discovered_frame is not None:
            self.router.track_frame(discovered_frame, self)
        return result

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

    def _prepare_dialog(self, params):
        kind = params.get("type")
        accept = kind in ("alert", "beforeunload") or self.dialog_accept
        self.dialog_reports.append(f"[dialog {kind}] {ax.quote(ax.clip(params.get('message', ''), 300))} ({'accepted' if accept else 'dismissed'})")
        prompt_text = params.get("defaultPrompt", "")
        return ("dialog", lambda: self._handle_dialog(accept, prompt_text))

    def _handle_dialog(self, accept, prompt_text):
        try:
            self.helpers.cdp("Page.handleJavaScriptDialog", session_id=self.session, accept=accept,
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
                return _TabAxHelpers(cdp, log, on_event)
            finally:
                self.helpers._send = self._original_send

    @property
    def ax(self):
        if self._ax is None:
            factory = self._ax_factory or self._make_ax
            self._ax = factory(self._ax_cdp, self._emit, None)
        return self._ax

    # --- CDP ---

    def _raw(self, method, params):
        chosen = params.pop("_response_timeout", None)
        if method == "Target.getTargetInfo":
            try:
                return self.helpers.cdp(method, _response_timeout=chosen or PAGE_TIMEOUT, targetId=self.target)
            except RuntimeError as error:
                formatted = _format_cdp_error(error)
                if formatted != str(error):
                    raise RuntimeError(formatted) from None
                raise
        # The host kills the worker a moment after the cell's time: a call that ends first keeps the variables and says why.
        timeout = min(chosen or PAGE_TIMEOUT, max(1.0, self.deadline - time.monotonic()))
        try:
            return self.helpers.cdp(method, session_id=self.session, _response_timeout=timeout, **params)
        except RuntimeError as error:
            raw_text = str(error)
            formatted = _format_cdp_error(error)
            self.ended = self.ended or SESSION_ENDED in raw_text or SESSION_ENDED in formatted
            if formatted != raw_text:
                raise RuntimeError(formatted) from None
            raise
        except TimeoutError:
            if timeout == chosen:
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

    def _ax_cdp(self, method, session_id=None, **params):
        self._guard(method)
        if method in AX_MUTATING_METHODS:
            self.effect = True
        if method == "Runtime.callFunctionOn" and params.get("functionDeclaration") in AX_MUTATING_SCRIPTS:
            try:
                result = self._raw(method, params)
            except BaseException:
                self.effect = True
                raise
            if not (isinstance(result, dict) and result.get("exceptionDetails")):
                self.effect = True
            return result
        return self._raw(method, params)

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

        def scroll(dy=0, dx=0):
            tab.cdp("Runtime.evaluate", expression=f"window.scrollBy({float(dx)},{float(dy)})", returnByValue=True)
            tab._acted()
            print(f"[ok] scroll dx={dx} dy={dy}")
            return ax.Printed("scroll")

        def upload(id, *paths):
            if tab.away:
                raise ValueError("this tab is in another PC's browser, which reads its own disk: copy the file there (scp), then cdp('DOM.setFileInputFiles', backendNodeId=id, files=[its full path on that PC])")
            files = [os.path.abspath(p) for p in paths]
            if not files or not all(os.path.isfile(p) for p in files):
                raise ValueError("upload(id, path, ...) needs existing files")
            tab.cdp("DOM.setFileInputFiles", backendNodeId=id, files=files)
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
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("wait_for_download(timeout=...) must be a positive number")
            if filename is not None and (not isinstance(filename, str) or not filename):
                raise ValueError("wait_for_download(filename=...) must be a non-empty string")
            start = time.monotonic()
            requested_deadline = start + float(timeout)
            deadline = min(requested_deadline, tab.deadline)
            while True:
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
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    suffix = f" matching {filename!r}" if filename is not None else ""
                    if tab.deadline < requested_deadline:
                        raise TimeoutError(f"wait_for_download timed out at cell deadline{suffix}")
                    raise TimeoutError(f"wait_for_download timed out after {timeout}s{suffix}")
                time.sleep(min(0.05, remaining))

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

        def visible(text):
            found = tab._read("Runtime.evaluate", expression=f"document.body && document.body.innerText.includes({json.dumps(text)})", returnByValue=True)
            return bool((found.get("result") or {}).get("value"))

        def wait_for(condition, timeout=10.0):
            deadline = time.monotonic() + timeout
            while True:
                ok = condition() if callable(condition) else visible(condition)
                if ok:
                    return True
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"wait_for timed out after {timeout}s")
                time.sleep(0.1)

        def wait_for_network_idle(timeout=10.0, idle_ms=500):
            deadline = time.monotonic() + timeout
            while True:
                busy = tab._requesting()
                if not busy and (time.monotonic() - tab.last_net) * 1000 >= idle_ms:
                    return True
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"network still busy after {timeout}s")
                time.sleep(0.05)

        def network(urlContains=None, **criteria):
            if urlContains is not None:
                criteria["urlContains"] = urlContains
            network_filter(criteria)
            tab.router.pump()
            with tab.lock:
                entries = list(tab.network_entries.values())
            return [{k: v for k, v in item.items() if k not in NETWORK_DETAIL_ONLY_KEYS}
                    for item in entries
                    if (not criteria.get("method") or item.get("method", "").upper() == criteria["method"].upper())
                    and (not criteria.get("urlContains") or criteria["urlContains"] in item.get("url", ""))
                    and (not criteria.get("resourceType") or item.get("resourceType") == criteria["resourceType"])
                    and (criteria.get("status") is None or item.get("status") == criteria["status"])]

        def network_body(request_id, max_chars=NETWORK_BODY_DEFAULT_LIMIT):
            _validate_request_id(request_id, "network_body")
            _validate_body_limit(max_chars, "max_chars", "network_body")
            try:
                result = tab._read("Network.getResponseBody", requestId=request_id)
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
            detail = {k: v for k, v in snapshot.items() if k not in NETWORK_DETAIL_ONLY_KEYS}
            redact = bool(redact_sensitive)
            detail["requestHeaders"] = _format_headers(req_headers, redact_sensitive=redact)
            detail["responseHeaders"] = _format_headers(resp_headers, redact_sensitive=redact)
            if include_body:
                detail["responseBody"] = network_body(request_id, max_chars=max_body)
            return detail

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
            directory = Path(os.environ.get("PI_BROWSER_HARNESS_HOME", Path.home() / ".cache" / "pi-browser-harness")) / "shots"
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
            directory = Path(os.environ.get("PI_BROWSER_HARNESS_HOME", Path.home() / ".cache" / "pi-browser-harness")) / "pdfs"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{tab.target[:12]}-{int(time.time() * 1000)}.pdf"
            path.write_bytes(base64.b64decode(doc["data"]))
            print(f"[pdf] {path}")
            return ax.Printed(str(path))

        def cookies(name=None, redact=None):
            import storage
            return storage.list_cookies(tab, name=name, redact=redact)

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

        def local_storage(key=None, redact=None):
            import storage
            return storage.read_storage(tab, "localStorage", key=key, redact=redact)

        def local_storage_set(key, value):
            import storage
            return storage.set_storage_item(tab, "localStorage", key, value)

        def local_storage_delete(key):
            import storage
            return storage.delete_storage_item(tab, "localStorage", key)

        def local_storage_clear():
            import storage
            return storage.clear_storage(tab, "localStorage")

        def session_storage(key=None, redact=None):
            import storage
            return storage.read_storage(tab, "sessionStorage", key=key, redact=redact)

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

        def storage_state_load(file_path, clear=True):
            import storage
            return storage.load_storage_state(tab, file_path, clear=clear, refused_cls=Refused)

        def cdp(method, session_id=None, **params):
            return tab.cdp(method, session_id=session_id, **params)

        return {"__name__": "__cell__", "__builtins__": __builtins__, "__bu_echo": echo, "__bu_state": unprinted("state", state), "__bu_find": unprinted("find", find), "json": json, "re": re, "time": time,
                "math": math, "cdp": cdp, "goto": goto, "back": back, "forward": forward, "reload": reload,
                "state": state, "find": find, "click": click, "type": type_, "press": press,
                "scroll": scroll, "upload": upload, "downloads": downloads, "wait_for_download": wait_for_download,
                "js": js, "webmcp_tools": webmcp_tools, "webmcp_call": webmcp_call,
                "wait_for": wait_for, "wait_for_network_idle": wait_for_network_idle, "network": network,
                "network_detail": network_detail, "network_body": network_body, "dialog": dialog,
                "intercept": intercept, "intercept_status": intercept_status, "intercept_stop": intercept_stop,
                "trace_start": trace_start, "trace_stop": trace_stop, "trace_status": trace_status,
                "cookies": cookies, "cookie_set": cookie_set, "cookie_delete": cookie_delete, "cookie_clear": cookie_clear,
                "local_storage": local_storage, "local_storage_set": local_storage_set,
                "local_storage_delete": local_storage_delete, "local_storage_clear": local_storage_clear,
                "session_storage": session_storage, "session_storage_set": session_storage_set,
                "session_storage_delete": session_storage_delete, "session_storage_clear": session_storage_clear,
                "storage_state_save": storage_state_save, "storage_state_load": storage_state_load,
                "resize": resize, "emulate": emulate, "screenshot": screenshot, "pdf": pdf}

    def _read(self, method, **params):
        return self._raw(method, params)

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

    def _finish(self, status, error=None):
        # A cell that acted ends with the page, so the next step starts from what is there now.
        if self._ax is not None and getattr(self._ax, "acted", False):
            try:
                if time.monotonic() >= self.deadline:
                    raise TimeoutError("the cell used its whole time")
                self._state()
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
        result = {"status": status, "output": output, "url": self._page_url()}
        if error:
            result["error"] = error
        return result

    def run(self, code, on_output=None):
        """`on_output` is told each piece of text the cell prints as it happens, so a cell that never ends still shows where it was."""
        self.effect = False
        self.buffer = []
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
        with contextlib.redirect_stdout(stdout):
            try:
                self._state(max=max)
            except BaseException as error:
                failure = error
        return self._finish("error", self._describe(failure)) if failure else self._finish("ok")

    def _element_box(self, id=None, selector=None):
        """The page rectangle the screen shows for the element: its content quads, limited to the visible area."""
        detached_msg = (
            f"Element [{id}] is detached or could not be resolved; run state() for a fresh ID, or use screenshot(full=True) for cross-site iframes"
            if id is not None
            else f"Element matching selector: {selector} is detached; retry or run state() to inspect the page"
        )
        hidden_msg = "Target is hidden or has zero size"
        if id is not None:
            try:
                resolved = self._read("DOM.resolveNode", backendNodeId=id)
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
                raise RuntimeError(
                    f"No element matches selector: {selector} (selector searches only the top document; "
                    "run state() and use screenshot(id=...) for same-origin iframes, or screenshot(full=True) for cross-site iframes)"
                )
        try:
            self._read("DOM.scrollIntoViewIfNeeded", objectId=object_id)
            quads = self._read("DOM.getContentQuads", objectId=object_id).get("quads")
        except RuntimeError as error:
            message = str(error)
            if _CDP_NO_LAYOUT.search(message):
                raise RuntimeError(hidden_msg) from None
            if _CDP_DETACHED_NODE.search(message):
                raise RuntimeError(detached_msg) from None
            raise
        finally:
            with contextlib.suppress(Exception):
                self._read("Runtime.releaseObject", objectId=object_id)
        if not quads:
            raise RuntimeError(hidden_msg)
        xs, ys = [x for quad in quads for x in quad[::2]], [y for quad in quads for y in quad[1::2]]
        if not xs or not ys or max(xs) <= min(xs) or max(ys) <= min(ys):
            raise RuntimeError(hidden_msg)
        view = self._read("Page.getLayoutMetrics")["cssVisualViewport"]
        left, top = max(min(xs), view["offsetX"]), max(min(ys), view["offsetY"])
        width = min(max(xs), view["offsetX"] + view["clientWidth"]) - left
        height = min(max(ys), view["offsetY"] + view["clientHeight"]) - top
        if width <= 0 or height <= 0:
            raise RuntimeError("Target is outside the visible page")
        return left - view["offsetX"] + view["pageX"], top - view["offsetY"] + view["pageY"], width, height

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
                        helpers, self._ax = self._ax, None
                        self.ax_queue.clear()
                    try:
                        if helpers is not None:
                            close = getattr(helpers, "close", None)
                            if callable(close):
                                close()
                            else:
                                pool = getattr(helpers, "_pool", None)
                                if pool is not None:
                                    pool.shutdown(wait=True, cancel_futures=True)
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
