"""The REPL cell runtime: persistent namespace per tab, a guarded cdp(), refusal before running, error vs uncertain,
dialog policy and event routing. No browser: browser_harness.helpers is replaced by a recording double."""
import contextlib
import gc
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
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
                     "_send({'meta': 'x'})", "import os\nos.system('calc')", "__import__('socket')", "import importlib",
                     "import pty", "import os as o\nref = o.system",
                     "import os\no = os\no.system('id')", "from os import *", "from os import posix_spawnp",
                     "import os\nos.execvpe('sh', ['sh'], {})"]:
            with self.subTest(code=code), self.assertRaises(repl.Refused):
                repl.check_code(code)

    def test_ordinary_cells_pass(self):
        for code in ["import json, re, time", "import contextlib, io, sys\nsys.stdout", "x = 1\nx + 1", "from urllib.parse import quote", "import os\nos.environ.get('A')",
                     "import os as o\no.environ.get('A')", "import os as o\no.path.join('a', 'b')"]:
            repl.check_code(code)

    def test_a_refused_cell_is_an_error_with_no_effect_and_nothing_sent(self):
        harness, _, tab = make_tab(self)
        result = tab.run("import subprocess\nclick(3)")
        self.assertEqual(result["status"], "error")
        self.assertIn("subprocess", result["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set(), "only the tab's url is read")

    def test_helpers_through_sys_modules_and_cross_cell_os_aliases_are_refused(self):
        harness, _, tab = make_tab(self)
        res = tab.run('import sys\nh = sys.modules["browser_harness.helpers"]\nh.cdp("Target.getTargets")\n')
        self.assertEqual(res["status"], "error", "sys itself is ordinary; the browser helper it reaches is guarded")
        self.assertIn("refused", res["error"])
        self.assertEqual(tab.run("import os as o\no.environ.get('PATH')")["status"], "ok")
        alias_res = tab.run("o.system('id')")
        self.assertEqual(alias_res["status"], "error")
        self.assertIn("refused", alias_res["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_direct_helpers_handle_is_guarded_against_cell_calls(self):
        harness, _, tab = make_tab(self)
        self.assertFalse(hasattr(tab.namespace["cdp"], "__self__"))
        tab.namespace["leaked"] = harness.helpers
        res_cdp = tab.run('leaked.cdp("Target.getTargets")')
        self.assertEqual(res_cdp["status"], "error")
        self.assertIn("refused", res_cdp["error"])
        res_send = tab.run('getattr(leaked, "_" + "send")({"meta": "drain_events"})')
        self.assertEqual(res_send["status"], "error")
        self.assertIn("refused", res_send["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())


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

    def test_profile_wide_cookie_reads_are_refused(self):
        harness, _, tab = make_tab(self)
        for method in ["Storage.getCookies", "Network.getAllCookies"]:
            with self.subTest(method=method):
                result = tab.run(f"cdp({method!r})")
                self.assertEqual(result["status"], "error")
                self.assertIn("refused", result["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_raw_page_navigate_enforces_page_url_limits(self):
        harness, _, tab = make_tab(self)
        for cell in [
            'cdp("Page.navigate", url="file:///tmp/canary.txt")',
            'cdp("Page.navigate", url="javascript:alert(1)")',
            'cdp("Page.navigate", url="https://user:pw@example.com/")',
            'cdp("Page.navigate")',
        ]:
            with self.subTest(cell=cell):
                result = tab.run(cell)
                self.assertEqual(result["status"], "error")
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())
        ok = tab.run('cdp("Page.navigate", url="https://example.com/")')
        self.assertEqual(ok["status"], "ok")
        self.assertIn("Page.navigate", harness.methods())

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

    def test_back_and_forward_traverse_history_and_settle(self):
        harness, _, tab = make_tab(self)
        settles = []
        tab.ax.settle = lambda cap_ms=800, quiet_ms=80, since=0: settles.append((cap_ms, since)) or {"why": "quiet"}
        harness.answers["Page.getNavigationHistory"] = {
            "currentIndex": 1,
            "entries": [
                {"id": 10, "url": "https://example.com/one"},
                {"id": 20, "url": "https://example.com/two"},
                {"id": 30, "url": "https://example.com/three"},
            ],
        }
        back_res = tab.run("res = back(settle_ms=1200)\nassert str(res) == 'https://example.com/one'")
        self.assertEqual(back_res["status"], "ok", back_res.get("error"))
        self.assertIn("[ok] back https://example.com/one", back_res["output"])
        self.assertIn('[1] button "Save"', back_res["output"])
        nav_calls = [p for m, _, p in harness.calls if m == "Page.navigateToHistoryEntry"]
        self.assertEqual(nav_calls, [{"entryId": 10}])
        self.assertEqual(settles[-1][0], 1200)

        fwd_res = tab.run("res = forward(settle_ms=900)\nassert str(res) == 'https://example.com/three'")
        self.assertEqual(fwd_res["status"], "ok", fwd_res.get("error"))
        self.assertIn("[ok] forward https://example.com/three", fwd_res["output"])
        self.assertIn('[1] button "Save"', fwd_res["output"])
        nav_calls = [p for m, _, p in harness.calls if m == "Page.navigateToHistoryEntry"]
        self.assertEqual(nav_calls, [{"entryId": 10}, {"entryId": 30}])
        self.assertEqual(settles[-1][0], 900)

    def test_back_and_forward_errors_at_bounds_and_empty_history_leave_effect_false(self):
        cases = [
            ("back()", {"currentIndex": 0, "entries": [{"id": 1, "url": "https://example.com/"}]}),
            ("forward()", {"currentIndex": 0, "entries": [{"id": 1, "url": "https://example.com/"}]}),
            ("back()", {"currentIndex": -1, "entries": []}),
            ("forward()", {"currentIndex": -1, "entries": []}),
            ("back()", {"currentIndex": 0, "entries": []}),
            ("forward()", {"currentIndex": 1, "entries": [{"id": 1, "url": "https://example.com/a"}, {"id": 2, "url": "https://example.com/b"}]}),
        ]
        for code, history in cases:
            with self.subTest(code=code, history=history):
                harness, _, tab = make_tab(self)
                harness.answers["Page.getNavigationHistory"] = history
                res = tab.run(code)
                self.assertEqual(res["status"], "error")
                self.assertFalse(tab.effect)
                self.assertNotIn("Page.navigateToHistoryEntry", harness.methods())
                self.assertIn("Page.getNavigationHistory", harness.methods())

    def test_reload_default_and_ignore_cache_true_and_invalid_arg(self):
        harness, _, tab = make_tab(self)
        settles = []
        tab.ax.settle = lambda cap_ms=800, quiet_ms=80, since=0: settles.append((cap_ms, since)) or {"why": "quiet"}

        default_res = tab.run("r = reload()\nassert str(r) == 'reload'")
        self.assertEqual(default_res["status"], "ok", default_res.get("error"))
        self.assertIn("[ok] reload\n", default_res["output"])
        self.assertIn('[1] button "Save"', default_res["output"])

        hard_res = tab.run("r = reload(ignore_cache=True, settle_ms=1500)\nassert str(r) == 'reload'")
        self.assertEqual(hard_res["status"], "ok", hard_res.get("error"))
        self.assertIn("[ok] reload (ignore_cache=True)", hard_res["output"])
        self.assertIn('[1] button "Save"', hard_res["output"])

        reload_calls = [p for m, _, p in harness.calls if m == "Page.reload"]
        self.assertEqual(reload_calls, [{"ignoreCache": False}, {"ignoreCache": True}])
        self.assertEqual(settles[-1][0], 1500)

        for bad in ["1", "0", "'true'", "None"]:
            with self.subTest(bad=bad):
                bad_harness, _, bad_tab = make_tab(self)
                res = bad_tab.run(f"reload(ignore_cache={bad})")
                self.assertEqual(res["status"], "error")
                self.assertIn("ValueError", res["error"])
                self.assertFalse(bad_tab.effect)
                self.assertEqual(set(bad_harness.methods()) - {"Target.getTargetInfo"}, set())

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
    def request(self, session, rid, url, method="GET", kind="Fetch", headers=None):
        req = {"method": method, "url": url}
        if headers is not None:
            req["headers"] = headers
        return {"method": "Network.requestWillBeSent", "session_id": session, "params": {"requestId": rid, "type": kind, "request": req}}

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

    def test_header_capture_extrainfo_merging_and_network_summary_compactness(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            {"method": "Network.requestWillBeSentExtraInfo", "session_id": "owned-session",
             "params": {"requestId": "r1", "headers": {"cookie": "sid=secret", "X-Early": "1"}}},
            self.request("owned-session", "r1", "http://x/api", "POST",
                         headers={"Accept": "application/json", "Authorization": "Bearer tok", "X-Api-Key": "k123"}),
            {"method": "Network.requestWillBeSentExtraInfo", "session_id": "owned-session",
             "params": {"requestId": "r1", "headers": {"accept": "application/vnd+json", "Proxy-Authorization": "Basic abc"}}},
            {"method": "Network.responseReceived", "session_id": "owned-session",
             "params": {"requestId": "r1", "type": "Fetch",
                        "response": {"url": "http://x/api", "status": 201, "mimeType": "application/json",
                                     "headers": {"Cache-Control": "no-store", "Content-Type": "application/json"}}}},
            {"method": "Network.responseReceivedExtraInfo", "session_id": "owned-session",
             "params": {"requestId": "r1", "headers": {"set-cookie": "a=1; HttpOnly", "content-type": "application/json; charset=utf-8"}}},
        ]
        router.pump()

        summary_res = tab.run("items = network(urlContains='/api')\nassert len(items) == 1\nassert 'requestHeaders' not in items[0] and 'responseHeaders' not in items[0]\nitems[0]['status'] = 999\nassert network(status=201)[0]['status'] == 201")
        self.assertEqual(summary_res["status"], "ok", summary_res.get("error"))

        redacted = tab.run(
            "d = network_detail('r1')\n"
            "assert d['status'] == 201\n"
            "assert d['requestHeaders']['accept'] == 'application/vnd+json'\n"
            "assert 'Accept' not in d['requestHeaders']\n"
            "assert d['requestHeaders']['X-Early'] == '1'\n"
            "assert d['requestHeaders']['Authorization'] == '[redacted]'\n"
            "assert d['requestHeaders']['cookie'] == '[redacted]'\n"
            "assert d['requestHeaders']['Proxy-Authorization'] == '[redacted]'\n"
            "assert d['requestHeaders']['X-Api-Key'] == '[redacted]'\n"
            "assert d['responseHeaders']['Cache-Control'] == 'no-store'\n"
            "assert d['responseHeaders']['content-type'] == 'application/json; charset=utf-8'\n"
            "assert 'Content-Type' not in d['responseHeaders']\n"
            "assert d['responseHeaders']['set-cookie'] == '[redacted]'\n"
            "assert 'responseBody' not in d"
        )
        self.assertEqual(redacted["status"], "ok", redacted.get("error"))

        raw = tab.run(
            "d = network_detail('r1', redact_sensitive=False)\n"
            "assert d['requestHeaders']['Authorization'] == 'Bearer tok'\n"
            "assert d['requestHeaders']['cookie'] == 'sid=secret'\n"
            "assert d['requestHeaders']['Proxy-Authorization'] == 'Basic abc'\n"
            "assert d['requestHeaders']['X-Api-Key'] == 'k123'\n"
            "assert d['responseHeaders']['set-cookie'] == 'a=1; HttpOnly'"
        )
        self.assertEqual(raw["status"], "ok", raw.get("error"))

    def test_header_capture_caps_count_and_lengths(self):
        entries = {}
        huge_headers = {f"X-Header-{i}": "v" * (repl.NETWORK_HEADER_VALUE_LIMIT + 50) for i in range(repl.NETWORK_HEADER_LIMIT + 20)}
        repl.apply_network_event(entries, {
            "method": "Network.requestWillBeSent",
            "params": {"requestId": "r-cap", "type": "Fetch", "request": {"method": "GET", "url": "http://x/cap", "headers": huge_headers}},
        })
        captured = entries["r-cap"]["requestHeaders"]
        self.assertEqual(len(captured), repl.NETWORK_HEADER_LIMIT)
        self.assertTrue(all(len(v) == repl.NETWORK_HEADER_VALUE_LIMIT for v in captured.values()))

    def test_network_body_is_read_only_truncates_and_preserves_base64(self):
        harness, router, tab = make_tab(self)
        harness.events = [self.request("owned-session", "r1", "http://x/data")]
        router.pump()

        harness.answers["Network.getResponseBody"] = {"body": "0123456789", "base64Encoded": False}
        res = tab.run(
            "b = network_body('r1', max_chars=4)\n"
            "assert b == {'requestId': 'r1', 'body': '0123', 'base64Encoded': False, 'truncated': True, 'totalLength': 10}\n"
            "d = network_detail('r1', include_body=True, max_body=20)\n"
            "assert d['responseBody'] == {'requestId': 'r1', 'body': '0123456789', 'base64Encoded': False, 'truncated': False, 'totalLength': 10}\n"
            "1/0"
        )
        self.assertEqual(res["status"], "error", "network_body and network_detail are read-only and must not set tab.effect")
        body_calls = [c for c in harness.calls if c[0] == "Network.getResponseBody"]
        self.assertEqual(len(body_calls), 2)
        self.assertTrue(all(c[1] == "owned-session" and c[2] == {"requestId": "r1"} for c in body_calls))

        # Non-UTF-8 bytes encoded as base64 must be returned intact without attempting UTF-8 decoding.
        harness.answers["Network.getResponseBody"] = {"body": "/+8A", "base64Encoded": True}
        binary = tab.run(
            "b = network_body('r1')\n"
            "assert b == {'requestId': 'r1', 'body': '/+8A', 'base64Encoded': True, 'truncated': False, 'totalLength': 4}"
        )
        self.assertEqual(binary["status"], "ok", binary.get("error"))

    def test_network_detail_and_body_validate_inputs_and_handle_cdp_errors(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {
                    "requestId": "r1",
                    "type": "Fetch",
                    "request": {
                        "method": "GET",
                        "url": "http://x/evicted",
                        "headers": {"Authorization": "Bearer top-secret", "Accept": "application/json"},
                    },
                },
            },
            {
                "method": "Network.responseReceived",
                "session_id": "owned-session",
                "params": {
                    "requestId": "r1",
                    "type": "Fetch",
                    "response": {
                        "url": "http://x/evicted",
                        "status": 200,
                        "mimeType": "application/json",
                        "headers": {"Set-Cookie": "sid=secret-cookie", "X-Trace": "trace-1"},
                    },
                },
            },
        ]
        router.pump()

        for expr in [
            "network_body('')",
            "network_body(123)",
            "network_body('r1', max_chars=0)",
            "network_body('r1', max_chars=True)",
            "network_body('r1', max_chars=2_000_000)",
            "network_detail('')",
            "network_detail('r1', max_body=0)",
            "network_detail('r1', max_body=False)",
            "network_detail('missing')",
        ]:
            with self.subTest(expr=expr):
                out = tab.run(expr)
                self.assertEqual(out["status"], "error")
        self.assertNotIn("Network.getResponseBody", harness.methods(), "invalid arguments must fail before calling CDP")

        harness.fail["Network.getResponseBody"] = "No resource with given identifier found"
        evicted = tab.run("network_body('r1')")
        self.assertEqual(evicted["status"], "error", "CDP body eviction must not mark tab.effect")
        self.assertFalse(tab.effect)
        self.assertIn("RuntimeError", evicted["error"])
        self.assertIn("r1", evicted["error"])
        self.assertIn("No resource with given identifier found", evicted["error"])

        detail_evicted = tab.run(
            "d = network_detail('r1', include_body=True)\n"
            "assert d['requestId'] == 'r1'\n"
            "assert d['url'] == 'http://x/evicted'\n"
            "assert d['status'] == 200\n"
            "assert d['requestHeaders']['Authorization'] == '[redacted]'\n"
            "assert d['requestHeaders']['Accept'] == 'application/json'\n"
            "assert d['responseHeaders']['Set-Cookie'] == '[redacted]'\n"
            "assert d['responseHeaders']['X-Trace'] == 'trace-1'\n"
            "assert d['responseBody'] is None\n"
            "assert 'No resource with given identifier found' in d['responseBodyError']\n"
            "assert 'top-secret' not in d['responseBodyError']\n"
            "assert 'secret-cookie' not in d['responseBodyError']"
        )
        self.assertEqual(detail_evicted["status"], "ok", detail_evicted.get("error"))
        self.assertFalse(tab.effect)

    def response(self, session, rid, url, status=200, kind="Fetch", mime="application/json"):
        return {
            "method": "Network.responseReceived",
            "session_id": session,
            "params": {"requestId": rid, "type": kind, "response": {"url": url, "status": status, "mimeType": mime}},
        }

    def finished(self, session, rid, encoded_length=None):
        params = {"requestId": rid}
        if encoded_length is not None:
            params["encodedDataLength"] = encoded_length
        return {"method": "Network.loadingFinished", "session_id": session, "params": params}

    def failed(self, session, rid, error_text="net::ERR_FAILED"):
        return {"method": "Network.loadingFailed", "session_id": session, "params": {"requestId": rid, "errorText": error_text}}

    def test_apply_network_event_tracks_loading_finished_and_hides_internal_seq(self):
        entries = {}
        repl.apply_network_event(entries, self.request("owned-session", "r1", "http://x/api/save", "POST"))
        repl.apply_network_event(entries, self.response("owned-session", "r1", "http://x/api/save", 200))
        self.assertNotIn("finished", entries["r1"])

        repl.apply_network_event(entries, self.finished("owned-session", "r1", encoded_length=42))
        self.assertTrue(entries["r1"]["finished"])
        self.assertEqual(entries["r1"]["encodedDataLength"], 42)

        repl.apply_network_event(entries, self.request("owned-session", "r2", "http://x/api/empty", "GET"))
        repl.apply_network_event(entries, self.finished("owned-session", "r2"))
        self.assertTrue(entries["r2"]["finished"])
        self.assertNotIn("encodedDataLength", entries["r2"])

        harness, router, tab = make_tab(self)
        harness.events = [
            self.request("owned-session", "r1", "http://x/api/save", "POST"),
            self.response("owned-session", "r1", "http://x/api/save", 200),
            self.finished("owned-session", "r1", encoded_length=128),
        ]
        router.pump()
        res = tab.run(
            "items = network(urlContains='/api/save')\n"
            "assert len(items) == 1\n"
            "assert items[0]['finished'] is True\n"
            "assert items[0]['encodedDataLength'] == 128\n"
            "for k in ('_seq', '_request_seq', '_response_seq', 'childSession'):\n"
            "    assert k not in items[0]\n"
            "d = network_detail('r1')\n"
            "for k in ('_seq', '_request_seq', '_response_seq', 'childSession'):\n"
            "    assert k not in d"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))

    def test_wait_for_response_waits_for_loading_finished_and_fetches_body(self):
        harness, router, tab = make_tab(self)
        harness.answers["Network.getResponseBody"] = {"body": '{"saved":true}', "base64Encoded": False}
        harness.events = [
            self.request("owned-session", "r1", "http://x/api/save", "POST"),
            self.response("owned-session", "r1", "http://x/api/save", 200),
        ]
        # Response received without loadingFinished must not resolve early.
        early = tab.run("wait_for_response('/api/save', timeout=0.06, method='POST', status=200)")
        self.assertEqual(early["status"], "error")
        self.assertIn("TimeoutError", early["error"])

        # Deliver loadingFinished on a subsequent pump during polling.
        pumps = {"n": 0}
        orig_pump = router.pump

        def staged_pump():
            pumps["n"] += 1
            if pumps["n"] == 2:
                harness.events.append(self.finished("owned-session", "r1", encoded_length=14))
            return orig_pump()

        router.pump = staged_pump
        res = tab.run(
            "resp = wait_for_response('/api/save', timeout=1.0, method='post', status=200, resource_type='Fetch', include_body=True, max_body=64)\n"
            "assert resp['requestId'] == 'r1'\n"
            "assert resp['status'] == 200\n"
            "assert resp['finished'] is True\n"
            "assert resp['encodedDataLength'] == 14\n"
            "assert resp['responseBody'] == {'requestId': 'r1', 'body': '{\"saved\":true}', 'base64Encoded': False, 'truncated': False, 'totalLength': 14}\n"
            "assert network_body(resp['requestId'])['body'] == '{\"saved\":true}'\n"
            "for k in ('_seq', '_request_seq', '_response_seq', 'childSession'):\n"
            "    assert k not in resp"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertGreaterEqual(pumps["n"], 2)

    def test_wait_for_request_returns_immediately_without_waiting_for_response(self):
        harness, _, tab = make_tab(self)
        harness.events = [self.request("owned-session", "r-ev", "http://x/api/events", "POST", kind="Fetch")]
        res = tab.run(
            "req = wait_for_request('/api/events', timeout=1.0, method='post', resource_type='Fetch')\n"
            "assert req['requestId'] == 'r-ev'\n"
            "assert req['method'] == 'POST'\n"
            "assert 'status' not in req\n"
            "assert 'finished' not in req"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))

        # Consumed request is not matched again, while wait_for_response can still wait for its response.
        again = tab.run("wait_for_request('/api/events', timeout=0.04)")
        self.assertEqual(again["status"], "error")
        self.assertIn("TimeoutError", again["error"])

        harness.events = [
            self.response("owned-session", "r-ev", "http://x/api/events", 204),
            self.finished("owned-session", "r-ev", encoded_length=0),
        ]
        resp_res = tab.run("r = wait_for_response('/api/events', timeout=1.0, status=204)\nassert r['requestId'] == 'r-ev'")
        self.assertEqual(resp_res["status"], "ok", resp_res.get("error"))

    def test_wait_helpers_support_regex_and_predicate_matchers_without_holding_lock(self):
        harness, _, tab = make_tab(self)
        harness.events = [
            self.request("owned-session", "r1", "http://x/api/v1/items/42", "GET", kind="XHR"),
            self.response("owned-session", "r1", "http://x/api/v1/items/42", 200, kind="XHR"),
            self.finished("owned-session", "r1", encoded_length=10),
            self.request("owned-session", "r2", "http://x/api/v2/items/99", "POST", kind="Fetch"),
            self.response("owned-session", "r2", "http://x/api/v2/items/99", 201, kind="Fetch"),
            self.finished("owned-session", "r2", encoded_length=20),
        ]
        # Predicate receives a safe copy and can call network() (which acquires tab.lock) without deadlocking.
        res = tab.run(
            "req = wait_for_request(re.compile(r'/v\\d+/items/42$'), timeout=1.0, resource_type='XHR')\n"
            "assert req['requestId'] == 'r1'\n"
            "def pred(entry):\n"
            "    _ = network()\n"
            "    entry['url'] = 'mutated'\n"
            "    return entry.get('status') == 201 and entry.get('method') == 'POST'\n"
            "resp = wait_for_response(pred, timeout=1.0)\n"
            "assert resp['requestId'] == 'r2'\n"
            "assert resp['url'] == 'http://x/api/v2/items/99'"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))

    def test_wait_helpers_action_cursor_and_turn_isolation(self):
        harness, router, tab = make_tab(self)
        # Earlier stale traffic before turn starts.
        harness.events = [
            self.request("owned-session", "r-old", "http://x/api/save", "POST"),
            self.response("owned-session", "r-old", "http://x/api/save", 200),
            self.finished("owned-session", "r-old", encoded_length=5),
        ]
        router.pump()

        # Without action, stale earlier traffic is ignored.
        stale = tab.run("wait_for_response('/api/save', timeout=0.04)")
        self.assertEqual(stale["status"], "error")
        self.assertIn("TimeoutError", stale["error"])

        # An in-flight request started before action() must not win the wait.
        def trigger_new():
            harness.events.extend([
                self.response("owned-session", "r-pre", "http://x/api/save", 200),
                self.finished("owned-session", "r-pre", encoded_length=7),
                self.request("owned-session", "r-new", "http://x/api/save", "POST"),
                self.response("owned-session", "r-new", "http://x/api/save", 201),
                self.finished("owned-session", "r-new", encoded_length=9),
            ])

        tab.namespace["_trigger_new"] = trigger_new
        harness.events = [self.request("owned-session", "r-pre", "http://x/api/save", "POST")]
        res = tab.run(
            "resp = wait_for_response('/api/save', timeout=1.0, action=_trigger_new)\n"
            "assert resp['requestId'] == 'r-new' and resp['status'] == 201"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))

        # Same for wait_for_request with action.
        def trigger_req():
            harness.events.append(self.request("owned-session", "r-req2", "http://x/api/ping", "POST"))

        tab.namespace["_trigger_req"] = trigger_req
        harness.events = [self.request("owned-session", "r-req1", "http://x/api/ping", "POST")]
        req_res = tab.run(
            "req = wait_for_request('/api/ping', timeout=1.0, action=_trigger_req)\n"
            "assert req['requestId'] == 'r-req2'"
        )
        self.assertEqual(req_res["status"], "ok", req_res.get("error"))

    def test_wait_for_response_surfaces_loading_failed_and_does_not_poison_later_waits(self):
        harness, _, tab = make_tab(self)
        harness.events = [
            self.request("owned-session", "r-other", "http://x/api/other", "GET"),
            self.failed("owned-session", "r-other", "net::ERR_ABORTED"),
            self.request("owned-session", "r-fail", "http://x/api/save", "POST"),
            self.failed("owned-session", "r-fail", "net::ERR_CONNECTION_REFUSED"),
        ]
        started = time.monotonic()
        res = tab.run("wait_for_response('/api/save', timeout=5.0, method='POST')")
        self.assertLess(time.monotonic() - started, 0.5, "loadingFailed must fail immediately instead of timing out")
        self.assertEqual(res["status"], "error")
        self.assertIn("RuntimeError", res["error"])
        self.assertIn("ERR_CONNECTION_REFUSED", res["error"])

        # Subsequent wait for a later successful request must succeed.
        harness.events = [
            self.request("owned-session", "r-ok", "http://x/api/save", "POST"),
            self.response("owned-session", "r-ok", "http://x/api/save", 200),
            self.finished("owned-session", "r-ok", encoded_length=2),
        ]
        ok = tab.run("r = wait_for_response('/api/save', timeout=1.0, method='POST')\nassert r['requestId'] == 'r-ok'")
        self.assertEqual(ok["status"], "ok", ok.get("error"))

    def test_wait_for_response_supports_child_iframe_session_routing(self):
        harness, router, tab = make_tab(self)
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-session-1", "targetInfo": {"targetId": "child-target-1", "type": "iframe", "url": "https://iframe.example/app"}},
        })
        router.pump()
        harness.answers["Network.getResponseBody"] = {"body": '{"iframe":true}', "base64Encoded": False}
        harness.events = [
            self.request("child-session-1", "r-child", "https://iframe.example/api/data", "GET"),
            self.response("child-session-1", "r-child", "https://iframe.example/api/data", 200),
            self.finished("child-session-1", "r-child", encoded_length=15),
        ]
        res = tab.run(
            "resp = wait_for_response('/api/data', timeout=1.0, include_body=True)\n"
            "assert resp['requestId'] == 'r-child'\n"
            "assert 'childSession' not in resp\n"
            "assert resp['responseBody']['body'] == '{\"iframe\":true}'\n"
            "assert network_body('r-child')['body'] == '{\"iframe\":true}'"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))
        body_calls = [c for c in harness.calls if c[0] == "Network.getResponseBody"]
        self.assertEqual(len(body_calls), 2)
        self.assertTrue(all(c[1] == "child-session-1" and c[2] == {"requestId": "r-child"} for c in body_calls))

    def test_wait_for_response_and_request_clamp_deadline_preserve_state_and_validate_args(self):
        _, _, tab = make_tab(self)
        tab.run("saved = 'still here'")

        bad_calls = [
            "wait_for_request(timeout=0)",
            "wait_for_request(timeout=-1)",
            "wait_for_request(timeout=float('nan'))",
            "wait_for_request(timeout=float('inf'))",
            "wait_for_request(timeout=True)",
            "wait_for_request(url_or_predicate='')",
            "wait_for_request(url_or_predicate=123)",
            "wait_for_request(url_or_predicate=re.compile(b'/api'))",
            "wait_for_request(method='')",
            "wait_for_request(resource_type=123)",
            "wait_for_request(action='not-callable')",
            "wait_for_response(timeout=0)",
            "wait_for_response(timeout=float('nan'))",
            "wait_for_response(timeout=float('inf'))",
            "wait_for_response(status=99)",
            "wait_for_response(status=600)",
            "wait_for_response(status=True)",
            "wait_for_response(include_body='yes')",
            "wait_for_response(max_body=0)",
            "wait_for_response(max_body=True)",
            "wait_for_response(action=42)",
        ]
        for expr in bad_calls:
            with self.subTest(expr=expr):
                out = tab.run(expr)
                self.assertEqual(out["status"], "error")
                self.assertIn("ValueError", out["error"])

        # Clamp wait_for_response to tab.deadline and preserve REPL variables.
        started = time.monotonic()
        tab.deadline = started + 0.08
        resp_to = tab.run("wait_for_response('/never', timeout=30.0)")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(resp_to["status"], "error")
        self.assertIn("TimeoutError", resp_to["error"])
        self.assertIn("cell deadline", resp_to["error"])

        # Clamp wait_for_request to tab.deadline and preserve REPL variables.
        started = time.monotonic()
        tab.deadline = started + 0.08
        req_to = tab.run("wait_for_request('/never', timeout=30.0)")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(req_to["status"], "error")
        self.assertIn("TimeoutError", req_to["error"])
        self.assertIn("cell deadline", req_to["error"])

        tab.deadline = float("inf")
        self.assertEqual(tab.run("saved")["output"], "'still here'\n")

    def test_wait_helpers_prune_waited_sets_above_limit(self):
        harness, _, tab = make_tab(self)
        stale_ids = {f"stale-{i}" for i in range(repl.NETWORK_LIMIT * 2)}
        tab._waited_requests.update(stale_ids)
        tab._waited_responses.update(stale_ids)
        harness.events = [
            self.request("owned-session", "r-live", "http://x/api/prune", "GET"),
        ]
        req = tab.run("r = wait_for_request('/api/prune', timeout=1.0)\nassert r['requestId'] == 'r-live'")
        self.assertEqual(req["status"], "ok", req.get("error"))
        self.assertEqual(tab._waited_requests, {"r-live"})

        harness.events = [
            self.response("owned-session", "r-live", "http://x/api/prune", 200),
            self.finished("owned-session", "r-live", encoded_length=4),
        ]
        resp = tab.run("r = wait_for_response('/api/prune', timeout=1.0, status=200)\nassert r['requestId'] == 'r-live'")
        self.assertEqual(resp["status"], "ok", resp.get("error"))
        self.assertEqual(tab._waited_responses, {"r-live"})

    def test_wait_for_response_status_filtering_on_failed_responses(self):
        harness, _, tab = make_tab(self)
        harness.events = [
            self.request("owned-session", "r-fail-500", "http://x/api/fail", "POST"),
            self.response("owned-session", "r-fail-500", "http://x/api/fail", 500),
            self.failed("owned-session", "r-fail-500", "net::ERR_INCOMPLETE_CHUNKED_ENCODING"),
        ]
        skipped = tab.run("wait_for_response('/api/fail', timeout=0.05, status=200)")
        self.assertEqual(skipped["status"], "error")
        self.assertIn("TimeoutError", skipped["error"])

        harness.events = [
            self.request("owned-session", "r-fail-200", "http://x/api/fail", "POST"),
            self.response("owned-session", "r-fail-200", "http://x/api/fail", 200),
            self.failed("owned-session", "r-fail-200", "net::ERR_CONNECTION_RESET"),
        ]
        matched_status = tab.run("wait_for_response('/api/fail', timeout=1.0, status=200)")
        self.assertEqual(matched_status["status"], "error")
        self.assertIn("RuntimeError", matched_status["error"])
        self.assertIn("ERR_CONNECTION_RESET", matched_status["error"])

        harness.events = [
            self.request("owned-session", "r-fail-nostatus", "http://x/api/fail", "POST"),
            self.failed("owned-session", "r-fail-nostatus", "net::ERR_CONNECTION_REFUSED"),
        ]
        matched_no_status = tab.run("wait_for_response('/api/fail', timeout=1.0, status=200)")
        self.assertEqual(matched_no_status["status"], "error")
        self.assertIn("RuntimeError", matched_no_status["error"])
        self.assertIn("ERR_CONNECTION_REFUSED", matched_no_status["error"])

    def test_wait_for_response_returns_partial_metadata_on_body_errors(self):
        harness, _, tab = make_tab(self)
        harness.fail["Network.getResponseBody"] = "No resource with given identifier found"
        cases = [
            ("r-204", "http://x/api/save", "POST", 204),
            ("r-304", "http://x/api/etag", "GET", 304),
            ("r-302", "http://x/api/redirect", "POST", 302),
            ("r-evicted", "http://x/api/evicted", "GET", 200),
        ]
        for rid, url, method, status in cases:
            with self.subTest(rid=rid, status=status):
                harness.events = [
                    self.request("owned-session", rid, url, method),
                    self.response("owned-session", rid, url, status),
                    self.finished("owned-session", rid, encoded_length=0),
                ]
                res = tab.run(
                    f"resp = wait_for_response({url!r}, timeout=1.0, method={method!r}, status={status}, include_body=True)\n"
                    f"assert resp['requestId'] == {rid!r}\n"
                    f"assert resp['url'] == {url!r}\n"
                    f"assert resp['status'] == {status}\n"
                    "assert resp['finished'] is True\n"
                    "assert resp['responseBody'] is None\n"
                    "assert 'No resource with given identifier found' in resp['responseBodyError']"
                )
                self.assertEqual(res["status"], "ok", res.get("error"))
                self.assertFalse(tab.effect)
                self.assertIn(rid, tab._waited_responses)

        # True transport failures (Network.loadingFailed) must still raise RuntimeError immediately even with include_body=True.
        harness.events = [
            self.request("owned-session", "r-fail", "http://x/api/fail", "POST"),
            self.failed("owned-session", "r-fail", "net::ERR_CONNECTION_RESET"),
        ]
        failed = tab.run("wait_for_response('/api/fail', timeout=2.0, include_body=True)")
        self.assertEqual(failed["status"], "error")
        self.assertFalse(tab.effect)
        self.assertIn("RuntimeError", failed["error"])
        self.assertIn("ERR_CONNECTION_RESET", failed["error"])

    def test_network_helpers_normalize_cdp_resource_types_and_reject_invalid_values(self):
        harness, _, tab = make_tab(self)
        harness.events = [
            self.request("owned-session", "r-fetch", "http://x/api/items", "GET", kind="Fetch"),
            self.response("owned-session", "r-fetch", "http://x/api/items", 200, kind="Fetch"),
            self.finished("owned-session", "r-fetch", encoded_length=12),
            self.request("owned-session", "r-xhr", "http://x/api/legacy", "POST", kind="XHR"),
            self.response("owned-session", "r-xhr", "http://x/api/legacy", 201, kind="XHR"),
            self.finished("owned-session", "r-xhr", encoded_length=8),
            self.request("owned-session", "r-doc", "http://x/page", "GET", kind="Document"),
            self.response("owned-session", "r-doc", "http://x/page", 200, kind="Document"),
            self.finished("owned-session", "r-doc", encoded_length=100),
        ]
        res = tab.run(
            "assert [e['requestId'] for e in network(resourceType='fetch')] == ['r-fetch']\n"
            "assert [e['requestId'] for e in network(resourceType='xhr')] == ['r-xhr']\n"
            "assert [e['requestId'] for e in network(resourceType='dOcUmEnT')] == ['r-doc']\n"
            "req_fetch = wait_for_request('/api/items', timeout=1.0, resource_type='fEtCh')\n"
            "assert req_fetch['requestId'] == 'r-fetch'\n"
            "req_xhr = wait_for_request('/api/legacy', timeout=1.0, resource_type='xhr')\n"
            "assert req_xhr['requestId'] == 'r-xhr'\n"
            "resp_fetch = wait_for_response('/api/items', timeout=1.0, resource_type='fetch')\n"
            "assert resp_fetch['requestId'] == 'r-fetch'\n"
            "resp_doc = wait_for_response('/page', timeout=1.0, resource_type='document')\n"
            "assert resp_doc['requestId'] == 'r-doc'"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertFalse(tab.effect)

        # Invalid resource types must raise ValueError immediately before polling, calling CDP, or invoking action.
        action_called = {"count": 0}

        def should_not_run():
            action_called["count"] += 1

        tab.namespace["_should_not_run"] = should_not_run
        invalid_calls = [
            "network(resourceType='ajax')",
            "wait_for_request('/api/items', timeout=5.0, resource_type='ajax', action=_should_not_run)",
            "wait_for_response('/api/items', timeout=5.0, resource_type='ajax', action=_should_not_run)",
        ]
        for expr in invalid_calls:
            with self.subTest(expr=expr):
                started = time.monotonic()
                out = tab.run(expr)
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertEqual(out["status"], "error")
                self.assertIn("ValueError", out["error"])
                self.assertIn("Fetch", out["error"])
                self.assertIn("XHR", out["error"])
                self.assertIn("Document", out["error"])
                self.assertFalse(tab.effect)

        none_res = tab.run("network(resourceType=None)")
        self.assertEqual(none_res["status"], "error")
        self.assertIn("ValueError", none_res["error"])
        self.assertEqual(action_called["count"], 0)
        self.assertFalse(any(m.startswith("Network.") for m in harness.methods()))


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

    def test_a_capture_never_moves_the_tab_to_the_front_when_it_answers_or_when_the_tab_is_on_another_pc(self):
        for away, stalls in ((False, 0), (True, 1)):
            with self.subTest(away=away):
                harness, _, tab = make_tab(self)
                tab.away = away
                harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}, "cssContentSize": {"width": 800, "height": 600}}
                harness.answers["Page.captureScreenshot"] = {"data": "AAAA"}
                harness.stalls["Page.captureScreenshot"] = stalls
                with self.assertRaises(TimeoutError) if stalls else contextlib.nullcontext():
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

    def test_find_searches_past_the_state_budget_and_prints_only_when_alone(self):
        _, _, tab = make_tab(self)

        class LargePage(FakeAx):
            def state(self, max=3000):
                lines = [f'[{i}] button "Open Item {i}"' for i in range(1, 500)]
                lines[300] = '[777] button "Update Billing Card"'
                lines.insert(400, "filler " * 200 + "Total due" + " filler" * 200)
                out = "\n".join(["[state] Shop | http://127.0.0.1/", *lines, "[/state]"])
                self.log(out)
                return repl.ax.Printed(out)

        tab._ax = LargePage(tab._ax_cdp, tab._emit)
        out = tab.run('find("billing card", context=1)')["output"].rstrip()
        self.assertEqual(out.split("\n"), ["[state] Shop | http://127.0.0.1/", '[300] button "Open Item 300"',
                                           '[777] button "Update Billing Card"', '[302] button "Open Item 302"', "[/state]"])
        near = tab.run('find(r"total\\s+due", regex=True, context=0)')["output"]
        self.assertIn("Total due", near)
        self.assertLess(len(near), 600)
        self.assertIn("more matching lines", tab.run('find("Open Item", max=200)')["output"])
        self.assertIn("no matches", tab.run('find("absent")')["output"])
        self.assertEqual(tab.run('s = find("Billing")\n"[777]" in s')["output"].strip(), "True")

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


