"""Browser-harness bridge: one persistent worker per Pi session (`--serve`) holding a REPL namespace per owned tab.

Every request runs the same checks first: loopback endpoint, no redirects, advertised WebSocket origin, and
self-healing of the upstream daemon under the startup lock. The cell runtime itself is in repl.py. No CLI exec or
active-tab helpers.
"""
import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
import signal
import sys
import threading
import time
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_paths import harness_home  # noqa: E402


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("CDP redirects refused before following")


def local_endpoint(value):
    u = urlparse(value)
    if (u.scheme != "http" or u.hostname not in {"127.0.0.1", "localhost", "::1"}
            or u.username or u.password or u.path not in {"", "/"} or u.query or u.fragment):
        raise ValueError("Use an explicit loopback HTTP CDP endpoint, e.g. http://127.0.0.1:9333")
    return value.rstrip("/")


@contextlib.contextmanager
def startup_lock(path):
    # OS-released lock: a crashed caller cannot leave an unstealable mkdir lock.
    with open(path, "a+b") as handle:
        handle.seek(0)
        handle.write(b"0")
        handle.flush()
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            # Sessions that open at the same time wait here for a moment; the caller's deadline bounds the wait.
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == "win32":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def runtime_for(endpoint):
    return harness_home() / hashlib.sha256(endpoint.encode()).hexdigest()[:16]


def daemon_name():
    """The upstream daemon this worker talks to: one per Pi session, because each daemon has a single event buffer."""
    name = os.environ.get("PI_BROWSER_HARNESS_DAEMON", "pi")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("PI_BROWSER_HARNESS_DAEMON must be 1-64 letters, digits, - or _")
    return name


def configure(value):
    """Validate the endpoint and set the upstream environment. Must run before any upstream import."""
    endpoint = local_endpoint(value)
    runtime = runtime_for(endpoint)
    runtime.mkdir(parents=True, exist_ok=True)
    os.environ.update(BH_HOME=str(runtime), BH_RECORD="0", BH_TELEMETRY="0", BH_TAB_MARKER="0",
                      BH_DOMAIN_SKILLS="0", BU_CDP_URL=endpoint, BU_NAME=daemon_name(), NO_PROXY="localhost,127.0.0.1,::1")
    for key in ("BU_CDP_WS", "BU_BROWSER_ID", "BROWSER_USE_API_KEY", "BH_AGENT_WORKSPACE",
                "BH_RUNTIME_DIR", "BH_TMP_DIR", "BROWSER_HARNESS_HOME"):
        os.environ.pop(key, None)
    return endpoint


def harness_browser(endpoint):
    """Whether `endpoint` is the browser this package started, the one recorded in browser.json."""
    try:
        return json.loads((harness_home() / "browser.json").read_text())["endpoint"] == endpoint
    except (OSError, ValueError, KeyError, TypeError):
        return False


def verify_endpoint(endpoint):
    # Fail before daemon startup: no auto-discovery, personal browser launch, cloud bootstrap or redirects.
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(endpoint + "/json/version", timeout=2) as response:
        if response.geturl() != endpoint + "/json/version":
            raise ValueError("CDP endpoint redirected; refused")
        version = json.load(response)
    ws = urlparse(version["webSocketDebuggerUrl"])
    expected = urlparse(endpoint)
    if ws.scheme != "ws" or ws.hostname != expected.hostname or ws.port != expected.port:
        raise ValueError("CDP WebSocket does not match the configured loopback endpoint")
    return version["webSocketDebuggerUrl"]


def transient(error):
    """A timeout before anything was dispatched: the one case a second attempt cannot repeat an effect."""
    return isinstance(error, TimeoutError) or (isinstance(error, URLError) and isinstance(error.reason, TimeoutError))


def prepare(endpoint):
    """Run before every request: verify the endpoint, then self-heal the upstream daemon under the startup lock.

    Each step is tried twice at most, and only because nothing has reached the page yet.
    """
    try:
        verify_endpoint(endpoint)
    except Exception as error:
        if not transient(error):
            raise
        verify_endpoint(endpoint)
    from browser_harness.admin import ensure_daemon
    with startup_lock(runtime_for(endpoint) / "startup.lock"):
        try:
            ensure_daemon(wait=10)
        except Exception:
            ensure_daemon(wait=10)


