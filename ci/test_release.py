"""State handling and dispatch checks using local fixtures only."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release
import start
from publish import WORKFLOW, state_value, write_once

REPO = "mywinc/my_winc_pub"
SOURCE, SHA, TAG = "a" * 40, "b" * 40, "v1.2.3-rc.1"
REF = TAG + "+ci.2"


def run_item(**changes):
    item = dict(id=123, repository={"full_name": REPO}, head_repository={"full_name": REPO},
                head_branch=REF, head_sha=SHA, path=WORKFLOW, event="push")
    return dict(item, **changes)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        home = patch.object(Path, "home", return_value=self.state)
        home.start()
        self.addCleanup(home.stop)
        write_once(self.state / "transfer.key", "a" * 64)
        self.gh = Mock()

    def recover(self):
        release.recover_run(self.gh, REPO, self.state, TAG, REF, SOURCE, SHA)

    def test_only_one_dispatch_per_repo_and_host(self):
        with start.dispatch_lock(REPO):
            with self.assertRaises(SystemExit), start.dispatch_lock(REPO):
                self.fail("Concurrent writer acquired the same repository")
            with start.dispatch_lock("mywinc/my_winc_android_pub"):
                pass
        with start.dispatch_lock(REPO):
            pass

    def test_lost_run_id_recovered_from_paged_listing_without_push(self):
        self.gh.read.side_effect = [
            dict(total_count=0, secrets=[]),
            dict(total_count=101, workflow_runs=[run_item(head_branch=TAG)] * 100),
            dict(total_count=101, workflow_runs=[run_item()])]
        self.recover()
        self.gh.private_target.assert_called_once_with(REPO[:-4], TAG, SOURCE)
        self.gh.tag.assert_called_once_with(REPO, REF, SHA)
        self.assertEqual(state_value(self.state / "run.id", "[0-9]+"), "123")
        self.gh.invoke.assert_not_called()

    def test_no_implicit_cleanup_or_overwrite_of_existing_configuration(self):
        self.gh.read.return_value = dict(total_count=1, secrets=[dict(name="TRANSFER_KEY")])
        with self.assertRaises(SystemExit):
            self.recover()
        self.gh.invoke.assert_not_called()
        self.assertFalse((self.state / "run.id").exists())

    def test_cannot_adopt_unrelated_or_ambiguous_runs(self):
        for entries in ([], [run_item(), run_item(id=432)], [run_item(head_branch=TAG)],
                        [run_item(event="workflow_dispatch")], [run_item(head_sha=SOURCE)],
                        [run_item(path=".github/workflows/verify.yml")],
                        [run_item(head_repository={"full_name": "different/fork"})]):
            self.gh.read.side_effect = [dict(total_count=0, secrets=[]),
                                        dict(total_count=len(entries), workflow_runs=entries)]
            with self.subTest(entries=entries), self.assertRaises(SystemExit):
                self.recover()
            self.assertFalse((self.state / "run.id").exists())

    def test_write_once_preserves_existing_receipt(self):
        path = self.state / "run.id"
        write_once(path, "123")
        with self.assertRaises(FileExistsError):
            write_once(path, "456")
        self.assertEqual(state_value(path, "[0-9]+"), "123")

    @patch("release.time.sleep")
    def test_cleanup_only_removes_explicit_files_for_this_run(self, _sleep):
        unrelated = dict(name="other-output", id=4)
        ours = dict(name="sealed-source", id=3, workflow_run=dict(id=123, head_sha=SHA))
        self.gh.read.side_effect = [dict(total_count=2, artifacts=[ours, unrelated]),
                                    dict(total_count=1, artifacts=[unrelated])]
        release.cleanup(self.gh, REPO, "123", SHA, {"source"})
        self.gh.invoke.assert_called_once_with("api", "--hostname", "github.com", "--method", "DELETE",
                                               "repos/" + REPO + "/actions/artifacts/3")
        self.gh.invoke.reset_mock()
        ours["workflow_run"]["id"] = 456
        self.gh.read.side_effect = [dict(total_count=1, artifacts=[ours])]
        with self.assertRaises(SystemExit):
            release.cleanup(self.gh, REPO, "123", SHA, {"source"})
        self.gh.invoke.assert_not_called()


if __name__ == "__main__":
    unittest.main()
