"""REPL cells on one owned tab: a namespace per tab that survives between cells, a CDP handle that cannot leave the tab,
compact accessibility state, dialog policy and per-session event routing.

This is a mistake guard, not a sandbox: it stops a cell from driving another tab or the browser by accident. Tab
ownership itself stays in the TypeScript controller, which only ever sends this worker the target/session it owns.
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
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ax  # noqa: E402  vendored from browser-use 1.0.0, never edited

OUTPUT_LIMIT = 1_000_000
PAGE_TIMEOUT = 40.0
NETWORK_LIMIT = 256
CONSOLE_LIMIT = 256
ERROR_LIMIT = 256
CONSOLE_TEXT_LIMIT = 4096
CONSOLE_LEVELS = ("error", "warning", "info", "debug", "log")
CAPTURE_TIMEOUT = 4.0
CAPTURE_RETRY_TIMEOUT = 60.0
SETTLE_MS, ACTION_SETTLE_MS = 3000, 800

BLOCKED_MODULES = {"browser_harness", "websockets", "cdp_use", "socket", "subprocess", "ctypes", "importlib", "multiprocessing"}
BLOCKED_OS = {"system", "popen", "startfile", "execv", "execve", "execl", "execle", "execlp", "execvp", "spawnv", "spawnl",
              "spawnve", "spawnvp", "fork", "forkpty", "kill", "killpg", "posix_spawn"}
BLOCKED_NAMES = {"_send", "__import__"}
READ_METHOD = re.compile(r"^[A-Za-z]+\.(get\w*|query\w*|describe\w*|resolve\w*|search\w*|captureScreenshot|enable|disable)$")


class Refused(Exception):
    """A cell the guard stops before it runs."""


def check_code(code):
    """Refuse cells that import the transport or processes, or reach the daemon directly. Syntax errors pass: compiling reports them."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
            if (node.module or "").split(".")[0] == "os":
                blocked = [alias.name for alias in node.names if alias.name in BLOCKED_OS]
                if blocked:
                    raise Refused(f"refused: cell imports os.{blocked[0]}; cells cannot start processes")
        for name in names:
            if name.split(".")[0] in BLOCKED_MODULES:
                raise Refused(f"refused: cell imports {name}; cells reach the browser only through the helpers and cdp()")
        if isinstance(node, ast.Name) and node.id in BLOCKED_NAMES:
            raise Refused(f"refused: cell uses {node.id}; cells reach the browser only through the helpers and cdp()")
        if isinstance(node, ast.Attribute) and (node.attr in BLOCKED_NAMES or (node.attr in BLOCKED_OS and isinstance(node.value, ast.Name) and node.value.id == "os")):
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
    elif method == "Network.responseReceived":
        resp = params.get("response") or {}
        entry.update(url=entry["url"] or resp.get("url", ""), status=resp.get("status"), mimeType=resp.get("mimeType", ""))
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


def _clip_text(value, limit=CONSOLE_TEXT_LIMIT):
    text = str(value)
    return text if len(text) <= limit else text[:limit]


def _format_console_arg(arg):
    if not isinstance(arg, dict):
        return str(arg)
    if "value" in arg:
        val = arg["value"]
        if val is None:
            return "null"
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, str):
            return val
        try:
            return json.dumps(val, ensure_ascii=False)
        except Exception:
            return str(val)
    if arg.get("unserializableValue") is not None:
        return str(arg["unserializableValue"])
    if arg.get("type") == "undefined":
        return "undefined"
    preview = arg.get("preview")
    if isinstance(preview, dict):
        props = preview.get("properties")
        if isinstance(props, list) and props:
            if preview.get("subtype") == "array":
                items = [str(p.get("value", p.get("type", ""))) for p in props[:10] if isinstance(p, dict)]
                if preview.get("overflow") or len(props) > 10:
                    items.append("...")
                return "[" + ", ".join(items) + "]"
            pairs = [f"{p.get('name', '')}: {p.get('value', p.get('type', ''))}" for p in props[:10] if isinstance(p, dict)]
            if preview.get("overflow") or len(props) > 10:
                pairs.append("...")
            return "{" + ", ".join(pairs) + "}"
        if preview.get("description") is not None:
            return str(preview["description"])
    if arg.get("description") is not None:
        return str(arg["description"])
    return str(arg.get("type", ""))


