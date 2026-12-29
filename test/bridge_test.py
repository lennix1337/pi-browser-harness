import importlib.util
from pathlib import Path
import tempfile
import unittest
import io
import json
import os
import socket
import sys
import threading
import time
import types
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
spec = importlib.util.spec_from_file_location("bridge", Path(__file__).resolve().parents[1] / "python/bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

ENDPOINT = "http://127.0.0.1:9333"


def version_response():
    response = io.BytesIO(json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/test"}).encode())
    response.geturl = lambda: ENDPOINT + "/json/version"
    return response


class Boundaries(unittest.TestCase):
    def test_local_endpoint(self):
        for url in ["https://127.0.0.1:9222", "http://example.com", "http://user:password@127.0.0.1:9222", "http://127.0.0.1:9222/path", "http://127.0.0.1:9222/?q=1", "http://127.0.0.1:9222/#x"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                bridge.local_endpoint(url)
        self.assertEqual(bridge.local_endpoint("http://127.0.0.1:9222/"), "http://127.0.0.1:9222")

    def test_os_lock_releases_even_on_error(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "lock"
            with self.assertRaises(RuntimeError):
                with bridge.startup_lock(path):
                    raise RuntimeError("interrupted")
            with bridge.startup_lock(path):
                pass

    def test_redirect_is_refused_before_network_follow(self):
        with self.assertRaises(ValueError):
            bridge.NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://example.com/")

    def test_the_one_shot_path_is_gone(self):
        self.assertFalse(hasattr(bridge, "main"), "one request per process was removed; the persistent worker is the only path")
        self.assertFalse(hasattr(bridge, "act"))

    def test_shutdown_action_is_rejected_as_unknown(self):
        worker = bridge.Worker(ENDPOINT)
        with self.assertRaisesRegex(ValueError, "Unknown action"):
            worker.dispatch({"action": "shutdown"})


class Serve(unittest.TestCase):
    """Persistent worker: one hello, then JSON-line requests answered by id on the same channel."""

    def run_worker(self, messages, root, answers=None, urlopen=None):
        inbox = [(json.dumps(message) + "\n").encode() for message in messages]
        outbox, calls = [], []
        answers = answers or {}

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            calls.append((method, session_id, params))
            answer = answers.get(method, {})
            if isinstance(answer, Exception):
                raise answer
            return answer(params) if callable(answer) else answer

        def send(request, response_timeout=5.0):
            return {"events": []}

        def read():
            return inbox.pop(0) if inbox else b""
        with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}), patch.object(bridge, "build_opener") as opener, \
                patch("browser_harness.admin.ensure_daemon") as ensure, patch("browser_harness.helpers.cdp", cdp), \
                patch("browser_harness.helpers._send", send):
            opener.return_value.open.side_effect = urlopen or (lambda *args, **kwargs: version_response())
            code = bridge.serve(read, outbox.append)
        self.progress = [m for m in outbox if "progress" in m]
        outbox[:] = [m for m in outbox if "progress" not in m]
        return code, outbox, calls, ensure

    hello = {"id": 0, "control": "hello", "endpoint": ENDPOINT}
    page = {"Target.getTargetInfo": {"targetInfo": {"url": "http://127.0.0.1:8080/p"}}}

    def cell(self, i, code, **extra):
        return {"id": i, "action": "exec", "endpoint": ENDPOINT, "target": "owned", "session": "s", "code": code, **extra}

    def test_hello_configures_the_endpoint_runtime_and_acknowledges_by_id(self):
        with tempfile.TemporaryDirectory() as root:
            code, outbox, calls, _ = self.run_worker([self.hello], root)
            self.assertEqual(code, 0)
            self.assertEqual(outbox, [{"id": 0, "control": "ready"}])
            self.assertEqual(calls, [])
            runtime = Path(root) / bridge.hashlib.sha256(ENDPOINT.encode()).hexdigest()[:16]
            self.assertTrue(runtime.is_dir())

    def test_ping_answers_without_verifying_or_touching_the_browser(self):
        with tempfile.TemporaryDirectory() as root:
            code, outbox, calls, ensure = self.run_worker([self.hello, {"id": 7, "control": "ping"}], root)
            self.assertEqual(outbox[1], {"id": 7, "ok": True, "control": "pong"})
            self.assertEqual(calls, [])
            self.assertEqual(ensure.call_count, 0)

    def test_open_creates_a_background_tab_enables_its_domains_and_returns_identity(self):
        answers = {**self.page, "Target.createTarget": {"targetId": "owned"}, "Target.attachToTarget": {"sessionId": "s"}}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, ensure = self.run_worker([self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT}], root, answers)
            self.assertEqual(outbox[1]["result"], {"target": "owned", "session": "s"})
            methods = [(m, s) for m, s, _ in calls]
            self.assertEqual(methods[:2], [("Target.createTarget", None), ("Target.attachToTarget", None)])
            enabled = {m for m, s in methods if s == "s"}
            self.assertTrue({"Page.enable", "Network.enable", "DOM.enable", "Runtime.enable"} <= enabled)
            self.assertEqual(ensure.call_count, 1)

    def test_a_background_tab_is_not_throttled_because_it_is_told_it_has_focus(self):
        # A hidden tab runs chained timers about once a second (10 ms asked, ~1000 ms measured): waits in cells would crawl.
        answers = {**self.page, "Target.createTarget": {"targetId": "owned"}, "Target.attachToTarget": {"sessionId": "s"}}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT}], root, answers)
            self.assertTrue(outbox[1]["ok"])
            self.assertIn(("Emulation.setFocusEmulationEnabled", "s", {"enabled": True}), calls)
            self.assertEqual(calls[0][2].get("background"), True, "the tab still opens in the background")

    def test_open_installs_webmcp_shim_on_new_documents_without_overriding_native(self):
        answers = {**self.page, "Target.createTarget": {"targetId": "owned"}, "Target.attachToTarget": {"sessionId": "s"}}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT}], root, answers)
            self.assertTrue(outbox[1]["ok"])
            shim_calls = [params for method, session, params in calls if method == "Page.addScriptToEvaluateOnNewDocument" and session == "s"]
            self.assertEqual(len(shim_calls), 1)
            source = shim_calls[0]["source"]
            self.assertIn("navigator.modelContext", source)
            self.assertIn("registerTool", source)
            self.assertIn("provideContext", source)

    def test_cells_on_one_tab_share_variables_across_requests_and_each_reply_carries_its_id(self):
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, "n = 20"), self.cell(2, "n + 22")], root, self.page)
            self.assertEqual([reply["id"] for reply in outbox], [0, 1, 2])
            self.assertEqual(outbox[2]["result"]["output"], "42\n")
            self.assertEqual(outbox[2]["result"]["url"], "http://127.0.0.1:8080/p")

    def test_a_running_cell_streams_what_it_prints_before_its_reply(self):
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, "print('a')\nprint('b')")], root, self.page)
            self.assertEqual("".join(m["progress"] for m in self.progress), "a\nb\n")
            self.assertTrue(all(m["id"] == 1 for m in self.progress))
            self.assertEqual(outbox[1]["result"]["output"], "a\nb\n")

    def test_progress_coalesces_many_prints_and_flushes_on_completion_error_and_explicit_flush(self):
        with tempfile.TemporaryDirectory() as root:
            code = "for i in range(5000):\n    print(f'line-{i:04d} 0123456789abcdefghij')"
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, code)], root, self.page)
            expected = "".join(f"line-{i:04d} 0123456789abcdefghij\n" for i in range(5000))
            self.assertEqual("".join(m["progress"] for m in self.progress), expected)
            self.assertEqual(outbox[1]["result"]["output"], expected)
            self.assertLess(len(self.progress), 100, "5000 print() calls should coalesce into far fewer IPC frames")

        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, "print('before error')\nraise RuntimeError('boom')")], root, self.page)
            self.assertEqual("".join(m["progress"] for m in self.progress), "before error\n")
            self.assertEqual(outbox[1]["result"]["status"], "error")
            self.assertEqual(outbox[1]["result"]["output"], "before error\n")

        with tempfile.TemporaryDirectory() as root:
            code = "print('first', flush=True)\nprint('second', flush=True)"
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, code)], root, self.page)
            self.assertEqual([m["progress"] for m in self.progress], ["first\n", "second\n"])
            self.assertEqual(outbox[1]["result"]["output"], "first\nsecond\n")

        import repl
        seen = []
        sink = []
        now = [100.0]
        with patch("repl.time.monotonic", side_effect=lambda: now[0]):
            writer = repl._Writer(sink, seen.append)
            writer.write("a")
            writer.write("b")
            self.assertEqual(seen, [])
            self.assertEqual(sink, ["a", "b"])
            now[0] += 0.06
            writer.write("c")
            self.assertEqual(seen, ["abc"])
            writer.write("d")
            writer.flush()
            self.assertEqual(seen, ["abc", "d"])

    def test_a_cell_error_is_an_ok_reply_carrying_status_error_and_the_worker_keeps_serving(self):
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, "1/0"), {"id": 2, "control": "ping"}], root, self.page)
            self.assertTrue(outbox[1]["ok"])
            self.assertEqual(outbox[1]["result"]["status"], "error")
            self.assertEqual(outbox[2]["control"], "pong")

    def test_close_closes_the_target_and_forgets_the_namespace(self):
        with tempfile.TemporaryDirectory() as root:
            close = {"id": 2, "action": "close", "endpoint": ENDPOINT, "target": "owned", "session": "s"}
            answers = {**self.page, "Target.closeTarget": {"success": True}}
            _, outbox, calls, _ = self.run_worker([self.hello, self.cell(1, "n = 1"), close, self.cell(3, "n")], root, answers)
            self.assertEqual(outbox[2]["result"], {"success": True})
            self.assertIn(("Target.closeTarget", None, {"targetId": "owned"}), calls)
            self.assertEqual(outbox[3]["result"]["status"], "error", "variables did not survive the close")

    def test_a_tab_whose_connection_ended_is_joined_again_by_its_own_id_and_can_still_be_closed(self):
        gone = RuntimeError("{'code': -32001, 'message': 'Session with given id not found.'}")
        with tempfile.TemporaryDirectory() as root:
            close = {"id": 2, "action": "close", "endpoint": ENDPOINT, "target": "owned", "session": "s"}
            answers = {**self.page, "Runtime.evaluate": gone, "Target.attachToTarget": {"sessionId": "s2"}, "Target.closeTarget": {"success": True}}
            _, outbox, calls, _ = self.run_worker([self.hello, self.cell(1, "n = 1"), close], root, answers)
            self.assertEqual((outbox[1]["result"]["status"], outbox[1]["result"]["session"], outbox[1]["result"]["kept"]), ("ok", "s2", False))
            self.assertIn(("Target.attachToTarget", None, {"targetId": "owned", "flatten": True}), calls, "never another tab")
            self.assertEqual(outbox[2]["result"], {"success": True})
            self.assertIn(("Target.closeTarget", None, {"targetId": "owned"}), calls)

    def test_the_removed_actions_are_refused_by_the_worker_too(self):
        with tempfile.TemporaryDirectory() as root:
            for action in ["evaluate", "navigate", "inspect", "click", "network", "intercept_start"]:
                _, outbox, calls, _ = self.run_worker([self.hello, {"id": 1, "action": action, "endpoint": ENDPOINT, "target": "owned", "session": "s"}], root)
                self.assertFalse(outbox[1]["ok"], action)
                self.assertIn("exec", outbox[1]["error"])
                self.assertEqual(calls, [])

    def test_screenshot_returns_a_jpeg_scaled_to_the_longest_side(self):
        answers = {**self.page, "Page.getLayoutMetrics": {"cssVisualViewport": {"clientWidth": 2000, "clientHeight": 1000}}, "Page.captureScreenshot": {"data": "AAAA"}}
        request = {"id": 1, "action": "screenshot", "endpoint": ENDPOINT, "target": "owned", "session": "s", "full": False, "maxWidth": 1000}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, request], root, answers)
            self.assertEqual(outbox[1]["result"]["format"], "jpeg")
            shot = [params for method, session, params in calls if method == "Page.captureScreenshot"][0]
            self.assertEqual(shot["clip"]["scale"], 0.5)

    def test_a_request_for_another_endpoint_is_refused_and_the_worker_keeps_serving(self):
        with tempfile.TemporaryDirectory() as root:
            other = {**self.cell(1, "1"), "endpoint": "http://127.0.0.1:9444"}
            _, outbox, calls, _ = self.run_worker([self.hello, other, {"id": 2, "control": "ping"}], root)
            self.assertFalse(outbox[1]["ok"])
            self.assertIn("does not match", outbox[1]["error"])
            self.assertEqual(outbox[2]["control"], "pong")
            self.assertEqual(calls, [])

    def test_a_non_loopback_endpoint_fails_the_hello_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as root:
            code, outbox, _, _ = self.run_worker([{"id": 0, "control": "hello", "endpoint": "https://example.com"}], root)
            self.assertEqual(code, 1)
            self.assertEqual(outbox[0]["control"], "error")
            self.assertIn("loopback", outbox[0]["error"].lower())

    def test_an_endpoint_check_that_times_out_is_retried_once_because_nothing_was_dispatched(self):
        attempts = []

        def flaky(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise socket.timeout("timed out")
            return version_response()
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, "1")], root, self.page, urlopen=flaky)
            self.assertTrue(outbox[1]["ok"])
            self.assertEqual(len(attempts), 2)

    def test_a_second_endpoint_timeout_is_an_error_and_no_cell_ran(self):
        def down(*args, **kwargs):
            raise socket.timeout("timed out")
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, self.cell(1, "1")], root, self.page, urlopen=down)
            self.assertFalse(outbox[1]["ok"])
            self.assertEqual(calls, [])

    def test_a_cell_is_never_run_twice_even_when_it_fails_with_a_transport_error(self):
        runs = []
        with tempfile.TemporaryDirectory() as root:
            def failing(params):
                runs.append(1)
                raise RuntimeError("socket closed")
            answers = {**self.page, "Input.dispatchMouseEvent": failing}
            _, outbox, _, _ = self.run_worker([self.hello, self.cell(1, "cdp('Input.dispatchMouseEvent', type='mousePressed', x=1, y=1)")], root, answers)
            self.assertEqual(len(runs), 1)
            self.assertEqual(outbox[1]["result"]["status"], "outcome_uncertain")

    def test_configure_sets_the_runtime_and_drops_cloud_and_telemetry_settings(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root, "BROWSER_USE_API_KEY": "secret", "BU_CDP_WS": "ws://elsewhere"}):
            bridge.configure(ENDPOINT)
            self.assertNotIn("BROWSER_USE_API_KEY", os.environ)
            self.assertNotIn("BU_CDP_WS", os.environ)
            self.assertEqual(os.environ["BH_TELEMETRY"], "0")
            self.assertEqual(os.environ["BH_RECORD"], "0")
            self.assertEqual(os.environ["BU_CDP_URL"], ENDPOINT)

    def test_the_worker_ends_its_own_daemon_when_it_stops(self):
        sent = []
        worker = bridge.Worker(ENDPOINT)
        worker.release_daemon()  # no router yet: nothing was started, nothing to stop
        worker.router = types.SimpleNamespace(tabs={}, helpers=types.SimpleNamespace(_send=sent.append))
        worker.release_daemon()
        self.assertEqual(sent, [{"meta": "shutdown"}])
        worker.router.helpers._send = lambda request: (_ for _ in ()).throw(OSError("gone"))
        worker.release_daemon()  # a daemon already gone is not an error

    def test_each_session_talks_to_its_own_daemon(self):
        # A daemon has one event buffer and reading empties it: two sessions on one daemon would steal each other's events.
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root, "PI_BROWSER_HARNESS_DAEMON": "pi-1a2b3c4d"}):
            bridge.configure(ENDPOINT)
            self.assertEqual(os.environ["BU_NAME"], "pi-1a2b3c4d")
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root, "PI_BROWSER_HARNESS_DAEMON": "../escape"}):
            with self.assertRaises(ValueError):
                bridge.configure(ENDPOINT)

    def test_type_builtin_works_inside_a_cell(self):
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker(
                [self.hello, self.cell(1, "type(42).__name__"), self.cell(2, "type('Dyn', (), {'x': 7}).x")],
                root,
                self.page,
            )
            self.assertEqual(outbox[1]["result"]["status"], "ok")
            self.assertEqual(outbox[1]["result"]["output"], "'int'\n")
            self.assertEqual(outbox[2]["result"]["status"], "ok")
            self.assertEqual(outbox[2]["result"]["output"], "7\n")


