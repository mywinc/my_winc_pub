"""Use recorded job shapes to test capacity retries without contacting GitHub."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import retry_macos as mac
from publish import write_once
from test_release import TAG, REF, SHA, SOURCE, run_item


class CapacityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        for file, value in (("source.sha", SOURCE), ("workflow.sha", SHA), ("public.tag", REF),
                            ("run.id", "123"), ("transfer.key", "1" * 64)):
            write_once(self.state / file, value)
        self.gh = Mock()
        self.job = dict(id=99, name="mac (macos-26, arm64)", head_sha=SHA, run_id=123,
                        steps=[], runner_name=None, status="completed", conclusion="cancelled")
        self.jobs = [self.job]
        self.notes = [dict(message="The job was not acquired by Runner of type hosted even after multiple attempts")]
        self.inputs = [dict(name="sealed-" + name, expired=False) for name in
                       ["source", "linux", "windows", "openssh", "verified-windows", "mac-x86_64"]]
        self.gh.read.side_effect = self.read
        self.secrets = set()
        for stub in (patch.object(mac, "managed", side_effect=self.configure),
                     patch.object(mac, "secret_names", side_effect=lambda *_: self.secrets.copy()),
                     patch.object(mac, "cleanup", side_effect=self.clear), patch.object(mac.time, "sleep")):
            stub.start()
            self.addCleanup(stub.stop)

    def configure(self, gh, *args, data):
        self.assertEqual(args, ("gh", "secret", "set", "TRANSFER_KEY", "-R", mac.REPO))
        self.secrets.add("TRANSFER_KEY")

    def clear(self, gh, repo, owned):
        self.assertEqual(owned, {"TRANSFER_KEY"})
        self.secrets.difference_update(owned)

    def read(self, path):
        if path.endswith("/runs/123"):
            return run_item(status="completed", conclusion="cancelled", run_attempt=1 + self.gh.invoke.call_count)
        if "/jobs?" in path:
            return dict(total_count=len(self.jobs), jobs=self.jobs)
        if path.endswith("/annotations"):
            return self.notes
        if "/artifacts?" in path:
            return dict(total_count=len(self.inputs), artifacts=self.inputs)
        self.fail("Unexpected read")

    def test_rerun_one_unassigned_job(self):
        mac.retry(self.gh, self.state, TAG)
        self.gh.invoke.assert_called_once_with("api", "--method", "POST", mac.BASE + "/actions/jobs/99/rerun")
        self.assertFalse(self.secrets)

    def add_password_failure(self):
        self.jobs.append(dict(name="windows-checks", status="completed", conclusion="success"))
        self.jobs.append(dict(name="accounts", id=101, status="completed", conclusion="failure",
                              run_id=123, head_sha=SHA, steps=[
                                  dict(name=mac.PASSWORD, conclusion="failure"),
                                  dict(name=mac.KEY, conclusion="success"),
                                  dict(name=mac.PANEL, conclusion="success")]))

    def test_verify_only_keeps_password_failure_and_retries_only_the_mac(self):
        self.add_password_failure()
        self.rejected()
        mac.retry(self.gh, self.state, TAG, verify_only=True)
        self.gh.invoke.assert_called_once_with("api", "--method", "POST", mac.BASE + "/actions/jobs/99/rerun")
        self.assertFalse(self.secrets)

    def test_verify_only_refuses_unverified_other_jobs(self):
        self.add_password_failure()
        for field, value in (("run_id", 100), ("head_sha", SOURCE), ("steps", self.jobs[-1]["steps"][:2])):
            with self.subTest(field=field), patch.dict(self.jobs[-1], {field: value}):
                with self.assertRaises(SystemExit):
                    mac.retry(self.gh, self.state, TAG, verify_only=True)
        self.jobs[-1]["steps"][1]["conclusion"] = "failure"
        with self.assertRaises(SystemExit):
            mac.retry(self.gh, self.state, TAG, verify_only=True)
        self.gh.invoke.assert_not_called()
        mac.managed.assert_not_called()

    def rejected(self):
        with self.assertRaises(SystemExit):
            mac.retry(self.gh, self.state, TAG)
        self.gh.invoke.assert_not_called()
        mac.managed.assert_not_called()

    def test_other_failures_and_started_jobs_cannot_be_retried(self):
        self.jobs.append(dict(status="completed", conclusion="failure"))
        self.rejected()
        self.jobs.pop()
        self.job["steps"] = [{"name": "Build"}]
        self.rejected()

    def test_requires_annotation_and_all_previous_inputs(self):
        self.inputs[0]["expired"] = True
        self.rejected()
        self.inputs[0]["expired"] = False
        self.notes.clear()
        self.rejected()

    def test_ambiguous_network_failure_cleans_up_without_replaying(self):
        self.gh.invoke.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            mac.retry(self.gh, self.state, TAG)
        self.assertEqual(self.gh.invoke.call_count, 1)
        self.assertFalse(self.secrets)


if __name__ == "__main__":
    unittest.main()