class RouterLifecycleAndConcurrency(unittest.TestCase):
    def wait_until(self, predicate, timeout=1.0):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.005)
        return predicate()

    def test_idle_router_emits_zero_drains_when_all_tabs_rest_or_close_and_resumes_on_wake_or_open(self):
        harness = Harness(self)
        drain_count = [0]
        drain_lock = threading.Lock()
        orig_send = harness.send

        def counting_send(request, response_timeout=5.0):
            if request == {"meta": "drain_events"}:
                with drain_lock:
                    drain_count[0] += 1
            return orig_send(request, response_timeout)

        with patch.object(harness.helpers, "_send", counting_send):
            router = repl.Router(min_interval=0.01, max_interval=0.1)
            router.start()
            self.addCleanup(router.stop)

            # No tabs registered yet -> zero drains over 200 ms.
            time.sleep(0.22)
            with drain_lock:
                self.assertEqual(drain_count[0], 0)

            # Registering a tab resumes polling immediately.
            tab = repl.Tab(router, ENDPOINT, "t1", "s1", ax_factory=FakeAx)
            self.assertTrue(self.wait_until(lambda: drain_count[0] >= 1, timeout=0.5))

            # Resting the only tab pauses polling completely.
            router.set_resting("s1", True)
            time.sleep(0.03)
            with drain_lock:
                at_rest = drain_count[0]
            time.sleep(0.22)
            with drain_lock:
                self.assertEqual(drain_count[0], at_rest, "resting all tabs must stop drain_events polling")

            # Waking the tab resumes polling immediately.
            router.set_resting("s1", False)
            self.assertTrue(self.wait_until(lambda: drain_count[0] > at_rest, timeout=0.5))

            # Closing the last tab pauses polling completely again.
            tab.close()
            time.sleep(0.03)
            with drain_lock:
                at_close = drain_count[0]
            time.sleep(0.22)
            with drain_lock:
                self.assertEqual(drain_count[0], at_close, "closing all tabs must stop drain_events polling")

            # Opening a new tab resumes polling immediately.
            tab2 = repl.Tab(router, ENDPOINT, "t2", "s2", ax_factory=FakeAx)
            self.addCleanup(tab2.close)
            self.assertTrue(self.wait_until(lambda: drain_count[0] > at_close, timeout=0.5))

    def test_empty_drains_back_off_exponentially_and_new_request_wakes_immediately(self):
        harness = Harness(self)
        drain_times = []
        drain_lock = threading.Lock()
        orig_send = harness.send

        def recording_send(request, response_timeout=5.0):
            if request == {"meta": "drain_events"}:
                with drain_lock:
                    drain_times.append(time.monotonic())
            return orig_send(request, response_timeout)

        with patch.object(harness.helpers, "_send", recording_send):
            router = repl.Router(min_interval=0.02, max_interval=0.4)
            tab = repl.Tab(router, ENDPOINT, "t1", "s1", ax_factory=FakeAx)
            self.addCleanup(tab.close)
            router.start()
            self.addCleanup(router.stop)

            # Wait for exponential backoff: 0.02 + 0.04 + 0.08 + 0.16 + 0.32 = 0.62 s.
            time.sleep(0.55)
            with drain_lock:
                idle_times = list(drain_times)
            self.assertGreaterEqual(len(idle_times), 4)
            self.assertLess(len(idle_times), 12, "exponential backoff should cap idle drains far below 50 Hz")
            gaps = [b - a for a, b in zip(idle_times, idle_times[1:])]
            self.assertGreater(gaps[-1], gaps[0] * 2, f"expected backoff growth, got gaps={gaps}")

            # Now the router is sleeping in a long backoff interval (~0.32-0.40 s).
            # Entering request_active() must wake it immediately and poll at min_interval.
            with drain_lock:
                before_req = len(drain_times)
            req_start = time.monotonic()
            with router.request_active():
                self.assertTrue(self.wait_until(lambda: len(drain_times) > before_req, timeout=0.15))
                wake_latency = drain_times[before_req] - req_start
                self.assertLess(wake_latency, 0.12, "active request must wake router without waiting for backoff")
                time.sleep(0.09)
                with drain_lock:
                    during_req = len(drain_times) - before_req
            self.assertGreaterEqual(during_req, 3, "active request should sustain min_interval polling")

    def test_blocking_dialog_on_one_tab_does_not_stall_other_tabs(self):
        harness = Harness(self)
        dialog_entered = threading.Event()
        dialog_release = threading.Event()
        orig_cdp = harness.cdp

        def blocking_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Page.handleJavaScriptDialog" and session_id == "session-1":
                dialog_entered.set()
                dialog_release.wait(timeout=5.0)
            return orig_cdp(method, session_id=session_id, _response_timeout=_response_timeout, **params)

        with patch.object(harness.helpers, "cdp", blocking_cdp):
            router = repl.Router(min_interval=0.01)
            tab1 = repl.Tab(router, ENDPOINT, "target-1", "session-1", ax_factory=FakeAx)
            tab2 = repl.Tab(router, ENDPOINT, "target-2", "session-2", ax_factory=FakeAx)
            self.addCleanup(tab1.close)
            self.addCleanup(tab2.close)

            harness.events = [
                {"method": "Page.javascriptDialogOpening", "session_id": "session-1",
                 "params": {"type": "confirm", "message": "slow?", "defaultPrompt": ""}},
                {"method": "Network.requestWillBeSent", "session_id": "session-2",
                 "params": {"requestId": "r2", "type": "Fetch", "request": {"method": "GET", "url": "http://x/tab2"}}},
            ]

            pump_done = threading.Event()

            def run_pump():
                router.pump()
                pump_done.set()

            pumper = threading.Thread(target=run_pump, daemon=True)
            pumper.start()
            self.assertTrue(dialog_entered.wait(timeout=1.0), "tab1 dialog handler should start")

            t0 = time.monotonic()
            # tab2 operations and tab3 registration must complete immediately while tab1's dialog is blocked.
            self.assertTrue(tab2._requesting())
            net_items = tab2.namespace["network"]()
            self.assertEqual([item["url"] for item in net_items], ["http://x/tab2"])
            tab3 = repl.Tab(router, ENDPOINT, "target-3", "session-3", ax_factory=FakeAx)
            self.addCleanup(tab3.close)
            self.assertIs(router.get("session-3"), tab3)
            tab2.close()
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 0.5, "tab2 and register operations must not wait for tab1's blocked dialog")
            self.assertFalse(pump_done.is_set(), "router.pump() remains synchronous until the dialog finishes")

            dialog_release.set()
            pumper.join(timeout=2.0)
            self.assertTrue(pump_done.is_set())
            self.assertIn("[dialog confirm] \"slow?\" (dismissed)", tab1.run("1")["output"])

    def test_blocking_download_finalization_on_one_tab_does_not_stall_other_tabs(self):
        import os
        import tempfile

        harness = Harness(self)
        finalize_entered = threading.Event()
        finalize_release = threading.Event()

        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            dl_dir = Path(root) / "downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            (dl_dir / "g-slow").write_text("slow-data", encoding="utf-8")

            router = repl.Router(min_interval=0.01)
            tab1 = repl.Tab(router, ENDPOINT, "target-1", "session-1", ax_factory=FakeAx)
            tab2 = repl.Tab(router, ENDPOINT, "target-2", "session-2", ax_factory=FakeAx)
            self.addCleanup(tab1.close)
            self.addCleanup(tab2.close)

            orig_finalize = tab1._finalize_download

            def blocking_finalize(guid, suggested_filename, file_path=None, claimed=None):
                finalize_entered.set()
                finalize_release.wait(timeout=5.0)
                return orig_finalize(guid, suggested_filename, file_path=file_path, claimed=claimed)

            with patch.object(tab1, "_finalize_download", blocking_finalize):
                harness.events = [
                    {
                        "method": "Browser.downloadWillBegin",
                        "session_id": None,
                        "params": {"frameId": "target-1", "guid": "g-slow", "url": "http://x/slow.csv", "suggestedFilename": "slow.csv"},
                    },
                    {
                        "method": "Browser.downloadProgress",
                        "session_id": None,
                        "params": {"guid": "g-slow", "state": "completed", "receivedBytes": 9, "totalBytes": 9},
                    },
                    {
                        "method": "Network.requestWillBeSent",
                        "session_id": "session-2",
                        "params": {"requestId": "r2", "type": "Fetch", "request": {"method": "GET", "url": "http://x/tab2"}},
                    },
                ]

                pump_done = threading.Event()

                def run_pump():
                    router.pump()
                    pump_done.set()

                pumper = threading.Thread(target=run_pump, daemon=True)
                pumper.start()
                self.assertTrue(finalize_entered.wait(timeout=1.0), "tab1 download finalization should start")

                t0 = time.monotonic()
                # tab1 must not report completed until path is set.
                with tab1.lock:
                    self.assertNotEqual(tab1.download_entries["g-slow"]["state"], "completed")
                    self.assertIsNone(tab1.download_entries["g-slow"]["path"])
                # tab2 operations and tab3 registration must complete immediately while tab1 finalizes.
                self.assertTrue(tab2._requesting())
                net_items = tab2.namespace["network"]()
                self.assertEqual([item["url"] for item in net_items], ["http://x/tab2"])
                tab3 = repl.Tab(router, ENDPOINT, "target-3", "session-3", ax_factory=FakeAx)
                self.addCleanup(tab3.close)
                self.assertIs(router.get("session-3"), tab3)
                tab2.close()
                elapsed = time.monotonic() - t0

                self.assertLess(elapsed, 0.5, "tab2 and register operations must not wait for tab1's blocked download finalization")
                self.assertFalse(pump_done.is_set(), "router.pump() remains synchronous until download finalization finishes")

                finalize_release.set()
                pumper.join(timeout=2.0)
                self.assertTrue(pump_done.is_set())

            d1 = tab1.namespace["downloads"]()
            self.assertEqual(len(d1), 1)
            self.assertEqual(d1[0]["state"], "completed")
            self.assertEqual(Path(d1[0]["path"]).read_text(encoding="utf-8"), "slow-data")
            self.assertIn("[download completed] slow.csv -> ", tab1.run("1")["output"])

    def test_router_stop_terminates_thread_and_returns_thread_count_to_baseline(self):
        Harness(self)
        baseline = threading.active_count()
        router = repl.Router(min_interval=0.01)
        tab = repl.Tab(router, ENDPOINT, "t-stop", "s-stop", ax_factory=FakeAx)
        tab_ref = weakref.ref(tab)
        router.start()
        self.assertTrue(self.wait_until(lambda: router.thread is not None and router.thread.is_alive()))
        self.assertGreater(threading.active_count(), baseline)

        tab.close()
        del tab
        router.stop()
        router.stop()  # idempotent
        gc.collect()

        self.assertIsNone(router.thread)
        self.assertTrue(self.wait_until(lambda: threading.active_count() == baseline, timeout=1.0))
        self.assertEqual(threading.active_count(), baseline)
        self.assertIsNone(tab_ref())

    def test_blocking_oopif_attach_on_one_tab_does_not_stall_sibling_tab_or_leak_threads(self):
        harness = Harness(self)
        baseline = threading.active_count()
        init_entered = threading.Event()
        init_release = threading.Event()
        swap_entered = threading.Event()
        swap_release = threading.Event()
        swap_calls = []

        router = repl.Router(min_interval=0.01)
        tab1 = repl.Tab(router, ENDPOINT, "target-1", "session-1", ax_factory=FakeAx)
        tab2 = repl.Tab(router, ENDPOINT, "target-2", "session-2", ax_factory=FakeAx)
        self.addCleanup(router.stop)
        self.addCleanup(tab1.close)
        self.addCleanup(tab2.close)

        orig_init = tab1._init_child_session
        orig_attach = tab1._attach_oopif_frame

        def blocking_init(child_session, depth):
            if child_session == "child-1":
                init_entered.set()
                init_release.wait(timeout=5.0)
            return orig_init(child_session, depth)

        def blocking_attach(parent_session, frame_id, url=""):
            swap_calls.append((parent_session, frame_id))
            swap_entered.set()
            swap_release.wait(timeout=5.0)
            return orig_attach(parent_session, frame_id, url=url)

        router.start()
        self.assertTrue(self.wait_until(lambda: router.thread is not None and router.thread.is_alive()))

        try:
            with patch.object(tab1, "_init_child_session", blocking_init), \
                    patch.object(tab1, "_attach_oopif_frame", blocking_attach):
                harness.events.extend([
                    {
                        "method": "Target.attachedToTarget",
                        "session_id": "session-1",
                        "params": {
                            "sessionId": "child-1",
                            "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://a.test/"},
                        },
                    },
                    {
                        "method": "Page.frameDetached",
                        "session_id": "session-1",
                        "params": {"frameId": "swap-frame-1", "reason": "swap"},
                    },
                    {
                        "method": "Page.frameDetached",
                        "session_id": "session-1",
                        "params": {"frameId": "swap-frame-1", "reason": "swap"},
                    },
                ])

                self.assertTrue(init_entered.wait(timeout=1.0), "tab1 _init_child_session should start on attach pool")
                self.assertTrue(swap_entered.wait(timeout=1.0), "tab1 _attach_oopif_frame should start on attach pool")
                self.assertIs(router.get("child-1"), tab1)

                # Another duplicate swap while in flight must also be deduplicated.
                harness.events.extend([
                    {
                        "method": "Page.frameDetached",
                        "session_id": "session-1",
                        "params": {"frameId": "swap-frame-1", "reason": "swap"},
                    },
                    {
                        "method": "Page.javascriptDialogOpening",
                        "session_id": "session-2",
                        "params": {"type": "confirm", "message": "fast?", "defaultPrompt": ""},
                    },
                    {
                        "method": "Network.requestWillBeSent",
                        "session_id": "session-2",
                        "params": {"requestId": "r2", "type": "Fetch", "request": {"method": "GET", "url": "http://x/tab2"}},
                    },
                ])

                t0 = time.monotonic()
                net_items = tab2.namespace["network"]()
                elapsed = time.monotonic() - t0

                self.assertLess(elapsed, 0.5, "tab2 network() must not wait on tab1 OOPIF attaches")
                self.assertEqual([item["url"] for item in net_items], ["http://x/tab2"])
                self.assertTrue(
                    self.wait_until(
                        lambda: any(m == "Page.handleJavaScriptDialog" and s == "session-2" for m, s, _ in harness.calls),
                        timeout=0.5,
                    ),
                    "tab2 dialog must be dismissed while tab1 remains blocked",
                )
                self.assertEqual(len(swap_calls), 1, "repeated swap events for the same (tab, frame_id) must be deduplicated")
                pool_threads = [t for t in threading.enumerate() if t.name.startswith("pi-attach-worker")]
                self.assertGreaterEqual(len(pool_threads), 1)
                self.assertLessEqual(len(pool_threads), repl.ATTACH_POOL_WORKERS)
        finally:
            init_release.set()
            swap_release.set()

        tab1.close()
        tab2.close()
        router.stop()
        self.assertIsNone(router.thread)
        self.assertTrue(self.wait_until(lambda: threading.active_count() == baseline, timeout=2.0))
        self.assertEqual(threading.active_count(), baseline)


class Interception(unittest.TestCase):
    def _mock_socket(self, refuse_enable=False, error_code=None, error_message="secret cdp text"):
        import json
        import queue

        class MockSocket:
            def __init__(self):
                self.incoming = queue.Queue()
                self.closed = False

            def send(self, raw):
                msg = json.loads(raw)
                if msg["method"] == "Target.attachToTarget":
                    reply = {"id": msg["id"], "result": {"sessionId": "owned-session"}}
                elif msg["method"] == "Fetch.enable" and refuse_enable:
                    err = {"message": error_message, "data": "secret data"}
                    if error_code is not None:
                        err["code"] = error_code
                    reply = {"id": msg["id"], "error": err}
                else:
                    reply = {"id": msg["id"], "result": {}}
                self.incoming.put(json.dumps(reply))

            def __iter__(self):
                while True:
                    value = self.incoming.get()
                    if value is None:
                        return
                    yield value

            def close(self):
                self.closed = True
                self.incoming.put(None)

        return MockSocket()

    def test_intercept_invalid_rules_returns_error_with_field_details(self):
        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        result = tab.run(
            "valid = {'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}\n"
            "intercept([valid, {'match': {'urlPattern': 'http://localhost:1234'}, 'edit': {'method': 'PUT'}}])"
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("ValueError", result["error"])
        self.assertIn("rules[1].match.urlPattern", result["error"])
        self.assertIsNone(tab.interceptor)

    def test_intercept_failed_setup_returns_error_not_outcome_uncertain(self):
        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        socket = self._mock_socket(refuse_enable=True, error_code=-32602, error_message="sensitive enable failure")
        with patch("websockets.sync.client.connect", return_value=socket):
            result = tab.run(
                "intercept([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}])"
            )
        self.assertEqual(result["status"], "error")
        self.assertIn("RuntimeError", result["error"])
        self.assertIn("Fetch.enable", result["error"])
        self.assertIn("-32602", result["error"])
        self.assertNotIn("sensitive", result["error"])
        self.assertNotIn("secret", result["error"])
        self.assertTrue(socket.closed)
        self.assertIsNone(tab.interceptor)

    def test_intercept_success_sets_effect_so_later_error_is_outcome_uncertain(self):
        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        socket = self._mock_socket()
        with patch("websockets.sync.client.connect", return_value=socket):
            result = tab.run(
                "intercept([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'edit': {'method': 'PUT'}}])\n"
                "raise RuntimeError('after setup')"
            )
        self.assertEqual(result["status"], "outcome_uncertain")
        self.assertIn("after setup", result["error"])
        self.assertIsNotNone(tab.interceptor)

    def test_intercept_status_and_stop_include_exhaustion_fields_and_warnings(self):
        import json

        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)

        idle = tab.run("import json\nprint(json.dumps(intercept_status()))")
        self.assertEqual(idle["status"], "ok")
        self.assertEqual(json.loads(idle["output"]), {
            "active": False,
            "fetchEnabled": False,
            "exhausted": False,
            "events": [],
            "matches": [],
            "maxMatches": [],
            "warnings": [],
        })

        idle_stop = tab.run("print(json.dumps(intercept_stop()))")
        self.assertEqual(idle_stop["status"], "ok")
        self.assertEqual(json.loads(idle_stop["output"]), {
            "active": False,
            "fetchEnabled": False,
            "exhausted": False,
            "events": [],
            "matches": [],
            "maxMatches": [],
            "warnings": [],
        })

        socket = self._mock_socket()
        with patch("websockets.sync.client.connect", return_value=socket):
            started = tab.run(
                "print(json.dumps(intercept(["
                "{'match': {'urlPattern': 'http://localhost:1234/*', 'resourceType': 'SecretKind'}, 'edit': {'method': 'PUT'}, 'maxMatches': 2}"
                "])))"
            )
        self.assertEqual(started["status"], "ok")
        armed = json.loads(started["output"])
        self.assertTrue(armed["active"])
        self.assertTrue(armed["fetchEnabled"])
        self.assertFalse(armed["exhausted"])
        self.assertEqual(armed["matches"], [0])
        self.assertEqual(armed["maxMatches"], [2])
        self.assertEqual(len(armed["warnings"]), 1)
        self.assertIn("rules[0]", armed["warnings"][0])
        self.assertNotIn("SecretKind", started["output"])

        stopped = tab.run("print(json.dumps(intercept_stop()))")
        self.assertEqual(stopped["status"], "ok")
        snap = json.loads(stopped["output"])
        self.assertFalse(snap["active"])
        self.assertFalse(snap["fetchEnabled"])
        self.assertFalse(snap["exhausted"])
        self.assertEqual(snap["matches"], [0])
        self.assertEqual(snap["maxMatches"], [2])
        self.assertEqual(len(snap["warnings"]), 1)
        self.assertIsNone(tab.interceptor)

        # Also verify intercept_stop preserves exhausted=True while forcing active/fetchEnabled=False.
        socket2 = self._mock_socket()
        with patch("websockets.sync.client.connect", return_value=socket2):
            tab.run("intercept([{'match': {'urlPattern': 'http://localhost:1234/*'}, 'fulfill': {'status': 500}, 'maxMatches': 1}])")
        socket2.incoming.put(json.dumps({
            "method": "Fetch.requestPaused",
            "sessionId": "owned-session",
            "params": {"requestId": "r1", "resourceType": "Fetch", "request": {"url": "http://localhost:1234/a", "method": "GET", "headers": {}}},
        }))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            st = tab.interceptor.status()
            if st["exhausted"] and not st["fetchEnabled"]:
                break
            time.sleep(0.01)
        after_exhaust = json.loads(tab.run("print(json.dumps(intercept_status()))")["output"])
        self.assertTrue(after_exhaust["active"])
        self.assertFalse(after_exhaust["fetchEnabled"])
        self.assertTrue(after_exhaust["exhausted"])
        self.assertEqual(after_exhaust["matches"], [1])
        self.assertEqual(after_exhaust["maxMatches"], [1])

        stopped_exhausted = json.loads(tab.run("print(json.dumps(intercept_stop()))")["output"])
        self.assertFalse(stopped_exhausted["active"])
        self.assertFalse(stopped_exhausted["fetchEnabled"])
        self.assertTrue(stopped_exhausted["exhausted"])
        self.assertEqual(stopped_exhausted["matches"], [1])
        self.assertEqual(stopped_exhausted["maxMatches"], [1])
        self.assertEqual(stopped_exhausted["warnings"], [])