class AdoptionOrder(unittest.TestCase):
    def test_a_popup_is_reported_only_after_the_tab_that_opened_it(self):
        # The host drops a popup whose opener it does not know yet, and the worker never reports it again.
        worker = bridge.Worker(ENDPOINT, start_router=False)
        worker._pending_attaches["child"] = {"opener": "parent"}
        worker._pending_adopted["grand"] = {"target": "grand", "opener": "child"}
        self.assertNotIn("adoptedTabs", worker._collect_target_deltas())

        del worker._pending_attaches["child"]
        worker._pending_adopted["child"] = {"target": "child", "opener": "parent"}
        adopted = worker._collect_target_deltas()["adoptedTabs"]
        self.assertEqual([tab["target"] for tab in adopted], ["child", "grand"])


class RouterIntegration(unittest.TestCase):
    def setUp(self):
        listener = patch.object(bridge, "verify_endpoint", side_effect=OSError("no browser behind ENDPOINT"))
        listener.start()
        self.addCleanup(listener.stop)

    def test_rest_returns_bool_and_gates_router_only_when_frozen_and_wake_resumes(self):
        calls = []

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            calls.append((method, session_id, params))
            if method == "Runtime.evaluate" and params.get("expression") == "document.visibilityState":
                return {"result": {"value": visibility[0]}}
            return {}

        def fake_send(request, response_timeout=5.0):
            return {"events": []}

        visibility = ["visible"]
        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send):
            worker = bridge.Worker(ENDPOINT, start_router=False)
            tab = worker.tab({"target": "owned", "session": "s"}, fresh=True)
            router = worker.router

            # On non-Linux when visible, rest() skips freezing and returns False; router stays active.
            with patch.object(bridge.sys, "platform", "darwin"):
                frozen = worker.dispatch({"action": "rest", "target": "owned", "session": "s"})
            self.assertFalse(frozen)
            self.assertNotIn("s", router._resting)

            # When hidden (or on Linux), rest() freezes and returns True; router marks session resting.
            visibility[0] = "hidden"
            with patch.object(bridge.sys, "platform", "darwin"):
                frozen = worker.dispatch({"action": "rest", "target": "owned", "session": "s"})
            self.assertTrue(frozen)
            self.assertIn("s", router._resting)

            # wake() clears resting state on the router.
            bridge.wake(tab)
            self.assertNotIn("s", router._resting)
            worker.close_all()

    def test_close_all_stops_the_router_thread(self):
        import threading

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            return {}

        def fake_send(request, response_timeout=5.0):
            return {"events": []}

        baseline = threading.active_count()
        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send):
            worker = bridge.Worker(ENDPOINT, start_router=True)
            worker.tab({"target": "owned", "session": "s"}, fresh=True)
            self.assertIsNotNone(worker.router.thread)
            self.assertTrue(worker.router.thread.is_alive())
            worker.close_all()
            self.assertIsNone(worker.router.thread)
            self.assertEqual(threading.active_count(), baseline)