REMOVED = {"navigate", "inspect", "click", "type", "evaluate", "network", "intercept_start", "intercept_status", "intercept_stop"}
DOMAINS = ("Page", "Network", "DOM", "Runtime")
ISOLATED_CONTEXT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_OWNED_TABS = 16
MISSING_TARGET_RE = re.compile(r"No target with given id|Target closed|Session with given id not found", re.I)


def validate_isolated_context(value):
    if value is None:
        return None
    if not isinstance(value, str) or not ISOLATED_CONTEXT_RE.fullmatch(value):
        raise ValueError("isolatedContext must be 1..64 letters, digits, hyphens, or underscores.")
    return None if value == "default" else value


PROFILE_JS = "document.querySelector('#profile_path')?.textContent"


def profile_of(target, session):
    """The folder name of the browser profile a new tab is in, such as "Profile 1": CDP opens tabs in the one whose window was
    used last, and only chrome://version names it. None when the browser does not say."""
    from browser_harness.helpers import cdp
    cdp("Page.navigate", session_id=session, url="chrome://version")
    deadline, path = time.monotonic() + 2, ""
    while not path and time.monotonic() < deadline:
        with contextlib.suppress(RuntimeError):  # the page is changing
            path = cdp("Runtime.evaluate", session_id=session, expression=PROFILE_JS, returnByValue=True)["result"].get("value") or ""
        time.sleep(0.02)
    cdp("Page.navigate", session_id=session, url="about:blank")
    cdp("Page.resetNavigationHistory", session_id=session)  # "back" on the first page must not lead there
    return re.split(r"[\\/]", path.strip())[-1] or None


CLOSE_ALL_BUDGET = 1.5


def rest(tab, deadline=None):
    """Stop a tab nobody acts on. The page and its state stay; `wake` or a person selecting the tab resumes it.

    Focus emulation goes first: while it is on, Chromium shows the tab again and drops the freeze.
    """
    from browser_harness.helpers import cdp

    def call(method, default_timeout=None, **params):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{method} timed out")
            params["_response_timeout"] = min(1.0, remaining)
        elif default_timeout is not None:
            params["_response_timeout"] = default_timeout
        return cdp(method, session_id=tab.session, **params)

    call("Emulation.setFocusEmulationEnabled", enabled=False)
    # The front tab of a window stays visible. On a desktop a person may be reading it. A Linux host is a server: its
    # virtual display has no reader, and a front tab there draws at full rate for days.
    if sys.platform != "linux" or tab.away:
        # Below the host's 3 s shutdown grace: a hung page must not get this worker killed before it ends its daemon.
        seen = call("Runtime.evaluate", default_timeout=1, expression="document.visibilityState")
        if seen["result"].get("value") != "hidden":
            return False
    call("Page.setWebLifecycleState", state="frozen")
    return True


def _close_tab(tab, deadline):
    try:
        with contextlib.suppress(Exception):
            tab.stop_interceptor(deadline=deadline)
        with contextlib.suppress(Exception):
            tab.stop_tracer(deadline=deadline)
        with contextlib.suppress(Exception):
            tab.clear_emulation(deadline=deadline)
        # After this session no one can act on its tabs: they stay open for a person, at rest.
        with contextlib.suppress(Exception):
            rest(tab, deadline=deadline)
    finally:
        with contextlib.suppress(Exception):
            tab.close(deadline=deadline)


def wake(tab):
    from browser_harness.helpers import cdp
    cdp("Page.setWebLifecycleState", session_id=tab.session, state="active")
    cdp("Emulation.setFocusEmulationEnabled", session_id=tab.session, enabled=True)
    tab.router.set_resting(tab.session, False)


def _has_page(context_id, closed=None):
    """Ask the browser: it has every page of the context, this worker only what it opened since it started."""
    from browser_harness.helpers import cdp

    return any(info["type"] == "page" and info.get("browserContextId") == context_id and info["targetId"] != closed
               for info in cdp("Target.getTargets")["targetInfos"])