def _format_stack_trace(stack_trace):
    if not isinstance(stack_trace, dict):
        return None
    frames = stack_trace.get("callFrames")
    if not isinstance(frames, list) or not frames:
        return None
    lines = []
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        fn = frame.get("functionName") or "(anonymous)"
        url = frame.get("url") or ""
        line = frame.get("lineNumber")
        col = frame.get("columnNumber")
        if isinstance(line, int) and not isinstance(line, bool):
            loc = f"{url}:{line + 1}" + (f":{col + 1}" if isinstance(col, int) and not isinstance(col, bool) else "")
        else:
            loc = url
        lines.append(f"at {fn} ({loc})" if loc else f"at {fn}")
    return _clip_text("\n".join(lines)) if lines else None


def _one_based_line(value):
    return value + 1 if isinstance(value, int) and not isinstance(value, bool) else None


def normalize_console_event(event, nav_generation):
    method, params = event.get("method", ""), event.get("params") or {}
    if method == "Runtime.consoleAPICalled":
        kind = str(params.get("type") or "log").lower()
        if kind in ("error", "assert"):
            level = "error"
        elif kind in ("warning", "warn"):
            level = "warning"
        elif kind == "info":
            level = "info"
        elif kind in ("debug", "trace", "timeend", "count"):
            level = "debug"
        else:
            level = "log"
        args = params.get("args") if isinstance(params.get("args"), list) else []
        text = _clip_text(" ".join(_format_console_arg(a) for a in args))
        ts = params.get("timestamp")
        stack_trace = params.get("stackTrace")
        frames = stack_trace.get("callFrames") if isinstance(stack_trace, dict) and isinstance(stack_trace.get("callFrames"), list) else []
        first = frames[0] if frames and isinstance(frames[0], dict) else {}
        url = first.get("url") if isinstance(first.get("url"), str) and first.get("url") else None
        line = _one_based_line(first.get("lineNumber"))
        stack = _format_stack_trace(stack_trace)
        source = "console"
    elif method == "Runtime.exceptionThrown":
        details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
        exc = details.get("exception") if isinstance(details.get("exception"), dict) else {}
        desc = exc.get("description") if isinstance(exc.get("description"), str) else ""
        if desc:
            text = _clip_text(desc.splitlines()[0])
        elif "value" in exc and exc["value"] is not None:
            prefix = details.get("text")
            text = _clip_text(f"{prefix}: {exc['value']}" if prefix else str(exc["value"]))
        else:
            text = _clip_text(details.get("text") or "Uncaught exception")
        ts = params.get("timestamp")
        stack_trace = details.get("stackTrace")
        frames = stack_trace.get("callFrames") if isinstance(stack_trace, dict) and isinstance(stack_trace.get("callFrames"), list) else []
        first = frames[0] if frames and isinstance(frames[0], dict) else {}
        url = details.get("url") if isinstance(details.get("url"), str) and details.get("url") else (first.get("url") if isinstance(first.get("url"), str) and first.get("url") else None)
        line = _one_based_line(details.get("lineNumber"))
        if line is None:
            line = _one_based_line(first.get("lineNumber"))
        stack = _format_stack_trace(stack_trace)
        if not stack and "\n" in desc:
            stack = _clip_text(desc)
        level = "error"
        source = "exception"
    elif method == "Log.entryAdded":
        raw = params.get("entry") if isinstance(params.get("entry"), dict) else {}
        raw_level = str(raw.get("level") or "log").lower()
        level = {"verbose": "debug", "debug": "debug", "info": "info", "warning": "warning", "warn": "warning", "error": "error"}.get(raw_level, "log")
        text = _clip_text(raw.get("text") or "")
        ts = raw.get("timestamp")
        url = raw.get("url") if isinstance(raw.get("url"), str) and raw.get("url") else None
        line = _one_based_line(raw.get("lineNumber"))
        stack = _format_stack_trace(raw.get("stackTrace"))
        source = "browser"
    else:
        return None
    timestamp = ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else time.time()
    item = {"timestamp": timestamp, "level": level, "source": source, "text": text, "navigation": nav_generation}
    if url:
        item["url"] = _clip_text(url)
    if line is not None:
        item["line"] = line
    if stack:
        item["stack"] = stack
    return item