class TypeDispatch(unittest.TestCase):
    def test_dispatches_builtin_type_and_tab_helper(self):
        import repl

        calls = []

        def helper(id, text, enter=False):
            calls.append((id, text, enter))
            return f"typed:{id}:{text}:{enter}"

        self.assertIs(repl._type_dispatch(helper, 123), int)
        cls = repl._type_dispatch(helper, "Dyn", (), {"x": 7})
        self.assertIsInstance(cls, type)
        self.assertEqual(cls.x, 7)
        self.assertEqual(calls, [])

        self.assertEqual(repl._type_dispatch(helper, 5, "hello"), "typed:5:hello:False")
        self.assertEqual(repl._type_dispatch(helper, 5, "hello", True), "typed:5:hello:True")
        self.assertEqual(repl._type_dispatch(helper, 5, text="hi", enter=True), "typed:5:hi:True")
        self.assertEqual(repl._type_dispatch(helper, 5, text="only-kw"), "typed:5:only-kw:False")
        self.assertEqual(
            calls,
            [(5, "hello", False), (5, "hello", True), (5, "hi", True), (5, "only-kw", False)],
        )


class OpenEmulation(Serve):
    def test_open_applies_viewport_and_color_scheme_before_returning(self):
        answers = {**self.page, "Target.createTarget": {"targetId": "owned"}, "Target.attachToTarget": {"sessionId": "s"}}
        req = {
            "id": 1, "action": "open", "endpoint": ENDPOINT,
            "viewport": {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            "colorScheme": "dark",
        }
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, req, self.cell(2, "emulate()")], root, answers)
            self.assertTrue(outbox[1]["ok"])
            self.assertEqual(
                outbox[1]["result"]["viewport"],
                {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )
            self.assertEqual(outbox[1]["result"]["colorScheme"], "dark")
            self.assertIn(
                ("Emulation.setDeviceMetricsOverride", "s",
                 {"width": 390, "height": 844, "deviceScaleFactor": 2.0, "mobile": True}),
                calls,
            )
            self.assertIn(
                ("Emulation.setEmulatedMedia", "s",
                 {"media": "", "features": [{"name": "prefers-color-scheme", "value": "dark"}]}),
                calls,
            )
            self.assertEqual(outbox[2]["result"]["output"].strip(), "{'color_scheme': 'dark'}")

    def test_dispatch_returns_cleared_overrides_on_reconnect_for_exec_state_and_screenshot(self):
        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Target.attachToTarget":
                sessions[0] += 1
                return {"sessionId": f"s{sessions[0]}"}
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/p"}}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}}
            if method == "Page.captureScreenshot":
                return {"data": "AAAA"}
            if method == "Accessibility.getFullAXTree":
                return {"nodes": []}
            if method == "Runtime.evaluate":
                return {"result": {"value": [800, 600, 1]}}
            return {}

        def fake_send(request, response_timeout=5.0):
            return {"events": []}

        sessions = [0]
        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send):
            worker = bridge.Worker(ENDPOINT, start_router=False)
            tab = worker.tab({"target": "owned", "session": "s0"}, fresh=True)
            tab.apply_viewport(width=390, height=844, device_scale_factor=2, mobile=True)
            tab.apply_emulation(color_scheme="dark")
            tab.interceptor = types.SimpleNamespace(close=lambda: None)
            tab.ended = True
            with self.assertRaises(ValueError):
                worker.dispatch({"action": "exec", "target": "owned", "session": "s0"})  # fails after the reattach: the list waits
            shot = worker.dispatch({"action": "screenshot", "target": "owned", "session": "s0"})
            self.assertEqual(shot["session"], "s1")
            self.assertTrue(shot["kept"])
            self.assertEqual(shot["cleared"], ["viewport", "emulation", "interception"])

            second = worker.dispatch({"action": "exec", "target": "owned", "session": "s1", "code": "resize()['width']"})
            self.assertEqual(second["cleared"], [])
            self.assertEqual(second["output"].strip(), "800")

            tab.apply_viewport(width=800, height=600)
            tab.ended = True
            rejoined_exec = worker.dispatch({"action": "exec", "target": "owned", "session": "s1", "code": "1"})
            self.assertEqual(rejoined_exec["session"], "s2")
            self.assertEqual(rejoined_exec["cleared"], ["viewport"])
            worker.close_all()

    def test_open_rejects_invalid_viewport_or_color_scheme_before_creating_target(self):
        with tempfile.TemporaryDirectory() as root:
            for bad in [
                {"id": 1, "action": "open", "endpoint": ENDPOINT, "viewport": {"width": 0, "height": 600}},
                {"id": 2, "action": "open", "endpoint": ENDPOINT, "colorScheme": "sepia"},
                {"id": 3, "action": "open", "endpoint": ENDPOINT, "ignoreHttpsErrors": "true"},
                {"id": 4, "action": "open", "endpoint": ENDPOINT, "ignoreHttpsErrors": 1},
            ]:
                _, outbox, calls, _ = self.run_worker([self.hello, bad], root)
                self.assertFalse(outbox[1]["ok"])
                self.assertEqual(calls, [])

    def test_open_applies_ignore_https_errors_only_when_enabled(self):
        answers = {**self.page, "Target.createTarget": {"targetId": "owned"}, "Target.attachToTarget": {"sessionId": "s"}}
        with tempfile.TemporaryDirectory() as root:
            req_default = {"id": 1, "action": "open", "endpoint": ENDPOINT}
            _, outbox, calls, _ = self.run_worker([self.hello, req_default], root, answers)
            self.assertTrue(outbox[1]["ok"])
            self.assertNotIn("ignoreHttpsErrors", outbox[1]["result"])
            self.assertFalse(any(m == "Security.setIgnoreCertificateErrors" for m, _, _ in calls))

        with tempfile.TemporaryDirectory() as root:
            req_false = {"id": 1, "action": "open", "endpoint": ENDPOINT, "ignoreHttpsErrors": False}
            _, outbox, calls, _ = self.run_worker([self.hello, req_false], root, answers)
            self.assertTrue(outbox[1]["ok"])
            self.assertNotIn("ignoreHttpsErrors", outbox[1]["result"])
            self.assertFalse(any(m == "Security.setIgnoreCertificateErrors" for m, _, _ in calls))

        with tempfile.TemporaryDirectory() as root:
            req_true = {"id": 1, "action": "open", "endpoint": ENDPOINT, "ignoreHttpsErrors": True}
            _, outbox, calls, _ = self.run_worker([self.hello, req_true, self.cell(2, "emulate()")], root, answers)
            self.assertTrue(outbox[1]["ok"])
            self.assertIs(outbox[1]["result"]["ignoreHttpsErrors"], True)
            self.assertIn(("Security.setIgnoreCertificateErrors", "s", {"ignore": True}), calls)
            self.assertEqual(outbox[2]["result"]["output"].strip(), "{'ignore_https_errors': True}")