class _TargetWatcher:
    """Browser-level CDP WebSocket listener for Target.* events (upstream daemon swallows sessionless Target.*)."""

    def __init__(self, ws_url, on_event):
        self.ws_url = ws_url
        self.on_event = on_event
        self._stop = False
        self._ws = None
        self._thread = None
        self._ready = threading.Event()
        self._subscribed = False

    def start(self):
        from websockets.sync.client import connect
        self._ws = connect(self.ws_url, open_timeout=3, close_timeout=2, max_size=8 * 1024 * 1024, proxy=None)
        self._ws.send(json.dumps({"id": 1, "method": "Target.setDiscoverTargets", "params": {"discover": True}}))
        self._thread = threading.Thread(target=self._loop, daemon=True, name="pi-target-watcher")
        self._thread.start()
        self._ready.wait(timeout=3.0)
        if not self._subscribed:
            self.stop()
            raise RuntimeError("browser did not confirm target discovery")

    def _loop(self):
        try:
            while not self._stop:
                try:
                    raw = self._ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                except Exception:
                    return
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("id") == 1:
                    self._subscribed = self._subscribed or "error" not in msg
                    self._ready.set()
                    continue
                if msg.get("sessionId"):
                    continue
                method = msg.get("method")
                if method in ("Target.targetCreated", "Target.targetInfoChanged", "Target.targetDestroyed"):
                    # Chromium replays existing targets before the reply: an event already proves the subscription.
                    self._subscribed = True
                    self._ready.set()
                    with contextlib.suppress(Exception):
                        self.on_event(method, msg.get("params") or {})
        finally:
            self._ready.set()

    def alive(self):
        return self._thread is not None and self._thread.is_alive()

    def stop(self):
        self._stop = True
        ws, self._ws = self._ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                ws.close()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)


