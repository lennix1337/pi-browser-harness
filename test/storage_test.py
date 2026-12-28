"""Unit tests for origin-scoped cookie, web storage, and Playwright-compatible storage-state helpers."""
import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PYTHON = Path(__file__).resolve().parents[1] / "python"
sys.path.insert(0, str(PYTHON))
spec = importlib.util.spec_from_file_location("repl", PYTHON / "repl.py")
repl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repl)

import storage  # noqa: E402

ENDPOINT = "http://127.0.0.1:9333"


class FakeAx:
    def __init__(self, cdp, log=print, on_event=None):
        self.cdp, self.log, self.acted = cdp, log, False

    def settle(self, cap_ms=800, quiet_ms=80, since=0):
        return {"why": "quiet"}


class StorageHarness:
    """In-memory browser double simulating CDP cookies and localStorage/sessionStorage."""

    def __init__(self, test, url="https://app.example.com/dashboard"):
        self.url = url
        self.calls = []
        self.cookies = []
        self.local_storage = {}
        self.session_storage = {}
        self.reject_set_cookie = False
        from browser_harness import helpers
        self.helpers = helpers
        for p in (patch.object(helpers, "cdp", self.cdp), patch.object(helpers, "_send", self.send)):
            p.start()
            test.addCleanup(p.stop)

    def cdp(self, method, session_id=None, _response_timeout=5.0, **params):
        self.calls.append((method, session_id, params))
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"url": self.url}}
        if method == "Network.getCookies":
            return {"cookies": [dict(c) for c in self.cookies]}
        if method == "Network.setCookie":
            if self.reject_set_cookie:
                return {"success": False}
            entry = {
                "name": params["name"],
                "value": params["value"],
                "domain": params.get("domain", "app.example.com"),
                "path": params.get("path", "/"),
                "expires": params.get("expires", -1),
                "httpOnly": bool(params.get("httpOnly", False)),
                "secure": bool(params.get("secure", self.url.startswith("https://"))),
                "sameSite": params.get("sameSite", "Lax"),
            }
            self.cookies = [
                c for c in self.cookies
                if not (c["name"] == entry["name"] and c["domain"] == entry["domain"] and c["path"] == entry["path"])
            ]
            self.cookies.append(entry)
            return {"success": True}
        if method == "Network.deleteCookies":
            name = params["name"]
            domain = params.get("domain")
            path = params.get("path")
            self.cookies = [
                c for c in self.cookies
                if not (
                    c["name"] == name
                    and (domain is None or c.get("domain") == domain)
                    and (path is None or c.get("path") == path)
                )
            ]
            return {}
        if method == "Runtime.evaluate":
            expr = params.get("expression", "")
            return self._eval_storage_expr(expr)
        return {}

    def _eval_storage_expr(self, expr):
        store = self.local_storage if '"localStorage"' in expr else self.session_storage
        if ".setItem(" in expr:
            start = expr.index(".setItem(") + len(".setItem(")
            end = expr.index("); return true;", start)
            key, value = json.loads(f"[{expr[start:end]}]")
            store[key] = value
            return {"result": {"value": True}}
        if ".removeItem(" in expr:
            start = expr.index(".removeItem(") + len(".removeItem(")
            end = expr.index(");", start)
            key = json.loads(expr[start:end])
            existed = key in store
            store.pop(key, None)
            return {"result": {"value": existed}}
        if ".clear();" in expr:
            count = len(store)
            store.clear()
            return {"result": {"value": count}}
        if ".getItem(" in expr and "for (let i" not in expr:
            start = expr.index(".getItem(") + len(".getItem(")
            end = expr.rindex(")")
            key = json.loads(expr[start:end])
            return {"result": {"value": store.get(key)}}
        if "for (let i" in expr:
            items = [[k, store[k]] for k in sorted(store)]
            return {"result": {"value": items}}
        return {"result": {"value": None}}

    def send(self, request, response_timeout=5.0):
        if request == {"meta": "drain_events"}:
            return {"events": []}
        return {}


def make_tab(test, url="https://app.example.com/dashboard", **kwargs):
    harness = StorageHarness(test, url=url)
    router = repl.Router(min_interval=0)
    tab = repl.Tab(router, ENDPOINT, "owned-target", "owned-session", ax_factory=FakeAx, **kwargs)
    return harness, tab


class OriginValidationTests(unittest.TestCase):
    def test_rejects_non_http_and_blank_pages(self):
        for bad_url in ("", "about:blank", "chrome://version", "file:///etc/passwd", "data:text/html,hi"):
            with self.subTest(url=bad_url):
                _, tab = make_tab(self, url=bad_url)
                for code in ("cookies()", "cookie_set('a', '1')", "local_storage()", "session_storage()", "storage_state_save()"):
                    res = tab.run(code)
                    self.assertEqual(res["status"], "error")
                    self.assertIn("http(s)", res["error"])


