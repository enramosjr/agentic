"""Exercise wait_check's real CLI: detached start, blocking wait and every exit state."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "wait_check.py"
sys.path.insert(0, str(SCRIPT.parent))
import process_runtime
import wait_check


class WaitCheckTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup_directory)
        self.log = Path(self.directory.name) / "check.log"
        self.identities = {}
        self.launches = 0

    def cleanup_directory(self):
        # Job termination waits for the supervisor, but Windows can release its
        # descendants' inherited log handles just after that process exits.
        deadline = time.monotonic() + 10
        while Path(self.directory.name).exists():
            try:
                shutil.rmtree(self.directory.name)
            except (PermissionError, NotADirectoryError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
        self.directory.cleanup()

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=timeout)

    def start(self, code):
        self.launches += 1
        ready = self.log.with_name(f'command-ready-{self.launches}')
        code = f'from pathlib import Path; Path({str(ready)!r}).write_text("ready")\n' + code
        result = self.cli("start", "--log", str(self.log), "--", sys.executable, "-c", code)
        self.assertEqual(result.returncode, 0, result.stderr)
        pid = json.loads(result.stdout)["pid"]
        try:
            self.identities[pid] = process_runtime.identity(pid)['birth']
        except ProcessLookupError:
            pass  # A fast command may already have completed; no live owner to kill.
        else:
            self.addCleanup(process_runtime.terminate_tree, pid, self.identities[pid])
        # start is asynchronous. Tests that kill a running check must first
        # observe its actual command, after native Job assignment and resume.
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(ready.exists(), 'actual detached command did not start')
        return pid

    def kill(self, pid):
        birth = self.identities.get(pid)
        if birth is not None:
            process_runtime.terminate_tree(pid, birth)

    def record(self, result):
        lines = [line.removeprefix("wait: ") for line in result.stderr.splitlines() if line.startswith("wait: ")]
        self.assertEqual(len(lines), 1, result.stderr)
        return json.loads(lines[0])

    def test_finished_check_returns_its_exit_code_and_output_tail(self):
        self.start("import sys,time; print('step one'); time.sleep(.3); print('last line'); sys.exit(7)")
        result = self.cli("wait", "--log", str(self.log), "--max", "20")
        self.assertEqual(result.returncode, 7)
        record = self.record(result)
        self.assertEqual((record["state"], record["exit_code"]), ("finished", 7))
        self.assertEqual(result.stdout.splitlines()[-2:], ["step one", "last line"])
        self.assertEqual((self.log.parent / "check.log.exit").read_text(), "7\n")

    def test_passing_check_returns_zero(self):
        self.start("print('ok')")
        result = self.cli("wait", "--log", str(self.log), "--max", "20")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.record(result)["state"], "finished")

    def test_fail_pattern_returns_early_while_check_keeps_running(self):
        pid = self.start("import time; print('window 12 FAIL rms=3', flush=True); time.sleep(60)")
        started = time.monotonic()
        result = self.cli("wait", "--log", str(self.log), "--fail", r"\bFAIL\b", "--max", "20")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(result.returncode, 4)
        record = self.record(result)
        self.assertEqual((record["state"], record["line"]), ("fail-match", "window 12 FAIL rms=3"))
        self.assertTrue(process_runtime.alive(pid))

    def test_done_pattern_returns_zero_before_exit(self):
        self.start("import time; print('capture ready', flush=True); time.sleep(60)")
        result = self.cli("wait", "--log", str(self.log), "--done", "capture ready", "--max", "20")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.record(result)["state"], "done-match")

    @unittest.skipUnless(os.name == 'nt', 'Windows denies deletion of an open log')
    def test_cleanup_waits_for_log_handle_release(self):
        handle = self.log.open('wb')
        release = threading.Timer(.2, handle.close)
        release.start()
        try:
            self.cleanup_directory()
        finally:
            release.join()
            handle.close()
        self.assertFalse(Path(self.directory.name).exists())

    def wait_with_locked_exit_record(self, denials, pid):
        """Windows can deny a read while the exit record is being renamed into place."""
        self.log.write_text("ok\n", encoding='utf-8')
        record = wait_check._exit_path(self.log)
        record.write_text("0\n", encoding='utf-8')
        read_text, remaining = Path.read_text, [denials]

        def locked(path, *args, **kwargs):
            if path == record and remaining[0]:
                remaining[0] -= 1
                raise PermissionError(13, "Permission denied", str(path))
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", locked), mock.patch.object(wait_check, "_alive", lambda _: False):
            return wait_check.wait(self.log, pid=pid, fail=[], done=[], max_seconds=5, interval=.01)

    def test_locked_exit_record_is_read_on_the_next_poll(self):
        code, record = self.wait_with_locked_exit_record(denials=1, pid=None)
        self.assertEqual((code, record["state"]), (0, "finished"))

    def test_locked_exit_record_of_an_exited_supervisor_is_not_lost(self):
        code, record = self.wait_with_locked_exit_record(denials=3, pid=1)
        self.assertEqual((code, record["state"]), (0, "finished"))

    def test_timeout_reports_running_and_leaves_check_alive(self):
        pid = self.start("import time; print('progress 1', flush=True); time.sleep(60)")
        result = self.cli("wait", "--log", str(self.log), "--max", "0.5")
        self.assertEqual(result.returncode, 124)
        self.assertEqual(self.record(result)["state"], "running")
        self.assertTrue(process_runtime.alive(pid))
        self.assertFalse((self.log.parent / "check.log.exit").exists())

    def test_killed_supervisor_is_reported_lost_not_passed(self):
        pid = self.start("import time; time.sleep(60)")
        self.kill(pid)
        result = self.cli("wait", "--log", str(self.log), "--max", "20")
        self.assertEqual(result.returncode, 125)
        self.assertEqual(self.record(result)["state"], "lost")

    def test_external_pid_without_exit_record_is_lost(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.3)"])
        self.log.write_text("external\n")
        result = self.cli("wait", "--log", str(self.log), "--pid", str(child.pid), "--max", "20")
        child.wait()
        self.assertEqual(result.returncode, 125)

    def test_missing_command_and_bad_pattern_fail_closed(self):
        self.assertEqual(self.cli("start", "--log", str(self.log)).returncode, 2)
        self.log.write_text("")
        self.assertEqual(self.cli("wait", "--log", str(self.log), "--fail", "(").returncode, 2)

    def test_live_log_cannot_be_reused_but_finished_one_can(self):
        self.start("import time; time.sleep(60)")
        refused = self.cli("start", "--log", str(self.log), "--", sys.executable, "-c", "print(1)")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("still owns", refused.stderr)
        self.kill(int((self.log.parent / "check.log.pid").read_text()))
        self.cli("wait", "--log", str(self.log), "--max", "5")
        self.start("print('second run')")
        result = self.cli("wait", "--log", str(self.log), "--max", "20")
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "second run"))

    def test_unstartable_command_records_127(self):
        result = self.cli("start", "--log", str(self.log), "--", "/does-not-exist/check")
        self.assertEqual(result.returncode, 0)
        waited = self.cli("wait", "--log", str(self.log), "--max", "20")
        self.assertEqual(waited.returncode, 127)
        self.assertIn("cannot start command", waited.stdout)


if __name__ == "__main__":
    unittest.main()
