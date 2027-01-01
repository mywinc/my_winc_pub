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
    def release_failure(self, log):
        result = subprocess.CompletedProcess([], 1, stdout=log)
        with patch.object(desktop.subprocess, "run", return_value=result), redirect_stdout(StringIO()) as out:
            with self.assertRaises(SystemExit) as error:
                desktop.run("release manifest and binary imports", "python", "check_release.py")
        self.assertEqual(str(error.exception), "Failed during release manifest and binary imports (exit 1)")
        return out.getvalue().splitlines()

    def test_release_failure_reports_only_known_archive_count_and_traceback_lines(self):
        log = (b"Verified portable archive mywinc.codex.zip: 8 files\r\n"
               b"Verified portable archive mywinc.codex.zip: 8 files\n"
               b"Verified portable archive MyWinc-Windows-x64-Portable.zip: 1314 files\n"
               b"Verified portable archive private.zip: 42 files\n"
               b"Traceback (most recent call last):\n"
               b'  File "/private/work/check_release.py", line 190, in <module>\n'
               b'  File "C:\\private\\runtime_imports.py", line 36, in private_method\r\n'
               b'  File "private_check_release.py", line 54, in other\n'
               b'  File "runtime_imports.py", line 123456, in other\n'
               b'  File "check_release.py", line 17\n'
               b"ValueError: private path C1234 E0001 1314 test-ui.ps1:312 internal.rs:9:4\n"
               b"test private::test ... FAILED\n")
        self.assertEqual(self.release_failure(log), [
            "Checking release manifest and binary imports", "Verified portable archives 2 of 7",
            "Release check line 190", "Runtime imports line 36", "Release check line 17"])

    def test_release_failure_before_or_after_archive_checks_stays_a_failure(self):
        for count in (0, 7):
            log = b"".join(f"Verified portable archive {name}: 5 files\n".encode("ascii")
                           for name in sorted(desktop.PORTABLE_ARCHIVES)[:count])
            with self.subTest(count=count):
                self.assertEqual(self.release_failure(log + b"private error \xff 1314\n"), [
                    "Checking release manifest and binary imports", f"Verified portable archives {count} of 7"])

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