class Worker:
    """The tabs of one endpoint and the cell runtime behind them."""

    def __init__(self, endpoint, start_router=False):
        self.endpoint = endpoint
        self.start_router = start_router
        self.router = None
        self.daemon = None
        self.contexts = {}
        self._download_contexts = set()
        self._discovering = False
        self._watcher = None
        self._target_lock = threading.Lock()
        self._target_cond = threading.Condition(self._target_lock)
        self._attaching = 0
        self._owned_targets = set()
        self._known_to_controller = set()
        self._pending_attaches = {}
        self._pending_adopted = {}
        self._pending_destroyed = []
        self._pending_warnings = []
        self._tab_limit = MAX_OWNED_TABS
        self._running = None
        self._doomed = None

    def _router(self):
        if self.router is None:
            from repl import Router
            self.router = Router(on_target_event=self._on_target_event)
            if self.start_router:
                self.router.start()
        return self.router

    def _ensure_target_discovery(self):
        if not self._discovering:
            from browser_harness.helpers import cdp
            cdp("Target.setDiscoverTargets", discover=True)
            self._discovering = True
        if not self.start_router or (self._watcher is not None and self._watcher.alive()):
            return
        # Kept only once the browser confirmed it: a failed start is tried again on the next request.
        self._stop_watcher()
        router = self._router()
        with contextlib.suppress(Exception):
            watcher = _TargetWatcher(verify_endpoint(self.endpoint), router.handle_target_event)
            watcher.start()
            self._watcher = watcher

    def _stop_watcher(self):
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            watcher.stop()

    def _on_target_event(self, method, params):
        if method == "Target.targetCreated":
            self._on_target_created(params.get("targetInfo") or {})
        elif method == "Target.targetInfoChanged":
            self._on_target_info_changed(params.get("targetInfo") or {})
        elif method == "Target.targetDestroyed":
            self._on_target_destroyed(params.get("targetId"))

    def _reparent_pending_locked(self, target_id, new_opener):
        for record in self._pending_adopted.values():
            if record["opener"] == target_id:
                record["opener"] = new_opener
        for child_id, meta in self._pending_attaches.items():
            if meta["opener"] == target_id:
                meta["opener"] = new_opener
                child_tab = self.held(child_id)
                if child_tab is not None:
                    child_tab.opener_id = new_opener

    def _on_target_created(self, info):
        if info.get("type") != "page":
            return
        target_id = info.get("targetId")
        opener_id = info.get("openerId")
        if not isinstance(target_id, str) or not target_id or not isinstance(opener_id, str) or not opener_id:
            return
        url = info.get("url") if isinstance(info.get("url"), str) else ""
        with self._target_lock:
            if target_id in self._owned_targets or opener_id not in self._owned_targets:
                return
            parent = self.held(opener_id)
            if parent is not None:
                host = parent.host
                away = parent.away
                browser_context_id = parent.browser_context_id
                captures_downloads = parent.captures_downloads
            else:
                pending_parent = self._pending_attaches.get(opener_id)
                if pending_parent is None:
                    return
                host = pending_parent["host"]
                away = pending_parent["away"]
                browser_context_id = pending_parent["browser_context_id"]
                captures_downloads = pending_parent["captures_downloads"]
            if len(self._owned_targets) >= self._tab_limit:
                warning = f"Skipped child tab {target_id} opened by {opener_id}: {self._tab_limit} owned tabs limit reached; close an unneeded owned tab first."
                if warning not in self._pending_warnings:
                    self._pending_warnings.append(warning)
                return
            self._owned_targets.add(target_id)
            self._attaching += 1
            self._pending_attaches[target_id] = {
                "opener": opener_id,
                "host": host,
                "away": away,
                "browser_context_id": browser_context_id,
                "captures_downloads": captures_downloads,
                "url": url,
            }

        def complete_attach():
            tab_ref = [None]

            def register_tab(session):
                from repl import Tab
                router = self._router()
                with self._target_lock:
                    pending = self._pending_attaches.get(target_id)
                    if target_id not in self._owned_targets or pending is None:
                        return
                    current_opener = pending["opener"]
                    current_url = pending["url"]
                    tab = Tab(
                        router,
                        self.endpoint,
                        target_id,
                        session,
                        ws_url=lambda: verify_endpoint(self.endpoint),
                        away=away,
                        browser_context_id=browser_context_id,
                        captures_downloads=captures_downloads,
                        host=host,
                        opener_id=current_opener,
                    )
                    if current_url:
                        tab.url = current_url
                    tab_ref[0] = tab

            try:
                try:
                    session = self.attach(target_id, on_session=register_tab)
                except Exception as error:
                    with self._target_lock:
                        self._owned_targets.discard(target_id)
                        failed_meta = self._pending_attaches.pop(target_id, None)
                        if failed_meta is not None:
                            self._reparent_pending_locked(target_id, failed_meta["opener"])
                    if tab_ref[0] is not None:
                        with contextlib.suppress(Exception):
                            tab_ref[0].close()
                    if not MISSING_TARGET_RE.search(str(error)):
                        with self._target_lock:
                            self._pending_warnings.append(f"Could not adopt child tab {target_id} opened by {opener_id}: {str(error)[:200]}")
                    return
                with self._target_lock:
                    pending = self._pending_attaches.pop(target_id, None)
                    if target_id not in self._owned_targets or pending is None:
                        if tab_ref[0] is not None:
                            with contextlib.suppress(Exception):
                                tab_ref[0].close()
                        return
                    current_url = (tab_ref[0].url if tab_ref[0] is not None and tab_ref[0].url else "") or pending["url"]
                    record = {
                        "target": target_id,
                        "session": session,
                        "opener": pending["opener"],
                        "url": current_url,
                    }
                    if host:
                        record["host"] = host
                    if browser_context_id:
                        record["browserContextId"] = browser_context_id
                    self._pending_adopted[target_id] = record
            finally:
                with self._target_cond:
                    self._attaching = max(0, self._attaching - 1)
                    self._target_cond.notify_all()

        if not self._router().submit_attach(complete_attach):
            with self._target_cond:
                self._owned_targets.discard(target_id)
                dropped = self._pending_attaches.pop(target_id, None)
                if dropped is not None:
                    self._reparent_pending_locked(target_id, dropped["opener"])
                self._attaching = max(0, self._attaching - 1)
                self._target_cond.notify_all()

    def _on_target_info_changed(self, info):
        target_id = info.get("targetId")
        url = info.get("url")
        if not isinstance(target_id, str) or not target_id or not isinstance(url, str) or not url:
            return
        with self._target_lock:
            if target_id not in self._owned_targets:
                return
            tab = self.held(target_id)
            if tab is not None:
                tab.url = url
            if target_id in self._pending_attaches:
                self._pending_attaches[target_id]["url"] = url
            if target_id in self._pending_adopted:
                self._pending_adopted[target_id]["url"] = url

    def _on_target_destroyed(self, target_id):
        if not isinstance(target_id, str) or not target_id:
            return
        with self._target_lock:
            if target_id not in self._owned_targets:
                return
            self._owned_targets.discard(target_id)
            tab = self.held(target_id)
            pending_attach = self._pending_attaches.pop(target_id, None)
            pending_adopted = self._pending_adopted.pop(target_id, None)
            was_pending = pending_attach is not None or pending_adopted is not None
            reparent_opener = (
                pending_adopted["opener"]
                if pending_adopted is not None
                else (pending_attach["opener"] if pending_attach is not None else None)
            )
            if reparent_opener is not None:
                # The host never hears of this popup: its own popups are reported under the tab that opened it.
                self._reparent_pending_locked(target_id, reparent_opener)
            was_known = target_id in self._known_to_controller
            self._known_to_controller.discard(target_id)
            if was_known and not was_pending and target_id not in self._pending_destroyed:
                self._pending_destroyed.append(target_id)
            if tab is not None and target_id == self._running:
                # Closing clears the namespace the running cell reads; a popup often closes itself on the cell's own click.
                self._doomed, tab = tab, None
        if tab is not None:
            self._drop_destroyed(tab)

    def _drop_destroyed(self, tab):
        ctx_id = tab.browser_context_id
        with contextlib.suppress(Exception):
            tab.close()
        if ctx_id is not None:
            with contextlib.suppress(Exception):
                if not _has_page(ctx_id, closed=tab.target):
                    from browser_harness.helpers import cdp
                    cdp("Target.disposeBrowserContext", browserContextId=ctx_id)
                    self._download_contexts.discard(ctx_id)
                    for name in [key for key, value in self.contexts.items() if value == ctx_id]:
                        self.contexts.pop(name, None)

    def _collect_target_deltas(self):
        with self._target_cond:
            deadline = time.monotonic() + 2.0
            while self._attaching > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._target_cond.wait(timeout=remaining)
            # A popup waits until its opener is reported: the host drops one whose opener it does not know.
            adopted = []
            waiting = self._pending_adopted
            while ready := [t for t, r in waiting.items() if r["opener"] not in self._pending_attaches and r["opener"] not in waiting]:
                adopted.extend(waiting.pop(t) for t in ready)
            for record in adopted:
                self._known_to_controller.add(record["target"])
            destroyed = list(self._pending_destroyed)
            self._pending_destroyed.clear()
            warnings = list(self._pending_warnings)
            self._pending_warnings.clear()
        deltas = {}
        if adopted:
            deltas["adoptedTabs"] = adopted
        if destroyed:
            deltas["destroyedTabs"] = destroyed
        if warnings:
            deltas["warnings"] = warnings
        return deltas

    def tab(self, request, fresh=False):
        from repl import Tab
        router = self._router()
        target, session = request["target"], request["session"]
        if (known := router.get(session)) is not None and known.target != target:
            raise ValueError("session belongs to another tab")
        tab = self.held(target)
        if tab is not None and tab.ended:
            tab.join(self.attach(target))
            if tab.captures_downloads:
                self._configure_downloads(browser_context_id=tab.browser_context_id, force=True)
        if tab is None:
            if not fresh and not self.live(session):
                session = self.attach(target)
            away = bool(request.get("host"))
            browser_context_id = request.get("browserContextId")
            captures = self._captures_downloads(request.get("host"), browser_context_id)
            if not fresh and captures:
                self._configure_downloads(browser_context_id=browser_context_id)
            tab = Tab(
                router,
                self.endpoint,
                target,
                session,
                ws_url=lambda: verify_endpoint(self.endpoint),
                away=away,
                browser_context_id=browser_context_id,
                captures_downloads=captures,
                host=request.get("host"),
                opener_id=request.get("opener"),
            )
        self._ensure_target_discovery()
        with self._target_lock:
            self._owned_targets.add(target)
            self._known_to_controller.add(target)
        return tab

    def renew(self):
        """A daemon that ended with its browser connection took every session with it; the tabs stay in the browser."""
        from browser_harness import _ipc
        daemon = _ipc.identify(daemon_name())
        if self.daemon not in (None, daemon):
            self._discovering = False
            self._stop_watcher()
            self._download_contexts.clear()
            if self.router is not None:
                for tab in self.router.snapshot():
                    tab.ended = True
        self.daemon = daemon

    def held(self, target):
        if self.router is None:
            return None
        return self.router.get_target(target)

    def live(self, session):
        """A session lives and dies with the daemon connection that attached it: a lost browser connection ends it, not the tab."""
        from browser_harness.helpers import cdp
        from repl import FREED, SESSION_ENDED, free_tab
        try:
            cdp("Runtime.evaluate", session_id=session, expression="1", _response_timeout=5)
        except TimeoutError:
            if free_tab(cdp, session) == "hung":
                raise RuntimeError(FREED["hung"]) from None
        except Exception as error:
            if SESSION_ENDED in str(error):
                return False
            raise
        return True

    def attach(self, target, on_session=None):
        """A new session on one exact tab of this tool, never on another one."""
        from browser_harness.helpers import cdp
        from repl import WEBMCP_SHIM_JS
        session = cdp("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        if on_session is not None:
            on_session(session)
        for domain in DOMAINS:
            cdp(domain + ".enable", session_id=session)
        # A hidden tab runs chained timers about once a second; telling the page it has focus keeps it a background
        # tab (never brought to the front) whose timers, waits and visibility behave like a foreground one.
        cdp("Emulation.setFocusEmulationEnabled", session_id=session, enabled=True)
        cdp("Page.addScriptToEvaluateOnNewDocument", session_id=session, source=WEBMCP_SHIM_JS)
        return session

    def _captures_downloads(self, host, browser_context_id):
        # The setting covers a whole browser context: the default context of a browser someone else
        # started holds their tabs too, and their downloads must keep their folder and names.
        return not host and (browser_context_id is not None or harness_browser(self.endpoint))

    def _configure_downloads(self, browser_context_id=None, force=False):
        if not force and browser_context_id in self._download_contexts:
            return
        from browser_harness.helpers import cdp
        from repl import downloads_dir
        params = {
            "behavior": "allowAndName",
            "downloadPath": str(downloads_dir()),
            "eventsEnabled": True,
        }
        if browser_context_id is not None:
            params["browserContextId"] = browser_context_id
        cdp("Browser.setDownloadBehavior", **params)
        self._download_contexts.add(browser_context_id)

    def open(self, host=None, viewport=None, color_scheme=None, ignore_https_errors=None, isolated_context=None, browser_context_id=None):
        from browser_harness.helpers import cdp
        from repl import validate_emulate_args, validate_viewport_dict
        validated_viewport = validate_viewport_dict(viewport)
        if color_scheme is not None:
            validate_emulate_args(color_scheme=color_scheme)
        if ignore_https_errors is not None:
            validate_emulate_args(ignore_https_errors=ignore_https_errors)
        validated_context = validate_isolated_context(isolated_context)
        if browser_context_id is not None and (not isinstance(browser_context_id, str) or not browser_context_id):
            raise ValueError("browserContextId must be a non-empty string.")
        ctx_id = None
        created_ctx = False
        if validated_context is not None:
            ctx_id = browser_context_id or self.contexts.get(validated_context)
            # A remembered context ends with its browser, which can come back on the same endpoint.
            if ctx_id and ctx_id not in cdp("Target.getBrowserContexts")["browserContextIds"]:
                ctx_id = None
            # One with no page left (its pop-up closed itself) still holds the old login.
            elif ctx_id and not _has_page(ctx_id):
                with contextlib.suppress(Exception):
                    cdp("Target.disposeBrowserContext", browserContextId=ctx_id)
                ctx_id = None
            if not ctx_id:
                ctx_id = cdp("Target.createBrowserContext")["browserContextId"]
                created_ctx = True
        target = None
        tab = None
        applied_viewport = None
        applied_color_scheme = None
        applied_ignore_https_errors = None
        try:
            create_params = {"url": "about:blank", "background": True}
            if ctx_id is not None:
                create_params["browserContextId"] = ctx_id
            target = cdp("Target.createTarget", **create_params)["targetId"]
            session = self.attach(target)
            if self._captures_downloads(host, ctx_id):
                self._configure_downloads(browser_context_id=ctx_id)
            profile = None if validated_context else (profile_of(target, session) if host else None)
            tab = self.tab({"target": target, "session": session, "host": host, "browserContextId": ctx_id}, fresh=True)
            if validated_viewport is not None:
                applied_viewport = tab.apply_viewport(
                    width=validated_viewport["width"],
                    height=validated_viewport["height"],
                    device_scale_factor=validated_viewport["deviceScaleFactor"],
                    mobile=validated_viewport["mobile"],
                )
            if color_scheme is not None:
                tab.apply_emulation(color_scheme=color_scheme)
                applied_color_scheme = color_scheme
            if ignore_https_errors:
                tab.apply_emulation(ignore_https_errors=True)
                applied_ignore_https_errors = True
        except Exception:
            if tab is not None:
                with contextlib.suppress(Exception):
                    tab.close()
            if target is not None:
                with contextlib.suppress(Exception):
                    cdp("Target.closeTarget", targetId=target)
            if created_ctx and ctx_id is not None:
                self._download_contexts.discard(ctx_id)
                with contextlib.suppress(Exception):
                    cdp("Target.disposeBrowserContext", browserContextId=ctx_id)
            raise
        if validated_context is not None and ctx_id is not None:
            self.contexts[validated_context] = ctx_id
        return {
            "target": target,
            "session": session,
            **({"profile": profile} if profile else {}),
            **({"viewport": applied_viewport} if applied_viewport is not None else {}),
            **({"colorScheme": applied_color_scheme} if applied_color_scheme is not None else {}),
            **({"ignoreHttpsErrors": applied_ignore_https_errors} if applied_ignore_https_errors is not None else {}),
            **({"isolatedContext": validated_context, "browserContextId": ctx_id} if validated_context and ctx_id else {}),
        }

    def dispatch(self, request, on_output=None):
        max_tabs = request.get("maxTabs")
        if isinstance(max_tabs, int) and not isinstance(max_tabs, bool) and max_tabs >= 0:
            self._tab_limit = min(MAX_OWNED_TABS, max_tabs)
        else:
            self._tab_limit = MAX_OWNED_TABS
        action = request.get("action")
        if action == "open":
            result = self.open(
                request.get("host"),
                viewport=request.get("viewport"),
                color_scheme=request.get("colorScheme"),
                ignore_https_errors=request.get("ignoreHttpsErrors"),
                isolated_context=request.get("isolatedContext"),
                browser_context_id=request.get("browserContextId"),
            )
            if self.router is not None:
                with contextlib.suppress(Exception):
                    self.router.pump()
            return {**result, **self._collect_target_deltas()}
        if action == "sync":
            if self.router is not None:
                with contextlib.suppress(Exception):
                    self.router.pump()
            return self._collect_target_deltas()
        if action not in {"exec", "state", "screenshot", "close", "rest"}:
            raise ValueError("Unknown action")
        if action == "close":
            result = self.close_tab(request)
            if self.router is not None:
                with contextlib.suppress(Exception):
                    self.router.pump()
            return {**result, **self._collect_target_deltas()} if isinstance(result, dict) else result
        kept = self.held(request["target"]) is not None
        tab = self.tab(request)
        if action == "rest":
            frozen = rest(tab)
            if frozen:
                tab.router.set_resting(tab.session, True)
            return frozen
        with self._target_lock:
            self._running = tab.target
        try:
            tab.deadline = time.monotonic() + request.get("timeout", {"state": 30, "screenshot": 80}.get(action, 30))
            if request.get("wake"):
                wake(tab)
            with tab.router.request_active():
                if action == "exec":
                    if not isinstance(request.get("code"), str):
                        raise ValueError("exec needs code")
                    result = tab.run(request["code"], on_output)
                elif action == "state":
                    result = tab.state(max=request.get("max", 3000))
                else:
                    result = tab.screenshot(full=bool(request.get("full")), max_width=request.get("maxWidth", 1280))
                    with contextlib.suppress(Exception):
                        tab.router.pump()
            # Another session than asked: the tab was attached again. The controller keeps `overrides` to name them after a lost worker.
            return {**result, "session": tab.session, "kept": kept, "cleared": tab.take_cleared(), "overrides": tab.overrides(), **self._collect_target_deltas()}
        finally:
            with self._target_lock:
                self._running, doomed, self._doomed = None, self._doomed, None
            if doomed is not None:
                self._drop_destroyed(doomed)

    def close_tab(self, request):
        """Closing needs the target, not a live session, so a tab whose session ended can still be closed."""
        from browser_harness.helpers import cdp
        target = request["target"]
        with self._target_lock:
            self._owned_targets.discard(target)
            self._known_to_controller.discard(target)
            self._pending_attaches.pop(target, None)
            self._pending_adopted.pop(target, None)
            if target in self._pending_destroyed:
                self._pending_destroyed.remove(target)
        tab = self.held(target)
        if tab is not None:
            tab.close()
        result = cdp("Target.closeTarget", targetId=target)
        ctx_id = request.get("browserContextId")
        if ctx_id is not None and isinstance(result, dict) and result.get("success") is True:
            # The closed tab can still be listed for a moment. A failure here is left to the daily cleanup.
            with contextlib.suppress(Exception):
                if not _has_page(ctx_id, closed=target):
                    cdp("Target.disposeBrowserContext", browserContextId=ctx_id)
                    self._download_contexts.discard(ctx_id)
                    for name in [key for key, value in self.contexts.items() if value == ctx_id]:
                        self.contexts.pop(name, None)
        return result

    def close_all(self, budget=CLOSE_ALL_BUDGET):
        # Browser contexts with remaining open tabs are intentionally kept on session shutdown so a person can still inspect them.
        self._stop_watcher()
        if self.router is not None:
            try:
                tabs = self.router.snapshot()
                deadline = time.monotonic() + max(0.0, budget)
                # One daemon thread per tab: a hung one neither delays the others nor keeps the process alive at exit.
                closing = [(threading.Thread(target=_close_tab, args=(tab, deadline), name="pi-tab-close", daemon=True), tab) for tab in tabs]
                for thread, _ in closing:
                    thread.start()
                for thread, tab in closing:
                    thread.join(max(0.0, deadline - time.monotonic()))
                    if thread.is_alive():
                        self.router.unregister(tab.session)
            finally:
                self.router.stop()

    def release_daemon(self):
        """The session's own daemon ends with its worker; a daemon nobody reads only holds a browser connection open."""
        if self.router is None:
            return
        from browser_harness import _ipc
        try:
            pid = _ipc.identify(daemon_name())
            self.router.helpers._send({"meta": "shutdown"})
        except Exception:
            return
        if pid and os.name == "posix":
            finish(pid)


def finish(pid, wait=1.0):
    """A daemon that accepted shutdown still waits for its open requests, and one left by a killed worker may never answer.
    Alive without its socket, it blocks the next daemon of this session."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


PROGRESS_LIMIT = 200_000


def progress_to(write, request_id):
    """Streams what a cell prints as `{id, progress}` lines, so the host can show it while the cell runs and keep it if the
    cell is aborted. Capped like the host's copy; a broken channel never fails the cell."""
    sent = [0]

    def emit(text):
        if sent[0] >= PROGRESS_LIMIT:
            return
        sent[0] += len(text)
        try:
            write({"id": request_id, "progress": text})
        except Exception:
            sent[0] = PROGRESS_LIMIT
    return emit


def serve(read, write, start_router=False):
    """Persistent worker for one endpoint. `read` returns one request line (bytes, b"" at EOF); `write` takes one reply.

    Protocol: the host sends a hello with the endpoint, then requests carrying an `id`. Every reply repeats that id.
    A failed request is one error reply and the worker keeps serving. EOF from the host is a clean exit. A cell that
    raises is an ok reply whose result carries its own status: the worker did its job and the cell did not.
    """
    line = read()
    if not line:
        return 0
    hello = json.loads(line)
    try:
        endpoint = configure(hello["endpoint"])
        # Import once per worker: the upstream modules read their environment at import, so configure() ran first.
        from browser_harness import admin, helpers  # noqa: F401
    except Exception as error:
        write({"id": hello.get("id"), "control": "error", "error": str(error)[:500]})
        return 1
    worker = Worker(endpoint, start_router)
    write({"id": hello.get("id"), "control": "ready"})
    try:
        while True:
            line = read()
            if not line:
                return 0
            request = None
            try:
                request = json.loads(line)
                if request.get("control") == "ping":
                    write({"id": request.get("id"), "ok": True, "control": "pong"})
                    continue
                if request.get("endpoint") != endpoint:
                    raise ValueError("request endpoint does not match this worker")
                if request.get("action") in REMOVED:
                    raise ValueError(f"removed action {request['action']}; use exec (click(id), type(id, text), js(expr), goto(url), network(...)) or state")
                prepare(endpoint)
                worker.renew()
                write({"id": request.get("id"), "ok": True, "result": worker.dispatch(request, progress_to(write, request.get("id")))})
            except Exception as error:
                write({"id": request.get("id") if isinstance(request, dict) else None, "ok": False, "error": str(error)[:500]})
    finally:
        worker.close_all()
        worker.release_daemon()


if __name__ == "__main__":
    if "--serve" not in sys.argv[1:]:
        sys.exit("bridge.py runs only as the persistent worker: python bridge.py --serve")
    if hasattr(signal, "SIGHUP"):
        # A terminal that closes (tmux kill-session) signals the whole group. Dying here would leave the daemon behind,
        # holding every tab awake; the host's EOF ends this worker with its cleanup.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    protocol = sys.stdout.buffer
    # The protocol owns the real stdout; anything upstream prints goes to stderr, which the host discards.
    sys.stdout = sys.stderr

    def write(message):
        protocol.write((json.dumps(message, ensure_ascii=True) + "\n").encode("ascii"))
        protocol.flush()
    sys.exit(serve(sys.stdin.buffer.readline, write, start_router=True))
