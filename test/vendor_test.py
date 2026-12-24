import hashlib
import unittest
from pathlib import Path

PYTHON = Path(__file__).resolve().parents[1] / "python"
# browser-use 1.0.12, browser_use/ax.py (MIT). Replace the file and this pin together, never edit the file.
AX_SHA256 = "6a8640138bc56d0d7532feafcebc36cd52dbc2e67449763e1706c728763c9b2a"


class Vendored(unittest.TestCase):
    def test_ax_is_the_pinned_upstream_file_byte_for_byte(self):
        self.assertEqual(hashlib.sha256((PYTHON / "ax.py").read_bytes()).hexdigest(), AX_SHA256)

    def test_the_notice_names_the_license_and_the_pin(self):
        notice = (PYTHON / "ax.NOTICE").read_text(encoding="utf-8")
        self.assertIn("MIT License", notice)
        self.assertIn(AX_SHA256, notice)
        self.assertIn("1.0.12", notice)


if __name__ == "__main__":
    unittest.main()