def console_filter(level=None, textContains=None, all=False, clear=False, **extra):
    if extra:
        raise ValueError(f"console() takes level, textContains, all, clear; got {sorted(extra)[0]}")
    if level is not None and (not isinstance(level, str) or level not in CONSOLE_LEVELS):
        raise ValueError(f"console(level=...) must be one of {', '.join(CONSOLE_LEVELS)}")
    if textContains is not None and (not isinstance(textContains, str) or not 0 < len(textContains) <= 512):
        raise ValueError("console(textContains=...) must be a string of 1-512 characters")
    if not isinstance(all, bool):
        raise ValueError("console(all=...) must be a boolean")
    if not isinstance(clear, bool):
        raise ValueError("console(clear=...) must be a boolean")
    return {"level": level, "textContains": textContains, "all": all, "clear": clear}


def errors_filter(textContains=None, all=False, clear=False, **extra):
    if extra:
        raise ValueError(f"errors() takes textContains, all, clear; got {sorted(extra)[0]}")
    if textContains is not None and (not isinstance(textContains, str) or not 0 < len(textContains) <= 512):
        raise ValueError("errors(textContains=...) must be a string of 1-512 characters")
    if not isinstance(all, bool):
        raise ValueError("errors(all=...) must be a boolean")
    if not isinstance(clear, bool):
        raise ValueError("errors(clear=...) must be a boolean")
    return {"textContains": textContains, "all": all, "clear": clear}


def page_url(value):
    u = urlparse(value) if isinstance(value, str) and len(value) <= 8192 else None
    if u is None or u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
        raise ValueError("goto() takes an http(s) URL without credentials, up to 8192 characters")
    return value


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


class Router:
    """Drains the daemon's event buffer once and hands each event to the tab that owns its session."""

    def __init__(self, min_interval=0.025):
        from browser_harness import helpers
        self.helpers = helpers
        self.tabs = {}
        self.lock = threading.Lock()
        self.min_interval = min_interval
        self.thread = None

    def register(self, tab):
        self.tabs[tab.session] = tab

    def unregister(self, session):
        self.tabs.pop(session, None)

    def pump(self):
        with self.lock:
            events = self.helpers._send({"meta": "drain_events"}).get("events", [])
            for event in events:
                params = event.get("params") or {}
                tab = self.tabs.get(event.get("session_id") or params.get("sessionId"))
                if tab is not None:
                    tab.on_event(event)

    def start(self):
        if self.thread is not None:
            return

        def loop():
            while True:
                try:
                    self.pump()
                    time.sleep(self.min_interval)
                except Exception:  # daemon not up yet or restarting
                    time.sleep(0.5)
        self.thread = threading.Thread(target=loop, daemon=True, name="pi-event-router")
        self.thread.start()


_SEND_LOCK = threading.Lock()


class _TabAxHelpers(ax.AxHelpers):
    """Tab-scoped AxHelpers: Router already polls events, so skip the per-tab watch loop and shut down the pool on close."""

    def __init__(self, cdp, log=print, on_event=None):
        self._closed = False
        super().__init__(cdp, log, on_event)

    def _watch(self):
        return

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._pool.shutdown(wait=True, cancel_futures=True)


