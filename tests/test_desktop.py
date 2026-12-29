"""No user-window interaction. Optional Windows test creates a private, non-visible window."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp import desktop

# The child creates a non-visible window with a built-in Windows class. Even a broken
# startup implementation cannot display it or input text into the user's desktop.
CHILD = r"""
import ctypes as c, sys, time
from pathlib import Path
from ctypes import wintypes as w
user = c.WinDLL("user32", use_last_error=True)
create = user.CreateWindowExW
create.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int,
                   c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p]
create.restype = w.HWND
window = create(0, "STATIC", "", 0, 0, 0, 32, 32, None, None, None, None)
if not window:
    raise c.WinError(c.get_last_error())
root = Path(sys.argv[1])
(root / "ready").touch()
for tick in range(250):
    if (root / "done").exists():
        break
    time.sleep(0.04)
user.DestroyWindow(w.HWND(window))
(root / "closed").touch()
"""


class Desktop(unittest.TestCase):
    def test_no_user_chosen_desktop_names(self):
        self.assertEqual(desktop._name(9444), "DoubaoMCP-9444")
        for value in ("Default", 0, -1, 65536, True, "9444"):
            with self.assertRaises(desktop.CDPError):
                desktop._name(value)

    def test_reject_wrong_or_shared_window(self):
        for matches in [[False], [True, True], [True, False]]:
            fake = Mock()
            fake.name.return_value = "doubaomcp-9444"
            fake.has_window.side_effect = matches
            with patch.object(desktop, "_API", return_value=fake):
                if matches == [True, False]:
                    desktop.verify(9444, 27)
                else:
                    with self.assertRaises(desktop.CDPError):
                        desktop.verify(9444, 27)
                self.assertEqual(fake.close.call_count, len(matches))

    def test_active_or_unknown_desktop_blocks_creation(self):
        fake = Mock()
        fake.ensure_inactive.side_effect = desktop.CDPError("active")
        with patch.object(desktop, "_API", return_value=fake):
            with self.assertRaises(desktop.CDPError), desktop.spawn(["unused"], 9444):
                self.fail("spawned")
        fake.create.assert_not_called()
        fake.start.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32" and os.getenv("DOUBAO_TEST_DESKTOP") == "1",
                         "opt-in: Windows non-visible test fixture")
    def test_real_window_on_other_desktop(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def wait_file(name):
                for _ in range(200):
                    if (root / name).exists():
                        return
                    time.sleep(0.04)
                self.fail("missing child signal " + name)

            with desktop.spawn([sys.executable, "-I", "-B", "-c", CHILD, folder], 49339) as pid:
                try:
                    wait_file("ready")
                    desktop.verify(49339, pid)
                    with self.assertRaises(desktop.CDPError):
                        desktop.verify(49339, os.getpid())
                finally:
                    (root / "done").touch()
                    wait_file("closed")


if __name__ == "__main__":
    unittest.main()