class EmulationHelpers(unittest.TestCase):
    def test_resize_applies_and_resets_device_metrics_on_owned_session(self):
        harness, _, tab = make_tab(self)
        res = tab.run("resize(375, 812, device_scale_factor=2, mobile=True)")
        self.assertEqual(res["status"], "ok")
        self.assertIn(("Emulation.setDeviceMetricsOverride", "owned-session",
                       {"width": 375, "height": 812, "deviceScaleFactor": 2.0, "mobile": True}), harness.calls)
        self.assertEqual(tab._viewport, {"width": 375, "height": 812, "deviceScaleFactor": 2, "mobile": True})

        cleared = tab.run("resize(reset=True)")
        self.assertEqual(cleared["status"], "ok")
        self.assertIn(("Emulation.clearDeviceMetricsOverride", "owned-session", {}), harness.calls)
        self.assertIsNone(tab._viewport)

    def test_resize_no_args_returns_active_viewport_without_cdp_or_effect(self):
        harness, _, tab = make_tab(self)
        res = tab.run("resize()\n1/0")
        self.assertEqual(res["status"], "error", "read-only resize() inspection is not an effect")
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, {"Runtime.evaluate"})
        harness.answers["Runtime.evaluate"] = {"result": {"value": [1280, 720, 1]}}
        unset = tab.run("resize()")
        self.assertEqual(unset["output"].strip(), "{'width': 1280, 'height': 720, 'deviceScaleFactor': 1, 'mobile': False}")

        tab.run("resize(375, 812, device_scale_factor=2, mobile=True)")
        harness.calls.clear()
        current = tab.run("resize()")
        self.assertEqual(current["status"], "ok")
        self.assertEqual(
            current["output"].strip(),
            "{'width': 375, 'height': 812, 'deviceScaleFactor': 2, 'mobile': True}",
        )
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

        tab.run("resize(reset=True)")
        self.assertIsNone(tab._viewport)

    def test_resize_rejects_invalid_arguments_before_sending_cdp(self):
        harness, _, tab = make_tab(self)
        bad_calls = [
            "resize(0, 800)",
            "resize(800, -1)",
            "resize(True, 800)",
            "resize(375.5, 812)",
            "resize(mobile=True)",
            "resize(device_scale_factor=2)",
            "resize(375, 812, device_scale_factor=0)",
            "resize(375, 812, device_scale_factor=-2)",
            "resize(375, 812, device_scale_factor=11)",
            "resize(375, 812, device_scale_factor=True)",
            "resize(375, 812, mobile='yes')",
            "resize(375, 812, reset=True)",
            "resize(reset='yes')",
        ]
        for code in bad_calls:
            with self.subTest(code=code):
                res = tab.run(code)
                self.assertEqual(res["status"], "error")
                self.assertIn("ValueError", res["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_emulate_no_args_returns_summary_without_cdp_or_effect(self):
        harness, _, tab = make_tab(self)
        res = tab.run("emulate()\n1/0")
        self.assertEqual(res["status"], "error", "read-only emulate() summary is not an effect")
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())
        empty = tab.run("emulate()")
        self.assertEqual(empty["status"], "ok")
        self.assertEqual(empty["output"].strip(), "{}")

    def test_emulate_merges_media_features_and_applies_all_domains(self):
        harness, _, tab = make_tab(self)
        r1 = tab.run("emulate(color_scheme='dark', media='print')")
        self.assertEqual(r1["status"], "ok")
        self.assertIn(
            ("Emulation.setEmulatedMedia", "owned-session",
             {"media": "print", "features": [{"name": "prefers-color-scheme", "value": "dark"}]}),
            harness.calls,
        )
        r2 = tab.run("emulate(reduced_motion='reduce', forced_colors='active', contrast='more')")
        self.assertEqual(r2["status"], "ok")
        media_calls = [p for m, s, p in harness.calls if m == "Emulation.setEmulatedMedia" and s == "owned-session"]
        self.assertEqual(media_calls[-1], {
            "media": "print",
            "features": [
                {"name": "prefers-color-scheme", "value": "dark"},
                {"name": "prefers-reduced-motion", "value": "reduce"},
                {"name": "forced-colors", "value": "active"},
                {"name": "prefers-contrast", "value": "more"},
            ],
        })
        r3 = tab.run("emulate(network='slow-3g', cpu_throttling_rate=4, geolocation={'latitude': 37.77, 'longitude': -122.42, 'accuracy': 15}, user_agent='Bot/1.0', has_touch=True, extra_headers={'X-Env': 'staging'}, timezone='America/New_York', locale='pt-BR')")
        self.assertEqual(r3["status"], "ok")
        self.assertIn(("Network.emulateNetworkConditions", "owned-session", repl.NETWORK_PRESETS["slow-3g"]), harness.calls)
        self.assertIn(("Emulation.setCPUThrottlingRate", "owned-session", {"rate": 4.0}), harness.calls)
        self.assertIn(("Emulation.setGeolocationOverride", "owned-session", {"latitude": 37.77, "longitude": -122.42, "accuracy": 15.0}), harness.calls)
        self.assertIn(("Emulation.setUserAgentOverride", "owned-session", {"userAgent": "Bot/1.0"}), harness.calls)
        self.assertIn(("Emulation.setTouchEmulationEnabled", "owned-session", {"enabled": True}), harness.calls)
        self.assertIn(("Network.setExtraHTTPHeaders", "owned-session", {"headers": {"X-Env": "staging"}}), harness.calls)
        self.assertIn(("Emulation.setTimezoneOverride", "owned-session", {"timezoneId": "America/New_York"}), harness.calls)
        self.assertIn(("Emulation.setLocaleOverride", "owned-session", {"locale": "pt-BR"}), harness.calls)

        summary = tab.apply_emulation()
        self.assertEqual(summary["color_scheme"], "dark")
        self.assertEqual(summary["network"], "slow-3g")
        self.assertEqual(summary["cpu_throttling_rate"], 4)
        self.assertEqual(summary["user_agent"], "Bot/1.0")
        self.assertTrue(summary["has_touch"])
        self.assertEqual(summary["extra_headers"], {"X-Env": "staging"})
        self.assertEqual(summary["timezone"], "America/New_York")
        self.assertEqual(summary["locale"], "pt-BR")

        r_custom = tab.run("emulate(network={'offline': False, 'latency': 50, 'downloadThroughput': 100000, 'uploadThroughput': 50000, 'connectionType': 'wifi'})")
        self.assertEqual(r_custom["status"], "ok")
        self.assertIn(
            ("Network.emulateNetworkConditions", "owned-session",
             {"offline": False, "latency": 50, "downloadThroughput": 100000, "uploadThroughput": 50000, "connectionType": "wifi"}),
            harness.calls,
        )

    def test_emulate_clears_headers_timezone_locale_individually_and_redacts_sensitive_headers(self):
        harness, _, tab = make_tab(self)
        res = tab.run("emulate(extra_headers={'Authorization': 'Bearer secret-token', 'X-Api-Key': 'key-123', 'X-Trace': 'ok'}, timezone='Europe/London', locale='en-GB')")
        self.assertEqual(res["status"], "ok")
        self.assertNotIn("secret-token", res["output"])
        self.assertNotIn("key-123", res["output"])
        self.assertIn("[redacted]", res["output"])
        self.assertIn(
            ("Network.setExtraHTTPHeaders", "owned-session",
             {"headers": {"Authorization": "Bearer secret-token", "X-Api-Key": "key-123", "X-Trace": "ok"}}),
            harness.calls,
        )
        summary = tab.apply_emulation()
        self.assertEqual(summary["extra_headers"], {"Authorization": "[redacted]", "X-Api-Key": "[redacted]", "X-Trace": "ok"})
        self.assertEqual(summary["timezone"], "Europe/London")
        self.assertEqual(summary["locale"], "en-GB")
        self.assertEqual(tab.overrides(), ["emulation"])

        harness.calls.clear()
        self.assertEqual(tab.run("emulate(extra_headers={})")["status"], "ok")
        self.assertIn(("Network.setExtraHTTPHeaders", "owned-session", {"headers": {}}), harness.calls)
        self.assertNotIn("extra_headers", tab.apply_emulation())
        self.assertEqual(tab.overrides(), ["emulation"])

        self.assertEqual(tab.run("emulate(timezone='')")["status"], "ok")
        self.assertIn(("Emulation.setTimezoneOverride", "owned-session", {"timezoneId": ""}), harness.calls)
        self.assertNotIn("timezone", tab.apply_emulation())

        self.assertEqual(tab.run("emulate(locale='')")["status"], "ok")
        self.assertIn(("Emulation.setLocaleOverride", "owned-session", {"locale": ""}), harness.calls)
        self.assertEqual(tab.apply_emulation(), {})
        self.assertEqual(tab.overrides(), [])

    def test_emulate_cdp_failure_leaves_tracked_state_unchanged(self):
        harness, _, tab = make_tab(self)
        harness.fail["Emulation.setTimezoneOverride"] = "Invalid timezone id"
        bad_tz = tab.run("emulate(timezone='Invalid/Zone')")
        self.assertEqual(bad_tz["status"], "outcome_uncertain")
        self.assertEqual(tab._emulation, {})
        self.assertEqual(tab.overrides(), [])

        self.assertEqual(tab.run("emulate(locale='fr-FR')")["status"], "ok")
        harness.fail["Emulation.setLocaleOverride"] = "Invalid locale"
        bad_loc = tab.run("emulate(locale='not_a_locale')")
        self.assertEqual(bad_loc["status"], "outcome_uncertain")
        self.assertEqual(tab._emulation, {"locale": "fr-FR"})
        self.assertEqual(tab.overrides(), ["emulation"])

    def test_emulate_reset_clears_overrides_without_disabling_focus_emulation(self):
        harness, _, tab = make_tab(self)
        tab.run("emulate(color_scheme='dark', network='offline', cpu_throttling_rate=3, geolocation={'latitude': 10, 'longitude': 20}, user_agent='UA', has_touch=True, extra_headers={'X-Test': '1'}, timezone='UTC', locale='en-US')")
        harness.calls.clear()
        res = tab.run("emulate(reset=True)")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["output"].strip(), "{}")
        methods = [m for m, s, _ in harness.calls if s == "owned-session"]
        self.assertIn("Emulation.setEmulatedMedia", methods)
        self.assertIn("Network.emulateNetworkConditions", methods)
        self.assertIn("Emulation.setCPUThrottlingRate", methods)
        self.assertIn("Emulation.clearGeolocationOverride", methods)
        self.assertIn("Emulation.setUserAgentOverride", methods)
        self.assertIn("Emulation.setTouchEmulationEnabled", methods)
        self.assertIn(("Network.setExtraHTTPHeaders", "owned-session", {"headers": {}}), harness.calls)
        self.assertIn(("Emulation.setTimezoneOverride", "owned-session", {"timezoneId": ""}), harness.calls)
        self.assertIn(("Emulation.setLocaleOverride", "owned-session", {"locale": ""}), harness.calls)
        self.assertNotIn("Emulation.setFocusEmulationEnabled", methods)
        self.assertEqual(tab.apply_emulation(), {})

    def test_emulate_rejects_invalid_arguments_atomically_before_cdp(self):
        harness, _, tab = make_tab(self)
        bad_calls = [
            "emulate(color_scheme='sepia')",
            "emulate(reduced_motion='fast')",
            "emulate(forced_colors='yes')",
            "emulate(contrast='high')",
            "emulate(media='braille')",
            "emulate(network='5g')",
            "emulate(network={'latency': -5})",
            "emulate(network={'unknown': 1})",
            "emulate(cpu_throttling_rate=-1)",
            "emulate(cpu_throttling_rate=0)",
            "emulate(cpu_throttling_rate=True)",
            "emulate(geolocation={'latitude': 95, 'longitude': 0})",
            "emulate(geolocation={'latitude': 0, 'longitude': -181})",
            "emulate(geolocation={'latitude': 0, 'longitude': 0, 'accuracy': 0})",
            "emulate(user_agent=123)",
            "emulate(has_touch='yes')",
            "emulate(extra_headers=['X-Test: 1'])",
            "emulate(extra_headers={'Host': 'evil.example'})",
            "emulate(extra_headers={'content-length': '0'})",
            "emulate(extra_headers={'X-Dup': '1', 'x-dup': '2'})",
            "emulate(extra_headers={'Bad Header': '1'})",
            "emulate(extra_headers={'X-Val': 'line1\\r\\nline2'})",
            "emulate(extra_headers={'X-Val': 'null\\x00byte'})",
            "emulate(extra_headers={'X-Val': 123})",
            "emulate(extra_headers={f'X-{i}': 'v' for i in range(33)})",
            "emulate(timezone=123)",
            "emulate(timezone='UTC\\n')",
            "emulate(timezone='UTC\\x00')",
            "emulate(timezone='a' * 129)",
            "emulate(locale=False)",
            "emulate(locale='en-US\\r')",
            "emulate(locale='en-US\\x00')",
            "emulate(locale='a' * 129)",
            "emulate(reset=True, color_scheme='dark')",
            "emulate(reset=True, extra_headers={})",
            "emulate(reset=True, timezone='')",
            "emulate(reset=True, locale='')",
            "emulate(color_scheme='dark', cpu_throttling_rate=-2)",
            "emulate(color_scheme='dark', extra_headers={'Host': 'evil.example'})",
            "emulate(timezone='UTC', locale='bad\\nlocale')",
        ]
        for code in bad_calls:
            with self.subTest(code=code):
                res = tab.run(code)
                self.assertEqual(res["status"], "error")
                self.assertIn("ValueError", res["error"])
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_close_clears_active_viewport_and_emulation_without_disabling_focus(self):
        harness, _, tab = make_tab(self)
        tab.run("resize(390, 844, mobile=True)")
        tab.run("emulate(color_scheme='dark', network='slow-3g', cpu_throttling_rate=2, geolocation={'latitude': 1, 'longitude': 2}, extra_headers={'X-Close': '1'}, timezone='Asia/Tokyo', locale='ja-JP')")
        harness.calls.clear()
        tab.close()
        methods = [m for m, s, _ in harness.calls if s == "owned-session"]
        self.assertIn("Emulation.clearDeviceMetricsOverride", methods)
        self.assertIn("Emulation.setEmulatedMedia", methods)
        self.assertIn("Network.emulateNetworkConditions", methods)
        self.assertIn("Emulation.setCPUThrottlingRate", methods)
        self.assertIn("Emulation.clearGeolocationOverride", methods)
        self.assertIn(("Network.setExtraHTTPHeaders", "owned-session", {"headers": {}}), harness.calls)
        self.assertIn(("Emulation.setTimezoneOverride", "owned-session", {"timezoneId": ""}), harness.calls)
        self.assertIn(("Emulation.setLocaleOverride", "owned-session", {"locale": ""}), harness.calls)
        self.assertNotIn("Emulation.setFocusEmulationEnabled", methods)
        self.assertIsNone(tab._viewport)
        self.assertEqual(tab._emulation, {})

    def test_join_resets_tracked_viewport_and_emulation_state(self):
        harness, _, tab = make_tab(self)
        tab.run("resize(390, 844, mobile=True)")
        tab.run("emulate(color_scheme='dark', network='offline')")
        closed = []
        tab.interceptor = types.SimpleNamespace(close=lambda: closed.append(True))
        harness.calls.clear()
        tab.join("reconnected-session")
        self.assertEqual(tab.take_cleared(), ["viewport", "emulation", "interception"])
        self.assertEqual(tab.take_cleared(), [])
        self.assertEqual(closed, [True])
        self.assertIsNone(tab.interceptor)
        self.assertIsNone(tab._viewport)
        self.assertEqual(tab._emulation, {})
        self.assertEqual(harness.calls, [])
        self.assertEqual(tab.run("emulate()")["output"].strip(), "{}")
        self.assertIsNone(tab._viewport)
        tab.join("third-session")
        self.assertEqual(tab.take_cleared(), [])


