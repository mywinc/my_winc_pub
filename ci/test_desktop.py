"""Verify public diagnostic output using fixtures only."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop


class DesktopChecks(unittest.TestCase):
    def test_shell_failure_omits_paths_and_messages(self):
        log = (b"At C:\\private\\test-ui.ps1:312 char:4\r\n+ secret command\r\n"
               b"at test-password.ps1: line 21\r\nat test-ui.ps1:123456\r\n")
        failure = subprocess.CompletedProcess([], 1, stdout=log)
        with patch.object(desktop.subprocess, "run", return_value=failure), redirect_stdout(StringIO()) as out:
            with self.assertRaises(SystemExit):
                desktop.run("panel", "powershell.exe")
        self.assertEqual(out.getvalue().splitlines(), [
            "Checking panel", "Fixture ui line 312", "Fixture password line 21"])

    def test_panel_requires_all_six_distinct_images_and_propagates_failure(self):
        png = b"\x89PNG\r\n\x1a\n" + bytes(4096)
        with tempfile.TemporaryDirectory() as path, patch.dict(desktop.os.environ, RUNNER_TEMP=path):
            root = Path(path)
            for mode in ("complete", "incomplete", "failed"):
                def render(label, script, flag, source, target, output, *, desktop):
                    self.assertTrue(desktop)
                    self.assertEqual(source, root.resolve())
                    self.assertEqual((flag, target), ("-Root", "-Output"))
                    for i in range(1, 6):
                        (output / f"0{i}-panel.png").write_bytes(png)
                    (output / "01-copy.png").write_bytes(png)
                    (output / "06-panel.png").write_bytes(bytes(4100) if mode == "incomplete" else png)
                    if mode == "failed":
                        raise SystemExit("panel failed")

                with self.subTest(mode=mode), patch.object(desktop, "powershell", side_effect=render), \
                        redirect_stdout(StringIO()) as out:
                    if mode == "complete":
                        desktop.panel_checks(root)
                    else:
                        with self.assertRaises(ValueError if mode == "incomplete" else SystemExit):
                            desktop.panel_checks(root)
                    self.assertEqual(out.getvalue().strip(), "Panel renders " +
                                     ("5" if mode == "incomplete" else "6") + " of 6")
                    self.assertEqual(list(root.iterdir()), [])
