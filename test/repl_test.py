"""The REPL cell runtime: persistent namespace per tab, a guarded cdp(), refusal before running, error vs uncertain,
dialog policy and event routing. No browser: browser_harness.helpers is replaced by a recording double."""
import gc
import importlib.util
import sys
import threading
import time
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

PYTHON = Path(__file__).resolve().parents[1] / "python"
sys.path.insert(0, str(PYTHON))
spec = importlib.util.spec_from_file_location("repl", PYTHON / "repl.py")
repl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repl)

ENDPOINT = "http://127.0.0.1:9333"


class FakeAx:
    """Stands in for the vendored AxHelpers: records what the cell helpers ask of it."""

    def __init__(self, cdp, log=print, on_event=None):
        self.cdp, self.log, self.acted, self.calls = cdp, log, False, []

    def state(self, max=3000):
        self.acted = False
        self.log(f"[1] button \"Save\" (max {max})")
        return repl.ax.Printed("state")

    def click(self, id):
        self.acted = True
        self.calls.append(("click", id))
        self.log(f"[ok] click [{id}] -> no change")
        return repl.ax.Printed("click")

    def type(self, id, text, enter=False):
        self.acted = True
        self.calls.append(("type", id, text, enter))
        return repl.ax.Printed("type")

    def settle(self, cap_ms=800, quiet_ms=80, since=0):
        return {"why": "quiet"}


class Harness:
    """A recording double of browser_harness.helpers.cdp/_send, installed for the duration of a test."""

    def __init__(self, test):
        self.calls, self.events, self.fail, self.stalls, self.timeouts = [], [], {}, {}, {}
        self.answers = {"Target.getTargetInfo": {"targetInfo": {"url": "http://127.0.0.1:8080/page"}}}
        from browser_harness import helpers
        self.helpers = helpers
        for p in (patch.object(helpers, "cdp", self.cdp), patch.object(helpers, "_send", self.send)):
            p.start()
            test.addCleanup(p.stop)

    def cdp(self, method, session_id=None, _response_timeout=5.0, **params):
        self.calls.append((method, session_id, params))
        self.timeouts.setdefault(method, []).append(_response_timeout)
        if self.stalls.get(method):
            self.stalls[method] -= 1
            raise TimeoutError(f"{method} timed out after {_response_timeout:g}s waiting for the daemon")
        if method in self.fail:
            raise RuntimeError(self.fail[method])
        return self.answers.get(method, {})

    def send(self, request, response_timeout=5.0):
        if request == {"meta": "drain_events"}:
            events, self.events = self.events, []
            return {"events": events}
        return {}

    def methods(self):
        return [call[0] for call in self.calls]


def make_tab(test, **kwargs):
    harness = Harness(test)
    router = repl.Router(min_interval=0)
    tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session", ax_factory=FakeAx, **kwargs)
    return harness, router, tab