class ScreenshotAndPdf(unittest.TestCase):
    def test_element_screenshot_clips_the_content_quads_to_the_visible_page(self):
        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-42"}}
        harness.answers["DOM.getContentQuads"] = {"quads": [[100, 500, 400, 500, 400, 900, 100, 900]]}
        harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 1000, "clientWidth": 800, "clientHeight": 600}}
        harness.answers["Page.captureScreenshot"] = {"data": "UE5H"}
        shot = tab.screenshot(id=42, format="webp", quality=75)
        self.assertEqual((shot["width"], shot["height"]), (300, 100))
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-42"}), harness.calls)
        self.assertIn(("DOM.scrollIntoViewIfNeeded", "owned-session", {"objectId": "obj-42"}), harness.calls)
        capture = [p for m, _, p in harness.calls if m == "Page.captureScreenshot"][0]
        self.assertEqual(capture["clip"], {"x": 100, "y": 1500, "width": 300, "height": 100, "scale": 1.0})
        self.assertEqual((capture["format"], capture["quality"]), ("webp", 75))

    def test_viewport_screenshot_uses_visual_viewport_scroll_offsets(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {
            "cssVisualViewport": {"pageX": 120, "pageY": 1200.5, "clientWidth": 1000, "clientHeight": 800},
            "cssContentSize": {"width": 2000, "height": 3000},
        }
        harness.answers["Page.captureScreenshot"] = {"data": "AAAA"}
        tab.screenshot(full=False, max_width=1280)
        capture = [p for m, _, p in harness.calls if m == "Page.captureScreenshot"][-1]
        self.assertFalse(capture["captureBeyondViewport"])
        self.assertEqual((capture["clip"]["x"], capture["clip"]["y"]), (120.0, 1200.5))

        tab.screenshot(full=True, max_width=1280)
        full_capture = [p for m, _, p in harness.calls if m == "Page.captureScreenshot"][-1]
        self.assertTrue(full_capture["captureBeyondViewport"])
        self.assertEqual((full_capture["clip"]["x"], full_capture["clip"]["y"]), (0.0, 0.0))

    def test_viewport_screenshot_defaults_missing_scroll_offsets_to_zero(self):
        for viewport in ({"clientWidth": 800, "clientHeight": 600}, {"pageX": None, "pageY": None, "clientWidth": 800, "clientHeight": 600}):
            with self.subTest(viewport=viewport):
                harness, _, tab = make_tab(self)
                harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": viewport}
                harness.answers["Page.captureScreenshot"] = {"data": "AAAA"}
                tab.screenshot(full=False, max_width=1280)
                capture = [p for m, _, p in harness.calls if m == "Page.captureScreenshot"][-1]
                self.assertEqual((capture["clip"]["x"], capture["clip"]["y"]), (0.0, 0.0))

    def test_omit_background_sets_and_clears_override_even_on_failure(self):
        harness, _, tab = make_tab(self)
        harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}}
        harness.answers["Page.captureScreenshot"] = {"data": "UE5H"}
        shot = tab.screenshot(omit_background=True)
        self.assertEqual(shot["format"], "png")
        with self.assertRaisesRegex(ValueError, "no transparency"):
            tab.screenshot(format="jpeg", omit_background=True)
        bg_calls = [p for m, _, p in harness.calls if m == "Emulation.setDefaultBackgroundColorOverride"]
        self.assertEqual(bg_calls, [{"color": {"r": 0, "g": 0, "b": 0, "a": 0}}, {}])

        harness.calls.clear()
        harness.fail["Page.captureScreenshot"] = "capture failed"
        with self.assertRaisesRegex(RuntimeError, "capture failed"):
            tab.screenshot(format="png", omit_background=True)
        bg_calls = [p for m, _, p in harness.calls if m == "Emulation.setDefaultBackgroundColorOverride"]
        self.assertEqual(bg_calls, [{"color": {"r": 0, "g": 0, "b": 0, "a": 0}}, {}])

    def test_screenshot_rejects_invalid_and_conflicting_arguments(self):
        harness, _, tab = make_tab(self)
        bad_kwargs = [
            {"full": True, "id": 5},
            {"full": True, "selector": "#app"},
            {"id": 5, "selector": "#app"},
            {"format": "png", "quality": 80},
            {"format": "gif"},
            {"quality": -1},
            {"quality": 101},
            {"quality": True},
            {"id": 0},
            {"id": True},
            {"selector": "   "},
            {"omit_background": "yes"},
            {"full": "yes"},
            {"max_width": 50},
        ]
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                tab.screenshot(**kwargs)
        self.assertEqual(harness.calls, [])

    def test_element_screenshot_reports_detached_missing_and_zero_size_elements(self):
        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {}}
        with self.assertRaisesRegex(RuntimeError, r"Element \[99\].*detached.*state\(\)"):
            tab.screenshot(id=99)

        harness.fail["DOM.resolveNode"] = "{'code': -32000, 'message': 'No node with given id found'}"
        with self.assertRaises(RuntimeError) as ctx:
            tab.screenshot(id=99)
        self.assertRegex(str(ctx.exception), r"Element \[99\].*detached.*state\(\)")
        self.assertNotIn("{'code'", str(ctx.exception))
        harness.fail.pop("DOM.resolveNode")

        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-1"}}
        harness.answers["DOM.getContentQuads"] = {"quads": []}
        harness.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "hidden or has zero size"):
            tab.screenshot(id=99)
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-1"}), harness.calls)

        harness.answers["DOM.getContentQuads"] = {"quads": [[8, 8, 8, 8, 8, 8, 8, 8]]}
        harness.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "hidden or has zero size"):
            tab.screenshot(id=99)
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-1"}), harness.calls)

        for method, cdp_error in (
            ("DOM.scrollIntoViewIfNeeded", "{'code': -32000, 'message': 'Node does not have a layout object'}"),
            ("DOM.getContentQuads", "{'code': -32000, 'message': 'Could not compute content quads.'}"),
        ):
            for kwargs in ({"id": 99}, {"selector": "#hidden"}):
                with self.subTest(method=method, kwargs=kwargs):
                    harness.calls.clear()
                    harness.fail.clear()
                    harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-1"}}
                    harness.answers["Runtime.evaluate"] = {"result": {"objectId": "obj-1"}}
                    harness.fail[method] = cdp_error
                    with self.assertRaises(RuntimeError) as ctx:
                        tab.screenshot(**kwargs)
                    self.assertRegex(str(ctx.exception), "hidden or has zero size")
                    self.assertNotIn("{'code'", str(ctx.exception))
                    self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-1"}), harness.calls)

        harness.fail.clear()
        harness.calls.clear()
        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-2"}}
        harness.fail["DOM.scrollIntoViewIfNeeded"] = "{'code': -32000, 'message': 'Node is detached from document'}"
        with self.assertRaisesRegex(RuntimeError, r"Element \[99\].*detached.*state\(\)"):
            tab.screenshot(id=99)
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-2"}), harness.calls)
        harness.fail.clear()

        harness.answers["Runtime.evaluate"] = {"result": {"type": "object", "subtype": "null", "value": None}}
        with self.assertRaises(RuntimeError) as ctx:
            tab.screenshot(selector=".missing")
        msg = str(ctx.exception)
        self.assertIn("No element matches selector: .missing", msg)
        self.assertIn("top document", msg)
        self.assertIn("state()", msg)
        self.assertIn("screenshot(id=...)", msg)
        self.assertIn("screenshot(full=True)", msg)

        harness.answers["Runtime.evaluate"] = {"exceptionDetails": {"exception": {"description": "Error: No element matches selector: .missing"}}}
        with self.assertRaisesRegex(RuntimeError, "No element matches selector"):
            tab.screenshot(selector=".missing")

    def test_element_screenshot_does_not_swallow_transport_or_session_errors(self):
        harness, _, tab = make_tab(self)
        harness.fail["DOM.resolveNode"] = "{'code': -32001, 'message': 'Session with given id not found'}"
        with self.assertRaisesRegex(RuntimeError, r"^CDP -32001: Session with given id not found$"):
            tab.screenshot(id=99)
        self.assertTrue(tab.ended)

        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-3"}}
        harness.fail["DOM.scrollIntoViewIfNeeded"] = "{'code': -32001, 'message': 'Session with given id not found'}"
        with self.assertRaisesRegex(RuntimeError, r"^CDP -32001: Session with given id not found$"):
            tab.screenshot(id=99)
        self.assertTrue(tab.ended)
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-3"}), harness.calls)

        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-4"}}
        original_cdp = harness.cdp

        def disconnect_on_quads(method, session_id=None, _response_timeout=5.0, **params):
            if method == "DOM.getContentQuads":
                raise ConnectionError("broken pipe")
            return original_cdp(method, session_id=session_id, _response_timeout=_response_timeout, **params)

        with patch.object(harness.helpers, "cdp", disconnect_on_quads):
            with self.assertRaisesRegex(RuntimeError, "connection to the browser ended"):
                tab.screenshot(id=99)
        self.assertTrue(tab.ended)

    def test_raw_normalizes_cdp_error_dicts_and_preserves_session_ended_and_ax_compat(self):
        harness, _, tab = make_tab(self)
        harness.fail["DOM.getDocument"] = "{'code': -32000, 'message': 'No node with given id found'}"
        with self.assertRaises(RuntimeError) as ctx:
            tab.cdp("DOM.getDocument")
        self.assertEqual(str(ctx.exception), "CDP -32000: No node with given id found")
        self.assertFalse(tab.ended)

        harness.fail["Target.getTargetInfo"] = "{'code': -32602, 'message': 'No target with given id found'}"
        with self.assertRaises(RuntimeError) as ctx:
            tab.cdp("Target.getTargetInfo")
        self.assertEqual(str(ctx.exception), "CDP -32602: No target with given id found")

        harness.fail["Runtime.evaluate"] = "{'code': -32001, 'message': 'Session with given id not found'}"
        with self.assertRaises(RuntimeError) as ctx:
            tab.cdp("Runtime.evaluate", expression="1")
        self.assertEqual(str(ctx.exception), "CDP -32001: Session with given id not found")
        self.assertTrue(tab.ended)

        for raw_msg in ("{not a dict", "plain failure", "{'message': 'missing code'}"):
            with self.subTest(raw_msg=raw_msg):
                harness.fail["DOM.getDocument"] = raw_msg
                with self.assertRaises(RuntimeError) as ctx:
                    tab.cdp("DOM.getDocument")
                self.assertEqual(str(ctx.exception), raw_msg)

        harness, _, tab = make_tab(self)
        harness.fail["DOM.resolveNode"] = "{'code': -32000, 'message': 'No node with given id found'}"
        with patch.object(repl.ax.threading, "Thread") as fake_thread:
            fake_thread.return_value.start.return_value = None
            ax_helpers = repl.ax.AxHelpers(tab._ax_cdp, tab._emit)
        with self.assertRaises(RuntimeError) as ctx:
            ax_helpers.cdp("DOM.resolveNode", backendNodeId=99)
        self.assertEqual(str(ctx.exception), "CDP -32000: No node with given id found")

    def test_repl_screenshot_writes_matching_extension_and_is_read_only(self):
        import os
        import tempfile
        for fmt, ext in (("jpeg", ".jpg"), ("png", ".png"), ("webp", ".webp")):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as home:
                harness, _, tab = make_tab(self)
                harness.answers["Page.getLayoutMetrics"] = {"cssVisualViewport": {"clientWidth": 640, "clientHeight": 480}}
                harness.answers["Page.captureScreenshot"] = {"data": "QUJD"}
                with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": home}):
                    res = tab.run(f"p = screenshot(format={fmt!r})\nassert str(p).endswith({ext!r})\n1/0")
                self.assertEqual(res["status"], "error", "screenshot() is read-only")
                files = list((Path(home) / "shots").glob(f"*{ext}"))
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0].read_bytes(), b"ABC")

    def test_print_to_pdf_is_read_only_and_repl_pdf_writes_file(self):
        import os
        import tempfile
        self.assertFalse(repl.is_effect("Page.printToPDF"))
        with tempfile.TemporaryDirectory() as home:
            harness, _, tab = make_tab(self)
            harness.answers["Page.printToPDF"] = {"data": "JVBERi0xLjQK"}
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": home}):
                res = tab.run("pdf(landscape=True, print_background=True, scale=0.8, paper_width=8.5, paper_height=11, margin_top=0.5, page_ranges='1-2')")
            self.assertEqual(res["status"], "ok")
            self.assertIn("[pdf] ", res["output"])
            pdf_call = [p for m, _, p in harness.calls if m == "Page.printToPDF"][0]
            self.assertEqual(pdf_call["landscape"], True)
            self.assertEqual(pdf_call["printBackground"], True)
            self.assertEqual(pdf_call["scale"], 0.8)
            self.assertEqual(pdf_call["paperWidth"], 8.5)
            self.assertEqual(pdf_call["paperHeight"], 11.0)
            self.assertEqual(pdf_call["marginTop"], 0.5)
            self.assertEqual(pdf_call["pageRanges"], "1-2")
            files = list((Path(home) / "pdfs").glob("*.pdf"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_bytes(), b"%PDF-1.4\n")

    def test_pdf_validates_args_and_reports_non_headless_error(self):
        harness, _, tab = make_tab(self)
        for bad in [
            {"landscape": "yes"},
            {"scale": 0.05},
            {"scale": 2.5},
            {"paper_width": 0},
            {"margin_left": -0.1},
            {"page_ranges": 123},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tab.pdf(**bad)
        self.assertEqual(harness.calls, [])

        harness.fail["Page.printToPDF"] = "CDP -32000: PrintToPDF is not implemented"
        with self.assertRaisesRegex(RuntimeError, "headless browser"):
            tab.pdf()


class VisibleTextMatcher(unittest.TestCase):
    def test_exact_equivalence_for_sequential_out_of_order_straddling_repeated_empty_and_hidden(self):
        text = "alpha beta gamma delta epsilon alpha zeta eta theta"
        matcher = repl._VisibleTextMatcher(text)
        queries = [
            "",
            "alpha",
            "beta gamma",
            "gamma delta",  # straddles cursor after "beta gamma"
            "alpha beta",  # out-of-order prefix hit
            "delta epsilon",  # straddles cursor
            "alpha",  # second occurrence forward
            "alpha",  # repeated after cursor passed both occurrences (prefix hit)
            "lpha be",  # partial boundary words (2 tokens)
            "lpha beta gam",  # partial boundary words with interior token
            "lpha missing gam",  # missing interior token rejected via word set
            "lpha missing gam",  # repeated miss hits miss cache
            "alpha theta",  # present boundary words, non-adjacent (2 tokens)
            "alpha delta theta",  # all tokens in word set, wrong order
            "alpha delta theta",  # cached miss
            "zeta eta theta",  # reaches end of text
            "eta",  # prefix hit when cursor is at len(text)
            "theta",  # prefix hit at very end
            "alpha  beta",  # double space (empty interior token)
            "nonexistent",
            text + " extra",  # longer than text
        ]
        for query in queries:
            with self.subTest(query=query):
                self.assertEqual(query in matcher, query in text)

    def test_cursor_advances_sequentially_and_keeps_high_water_mark_on_prefix_hits(self):
        text = "first second third fourth fifth"
        matcher = repl._VisibleTextMatcher(text)
        self.assertIsNone(matcher._words)
        self.assertTrue("first" in matcher)
        self.assertEqual(matcher._cursor, len("first"))
        self.assertTrue("third" in matcher)
        high_water = text.index("third") + len("third")
        self.assertEqual(matcher._cursor, high_water)
        self.assertIsNone(matcher._words, "sequential hits do not build word set")

        # Out-of-order prefix hit builds word set lazily and preserves high-water mark.
        self.assertTrue("second" in matcher)
        self.assertEqual(matcher._cursor, high_water)
        self.assertIsNotNone(matcher._words)

        # Straddling match across cursor succeeds without rewinding cursor.
        self.assertTrue("third fourth" in matcher)
        self.assertEqual(matcher._cursor, high_water)

        # Forward match after high-water mark advances cursor again.
        self.assertTrue("fifth" in matcher)
        self.assertEqual(matcher._cursor, len(text))

    def test_empty_text_and_non_string_operand(self):
        matcher = repl._VisibleTextMatcher("")
        self.assertTrue("" in matcher)
        self.assertFalse("a" in matcher)
        with self.assertRaises(TypeError):
            _ = None in matcher

    def test_tab_ax_helpers_visible_text_wraps_strings_only(self):
        helper = repl._TabAxHelpers(cdp=lambda *a, **kw: {})
        self.addCleanup(helper.close)
        with patch.object(helper, "_evaluate", return_value="hello world") as mock_eval:
            wrapped = helper._visible_text()
            self.assertIsInstance(wrapped, repl._VisibleTextMatcher)
            self.assertTrue("hello" in wrapped)
            self.assertFalse("missing" in wrapped)
            mock_eval.assert_called_once_with(repl._VISIBLE_JS)
        with patch.object(helper, "_evaluate", return_value="frame text") as mock_eval:
            wrapped = helper._visible_text(session_id="sid-1", timeout_s=2.5)
            self.assertIsInstance(wrapped, repl._VisibleTextMatcher)
            self.assertTrue("frame text" in wrapped)
            mock_eval.assert_called_once_with(repl._VISIBLE_JS, session_id="sid-1", timeout_s=2.5)
        with patch.object(helper, "_evaluate", return_value=None) as mock_eval:
            self.assertIsNone(helper._visible_text())
            mock_eval.assert_called_once_with(repl._VISIBLE_JS)

    def _make_state_helper(self, nodes, visible_text, use_matcher=True):
        helper = repl._TabAxHelpers(cdp=lambda *a, **kw: {}, log=lambda *a, **kw: None)
        self.addCleanup(helper.close)
        helper.settle = lambda cap_ms=3000, since=0: {
            "why": "quiet",
            "pending": 0,
            "ms": 0,
            "probe": {"url": "https://example.test", "title": "Test", "files": False},
        }
        helper._capture = lambda: [{"url": "", "nodes": nodes}]
        helper._evaluate = lambda expr: visible_text
        if not use_matcher:
            helper._visible_text = lambda: repl.ax.AxHelpers._visible_text(helper)
        return helper

    def _build_synthetic_tree(self, count, hidden_every=0):
        nodes = [{"nodeId": "root", "role": {"value": "RootWebArea"}, "childIds": [str(i) for i in range(count)]}]
        visible_parts = []
        for i in range(count):
            if hidden_every and i % hidden_every == 0:
                label = f"hidden banner item_{i} secret"
            else:
                label = f"visible row item_{i} content"
                visible_parts.append(label)
            nodes.append({"nodeId": str(i), "role": {"value": "StaticText"}, "name": {"value": label}})
        return nodes, " ".join(visible_parts)

    def test_tab_ax_helpers_state_matches_upstream_output_exactly(self):
        nodes = [
            {"nodeId": "root", "role": {"value": "RootWebArea"}, "childIds": ["1", "2", "3", "4", "5", "6", "7"]},
            {"nodeId": "1", "role": {"value": "StaticText"}, "name": {"value": "Alpha Beta"}},
            {"nodeId": "2", "role": {"value": "StaticText"}, "name": {"value": "Hidden Banner Secret"}},
            {"nodeId": "3", "role": {"value": "StaticText"}, "name": {"value": "Gamma Delta"}},
            {"nodeId": "4", "role": {"value": "StaticText"}, "name": {"value": "Beta Gamma"}},  # straddles
            {"nodeId": "5", "role": {"value": "StaticText"}, "name": {"value": "Alpha"}},  # out-of-order repeat
            {"nodeId": "6", "role": {"value": "StaticText"}, "name": {"value": "lpha Be"}},  # partial boundary
            {"nodeId": "7", "role": {"value": "StaticText"}, "name": {"value": "Epsilon Zeta"}},
        ]
        visible_text = "alpha beta gamma delta epsilon zeta"
        upstream = self._make_state_helper(nodes, visible_text, use_matcher=False)
        tab_ax = self._make_state_helper(nodes, visible_text, use_matcher=True)
        self.assertEqual(str(tab_ax.state(max=10000)), str(upstream.state(max=10000)))

    def test_state_scales_linearly_across_page_sizes(self):
        for hidden_every in (0, 5):
            with self.subTest(hidden_every=hidden_every):
                small_nodes, small_vis = self._build_synthetic_tree(600, hidden_every=hidden_every)
                large_nodes, large_vis = self._build_synthetic_tree(4800, hidden_every=hidden_every)
                small_helper = self._make_state_helper(small_nodes, small_vis)
                large_helper = self._make_state_helper(large_nodes, large_vis)

                # Warm up once with full output to verify content, then measure default state() median of 3 runs.
                small_out = str(small_helper.state(max=1_000_000))
                large_out = str(large_helper.state(max=1_000_000))
                self.assertIn("visible row item_1 content", small_out)
                self.assertIn("visible row item_4799 content", large_out)
                if hidden_every:
                    self.assertNotIn("hidden banner", large_out)

                def measure(helper):
                    times = []
                    for _ in range(3):
                        t0 = time.perf_counter()
                        helper.state()
                        times.append(time.perf_counter() - t0)
                    return sorted(times)[1]

                t_small = measure(small_helper)
                t_large = measure(large_helper)
                # 8x node count: O(N) grows ~8x while O(N^2) grows ~64x.
                self.assertLess(t_large, max(t_small * 24, 0.25))


def _find_chrome_executable():
    candidates = [
        os.environ.get("PI_BROWSER_HARNESS_EXECUTABLE"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


class VisibleJsBrowserTests(unittest.TestCase):
    """Browser equivalence and pruning regression tests for repl._VISIBLE_JS vs ax.VISIBLE_JS."""

    @classmethod
    def setUpClass(cls):
        chrome = _find_chrome_executable()
        if not chrome:
            raise unittest.SkipTest("Chrome executable not found")
        from websockets.sync.client import connect

        cls._tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls._tmpdir.cleanup)
        args = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--remote-debugging-port=0",
            f"--user-data-dir={cls._tmpdir.name}",
            "about:blank",
        ]
        if os.name != "nt":
            args.insert(2, "--no-sandbox")
        profile = Path(cls._tmpdir.name)
        log_path = profile / "browser.log"
        with log_path.open("wb") as log:
            cls._proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls._stop_chrome)
        active_port = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 15.0
        page = None
        while cls._proc.poll() is None and (remaining := deadline - time.monotonic()) > 0:
            try:
                port, *_ = active_port.read_text(encoding="ascii").splitlines()
                if port.isdecimal():
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=min(0.5, remaining)) as response:
                        page = next((target for target in json.load(response) if target.get("type") == "page"), None)
                    if page:
                        break
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        if page is None:
            log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"Failed to start headless Chrome for VisibleJsBrowserTests: {log_tail}")
        cls._ws = connect(page["webSocketDebuggerUrl"], open_timeout=5, close_timeout=1)
        cls.addClassCleanup(cls._ws.close)
        cls._msg_id = 0
        cls._cdp("Page.enable")
        cls._frame_id = cls._cdp("Page.getFrameTree")["frameTree"]["frame"]["id"]

    @classmethod
    def _stop_chrome(cls):
        if cls._proc.poll() is None:
            cls._proc.terminate()
            try:
                cls._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cls._proc.kill()
                cls._proc.wait(timeout=1)

    @classmethod
    def _cdp(cls, method, **params):
        cls._msg_id += 1
        mid = cls._msg_id
        cls._ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.monotonic() + 5.0
        while True:
            msg = json.loads(cls._ws.recv(timeout=max(0.0, deadline - time.monotonic())))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error for {method}: {msg['error']}")
                return msg.get("result", {})

    @classmethod
    def _eval(cls, expression):
        res = cls._cdp("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if res.get("exceptionDetails"):
            raise RuntimeError(str(res["exceptionDetails"]))
        return (res.get("result") or {}).get("value")

    @classmethod
    def _set_html(cls, html):
        cls._cdp("Page.setDocumentContent", frameId=cls._frame_id, html=html)
        # Wait for any srcdoc iframes to finish loading.
        for _ in range(50):
            ready = cls._eval(
                "(() => Array.from(document.querySelectorAll('iframe'))"
                ".every(f => f.contentDocument && f.contentDocument.readyState === 'complete'))()"
            )
            if ready:
                break
            time.sleep(0.02)

    def test_visible_js_matches_upstream_across_visibility_edge_cases(self):
        html = """<!doctype html>
<html>
<head>
  <title>Page Title Hidden</title>
  <style>.hidden { content: "hidden style payload"; }</style>
</head>
<body>
  <p>  Hello   WORLD  </p>
  <script>window.__ignored = "hidden script payload";</script>
  <noscript>hidden noscript payload</noscript>
  <template><p>hidden template payload</p></template>

  <div style="display:none">
    <p>display none hidden</p>
    <div><span>nested display none</span></div>
  </div>

  <div style="opacity:0">
    <p>opacity zero hidden</p>
    <span style="opacity:1">nested opacity one still hidden</span>
  </div>

  <div style="content-visibility:hidden">
    <p>content visibility hidden child</p>
  </div>

  <div style="display:contents">
    <span>display contents visible</span>
    <div style="display:contents"><em>nested contents visible</em></div>
  </div>

  <div style="visibility:hidden">
    visibility hidden parent
    <span style="visibility:visible">visibility visible child</span>
    <span style="display:contents">contents under hidden</span>
  </div>

  <div id="shadow-host"></div>
  <div id="contents-shadow-host" style="display:contents"></div>

  <iframe id="same-origin-frame" srcdoc='
    <!doctype html><html><body>
      <script>window.__f = "iframe hidden script";</script>
      <p>iframe visible text</p>
      <p style="display:none">iframe hidden none</p>
      <p style="opacity:0">iframe hidden opacity</p>
      <div style="display:contents"><span>iframe contents visible</span></div>
      <div style="visibility:hidden">
        iframe vh parent
        <span style="visibility:visible">iframe vv child</span>
      </div>
    </body></html>
  '></iframe>

  <script>
    const sr = document.getElementById('shadow-host').attachShadow({mode: 'open'});
    sr.innerHTML = `
      <style>.s { color: red; }</style>
      <p>shadow visible text</p>
      <p style="display:none">shadow hidden none</p>
      <p style="opacity:0">shadow hidden opacity</p>
      <div style="display:contents"><span>shadow contents visible</span></div>
      <div style="visibility:hidden">
        shadow vh parent
        <span style="visibility:visible">shadow vv child</span>
      </div>
    `;
    const csr = document.getElementById('contents-shadow-host').attachShadow({mode: 'open'});
    csr.innerHTML = '<p>contents host shadow visible</p>';
  </script>
</body>
</html>"""
        self._set_html(html)
        expected = self._eval(f"({repl.ax.VISIBLE_JS})()")
        actual = self._eval(f"({repl._VISIBLE_JS})()")
        self.assertEqual(actual, expected)

        for visible in (
            "hello world",
            "display contents visible",
            "nested contents visible",
            "visibility visible child",
            "shadow visible text",
            "shadow contents visible",
            "shadow vv child",
            "contents host shadow visible",
            "iframe visible text",
            "iframe contents visible",
            "iframe vv child",
        ):
            self.assertIn(visible, actual)

        for hidden in (
            "hidden style payload",
            "hidden script payload",
            "hidden noscript payload",
            "hidden template payload",
            "display none hidden",
            "nested display none",
            "opacity zero hidden",
            "nested opacity one still hidden",
            "content visibility hidden child",
            "visibility hidden parent",
            "contents under hidden",
            "shadow hidden none",
            "shadow hidden opacity",
            "shadow vh parent",
            "iframe hidden script",
            "iframe hidden none",
            "iframe hidden opacity",
            "iframe vh parent",
        ):
            self.assertNotIn(hidden, actual)

    def test_visible_js_prunes_hidden_subtrees_and_skips_get_computed_style(self):
        big_script = "const s = '" + ("x" * 60_000) + "';"
        big_style = ".unused { content: '" + ("y" * 60_000) + "'; }"
        html = f"""<!doctype html>
<html>
<head><style>{big_style}</style></head>
<body>
  <script>{big_script}</script>
  <div id="hidden-none" style="display:none"></div>
  <div id="hidden-op0" style="opacity:0"></div>
  <div id="contents-wrap" style="display:contents"><span class="vis">contents visible</span></div>
  <div id="vh-wrap" style="visibility:hidden">vh hidden<span class="vis" style="visibility:visible">vh visible</span></div>
  <div id="visible-list"></div>
  <script>
    const hiddenNone = document.getElementById('hidden-none');
    const hiddenOp0 = document.getElementById('hidden-op0');
    const visibleList = document.getElementById('visible-list');
    let fragNone = document.createDocumentFragment();
    let fragOp0 = document.createDocumentFragment();
    let fragVis = document.createDocumentFragment();
    for (let i = 0; i < 2500; i++) {{
      const a = document.createElement('div');
      a.className = 'pruned-none';
      a.textContent = 'hidden none item ' + i;
      fragNone.appendChild(a);
      const b = document.createElement('div');
      b.className = 'pruned-op0';
      b.textContent = 'hidden op0 item ' + i;
      fragOp0.appendChild(b);
    }}
    for (let i = 0; i < 500; i++) {{
      const p = document.createElement('p');
      p.className = 'vis';
      p.textContent = 'visible item ' + i;
      fragVis.appendChild(p);
    }}
    hiddenNone.appendChild(fragNone);
    hiddenOp0.appendChild(fragOp0);
    visibleList.appendChild(fragVis);
  </script>
</body>
</html>"""
        self._set_html(html)

        measure_js = """(fn) => {
          const orig = window.getComputedStyle;
          let totalCalls = 0;
          let visibleCalls = 0;
          let prunedDescendantCalls = 0;
          window.getComputedStyle = function(el, pseudo) {
            totalCalls++;
            if (el && el.classList) {
              if (el.classList.contains('vis')) visibleCalls++;
              if (el.classList.contains('pruned-none') || el.classList.contains('pruned-op0')) prunedDescendantCalls++;
            }
            return orig.call(this, el, pseudo);
          };
          try {
            const t0 = performance.now();
            const text = fn();
            const ms = performance.now() - t0;
            return {text, ms, totalCalls, visibleCalls, prunedDescendantCalls};
          } finally {
            window.getComputedStyle = orig;
          }
        }"""

        old = self._eval(f"({measure_js})({repl.ax.VISIBLE_JS})")
        new = self._eval(f"({measure_js})({repl._VISIBLE_JS})")

        self.assertEqual(new["text"], old["text"])
        self.assertEqual(new["visibleCalls"], 0)
        self.assertEqual(new["prunedDescendantCalls"], 0)
        self.assertGreaterEqual(old["totalCalls"], 5000)
        self.assertLess(new["totalCalls"], 10)


class EffectTracking(unittest.TestCase):
    def _make_real_ax_tab(self, on_cdp):
        harness = Harness(self)

        def scripted_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            harness.timeouts.setdefault(method, []).append(_response_timeout)
            handled, value = on_cdp(method, params)
            if handled:
                return value
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/page"}}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": f"obj-{params.get('backendNodeId')}"}}
            if method == "Runtime.evaluate":
                return {"result": {"value": {"url": "http://127.0.0.1:8080/page", "doc": 1, "n": 10, "ready": "complete", "title": "Test"}}}
            if method == "Accessibility.getFullAXTree":
                return {"nodes": []}
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main", "url": "http://127.0.0.1:8080/page"}}}
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelectorAll":
                return {"nodeIds": []}
            return {}

        harness.cdp = scripted_cdp
        p = patch.object(harness.helpers, "cdp", scripted_cdp)
        p.start()
        self.addCleanup(p.stop)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session")
        self.addCleanup(lambda: tab._ax.close() if tab._ax is not None else None)
        return harness, tab

    def test_click_pre_dispatch_point_failures_return_error_and_leave_effect_false(self):
        cases = [
            ("detached", "Error: Target detached"),
            ("disabled", "Error: Target disabled"),
            ("hidden", "Error: Target hidden"),
            ("off-viewport", "Error: Target outside viewport"),
            ("covered", None),
        ]
        for label, js_error in cases:
            with self.subTest(case=label):
                def on_cdp(method, params, js_error=js_error):
                    if method == "Runtime.callFunctionOn":
                        fn = params.get("functionDeclaration")
                        if fn == repl.ax.POINT_JS:
                            if js_error is not None:
                                return True, {"exceptionDetails": {"exception": {"description": js_error}}}
                            return True, {"result": {"value": {"x": 20, "y": 30, "covered": True}}}
                        if fn == repl.ax.CENTER_JS:
                            return True, {"result": {"value": None}}
                        if fn == repl.DRAWN_JS:
                            return True, {"result": {"value": None}}
                    if method == "DOM.getNodeForLocation":
                        return True, {"backendNodeId": 99}
                    if method == "Accessibility.getPartialAXTree":
                        return True, {"nodes": [{"nodeId": "1", "backendDOMNodeId": 99, "role": {"value": "dialog"}, "name": {"value": "Cookie banner"}}]}
                    return False, None

                harness, tab = self._make_real_ax_tab(on_cdp)
                res = tab.run("click(5)")
                self.assertEqual(res["status"], "error", res)
                self.assertFalse(tab.effect)
                self.assertNotIn("Input.dispatchMouseEvent", harness.methods())
                if label == "covered":
                    self.assertIn("nothing was clicked", res["error"])

    def test_type_pre_dispatch_failures_return_error_and_leave_effect_false(self):
        # Non-string input raises TypeError before any CDP call.
        harness, tab = self._make_real_ax_tab(lambda m, p: (False, None))
        res = tab.run("type(5, 123)")
        self.assertEqual(res["status"], "error")
        self.assertIn("TypeError", res["error"])
        self.assertFalse(tab.effect)
        self.assertNotIn("Input.dispatchMouseEvent", harness.methods())
        self.assertNotIn("Input.dispatchKeyEvent", harness.methods())

        # KIND_JS rejections (detached, disabled, hidden).
        for reason in ("Error: Target detached", "Error: Target disabled", "Error: Target hidden"):
            with self.subTest(kind_error=reason):
                def on_kind(method, params, reason=reason):
                    if method == "Runtime.callFunctionOn" and params.get("functionDeclaration") == repl.ax.KIND_JS:
                        return True, {"exceptionDetails": {"exception": {"description": reason}}}
                    return False, None

                harness, tab = self._make_real_ax_tab(on_kind)
                res = tab.run("type(5, 'hello')")
                self.assertEqual(res["status"], "error")
                self.assertFalse(tab.effect)
                self.assertNotIn("Input.dispatchMouseEvent", harness.methods())

        # _point() rejection on a text input (covered).
        def on_covered_input(method, params):
            if method == "Runtime.callFunctionOn":
                fn = params.get("functionDeclaration")
                if fn == repl.ax.KIND_JS:
                    return True, {"result": {"value": {"tag": "INPUT", "type": "text"}}}
                if fn == repl.ax.POINT_JS:
                    return True, {"result": {"value": {"x": 10, "y": 10, "covered": True}}}
                if fn in (repl.ax.CENTER_JS, repl.DRAWN_JS):
                    return True, {"result": {"value": None}}
            return False, None

        harness, tab = self._make_real_ax_tab(on_covered_input)
        res = tab.run("type(5, 'hello')")
        self.assertEqual(res["status"], "error")
        self.assertFalse(tab.effect)
        self.assertNotIn("Input.dispatchMouseEvent", harness.methods())

        # SELECT_JS missing option rejection leaves tab.effect False.
        def on_bad_select(method, params):
            if method == "Runtime.callFunctionOn":
                fn = params.get("functionDeclaration")
                if fn == repl.ax.KIND_JS:
                    return True, {"result": {"value": {"tag": "SELECT", "type": "select-one"}}}
                if fn == repl.ax.SELECT_JS:
                    return True, {"exceptionDetails": {"exception": {"description": 'Error: no option "Mars". Options: Earth | Venus'}}}
            return False, None

        harness, tab = self._make_real_ax_tab(on_bad_select)
        res = tab.run("type(5, 'Mars')")
        self.assertEqual(res["status"], "error")
        self.assertIn("no option", res["error"])
        self.assertFalse(tab.effect)

        # DATE_JS invalid native date rejection leaves tab.effect False.
        def on_bad_date(method, params):
            if method == "Runtime.callFunctionOn":
                fn = params.get("functionDeclaration")
                if fn == repl.ax.KIND_JS:
                    return True, {"result": {"value": {"tag": "INPUT", "type": "date"}}}
                if fn == repl.ax.DATE_JS:
                    return True, {"exceptionDetails": {"exception": {"description": "Error: Invalid native date/time value; use its ISO format"}}}
            return False, None

        harness, tab = self._make_real_ax_tab(on_bad_date)
        res = tab.run("type(5, '12/25/2026')")
        self.assertEqual(res["status"], "error")
        self.assertIn("Invalid native date/time value", res["error"])
        self.assertFalse(tab.effect)

    def test_mid_dispatch_and_post_mutation_failures_return_outcome_uncertain(self):
        # Failure during Input.dispatchMouseEvent, Input.dispatchKeyEvent, Input.insertText.
        for fail_method, cell in (
            ("Input.dispatchMouseEvent", "click(5)"),
            ("Input.dispatchKeyEvent", "type(5, 'ab')"),
            ("Input.insertText", "type(5, 'ab')"),
        ):
            with self.subTest(fail_method=fail_method):
                def on_fail(method, params, fail_method=fail_method):
                    if method == fail_method:
                        raise TimeoutError(f"{method} timed out")
                    if method == "Runtime.callFunctionOn":
                        fn = params.get("functionDeclaration")
                        if fn == repl.ax.KIND_JS:
                            return True, {"result": {"value": {"tag": "INPUT", "type": "text"}}}
                        if fn == repl.ax.POINT_JS:
                            return True, {"result": {"value": {"x": 10, "y": 10, "covered": False}}}
                        if fn == repl.ax.MOVED_JS:
                            return True, {"result": {"value": False}}
                        if fn == repl.ax.VALUE_JS:
                            return True, {"result": {"value": "ab"}}
                    return False, None

                _, tab = self._make_real_ax_tab(on_fail)
                res = tab.run(cell)
                self.assertEqual(res["status"], "outcome_uncertain")
                self.assertTrue(tab.effect)

        # DOM.focus sets effect immediately before dispatch.
        _, tab = self._make_real_ax_tab(lambda m, p: (_ for _ in ()).throw(RuntimeError("disconnect")) if m == "DOM.focus" else (False, None))
        with self.assertRaises(RuntimeError):
            tab._ax_cdp("DOM.focus", backendNodeId=5)
        self.assertTrue(tab.effect)

        # Transport/timeout failure during SELECT_JS and DATE_JS sets effect and returns outcome_uncertain.
        for tag, input_type, script in (
            ("SELECT", "select-one", repl.ax.SELECT_JS),
            ("INPUT", "date", repl.ax.DATE_JS),
        ):
            with self.subTest(transport_fail=tag):
                def on_transport_fail(method, params, tag=tag, input_type=input_type, script=script):
                    if method == "Runtime.callFunctionOn":
                        fn = params.get("functionDeclaration")
                        if fn == repl.ax.KIND_JS:
                            return True, {"result": {"value": {"tag": tag, "type": input_type}}}
                        if fn == script:
                            raise TimeoutError("browser disconnected mid-mutation")
                    return False, None

                _, tab = self._make_real_ax_tab(on_transport_fail)
                res = tab.run("type(5, '2026-01-01')")
                self.assertEqual(res["status"], "outcome_uncertain")
                self.assertTrue(tab.effect)

        # Failure during settle() after SELECT_JS or click() returns outcome_uncertain.
        for cell, kind in (("click(5)", None), ("type(5, 'Earth')", {"tag": "SELECT", "type": "select-one"})):
            with self.subTest(settle_fail=cell):
                def on_ok(method, params, kind=kind):
                    if method == "Runtime.callFunctionOn":
                        fn = params.get("functionDeclaration")
                        if fn == repl.ax.KIND_JS:
                            return True, {"result": {"value": kind}}
                        if fn == repl.ax.SELECT_JS:
                            return True, {"result": {"value": "Earth"}}
                        if fn == repl.ax.POINT_JS:
                            return True, {"result": {"value": {"x": 10, "y": 10, "covered": False}}}
                    return False, None

                _, tab = self._make_real_ax_tab(on_ok)
                tab.ax.settle = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("settle boom"))
                res = tab.run(cell)
                self.assertEqual(res["status"], "outcome_uncertain")
                self.assertTrue(tab.effect)

        # Exception after a successful click() returns outcome_uncertain.
        def on_click_ok(method, params):
            if method == "Runtime.callFunctionOn" and params.get("functionDeclaration") == repl.ax.POINT_JS:
                return True, {"result": {"value": {"x": 10, "y": 10, "covered": False}}}
            return False, None

        _, tab = self._make_real_ax_tab(on_click_ok)
        tab.ax.settle = lambda *a, **kw: {"why": "quiet", "ms": 0, "pending": 0}
        res = tab.run("click(5)\nraise RuntimeError('after click')")
        self.assertEqual(res["status"], "outcome_uncertain")
        self.assertTrue(tab.effect)

    def test_multi_step_cell_preserves_effect_when_later_action_fails_pre_dispatch(self):
        def on_cdp(method, params):
            if method == "Runtime.callFunctionOn":
                fn = params.get("functionDeclaration")
                obj = params.get("objectId")
                if fn == repl.ax.POINT_JS:
                    if obj == "obj-1":
                        return True, {"result": {"value": {"x": 10, "y": 10, "covered": False}}}
                    return True, {"exceptionDetails": {"exception": {"description": "Error: Target hidden"}}}
                if fn == repl.DRAWN_JS:
                    return True, {"result": {"value": None}}
                if fn == repl.ax.KIND_JS:
                    return True, {"result": {"value": {"tag": "SELECT", "type": "select-one"}}}
                if fn == repl.ax.SELECT_JS:
                    return True, {"exceptionDetails": {"exception": {"description": 'Error: no option "Nope". Options: Yes'}}}
            return False, None

        for second in ("click(2)", "type(2, 123)", "type(2, 'Nope')"):
            with self.subTest(second=second):
                _, tab = self._make_real_ax_tab(on_cdp)
                tab.ax.settle = lambda *a, **kw: {"why": "quiet", "ms": 0, "pending": 0}
                res = tab.run(f"click(1)\n{second}")
                self.assertEqual(res["status"], "outcome_uncertain")
                self.assertTrue(tab.effect)


class Downloads(unittest.TestCase):
    def begin(self, frame_id, guid, url="http://127.0.0.1:8080/report.csv", filename="report.csv"):
        return {
            "method": "Browser.downloadWillBegin",
            "session_id": None,
            "params": {"frameId": frame_id, "guid": guid, "url": url, "suggestedFilename": filename},
        }

    def progress(self, guid, state="completed", received=128, total=128, file_path=None):
        params = {"guid": guid, "state": state, "receivedBytes": received, "totalBytes": total}
        if file_path is not None:
            params["filePath"] = file_path
        return {"method": "Browser.downloadProgress", "session_id": None, "params": params}

    def test_sanitize_download_filename_strips_separators_nulls_and_traversal(self):
        cases = {
            "report.csv": "report.csv",
            "../../etc/passwd": "passwd",
            "..\\..\\windows\\system32\\cmd.exe": "cmd.exe",
            "sales/2026/Q1 report.csv": "Q1 report.csv",
            "bad\x00name.csv": "badname.csv",
            "a..b.txt": "ab.txt",
            "../../../": "download",
            "...": "download",
            "": "download",
            None: "download",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                clean = repl.sanitize_download_filename(raw)
                self.assertEqual(clean, expected)
                self.assertNotIn("/", clean)
                self.assertNotIn("\\", clean)
                self.assertNotIn("\x00", clean)
                self.assertNotIn("..", clean)

    def test_browser_level_download_events_route_by_frame_and_isolate_tabs(self):
        import os
        import tempfile

        harness, router, tab1 = make_tab(self)
        tab2 = repl.Tab(router, ENDPOINT, "other-target", "other-session", ax_factory=FakeAx)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            dl_dir = Path(root) / "downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            (dl_dir / "g1").write_text("tab1-data", encoding="utf-8")
            (dl_dir / "g2").write_text("tab2-data", encoding="utf-8")
            (dl_dir / "g3").write_text("iframe-data", encoding="utf-8")

            harness.events = [
                {"method": "Page.frameAttached", "session_id": "owned-session", "params": {"frameId": "child-frame-1", "parentFrameId": "owned-target"}},
                self.begin("owned-target", "g1", filename="report.csv"),
                self.begin("other-target", "g2", filename="report.csv"),
                self.begin("child-frame-1", "g3", filename="nested.txt"),
                self.begin("stranger-target", "g-stranger", filename="leak.txt"),
                self.progress("g1", state="completed", received=9, total=9),
                self.progress("g2", state="completed", received=9, total=9),
                self.progress("g3", state="completed", received=11, total=11),
                self.progress("g-stranger", state="completed", received=4, total=4),
            ]
            router.pump()

            r1 = tab1.run("downloads()")
            r2 = tab2.run("downloads()")
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r2["status"], "ok")
            self.assertIn("[download completed] report.csv -> ", r1["output"])
            self.assertIn("[download completed] nested.txt -> ", r1["output"])
            self.assertNotIn("leak.txt", r1["output"])
            self.assertNotIn("nested.txt", r2["output"])

            # Reports are flushed once.
            r1_again = tab1.run("1")
            self.assertNotIn("[download completed]", r1_again["output"])

            d1 = tab1.namespace["downloads"]()
            d2 = tab2.namespace["downloads"]()
            self.assertEqual([d["guid"] for d in d1], ["g1", "g3"])
            self.assertEqual([d["guid"] for d in d2], ["g2"])
            self.assertNotEqual(d1[0]["path"], d2[0]["path"], "same suggestedFilename across tabs must not collide")
            self.assertEqual(Path(d1[0]["path"]).read_text(encoding="utf-8"), "tab1-data")
            self.assertEqual(Path(d2[0]["path"]).read_text(encoding="utf-8"), "tab2-data")
            self.assertEqual(Path(d1[1]["path"]).read_text(encoding="utf-8"), "iframe-data")
            self.assertEqual(Path(d1[0]["path"]).parent.resolve(), dl_dir.resolve())
            self.assertEqual(Path(d2[0]["path"]).parent.resolve(), dl_dir.resolve())

    def test_wait_for_download_returns_metadata_filters_filename_and_times_out(self):
        import os
        import tempfile

        harness, router, tab = make_tab(self)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            dl_dir = Path(root) / "downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            (dl_dir / "g-a").write_text("a,b\n1,2\n", encoding="utf-8")
            (dl_dir / "g-b").write_text("hello", encoding="utf-8")

            harness.events = [
                self.begin("owned-target", "g-a", url="http://127.0.0.1:8080/a.csv", filename="../../a.csv"),
                self.progress("g-a", state="inProgress", received=4, total=8),
                self.progress("g-a", state="completed", received=8, total=8),
                self.begin("owned-target", "g-b", url="http://127.0.0.1:8080/b.txt", filename="b.txt"),
                self.progress("g-b", state="canceled", received=0, total=5),
            ]
            res = tab.run("d = wait_for_download(timeout=1.0, filename='a.csv')\nd")
            self.assertEqual(res["status"], "ok")
            dl = tab.namespace["d"]
            self.assertEqual(dl["guid"], "g-a")
            self.assertEqual(dl["state"], "completed")
            self.assertEqual(dl["receivedBytes"], 8)
            self.assertEqual(dl["totalBytes"], 8)
            self.assertEqual(dl["url"], "http://127.0.0.1:8080/a.csv")
            self.assertEqual(Path(dl["path"]).name, "a.csv")
            self.assertEqual(Path(dl["path"]).parent.resolve(), dl_dir.resolve())
            self.assertEqual(Path(dl["path"]).read_text(encoding="utf-8"), "a,b\n1,2\n")
            self.assertIn("[download completed]", res["output"])
            self.assertIn("[download canceled] b.txt", res["output"])

            canceled = tab.namespace["downloads"](state="canceled")
            self.assertEqual([c["guid"] for c in canceled], ["g-b"])
            self.assertEqual(tab.namespace["downloads"](state="inProgress"), [])

            # Unconsumed canceled download raises RuntimeError immediately and is then consumed.
            canceled_wait = tab.run("wait_for_download(timeout=0.5)")
            self.assertEqual(canceled_wait["status"], "error")
            self.assertIn("RuntimeError", canceled_wait["error"])
            self.assertIn("b.txt", canceled_wait["error"])

            # Already-returned and already-handled downloads are not returned again; waiting times out cleanly.
            timed_out = tab.run("wait_for_download(timeout=0.05)")
            self.assertEqual(timed_out["status"], "error")
            self.assertIn("TimeoutError", timed_out["error"])

    def test_wait_for_download_refuses_remote_away_tab_and_guard_still_blocks_browser_cdp(self):
        _, _, away_tab = make_tab(self, away=True)
        res = away_tab.run("wait_for_download(timeout=0.1)")
        self.assertEqual(res["status"], "error")
        self.assertIn("ValueError", res["error"])
        self.assertIn("disk", res["error"].lower())

        harness, _, local_tab = make_tab(self)
        blocked = local_tab.run("cdp('Browser.setDownloadBehavior', behavior='allow', downloadPath='/tmp')")
        self.assertEqual(blocked["status"], "error")
        self.assertIn("refused", blocked["error"].lower())
        self.assertEqual(set(harness.methods()) - {"Target.getTargetInfo"}, set())

    def test_duplicate_completion_events_finalize_once_and_failure_clears_guard(self):
        import os
        import tempfile

        harness, router, tab = make_tab(self)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            dl_dir = Path(root) / "downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            (dl_dir / "g-dup").write_text("dup-data", encoding="utf-8")
            (dl_dir / "g-fail").write_text("retry-data", encoding="utf-8")

            orig_finalize = tab._finalize_download
            calls = []

            def counting_finalize(guid, suggested_filename, file_path=None, claimed=None):
                calls.append(guid)
                return orig_finalize(guid, suggested_filename, file_path=file_path, claimed=claimed)

            with patch.object(tab, "_finalize_download", counting_finalize):
                harness.events = [
                    self.begin("owned-target", "g-dup", filename="dup.csv"),
                    self.progress("g-dup", state="completed", received=8, total=8),
                    self.progress("g-dup", state="completed", received=8, total=8),
                ]
                router.pump()
                # A follow-up duplicate completion event must also be ignored.
                harness.events = [self.progress("g-dup", state="completed", received=8, total=8)]
                router.pump()
            self.assertEqual(calls, ["g-dup"])

            # Cross-device move failure must clear _finalizing_downloads in finally and not mark completed.
            with patch("repl.os.replace", side_effect=OSError("EXDEV")), patch("repl.shutil.move", side_effect=OSError("disk full")):
                harness.events = [
                    self.begin("owned-target", "g-fail", filename="retry.csv"),
                    self.progress("g-fail", state="completed", received=10, total=10),
                ]
                with self.assertRaises(OSError):
                    router.pump()
            with tab.lock:
                self.assertNotIn("g-fail", tab._finalizing_downloads)
                self.assertNotEqual(tab.download_entries["g-fail"]["state"], "completed")
                self.assertIsNone(tab.download_entries["g-fail"]["path"])

            # Re-registering ownership or sending a session-scoped retry succeeds cleanly.
            harness.events = [
                {"method": "Page.downloadProgress", "session_id": "owned-session", "params": {"guid": "g-fail", "state": "completed", "receivedBytes": 10, "totalBytes": 10}},
            ]
            router.pump()
            entry = next(d for d in tab.namespace["downloads"]() if d["guid"] == "g-fail")
            self.assertEqual(entry["state"], "completed")
            self.assertEqual(Path(entry["path"]).read_text(encoding="utf-8"), "retry-data")

    def test_one_failed_finalization_does_not_strand_the_next_download(self):
        import os
        import tempfile

        harness, router, tab = make_tab(self)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            def finalize(guid, suggested_filename, file_path=None, claimed=None):
                if guid == "g-bad":
                    raise OSError("disk full")
                return str(Path(root) / suggested_filename)

            with patch.object(tab, "_finalize_download", finalize):
                harness.events = [
                    self.begin("owned-target", "g-bad", filename="bad.csv"),
                    self.begin("owned-target", "g-good", filename="good.csv"),
                    self.progress("g-bad", state="completed", received=1, total=1),
                    self.progress("g-good", state="completed", received=1, total=1),
                ]
                with self.assertRaises(OSError):
                    router.pump()
            self.assertEqual(tab.download_entries["g-good"]["state"], "completed")
            self.assertEqual(tab._finalizing_downloads, set())

    def test_unique_download_path_indexes_counters_and_handles_external_collisions(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root).resolve()

            p0 = repl._unique_download_path(root_path, "report.csv")
            self.assertEqual(p0, root_path / "report.csv")
            p0.write_text("0", encoding="utf-8")

            p1 = repl._unique_download_path(root_path, "report.csv")
            self.assertEqual(p1, root_path / "report-1.csv")
            p1.write_text("1", encoding="utf-8")

            # External process creates report-2.csv and report-3.csv; counter must advance past them.
            (root_path / "report-2.csv").write_text("ext2", encoding="utf-8")
            (root_path / "report-3.csv").write_text("ext3", encoding="utf-8")
            p4 = repl._unique_download_path(root_path, "report.csv")
            self.assertEqual(p4, root_path / "report-4.csv")
            self.assertEqual(p4.parent, root_path)
            p4.write_text("4", encoding="utf-8")

            # Cold-cache high-water-mark discovery via a single os.scandir call.
            key = (str(root_path), "report", ".csv")
            repl._DOWNLOAD_NEXT_COUNTER.pop(key, None)
            (root_path / "report-20.csv").write_text("ext20", encoding="utf-8")
            orig_scandir = os.scandir
            scandir_calls = 0

            def counting_scandir(path="."):
                nonlocal scandir_calls
                scandir_calls += 1
                return orig_scandir(path)

            with patch("repl.os.scandir", side_effect=counting_scandir):
                p21 = repl._unique_download_path(root_path, "report.csv")
                p21.write_text("21", encoding="utf-8")
                p22 = repl._unique_download_path(root_path, "report.csv")
                p22.write_text("22", encoding="utf-8")
            self.assertEqual(p21, root_path / "report-21.csv")
            self.assertEqual(p22, root_path / "report-22.csv")
            self.assertEqual(scandir_calls, 1, "os.scandir should run once per key on first collision")

            # O(1) amortized probing across 200 duplicate filenames.
            orig_lexists = os.path.lexists
            lexists_calls = 0
            scandir_calls = 0

            def counting_lexists(path):
                nonlocal lexists_calls
                lexists_calls += 1
                return orig_lexists(path)

            with patch("repl.os.scandir", side_effect=counting_scandir), patch("repl.os.path.lexists", side_effect=counting_lexists):
                seen = set()
                for _ in range(200):
                    candidate = repl._unique_download_path(root_path, "scale.csv")
                    self.assertEqual(candidate.parent, root_path)
                    self.assertNotIn(candidate, seen)
                    seen.add(candidate)
                    candidate.write_text("x", encoding="utf-8")
            self.assertEqual(scandir_calls, 1)
            self.assertLessEqual(lexists_calls, 200 * 3, "probing must stay O(1) amortized per call")

    def test_wait_for_download_fails_immediately_on_cancel_and_does_not_poison_later_waits(self):
        import os
        import tempfile
        import time

        harness, router, tab = make_tab(self)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            dl_dir = Path(root) / "downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            (dl_dir / "g-next").write_text("ok", encoding="utf-8")

            harness.events = [
                self.begin("owned-target", "g-cancel", filename="broken.csv"),
                self.progress("g-cancel", state="inProgress", received=10, total=100),
            ]
            orig_pump = router.pump
            pumps = 0

            def pump_with_cancel():
                nonlocal pumps
                pumps += 1
                if pumps == 2:
                    harness.events = [self.progress("g-cancel", state="canceled", received=10, total=100)]
                return orig_pump()

            started = time.monotonic()
            with patch.object(router, "pump", side_effect=pump_with_cancel):
                res = tab.run("kept_var = 42\nwait_for_download(timeout=5.0)")
            elapsed = time.monotonic() - started
            self.assertEqual(res["status"], "error")
            self.assertIn("RuntimeError", res["error"])
            self.assertIn("broken.csv", res["error"])
            self.assertLess(elapsed, 0.5, "canceled download must fail within one poll cycle, not wait for timeout")
            self.assertEqual(tab.namespace["kept_var"], 42)

            # A later unrelated download succeeds without tripping on the prior cancellation.
            harness.events = [
                self.begin("owned-target", "g-next", filename="good.csv"),
                self.progress("g-next", state="completed", received=2, total=2),
            ]
            ok = tab.run("res = wait_for_download(timeout=1.0)\nres")
            self.assertEqual(ok["status"], "ok")
            self.assertEqual(tab.namespace["res"]["guid"], "g-next")
            self.assertEqual(tab.namespace["res"]["state"], "completed")

    def test_wait_for_download_clamps_to_tab_deadline_and_preserves_repl_state(self):
        import time

        _, _, tab = make_tab(self)
        tab.run("saved = 'still here'")
        started = time.monotonic()
        tab.deadline = started + 0.08
        res = tab.run("wait_for_download(timeout=30.0)")
        elapsed = time.monotonic() - started
        self.assertEqual(res["status"], "error")
        self.assertIn("TimeoutError", res["error"])
        self.assertLess(elapsed, 0.5, "wait_for_download must stop at tab.deadline instead of waiting 30s")
        self.assertEqual(tab.run("saved")["output"], "'still here'\n")

    def test_downloads_refuses_away_and_non_capturing_tabs_with_same_guidance(self):
        _, _, away_tab = make_tab(self, away=True)
        away_dl = away_tab.run("downloads()")
        away_wait = away_tab.run("wait_for_download(timeout=0.1)")
        self.assertEqual(away_dl["status"], "error")
        self.assertIn("ValueError", away_dl["error"])
        self.assertEqual(away_dl["error"], away_wait["error"])

        _, _, non_cap_tab = make_tab(self, captures_downloads=False)
        non_cap_dl = non_cap_tab.run("downloads()")
        non_cap_wait = non_cap_tab.run("wait_for_download(timeout=0.1)")
        self.assertEqual(non_cap_dl["status"], "error")
        self.assertIn("ValueError", non_cap_dl["error"])
        self.assertEqual(non_cap_dl["error"], non_cap_wait["error"])

    def test_missing_source_file_marks_download_failed_with_no_path(self):
        import os
        import tempfile

        harness, router, tab = make_tab(self)
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": root}):
            self.assertIsNone(tab._finalize_download("g-missing", "ghost.csv", file_path=str(Path(root) / "nope.csv")))

            harness.events = [
                self.begin("owned-target", "g-missing", filename="ghost.csv"),
                self.progress("g-missing", state="completed", received=12, total=12, file_path=str(Path(root) / "nope.csv")),
            ]
            router.pump()

            failed = tab.namespace["downloads"](state="failed")
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["guid"], "g-missing")
            self.assertEqual(failed[0]["state"], "failed")
            self.assertIsNone(failed[0]["path"])

            wait_res = tab.run("wait_for_download(timeout=1.0)")
            self.assertEqual(wait_res["status"], "error")
            self.assertIn("RuntimeError", wait_res["error"])
            self.assertIn("ghost.csv", wait_res["error"])
            self.assertIn("[download failed] ghost.csv", wait_res["output"])
            self.assertNotIn("[download completed]", wait_res["output"])

            # Handled failed download is consumed and does not break later waits.
            later = tab.run("wait_for_download(timeout=0.05)")
            self.assertEqual(later["status"], "error")
            self.assertIn("TimeoutError", later["error"])


