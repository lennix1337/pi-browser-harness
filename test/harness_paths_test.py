import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import harness_paths
from harness_paths import harness_home, is_within, resolve_artifact_path


class HarnessHomeTests(unittest.TestCase):
    def test_default_fallback_when_env_unset_or_empty(self):
        expected = Path.home() / ".cache" / "pi-browser-harness"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PI_BROWSER_HARNESS_HOME", None)
            self.assertEqual(harness_home(), expected)
            self.assertEqual(harness_home(resolve=True), expected.expanduser().resolve())

        with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": ""}):
            self.assertEqual(harness_home(), expected)

    def test_env_and_explicit_home_dir_override(self):
        with tempfile.TemporaryDirectory() as env_dir, tempfile.TemporaryDirectory() as explicit_dir:
            with patch.dict(os.environ, {"PI_BROWSER_HARNESS_HOME": env_dir}):
                self.assertEqual(harness_home(), Path(env_dir))
                self.assertEqual(harness_home(resolve=True), Path(env_dir).resolve())
                self.assertEqual(harness_home(explicit_dir), Path(explicit_dir))
                self.assertEqual(harness_home(explicit_dir, resolve=True), Path(explicit_dir).resolve())

    def test_resolve_flag_preserves_unresolved_vs_resolved_paths(self):
        rel = Path("relative-harness-home")
        self.assertEqual(harness_home(rel, resolve=False), rel)
        self.assertFalse(harness_home(rel, resolve=False).is_absolute())
        self.assertEqual(harness_home(rel, resolve=True), rel.expanduser().resolve())
        self.assertTrue(harness_home(rel, resolve=True).is_absolute())


class IsWithinTests(unittest.TestCase):
    def test_containment_and_sibling_prefix_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "base"
            self.assertTrue(is_within(root, root))
            self.assertTrue(is_within(root / "nested" / "file.json", root))
            self.assertFalse(is_within(Path(tmp).resolve() / "base2" / "file.json", root))
            self.assertFalse(is_within(Path(tmp).resolve() / "other.json", root))