class CookieHelperTests(unittest.TestCase):
    def test_cookies_redacts_by_default_and_supports_raw_and_named_lookup(self):
        harness, tab = make_tab(self)
        harness.cookies = [
            {"name": "session", "value": "super-secret-token", "domain": "app.example.com", "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax", "expires": -1},
            {"name": "theme", "value": "dark", "domain": "app.example.com", "path": "/", "httpOnly": False, "secure": True, "sameSite": "Strict", "expires": 1900000000},
        ]

        res = tab.run("out = cookies()")
        self.assertEqual(res["status"], "ok")
        self.assertFalse(tab.effect)
        listed = tab.namespace["out"]
        self.assertEqual(len(listed), 2)
        self.assertEqual(listed[0]["name"], "session")
        self.assertEqual(listed[0]["value"], "[redacted]")
        self.assertTrue(listed[0]["httpOnly"])
        self.assertEqual(listed[1]["value"], "[redacted]")

        get_calls = [c for c in harness.calls if c[0] == "Network.getCookies"]
        self.assertEqual(get_calls[-1][2], {"urls": ["https://app.example.com/dashboard"]})

        res_raw = tab.run("raw = cookies(redact=False)")
        self.assertEqual(res_raw["status"], "ok")
        self.assertEqual(tab.namespace["raw"][0]["value"], "super-secret-token")

        res_named = tab.run("single = cookies(name='session')")
        self.assertEqual(res_named["status"], "ok")
        self.assertEqual(tab.namespace["single"]["value"], "super-secret-token")

        res_missing = tab.run("missing = cookies(name='nope')")
        self.assertEqual(res_missing["status"], "ok")
        self.assertIsNone(tab.namespace["missing"])

    def test_cookie_set_delete_clear_mutate_active_origin_and_set_effect(self):
        harness, tab = make_tab(self)

        res = tab.run("r = cookie_set('sid', 'tok123', http_only=True, secure=True, same_site='strict', expires=1900000000)")
        self.assertEqual(res["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertEqual(tab.namespace["r"]["httpOnly"], True)
        self.assertEqual(tab.namespace["r"]["sameSite"], "Strict")
        set_call = [c for c in harness.calls if c[0] == "Network.setCookie"][-1][2]
        self.assertEqual(set_call["url"], "https://app.example.com/dashboard")
        self.assertTrue(set_call["httpOnly"])
        self.assertEqual(set_call["sameSite"], "Strict")

        res_cross = tab.run("cookie_set('bad', '1', domain='evil.com')")
        self.assertEqual(res_cross["status"], "error")
        self.assertIn("outside the active origin", res_cross["error"])

        res_del = tab.run("cookie_delete('sid')")
        self.assertEqual(res_del["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertEqual(harness.cookies, [])

        tab.run("cookie_set('a', '1')\ncookie_set('b', '2')")
        self.assertEqual(len(harness.cookies), 2)
        res_clear = tab.run("cleared = cookie_clear()")
        self.assertEqual(res_clear["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertEqual(tab.namespace["cleared"]["cleared"], 2)
        self.assertEqual(harness.cookies, [])

    def test_blocked_profile_wide_cookie_cdp_methods_still_refused(self):
        _, tab = make_tab(self)
        for method in ("Storage.getCookies", "Network.getAllCookies"):
            with self.subTest(method=method):
                res = tab.run(f"cdp({method!r})")
                self.assertEqual(res["status"], "error")
                self.assertIn("refused", res["error"])


class WebStorageHelperTests(unittest.TestCase):
    def test_local_and_session_storage_crud_redaction_and_missing_keys(self):
        harness, tab = make_tab(self)

        self.assertEqual(tab.run("r1 = local_storage_set('feature_x', '1')")["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertEqual(tab.run("r2 = local_storage_set('auth_token', 'jwt-secret')")["status"], "ok")

        self.assertEqual(tab.run("bulk = local_storage()")["status"], "ok")
        self.assertFalse(tab.effect)
        self.assertEqual(tab.namespace["bulk"], {"auth_token": "[redacted]", "feature_x": "[redacted]"})

        self.assertEqual(tab.run("bulk_raw = local_storage(redact=False)")["status"], "ok")
        self.assertEqual(tab.namespace["bulk_raw"], {"auth_token": "jwt-secret", "feature_x": "1"})

        self.assertEqual(tab.run("one = local_storage('feature_x')")["status"], "ok")
        self.assertEqual(tab.namespace["one"], "1")
        self.assertEqual(tab.run("missing = local_storage('does_not_exist')")["status"], "ok")
        self.assertIsNone(tab.namespace["missing"])

        self.assertEqual(tab.run("d1 = local_storage_delete('missing_key')")["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertFalse(tab.namespace["d1"]["existed"])

        self.assertEqual(tab.run("d2 = local_storage_delete('feature_x')")["status"], "ok")
        self.assertTrue(tab.namespace["d2"]["existed"])
        self.assertNotIn("feature_x", harness.local_storage)

        self.assertEqual(tab.run("c1 = local_storage_clear()")["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertEqual(tab.namespace["c1"]["cleared"], 1)
        self.assertEqual(harness.local_storage, {})

        self.assertEqual(tab.run("session_storage_set('step', '2')")["status"], "ok")
        self.assertTrue(tab.effect)
        self.assertEqual(tab.run("s_bulk = session_storage()")["status"], "ok")
        self.assertEqual(tab.namespace["s_bulk"], {"step": "[redacted]"})
        self.assertEqual(tab.run("s_one = session_storage('step')")["status"], "ok")
        self.assertEqual(tab.namespace["s_one"], "2")
        self.assertEqual(tab.run("session_storage_delete('step')")["status"], "ok")
        self.assertEqual(harness.session_storage, {})
        self.assertEqual(tab.run("session_storage_set('k', 'v')\nc2 = session_storage_clear()")["status"], "ok")
        self.assertEqual(tab.namespace["c2"]["cleared"], 1)


class StorageStateSnapshotTests(unittest.TestCase):
    def test_save_and_load_playwright_json_with_0600_and_clear_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": tmp}):
                harness, tab = make_tab(self)
                harness.cookies = [
                    {"name": "sid", "value": "secret-sid", "domain": "app.example.com", "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax", "expires": -1},
                ]
                harness.local_storage = {"feature_x": "1"}

                res_save = tab.run("saved = storage_state_save()")
                self.assertEqual(res_save["status"], "ok")
                self.assertFalse(tab.effect)
                saved = tab.namespace["saved"]
                saved_path = Path(saved["path"])
                self.assertTrue(saved_path.is_file())
                self.assertIn("storage-state", saved_path.parts)
                if os.name == "posix":
                    mode = stat.S_IMODE(saved_path.stat().st_mode)
                    self.assertEqual(mode, 0o600)

                payload = json.loads(saved_path.read_text(encoding="utf-8"))
                self.assertEqual(len(payload["cookies"]), 1)
                self.assertEqual(payload["cookies"][0]["name"], "sid")
                self.assertEqual(payload["cookies"][0]["value"], "secret-sid")
                self.assertTrue(payload["cookies"][0]["httpOnly"])
                self.assertEqual(payload["origins"], [{"origin": "https://app.example.com", "localStorage": [{"name": "feature_x", "value": "1"}]}])

                # Add a cross-origin cookie to the saved file to verify load skips it
                payload["cookies"].append({"name": "other", "value": "x", "domain": "other.example.org", "path": "/"})
                saved_path.write_text(json.dumps(payload), encoding="utf-8")

                # Mutate live state before loading with clear=True
                harness.cookies = [{"name": "stale", "value": "old", "domain": "app.example.com", "path": "/"}]
                harness.local_storage = {"stale_key": "old"}

                res_load = tab.run(f"loaded = storage_state_load({str(saved_path)!r}, clear=True)")
                self.assertEqual(res_load["status"], "ok")
                self.assertTrue(tab.effect)
                loaded = tab.namespace["loaded"]
                self.assertEqual(loaded["cookiesRestored"], 1)
                self.assertEqual(loaded["cookiesSkipped"], 1)
                self.assertEqual(loaded["localStorageRestored"], 1)
                self.assertEqual([c["name"] for c in harness.cookies], ["sid"])
                self.assertEqual(harness.local_storage, {"feature_x": "1"})

                # Load with clear=False preserves existing keys
                harness.local_storage["keep_me"] = "yes"
                res_merge = tab.run(f"merged = storage_state_load({str(saved_path)!r}, clear=False)")
                self.assertEqual(res_merge["status"], "ok")
                self.assertEqual(harness.local_storage, {"feature_x": "1", "keep_me": "yes"})

    def test_path_confinement_rejects_traversal_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": tmp}):
                _, tab = make_tab(self)
                for bad in ("../escape.json", "/etc/passwd.json", "state.txt", "nested/../../escape.json"):
                    with self.subTest(path=bad):
                        res = tab.run(f"storage_state_save({bad!r})")
                        self.assertEqual(res["status"], "error")

                # System temp dir absolute path is allowed
                temp_file = Path(tempfile.gettempdir()) / f"pi-storage-test-{os.getpid()}.json"
                try:
                    res_ok = tab.run(f"storage_state_save({str(temp_file)!r})")
                    self.assertEqual(res_ok["status"], "ok")
                    self.assertTrue(temp_file.is_file())
                finally:
                    temp_file.unlink(missing_ok=True)

    def test_refused_on_remote_host_and_external_default_context_allowed_on_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": tmp}):
                _, away_tab = make_tab(self, away=True)
                res_away_save = away_tab.run("storage_state_save()")
                self.assertEqual(res_away_save["status"], "error")
                self.assertIn("refused", res_away_save["error"])
                res_away_load = away_tab.run("storage_state_load('snap.json')")
                self.assertEqual(res_away_load["status"], "error")
                self.assertIn("refused", res_away_load["error"])

                _, personal_tab = make_tab(self, away=False, captures_downloads=False, browser_context_id=None)
                res_personal = personal_tab.run("storage_state_save()")
                self.assertEqual(res_personal["status"], "error")
                self.assertIn("refused", res_personal["error"])

                _, isolated_tab = make_tab(self, away=False, captures_downloads=False, browser_context_id="ctx-123")
                res_iso = isolated_tab.run("storage_state_save()")
                self.assertEqual(res_iso["status"], "ok")


if __name__ == "__main__":
    unittest.main()