class Tracing(unittest.TestCase):
    def _mock_trace_socket(self, events=None, refuse_start=None):
        import json
        import queue

        payload = json.dumps({"traceEvents": events or [
            {"name": "navigationStart", "ph": "R", "ts": 1_000_000, "args": {"frame": "F1", "data": {"isLoadingMainFrame": True, "navigationId": "n1"}}},
            {"name": "firstContentfulPaint", "ph": "R", "ts": 1_100_000, "args": {"frame": "F1", "data": {"navigationId": "n1", "isOutermostMainFrame": True}}},
            {"name": "largestContentfulPaint::Candidate", "ph": "R", "ts": 1_250_000, "args": {"frame": "F1", "data": {"navigationId": "n1", "candidateIndex": 1, "isOutermostMainFrame": True}}},
        ]})

        class MockSocket:
            def __init__(self):
                self.incoming = queue.Queue()
                self.sent = []
                self.closed = False

            def send(self, raw):
                msg = json.loads(raw)
                self.sent.append(msg)
                method = msg["method"]
                if method == "Target.attachToTarget":
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {"sessionId": "trace-sess"}}))
                elif method == "Tracing.start":
                    if refuse_start:
                        self.incoming.put(json.dumps({"id": msg["id"], "error": refuse_start}))
                    else:
                        self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))
                elif method == "Tracing.end":
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))
                    self.incoming.put(json.dumps({
                        "method": "Tracing.tracingComplete",
                        "sessionId": "trace-sess",
                        "params": {"stream": "io-1", "dataLossOccurred": False},
                    }))
                elif method == "IO.read":
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {"data": payload, "eof": True}}))
                else:
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))

            def __iter__(self):
                while True:
                    item = self.incoming.get()
                    if item is None:
                        return
                    yield item

            def close(self):
                self.closed = True
                self.incoming.put(None)

        return MockSocket()

    def test_trace_requires_ws_url_and_prevents_duplicate_start(self):
        _, _, no_ws_tab = make_tab(self, ws_url=None)
        self.addCleanup(no_ws_tab.close)
        err = no_ws_tab.run("trace_start()")
        self.assertEqual(err["status"], "error")
        self.assertIn("WebSocket", err["error"])

        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        socket = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket):
            started = tab.run("import json\nprint(json.dumps(trace_start()))")
            self.assertEqual(started["status"], "ok")
            self.assertIn("tracing", tab.overrides())
            dup = tab.run("trace_start()")
            self.assertEqual(dup["status"], "error")
            self.assertIn("already active", dup["error"])

    def test_trace_start_reload_and_stop_returns_web_vitals_and_prints_path(self):
        import json
        import os
        import tempfile

        helpers, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        socket = self._mock_trace_socket()
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": home}), patch("websockets.sync.client.connect", return_value=socket):
                res = tab.run("import json\nsummary = trace_start(reload=True, ignore_cache=True, auto_stop=True)\nprint('JSON:' + json.dumps(summary))")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("[trace] ", res["output"])
            json_line = [line for line in res["output"].splitlines() if line.startswith("JSON:")][0][5:]
            summary = json.loads(json_line)
            self.assertTrue(Path(summary["path"]).is_file())
            self.assertEqual(summary["webVitals"]["fcp_ms"], 100.0)
            self.assertEqual(summary["webVitals"]["lcp_ms"], 250.0)
            self.assertIn("longTasks", summary)
            self.assertNotIn("tracing", tab.overrides())
            reload_calls = [call for call in helpers.calls if call[0] == "Page.reload"]
            self.assertEqual(len(reload_calls), 1)
            self.assertTrue(reload_calls[0][2].get("ignoreCache"))

    def test_trace_join_and_close_teardown_active_recorder(self):
        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        socket1 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket1):
            self.assertEqual(tab.run("trace_start()")["status"], "ok")
        self.assertIn("tracing", tab.overrides())
        tab.join("session-2")
        self.assertTrue(socket1.closed)
        self.assertIsNone(tab.tracer)
        self.assertIn("tracing", tab.take_cleared())

        socket2 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket2):
            self.assertEqual(tab.run("trace_start()")["status"], "ok")
        tab.close()
        self.assertTrue(socket2.closed)
        self.assertIsNone(tab.tracer)

    def test_close_cleans_up_even_when_stop_tracer_raises(self):
        _, router, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")

        class BrokenTracer:
            def close(self, deadline=None):
                raise RuntimeError("tracer teardown failed")

        tab.tracer = BrokenTracer()
        self.assertIn("tracing", tab.overrides())
        dup = tab.run("trace_start()")
        self.assertEqual(dup["status"], "error")
        self.assertIn("already active", dup["error"])
        with self.assertRaisesRegex(RuntimeError, "tracer teardown failed"):
            tab.close()
        self.assertIsNone(tab.tracer)
        self.assertIsNone(router.get(tab.session))

    def test_trace_timeout_marks_override_inactive_and_allows_restart(self):
        import json
        import os
        import tempfile
        import time

        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        socket1 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket1):
            started = tab.run("trace_start(max_duration_s=0.5)")
            self.assertEqual(started["status"], "ok", started)
        self.assertIn("tracing", tab.overrides())

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not tab.tracer.status()["timedOut"]:
            time.sleep(0.02)

        status_res = tab.run("import json\nprint(json.dumps(trace_status()))")
        self.assertEqual(status_res["status"], "ok", status_res)
        status = json.loads(status_res["output"].strip())
        self.assertFalse(status["active"])
        self.assertTrue(status["timedOut"])
        self.assertIn("max_duration_s", status["error"])
        self.assertNotIn("tracing", tab.overrides())

        socket2 = self._mock_trace_socket()
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": home}), patch("websockets.sync.client.connect", return_value=socket2):
                restarted = tab.run("import json\nprint(json.dumps(trace_start()))")
                self.assertEqual(restarted["status"], "ok", restarted)
                self.assertTrue(socket1.closed)
                self.assertIn("tracing", tab.overrides())
                stopped = tab.run("trace_stop()")
                self.assertEqual(stopped["status"], "ok", stopped)
        self.assertNotIn("tracing", tab.overrides())

        socket3 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket3):
            started3 = tab.run("trace_start(max_duration_s=0.5)")
            self.assertEqual(started3["status"], "ok", started3)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not tab.tracer.status()["timedOut"]:
            time.sleep(0.02)
        self.assertNotIn("tracing", tab.overrides())
        tab.join("session-2")
        self.assertIsNone(tab.tracer)
        self.assertNotIn("tracing", tab.take_cleared())

        socket4 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket4):
            started4 = tab.run("trace_start(max_duration_s=0.5)")
            self.assertEqual(started4["status"], "ok", started4)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not tab.tracer.status()["timedOut"]:
            time.sleep(0.02)
        stop_err = tab.run("trace_stop()")
        self.assertEqual(stop_err["status"], "error")
        self.assertIn("RuntimeError", stop_err["error"])
        self.assertIsNone(tab.tracer)

    def test_trace_detach_marks_override_inactive_and_allows_restart(self):
        import json
        import time

        _, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)
        socket1 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket1):
            self.assertEqual(tab.run("trace_start()")["status"], "ok")
        self.assertIn("tracing", tab.overrides())

        socket1.incoming.put(json.dumps({
            "method": "Target.detachedFromTarget",
            "params": {"sessionId": "trace-sess"},
        }))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and tab.tracer.status()["active"]:
            time.sleep(0.01)

        status_res = tab.run("import json\nprint(json.dumps(trace_status()))")
        self.assertEqual(status_res["status"], "ok", status_res)
        status = json.loads(status_res["output"].strip())
        self.assertFalse(status["active"])
        self.assertFalse(status["timedOut"])
        self.assertIn("detached", status["error"].lower())
        self.assertNotIn("tracing", tab.overrides())

        socket2 = self._mock_trace_socket()
        with patch("websockets.sync.client.connect", return_value=socket2):
            restarted = tab.run("import json\nprint(json.dumps(trace_start()))")
        self.assertEqual(restarted["status"], "ok", restarted)
        self.assertTrue(socket1.closed)
        self.assertIn("tracing", tab.overrides())

        socket2.incoming.put(json.dumps({
            "method": "Target.detachedFromTarget",
            "params": {"sessionId": "trace-sess"},
        }))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and tab.tracer.status()["active"]:
            time.sleep(0.01)
        self.assertNotIn("tracing", tab.overrides())
        tab.join("session-2")
        self.assertIsNone(tab.tracer)
        self.assertNotIn("tracing", tab.take_cleared())