class CloseAllTeardown(unittest.TestCase):
    def setUp(self):
        listener = patch.object(bridge, "verify_endpoint", side_effect=OSError("no browser behind ENDPOINT"))
        listener.start()
        self.addCleanup(listener.stop)

    def test_rest_bounds_all_cdp_timeouts_with_deadline_and_fails_fast_when_expired(self):
        import time

        seen_timeouts = []

        def fake_cdp(method, session_id=None, _response_timeout=None, **params):
            seen_timeouts.append((method, _response_timeout))
            if method == "Runtime.evaluate":
                return {"result": {"value": "hidden"}}
            return {}

        tab = types.SimpleNamespace(session="s1", away=True)
        with patch("browser_harness.helpers.cdp", fake_cdp):
            # Default deadline=None preserves original timeouts (None, 1, None).
            self.assertTrue(bridge.rest(tab))
            self.assertEqual(seen_timeouts, [
                ("Emulation.setFocusEmulationEnabled", None),
                ("Runtime.evaluate", 1),
                ("Page.setWebLifecycleState", None),
            ])

            # With a 5.0 s deadline, every call is capped at 1.0 s.
            seen_timeouts.clear()
            self.assertTrue(bridge.rest(tab, deadline=time.monotonic() + 5.0))
            self.assertEqual([m for m, _ in seen_timeouts], [
                "Emulation.setFocusEmulationEnabled",
                "Runtime.evaluate",
                "Page.setWebLifecycleState",
            ])
            for method, timeout in seen_timeouts:
                self.assertIsNotNone(timeout, method)
                self.assertGreater(timeout, 0.0, method)
                self.assertLessEqual(timeout, 1.0, method)

            # With an already-expired deadline, no CDP calls are sent.
            seen_timeouts.clear()
            with self.assertRaises(TimeoutError):
                bridge.rest(tab, deadline=time.monotonic() - 0.1)
            self.assertEqual(seen_timeouts, [])

    def test_clear_emulation_caps_timeout_stops_on_first_timeout_and_clears_local_state(self):
        import repl
        import time

        calls = []

        def fake_cdp(method, session_id=None, _response_timeout=None, **params):
            calls.append((method, _response_timeout))
            if method == "Emulation.clearDeviceMetricsOverride":
                raise TimeoutError("timed out")
            return {}

        def fake_send(request, response_timeout=5.0):
            return {"events": []}

        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send):
            router = repl.Router(min_interval=0)
            tab = repl.Tab(router, ENDPOINT, "t1", "s1")
            tab._viewport = {"width": 800, "height": 600, "deviceScaleFactor": 1.0, "mobile": False}
            tab._emulation = {"color_scheme": "dark", "network": "offline", "cpu_throttling_rate": 4, "has_touch": True}

            tab.clear_emulation(deadline=time.monotonic() + 0.4)
            # Stops after first TimeoutError instead of issuing 6 more CDP calls.
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "Emulation.clearDeviceMetricsOverride")
            self.assertGreater(calls[0][1], 0.0)
            self.assertLessEqual(calls[0][1], 0.4 + 1e-9)
            # Local state is still cleared.
            self.assertIsNone(tab._viewport)
            self.assertEqual(tab._emulation, {})

            # Already-expired deadline issues zero CDP calls and still clears state.
            calls.clear()
            tab._viewport = {"width": 800, "height": 600, "deviceScaleFactor": 1.0, "mobile": False}
            tab._emulation = {"color_scheme": "dark"}
            tab.clear_emulation(deadline=time.monotonic() - 0.1)
            self.assertEqual(calls, [])
            self.assertIsNone(tab._viewport)
            self.assertEqual(tab._emulation, {})

    def test_interceptor_close_respects_deadline(self):
        import interception
        import threading
        import time

        ws_closed = []
        sent = []
        join_timeouts = []

        class FakeWS:
            def close(self):
                ws_closed.append(True)

        class FakeThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                join_timeouts.append(timeout)

        editor = object.__new__(interception.Interceptor)
        editor.lock = threading.Lock()
        editor.thread = FakeThread()
        editor.session = "s1"
        editor.fetch_enabled = True
        editor.ws = FakeWS()
        editor.send = lambda method, params: sent.append((method, params))

        # Expired deadline skips Fetch.disable, still closes WS, and joins with 0.0.
        editor.close(deadline=time.monotonic() - 0.1)
        self.assertEqual(sent, [])
        self.assertEqual(ws_closed, [True])
        self.assertEqual(join_timeouts, [0.0])
        self.assertFalse(editor.fetch_enabled)

    def test_close_all_runs_interceptor_and_emulation_cleanup_before_rest(self):
        events = []

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            events.append((session_id, method))
            if method == "Runtime.evaluate":
                return {"result": {"value": "hidden"}}
            return {}

        def fake_send(request, response_timeout=5.0):
            return {"events": []}

        class FakeInterceptor:
            def close(self, deadline=None):
                events.append(("s1", "interceptor.close"))

        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send):
            worker = bridge.Worker(ENDPOINT, start_router=False)
            tab = worker.tab({"target": "t1", "session": "s1"}, fresh=True)
            tab.interceptor = FakeInterceptor()
            tab._viewport = {"width": 800, "height": 600, "deviceScaleFactor": 1.0, "mobile": False}
            tab._emulation = {"color_scheme": "dark"}

            worker.close_all()

            methods = [m for _, m in events]
            self.assertIn("interceptor.close", methods)
            self.assertIn("Emulation.clearDeviceMetricsOverride", methods)
            self.assertIn("Emulation.setEmulatedMedia", methods)
            self.assertIn("Page.setWebLifecycleState", methods)
            freeze_idx = methods.index("Page.setWebLifecycleState")
            self.assertLess(methods.index("interceptor.close"), freeze_idx)
            self.assertLess(methods.index("Emulation.clearDeviceMetricsOverride"), freeze_idx)
            self.assertLess(methods.index("Emulation.setEmulatedMedia"), freeze_idx)
            self.assertEqual(worker.router.snapshot(), [])

    def test_close_all_parallelizes_8_and_16_tabs_and_restores_thread_count(self):
        import threading
        import time

        per_call_delay = 0.04

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            time.sleep(per_call_delay)
            if method == "Runtime.evaluate":
                return {"result": {"value": "hidden"}}
            return {}

        def fake_send(request, response_timeout=5.0):
            return {"events": []}

        for count in (8, 16):
            with self.subTest(tabs=count):
                baseline = threading.active_count()
                with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send):
                    worker = bridge.Worker(ENDPOINT, start_router=True)
                    for i in range(count):
                        worker.tab({"target": f"t{i}", "session": f"s{i}", "host": "remote"}, fresh=True)

                    start = time.monotonic()
                    worker.close_all(budget=1.5)
                    elapsed = time.monotonic() - start

                    # Sequential would take count * 3 * 0.04s (0.96s for 8, 1.92s for 16).
                    # Parallel runs every tab at once (~0.12s).
                    max_expected = 0.55 if count == 8 else 0.85
                    self.assertLess(elapsed, max_expected, f"{count} tabs took {elapsed:.3f}s")
                    self.assertEqual(worker.router.snapshot(), [])
                    self.assertIsNone(worker.router.thread)
                    self.assertEqual(threading.active_count(), baseline)

    def test_close_all_reaches_the_ninth_tab_when_eight_others_hang(self):
        import threading

        unblock, frozen = threading.Event(), []

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if session_id not in (None, "s8"):
                unblock.wait(timeout=5.0)
                return {}
            if method == "Page.setWebLifecycleState":
                frozen.append(session_id)
            return {"result": {"value": "hidden"}}

        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", lambda request, response_timeout=5.0: {"events": []}):
            worker = bridge.Worker(ENDPOINT, start_router=True)
            for i in range(9):
                worker.tab({"target": f"t{i}", "session": f"s{i}", "host": "remote"}, fresh=True)
            try:
                worker.close_all(budget=0.5)
                self.assertEqual(frozen, ["s8"])
                hung = [thread for thread in threading.enumerate() if thread.name == "pi-tab-close"]
                self.assertTrue(hung and all(thread.daemon for thread in hung), "a hung close must not hold the process at exit")
            finally:
                unblock.set()
                for thread in threading.enumerate():
                    if thread.name.startswith("pi-tab-close"):
                        thread.join(timeout=2.0)

    def test_close_all_hung_tab_fails_fast_without_blocking_healthy_tabs_or_release_daemon(self):
        import threading
        import time

        unblock_hung = threading.Event()
        hung_threads = []

        def cleanup():
            unblock_hung.set()
            for t in list(hung_threads) + [
                t for t in threading.enumerate() if t.name.startswith("pi-tab-close")
            ]:
                t.join(timeout=2.0)

        self.addCleanup(cleanup)
        frozen_sessions = set()
        lock = threading.Lock()
        daemon_sent = []

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if session_id == "s-hung":
                # Simulate a tab whose transport ignores _response_timeout and hangs.
                with lock:
                    hung_threads.append(threading.current_thread())
                unblock_hung.wait(timeout=5.0)
                return {}
            time.sleep(0.02)
            if method == "Runtime.evaluate":
                return {"result": {"value": "hidden"}}
            if method == "Page.setWebLifecycleState":
                with lock:
                    frozen_sessions.add(session_id)
            return {}

        def fake_send(request, response_timeout=5.0):
            if request.get("meta") == "shutdown":
                daemon_sent.append(request)
                return {"ok": True}
            return {"events": []}

        with patch("browser_harness.helpers.cdp", fake_cdp), patch("browser_harness.helpers._send", fake_send), \
                patch("browser_harness._ipc.identify", return_value=None):
            worker = bridge.Worker(ENDPOINT, start_router=True)
            worker.tab({"target": "t-hung", "session": "s-hung"}, fresh=True)
            for i in range(3):
                worker.tab({"target": f"t{i}", "session": f"s{i}"}, fresh=True)

            start = time.monotonic()
            worker.close_all(budget=0.25)
            worker.release_daemon()
            elapsed = time.monotonic() - start

            self.assertLess(elapsed, 0.8, f"hung tab delayed teardown to {elapsed:.3f}s")
            self.assertEqual(frozen_sessions, {"s0", "s1", "s2"})
            self.assertEqual(worker.router.snapshot(), [])
            self.assertIsNone(worker.router.thread)
            self.assertEqual(daemon_sent, [{"meta": "shutdown"}])