class Guard(unittest.TestCase):
    def test_refuses_what_would_leave_the_owned_tab_before_running_anything(self):
        for code in ["import browser_harness", "from browser_harness import helpers", "import websockets", "import cdp_use.client",
                     "import socket", "import subprocess", "from subprocess import run", "import ctypes", "from os import system",
                     "_send({'meta': 'x'})", "import os\nos.system('calc')", "__import__('socket')", "import importlib"]:
            with self.subTest(code=code), self.assertRaises(repl.Refused):
                repl.check_code(code)

    def test_ordinary_cells_pass(self):
        for code in ["import json, re, time", "x = 1\nx + 1", "from urllib.parse import quote", "import os\nos.environ.get('A')"]:
            repl.check_code(code)

    def test_a_refused_cell_is_an_error_with_no_effect_and_nothing_sent(self):
        harness, _, tab = make_tab(self)
        result = tab.run("import subprocess\nclick(3)")
        self.assertEqual(result["status"], "error")
        self.assertIn("subprocess", result["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set(), "only the tab's url is read")


class GuardedCdp(unittest.TestCase):
    def test_cdp_always_uses_the_owned_session_even_when_the_cell_names_another(self):
        harness, _, tab = make_tab(self)
        result = tab.run("cdp('Runtime.evaluate', session_id='someone-elses', expression='1')")
        self.assertEqual(result["status"], "ok")
        call = [c for c in harness.calls if c[0] == "Runtime.evaluate"][0]
        self.assertEqual(call[1], "owned-session")
        self.assertNotIn("session_id", call[2])

    def test_target_and_browser_domains_are_refused_except_the_own_target_info(self):
        harness, _, tab = make_tab(self)
        for method in ["Target.createTarget", "Target.closeTarget", "Target.attachToTarget", "Target.getTargets", "Browser.close", "Browser.getVersion"]:
            with self.subTest(method=method):
                result = tab.run(f"cdp({method!r})")
                self.assertEqual(result["status"], "error")
                self.assertIn("refused", result["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())
        ok = tab.run("cdp('Target.getTargetInfo', targetId='another-tab')")
        self.assertEqual(ok["status"], "ok")
        info = [c for c in harness.calls if c[0] == "Target.getTargetInfo"][0]
        self.assertEqual(info[2], {"targetId": "owned-target"}, "the target is forced to the owned one")

    def test_the_tab_url_is_reported_after_every_cell(self):
        _, _, tab = make_tab(self)
        self.assertEqual(tab.run("1")["url"], "http://127.0.0.1:8080/page")


class Cells(unittest.TestCase):
    def test_variables_persist_between_cells_of_one_tab_but_not_between_tabs(self):
        _, router, tab = make_tab(self)
        other = repl.Tab(router, ENDPOINT, "other-target", "other-session", ax_factory=FakeAx)
        tab.run("counter = 41")
        self.assertEqual(tab.run("counter + 1")["output"].strip(), "42")
        self.assertEqual(other.run("counter")["status"], "error")

    def test_the_last_expression_is_echoed_and_prints_are_captured(self):
        _, _, tab = make_tab(self)
        self.assertEqual(tab.run("print('a')\n'b'")["output"], "a\n'b'\n")
        self.assertEqual(tab.run("None")["output"], "")

    def test_an_exception_before_any_effect_is_an_error(self):
        _, _, tab = make_tab(self)
        result = tab.run("print('before')\n1/0")
        self.assertEqual(result["status"], "error")
        self.assertIn("ZeroDivisionError", result["error"])
        self.assertEqual(result["output"], "before\n")

    def test_an_exception_after_an_effect_is_outcome_uncertain_with_the_action_lines_kept(self):
        _, _, tab = make_tab(self)
        result = tab.run("click(7)\nraise RuntimeError('boom')")
        self.assertEqual(result["status"], "outcome_uncertain")
        self.assertIn("[ok] click [7]", result["output"])
        self.assertIn("boom", result["error"])

    def test_a_raw_effectful_cdp_call_counts_as_an_effect_but_a_read_does_not(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {}
        self.assertEqual(tab.run("cdp('Page.getLayoutMetrics')\n1/0")["status"], "error")
        self.assertEqual(tab.run("cdp('Input.dispatchMouseEvent', type='mousePressed', x=1, y=1)\n1/0")["status"], "outcome_uncertain")

    def test_a_cell_that_acted_ends_with_the_state_and_one_that_only_read_does_not(self):
        _, _, tab = make_tab(self)
        acted = tab.run("click(3)")
        self.assertIn('[1] button "Save"', acted["output"])
        self.assertEqual(acted["output"].count("[ok] click [3]"), 1)
        self.assertNotIn('"Save"', tab.run("1 + 1")["output"])

    def test_state_after_a_failed_acting_cell_is_still_printed(self):
        _, _, tab = make_tab(self)
        result = tab.run("click(3)\nraise ValueError('x')")
        self.assertIn('[1] button "Save"', result["output"])

    def test_the_state_helper_passes_max_and_is_not_an_effect(self):
        _, _, tab = make_tab(self)
        result = tab.run("state(max=500)\n1/0")
        self.assertEqual(result["status"], "error")
        self.assertIn("max 500", result["output"])

    def test_system_exit_does_not_end_the_repl(self):
        _, _, tab = make_tab(self)
        self.assertEqual(tab.run("raise SystemExit(1)")["status"], "error")
        self.assertEqual(tab.run("2 + 2")["output"].strip(), "4")

    def test_goto_refuses_non_http_urls_before_any_cdp_call(self):
        harness, _, tab = make_tab(self)
        for url in ["file:///etc/passwd", "javascript:alert(1)", "https://user:pw@example.com/"]:
            with self.subTest(url=url):
                self.assertEqual(tab.run(f"goto({url!r})")["status"], "error")
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_upload_needs_existing_files(self):
        _, _, tab = make_tab(self)
        self.assertEqual(tab.run("upload(4, '/definitely/not/here.txt')")["status"], "error")


class Dialogs(unittest.TestCase):
    def dialog(self, kind, message="sure?"):
        return {"method": "Page.javascriptDialogOpening", "session_id": "owned-session", "params": {"type": kind, "message": message, "defaultPrompt": "d"}}

    def handled(self, harness):
        return [c for c in harness.calls if c[0] == "Page.handleJavaScriptDialog"]

    def test_alert_and_beforeunload_are_accepted_confirm_and_prompt_are_dismissed_and_reported(self):
        harness, router, tab = make_tab(self)
        harness.events = [self.dialog("alert", "hi"), self.dialog("beforeunload"), self.dialog("confirm"), self.dialog("prompt")]
        router.pump()
        self.assertEqual([c[2]["accept"] for c in self.handled(harness)], [True, True, False, False])
        self.assertTrue(all(c[1] == "owned-session" for c in self.handled(harness)))
        report = tab.run("1")["output"]
        self.assertIn("[dialog confirm] \"sure?\" (dismissed)", report)
        self.assertIn("[dialog alert] \"hi\" (accepted)", report)
        self.assertNotIn("(dismissed)", tab.run("1")["output"], "a report is delivered once")

    def test_dialog_accept_true_makes_confirm_and_prompt_accepted(self):
        harness, router, tab = make_tab(self)
        tab.run("dialog(accept=True)")
        harness.events = [self.dialog("confirm")]
        router.pump()
        self.assertTrue(self.handled(harness)[-1][2]["accept"])
        self.assertIn("(accepted)", tab.run("1")["output"])

    def test_a_dialog_of_another_session_is_not_handled_by_this_tab(self):
        harness, router, tab = make_tab(self)
        event = self.dialog("confirm")
        event["session_id"] = "not-ours"
        harness.events = [event]
        router.pump()
        self.assertEqual(self.handled(harness), [])


class Network(unittest.TestCase):
    def request(self, session, rid, url, method="GET", kind="Fetch"):
        return {"method": "Network.requestWillBeSent", "session_id": session, "params": {"requestId": rid, "type": kind, "request": {"method": method, "url": url}}}

    def test_events_are_routed_by_session_and_filtered_by_the_network_helper(self):
        harness, router, tab = make_tab(self)
        harness.events = [self.request("owned-session", "r1", "http://x/save", "POST"), self.request("owned-session", "r2", "http://x/list"),
                          self.request("sentinel-session", "r3", "http://x/sentinel"),
                          {"method": "Network.responseReceived", "session_id": "owned-session", "params": {"requestId": "r1", "type": "Fetch", "response": {"url": "http://x/save", "status": 200, "mimeType": "application/json"}}}]
        router.pump()
        got = tab.run("[(r['method'], r['url'], r.get('status')) for r in network(method='post', urlContains='/save', status=200)]")["output"]
        self.assertIn("('POST', 'http://x/save', 200)", got)
        self.assertNotIn("sentinel", tab.run("[r['url'] for r in network()]")["output"])

    def test_network_rejects_unknown_filter_fields(self):
        _, _, tab = make_tab(self)
        self.assertEqual(tab.run("network(bogus=1)")["status"], "error")
        self.assertEqual(tab.run("network(status=99)")["status"], "error")


class Output(unittest.TestCase):
    def test_close_drops_the_namespace_and_stops_serving_events(self):
        harness, router, tab = make_tab(self)
        tab.close()
        self.assertNotIn("owned-session", router.tabs)

    def test_state_and_screenshot_entry_points_do_not_run_cell_code(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 2560, "clientHeight": 1000}, "cssContentSize": {"width": 2560, "height": 4000}}
        harness.answers["Page.captureScreenshot"] = {"data": "AAAA"}
        shot = tab.screenshot(full=False, max_width=1280)
        self.assertEqual(shot["data"], "AAAA")
        capture = [c for c in harness.calls if c[0] == "Page.captureScreenshot"][0]
        self.assertEqual(capture[2]["format"], "jpeg")
        self.assertAlmostEqual(capture[2]["clip"]["scale"], 0.5)
        full = tab.screenshot(full=True, max_width=1280)
        capture = [c for c in harness.calls if c[0] == "Page.captureScreenshot"][-1]
        self.assertTrue(capture[2]["captureBeyondViewport"])
        self.assertEqual(capture[2]["clip"]["height"], 4000)
        self.assertAlmostEqual(capture[2]["clip"]["scale"], 0.32)
        self.assertEqual(full["format"], "jpeg")

    def test_a_capture_that_stalls_on_a_hidden_tab_is_retried_once_after_bringing_the_tab_forward(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}, "cssContentSize": {"width": 800, "height": 600}}
        harness.answers["Page.captureScreenshot"] = {"data": "AAAA"}
        harness.stalls["Page.captureScreenshot"] = 1
        shot = tab.screenshot(full=False, max_width=1280)
        self.assertEqual(shot["data"], "AAAA")
        methods = [m for m in harness.methods() if m in ("Page.captureScreenshot", "Page.bringToFront")]
        self.assertEqual(methods, ["Page.captureScreenshot", "Page.bringToFront", "Page.captureScreenshot"])
        first, second = harness.timeouts["Page.captureScreenshot"]
        self.assertLess(first, 20, "the first attempt fails fast instead of waiting a minute for a frame that never comes")
        self.assertGreater(second, first)

    def test_a_capture_that_answers_never_moves_the_tab_to_the_front(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}, "cssContentSize": {"width": 800, "height": 600}}
        harness.answers["Page.captureScreenshot"] = {"data": "AAAA"}
        tab.screenshot(full=False, max_width=1280)
        self.assertNotIn("Page.bringToFront", harness.methods())

    def test_a_capture_that_stalls_again_after_the_retry_is_reported_not_retried_forever(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}, "cssContentSize": {"width": 800, "height": 600}}
        harness.stalls["Page.captureScreenshot"] = 5
        with self.assertRaises(TimeoutError):
            tab.screenshot(full=False, max_width=1280)
        self.assertEqual(harness.methods().count("Page.captureScreenshot"), 2)


class WebMCP(unittest.TestCase):
    def test_webmcp_tools_is_read_only_and_returns_empty_list_when_none(self):
        harness, _, tab = make_tab(self)
        harness.answers["Runtime.evaluate"] = {"result": {"value": []}}
        result = tab.run("tools = webmcp_tools()\nassert tools == []\n1/0")
        self.assertEqual(result["status"], "error", "webmcp_tools is a read, not an effect")

    def test_webmcp_tools_lists_exposed_tools(self):
        harness, _, tab = make_tab(self)
        tools = [{"name": "add_mugs", "description": "Add mugs", "inputSchema": {"type": "object"}}]
        harness.answers["Runtime.evaluate"] = {"result": {"value": tools}}
        result = tab.run("webmcp_tools()")
        self.assertEqual(result["status"], "ok")
        self.assertIn("add_mugs", result["output"])

    def test_webmcp_call_returns_result_and_errors_cleanly_on_unknown_or_tool_error(self):
        harness, _, tab = make_tab(self)
        harness.answers["Runtime.evaluate"] = {"result": {"value": {"ok": True, "value": {"count": 2}}}}
        ok = tab.run("webmcp_call('add_mugs', {'count': 2})")
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["output"].strip(), "{'count': 2}")

        harness.answers["Runtime.evaluate"] = {"result": {"value": {"ok": False, "kind": "unknown", "available": ["add_mugs"]}}}
        missing = tab.run("webmcp_call('missing', {})")
        self.assertEqual(missing["status"], "error", "unknown tool never executed, so no uncertain effect")
        self.assertIn("missing", missing["error"])
        self.assertIn("add_mugs", missing["error"])

        harness.answers["Runtime.evaluate"] = {"result": {"value": {"ok": False, "kind": "tool_error", "error": "out of stock"}}}
        boom = tab.run("webmcp_call('add_mugs', {'count': 99})")
        self.assertEqual(boom["status"], "outcome_uncertain")
        self.assertIn("out of stock", boom["error"])

    def test_webmcp_call_validates_name_and_args_before_dispatch(self):
        harness, _, tab = make_tab(self)
        self.assertEqual(tab.run("webmcp_call('', {})")["status"], "error")
        self.assertEqual(tab.run("webmcp_call('ok', object())")["status"], "error")
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_state_adds_webmcp_line_only_when_tools_exist(self):
        harness, _, tab = make_tab(self)
        harness.answers["Runtime.evaluate"] = {"result": {"value": []}}
        plain = tab.state()
        self.assertEqual(plain["status"], "ok")
        self.assertNotIn("webmcp:", plain["output"])

        harness.answers["Runtime.evaluate"] = {
            "result": {"value": [{"name": "add_to_cart", "description": "", "inputSchema": {}},
                                 {"name": "remove_item", "description": "", "inputSchema": {}}]}
        }
        with_tools = tab.state()
        self.assertEqual(with_tools["status"], "ok")
        self.assertIn("webmcp: add_to_cart, remove_item", with_tools["output"])