class OopifRouting(unittest.TestCase):
    def _make_real_ax_tab(self):
        harness = Harness(self)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session")
        self.addCleanup(tab.close)
        return harness, router, tab

    def test_router_attaches_iframe_only_enables_domains_caps_depth_and_detaches_cascading(self):
        harness, router, tab = self._make_real_ax_tab()
        harness.events.extend([
            {
                "method": "Target.attachedToTarget",
                "session_id": "owned-session",
                "params": {"sessionId": "sw-1", "targetInfo": {"targetId": "sw-t", "type": "service_worker", "url": "https://a.test/sw.js"}},
            },
            {
                "method": "Target.attachedToTarget",
                "session_id": "owned-session",
                "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/form"}},
            },
            {
                "method": "Target.attachedToTarget",
                "session_id": "child-1",
                "params": {"sessionId": "child-2", "targetInfo": {"targetId": "frame-2", "type": "iframe", "url": "https://nested.test/w"}},
            },
        ])
        router.pump()
        self.assertIsNone(router.get("sw-1"), "service_worker targets are ignored")
        self.assertIs(router.get("child-1"), tab)
        self.assertIs(router.get("child-2"), tab)
        self.assertEqual(router.snapshot(), [tab], "snapshot returns unique top-level tabs only")
        for sid in ("child-1", "child-2"):
            enabled = {m for m, s, _ in harness.calls if s == sid}
            self.assertTrue({"Page.enable", "Network.enable", "DOM.enable", "Runtime.enable"} <= enabled)

        # Depth limit: attaching beyond MAX_IFRAME_DEPTH detaches excess child instead of registering it.
        parent = "child-2"
        for d in range(3, repl.MAX_IFRAME_DEPTH + 1):
            sid = f"child-{d}"
            harness.events.append({
                "method": "Target.attachedToTarget",
                "session_id": parent,
                "params": {"sessionId": sid, "targetInfo": {"targetId": f"frame-{d}", "type": "iframe", "url": f"https://d{d}.test/"}},
            })
            router.pump()
            self.assertIs(router.get(sid), tab)
            parent = sid
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": parent,
            "params": {"sessionId": "too-deep", "targetInfo": {"targetId": "frame-deep", "type": "iframe", "url": "https://deep.test/"}},
        })
        router.pump()
        self.assertIsNone(router.get("too-deep"))
        self.assertIn(("Target.detachFromTarget", None, {"sessionId": "too-deep"}), harness.calls)

        # Detaching child-1 cascades to child-2 and deeper descendants.
        harness.events.append({"method": "Target.detachedFromTarget", "session_id": "owned-session", "params": {"sessionId": "child-1"}})
        router.pump()
        self.assertIsNone(router.get("child-1"))
        self.assertIsNone(router.get("child-2"))
        self.assertEqual(tab.child_sessions_snapshot(), [])

    def test_join_and_close_clean_up_child_sessions_and_stale_id_mappings(self):
        harness, router, tab = self._make_real_ax_tab()
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()
        self.assertIs(router.get("child-1"), tab)
        tab.ax._node_map[1_000_005] = ("child-1", 5)
        tab.ax.last[1_000_005] = ("button", "Pay")

        tab.join("owned-session-2")
        self.assertIsNone(router.get("owned-session"))
        self.assertIsNone(router.get("child-1"))
        self.assertIs(router.get("owned-session-2"), tab)
        self.assertEqual(tab.child_sessions_snapshot(), [])
        self.assertEqual(tab.ax._node_map, {})
        self.assertEqual(tab.ax.last, {})

        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session-2",
            "params": {"sessionId": "child-9", "targetInfo": {"targetId": "frame-9", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()
        self.assertIs(router.get("child-9"), tab)
        tab.close()
        self.assertIsNone(router.get("owned-session-2"))
        self.assertIsNone(router.get("child-9"))
        self.assertEqual(tab.child_sessions_snapshot(), [])

    def test_collision_free_ids_action_routing_coordinate_translation_and_guard(self):
        import tempfile
        harness, router, tab = self._make_real_ax_tab()
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()

        main_nodes = [
            {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
            {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "HostBtn"}, "backendDOMNodeId": 5},
        ]
        child_nodes = [
            {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
            {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "PayBtn"}, "backendDOMNodeId": 5},
        ]

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/checkout"}}
            if method == "Page.getFrameTree":
                if session_id == "child-1":
                    return {"frameTree": {"frame": {"id": "frame-1", "url": "https://pay.test/"}, "childFrames": []}}
                return {"frameTree": {"frame": {"id": "owned-target", "url": "http://127.0.0.1:8080/checkout"}, "childFrames": []}}
            if method == "Accessibility.getFullAXTree":
                return {"nodes": child_nodes if session_id == "child-1" else main_nodes}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if expr == "[innerWidth, innerHeight]":
                    return {"result": {"value": [300, 300]}}
                if "w.__buObs" in expr:
                    return {"result": {"value": {"idle": 500, "ready": "complete", "url": "http://127.0.0.1:8080/checkout", "title": "Checkout", "n": 1, "doc": 0.1 if session_id != "child-1" else 0.2, "files": False}}}
                if "createTreeWalker" in expr:
                    return {"result": {"value": "paybtn" if session_id == "child-1" else "hostbtn"}}
                return {"result": {"value": None}}
            if method == "DOM.getFrameOwner":
                return {"backendNodeId": 77}
            if method == "DOM.getBoxModel":
                return {"model": {"content": [100, 200, 400, 200, 400, 500, 100, 500]}}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": f"obj-{session_id}-{params.get('backendNodeId')}"}}
            if method == "DOM.getContentQuads":
                return {"quads": [[10, 20, 60, 20, 60, 50, 10, 50]]}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 50, "clientWidth": 800, "clientHeight": 600}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": {"x": 30, "y": 40, "covered": False}}}
            return {}

        harness.cdp = fake_cdp
        with patch.object(harness.helpers, "cdp", fake_cdp):
            st = str(tab.ax.state(max=5000))
            self.assertIn('[5] button "HostBtn"', st)
            self.assertIn('--- frame https://pay.test/ ---', st)
            self.assertIn('[1000005] button "PayBtn"', st)
            self.assertEqual(tab._resolve_node(5), ("owned-session", 5))
            self.assertEqual(tab._resolve_node(1_000_005), ("child-1", 5))

            point = tab.ax._point(1_000_005)
            self.assertEqual((point["x"], point["y"]), (130.0, 240.0))

            box = tab._element_box(id=1_000_005)
            self.assertEqual(box, (110.0, 270.0, 50.0, 30.0))

            with tempfile.NamedTemporaryFile() as tmp:
                res = tab.run(f"upload(1000005, {tmp.name!r})")
                self.assertEqual(res["status"], "ok")
                upload_calls = [c for c in harness.calls if c[0] == "DOM.setFileInputFiles"]
                self.assertEqual(len(upload_calls), 1)
                self.assertEqual(upload_calls[0][1], "child-1")
                self.assertEqual(upload_calls[0][2]["backendNodeId"], 5)

            # Tab._guard still blocks Target.* (except Target.getTargetInfo) and Browser.* from user cells.
            for blocked in ("Target.setAutoAttach", "Target.attachToTarget", "Browser.getVersion"):
                refused = tab.run(f"cdp({blocked!r})")
                self.assertEqual(refused["status"], "error")
                self.assertIn("refused", refused["error"])

    def test_probe_and_settle_track_child_mutations_and_network(self):
        harness, router, tab = self._make_real_ax_tab()
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()
        child_n = [0]

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate":
                if session_id == "child-1":
                    return {"result": {"value": {"idle": 500, "ready": "complete", "url": "https://pay.test/", "title": "", "n": child_n[0], "doc": 0.2, "files": False}}}
                return {"result": {"value": {"idle": 500, "ready": "complete", "url": "http://127.0.0.1/", "title": "Host", "n": 0, "doc": 0.1, "files": False}}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            before = tab.ax._probe()
            child_n[0] = 1
            after = tab.ax._probe()
            self.assertEqual(tab.ax._change(before, after), "page changed")

            # In-flight network request on child-1 is observed via Router -> Tab -> AxHelpers.
            harness.events.append({
                "method": "Network.requestWillBeSent",
                "session_id": "child-1",
                "params": {"requestId": "child-req-1", "type": "XHR", "request": {"url": "https://pay.test/api", "method": "POST"}},
            })
            router.pump()
            self.assertIn("child-req-1", tab.ax.inflight.get("child-1", {}))
            harness.events.append({
                "method": "Network.loadingFinished",
                "session_id": "child-1",
                "params": {"requestId": "child-req-1"},
            })
            router.pump()
            self.assertNotIn("child-req-1", tab.ax.inflight.get("child-1", {}))


class WaitHelpers(unittest.TestCase):
    def test_wait_for_clamps_to_tab_deadline_and_preserves_repl_state(self):
        import time

        harness, _, tab = make_tab(self)
        tab.run("saved = 'still here'")
        started = time.monotonic()
        tab.deadline = started + 0.08
        res = tab.run("wait_for(lambda: False, timeout=30.0)")
        elapsed = time.monotonic() - started
        self.assertEqual(res["status"], "error")
        self.assertIn("TimeoutError", res["error"])
        self.assertIn("cell deadline", res["error"])
        self.assertLess(elapsed, 0.5, "wait_for must stop at tab.deadline instead of waiting 30s")
        self.assertEqual(tab.run("saved")["output"], "'still here'\n")

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate":
                return {"result": {"value": False}}
            return {}

        started = time.monotonic()
        tab.deadline = started + 0.08
        with patch.object(harness.helpers, "cdp", fake_cdp):
            text_res = tab.run("wait_for('Never appears', timeout=30.0)")
        text_elapsed = time.monotonic() - started
        self.assertEqual(text_res["status"], "error")
        self.assertIn("TimeoutError", text_res["error"])
        self.assertIn("cell deadline", text_res["error"])
        self.assertLess(text_elapsed, 0.5, "wait_for(text) must stop at tab.deadline instead of waiting 30s")
        self.assertEqual(tab.run("saved")["output"], "'still here'\n")

    def test_wait_for_times_out_at_own_timeout_and_returns_true_when_satisfied(self):
        _, _, tab = make_tab(self)
        res = tab.run("wait_for(lambda: False, timeout=0.04)")
        self.assertEqual(res["status"], "error")
        self.assertIn("TimeoutError", res["error"])
        self.assertIn("after 0.04s", res["error"])
        self.assertNotIn("cell deadline", res["error"])

        ok = tab.run("attempts = 0\ndef ready():\n    global attempts\n    attempts += 1\n    return attempts >= 2\nwait_for(ready)")
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["output"], "True\n")

    def test_visible_exported_scans_child_iframes_and_handles_detached_or_errored_children(self):
        harness, router, tab = make_tab(self)
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://frame1.test/"}},
        })
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-2", "targetInfo": {"targetId": "frame-2", "type": "iframe", "url": "https://frame2.test/"}},
        })

        seen_calls = []
        seen_lock = threading.Lock()
        child2_has_text = False

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                with seen_lock:
                    seen_calls.append((expr, session_id, _response_timeout))
                if session_id == "owned-session":
                    return {"result": {"value": '"Main hit"' in expr}}
                if session_id == "child-1":
                    raise RuntimeError("CDP -32001: Session with given id not found.")
                if session_id == "child-2":
                    return {"result": {"value": child2_has_text and '"Child hit"' in expr}}
            return {}

        def calls_for(text):
            needle = json.dumps(text)
            with seen_lock:
                return [(sid, timeout_s) for expr, sid, timeout_s in seen_calls if needle in expr]

        with patch.object(harness.helpers, "cdp", fake_cdp):
            # Main-frame match returns True without probing child sessions.
            main_res = tab.run("visible('Main hit')")
            self.assertEqual(main_res["status"], "ok")
            self.assertEqual(main_res["output"], "True\n")
            self.assertEqual([sid for sid, _ in calls_for("Main hit")], ["owned-session"])

            # Child-frame match pumps router, skips errored child-1, and finds text in child-2 with CHILD_PROBE_TIMEOUT.
            child2_has_text = True
            child_res = tab.run("visible('Child hit')")
            self.assertEqual(child_res["status"], "ok")
            self.assertEqual(child_res["output"], "True\n")
            calls = calls_for("Child hit")
            self.assertEqual(calls[0][0], "owned-session")
            child_calls = calls[1:]
            self.assertIn("child-2", {sid for sid, _ in child_calls})
            self.assertTrue({sid for sid, _ in child_calls}.issubset({"child-1", "child-2"}))
            for _, timeout_s in child_calls:
                self.assertEqual(timeout_s, repl.CHILD_PROBE_TIMEOUT)

            # Absent everywhere returns False even when child-1 errors.
            child2_has_text = False
            miss_res = tab.run("visible('Missing hit')")
            self.assertEqual(miss_res["status"], "ok")
            self.assertEqual(miss_res["output"], "False\n")
            miss_calls = calls_for("Missing hit")
            self.assertEqual(miss_calls[0][0], "owned-session")
            self.assertEqual({sid for sid, _ in miss_calls[1:]}, {"child-1", "child-2"})
            for _, timeout_s in miss_calls[1:]:
                self.assertEqual(timeout_s, repl.CHILD_PROBE_TIMEOUT)

            # Detaching child-2 before evaluation skips it cleanly.
            harness.events.append({
                "method": "Target.detachedFromTarget",
                "session_id": "owned-session",
                "params": {"sessionId": "child-2"},
            })
            detached_res = tab.run("visible('Detached hit')")
            self.assertEqual(detached_res["status"], "ok")
            self.assertEqual(detached_res["output"], "False\n")
            self.assertEqual([sid for sid, _ in calls_for("Detached hit")], ["owned-session", "child-1"])

        # Main-frame session loss propagates instead of being swallowed.
        def lost_main_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate" and session_id == "owned-session":
                raise RuntimeError("Session with given id not found")
            return {}

        with patch.object(harness.helpers, "cdp", lost_main_cdp):
            lost_res = tab.run("visible('Anything')")
            self.assertEqual(lost_res["status"], "error")
            self.assertIn("Session with given id not found", lost_res["error"])

        # Input validation on visible().
        for bad in ("visible('')", "visible(123)"):
            res = tab.run(bad)
            self.assertEqual(res["status"], "error")
            self.assertIn("ValueError", res["error"])
        tab.close()

    def test_visible_parallel_fanout_and_short_circuit_past_hung_iframe(self):
        harness, router, tab = make_tab(self)
        self.addCleanup(tab.close)
        for idx in range(6):
            harness.events.append({
                "method": "Target.attachedToTarget",
                "session_id": "owned-session",
                "params": {
                    "sessionId": f"child-{idx}",
                    "targetInfo": {"targetId": f"frame-{idx}", "type": "iframe", "url": f"https://f{idx}.test/"},
                },
            })
        router.pump()
        for info in tab.child_sessions_snapshot():
            info["init_done"].set()

        # 6 child iframes each sleeping 0.10s: parallel fan-out finishes in ~1 wave, not 6x0.10s = 0.60s.
        def delayed_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/page"}}
            if method == "Runtime.evaluate":
                if session_id == "owned-session":
                    return {"result": {"value": False}}
                time.sleep(0.10)
                return {"result": {"value": False}}
            return {}

        with patch.object(harness.helpers, "cdp", delayed_cdp):
            started = time.monotonic()
            res = tab.run("visible('Missing everywhere')")
            elapsed = time.monotonic() - started
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["output"], "False\n")
            self.assertLess(elapsed, 0.45, f"expected parallel fan-out, took {elapsed:.3f}s")
            self.assertIsNone(tab._ax, "visible() must not initialize Tab.ax")
            self.assertIsNotNone(tab._probe_pool)

        # Fast-child short-circuiting past a hung iframe (child-0 blocks until released).
        release_hung = threading.Event()
        self.addCleanup(release_hung.set)

        def hung_and_fast_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/page"}}
            if method == "Runtime.evaluate":
                if session_id == "owned-session":
                    return {"result": {"value": False}}
                if session_id == "child-0":
                    release_hung.wait(timeout=5.0)
                    return {"result": {"value": False}}
                if session_id == "child-5":
                    return {"result": {"value": True}}
                time.sleep(0.05)
                return {"result": {"value": False}}
            return {}

        with patch.object(harness.helpers, "cdp", hung_and_fast_cdp):
            started = time.monotonic()
            res = tab.run("visible('Fast child hit')")
            elapsed = time.monotonic() - started
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["output"], "True\n")
            self.assertLess(elapsed, 1.0, f"expected fast-child short-circuit, took {elapsed:.3f}s")

        tab.close()
        self.assertIsNone(tab._probe_pool)

    def test_wait_for_clamps_child_probe_and_init_deadlines_and_gone_mode_times_out(self):
        harness, router, tab = make_tab(self)
        self.addCleanup(tab.close)
        for sid, tid in (("child-slow", "frame-slow"), ("child-fast", "frame-fast")):
            harness.events.append({
                "method": "Target.attachedToTarget",
                "session_id": "owned-session",
                "params": {
                    "sessionId": sid,
                    "targetInfo": {"targetId": tid, "type": "iframe", "url": f"https://{tid}.test/"},
                },
            })
        router.pump()
        for info in tab.child_sessions_snapshot():
            info["init_done"].set()

        seen_timeouts = []
        lock = threading.Lock()

        def slow_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "http://127.0.0.1:8080/page"}}
            if method == "Runtime.evaluate":
                if session_id == "owned-session":
                    return {"result": {"value": False}}
                with lock:
                    seen_timeouts.append((session_id, _response_timeout))
                if session_id == "child-slow":
                    time.sleep(_response_timeout)
                    raise TimeoutError(f"Runtime.evaluate timed out after {_response_timeout:.3f}s")
                return {"result": {"value": False}}
            return {}

        with patch.object(harness.helpers, "cdp", slow_cdp):
            # wait_for(gone=False) clamps _response_timeout to remaining timeout (~0.15s, well below 1.5s CHILD_PROBE_TIMEOUT).
            started = time.monotonic()
            res = tab.run("wait_for('Never appears', timeout=0.15)")
            elapsed = time.monotonic() - started
            self.assertEqual(res["status"], "error")
            self.assertIn("TimeoutError", res["error"])
            self.assertIn("after 0.15s", res["error"])
            self.assertLess(elapsed, 0.75, f"wait_for overshot deadline: {elapsed:.3f}s")
            child_timeouts = [t for sid, t in seen_timeouts if sid == "child-slow"]
            self.assertTrue(child_timeouts)
            self.assertTrue(all(0 < t <= 0.16 for t in child_timeouts), f"expected clamped timeouts, got {child_timeouts}")

            # wait_for(gone=True) against a slow/hung child iframe must raise TimeoutError, never return True.
            seen_timeouts.clear()
            started = time.monotonic()
            gone_res = tab.run("wait_for('Still loading', timeout=0.15, gone=True)")
            elapsed = time.monotonic() - started
            self.assertEqual(gone_res["status"], "error")
            self.assertIn("TimeoutError", gone_res["error"])
            self.assertIn("after 0.15s", gone_res["error"])
            self.assertLess(elapsed, 0.75, f"wait_for(gone=True) overshot deadline: {elapsed:.3f}s")

        # Unfinished init_done must also be clamped to wait_for's deadline and not convert to gone=True.
        for info in tab.child_sessions_snapshot():
            if info["session_id"] == "child-slow":
                info["init_done"].clear()

        with patch.object(harness.helpers, "cdp", slow_cdp):
            started = time.monotonic()
            init_res = tab.run("wait_for('Init pending', timeout=0.12, gone=True)")
            elapsed = time.monotonic() - started
            self.assertEqual(init_res["status"], "error")
            self.assertIn("TimeoutError", init_res["error"])
            self.assertLess(elapsed, 0.75, f"init_done wait overshot deadline: {elapsed:.3f}s")

    def test_wait_for_gone_mode_child_iframes_and_validation(self):
        harness, router, tab = make_tab(self)
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://frame1.test/"}},
        })
        router.pump()

        # Input validation for gone and condition.
        for bad in (
            "wait_for('ok', gone=1)",
            "wait_for('ok', gone='true')",
            "wait_for('')",
            "wait_for(123)",
        ):
            res = tab.run(bad)
            self.assertEqual(res["status"], "error")
            self.assertIn("ValueError", res["error"])

        # Callable with gone=True waits until callable becomes falsy.
        fn_gone = tab.run("left = 2\ndef busy():\n    global left\n    left -= 1\n    return left > 0\nwait_for(busy, gone=True)")
        self.assertEqual(fn_gone["status"], "ok")
        self.assertEqual(fn_gone["output"], "True\n")

        # Text with gone=True must wait until absent from both main frame and child iframe.
        child_polls = 0

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            nonlocal child_polls
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if '"Still here"' in expr:
                    return {"result": {"value": session_id == "child-1"}}
                if '"Child spinner"' in expr:
                    if session_id == "owned-session":
                        return {"result": {"value": False}}
                    if session_id == "child-1":
                        child_polls += 1
                        return {"result": {"value": child_polls < 2}}
                if '"Child appeared"' in expr:
                    if session_id == "owned-session":
                        return {"result": {"value": False}}
                    if session_id == "child-1":
                        return {"result": {"value": True}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            appear_res = tab.run("wait_for('Child appeared', timeout=1.0)")
            self.assertEqual(appear_res["status"], "ok")
            self.assertEqual(appear_res["output"], "True\n")

            gone_res = tab.run("wait_for('Child spinner', timeout=1.0, gone=True)")
            self.assertEqual(gone_res["status"], "ok")
            self.assertEqual(gone_res["output"], "True\n")
            self.assertGreaterEqual(child_polls, 2)

            timeout_res = tab.run("wait_for('Still here', timeout=0.04, gone=True)")
            self.assertEqual(timeout_res["status"], "error")
            self.assertIn("TimeoutError", timeout_res["error"])
            self.assertIn("after 0.04s", timeout_res["error"])
            self.assertIn("'Still here'", timeout_res["error"])
            self.assertIn("gone=True", timeout_res["error"])

    def test_visible_probe_uses_shadow_dom_and_iframe_matcher(self):
        harness, _, tab = make_tab(self)
        captured = []

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate":
                captured.append((session_id, params))
                return {"result": {"value": True}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.run("visible('Saved')")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["output"], "True\n")
        self.assertEqual(len(captured), 1)
        expr = captured[0][1]["expression"]
        self.assertTrue(captured[0][1]["returnByValue"])
        self.assertNotIn("document.body.innerText.includes", expr)
        for token in (
            "shadowRoot",
            "contentDocument",
            "checkVisibility",
            "contents",
            "SCRIPT",
            "STYLE",
            "NOSCRIPT",
            "TEMPLATE",
            '"Saved"',
        ):
            self.assertIn(token, expr)

    def test_wait_for_timeout_messages_include_condition_and_gone_mode(self):
        import time

        harness, _, tab = make_tab(self)

        def always_false(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate":
                return {"result": {"value": False}}
            return {}

        def always_true(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Runtime.evaluate":
                return {"result": {"value": True}}
            return {}

        with patch.object(harness.helpers, "cdp", always_false):
            appear_timeout = tab.run("wait_for('Missing', timeout=0.04)")
        self.assertEqual(appear_timeout["status"], "error")
        self.assertIn("TimeoutError", appear_timeout["error"])
        self.assertIn("'Missing'", appear_timeout["error"])
        self.assertIn("appear", appear_timeout["error"])
        self.assertNotIn("gone=True", appear_timeout["error"])

        with patch.object(harness.helpers, "cdp", always_true):
            gone_timeout = tab.run("wait_for('Still here', timeout=0.04, gone=True)")
        self.assertEqual(gone_timeout["status"], "error")
        self.assertIn("TimeoutError", gone_timeout["error"])
        self.assertIn("'Still here'", gone_timeout["error"])
        self.assertIn("disappear", gone_timeout["error"])
        self.assertIn("gone=True", gone_timeout["error"])

        fn_appear = tab.run("def ready_check():\n    return False\nwait_for(ready_check, timeout=0.04)")
        self.assertEqual(fn_appear["status"], "error")
        self.assertIn("TimeoutError", fn_appear["error"])
        self.assertIn("ready_check", fn_appear["error"])
        self.assertNotIn("gone=True", fn_appear["error"])

        fn_gone = tab.run("def busy_check():\n    return True\nwait_for(busy_check, timeout=0.04, gone=True)")
        self.assertEqual(fn_gone["status"], "error")
        self.assertIn("TimeoutError", fn_gone["error"])
        self.assertIn("busy_check", fn_gone["error"])
        self.assertIn("gone=True", fn_gone["error"])

        tab.deadline = time.monotonic() + 0.05
        with patch.object(harness.helpers, "cdp", always_true):
            deadline_gone = tab.run("wait_for('Deadline target', timeout=30.0, gone=True)")
        self.assertEqual(deadline_gone["status"], "error")
        self.assertIn("TimeoutError", deadline_gone["error"])
        self.assertIn("cell deadline", deadline_gone["error"])
        self.assertIn("'Deadline target'", deadline_gone["error"])
        self.assertIn("gone=True", deadline_gone["error"])

    def test_wait_for_network_idle_clamps_to_tab_deadline_and_preserves_repl_state(self):
        import time

        _, _, tab = make_tab(self)
        tab.run("saved = 'still here'")
        started = time.monotonic()
        tab.inflight["req-1"] = started
        tab.deadline = started + 0.08
        res = tab.run("wait_for_network_idle(timeout=30.0)")
        elapsed = time.monotonic() - started
        self.assertEqual(res["status"], "error")
        self.assertIn("TimeoutError", res["error"])
        self.assertIn("cell deadline", res["error"])
        self.assertLess(elapsed, 0.5, "wait_for_network_idle must stop at tab.deadline instead of waiting 30s")
        self.assertEqual(tab.run("saved")["output"], "'still here'\n")

    def test_wait_for_network_idle_times_out_at_own_timeout_and_accepts_zero_idle_ms(self):
        import time

        _, _, tab = make_tab(self)
        tab.inflight["req-1"] = time.monotonic()
        res = tab.run("wait_for_network_idle(timeout=0.04)")
        self.assertEqual(res["status"], "error")
        self.assertIn("TimeoutError", res["error"])
        self.assertIn("after 0.04s", res["error"])
        self.assertNotIn("cell deadline", res["error"])

        tab.inflight.clear()
        tab.last_net = time.monotonic()
        ok = tab.run("wait_for_network_idle(timeout=1.0, idle_ms=0)")
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["output"], "True\n")

    def test_wait_helpers_reject_invalid_numeric_arguments_immediately(self):
        import time

        _, _, tab = make_tab(self)
        tab.run("saved = 'intact'")
        bad_timeouts = [
            "True",
            "False",
            "float('nan')",
            "float('inf')",
            "float('-inf')",
            "0",
            "0.0",
            "-1",
            "'10'",
            "None",
        ]
        for expr in bad_timeouts:
            tab.run("calls = 0\ndef bump():\n    global calls\n    calls += 1\n    return False")
            started = time.monotonic()
            res = tab.run(f"wait_for(bump, timeout={expr})")
            self.assertEqual(res["status"], "error", f"wait_for(timeout={expr}) should fail")
            self.assertIn("ValueError", res["error"])
            self.assertIn("timeout", res["error"])
            self.assertLess(time.monotonic() - started, 0.1)
            self.assertEqual(tab.namespace["calls"], 0, f"wait_for(timeout={expr}) must not poll")

            net_res = tab.run(f"wait_for_network_idle(timeout={expr})")
            self.assertEqual(net_res["status"], "error", f"wait_for_network_idle(timeout={expr}) should fail")
            self.assertIn("ValueError", net_res["error"])
            self.assertIn("timeout", net_res["error"])

            dl_res = tab.run(f"wait_for_download(timeout={expr})")
            self.assertEqual(dl_res["status"], "error", f"wait_for_download(timeout={expr}) should fail")
            self.assertIn("ValueError", dl_res["error"])
            self.assertIn("timeout", dl_res["error"])

        bad_idle = [
            "True",
            "False",
            "float('nan')",
            "float('inf')",
            "float('-inf')",
            "-1",
            "-0.5",
            "'500'",
            "None",
        ]
        for expr in bad_idle:
            net_res = tab.run(f"wait_for_network_idle(timeout=1.0, idle_ms={expr})")
            self.assertEqual(net_res["status"], "error", f"wait_for_network_idle(idle_ms={expr}) should fail")
            self.assertIn("ValueError", net_res["error"])
            self.assertIn("idle_ms", net_res["error"])

        self.assertEqual(tab.run("saved")["output"], "'intact'\n")

    def test_wait_helpers_cap_sleep_slice_to_remaining_time(self):
        import time

        _, _, tab = make_tab(self)
        sleeps = []
        real_sleep = time.sleep

        def record_sleep(duration):
            sleeps.append(duration)
            real_sleep(duration)

        tab.deadline = time.monotonic() + 0.03
        with patch.object(repl.time, "sleep", side_effect=record_sleep):
            res = tab.run("wait_for(lambda: False, timeout=10.0)")
        self.assertEqual(res["status"], "error")
        self.assertIn("TimeoutError", res["error"])
        self.assertIn("cell deadline", res["error"])
        self.assertTrue(all(0 < s <= 0.035 for s in sleeps), f"expected capped sleep slices, got {sleeps}")


class AttachPoolStop(unittest.TestCase):
    def test_stop_does_not_wait_for_a_stuck_attach(self):
        # The worker ends its daemon after stop(); the host kills it after a 3 s grace.
        router = repl.Router(async_attaches=True)
        release = threading.Event()
        self.addCleanup(release.set)
        self.assertTrue(router.submit_attach(lambda: release.wait(2)))
        started = time.monotonic()
        router.stop(timeout=0.1)
        self.assertLess(time.monotonic() - started, 0.5)


class SelfClosingClick(unittest.TestCase):
    def test_a_click_that_closes_its_own_page_is_not_an_error(self):
        def helper(failing):
            def cdp(method, session_id=None, **params):
                if params.get("type") == failing:
                    raise RuntimeError("CDP -32001: Session with given id not found.")
                return {}

            return repl._TabAxHelpers(cdp=cdp, log=lambda *a, **kw: None)

        helper("mouseReleased")._click_at(1.0, 2.0)
        self.assertRaises(RuntimeError, helper("mousePressed")._click_at, 1.0, 2.0)


class PermissionsTest(unittest.TestCase):
    def test_grant_permissions_adds_each_permission_scoped_to_context_and_origin(self):
        # Browser.grantPermissions rejects every permission it does not list; setPermission only adds.
        harness, _, tab = make_tab(self, browser_context_id="ctx-perm-1")
        res = tab.run('grant_permissions(["geolocation", "midi-sysex", "camera", "camera"], origin="https://example.com/")')
        self.assertEqual(res["status"], "ok")
        sent = [params for method, _, params in harness.calls if method.startswith("Browser.")]
        self.assertEqual(
            sent,
            [
                {"permission": descriptor, "setting": "granted", "origin": "https://example.com", "browserContextId": "ctx-perm-1"}
                for descriptor in ({"name": "geolocation"}, {"name": "midi", "sysex": True}, {"name": "camera"})
            ],
        )
        self.assertNotIn("Browser.grantPermissions", [m for m, _, _ in harness.calls])

    def test_grant_and_clear_permissions_in_harness_default_context_omit_browser_context_id(self):
        harness, _, tab = make_tab(self, captures_downloads=True, browser_context_id=None)
        res_grant = tab.run('grant_permissions(["clipboard-read", "clipboard-write"])')
        self.assertEqual(res_grant["status"], "ok")
        for name in ("clipboard-read", "clipboard-write"):
            self.assertIn(("Browser.setPermission", None, {"permission": {"name": name}, "setting": "granted"}), harness.calls)
        harness.calls.clear()
        res_clear = tab.run("clear_permissions()")
        self.assertEqual(res_clear["status"], "ok")
        self.assertIn(("Browser.resetPermissions", None, {}), harness.calls)

    def test_clear_permissions_scopes_to_browser_context_id(self):
        harness, _, tab = make_tab(self, browser_context_id="ctx-reset-1")
        res = tab.run("clear_permissions()")
        self.assertEqual(res["status"], "ok")
        self.assertIn(("Browser.resetPermissions", None, {"browserContextId": "ctx-reset-1"}), harness.calls)

    def test_permission_helpers_refused_on_external_personal_default_context(self):
        for label, kwargs in (
            ("external-local-default", {"captures_downloads": False, "browser_context_id": None}),
            ("remote-host-default", {"host": "work-pc", "browser_context_id": None}),
            ("away-default", {"away": True, "browser_context_id": None}),
        ):
            with self.subTest(case=label):
                harness, _, tab = make_tab(self, **kwargs)
                res_grant = tab.run('grant_permissions(["geolocation"])')
                self.assertEqual(res_grant["status"], "error")
                self.assertIn("refused", res_grant["error"])
                self.assertIn("isolatedContext", res_grant["error"])
                res_clear = tab.run("clear_permissions()")
                self.assertEqual(res_clear["status"], "error")
                self.assertIn("refused", res_clear["error"])
                self.assertIn("isolatedContext", res_clear["error"])
                browser_calls = [m for m, _, _ in harness.calls if m.startswith("Browser.")]
                self.assertEqual(browser_calls, [])

    def test_permission_helpers_allowed_on_external_or_remote_isolated_context(self):
        for label, kwargs in (
            ("external-isolated", {"captures_downloads": False, "browser_context_id": "ctx-ext"}),
            ("remote-host-isolated", {"host": "work-pc", "browser_context_id": "ctx-remote"}),
        ):
            with self.subTest(case=label):
                harness, _, tab = make_tab(self, **kwargs)
                res_grant = tab.run('grant_permissions(["notifications"])')
                self.assertEqual(res_grant["status"], "ok")
                self.assertIn(
                    (
                        "Browser.setPermission",
                        None,
                        {"permission": {"name": "notifications"}, "setting": "granted", "browserContextId": kwargs["browser_context_id"]},
                    ),
                    harness.calls,
                )
                res_clear = tab.run("clear_permissions()")
                self.assertEqual(res_clear["status"], "ok")
                self.assertIn(
                    ("Browser.resetPermissions", None, {"browserContextId": kwargs["browser_context_id"]}),
                    harness.calls,
                )

    def test_permission_validation_errors_send_no_cdp(self):
        harness, _, tab = make_tab(self, browser_context_id="ctx-val")
        bad_calls = [
            "grant_permissions([])",
            'grant_permissions("geolocation")',
            'grant_permissions([""])',
            "grant_permissions([123])",
            'grant_permissions(["unknown-perm"])',
            'grant_permissions(["geolocation"], origin="")',
            'grant_permissions(["geolocation"], origin="javascript:alert(1)")',
            'grant_permissions(["geolocation"], origin="https://example.com/path")',
            'grant_permissions(["geolocation"], origin="https://example.com?q=1")',
            'grant_permissions(["geolocation"], origin="https://user:pass@example.com")',
            'grant_permissions(["geolocation"], origin="https://example.com:badport")',
            'grant_permissions(["geolocation"], origin=123)',
        ]
        for code in bad_calls:
            with self.subTest(code=code):
                harness.calls.clear()
                res = tab.run(code)
                self.assertEqual(res["status"], "error")
                browser_calls = [m for m, _, _ in harness.calls if m.startswith("Browser.")]
                self.assertEqual(browser_calls, [])

    def test_direct_cdp_browser_permission_methods_still_refused(self):
        harness, _, tab = make_tab(self, browser_context_id="ctx-guard")
        for code in (
            'cdp("Browser.grantPermissions", permissions=["geolocation"])',
            'cdp("Browser.resetPermissions")',
            'cdp("Browser.setPermission", permission={"name": "geolocation"}, setting="granted")',
        ):
            with self.subTest(code=code):
                harness.calls.clear()
                res = tab.run(code)
                self.assertEqual(res["status"], "error")
                self.assertIn("refused", res["error"])
                browser_calls = [m for m, _, _ in harness.calls if m.startswith("Browser.")]
                self.assertEqual(browser_calls, [])

    def test_emulate_geolocation_auto_grants_in_allowed_context(self):
        harness, _, tab = make_tab(self, browser_context_id="ctx-geo")
        res = tab.run("emulate(geolocation={'latitude': 37.77, 'longitude': -122.42})")
        self.assertEqual(res["status"], "ok")
        self.assertIn(
            ("Emulation.setGeolocationOverride", "owned-session", {"latitude": 37.77, "longitude": -122.42, "accuracy": 1.0}),
            harness.calls,
        )
        self.assertIn(
            ("Browser.setPermission", None, {"permission": {"name": "geolocation"}, "setting": "granted", "browserContextId": "ctx-geo"}),
            harness.calls,
        )

    def test_emulate_geolocation_on_personal_default_context_warns_without_mutating_permissions(self):
        harness, _, tab = make_tab(self, captures_downloads=False, browser_context_id=None)
        res = tab.run("emulate(geolocation={'latitude': 37.77, 'longitude': -122.42})")
        self.assertEqual(res["status"], "ok")
        self.assertIn(
            ("Emulation.setGeolocationOverride", "owned-session", {"latitude": 37.77, "longitude": -122.42, "accuracy": 1.0}),
            harness.calls,
        )
        browser_calls = [m for m, _, _ in harness.calls if m.startswith("Browser.")]
        self.assertEqual(browser_calls, [])
        self.assertIn("isolatedContext", res["output"])


class StateCaptureConcurrency(unittest.TestCase):
    def _make_real_ax_tab(self):
        harness = Harness(self)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session")
        self.addCleanup(tab.close)
        return harness, router, tab

    def _attach_ready_child(self, router, tab, sid, target_id, url, parent="owned-session", depth=1):
        tab.on_child_attached(sid, parent, target_id, url, depth)
        router.register_child(sid, tab)
        tab._child_sessions[sid]["init_done"].set()

    def test_simple_state_overlaps_post_settle_cdp_and_skips_target_info(self):
        harness, _, tab = self._make_real_ax_tab()
        barrier = threading.Barrier(4, timeout=2.0)
        main_nodes = [
            {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
            {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "Go"}, "backendDOMNodeId": 10},
        ]

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "Accessibility.getFullAXTree":
                barrier.wait()
                return {"nodes": main_nodes}
            if method == "Page.getFrameTree":
                barrier.wait()
                return {"frameTree": {"frame": {"id": "owned-target", "url": "https://simple.test/home"}, "childFrames": []}}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "w.__buObs" in expr:
                    return {"result": {"value": {"idle": 500, "ready": "complete", "url": "https://simple.test/home", "title": "Simple", "n": 1, "doc": 0.1, "files": False}}}
                if "createTreeWalker" in expr:
                    barrier.wait()
                    return {"result": {"value": "go"}}
                if "modelContext" in expr:
                    barrier.wait()
                    return {"result": {"value": [{"name": "search_docs"}]}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.state(max=3000)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["url"], "https://simple.test/home")
            self.assertEqual(tab.url, "https://simple.test/home")
            self.assertIn('[10] button "Go"', res["output"])
            self.assertIn("webmcp: search_docs", res["output"])
            target_info_calls = [c for c in harness.calls if c[0] == "Target.getTargetInfo"]
            self.assertEqual(target_info_calls, [])

            # Acting cell also reuses fresh URL from _state() and skips Target.getTargetInfo.
            harness.calls.clear()
            barrier.reset()
            tab.ax.acted = True
            act_res = tab.run("x = 1")
            self.assertEqual(act_res["status"], "ok")
            self.assertEqual(act_res["url"], "https://simple.test/home")
            self.assertEqual([c for c in harness.calls if c[0] == "Target.getTargetInfo"], [])

    def test_finish_falls_back_to_target_get_target_info_when_state_not_fresh(self):
        # 1. Non-acting cell with real _TabAxHelpers calls Target.getTargetInfo.
        harness, _, tab = self._make_real_ax_tab()
        harness.answers["Target.getTargetInfo"] = {"targetInfo": {"url": "https://fallback.test/non-acting"}}
        res = tab.run("1 + 1")
        self.assertEqual(res["url"], "https://fallback.test/non-acting")
        self.assertEqual(harness.methods().count("Target.getTargetInfo"), 1)

        # 2. Acting cell where _state() raises falls back to Target.getTargetInfo.
        harness.calls.clear()
        harness.answers["Target.getTargetInfo"] = {"targetInfo": {"url": "https://fallback.test/act-err"}}
        tab.ax.acted = True
        with patch.object(tab, "_state", side_effect=RuntimeError("boom")):
            res = tab.run("x = 2")
        self.assertEqual(res["status"], "ok")
        self.assertIn("[state unavailable: boom]", res["output"])
        self.assertEqual(res["url"], "https://fallback.test/act-err")
        self.assertEqual(harness.methods().count("Target.getTargetInfo"), 1)

        # 3. Tab.state() when _state() raises falls back to Target.getTargetInfo.
        harness.calls.clear()
        harness.answers["Target.getTargetInfo"] = {"targetInfo": {"url": "https://fallback.test/state-err"}}
        with patch.object(tab, "_state", side_effect=RuntimeError("capture failed")):
            res = tab.state()
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["url"], "https://fallback.test/state-err")
        self.assertEqual(harness.methods().count("Target.getTargetInfo"), 1)

        # 4. Empty info["url"] from _TabAxHelpers falls back to Target.getTargetInfo.
        harness.calls.clear()
        harness.answers["Target.getTargetInfo"] = {"targetInfo": {"url": "https://fallback.test/empty-url"}}

        def empty_url_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"url": "https://fallback.test/empty-url"}}
            if method == "Accessibility.getFullAXTree":
                return {"nodes": []}
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "owned-target", "url": ""}, "childFrames": []}}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "w.__buObs" in expr:
                    return {"result": {"value": {"idle": 500, "ready": "complete", "url": "", "title": "", "n": 0, "doc": 0.1, "files": False}}}
                if "createTreeWalker" in expr:
                    return {"result": {"value": ""}}
                if "modelContext" in expr:
                    return {"result": {"value": []}}
            return {}

        with patch.object(harness.helpers, "cdp", empty_url_cdp):
            res = tab.state()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["url"], "https://fallback.test/empty-url")
        self.assertEqual(harness.methods().count("Target.getTargetInfo"), 1)

        # 5. FakeAx (supplies no URL) still uses Target.getTargetInfo on state() and acting cells.
        fake_harness, _, fake_tab = make_tab(self)
        fake_harness.answers["Target.getTargetInfo"] = {"targetInfo": {"url": "https://fakeax.test/page"}}
        st_res = fake_tab.state()
        self.assertEqual(st_res["url"], "https://fakeax.test/page")
        self.assertEqual(fake_harness.methods().count("Target.getTargetInfo"), 1)
        fake_harness.calls.clear()
        act_res = fake_tab.run("click(1)")
        self.assertEqual(act_res["url"], "https://fakeax.test/page")
        self.assertEqual(fake_harness.methods().count("Target.getTargetInfo"), 1)

    def test_multiframe_and_file_inputs_overlap_and_preserve_exact_output(self):
        harness, router, tab = self._make_real_ax_tab()
        for i in range(4):
            self._attach_ready_child(router, tab, f"child-{i}", f"frame-{i}", f"https://child-{i}.test/")

        rtt_s = 0.05
        calls_lock = threading.Lock()

        def make_nodes(label, backend_id):
            return [
                {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                {"nodeId": "2", "role": {"value": "button"}, "name": {"value": label}, "backendDOMNodeId": backend_id},
            ]

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            time.sleep(rtt_s)
            with calls_lock:
                harness.calls.append((method, session_id, params))
            if method == "Page.getFrameTree":
                if session_id and session_id.startswith("child-"):
                    idx = int(session_id.split("-")[1])
                    return {
                        "frameTree": {
                            "frame": {"id": f"frame-{idx}", "url": f"https://child-{idx}.test/"},
                            "childFrames": [
                                {"frame": {"id": f"sub-{idx}-{j}", "url": f"https://sub-{idx}-{j}.test/"}, "childFrames": []}
                                for j in range(4)
                            ],
                        }
                    }
                return {"frameTree": {"frame": {"id": "owned-target", "url": "https://multi.test/"}, "childFrames": []}}
            if method == "Accessibility.getFullAXTree":
                fid = params.get("frameId")
                if fid:
                    _, i_s, j_s = fid.split("-")
                    return {"nodes": make_nodes(f"SubBtn-{i_s}-{j_s}", 20 + int(j_s))}
                if session_id and session_id.startswith("child-"):
                    idx = int(session_id.split("-")[1])
                    return {"nodes": make_nodes(f"ChildBtn-{idx}", 10)}
                return {"nodes": make_nodes("MainBtn", 5)}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "createTreeWalker" in expr:
                    return {"result": {"value": "mainbtn"}}
                if "modelContext" in expr:
                    return {"result": {"value": []}}
                return {"result": {"value": None}}
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelectorAll":
                if session_id is None or session_id == "owned-session":
                    return {"nodeIds": [101, 102]}
                if session_id == "child-1":
                    return {"nodeIds": [201, 202]}
                return {"nodeIds": []}
            if method == "DOM.describeNode":
                nid = params["nodeId"]
                return {"node": {"backendNodeId": nid + 400, "attributes": ["name", f"upload_{nid}"]}}
            return {}

        # Skip settle polling so we directly measure post-settle wave concurrency.
        tab.ax.settle = lambda cap_ms=3000, since=0: {
            "why": "quiet",
            "pending": 0,
            "ms": 0,
            "probe": {"url": "https://multi.test/", "title": "Multi", "files": True},
        }
        with patch.object(harness.helpers, "cdp", fake_cdp):
            t0 = time.perf_counter()
            res = tab.state(max=50000)
            elapsed = time.perf_counter() - t0

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["url"], "https://multi.test/")
        self.assertEqual([c for c in harness.calls if c[0] == "Target.getTargetInfo"], [])
        # Sequential would be (7 + 16 + 4) * 50ms = 1350ms+; flat waves complete in ~150ms (3 RTTs).
        self.assertLess(elapsed, 0.45, f"expected ~2-3 RTTs, took {elapsed:.3f}s")

        lines = res["output"].strip().splitlines()
        self.assertEqual(lines[0], "[state] Multi | https://multi.test/")
        # Hidden file inputs preserve exact session and DOM.querySelectorAll order.
        self.assertEqual(lines[1], '[501] file "upload_101" (hidden)')
        self.assertEqual(lines[2], '[502] file "upload_102" (hidden)')
        self.assertEqual(lines[3], '[2000601] file "upload_201" (hidden)')
        self.assertEqual(lines[4], '[2000602] file "upload_202" (hidden)')
        self.assertEqual(lines[5], '[5] button "MainBtn"')
        # Deterministic frame ordering: child-0..3 each followed by subframes 0..3.
        cursor = 6
        for i in range(4):
            slot = i + 1
            self.assertEqual(lines[cursor], f"--- frame https://child-{i}.test/ ---")
            self.assertEqual(lines[cursor + 1], f'[{slot * repl.CHILD_ID_STRIDE + 10}] button "ChildBtn-{i}"')
            cursor += 2
            for j in range(4):
                self.assertEqual(lines[cursor], f"--- frame https://sub-{i}-{j}.test/ ---")
                self.assertEqual(lines[cursor + 1], f'[{slot * repl.CHILD_ID_STRIDE + 20 + j}] button "SubBtn-{i}-{j}"')
                cursor += 2
        self.assertEqual(lines[cursor], "[/state]")

    def test_deadlock_regression_10_oopifs_nested_subframes_and_file_inputs(self):
        harness, router, tab = self._make_real_ax_tab()
        for i in range(10):
            self._attach_ready_child(router, tab, f"child-{i}", f"frame-{i}", f"https://child-{i}.test/")

        caller_thread = threading.current_thread()
        orig_submit = tab.ax._pool.submit
        orig_map = tab.ax._pool.map
        nested_calls = []

        def guarded_submit(*args, **kwargs):
            if threading.current_thread() is not caller_thread:
                nested_calls.append(("submit", threading.current_thread().name))
            return orig_submit(*args, **kwargs)

        def guarded_map(*args, **kwargs):
            if threading.current_thread() is not caller_thread:
                nested_calls.append(("map", threading.current_thread().name))
            return orig_map(*args, **kwargs)

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            time.sleep(0.01)
            if method == "Page.getFrameTree":
                if session_id and session_id.startswith("child-"):
                    idx = int(session_id.split("-")[1])
                    return {
                        "frameTree": {
                            "frame": {"id": f"frame-{idx}", "url": f"https://child-{idx}.test/"},
                            "childFrames": [
                                {"frame": {"id": f"sub-{idx}-0", "url": f"https://sub-{idx}-0.test/"}, "childFrames": []},
                                {"frame": {"id": f"sub-{idx}-1", "url": f"https://sub-{idx}-1.test/"}, "childFrames": []},
                            ],
                        }
                    }
                return {"frameTree": {"frame": {"id": "owned-target", "url": "https://stress.test/"}, "childFrames": []}}
            if method == "Accessibility.getFullAXTree":
                fid = params.get("frameId")
                label = fid or session_id or "main"
                return {
                    "nodes": [
                        {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                        {"nodeId": "2", "role": {"value": "button"}, "name": {"value": label}, "backendDOMNodeId": 7},
                    ]
                }
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "w.__buObs" in expr:
                    return {"result": {"value": {"idle": 500, "ready": "complete", "url": "https://stress.test/", "title": "Stress", "n": 1, "doc": 0.1, "files": True}}}
                if "createTreeWalker" in expr:
                    return {"result": {"value": ""}}
                if "modelContext" in expr:
                    return {"result": {"value": []}}
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelectorAll":
                return {"nodeIds": [301, 302]}
            if method == "DOM.describeNode":
                nid = params["nodeId"]
                return {"node": {"backendNodeId": nid + 100, "attributes": ["name", f"f_{session_id or 'main'}_{nid}"]}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp), patch.object(tab.ax._pool, "submit", side_effect=guarded_submit), patch.object(tab.ax._pool, "map", side_effect=guarded_map):
            res = tab.state(max=100000)

        self.assertEqual(res["status"], "ok")
        self.assertEqual(nested_calls, [], "pool workers must never submit nested tasks to _pool")
        for i in range(10):
            self.assertIn(f"--- frame https://child-{i}.test/ ---", res["output"])
            self.assertIn(f"--- frame https://sub-{i}-0.test/ ---", res["output"])
            self.assertIn(f"--- frame https://sub-{i}-1.test/ ---", res["output"])

    def test_error_retry_parity_and_followup_oopif_discovery(self):
        harness, router, tab = self._make_real_ax_tab()
        self._attach_ready_child(router, tab, "child-bad", "frame-bad", "https://bad.test/")
        self._attach_ready_child(router, tab, "child-partial", "frame-partial", "https://partial.test/")

        main_ax_attempts = [0]

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Accessibility.getFullAXTree":
                fid = params.get("frameId")
                if session_id == "owned-session" and fid is None:
                    main_ax_attempts[0] += 1
                    if main_ax_attempts[0] < 3:
                        raise RuntimeError("Execution context was destroyed")
                    return {
                        "nodes": [
                            {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                            {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "MainRecovered"}, "backendDOMNodeId": 1},
                        ]
                    }
                if session_id == "owned-session" and fid == "late-frame":
                    raise RuntimeError("frame is cross-origin")
                if session_id == "child-bad":
                    raise RuntimeError("child AX failed")
                if session_id == "child-partial":
                    return {
                        "nodes": [
                            {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                            {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "PartialBtn"}, "backendDOMNodeId": 2},
                        ]
                    }
                if session_id == "child-late":
                    return {
                        "nodes": [
                            {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                            {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "LateBtn"}, "backendDOMNodeId": 3},
                        ]
                    }
            if method == "Page.getFrameTree":
                if session_id == "owned-session":
                    return {
                        "frameTree": {
                            "frame": {"id": "owned-target", "url": "https://retry.test/"},
                            "childFrames": [{"frame": {"id": "late-frame", "url": "https://late.test/"}, "childFrames": []}],
                        }
                    }
                if session_id == "child-partial":
                    raise RuntimeError("frameTree failed")
                if session_id == "child-late":
                    return {"frameTree": {"frame": {"id": "late-frame", "url": "https://late.test/"}, "childFrames": []}}
                return {"frameTree": {"frame": {"id": "frame-bad", "url": "https://bad.test/"}, "childFrames": []}}
            if method == "Target.attachToTarget":
                return {"sessionId": "child-late"}
            if method == "Target.getTargets":
                return {"targetInfos": []}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "createTreeWalker" in expr:
                    if session_id == "child-partial":
                        raise RuntimeError("visible failed")
                    return {"result": {"value": "mainrecovered latebtn"}}
                if "modelContext" in expr:
                    return {"result": {"value": []}}
            return {}

        tab.ax.settle = lambda cap_ms=3000, since=0: {
            "why": "quiet",
            "pending": 0,
            "ms": 0,
            "probe": {"url": "https://retry.test/", "title": "Retry", "files": False},
        }
        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.state(max=10000)

        self.assertEqual(res["status"], "ok")
        self.assertEqual(main_ax_attempts[0], 3)
        self.assertIn('[1] button "MainRecovered"', res["output"])
        self.assertNotIn("https://bad.test/", res["output"])
        self.assertIn("--- frame https://partial.test/ ---", res["output"])
        self.assertIn('button "PartialBtn"', res["output"])
        self.assertIn("--- frame https://late.test/ ---", res["output"])
        self.assertIn('button "LateBtn"', res["output"])

    def test_tab_ax_helpers_capture_parity_and_cancellation(self):
        harness, router, tab = self._make_real_ax_tab()
        self._attach_ready_child(router, tab, "child-0", "frame-0", "https://child-0.test/")

        def make_nodes(label, backend_id):
            return [
                {"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
                {"nodeId": "2", "role": {"value": "button"}, "name": {"value": label}, "backendDOMNodeId": backend_id},
            ]

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Page.getFrameTree":
                if session_id == "owned-session":
                    return {
                        "frameTree": {
                            "frame": {"id": "owned-target", "url": "https://capture.test/"},
                            "childFrames": [
                                {"frame": {"id": "same-proc-sub", "url": "https://same-proc.test/"}, "childFrames": []},
                                {"frame": {"id": "late-frame", "url": "https://late.test/"}, "childFrames": []},
                            ],
                        }
                    }
                if session_id == "child-0":
                    return {
                        "frameTree": {
                            "frame": {"id": "frame-0", "url": "https://child-0.test/"},
                            "childFrames": [
                                {"frame": {"id": "child-sub-0", "url": "https://child-sub-0.test/"}, "childFrames": []},
                            ],
                        }
                    }
                if session_id == "child-late":
                    return {"frameTree": {"frame": {"id": "late-frame", "url": "https://late.test/"}, "childFrames": []}}
            if method == "Accessibility.getFullAXTree":
                fid = params.get("frameId")
                if session_id == "owned-session" and fid is None:
                    return {"nodes": make_nodes("MainBtn", 1)}
                if session_id == "owned-session" and fid == "same-proc-sub":
                    return {"nodes": make_nodes("SameProcBtn", 2)}
                if session_id == "owned-session" and fid == "late-frame":
                    raise RuntimeError("frame is cross-origin")
                if session_id == "child-0" and fid is None:
                    return {"nodes": make_nodes("ChildBtn", 3)}
                if session_id == "child-0" and fid == "child-sub-0":
                    return {"nodes": make_nodes("ChildSubBtn", 4)}
                if session_id == "child-late" and fid is None:
                    return {"nodes": make_nodes("LateBtn", 5)}
            if method == "Target.attachToTarget":
                return {"sessionId": "child-late"}
            if method == "Target.getTargets":
                return {"targetInfos": []}
            if method == "Runtime.evaluate":
                if "createTreeWalker" in params.get("expression", ""):
                    return {"result": {"value": "childbtn latebtn"}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            frames = tab.ax._capture()

        self.assertEqual(
            [(f["url"], f["session_id"]) for f in frames],
            [
                ("", None),
                ("https://same-proc.test/", None),
                ("https://child-0.test/", "child-0"),
                ("https://child-sub-0.test/", "child-0"),
                ("https://late.test/", "child-late"),
            ],
        )

        # BaseException during _capture() cancels all submitted pending futures.
        cancel_harness, cancel_router, cancel_tab = self._make_real_ax_tab()
        self._attach_ready_child(cancel_router, cancel_tab, "child-0", "frame-0", "https://child-0.test/")

        submitted = []
        cancelled = []
        orig_submit = cancel_tab.ax._pool.submit

        def tracking_submit(*args, **kwargs):
            fut = orig_submit(*args, **kwargs)
            orig_cancel = fut.cancel

            def record_cancel():
                cancelled.append(fut)
                return orig_cancel()

            fut.cancel = record_cancel
            submitted.append(fut)
            return fut

        def failing_cdp(method, session_id=None, _response_timeout=5.0, **params):
            if method == "Accessibility.getFullAXTree" and session_id == "owned-session":
                raise RuntimeError("fatal capture error")
            time.sleep(0.05)
            return {"nodes": [], "frameTree": {"frame": {"id": "f", "url": ""}, "childFrames": []}}

        with patch.object(cancel_harness.helpers, "cdp", failing_cdp), patch.object(cancel_tab.ax._pool, "submit", side_effect=tracking_submit):
            with self.assertRaisesRegex(RuntimeError, "fatal capture error"):
                cancel_tab.ax._capture()

        self.assertGreaterEqual(len(submitted), 5)
        for fut in submitted:
            self.assertIn(fut, cancelled)


class ScrollHelper(unittest.TestCase):
    def _make_real_ax_tab(self):
        harness = Harness(self)
        router = repl.Router(min_interval=0)
        tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session")
        self.addCleanup(tab.close)
        return harness, router, tab

    def test_window_scroll_reports_actual_movement_and_preserves_positional_api(self):
        harness, _, tab = make_tab(self)
        harness.answers["Runtime.evaluate"] = {"result": {"value": [0, 100, 100, 600]}}
        res = tab.run("out = scroll(500, 100)\nprint(type(out).__name__, str(out))")
        self.assertEqual(res["status"], "ok", res)
        self.assertTrue(tab.effect)
        self.assertIn("[ok] scroll dx=100 dy=500 (moved dx=100 dy=500, scroll=(100, 600))", res["output"])
        self.assertIn("Printed scroll", res["output"])
        eval_calls = [p for m, s, p in harness.calls if m == "Runtime.evaluate" and s == "owned-session"]
        self.assertTrue(any("window.scrollBy(100.0,500.0)" in p["expression"] for p in eval_calls))

    def test_window_scroll_reports_zero_movement_non_fatally_with_hint(self):
        harness, _, tab = make_tab(self)
        harness.answers["Runtime.evaluate"] = {"result": {"value": [0, 0, 0, 0]}}
        res = tab.run("scroll(500)")
        self.assertEqual(res["status"], "ok", res)
        self.assertTrue(tab.effect)
        self.assertIn("window did not move", res["output"])
        self.assertIn("scroll(dy, id=...)", res["output"])
        self.assertIn("scroll(dy, selector=...)", res["output"])

    def test_scroll_into_view_by_id_and_selector_on_main_frame(self):
        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-42"}}
        res = tab.run("scroll(id=42)")
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("[ok] scroll into view [42]", res["output"])
        self.assertIn(("DOM.resolveNode", "owned-session", {"backendNodeId": 42}), harness.calls)
        self.assertIn(("DOM.scrollIntoViewIfNeeded", "owned-session", {"objectId": "obj-42"}), harness.calls)
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-42"}), harness.calls)
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _, _ in harness.calls))

        harness.calls.clear()
        harness.answers["Runtime.evaluate"] = {"result": {"objectId": "obj-sel"}}
        res = tab.run('scroll(selector="#footer")')
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("[ok] scroll into view selector='#footer'", res["output"])
        self.assertIn(("DOM.scrollIntoViewIfNeeded", "owned-session", {"objectId": "obj-sel"}), harness.calls)
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-sel"}), harness.calls)
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _, _ in harness.calls))

    def test_scroll_into_view_across_cross_origin_iframe(self):
        harness, router, tab = self._make_real_ax_tab()
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()
        tab.ax._node_map[1_000_005] = ("child-1", 5)

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "DOM.getFrameOwner":
                return {"backendNodeId": 77}
            if method == "DOM.getBoxModel":
                return {"model": {"content": [100, 200, 400, 200, 400, 500, 100, 500]}}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": f"obj-{session_id}-{params.get('backendNodeId')}"}}
            return {}

        harness.cdp = fake_cdp
        with patch.object(harness.helpers, "cdp", fake_cdp):
            tab._scroll_into_view(id=1_000_005)
        self.assertIn(("DOM.scrollIntoViewIfNeeded", "owned-session", {"backendNodeId": 77}), harness.calls)
        self.assertIn(("DOM.resolveNode", "child-1", {"backendNodeId": 5}), harness.calls)
        self.assertIn(("DOM.scrollIntoViewIfNeeded", "child-1", {"objectId": "obj-child-1-5"}), harness.calls)
        self.assertIn(("Runtime.releaseObject", "child-1", {"objectId": "obj-child-1-5"}), harness.calls)

    def test_scroll_wheel_dispatches_native_mouse_wheel_at_viewport_coordinates(self):
        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-10"}}
        harness.answers["DOM.getContentQuads"] = {"quads": [[100, 500, 400, 500, 400, 900, 100, 900]]}
        harness.answers["Page.getLayoutMetrics"] = {
            "cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 1000, "clientWidth": 800, "clientHeight": 600}
        }
        res = tab.run("scroll(300, 50, id=10)")
        self.assertEqual(res["status"], "ok", res)
        wheel_calls = [p for m, s, p in harness.calls if m == "Input.dispatchMouseEvent" and s == "owned-session"]
        self.assertEqual(
            wheel_calls,
            [{"type": "mouseWheel", "x": 250.0, "y": 550.0, "deltaX": 50.0, "deltaY": 300.0}],
        )

        harness.calls.clear()
        harness.answers["Runtime.evaluate"] = {"result": {"objectId": "obj-box"}}
        harness.answers["DOM.getContentQuads"] = {"quads": [[20, 40, 220, 40, 220, 240, 20, 240]]}
        res = tab.run('scroll(240, selector=".scroller")')
        self.assertEqual(res["status"], "ok", res)
        wheel_calls = [p for m, s, p in harness.calls if m == "Input.dispatchMouseEvent" and s == "owned-session"]
        self.assertEqual(
            wheel_calls,
            [{"type": "mouseWheel", "x": 120.0, "y": 140.0, "deltaX": 0.0, "deltaY": 240.0}],
        )

        harness.calls.clear()
        res = tab.run("scroll(180, -30, x=320, y=240)")
        self.assertEqual(res["status"], "ok", res)
        wheel_calls = [p for m, s, p in harness.calls if m == "Input.dispatchMouseEvent" and s == "owned-session"]
        self.assertEqual(
            wheel_calls,
            [{"type": "mouseWheel", "x": 320.0, "y": 240.0, "deltaX": -30.0, "deltaY": 180.0}],
        )

    def test_scroll_wheel_on_child_frame_moves_pointer_then_dispatches_wheel_on_main_session(self):
        harness, router, tab = self._make_real_ax_tab()
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()
        tab.ax._node_map[1_000_005] = ("child-1", 5)

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "DOM.getFrameOwner":
                return {"backendNodeId": 77}
            if method == "DOM.getBoxModel":
                return {"model": {"content": [100, 200, 400, 200, 400, 500, 100, 500]}}
            if method == "Runtime.evaluate":
                if params.get("expression") == "[innerWidth, innerHeight]":
                    return {"result": {"value": [300, 300]}}
                return {"result": {"value": None}}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": f"obj-{session_id}-{params.get('backendNodeId')}"}}
            if method == "DOM.getContentQuads":
                return {"quads": [[10, 20, 60, 20, 60, 50, 10, 50]]}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 500, "clientWidth": 800, "clientHeight": 600}}
            return {}

        harness.cdp = fake_cdp
        tab.ax.state = lambda max=3000: ""
        tab.ax.settle = lambda *a, **k: None
        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.run("scroll(200, id=1000005)")
        self.assertEqual(res["status"], "ok", res)
        mouse_calls = [(s, p) for m, s, p in harness.calls if m == "Input.dispatchMouseEvent"]
        self.assertEqual(
            mouse_calls,
            [
                ("owned-session", {"type": "mouseMoved", "x": 135.0, "y": 235.0}),
                ("owned-session", {"type": "mouseWheel", "x": 135.0, "y": 235.0, "deltaX": 0.0, "deltaY": 200.0}),
            ],
        )

    def test_scroll_reports_detached_hidden_and_missing_elements(self):
        harness, _, tab = make_tab(self)
        harness.answers["DOM.resolveNode"] = {"object": {}}
        res = tab.run("scroll(id=99)")
        self.assertEqual(res["status"], "error")
        self.assertRegex(res["error"], r"Element \[99\].*detached.*state\(\)")

        harness.fail["DOM.resolveNode"] = "{'code': -32000, 'message': 'No node with given id found'}"
        res = tab.run("scroll(id=99)")
        self.assertEqual(res["status"], "error")
        self.assertRegex(res["error"], r"Element \[99\].*detached.*state\(\)")
        harness.fail.pop("DOM.resolveNode")

        harness.answers["DOM.resolveNode"] = {"object": {"objectId": "obj-h"}}
        harness.fail["DOM.scrollIntoViewIfNeeded"] = "{'code': -32000, 'message': 'Node does not have a layout object'}"
        harness.calls.clear()
        res = tab.run("scroll(id=99)")
        self.assertEqual(res["status"], "error")
        self.assertIn("hidden or has zero size", res["error"])
        self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-h"}), harness.calls)

        harness.fail["DOM.scrollIntoViewIfNeeded"] = "{'code': -32000, 'message': 'Node is detached from document'}"
        res = tab.run("scroll(id=99)")
        self.assertEqual(res["status"], "error")
        self.assertRegex(res["error"], r"Element \[99\].*detached.*state\(\)")
        harness.fail.clear()

        harness.answers["Runtime.evaluate"] = {"result": {"type": "object", "subtype": "null", "value": None}}
        res = tab.run('scroll(selector=".missing")')
        self.assertEqual(res["status"], "error")
        self.assertIn("No element matches selector: .missing", res["error"])
        self.assertIn("scroll(id=...)", res["error"])

    def test_scroll_rejects_invalid_and_conflicting_arguments(self):
        harness, _, tab = make_tab(self)
        bad_calls = [
            "scroll(id=5, selector='#app')",
            "scroll(id=5, x=10, y=20)",
            "scroll(selector='#app', x=10, y=20)",
            "scroll(id=5, selector='#app', x=10, y=20)",
            "scroll(100, x=10)",
            "scroll(100, y=20)",
            "scroll(float('nan'))",
            "scroll(float('inf'))",
            "scroll(0, float('-inf'))",
            "scroll(100, x=float('nan'), y=20)",
            "scroll(100, x=10, y=float('inf'))",
            "scroll(True)",
            "scroll(0, False)",
            "scroll(100, x=True, y=20)",
            "scroll(id=0)",
            "scroll(id=-1)",
            "scroll(id=True)",
            "scroll(selector='   ')",
            "scroll(selector=123)",
            "scroll(x=400, y=300)",
            "scroll(0, 0, x=400, y=300)",
            "scroll(0.0, -0.0, x=400, y=300)",
        ]
        for code in bad_calls:
            with self.subTest(code=code):
                harness.calls.clear()
                res = tab.run(code)
                self.assertEqual(res["status"], "error")
                self.assertIn("ValueError", res["error"])
                non_info = [call for call in harness.calls if call[0] != "Target.getTargetInfo"]
                self.assertEqual(non_info, [])

    def test_scroll_container_reports_actual_movement_and_boundary_hints(self):
        harness, _, tab = make_tab(self)
        snapshots = iter([
            {"chain": [{"x": 0, "y": 100, "maxX": 200, "maxY": 600, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 1000, "isWindow": True}], "connected": True},
            {"chain": [{"x": 40, "y": 360, "maxX": 200, "maxY": 600, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 1000, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 600, "maxX": 0, "maxY": 600, "isWindow": False}, {"x": 0, "y": 1000, "maxX": 0, "maxY": 1000, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 600, "maxX": 0, "maxY": 600, "isWindow": False}, {"x": 0, "y": 1000, "maxX": 0, "maxY": 1000, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 0, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 0, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 0, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 0, "isWindow": True}], "connected": True},
        ])

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-10"}}
            if method == "Runtime.evaluate":
                return {"result": {"objectId": "obj-sel"}}
            if method == "DOM.getContentQuads":
                return {"quads": [[100, 500, 400, 500, 400, 900, 100, 900]]}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 1000, "clientWidth": 800, "clientHeight": 600}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": next(snapshots)}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.run("scroll(300, 50, id=10)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("[ok] scroll [10] at (250, 550) dx=50 dy=300 (moved dx=40 dy=260, scroll=(40, 360))", res["output"])
            call_fns = [p for m, s, p in harness.calls if m == "Runtime.callFunctionOn" and s == "owned-session"]
            self.assertEqual(len(call_fns), 2)
            self.assertFalse(call_fns[0].get("awaitPromise", False))
            self.assertTrue(call_fns[1].get("awaitPromise", False))
            self.assertIn("requestAnimationFrame", call_fns[1]["functionDeclaration"])
            self.assertIn(("Runtime.releaseObject", "owned-session", {"objectId": "obj-10"}), harness.calls)

            res = tab.run('scroll(240, selector=".scroller")')
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("[ok] scroll selector='.scroller' at (250, 550) dx=0 dy=240 (did not move; scroll=(0, 600); at bottom scroll boundary)", res["output"])

            res = tab.run("scroll(-100, id=10)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("did not move; scroll=(0, 0); target may be at its scroll boundary or not scrollable", res["output"])

    def test_scroll_coordinates_probes_element_from_point_and_reports_movement_or_boundary(self):
        harness, _, tab = make_tab(self)
        snapshots = iter([
            {"chain": [{"x": 0, "y": 300, "maxX": 0, "maxY": 900, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 500, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 480, "maxX": 0, "maxY": 900, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 500, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 900, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 500, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 900, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 500, "isWindow": True}], "connected": True},
        ])

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "Runtime.evaluate" and "elementFromPoint" in params.get("expression", ""):
                return {"result": {"value": next(snapshots)}}
            return {}

        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.run("scroll(180, x=320, y=240)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("[ok] scroll at (320, 240) dx=0 dy=180 (moved dx=0 dy=180, scroll=(0, 480))", res["output"])
            eval_calls = [
                p for m, s, p in harness.calls
                if m == "Runtime.evaluate" and s == "owned-session" and "elementFromPoint" in p.get("expression", "")
            ]
            self.assertEqual(len(eval_calls), 2)
            self.assertIn("document.elementFromPoint(320.0, 240.0)", eval_calls[0]["expression"])
            self.assertTrue(eval_calls[1].get("awaitPromise", False))
            self.assertIn("requestAnimationFrame", eval_calls[1]["expression"])

            res = tab.run("scroll(-120, x=320, y=240)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("[ok] scroll at (320, 240) dx=0 dy=-120 (did not move; scroll=(0, 0); at top scroll boundary)", res["output"])

    def test_scroll_child_frame_reports_movement_from_child_session(self):
        harness, router, tab = self._make_real_ax_tab()
        harness.events.append({
            "method": "Target.attachedToTarget",
            "session_id": "owned-session",
            "params": {"sessionId": "child-1", "targetInfo": {"targetId": "frame-1", "type": "iframe", "url": "https://pay.test/"}},
        })
        router.pump()
        tab.ax._node_map[1_000_005] = ("child-1", 5)
        snapshots = iter([
            {"chain": [{"x": 0, "y": 20, "maxX": 0, "maxY": 400, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 0, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 170, "maxX": 0, "maxY": 400, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 0, "isWindow": True}], "connected": True},
        ])

        def fake_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "DOM.getFrameOwner":
                return {"backendNodeId": 77}
            if method == "DOM.getBoxModel":
                return {"model": {"content": [100, 200, 400, 200, 400, 500, 100, 500]}}
            if method == "Runtime.evaluate":
                if params.get("expression") == "[innerWidth, innerHeight]":
                    return {"result": {"value": [300, 300]}}
                return {"result": {"value": None}}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": f"obj-{session_id}-{params.get('backendNodeId')}"}}
            if method == "DOM.getContentQuads":
                return {"quads": [[10, 20, 60, 20, 60, 50, 10, 50]]}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 500, "clientWidth": 800, "clientHeight": 600}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": next(snapshots)}}
            return {}

        harness.cdp = fake_cdp
        tab.ax.state = lambda max=3000: ""
        tab.ax.settle = lambda *a, **k: None
        with patch.object(harness.helpers, "cdp", fake_cdp):
            res = tab.run("scroll(200, id=1000005)")
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("[ok] scroll [1000005] at (135, 235) dx=0 dy=200 (moved dx=0 dy=150, scroll=(0, 170))", res["output"])
        probe_sessions = [s for m, s, _ in harness.calls if m == "Runtime.callFunctionOn"]
        self.assertEqual(probe_sessions, ["child-1", "child-1"])
        self.assertIn(("Runtime.releaseObject", "child-1", {"objectId": "obj-child-1-5"}), harness.calls)

    def test_scroll_probe_fallbacks_are_non_fatal(self):
        harness, _, tab = make_tab(self)

        # 1. Probe throws an exception -> action still succeeds with unmeasured note.
        def failing_probe_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "Runtime.evaluate":
                raise RuntimeError("Execution context was destroyed")
            return {}

        with patch.object(harness.helpers, "cdp", failing_probe_cdp):
            res = tab.run("scroll(150, x=200, y=200)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("[ok] scroll at (200, 200) dx=0 dy=150 (movement not measured)", res["output"])

        # 2. Target detaches mid-scroll (no window movement, then window movement).
        detached_snapshots = iter([
            {"chain": [{"x": 0, "y": 50, "maxX": 0, "maxY": 300, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 800, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 800, "isWindow": True}], "connected": False},
            {"chain": [{"x": 0, "y": 50, "maxX": 0, "maxY": 300, "isWindow": False}, {"x": 0, "y": 0, "maxX": 0, "maxY": 800, "isWindow": True}], "connected": True},
            {"chain": [{"x": 0, "y": 120, "maxX": 0, "maxY": 800, "isWindow": True}], "connected": False},
        ])

        def detached_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-10"}}
            if method == "DOM.getContentQuads":
                return {"quads": [[10, 10, 110, 10, 110, 110, 10, 110]]}
            if method == "Page.getLayoutMetrics":
                return {"cssVisualViewport": {"offsetX": 0, "offsetY": 0, "pageX": 0, "pageY": 0, "clientWidth": 800, "clientHeight": 600}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": next(detached_snapshots)}}
            return {}

        with patch.object(harness.helpers, "cdp", detached_cdp):
            res = tab.run("scroll(120, id=10)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("target detached during scroll; movement not measured", res["output"])

            res = tab.run("scroll(120, id=10)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("(moved dx=0 dy=120, scroll=(0, 120))", res["output"])

        # 3. Coordinate scroll landing over a cross-origin iframe (unmeasured when window doesn't move; window delta when it does).
        xorigin_snapshots = iter([
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 800, "isWindow": True}], "hitCrossOriginIframe": True, "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 800, "isWindow": True}], "hitCrossOriginIframe": True, "connected": True},
            {"chain": [{"x": 0, "y": 0, "maxX": 0, "maxY": 800, "isWindow": True}], "hitCrossOriginIframe": True, "connected": True},
            {"chain": [{"x": 0, "y": 90, "maxX": 0, "maxY": 800, "isWindow": True}], "hitCrossOriginIframe": True, "connected": True},
        ])

        def xorigin_cdp(method, session_id=None, _response_timeout=5.0, **params):
            harness.calls.append((method, session_id, params))
            if method == "Runtime.evaluate" and "elementFromPoint" in params.get("expression", ""):
                return {"result": {"value": next(xorigin_snapshots)}}
            return {}

        with patch.object(harness.helpers, "cdp", xorigin_cdp):
            res = tab.run("scroll(150, x=250, y=250)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("cross-origin iframe; movement not measured", res["output"])

            res = tab.run("scroll(150, x=250, y=250)")
            self.assertEqual(res["status"], "ok", res)
            self.assertIn("(moved dx=0 dy=90, scroll=(0, 90))", res["output"])

    def test_heap_snapshot_and_memory_metrics_helpers(self):
        import json
        import os
        import queue
        import tempfile

        _, _, no_ws_tab = make_tab(self, ws_url=None)
        self.addCleanup(no_ws_tab.close)
        err = no_ws_tab.run("heap_snapshot()")
        self.assertEqual(err["status"], "error")
        self.assertIn("WebSocket", err["error"])

        harness, _, tab = make_tab(self, ws_url=lambda: "ws://127.0.0.1:9333/devtools/browser/id")
        self.addCleanup(tab.close)

        harness.answers["Performance.getMetrics"] = {
            "metrics": [
                {"name": "JSHeapUsedSize", "value": 4_194_304},
                {"name": "JSHeapTotalSize", "value": 8_388_608},
            ]
        }
        harness.answers["Memory.getDOMCounters"] = {
            "nodes": 120,
            "documents": 2,
            "jsEventListeners": 14,
        }
        metrics_res = tab.run("import json\nprint('METRICS:' + json.dumps(memory_metrics(collect_gc=True)))")
        self.assertEqual(metrics_res["status"], "ok", metrics_res)
        self.assertFalse(tab.effect)
        metrics_line = [line for line in metrics_res["output"].splitlines() if line.startswith("METRICS:")][0][8:]
        self.assertEqual(
            json.loads(metrics_line),
            {
                "jsHeapUsedSize": 4_194_304,
                "jsHeapTotalSize": 8_388_608,
                "nodes": 120,
                "documents": 2,
                "jsEventListeners": 14,
                "gcCollected": True,
            },
        )
        methods = [call[0] for call in harness.calls]
        self.assertIn("HeapProfiler.collectGarbage", methods)
        self.assertIn("Performance.getMetrics", methods)
        self.assertIn("Memory.getDOMCounters", methods)

        class _HeapSocket:
            def __init__(self):
                self.incoming = queue.Queue()
                self.sent = []
                self.closed = False

            def send(self, raw):
                msg = json.loads(raw)
                self.sent.append(msg)
                method = msg["method"]
                if method == "Target.attachToTarget":
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {"sessionId": "heap-sess"}}))
                elif method == "HeapProfiler.takeHeapSnapshot":
                    self.incoming.put(
                        json.dumps(
                            {
                                "method": "HeapProfiler.addHeapSnapshotChunk",
                                "sessionId": "heap-sess",
                                "params": {"chunk": '{"snapshot":{"node_count":0},"nodes":[],"edges":[]}'},
                            }
                        )
                    )
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))
                else:
                    self.incoming.put(json.dumps({"id": msg["id"], "result": {}}))

            def __iter__(self):
                while True:
                    item = self.incoming.get()
                    if item is None:
                        return
                    yield item

            def close(self):
                self.closed = True
                self.incoming.put(None)

        sock = _HeapSocket()
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": home}), patch(
                "websockets.sync.client.connect", return_value=sock
            ):
                snap_res = tab.run(
                    "import json\nsnap = heap_snapshot(collect_gc=True)\nprint('SNAP:' + json.dumps(snap))"
                )
            self.assertEqual(snap_res["status"], "ok", snap_res)
            self.assertIn("[heap-snapshot] ", snap_res["output"])
            snap_line = [line for line in snap_res["output"].splitlines() if line.startswith("SNAP:")][0][5:]
            snap = json.loads(snap_line)
            snap_path = Path(snap["path"])
            self.assertTrue(snap_path.is_file())
            self.assertEqual(snap_path.parent, (Path(home) / "heap-snapshots").resolve())
            self.assertEqual(snap_path.suffix, ".heapsnapshot")
            self.assertEqual(snap["chunkCount"], 1)
            self.assertIs(snap["gcCollected"], True)
            self.assertGreater(snap["sizeBytes"], 0)
            self.assertTrue(sock.closed)