class IsolatedContext(Serve):
    def test_open_creates_reuses_and_disposes_browser_context_on_last_tab_close(self):
        created_targets = iter(["t1", "t2"])
        attached_sessions = iter(["s1", "s2"])
        answers = {
            **self.page,
            "Target.createBrowserContext": {"browserContextId": "ctx-1"},
            "Target.getBrowserContexts": {"browserContextIds": ["ctx-1"]},
            "Target.createTarget": lambda params: {"targetId": next(created_targets)},
            "Target.attachToTarget": lambda params: {"sessionId": next(attached_sessions)},
            "Target.closeTarget": {"success": True},
            "Target.disposeBrowserContext": {},
            "Target.getTargets": lambda params: {"targetInfos": next(listings)},
        }
        listings = iter([[{"type": "page", "targetId": "t2", "browserContextId": "ctx-1"}], []])
        messages = [
            self.hello,
            {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "user-a"},
            {"id": 2, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "user-a"},
            {"id": 3, "action": "close", "endpoint": ENDPOINT, "target": "t1", "session": "s1", "browserContextId": "ctx-1"},
            {"id": 4, "action": "close", "endpoint": ENDPOINT, "target": "t2", "session": "s2", "browserContextId": "ctx-1"},
        ]
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(messages, root, answers)
            self.assertEqual(outbox[1]["result"], {"target": "t1", "session": "s1", "isolatedContext": "user-a", "browserContextId": "ctx-1"})
            self.assertEqual(outbox[2]["result"], {"target": "t2", "session": "s2", "isolatedContext": "user-a", "browserContextId": "ctx-1"})
            create_ctx_calls = [c for c in calls if c[0] == "Target.createBrowserContext"]
            self.assertEqual(len(create_ctx_calls), 1)
            create_target_calls = [params for method, _, params in calls if method == "Target.createTarget"]
            self.assertEqual(create_target_calls, [
                {"url": "about:blank", "background": True, "browserContextId": "ctx-1"},
                {"url": "about:blank", "background": True, "browserContextId": "ctx-1"},
            ])
            dispose_calls = [params for method, _, params in calls if method == "Target.disposeBrowserContext"]
            self.assertEqual(dispose_calls, [{"browserContextId": "ctx-1"}])

    def test_open_reuses_controller_supplied_browser_context_id_after_worker_restart(self):
        answers = {
            **self.page,
            "Target.getBrowserContexts": {"browserContextIds": ["ctx-from-controller"]},
            "Target.getTargets": {"targetInfos": [{"type": "page", "targetId": "t1", "browserContextId": "ctx-from-controller"}]},
            "Target.createTarget": {"targetId": "t2"},
            "Target.attachToTarget": {"sessionId": "s2"},
        }
        req = {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "user-a", "browserContextId": "ctx-from-controller"}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, req], root, answers)
            self.assertTrue(outbox[1]["ok"])
            self.assertEqual(outbox[1]["result"]["browserContextId"], "ctx-from-controller")
            self.assertEqual([c for c in calls if c[0] == "Target.createBrowserContext"], [])
            self.assertIn(("Target.createTarget", None, {"url": "about:blank", "background": True, "browserContextId": "ctx-from-controller"}), calls)

    def test_close_after_worker_restart_keeps_a_context_that_still_has_a_page(self):
        answers = {
            **self.page,
            "Target.getBrowserContexts": {"browserContextIds": ["ctx-1"]},
            "Target.createTarget": {"targetId": "t2"},
            "Target.attachToTarget": {"sessionId": "s2"},
            "Target.closeTarget": {"success": True},
            "Target.getTargets": {"targetInfos": [{"type": "page", "targetId": "t1", "browserContextId": "ctx-1"}]},
        }
        messages = [
            self.hello,
            {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "user-a", "browserContextId": "ctx-1"},
            {"id": 2, "action": "close", "endpoint": ENDPOINT, "target": "t2", "session": "s2", "browserContextId": "ctx-1"},
        ]
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(messages, root, answers)
            self.assertTrue(outbox[2]["ok"])
            self.assertEqual([c for c in calls if c[0] == "Target.disposeBrowserContext"], [])

    def test_close_succeeds_when_the_context_check_fails(self):
        answers = {**self.page, "Target.closeTarget": {"success": True}, "Target.getTargets": RuntimeError("gone")}
        messages = [self.hello, {"id": 1, "action": "close", "endpoint": ENDPOINT, "target": "t1", "session": "s1", "browserContextId": "ctx-1"}]
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker(messages, root, answers)
            self.assertEqual(outbox[1]["result"], {"success": True})

    def test_open_replaces_a_remembered_context_with_no_page_left(self):
        answers = {
            **self.page,
            "Target.getBrowserContexts": {"browserContextIds": ["ctx-old"]},
            "Target.getTargets": {"targetInfos": []},
            "Target.disposeBrowserContext": RuntimeError("refused"),
            "Target.createBrowserContext": {"browserContextId": "ctx-new"},
            "Target.createTarget": {"targetId": "t1"},
            "Target.attachToTarget": {"sessionId": "s1"},
        }
        messages = [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "a", "browserContextId": "ctx-old"}]
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker(messages, root, answers)
            self.assertEqual(outbox[1]["result"]["browserContextId"], "ctx-new")

    def test_open_replaces_a_remembered_context_that_the_browser_no_longer_has(self):
        answers = {
            **self.page,
            "Target.getBrowserContexts": {"browserContextIds": []},
            "Target.createBrowserContext": {"browserContextId": "ctx-new"},
            "Target.createTarget": {"targetId": "t1"},
            "Target.attachToTarget": {"sessionId": "s1"},
        }
        req = {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "user-a", "browserContextId": "ctx-gone"}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, _, _ = self.run_worker([self.hello, req], root, answers)
            self.assertEqual(outbox[1]["result"]["browserContextId"], "ctx-new")

    def test_open_disposes_new_context_on_create_target_or_attach_failure(self):
        for fail_method in ("Target.createTarget", "Target.attachToTarget"):
            with self.subTest(fail_method=fail_method), tempfile.TemporaryDirectory() as root:
                answers = {
                    **self.page,
                    "Target.createBrowserContext": {"browserContextId": "ctx-rollback"},
                    "Target.createTarget": RuntimeError("create failed") if fail_method == "Target.createTarget" else {"targetId": "t1"},
                    "Target.attachToTarget": RuntimeError("attach failed") if fail_method == "Target.attachToTarget" else {"sessionId": "s1"},
                    "Target.closeTarget": {"success": True},
                    "Target.disposeBrowserContext": {},
                }
                _, outbox, calls, _ = self.run_worker(
                    [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "temp"}],
                    root,
                    answers,
                )
                self.assertFalse(outbox[1]["ok"])
                self.assertIn(("Target.disposeBrowserContext", None, {"browserContextId": "ctx-rollback"}), calls)

    def test_open_does_not_dispose_reused_context_on_failure(self):
        answers = {
            **self.page,
            "Target.createTarget": {"targetId": "t2"},
            "Target.attachToTarget": RuntimeError("attach failed"),
            "Target.getBrowserContexts": {"browserContextIds": ["ctx-shared"]},
            "Target.closeTarget": {"success": True},
            "Target.disposeBrowserContext": {},
        }
        req = {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "user-a", "browserContextId": "ctx-shared"}
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker([self.hello, req], root, answers)
            self.assertFalse(outbox[1]["ok"])
            self.assertEqual([c for c in calls if c[0] == "Target.disposeBrowserContext"], [])

    def test_open_skips_profile_of_for_isolated_host_tabs_and_validates_context_name(self):
        answers = {
            **self.page,
            "Target.createBrowserContext": {"browserContextId": "ctx-host"},
            "Target.createTarget": {"targetId": "t-host"},
            "Target.attachToTarget": {"sessionId": "s-host"},
        }
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT, "host": "desk", "isolatedContext": "clean"}],
                root,
                answers,
            )
            self.assertTrue(outbox[1]["ok"])
            self.assertNotIn("profile", outbox[1]["result"])
            self.assertEqual([c for c in calls if c[0] == "Page.navigate"], [])

        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "bad name!"}],
                root,
                answers,
            )
            self.assertFalse(outbox[1]["ok"])
            self.assertEqual(calls, [])

    def test_open_configures_download_behavior_for_local_and_isolated_contexts_but_not_remote_hosts(self):
        answers = {
            **self.page,
            "Target.createBrowserContext": {"browserContextId": "ctx-dl"},
            "Target.createTarget": {"targetId": "t-dl"},
            "Target.attachToTarget": {"sessionId": "s-dl"},
        }
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT}],
                root,
                answers,
            )
            self.assertTrue(outbox[1]["ok"])
            self.assertEqual([c for c in calls if c[0] == "Browser.setDownloadBehavior"], [], "someone's own browser keeps its downloads")

        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "browser.json").write_text(json.dumps({"endpoint": ENDPOINT}))
            _, outbox, calls, _ = self.run_worker(
                [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT}],
                root,
                answers,
            )
            self.assertTrue(outbox[1]["ok"])
            dl_calls = [(session, params) for method, session, params in calls if method == "Browser.setDownloadBehavior"]
            self.assertEqual(len(dl_calls), 1)
            session, params = dl_calls[0]
            self.assertIsNone(session)
            self.assertEqual(params["behavior"], "allowAndName")
            self.assertIs(params["eventsEnabled"], True)
            self.assertEqual(Path(params["downloadPath"]), Path(root) / "downloads")
            self.assertTrue((Path(root) / "downloads").is_dir())
            self.assertNotIn("browserContextId", params)

        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT, "isolatedContext": "exports"}],
                root,
                answers,
            )
            self.assertTrue(outbox[1]["ok"])
            dl_calls = [params for method, _, params in calls if method == "Browser.setDownloadBehavior"]
            self.assertEqual(len(dl_calls), 1)
            self.assertEqual(dl_calls[0]["behavior"], "allowAndName")
            self.assertIs(dl_calls[0]["eventsEnabled"], True)
            self.assertEqual(dl_calls[0]["browserContextId"], "ctx-dl")
            self.assertEqual(Path(dl_calls[0]["downloadPath"]), Path(root) / "downloads")

        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [self.hello, {"id": 1, "action": "open", "endpoint": ENDPOINT, "host": "desk", "isolatedContext": "clean"}],
                root,
                answers,
            )
            self.assertTrue(outbox[1]["ok"])
            self.assertEqual([c for c in calls if c[0] == "Browser.setDownloadBehavior"], [])

    def test_worker_restart_reapplies_download_behavior_idempotently_for_capturing_tabs_only(self):
        # After a worker restart, Worker.tab adopts existing tabs (tab is None, fresh=False).
        answers = {**self.page, "Target.attachToTarget": {"sessionId": "s-new"}}

        # 1. Harness browser default context: configures once across multiple tabs in the same context.
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "browser.json").write_text(json.dumps({"endpoint": ENDPOINT}))
            _, outbox, calls, _ = self.run_worker(
                [
                    self.hello,
                    self.cell(1, "1", target="t1", session="s1"),
                    self.cell(2, "2", target="t1", session="s1"),
                    self.cell(3, "3", target="t2", session="s2"),
                ],
                root,
                answers,
            )
            self.assertTrue(all(m["ok"] for m in outbox[1:]))
            dl_calls = [params for method, _, params in calls if method == "Browser.setDownloadBehavior"]
            self.assertEqual(len(dl_calls), 1)
            self.assertEqual(dl_calls[0]["behavior"], "allowAndName")
            self.assertIs(dl_calls[0]["eventsEnabled"], True)
            self.assertNotIn("browserContextId", dl_calls[0])

        # 2. Isolated context on external browser: configures once per browserContextId.
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [
                    self.hello,
                    self.cell(1, "1", target="t1", session="s1", browserContextId="ctx-1"),
                    self.cell(2, "2", target="t2", session="s2", browserContextId="ctx-1"),
                    self.cell(3, "3", target="t3", session="s3", browserContextId="ctx-2"),
                ],
                root,
                answers,
            )
            self.assertTrue(all(m["ok"] for m in outbox[1:]))
            dl_calls = [params for method, _, params in calls if method == "Browser.setDownloadBehavior"]
            self.assertEqual([p.get("browserContextId") for p in dl_calls], ["ctx-1", "ctx-2"])

        # 3. Non-capturing tabs (external default context and remote host) never call Browser.setDownloadBehavior.
        with tempfile.TemporaryDirectory() as root:
            _, outbox, calls, _ = self.run_worker(
                [
                    self.hello,
                    self.cell(1, "1", target="t-ext", session="s-ext"),
                    self.cell(2, "2", target="t-remote", session="s-remote", host="desk", browserContextId="ctx-remote"),
                ],
                root,
                answers,
            )
            self.assertTrue(all(m["ok"] for m in outbox[1:]))
            self.assertEqual([c for c in calls if c[0] == "Browser.setDownloadBehavior"], [])

    def test_target_discovery_enables_once_per_daemon_and_re_enables_after_renew(self):
        answers = {
            **self.page,
            "Target.createTarget": {"targetId": "owned"},
            "Target.attachToTarget": {"sessionId": "s"},
        }
        calls = []

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            calls.append((method, session_id, params))
            ans = answers.get(method, {})
            return ans(params) if callable(ans) else ans

        def send(request, response_timeout=5.0):
            return {"events": []}

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}), \
                patch("browser_harness.helpers.cdp", cdp), patch("browser_harness.helpers._send", send), \
                patch("browser_harness._ipc.identify", side_effect=[101, 101, 202]):
            worker = bridge.Worker(ENDPOINT)
            worker.renew()
            worker.dispatch({"action": "open", "endpoint": ENDPOINT})
            worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "owned", "session": "s", "code": "1"})
            discover_calls = [p for m, s, p in calls if m == "Target.setDiscoverTargets" and s is None]
            self.assertEqual(discover_calls, [{"discover": True}])

            worker.renew()
            worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "owned", "session": "s", "code": "2"})
            discover_calls = [p for m, s, p in calls if m == "Target.setDiscoverTargets" and s is None]
            self.assertEqual(discover_calls, [{"discover": True}], "same daemon does not re-enable discovery")

            worker.renew()
            answers["Target.attachToTarget"] = {"sessionId": "s2"}
            worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "owned", "session": "s", "code": "3"})
            discover_calls = [p for m, s, p in calls if m == "Target.setDiscoverTargets" and s is None]
            self.assertEqual(discover_calls, [{"discover": True}, {"discover": True}], "new daemon re-enables discovery")

    def test_target_discovery_retries_after_the_listener_failed(self):
        worker = bridge.Worker(ENDPOINT, start_router=True)
        worker.router = types.SimpleNamespace(handle_target_event=None)
        with patch("browser_harness.helpers.cdp"), patch.object(bridge, "verify_endpoint"), \
                patch.object(bridge._TargetWatcher, "start", side_effect=[OSError("down"), None]) as start, \
                patch.object(bridge._TargetWatcher, "alive", return_value=True):
            for _ in range(3):
                worker._ensure_target_discovery()
        self.assertEqual(start.call_count, 2)

    def test_adopts_opener_verified_and_transitive_child_tabs_and_ignores_unrelated_targets(self):
        calls = []
        attach_seq = [0]
        queued_events = []

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            calls.append((method, session_id, params))
            if method == "Target.createBrowserContext":
                return {"browserContextId": "ctx-iso"}
            if method == "Target.createTarget":
                return {"targetId": "parent-1"}
            if method == "Target.attachToTarget":
                attach_seq[0] += 1
                return {"sessionId": f"s-{attach_seq[0]}"}
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/p"}}
            if method == "Target.getTargets":
                return {"targetInfos": [{"type": "page", "targetId": "parent-1", "browserContextId": "ctx-iso"}]}
            return {}

        def send(request, response_timeout=5.0):
            if request == {"meta": "drain_events"}:
                batch = list(queued_events)
                queued_events.clear()
                return {"events": batch}
            return {}

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}), \
                patch("browser_harness.helpers.cdp", cdp), patch("browser_harness.helpers._send", send):
            worker = bridge.Worker(ENDPOINT)
            opened = worker.dispatch({"action": "open", "endpoint": ENDPOINT, "isolatedContext": "oauth"})
            self.assertEqual(opened["target"], "parent-1")
            self.assertNotIn("adoptedTabs", opened)

            queued_events.extend([
                {"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "personal-1", "type": "page", "url": "https://mail.example/"}}},
                {"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "personal-2", "type": "page", "openerId": "personal-1", "url": "https://bank.example/"}}},
                {"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "sw-1", "type": "service_worker", "openerId": "parent-1", "url": "http://127.0.0.1:8080/sw.js"}}},
                {"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "child-1", "type": "page", "openerId": "parent-1", "url": "about:blank", "browserContextId": "ctx-iso"}}},
                {"method": "Target.targetInfoChanged", "params": {"targetInfo": {"targetId": "child-1", "type": "page", "url": "http://127.0.0.1:8080/oauth"}}},
                {"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "grandchild-1", "type": "page", "openerId": "child-1", "url": "http://127.0.0.1:8080/mfa"}}},
            ])
            res = worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "parent-1", "session": "s-1", "code": "1"})
            self.assertEqual(res["adoptedTabs"], [
                {"target": "child-1", "session": "s-2", "opener": "parent-1", "url": "http://127.0.0.1:8080/oauth", "browserContextId": "ctx-iso"},
                {"target": "grandchild-1", "session": "s-3", "opener": "child-1", "url": "http://127.0.0.1:8080/mfa", "browserContextId": "ctx-iso"},
            ])
            attached_targets = [p["targetId"] for m, _, p in calls if m == "Target.attachToTarget"]
            self.assertEqual(attached_targets, ["parent-1", "child-1", "grandchild-1"])
            self.assertIn(("Emulation.setFocusEmulationEnabled", "s-2", {"enabled": True}), calls)
            self.assertIn(("Emulation.setFocusEmulationEnabled", "s-3", {"enabled": True}), calls)
            child_tab = worker.held("child-1")
            self.assertIsNotNone(child_tab)
            self.assertEqual(child_tab.browser_context_id, "ctx-iso")
            self.assertTrue(child_tab.captures_downloads)
            self.assertIsNone(worker.held("personal-1"))
            self.assertIsNone(worker.held("personal-2"))
            self.assertIsNone(worker.held("sw-1"))

            queued_events.append({"method": "Target.targetDestroyed", "params": {"targetId": "grandchild-1"}})
            queued_events.append({"method": "Target.targetDestroyed", "params": {"targetId": "personal-1"}})
            res2 = worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "parent-1", "session": "s-1", "code": "2"})
            self.assertEqual(res2["destroyedTabs"], ["grandchild-1"])
            self.assertNotIn("adoptedTabs", res2)
            self.assertIsNone(worker.held("grandchild-1"))

            # An intermediate popup that closes before it is reported leaves its own popup under the surviving opener.
            for target, opener in (("middle-1", "parent-1"), ("last-1", "middle-1")):
                queued_events.append({"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": target, "type": "page", "openerId": opener}}})
            queued_events.append({"method": "Target.targetDestroyed", "params": {"targetId": "middle-1"}})
            res3 = worker.dispatch({"action": "sync", "endpoint": ENDPOINT})
            self.assertEqual([(tab["target"], tab["opener"]) for tab in res3["adoptedTabs"]], [("last-1", "parent-1")])

    def test_child_tab_inherits_remote_host_without_enabling_downloads_and_default_context_ignores_cdp_context_id(self):
        queued_events = []
        attach_seq = [0]

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Target.createTarget":
                return {"targetId": "remote-parent"}
            if method == "Target.attachToTarget":
                attach_seq[0] += 1
                return {"sessionId": f"rs-{attach_seq[0]}"}
            if method == "Runtime.evaluate":
                return {"result": {"value": "/home/user/Profile 1"}}
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "https://app.example/"}}
            return {}

        def send(request, response_timeout=5.0):
            if request == {"meta": "drain_events"}:
                batch = list(queued_events)
                queued_events.clear()
                return {"events": batch}
            return {}

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}), \
                patch("browser_harness.helpers.cdp", cdp), patch("browser_harness.helpers._send", send):
            worker = bridge.Worker(ENDPOINT)
            worker.dispatch({"action": "open", "endpoint": ENDPOINT, "host": "desk"})
            queued_events.append({
                "method": "Target.targetCreated",
                "params": {"targetInfo": {"targetId": "remote-child", "type": "page", "openerId": "remote-parent", "url": "https://app.example/pop", "browserContextId": "DEFAULT-CDP-CTX"}},
            })
            res = worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "remote-parent", "session": "rs-1", "host": "desk", "code": "1"})
            self.assertEqual(res["adoptedTabs"], [
                {"target": "remote-child", "session": "rs-2", "opener": "remote-parent", "url": "https://app.example/pop", "host": "desk"},
            ])
            child = worker.held("remote-child")
            self.assertIsNotNone(child)
            self.assertEqual(child.host, "desk")
            self.assertTrue(child.away)
            self.assertIsNone(child.browser_context_id)
            self.assertFalse(child.captures_downloads)

    def test_child_tab_cap_enforced_at_16_and_missing_target_race_is_caught_cleanly(self):
        queued_events = []
        attach_seq = [0]
        calls = []

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            calls.append((method, session_id, params))
            if method == "Target.createTarget":
                return {"targetId": "root-1"}
            if method == "Target.attachToTarget":
                if params.get("targetId") == "vanished-child":
                    raise RuntimeError("{'code': -32602, 'message': 'No target with given id found'}")
                attach_seq[0] += 1
                return {"sessionId": f"cap-{attach_seq[0]}"}
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/p"}}
            return {}

        def send(request, response_timeout=5.0):
            if request == {"meta": "drain_events"}:
                batch = list(queued_events)
                queued_events.clear()
                return {"events": batch}
            return {}

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}), \
                patch("browser_harness.helpers.cdp", cdp), patch("browser_harness.helpers._send", send):
            worker = bridge.Worker(ENDPOINT)
            worker.dispatch({"action": "open", "endpoint": ENDPOINT})

            queued_events.append({
                "method": "Target.targetCreated",
                "params": {"targetInfo": {"targetId": "vanished-child", "type": "page", "openerId": "root-1", "url": "about:blank"}},
            })
            raced = worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "root-1", "session": "cap-1", "code": "1"})
            self.assertEqual(raced["status"], "ok")
            self.assertNotIn("adoptedTabs", raced)
            self.assertIsNone(worker.held("vanished-child"))

            for idx in range(1, 17):
                queued_events.append({
                    "method": "Target.targetCreated",
                    "params": {"targetInfo": {"targetId": f"child-{idx}", "type": "page", "openerId": "root-1", "url": f"http://127.0.0.1:8080/{idx}"}},
                })
            capped = worker.dispatch({"action": "exec", "endpoint": ENDPOINT, "target": "root-1", "session": "cap-1", "code": "2"})
            self.assertEqual(len(capped["adoptedTabs"]), 15)
            self.assertEqual(len(capped["warnings"]), 1)
            self.assertIn("child-16", capped["warnings"][0])
            self.assertIn("16 owned tabs limit reached", capped["warnings"][0])
            self.assertIsNone(worker.held("child-16"))
            self.assertNotIn(("Target.attachToTarget", None, {"targetId": "child-16", "flatten": True}), calls)

    def test_slow_popup_attach_runs_on_pool_without_stalling_sibling_tab_and_preserves_metadata(self):
        baseline = threading.active_count()
        events_lock = threading.Lock()
        queued_events = []
        calls = []
        attach_seq = [0]
        child_attach_entered = threading.Event()
        middle_attach_entered = threading.Event()
        release_attaches = threading.Event()
        dialog_handled = threading.Event()

        def cdp(method, session_id=None, _response_timeout=5.0, **params):
            calls.append((method, session_id, params))
            if method == "Target.createBrowserContext":
                return {"browserContextId": "ctx-iso"}
            if method == "Target.getBrowserContexts":
                return {"browserContextIds": ["ctx-iso"]}
            if method == "Target.createTarget":
                tid = "parent-1" if not any(m == "Target.createTarget" for m, _, _ in calls[:-1]) else "sibling-2"
                return {"targetId": tid}
            if method == "Target.attachToTarget":
                tid = params.get("targetId")
                if tid == "child-1":
                    child_attach_entered.set()
                    release_attaches.wait(timeout=5.0)
                elif tid == "middle-1":
                    middle_attach_entered.set()
                    release_attaches.wait(timeout=5.0)
                attach_seq[0] += 1
                return {"sessionId": f"s-{attach_seq[0]}"}
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/p"}}
            if method == "Target.getTargets":
                return {"targetInfos": [{"type": "page", "targetId": "parent-1", "browserContextId": "ctx-iso"}]}
            if method == "Page.handleJavaScriptDialog" and session_id == "s-2":
                dialog_handled.set()
            return {}

        def send(request, response_timeout=5.0):
            if request == {"meta": "drain_events"}:
                with events_lock:
                    batch = list(queued_events)
                    queued_events.clear()
                return {"events": batch}
            return {}

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}), \
                patch("browser_harness.helpers.cdp", cdp), patch("browser_harness.helpers._send", send), \
                patch.object(bridge, "verify_endpoint", side_effect=RuntimeError("no ws")):
            worker = bridge.Worker(ENDPOINT, start_router=True)
            try:
                opened1 = worker.dispatch({"action": "open", "endpoint": ENDPOINT, "isolatedContext": "oauth"})
                opened2 = worker.dispatch({"action": "open", "endpoint": ENDPOINT})
                self.assertEqual(opened1["target"], "parent-1")
                self.assertEqual(opened2["target"], "sibling-2")
                self.assertEqual(opened2["session"], "s-2")

                with events_lock:
                    queued_events.extend([
                        {
                            "method": "Target.targetCreated",
                            "params": {
                                "targetInfo": {
                                    "targetId": "child-1",
                                    "type": "page",
                                    "openerId": "parent-1",
                                    "url": "about:blank",
                                    "browserContextId": "ctx-iso",
                                }
                            },
                        },
                        {
                            "method": "Target.targetCreated",
                            "params": {
                                "targetInfo": {
                                    "targetId": "middle-1",
                                    "type": "page",
                                    "openerId": "parent-1",
                                    "url": "about:blank",
                                    "browserContextId": "ctx-iso",
                                }
                            },
                        },
                    ])

                self.assertTrue(child_attach_entered.wait(timeout=1.0), "child-1 attach should start on attach pool")
                self.assertTrue(middle_attach_entered.wait(timeout=1.0), "middle-1 attach should start on attach pool")

                # While both popups remain blocked in Worker.attach:
                # 1. sibling-2 gets a JS dialog and runs foreground router.pump()
                # 2. child-1 receives Target.targetInfoChanged URL update and opens grandchild-1
                # 3. middle-1 opens last-1 and is destroyed before finishing attach
                with events_lock:
                    queued_events.extend([
                        {
                            "method": "Page.javascriptDialogOpening",
                            "session_id": "s-2",
                            "params": {"type": "confirm", "message": "proceed?", "defaultPrompt": ""},
                        },
                        {
                            "method": "Target.targetInfoChanged",
                            "params": {"targetInfo": {"targetId": "child-1", "type": "page", "url": "http://127.0.0.1:8080/oauth"}},
                        },
                        {
                            "method": "Target.targetCreated",
                            "params": {"targetInfo": {"targetId": "grandchild-1", "type": "page", "openerId": "child-1", "url": "http://127.0.0.1:8080/mfa"}},
                        },
                        {
                            "method": "Target.targetCreated",
                            "params": {"targetInfo": {"targetId": "last-1", "type": "page", "openerId": "middle-1", "url": "http://127.0.0.1:8080/final"}},
                        },
                        {
                            "method": "Target.targetDestroyed",
                            "params": {"targetId": "middle-1"},
                        },
                    ])

                t0 = time.monotonic()
                worker.router.pump()
                pump_elapsed = time.monotonic() - t0
                self.assertLess(pump_elapsed, 0.5, "foreground router.pump() must not wait on blocked popup attaches")
                self.assertTrue(dialog_handled.wait(timeout=0.5), "sibling tab dialog must be dismissed while popup attach is blocked")

                release_attaches.set()
                synced = worker.dispatch({"action": "sync", "endpoint": ENDPOINT})
                adopted_by_target = {item["target"]: item for item in synced.get("adoptedTabs", [])}
                self.assertEqual(set(adopted_by_target.keys()), {"child-1", "grandchild-1", "last-1"})
                self.assertEqual(adopted_by_target["child-1"]["opener"], "parent-1")
                self.assertEqual(adopted_by_target["child-1"]["url"], "http://127.0.0.1:8080/oauth")
                self.assertEqual(adopted_by_target["child-1"]["browserContextId"], "ctx-iso")
                self.assertEqual(adopted_by_target["grandchild-1"]["opener"], "child-1")
                self.assertEqual(adopted_by_target["grandchild-1"]["url"], "http://127.0.0.1:8080/mfa")
                self.assertEqual(adopted_by_target["grandchild-1"]["browserContextId"], "ctx-iso")
                self.assertEqual(adopted_by_target["last-1"]["opener"], "parent-1")
                self.assertEqual(adopted_by_target["last-1"]["url"], "http://127.0.0.1:8080/final")
                self.assertNotIn("destroyedTabs", synced)
                self.assertIsNone(worker.held("middle-1"))
                self.assertIsNotNone(worker.held("grandchild-1"))
                self.assertTrue(worker.held("grandchild-1").captures_downloads)
            finally:
                release_attaches.set()
                worker.close_all(budget=1.0)

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and threading.active_count() != baseline:
            time.sleep(0.01)
        self.assertEqual(threading.active_count(), baseline)


if __name__ == "__main__":
    unittest.main()