class ConsoleAndErrors(unittest.TestCase):
    def console_event(self, session, kind, args, ts=1000.0, stack=None):
        params = {"type": kind, "args": args, "timestamp": ts}
        if stack is not None:
            params["stackTrace"] = stack
        return {"method": "Runtime.consoleAPICalled", "session_id": session, "params": params}

    def exception_event(self, session, desc, url="http://127.0.0.1:8080/app.js", line=11, ts=1001.0, stack=None):
        details = {"text": "Uncaught", "url": url, "lineNumber": line, "exception": {"type": "object", "subtype": "error", "description": desc}}
        if stack is not None:
            details["stackTrace"] = stack
        return {"method": "Runtime.exceptionThrown", "session_id": session, "params": {"timestamp": ts, "exceptionDetails": details}}

    def log_event(self, session, level, text, url="http://127.0.0.1:8080/app.js", line=4, ts=1002.0):
        return {"method": "Log.entryAdded", "session_id": session, "params": {"entry": {"source": "network", "level": level, "text": text, "url": url, "lineNumber": line, "timestamp": ts}}}

    def nav_event(self, session, url="http://127.0.0.1:8080/next", parent_id=None):
        frame = {"id": "f-sub" if parent_id else "f-main", "url": url}
        if parent_id is not None:
            frame["parentId"] = parent_id
        return {"method": "Page.frameNavigated", "session_id": session, "params": {"frame": frame}}

    def test_captures_console_exception_and_browser_log_events_with_session_isolation(self):
        harness, router, tab = make_tab(self)
        stack = {"callFrames": [{"functionName": "submit", "url": "http://127.0.0.1:8080/app.js", "lineNumber": 9, "columnNumber": 3}]}
        harness.events = [
            self.console_event("owned-session", "log", [
                {"type": "string", "value": "clicked"},
                {"type": "number", "unserializableValue": "NaN"},
                {"type": "object", "preview": {"type": "object", "properties": [{"name": "ok", "type": "boolean", "value": "true"}]}},
                {"type": "object", "preview": {"type": "object", "subtype": "array", "properties": [{"name": "0", "type": "number", "value": "1"}, {"name": "1", "type": "number", "value": "2"}]}},
            ], ts=10.0, stack=stack),
            self.console_event("owned-session", "warning", [{"type": "string", "value": "deprecated api"}], ts=11.0),
            self.console_event("owned-session", "error", [{"type": "string", "value": "submit failed"}], ts=12.0, stack=stack),
            self.exception_event("owned-session", "TypeError: x is not a function\n    at submit (http://127.0.0.1:8080/app.js:12:5)", ts=13.0, stack=stack),
            self.log_event("owned-session", "verbose", "debug detail", ts=14.0),
            self.log_event("owned-session", "error", "Failed to load resource: 500", ts=15.0),
            self.console_event("other-session", "error", [{"type": "string", "value": "leaked error"}], ts=16.0),
        ]
        router.pump()

        res = tab.run("all_c = console()\n[(e['level'], e['source'], e['text']) for e in all_c]")
        self.assertEqual(res["status"], "ok")
        self.assertIn("('log', 'console', 'clicked NaN {ok: true} [1, 2]')", res["output"])
        self.assertIn("('warning', 'console', 'deprecated api')", res["output"])
        self.assertIn("('error', 'console', 'submit failed')", res["output"])
        self.assertIn("('error', 'exception', 'TypeError: x is not a function')", res["output"])
        self.assertIn("('debug', 'browser', 'debug detail')", res["output"])
        self.assertIn("('error', 'browser', 'Failed to load resource: 500')", res["output"])
        self.assertNotIn("leaked error", res["output"])

        errs = tab.run("errs = errors()\nassert len(errs) == 3\nassert errs[1]['url'] == 'http://127.0.0.1:8080/app.js'\nassert errs[1]['line'] == 12\nassert 'at submit (http://127.0.0.1:8080/app.js:10:4)' in errs[1]['stack']\n[e['source'] for e in errs]")
        self.assertEqual(errs["status"], "ok")
        self.assertEqual(errs["output"].strip(), "['console', 'exception', 'browser']")

        filtered = tab.run("console(level='warning', textContains='deprecated')")
        self.assertEqual(filtered["status"], "ok")
        self.assertIn("deprecated api", filtered["output"])

        readonly = tab.run("console()\nerrors()\n1/0")
        self.assertEqual(readonly["status"], "error", "console() and errors() are reads, not effects")

    def test_navigation_scoping_defaults_to_current_page_and_all_returns_history(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            self.console_event("owned-session", "log", [{"type": "string", "value": "page1 log"}]),
            self.exception_event("owned-session", "Error: page1 boom"),
            self.nav_event("owned-session", url="http://127.0.0.1:8080/iframe", parent_id="f-main"),
            self.console_event("owned-session", "log", [{"type": "string", "value": "still page1"}]),
            self.nav_event("owned-session", url="http://127.0.0.1:8080/page2"),
            self.console_event("owned-session", "log", [{"type": "string", "value": "page2 log"}]),
            self.console_event("owned-session", "error", [{"type": "string", "value": "page2 err"}]),
        ]
        router.pump()

        current = tab.run("[e['text'] for e in console()]")
        self.assertEqual(current["output"].strip(), "['page2 log', 'page2 err']")
        history = tab.run("[e['text'] for e in console(all=True)]")
        self.assertIn("page1 log", history["output"])
        self.assertIn("still page1", history["output"])
        self.assertIn("page2 log", history["output"])

        cur_errs = tab.run("[e['text'] for e in errors()]")
        self.assertEqual(cur_errs["output"].strip(), "['page2 err']")
        all_errs = tab.run("[e['text'] for e in errors(all=True)]")
        self.assertEqual(all_errs["output"].strip(), "['Error: page1 boom', 'page2 err']")

    def test_ring_buffer_bounds_and_text_clipping(self):
        harness, router, tab = make_tab(self)
        long_msg = "x" * 6000
        long_stack = {"callFrames": [{"functionName": "fn" * 200, "url": "http://127.0.0.1:8080/a.js", "lineNumber": i, "columnNumber": 0} for i in range(30)]}
        harness.events = [self.exception_event("owned-session", long_msg, stack=long_stack)]
        harness.events.extend(self.console_event("owned-session", "log", [{"type": "string", "value": f"msg-{i}"}]) for i in range(300))
        router.pump()

        res = tab.run("c = console(all=True)\ne = errors(all=True)\n(len(c), c[0]['text'], c[-1]['text'], len(e), len(e[0]['text']), len(e[0]['stack']))")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["output"].strip(), "(256, 'msg-44', 'msg-299', 1, 4096, 4096)")

        harness.events = [self.console_event("owned-session", "error", [{"type": "string", "value": f"err-{i}"}]) for i in range(300)]
        router.pump()
        evicted = tab.run("e = errors(all=True)\n(len(e), e[0]['text'], e[-1]['text'])")
        self.assertEqual(evicted["output"].strip(), "(256, 'err-44', 'err-299')")

    def test_clear_and_close_reset_buffers(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            self.console_event("owned-session", "log", [{"type": "string", "value": "keep me"}]),
            self.console_event("owned-session", "error", [{"type": "string", "value": "clear me"}]),
        ]
        router.pump()
        cleared_errs = tab.run("[e['text'] for e in errors(clear=True)]")
        self.assertEqual(cleared_errs["output"].strip(), "['clear me']")
        self.assertEqual(tab.run("errors()")["output"].strip(), "[]")
        self.assertEqual(tab.run("[e['text'] for e in console()]")["output"].strip(), "['keep me']")

        cleared_console = tab.run("[e['text'] for e in console(clear=True)]")
        self.assertEqual(cleared_console["output"].strip(), "['keep me']")
        self.assertEqual(tab.run("console()")["output"].strip(), "[]")

        harness.events = [self.exception_event("owned-session", "Error: before close")]
        router.pump()
        tab.close()
        self.assertEqual(len(tab.console_entries), 0)
        self.assertEqual(len(tab.error_entries), 0)

    def test_filter_validation_rejects_invalid_keys_and_values(self):
        _, _, tab = make_tab(self)
        for expr in [
            "console(bogus=1)",
            "console(level='fatal')",
            "console(level=123)",
            "console(textContains='')",
            "console(textContains='a' * 513)",
            "console(all=1)",
            "console(clear='yes')",
            "errors(bogus=1)",
            "errors(level='error')",
            "errors(textContains='')",
            "errors(all=1)",
            "errors(clear=0)",
        ]:
            with self.subTest(expr=expr):
                result = tab.run(expr)
                self.assertEqual(result["status"], "error")
                self.assertIn("ValueError", result["error"])

    def test_state_prints_console_error_count_only_when_current_navigation_has_errors(self):
        harness, router, tab = make_tab(self)
        harness.answers["Runtime.evaluate"] = {"result": {"value": []}}
        plain = tab.state()
        self.assertEqual(plain["status"], "ok")
        self.assertNotIn("console:", plain["output"])

        harness.events = [self.exception_event("owned-session", "ReferenceError: nope")]
        one = tab.state()
        self.assertEqual(one["status"], "ok")
        self.assertIn("console: 1 error", one["output"])

        harness.events = [self.log_event("owned-session", "error", "HTTP 500")]
        two = tab.state()
        self.assertEqual(two["status"], "ok")
        self.assertIn("console: 2 errors", two["output"])

        harness.events = [self.nav_event("owned-session", url="http://127.0.0.1:8080/clean")]
        after_nav = tab.state()
        self.assertEqual(after_nav["status"], "ok")
        self.assertNotIn("console:", after_nav["output"])

    def test_state_places_console_summary_right_below_state_header(self):
        class HeaderAx(FakeAx):
            def state(self, max=3000):
                self.acted = False
                text = '[state] http://127.0.0.1:8080/page\n[1] button "Submit"'
                self.log(text)
                return repl.ax.Printed(text)

        harness = Harness(self)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session", ax_factory=HeaderAx)
        harness.answers["Runtime.evaluate"] = {"result": {"value": [{"name": "submit_form", "description": "", "inputSchema": {}}]}}
        harness.events = [self.console_event("owned-session", "error", [{"type": "string", "value": "bad submit"}])]
        out = tab.state()["output"]
        self.assertEqual(
            out,
            '[state] http://127.0.0.1:8080/page\nwebmcp: submit_form\nconsole: 1 error\n[1] button "Submit"\n',
        )