class ResolveArtifactPathTests(unittest.TestCase):
    def test_default_filename_format_and_target_sanitization(self):
        with tempfile.TemporaryDirectory() as home:
            with patch.object(harness_paths.time, "time", return_value=1700000000.123):
                path = resolve_artifact_path(
                    None,
                    subdir="storage-state",
                    target="TAB_1234567890EXTRA",
                    default_target="state",
                    extensions=(".json",),
                    home_dir=home,
                )
            self.assertEqual(path, (Path(home) / "storage-state").resolve() / "TAB_12345678-1700000000123.json")

            with patch.object(harness_paths.time, "time", return_value=1700000000.5):
                fallback = resolve_artifact_path(
                    None,
                    subdir="traces",
                    target="!!!///",
                    default_target="trace",
                    extensions=(".json", ".json.gz"),
                    home_dir=home,
                )
            self.assertEqual(fallback, (Path(home) / "traces").resolve() / "trace-1700000000500.json")

    def test_require_path_rejects_none_with_expected_message(self):
        with tempfile.TemporaryDirectory() as home:
            with self.assertRaises(ValueError) as ctx:
                resolve_artifact_path(
                    None,
                    subdir="storage-state",
                    default_target="state",
                    extensions=(".json",),
                    home_dir=home,
                    require_path=True,
                )
            self.assertEqual(
                str(ctx.exception),
                "file_path is required and must be a .json path inside storage-state or the temp directory",
            )

    def test_invalid_text_and_extension_validation(self):
        with tempfile.TemporaryDirectory() as home:
            for bad in ("", "bad\nname.json", "bad\rname.json", "bad\0name.json", "a" * 4097, 123):
                with self.subTest(bad=bad), self.assertRaises(ValueError) as ctx:
                    resolve_artifact_path(bad, subdir="storage-state", extensions=(".json",), home_dir=home)
                self.assertEqual(str(ctx.exception), "file_path must be a non-empty string (<= 4096 chars, no CR/LF/NUL)")

            with self.assertRaises(ValueError) as ctx_single:
                resolve_artifact_path("state.txt", subdir="storage-state", extensions=(".json",), home_dir=home)
            self.assertEqual(str(ctx_single.exception), "file_path must end with .json")

            with self.assertRaises(ValueError) as ctx_multi:
                resolve_artifact_path("trace.txt", subdir="traces", extensions=(".json", ".json.gz"), home_dir=home)
            self.assertEqual(str(ctx_multi.exception), "file_path must end with .json or .json.gz")

            upper = resolve_artifact_path("nested/TRACE.JSON.GZ", subdir="traces", extensions=(".json", ".json.gz"), home_dir=home)
            self.assertEqual(upper, (Path(home) / "traces" / "nested" / "TRACE.JSON.GZ").resolve())

    def test_relative_escape_rejected(self):
        with tempfile.TemporaryDirectory() as home:
            artifact_dir = (Path(home) / "storage-state").resolve()
            for bad in ("../escape.json", "nested/../../escape.json"):
                with self.subTest(bad=bad), self.assertRaises(ValueError) as ctx:
                    resolve_artifact_path(bad, subdir="storage-state", extensions=(".json",), home_dir=home)
                self.assertEqual(str(ctx.exception), f"relative file_path cannot escape {artifact_dir}")

    def test_absolute_path_root_boundaries_and_temp_dir(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as isolated_tmp:
            home_root = Path(home).resolve()
            state_dir = (home_root / "storage-state").resolve()
            traces_dir = (home_root / "traces").resolve()
            sibling_in_home = home_root / "other" / "file.json"
            in_state = state_dir / "ok.json"
            in_temp = Path(isolated_tmp) / "pi-harness-paths-test.json"
            outside = Path("/etc/passwd.json") if os.name != "nt" else Path("C:/Windows/outside.json")

            with patch.object(harness_paths.tempfile, "gettempdir", return_value=isolated_tmp):
                # allow_home_root=False permits only subdir and system temp
                self.assertEqual(
                    resolve_artifact_path(str(in_state), subdir="storage-state", extensions=(".json",), home_dir=home, allow_home_root=False),
                    in_state.resolve(),
                )
                self.assertEqual(
                    resolve_artifact_path(str(in_temp), subdir="storage-state", extensions=(".json",), home_dir=home, allow_home_root=False),
                    in_temp.resolve(),
                )
                with self.assertRaises(ValueError) as ctx_state:
                    resolve_artifact_path(
                        str(sibling_in_home),
                        subdir="storage-state",
                        extensions=(".json",),
                        home_dir=home,
                        allow_home_root=False,
                    )
                self.assertEqual(
                    str(ctx_state.exception),
                    f"file_path must stay within {state_dir} or the system temp directory; pass a relative filename to save under {state_dir}",
                )

                # allow_home_root=True permits any path under home_root or system temp
                self.assertEqual(
                    resolve_artifact_path(
                        str(sibling_in_home),
                        subdir="traces",
                        extensions=(".json", ".json.gz"),
                        home_dir=home,
                        allow_home_root=True,
                    ),
                    sibling_in_home.resolve(),
                )
                self.assertEqual(
                    resolve_artifact_path(
                        str(in_temp),
                        subdir="traces",
                        extensions=(".json", ".json.gz"),
                        home_dir=home,
                        allow_home_root=True,
                    ),
                    in_temp.resolve(),
                )
                with self.assertRaises(ValueError) as ctx_trace:
                    resolve_artifact_path(
                        str(outside),
                        subdir="traces",
                        extensions=(".json", ".json.gz"),
                        home_dir=home,
                        allow_home_root=True,
                    )
                self.assertEqual(
                    str(ctx_trace.exception),
                    f"file_path must stay within {home_root} or the system temp directory; pass a relative filename to save under {traces_dir}",
                )

    def test_module_is_stdlib_only(self):
        python_dir = str(Path(__file__).resolve().parents[1] / "python")
        code = (
            f"import sys; sys.path.insert(0, {python_dir!r}); "
            "import harness_paths; "
            "assert 'cdp_session' not in sys.modules; "
            "assert 'websockets' not in sys.modules"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