class Tab:
    """One owned tab: its namespace, its event record and the guarded CDP handle its cells use."""

    def __init__(self, router, endpoint, target, session, ax_factory=None, ws_url=None):
        self.router, self.endpoint, self.target, self.session = router, endpoint, target, session
        self.helpers = router.helpers
        self.ws_url = ws_url
        self.ax_queue = deque(maxlen=ax.EVENT_BUFFER)
        self.network_entries = {}
        self.console_entries = deque(maxlen=CONSOLE_LIMIT)
        self.error_entries = deque(maxlen=ERROR_LIMIT)
        self.nav_generation = 0
        self.inflight = {}
        self.last_net = 0.0
        self.dialog_accept = False
        self.dialog_reports = []
        self.interceptor = None
        self.url = None
        self.effect = False
        self.buffer = []
        self.lock = threading.RLock()
        self._ax_factory = ax_factory
        self._ax = None
        self.awaited = None
        self.namespace = self._namespace()
        router.register(self)

    # --- events ---

    def on_event(self, event):
        method, params = event.get("method", ""), event.get("params") or {}
        with self.lock:
            if method == "Page.javascriptDialogOpening":
                self._dialog(params)
                return
            if method == "Page.frameNavigated":
                frame = params.get("frame") or {}
                if not frame.get("parentId"):
                    self.nav_generation += 1
            if method in ("Runtime.consoleAPICalled", "Runtime.exceptionThrown", "Log.entryAdded"):
                entry = normalize_console_event(event, self.nav_generation)
                if entry is not None:
                    self.console_entries.append(entry)
                    if entry["level"] == "error":
                        self.error_entries.append(entry)
                return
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
        if callable(pump):
            pump()

    def _dialog(self, params):
        kind = params.get("type")
        accept = kind in ("alert", "beforeunload") or self.dialog_accept
        self.dialog_reports.append(f"[dialog {kind}] {ax.quote(ax.clip(params.get('message', ''), 300))} ({'accepted' if accept else 'dismissed'})")
        try:
            self.helpers.cdp("Page.handleJavaScriptDialog", session_id=self.session, accept=accept,
                             promptText=params.get("defaultPrompt", ""), _response_timeout=5)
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
        timeout = params.pop("_response_timeout", PAGE_TIMEOUT)
        if method == "Target.getTargetInfo":
            return self.helpers.cdp(method, _response_timeout=timeout, targetId=self.target)
        return self.helpers.cdp(method, session_id=self.session, _response_timeout=timeout, **params)

    def _guard(self, method):
        if method.split(".")[0] in ("Target", "Browser") and method != "Target.getTargetInfo":
            raise Refused(f"refused: {method} would act outside the owned tab (new tabs only through the open action)")

    def _ax_cdp(self, method, session_id=None, **params):
        self._guard(method)
        return self._raw(method, params)

    def cdp(self, method, session_id=None, **params):
        """The cell's CDP handle. The session is always the owned tab's, whatever the cell passes."""
        self._guard(method)
        params.pop("targetId", None) if method == "Target.getTargetInfo" else None
        if is_effect(method):
            self.effect = True
        return self._raw(method, params)

    def _emit(self, text):
        self.buffer.append(str(text) + "\n")

    def _await_action(self):
        """The first read after an action waits for it: a short while for the page to be quiet, longer only while a request it
        started has no answer. A page that never stops moving costs no more than the action itself allows."""
        helpers = self._ax
        if helpers is None or not helpers.acted or helpers.acted_at == self.awaited:
            return
        self.awaited = helpers.acted_at
        for cap in (ACTION_SETTLE_MS, SETTLE_MS):
            left = cap - (ax.now() - helpers.acted_at)
            if left > 0 and (cap == ACTION_SETTLE_MS or self._requesting()):
                helpers.settle(cap_ms=left, since=helpers.acted_at)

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

        def state(max=3000):
            return tab._state(max=max)

        def click(id):
            tab.effect = True
            return tab.ax.click(id)

        def _type_helper(id, text, enter=False):
            tab.effect = True
            return tab.ax.type(id, text, enter=enter)

        def type_(*args, **kwargs):
            return _type_dispatch(_type_helper, *args, **kwargs)

        def press(key):
            code, text = KEYS.get(key, (None, None))
            if code is None:
                if not isinstance(key, str) or len(key) != 1:
                    raise ValueError(f"press() takes {', '.join(KEYS)} or one character")
                code, text = ord(key.upper()), key
            fields = {"key": key if key != "Space" else " ", "code": key, "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
            tab.cdp("Input.dispatchKeyEvent", type="rawKeyDown", **fields)
            if text:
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
            files = [os.path.abspath(p) for p in paths]
            if not files or not all(os.path.isfile(p) for p in files):
                raise ValueError("upload(id, path, ...) needs existing files")
            tab.cdp("DOM.setFileInputFiles", backendNodeId=id, files=files)
            tab._acted()
            print(f"[ok] upload [{id}] {len(files)} file(s)")
            return ax.Printed("upload")

        def js(expression):
            tab._await_action()
            result = tab.cdp("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True, userGesture=True)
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

        def network(**criteria):
            network_filter(criteria)
            tab.router.pump()
            with tab.lock:
                entries = list(tab.network_entries.values())
            return [item for item in entries
                    if (not criteria.get("method") or item.get("method", "").upper() == criteria["method"].upper())
                    and (not criteria.get("urlContains") or criteria["urlContains"] in item.get("url", ""))
                    and (not criteria.get("resourceType") or item.get("resourceType") == criteria["resourceType"])
                    and (criteria.get("status") is None or item.get("status") == criteria["status"])]

        def console(level=None, textContains=None, all=False, clear=False, **extra):
            opts = console_filter(level=level, textContains=textContains, all=all, clear=clear, **extra)
            tab.router.pump()
            with tab.lock:
                entries = list(tab.console_entries)
                gen = tab.nav_generation
                if opts["clear"]:
                    tab.console_entries.clear()
                    tab.error_entries.clear()
            return [dict(item) for item in entries
                    if (opts["all"] or item.get("navigation") == gen)
                    and (opts["level"] is None or item.get("level") == opts["level"])
                    and (opts["textContains"] is None or opts["textContains"] in item.get("text", ""))]

        def errors(textContains=None, all=False, clear=False, **extra):
            opts = errors_filter(textContains=textContains, all=all, clear=clear, **extra)
            tab.router.pump()
            with tab.lock:
                entries = list(tab.error_entries)
                gen = tab.nav_generation
                if opts["clear"]:
                    tab.error_entries.clear()
                    tab.console_entries = deque((e for e in tab.console_entries if e.get("level") != "error"), maxlen=CONSOLE_LIMIT)
            return [dict(item) for item in entries
                    if (opts["all"] or item.get("navigation") == gen)
                    and (opts["textContains"] is None or opts["textContains"] in item.get("text", ""))]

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
            tab.effect = True
            tab.interceptor = Interceptor(tab.ws_url(), tab.target, rules)
            return tab.interceptor.status()

        def intercept_status():
            return tab.interceptor.status() if tab.interceptor else {"active": False, "events": [], "matches": []}

        def intercept_stop():
            snapshot = intercept_status()
            tab.stop_interceptor()
            snapshot["active"] = False
            return snapshot

        def screenshot(full=False):
            shot = tab.screenshot(full=full, max_width=1280)
            directory = Path(os.environ.get("PI_BROWSER_HARNESS_HOME", Path.home() / ".cache" / "pi-browser-harness")) / "shots"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{tab.target[:12]}-{int(time.time() * 1000)}.jpg"
            path.write_bytes(base64.b64decode(shot["data"]))
            print(f"[screenshot] {path}")
            return ax.Printed(str(path))

        return {"__name__": "__cell__", "__builtins__": __builtins__, "__bu_echo": echo, "json": json, "re": re, "time": time,
                "math": math, "cdp": tab.cdp, "goto": goto, "state": state, "click": click, "type": type_, "press": press,
                "scroll": scroll, "upload": upload, "js": js, "webmcp_tools": webmcp_tools, "webmcp_call": webmcp_call,
                "wait_for": wait_for, "wait_for_network_idle": wait_for_network_idle, "network": network, "console": console,
                "errors": errors, "dialog": dialog, "intercept": intercept, "intercept_status": intercept_status,
                "intercept_stop": intercept_stop, "screenshot": screenshot}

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
        try:
            self.router.pump()
        except Exception:
            pass
        with self.lock:
            err_count = sum(1 for item in self.error_entries if item.get("navigation") == self.nav_generation)
        headers = []
        if names:
            headers.append("webmcp: " + ", ".join(names))
        if err_count:
            headers.append(f"console: {err_count} {'error' if err_count == 1 else 'errors'}")
        if not headers:
            return out
        header_block = "\n".join(headers)
        text = str(out)
        if text.startswith("[state] ") and "\n" in text:
            head, rest = text.split("\n", 1)
            updated = f"{head}\n{header_block}\n{rest}"
        else:
            updated = f"{text}\n{header_block}" if text else header_block
        if self.buffer and self.buffer[-1] == f"{text}\n":
            self.buffer[-1] = f"{updated}\n"
        else:
            self._emit(header_block)
        return ax.Printed(updated)

    def stop_interceptor(self):
        editor, self.interceptor = self.interceptor, None
        if editor is not None:
            editor.close()

    # --- running cells ---

    def _compile(self, code):
        tree = ast.parse(code, "<cell>", "exec")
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

    def _finish(self, status, error=None):
        # A cell that acted ends with the page, so the next step starts from what is there now.
        if self._ax is not None and getattr(self._ax, "acted", False):
            try:
                self._state()
            except Exception as failure:
                self._emit(f"[state unavailable: {str(failure)[:200]}]")
        for report in self._flush_dialogs():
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
            check_code(code)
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
        if failure is None:
            return self._finish("ok")
        text = self._describe(failure)
        return self._finish("outcome_uncertain" if self.effect else "error", text)

    def _describe(self, failure):
        if isinstance(failure, Refused):
            return str(failure)
        frames = [f for f in traceback.extract_tb(failure.__traceback__) if f.filename == "<cell>"]
        where = f" (cell line {frames[-1].lineno})" if frames else ""
        return f"{type(failure).__name__}: {str(failure)[:1500]}{where}"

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

    def screenshot(self, full=False, max_width=1280):
        metrics = self._read("Page.getLayoutMetrics")
        viewport = metrics.get("cssVisualViewport") or {}
        content = metrics.get("cssContentSize") or {}
        width = float(content.get("width") or viewport.get("clientWidth") or 1280) if full else float(viewport.get("clientWidth") or 1280)
        height = float(content.get("height") or viewport.get("clientHeight") or 800) if full else float(viewport.get("clientHeight") or 800)
        scale = min(1.0, max_width / max(width, height))
        params = {"format": "jpeg", "quality": 80, "captureBeyondViewport": bool(full),
                  "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": scale}}
        shot = self._capture(params)
        return {"data": shot["data"], "format": "jpeg", "width": round(width * scale), "height": round(height * scale), "url": self._page_url()}

    def _capture(self, params):
        """Chrome renders no frame for a tab that is not the front tab of its window, so a capture can wait for ever (seen on
        Windows with several tabs open). The tab is ours and a capture changes nothing, so the first wait is short; on a miss
        the tab is brought forward and the capture asked again, once."""
        try:
            return self._read("Page.captureScreenshot", _response_timeout=CAPTURE_TIMEOUT, **params)
        except TimeoutError:
            self._read("Page.bringToFront")
            return self._read("Page.captureScreenshot", _response_timeout=CAPTURE_RETRY_TIMEOUT, **params)

    def close(self):
        try:
            self.stop_interceptor()
        finally:
            self.router.unregister(self.session)
            with self.lock:
                helpers, self._ax = self._ax, None
                self.console_entries.clear()
                self.error_entries.clear()
                self.network_entries.clear()
                self.ax_queue.clear()
                self.dialog_reports.clear()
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

    def writable(self):
        return True

    def write(self, text):
        self.sink.append(text)
        if self.notify is not None and text:
            self.notify(text)
        return len(text)