class AxLifecycle(unittest.TestCase):
    def wait_for_threads(self, expected, timeout=1.0):
        deadline = time.monotonic() + timeout
        while threading.active_count() > expected and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_real_make_ax_cycles_return_threads_to_baseline_and_collect_weakrefs(self):
        Harness(self)
        router = repl.Router(min_interval=0)
        baseline = threading.active_count()
        tab_refs = []
        ax_refs = []

        for i in range(10):
            tab = repl.Tab(router, ENDPOINT, f"target-{i}", f"session-{i}")
            helpers = tab.ax
            self.assertIsInstance(helpers, repl._TabAxHelpers)
            futures = [helpers._pool.submit(lambda n=n: n * 2) for n in range(4)]
            self.assertEqual([f.result(timeout=5) for f in futures], [0, 2, 4, 6])
            tab_refs.append(weakref.ref(tab))
            ax_refs.append(weakref.ref(helpers))
            tab.close()
            del helpers
            del tab

        gc.collect()
        self.wait_for_threads(baseline)
        self.assertEqual(threading.active_count(), baseline)
        self.assertTrue(all(ref() is None for ref in tab_refs), "closed Tab instances should be garbage-collected")
        self.assertTrue(all(ref() is None for ref in ax_refs), "closed AxHelpers instances should be garbage-collected")

    def test_close_is_idempotent_and_safe_when_ax_is_unused(self):
        Harness(self)
        router = repl.Router(min_interval=0)

        unused = repl.Tab(router, ENDPOINT, "unused-target", "unused-session")
        unused.ax_queue.append({"method": "Network.requestWillBeSent", "params": {}})
        unused.close()
        unused.close()
        self.assertIsNone(unused._ax)
        self.assertEqual(len(unused.ax_queue), 0)
        self.assertEqual(unused.namespace, {})
        self.assertNotIn("unused-session", router.tabs)

        used = repl.Tab(router, ENDPOINT, "used-target", "used-session")
        helpers = used.ax
        with patch.object(helpers._pool, "shutdown", wraps=helpers._pool.shutdown) as shutdown:
            used.close()
            used.close()
            helpers.close()
        shutdown.assert_called_once_with(wait=True, cancel_futures=True)
        self.assertIsNone(used._ax)

    def test_close_cleans_up_even_when_stop_interceptor_raises(self):
        Harness(self)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "err-target", "err-session")
        helpers = tab.ax
        self.assertEqual(helpers._pool.submit(lambda: 42).result(timeout=5), 42)
        tab.ax_queue.append({"method": "Network.loadingFinished", "params": {"requestId": "r1"}})

        class BrokenInterceptor:
            def close(self):
                raise RuntimeError("interceptor teardown failed")

        tab.interceptor = BrokenInterceptor()
        with self.assertRaisesRegex(RuntimeError, "interceptor teardown failed"):
            tab.close()

        self.assertNotIn("err-session", router.tabs)
        self.assertIsNone(tab._ax)
        self.assertEqual(len(tab.ax_queue), 0)
        self.assertEqual(tab.namespace, {})
        with self.assertRaises(RuntimeError):
            helpers._pool.submit(lambda: 1)

    def test_close_shuts_down_pool_for_custom_ax_factory_without_close_method(self):
        Harness(self)
        router = repl.Router(min_interval=0)
        pool = ThreadPoolExecutor(2)
        self.addCleanup(pool.shutdown, wait=True, cancel_futures=True)

        class CustomAx:
            def __init__(self, cdp, log=print, on_event=None):
                self._pool = pool

        tab = repl.Tab(router, ENDPOINT, "custom-target", "custom-session", ax_factory=CustomAx)
        _ = tab.ax
        with patch.object(pool, "shutdown", wraps=pool.shutdown) as shutdown:
            tab.close()
        shutdown.assert_called_once_with(wait=True, cancel_futures=True)
        self.assertIsNone(tab._ax)

    def test_routed_network_events_update_ax_state_without_polling_thread(self):
        harness = Harness(self)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "net-target", "net-session")
        self.addCleanup(tab.close)
        helpers = tab.ax

        harness.events = [
            {
                "method": "Network.requestWillBeSent",
                "session_id": "net-session",
                "params": {"requestId": "r1", "type": "Fetch", "request": {"method": "GET", "url": "http://x/api"}},
            },
            {
                "method": "Network.loadingFailed",
                "session_id": "net-session",
                "params": {"requestId": "doc1", "type": "Document", "errorText": "net::ERR_NAME_NOT_RESOLVED"},
            },
            {
                "method": "Page.javascriptDialogOpening",
                "session_id": "net-session",
                "params": {"type": "confirm", "message": "proceed?", "defaultPrompt": ""},
            },
        ]
        router.pump()

        self.assertIn("r1", helpers.inflight.get("net-session", {}))
        self.assertIn("net-session", helpers.last_net)
        self.assertEqual(helpers.nav_errors.get("net-session"), "net::ERR_NAME_NOT_RESOLVED")
        self.assertEqual(helpers.dialogs, [], "Tab keeps dialog policy instead of forwarding dialogs to AxHelpers")

        harness.events = [
            {
                "method": "Network.loadingFinished",
                "session_id": "net-session",
                "params": {"requestId": "r1"},
            }
        ]
        router.pump()
        self.assertNotIn("r1", helpers.inflight.get("net-session", {}))


if __name__ == "__main__":
    unittest.main()