class StreamingTraffic(unittest.TestCase):
    def test_websocket_lifecycle_handshake_redaction_frames_binary_error_and_close(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            {
                "method": "Network.webSocketCreated",
                "session_id": "owned-session",
                "params": {"requestId": "ws-1", "url": "wss://chat.example/ws?room=1"},
            },
            {
                "method": "Network.webSocketWillSendHandshakeRequest",
                "session_id": "owned-session",
                "params": {
                    "requestId": "ws-1",
                    "timestamp": 10.0,
                    "request": {
                        "headers": {
                            "Authorization": "Bearer secret-token",
                            "Cookie": "sid=abc",
                            "X-Api-Key": "key-123",
                            "Sec-WebSocket-Protocol": "json",
                            "X-Trace": "initial",
                        }
                    },
                },
            },
            {
                "method": "Network.webSocketHandshakeResponseReceived",
                "session_id": "owned-session",
                "params": {
                    "requestId": "ws-1",
                    "timestamp": 10.1,
                    "response": {
                        "status": 101,
                        "statusText": "Switching Protocols",
                        "requestHeaders": {"x-trace": "merged", "Proxy-Authorization": "Basic xyz"},
                        "headers": {"Upgrade": "websocket", "Set-Cookie": "ws=1; HttpOnly"},
                    },
                },
            },
            {
                "method": "Network.webSocketFrameSent",
                "session_id": "owned-session",
                "params": {
                    "requestId": "ws-1",
                    "timestamp": 10.2,
                    "response": {"opcode": 1, "mask": True, "payloadData": '{"type":"hello","msg":"world"}'},
                },
            },
            {
                "method": "Network.webSocketFrameReceived",
                "session_id": "owned-session",
                "params": {
                    "requestId": "ws-1",
                    "timestamp": 10.3,
                    "response": {"opcode": 1, "mask": False, "payloadData": "0123456789"},
                },
            },
            {
                "method": "Network.webSocketFrameReceived",
                "session_id": "owned-session",
                "params": {
                    "requestId": "ws-1",
                    "timestamp": 10.4,
                    "response": {"opcode": 2, "mask": False, "payloadData": "/+8A"},
                },
            },
        ]
        router.pump()

        res = tab.run(
            "conns = websockets(urlContains='/ws', state='open')\n"
            "assert len(conns) == 1\n"
            "c = conns[0]\n"
            "assert c == {'requestId': 'ws-1', 'url': 'wss://chat.example/ws?room=1', 'state': 'open', 'status': 101, 'sentCount': 1, 'receivedCount': 2, 'droppedFrames': 0, 'errorMessage': None}\n"
            "c['state'] = 'mutated'\n"
            "assert websockets()[0]['state'] == 'open'\n"
            "f_all = websocket_frames('ws-1')\n"
            "assert 'requestHeaders' not in f_all and 'responseHeaders' not in f_all\n"
            "assert f_all['sentCount'] == 1 and f_all['receivedCount'] == 2\n"
            "assert f_all['hasMore'] is False and f_all['totalMatched'] == 3\n"
            "assert [f['seq'] for f in f_all['frames']] == [1, 2, 3]\n"
            "assert f_all['frames'][0]['direction'] == 'sent' and f_all['frames'][0]['opcode'] == 1\n"
            "assert f_all['frames'][2]['direction'] == 'received' and f_all['frames'][2]['opcode'] == 2 and f_all['frames'][2]['payloadData'] == '/+8A'\n"
            "f_recv = websocket_frames('ws-1', direction='received', since=1, limit=1, max_payload=4)\n"
            "assert len(f_recv['frames']) == 1\n"
            "assert f_recv['hasMore'] is True and f_recv['totalMatched'] == 2\n"
            "assert f_recv['sentCount'] == 1 and f_recv['receivedCount'] == 2\n"
            "assert f_recv['frames'][0] == {'seq': 2, 'direction': 'received', 'opcode': 1, 'timestamp': 10.3, 'payloadData': '0123', 'truncated': True, 'evicted': False, 'totalLength': 10}\n"
            "f_next = websocket_frames('ws-1', direction='received', since=2)\n"
            "assert f_next['hasMore'] is False and f_next['totalMatched'] == 1\n"
            "assert [f['seq'] for f in f_next['frames']] == [3]\n"
            "hs_redacted = websocket_frames('ws-1', include_handshake=True)\n"
            "assert hs_redacted['requestHeaders']['Authorization'] == '[redacted]'\n"
            "assert hs_redacted['requestHeaders']['Cookie'] == '[redacted]'\n"
            "assert hs_redacted['requestHeaders']['X-Api-Key'] == '[redacted]'\n"
            "assert hs_redacted['requestHeaders']['Proxy-Authorization'] == '[redacted]'\n"
            "assert hs_redacted['requestHeaders']['x-trace'] == 'merged'\n"
            "assert 'X-Trace' not in hs_redacted['requestHeaders']\n"
            "assert hs_redacted['requestHeaders']['Sec-WebSocket-Protocol'] == 'json'\n"
            "assert hs_redacted['responseHeaders']['Upgrade'] == 'websocket'\n"
            "assert hs_redacted['responseHeaders']['Set-Cookie'] == '[redacted]'\n"
            "hs_raw = websocket_frames('ws-1', include_handshake=True, redact_sensitive=False)\n"
            "assert hs_raw['requestHeaders']['Authorization'] == 'Bearer secret-token'\n"
            "assert hs_raw['requestHeaders']['Cookie'] == 'sid=abc'\n"
            "assert hs_raw['requestHeaders']['X-Api-Key'] == 'key-123'\n"
            "assert hs_raw['requestHeaders']['Proxy-Authorization'] == 'Basic xyz'\n"
            "assert hs_raw['responseHeaders']['Set-Cookie'] == 'ws=1; HttpOnly'"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertIn("[websocket_frames] warning: output truncated (returned=1, totalMatched=2, limit=1)", res["output"])

        # No warning when result fits within limit
        no_warn = tab.run("f = websocket_frames('ws-1', limit=10)\nassert f['hasMore'] is False and f['totalMatched'] == 3")
        self.assertEqual(no_warn["status"], "ok", no_warn.get("error"))
        self.assertNotIn("[websocket_frames] warning:", no_warn["output"])

        # Error transition
        harness.events.append({
            "method": "Network.webSocketFrameError",
            "session_id": "owned-session",
            "params": {"requestId": "ws-1", "timestamp": 10.5, "errorMessage": "Invalid frame header"},
        })
        err_res = tab.run(
            "conns = websockets(state='error')\n"
            "assert len(conns) == 1\n"
            "assert conns[0]['state'] == 'error' and conns[0]['errorMessage'] == 'Invalid frame header'"
        )
        self.assertEqual(err_res["status"], "ok", err_res.get("error"))

        # Close transition preserves errorMessage
        harness.events.append({
            "method": "Network.webSocketClosed",
            "session_id": "owned-session",
            "params": {"requestId": "ws-1", "timestamp": 10.6},
        })
        closed_res = tab.run(
            "assert websockets(state='open') == []\n"
            "conns = websockets(state='closed')\n"
            "assert len(conns) == 1\n"
            "assert conns[0]['state'] == 'closed' and conns[0]['errorMessage'] == 'Invalid frame header'"
        )
        self.assertEqual(closed_res["status"], "ok", closed_res.get("error"))

    def test_sse_capture_enrichment_filtering_and_truncation(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {
                    "requestId": "sse-1",
                    "type": "EventSource",
                    "request": {"method": "GET", "url": "https://ai.example/api/stream"},
                },
            },
            {
                "method": "Network.responseReceived",
                "session_id": "owned-session",
                "params": {
                    "requestId": "sse-1",
                    "type": "EventSource",
                    "response": {"url": "https://ai.example/api/stream", "status": 200, "mimeType": "text/event-stream"},
                },
            },
            {
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-1", "timestamp": 1.0, "eventName": "delta", "eventId": "e1", "data": "Hello world"},
            },
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {
                    "requestId": "sse-2",
                    "type": "EventSource",
                    "request": {"method": "GET", "url": "https://ai.example/api/status"},
                },
            },
            {
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-2", "timestamp": 1.5, "eventName": "ping", "eventId": "p1", "data": "ok"},
            },
            {
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-1", "timestamp": 2.0, "eventName": "delta", "eventId": "e2", "data": "0123456789"},
            },
        ]
        router.pump()

        res = tab.run(
            "all_ev = sse_events()\n"
            "assert [e['seq'] for e in all_ev] == [1, 2, 3]\n"
            "assert all_ev[0]['url'] == 'https://ai.example/api/stream' and all_ev[0]['status'] == 200\n"
            "all_ev[0]['data'] = 'mutated'\n"
            "assert sse_events(request_id='sse-1')[0]['data'] == 'Hello world'\n"
            "by_url = sse_events(urlContains='/api/stream', event_name='delta', since=1, max_data=4)\n"
            "assert len(by_url) == 1\n"
            "assert by_url[0] == {'requestId': 'sse-1', 'url': 'https://ai.example/api/stream', 'state': 'open', 'status': 200, 'seq': 3, 'eventName': 'delta', 'eventId': 'e2', 'timestamp': 2.0, 'data': '0123', 'truncated': True, 'evicted': False, 'totalLength': 10, 'droppedEvents': 0, 'errorMessage': None}\n"
            "by_limit = sse_events(limit=2)\n"
            "assert isinstance(by_limit, list) and [e['seq'] for e in by_limit] == [1, 2]\n"
            "meta = sse_events(limit=2, include_meta=True)\n"
            "assert isinstance(meta, dict)\n"
            "assert [e['seq'] for e in meta['events']] == [1, 2]\n"
            "assert meta['hasMore'] is True and meta['totalMatched'] == 3\n"
            "assert len(meta['streams']) == 2\n"
            "assert meta['streams'][0] == {'requestId': 'sse-1', 'url': 'https://ai.example/api/stream', 'state': 'open', 'status': 200, 'eventCount': 2, 'droppedEvents': 0, 'errorMessage': None}\n"
            "meta['streams'][0]['state'] = 'mutated'\n"
            "assert sse_events(request_id='sse-1', include_meta=True)['streams'][0]['state'] == 'open'"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertIn("[sse_events] warning: output truncated (returned=2, totalMatched=3, limit=2)", res["output"])

        # No warning when all matched events fit within limit
        no_warn = tab.run("m = sse_events(limit=10, include_meta=True)\nassert m['hasMore'] is False and m['totalMatched'] == 3")
        self.assertEqual(no_warn["status"], "ok", no_warn.get("error"))
        self.assertNotIn("[sse_events] warning:", no_warn["output"])

        # Explicit unknown request_id raises ValueError
        missing = tab.run("sse_events(request_id='missing')")
        self.assertEqual(missing["status"], "error")
        self.assertIn("ValueError", missing["error"])
        self.assertIn("Unknown SSE requestId", missing["error"])

    def test_streaming_ring_buffers_and_http_eviction_isolation(self):
        harness, router, tab = make_tab(self)

        # Exceed WS_CONNECTION_LIMIT
        for i in range(repl.WS_CONNECTION_LIMIT + 5):
            harness.events.append({
                "method": "Network.webSocketCreated",
                "session_id": "owned-session",
                "params": {"requestId": f"ws-{i}", "url": f"wss://x/ws/{i}"},
            })
        # Exceed WS_FRAME_LIMIT on the newest connection, including an oversized payload
        last_ws = f"ws-{repl.WS_CONNECTION_LIMIT + 4}"
        for i in range(repl.WS_FRAME_LIMIT + 7):
            payload = "A" * (repl.STREAM_PAYLOAD_STORE_LIMIT + 25) if i == repl.WS_FRAME_LIMIT + 6 else f"m-{i}"
            harness.events.append({
                "method": "Network.webSocketFrameReceived",
                "session_id": "owned-session",
                "params": {"requestId": last_ws, "timestamp": float(i), "response": {"opcode": 1, "payloadData": payload}},
            })

        # Exceed SSE_STREAM_LIMIT and SSE_EVENT_LIMIT
        for i in range(repl.SSE_STREAM_LIMIT + 4):
            harness.events.append({
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": f"sse-{i}", "type": "EventSource", "request": {"method": "GET", "url": f"https://x/sse/{i}"}},
            })
        last_sse = f"sse-{repl.SSE_STREAM_LIMIT + 3}"
        for i in range(repl.SSE_EVENT_LIMIT + 9):
            data = "B" * (repl.STREAM_PAYLOAD_STORE_LIMIT + 10) if i == repl.SSE_EVENT_LIMIT + 8 else f"e-{i}"
            harness.events.append({
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": last_sse, "timestamp": float(i), "eventName": "message", "eventId": str(i), "data": data},
            })

        # Flood HTTP traffic beyond NETWORK_LIMIT (256)
        for i in range(repl.NETWORK_LIMIT + 50):
            harness.events.append({
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": f"http-{i}", "type": "Fetch", "request": {"method": "GET", "url": f"https://x/api/{i}"}},
            })
        router.pump()

        res = tab.run(
            f"conns = websockets()\n"
            f"assert len(conns) == {repl.WS_CONNECTION_LIMIT}\n"
            f"assert conns[0]['requestId'] == 'ws-5'\n"
            f"assert conns[-1]['requestId'] == {last_ws!r}\n"
            f"assert conns[-1]['droppedFrames'] == 7\n"
            f"assert conns[-1]['receivedCount'] == {repl.WS_FRAME_LIMIT + 7}\n"
            f"wf = websocket_frames({last_ws!r}, limit={repl.WS_FRAME_LIMIT}, max_payload={repl.STREAM_PAYLOAD_STORE_LIMIT + 100})\n"
            f"assert len(wf['frames']) == {repl.WS_FRAME_LIMIT}\n"
            f"assert wf['frames'][0]['seq'] == 8\n"
            f"assert wf['frames'][-1]['truncated'] is True\n"
            f"assert wf['frames'][-1]['totalLength'] == {repl.STREAM_PAYLOAD_STORE_LIMIT + 25}\n"
            f"assert len(wf['frames'][-1]['payloadData']) == {repl.STREAM_PAYLOAD_STORE_LIMIT}\n"
            f"se = sse_events(request_id={last_sse!r}, limit={repl.SSE_EVENT_LIMIT}, max_data={repl.STREAM_PAYLOAD_STORE_LIMIT + 100})\n"
            f"assert len(se) == {repl.SSE_EVENT_LIMIT}\n"
            f"assert se[-1]['droppedEvents'] == 9\n"
            f"assert se[-1]['truncated'] is True\n"
            f"assert se[-1]['totalLength'] == {repl.STREAM_PAYLOAD_STORE_LIMIT + 10}\n"
            f"assert len(se[-1]['data']) == {repl.STREAM_PAYLOAD_STORE_LIMIT}\n"
            f"assert len(network()) == {repl.NETWORK_LIMIT}\n"
            f"assert all(not item['requestId'].startswith('ws-') for item in network())"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertEqual(len(tab.sse_entries), repl.SSE_STREAM_LIMIT)
        self.assertIn(last_sse, tab.sse_entries)

        surviving_ws_frames = [
            frame
            for conn in tab.websocket_entries.values()
            for frame in conn["frames"]
            if frame["payloadData"]
        ]
        surviving_sse_events = [
            ev
            for stream in tab.sse_entries.values()
            for ev in stream["events"]
            if ev["data"]
        ]
        expected_bytes = sum(sys.getsizeof(f["payloadData"]) for f in surviving_ws_frames) + sum(
            sys.getsizeof(e["data"]) for e in surviving_sse_events
        )
        self.assertEqual(len(tab._stream_payloads._records), len(surviving_ws_frames) + len(surviving_sse_events))
        self.assertEqual(tab._stream_payloads._bytes, expected_bytes)

    def test_stream_payload_accounting_after_trimming_and_eviction(self):
        harness, router, tab = make_tab(self)

        # Populate WebSocket connections that will be evicted with non-empty frames,
        # plus a surviving connection that trims frames beyond WS_FRAME_LIMIT.
        for i in range(repl.WS_CONNECTION_LIMIT + 3):
            rid = f"ws-{i}"
            harness.events.append({
                "method": "Network.webSocketCreated",
                "session_id": "owned-session",
                "params": {"requestId": rid, "url": f"wss://x/ws/{i}"},
            })
            harness.events.append({
                "method": "Network.webSocketFrameReceived",
                "session_id": "owned-session",
                "params": {"requestId": rid, "timestamp": float(i), "response": {"opcode": 1, "payloadData": f"ws-init-{i}"}},
            })
        last_ws = f"ws-{repl.WS_CONNECTION_LIMIT + 2}"
        for i in range(repl.WS_FRAME_LIMIT + 4):
            harness.events.append({
                "method": "Network.webSocketFrameSent",
                "session_id": "owned-session",
                "params": {"requestId": last_ws, "timestamp": float(i), "response": {"opcode": 1, "payloadData": f"ws-trim-{i}"}},
            })

        # Populate SSE streams that will be evicted with non-empty events,
        # plus a surviving stream that trims events beyond SSE_EVENT_LIMIT.
        for i in range(repl.SSE_STREAM_LIMIT + 3):
            rid = f"sse-{i}"
            harness.events.append({
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": rid, "type": "EventSource", "request": {"method": "GET", "url": f"https://x/sse/{i}"}},
            })
            harness.events.append({
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": rid, "timestamp": float(i), "eventName": "msg", "eventId": str(i), "data": f"sse-init-{i}"},
            })
        last_sse = f"sse-{repl.SSE_STREAM_LIMIT + 2}"
        for i in range(repl.SSE_EVENT_LIMIT + 5):
            harness.events.append({
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": last_sse, "timestamp": float(i), "eventName": "msg", "eventId": f"t-{i}", "data": f"sse-trim-{i}"},
            })
        router.pump()

        surviving_ws = [
            frame
            for conn in tab.websocket_entries.values()
            for frame in conn["frames"]
            if frame["payloadData"]
        ]
        surviving_sse = [
            ev
            for stream in tab.sse_entries.values()
            for ev in stream["events"]
            if ev["data"]
        ]
        expected_ids = {id(f) for f in surviving_ws} | {id(e) for e in surviving_sse}
        expected_bytes = sum(sys.getsizeof(f["payloadData"]) for f in surviving_ws) + sum(
            sys.getsizeof(e["data"]) for e in surviving_sse
        )
        self.assertEqual(set(tab._stream_payloads._records), expected_ids)
        self.assertEqual(len(tab._stream_payloads._records), len(surviving_ws) + len(surviving_sse))
        self.assertEqual(tab._stream_payloads._bytes, expected_bytes)

        # Verify trimmed records are discarded before payloads.keep enforces STREAM_PAYLOAD_TAB_BYTES.
        payload_chunk = "x" * 100
        two_chunk_budget = 2 * sys.getsizeof(payload_chunk)
        ws_entries = {}
        payloads = repl._StreamPayloads()
        with patch.object(repl, "WS_FRAME_LIMIT", 2), patch.object(repl, "STREAM_PAYLOAD_TAB_BYTES", two_chunk_budget):
            for seq in range(3):
                repl.apply_websocket_event(
                    ws_entries,
                    {
                        "method": "Network.webSocketFrameReceived",
                        "params": {"requestId": "ws-budget", "timestamp": float(seq), "response": {"opcode": 1, "payloadData": payload_chunk}},
                    },
                    payloads,
                )
        kept_frames = list(ws_entries["ws-budget"]["frames"])
        self.assertEqual(len(kept_frames), 2)
        self.assertEqual([f["payloadData"] for f in kept_frames], [payload_chunk, payload_chunk])
        self.assertEqual(payloads._bytes, two_chunk_budget)
        self.assertEqual(len(payloads._records), 2)

        # Verify unrecognized SSE methods do not create entries or trigger eviction.
        sse_entries = {f"s-{i}": {"requestId": f"s-{i}", "url": "", "status": None, "droppedEvents": 0, "events": repl.deque()} for i in range(repl.SSE_STREAM_LIMIT + 1)}
        sse_payloads = repl._StreamPayloads()
        repl.apply_sse_event(
            sse_entries,
            {"method": "Network.loadingFinished", "params": {"requestId": "ignored"}},
            lambda: 1,
            sse_payloads,
        )
        self.assertNotIn("ignored", sse_entries)
        self.assertEqual(len(sse_entries), repl.SSE_STREAM_LIMIT + 1)

    def test_streaming_helpers_are_read_only_validate_inputs_and_capture_child_iframes(self):
        harness, router, tab = make_tab(self)
        tab.on_child_attached("child-session", "owned-session", "frame-child", "https://iframe.example", 1)
        router.register_child("child-session", tab)

        harness.events = [
            {
                "method": "Network.webSocketCreated",
                "session_id": "owned-session",
                "params": {"requestId": "ws-main", "url": "wss://main.example/ws"},
            },
            {
                "method": "Network.webSocketCreated",
                "session_id": "child-session",
                "params": {"requestId": "ws-child", "url": "wss://iframe.example/ws"},
            },
            {
                "method": "Network.webSocketFrameReceived",
                "session_id": "child-session",
                "params": {"requestId": "ws-child", "timestamp": 1.0, "response": {"opcode": 1, "payloadData": "from-iframe"}},
            },
            {
                "method": "Network.requestWillBeSent",
                "session_id": "child-session",
                "params": {"requestId": "sse-child", "type": "EventSource", "request": {"method": "GET", "url": "https://iframe.example/sse"}},
            },
            {
                "method": "Network.eventSourceMessageReceived",
                "session_id": "child-session",
                "params": {"requestId": "sse-child", "timestamp": 2.0, "eventName": "update", "eventId": "1", "data": "iframe-sse"},
            },
        ]
        router.pump()

        # Verify child iframe capture + read-only guarantee (1/0 after calls must produce status='error', not 'outcome_uncertain')
        ro = tab.run(
            "assert {c['requestId'] for c in websockets()} == {'ws-main', 'ws-child'}\n"
            "assert websocket_frames('ws-child')['frames'][0]['payloadData'] == 'from-iframe'\n"
            "ev = sse_events(urlContains='iframe.example')\n"
            "assert len(ev) == 1 and ev[0]['data'] == 'iframe-sse'\n"
            "meta = sse_events(urlContains='iframe.example', include_meta=True)\n"
            "assert meta['totalMatched'] == 1 and meta['hasMore'] is False and len(meta['streams']) == 1\n"
            "1/0"
        )
        self.assertEqual(ro["status"], "error", "streaming helpers are read-only and must not set tab.effect")

        # Validate invalid arguments raise ValueError
        invalid_exprs = [
            "websockets(urlContains='')",
            "websockets(urlContains=123)",
            "websockets(state='invalid')",
            "websockets(state=123)",
            "websocket_frames('')",
            "websocket_frames(123)",
            "websocket_frames('unknown-ws')",
            "websocket_frames('ws-main', direction='both')",
            "websocket_frames('ws-main', limit=0)",
            "websocket_frames('ws-main', limit=True)",
            "websocket_frames('ws-main', since=-1)",
            "websocket_frames('ws-main', since=True)",
            "websocket_frames('ws-main', max_payload=0)",
            "websocket_frames('ws-main', max_payload=False)",
            "sse_events(request_id='')",
            "sse_events(request_id=42)",
            "sse_events(request_id='missing')",
            "sse_events(urlContains='')",
            "sse_events(event_name='')",
            "sse_events(limit=0)",
            "sse_events(limit=True)",
            "sse_events(since=-1)",
            "sse_events(since=False)",
            "sse_events(max_data=0)",
            "sse_events(max_data=True)",
            "sse_events(include_meta='yes')",
            "sse_events(include_meta=1)",
        ]
        for expr in invalid_exprs:
            with self.subTest(expr=expr):
                out = tab.run(expr)
                self.assertEqual(out["status"], "error")
                self.assertIn("ValueError", out["error"])

    def test_active_streaming_traffic_does_not_stall_wait_for_network_idle(self):
        harness, router, tab = make_tab(self)
        # Seed initial WS and SSE connections, then let last_net age
        harness.events = [
            {"method": "Network.webSocketCreated", "session_id": "owned-session", "params": {"requestId": "ws-busy", "url": "wss://x/live"}},
            {"method": "Network.requestWillBeSent", "session_id": "owned-session", "params": {"requestId": "sse-busy", "type": "EventSource", "request": {"method": "GET", "url": "https://x/sse"}}},
        ]
        router.pump()
        tab.last_net = time.monotonic() - 1.0
        baseline_last_net = tab.last_net

        # Inject continuous streaming events on every pump during wait_for_network_idle
        orig_pump = router.pump
        counter = [0]

        def noisy_pump():
            counter[0] += 1
            harness.events.append({
                "method": "Network.webSocketFrameReceived",
                "session_id": "owned-session",
                "params": {"requestId": "ws-busy", "timestamp": float(counter[0]), "response": {"opcode": 1, "payloadData": f"tick-{counter[0]}"}},
            })
            harness.events.append({
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-busy", "timestamp": float(counter[0]), "eventName": "tick", "eventId": str(counter[0]), "data": "beat"},
            })
            return orig_pump()

        router.pump = noisy_pump
        res = tab.run("assert wait_for_network_idle(timeout=0.5, idle_ms=50) is True")
        self.assertEqual(res["status"], "ok", res.get("error"))
        self.assertEqual(tab.last_net, baseline_last_net)
        self.assertEqual(tab.inflight, {})
        self.assertGreaterEqual(counter[0], 1)

    def test_stream_payload_eviction_sets_evicted_and_not_truncated(self):
        harness, router, tab = make_tab(self)
        # Budget fits ~1 payload of 400 chars (sys.getsizeof("a" * 400) ~ 449 bytes) but not 2
        with patch.object(repl, "STREAM_PAYLOAD_TAB_BYTES", 600):
            harness.events = [
                {
                    "method": "Network.webSocketCreated",
                    "session_id": "owned-session",
                    "params": {"requestId": "ws-evict", "url": "wss://x/ws"},
                },
                {
                    "method": "Network.webSocketFrameReceived",
                    "session_id": "owned-session",
                    "params": {"requestId": "ws-evict", "timestamp": 1.0, "response": {"opcode": 1, "payloadData": "W" * 400}},
                },
                {
                    "method": "Network.requestWillBeSent",
                    "session_id": "owned-session",
                    "params": {"requestId": "sse-evict", "type": "EventSource", "request": {"method": "GET", "url": "https://x/sse"}},
                },
                {
                    "method": "Network.eventSourceMessageReceived",
                    "session_id": "owned-session",
                    "params": {"requestId": "sse-evict", "timestamp": 2.0, "eventName": "msg", "eventId": "1", "data": "S" * 400},
                },
                {
                    "method": "Network.webSocketFrameSent",
                    "session_id": "owned-session",
                    "params": {"requestId": "ws-evict", "timestamp": 3.0, "response": {"opcode": 1, "payloadData": "N" * 400}},
                },
            ]
            router.pump()

            res = tab.run(
                "wf = websocket_frames('ws-evict', max_payload=100)\n"
                "assert len(wf['frames']) == 2\n"
                "old_ws, new_ws = wf['frames']\n"
                "assert old_ws['evicted'] is True and old_ws['truncated'] is False\n"
                "assert old_ws['payloadData'] == '' and old_ws['totalLength'] == 400\n"
                "assert new_ws['evicted'] is False and new_ws['truncated'] is True\n"
                "assert new_ws['payloadData'] == 'N' * 100 and new_ws['totalLength'] == 400\n"
                "wf_full = websocket_frames('ws-evict', max_payload=1000)\n"
                "assert wf_full['frames'][1]['evicted'] is False and wf_full['frames'][1]['truncated'] is False\n"
                "assert wf_full['frames'][1]['payloadData'] == 'N' * 400\n"
                "se = sse_events(request_id='sse-evict', max_data=100)\n"
                "assert len(se) == 1\n"
                "assert se[0]['evicted'] is True and se[0]['truncated'] is False\n"
                "assert se[0]['data'] == '' and se[0]['totalLength'] == 400"
            )
            self.assertEqual(res["status"], "ok", res.get("error"))

            # Push a new SSE event to verify retained vs clipped SSE payload
            harness.events.append({
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-evict", "timestamp": 4.0, "eventName": "msg", "eventId": "2", "data": "Z" * 400},
            })
            res2 = tab.run(
                "se_clipped = sse_events(request_id='sse-evict', max_data=50)\n"
                "assert se_clipped[1]['evicted'] is False and se_clipped[1]['truncated'] is True\n"
                "assert se_clipped[1]['data'] == 'Z' * 50 and se_clipped[1]['totalLength'] == 400\n"
                "se_full = sse_events(request_id='sse-evict', max_data=1000)\n"
                "assert se_full[1]['evicted'] is False and se_full[1]['truncated'] is False\n"
                "assert se_full[1]['data'] == 'Z' * 400"
            )
            self.assertEqual(res2["status"], "ok", res2.get("error"))

    def test_sse_lifecycle_loading_finished_and_loading_failed(self):
        harness, router, tab = make_tab(self)
        harness.events = [
            # Non-EventSource requests must not create SSE entries on finish or fail
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": "http-1", "type": "Fetch", "request": {"method": "GET", "url": "https://x/api"}},
            },
            {
                "method": "Network.loadingFinished",
                "session_id": "owned-session",
                "params": {"requestId": "http-1", "timestamp": 1.0, "encodedDataLength": 12},
            },
            {
                "method": "Network.loadingFailed",
                "session_id": "owned-session",
                "params": {"requestId": "http-2", "type": "Fetch", "timestamp": 1.1, "errorText": "net::ERR_FAILED"},
            },
            # SSE stream 1: receives a message, then closes cleanly via loadingFinished
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": "sse-close", "type": "EventSource", "request": {"method": "GET", "url": "https://x/sse/close"}},
            },
            {
                "method": "Network.responseReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-close", "type": "EventSource", "response": {"url": "https://x/sse/close", "status": 200}},
            },
            {
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-close", "timestamp": 2.0, "eventName": "done", "eventId": "1", "data": "bye"},
            },
            {
                "method": "Network.loadingFinished",
                "session_id": "owned-session",
                "params": {"requestId": "sse-close", "timestamp": 2.5, "encodedDataLength": 42},
            },
            # SSE stream 2: receives a message, then fails via loadingFailed
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": "sse-err", "type": "EventSource", "request": {"method": "GET", "url": "https://x/sse/err"}},
            },
            {
                "method": "Network.eventSourceMessageReceived",
                "session_id": "owned-session",
                "params": {"requestId": "sse-err", "timestamp": 3.0, "eventName": "delta", "eventId": "2", "data": "partial"},
            },
            {
                "method": "Network.loadingFailed",
                "session_id": "owned-session",
                "params": {"requestId": "sse-err", "type": "EventSource", "timestamp": 3.5, "errorText": "net::ERR_CONNECTION_RESET"},
            },
            # SSE stream 3: fails before any message (canceled with empty errorText)
            {
                "method": "Network.requestWillBeSent",
                "session_id": "owned-session",
                "params": {"requestId": "sse-early-fail", "type": "EventSource", "request": {"method": "GET", "url": "https://x/sse/early"}},
            },
            {
                "method": "Network.loadingFailed",
                "session_id": "owned-session",
                "params": {"requestId": "sse-early-fail", "type": "EventSource", "timestamp": 4.0, "errorText": "", "canceled": True},
            },
        ]
        router.pump()

        res = tab.run(
            "meta = sse_events(include_meta=True)\n"
            "by_id = {s['requestId']: s for s in meta['streams']}\n"
            "assert set(by_id) == {'sse-close', 'sse-err', 'sse-early-fail'}\n"
            "assert by_id['sse-close'] == {'requestId': 'sse-close', 'url': 'https://x/sse/close', 'state': 'closed', 'status': 200, 'eventCount': 1, 'droppedEvents': 0, 'errorMessage': None}\n"
            "assert by_id['sse-err'] == {'requestId': 'sse-err', 'url': 'https://x/sse/err', 'state': 'error', 'status': None, 'eventCount': 1, 'droppedEvents': 0, 'errorMessage': 'net::ERR_CONNECTION_RESET'}\n"
            "assert by_id['sse-early-fail'] == {'requestId': 'sse-early-fail', 'url': 'https://x/sse/early', 'state': 'error', 'status': None, 'eventCount': 0, 'droppedEvents': 0, 'errorMessage': 'canceled'}\n"
            "close_evs = sse_events(request_id='sse-close')\n"
            "assert len(close_evs) == 1 and close_evs[0]['state'] == 'closed' and close_evs[0]['errorMessage'] is None\n"
            "err_evs = sse_events(request_id='sse-err')\n"
            "assert len(err_evs) == 1 and err_evs[0]['state'] == 'error' and err_evs[0]['errorMessage'] == 'net::ERR_CONNECTION_RESET'\n"
            "early = sse_events(request_id='sse-early-fail', include_meta=True)\n"
            "assert early['events'] == [] and early['totalMatched'] == 0 and early['hasMore'] is False\n"
            "assert early['streams'][0]['state'] == 'error' and early['streams'][0]['errorMessage'] == 'canceled'"
        )
        self.assertEqual(res["status"], "ok", res.get("error"))


if __name__ == "__main__":
    unittest.main()
