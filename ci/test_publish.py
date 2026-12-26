"""Offline release recovery checks. Run with python3 -I -B ci/test_publish.py."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish


SOURCE, WORKFLOW = "a" * 40, "b" * 40
TARGET = "mywinc/my_winc"
TAG, RUN = "v1.2.3-rc.1", "12345"


class FakeGitHub:
    """Store remote state independently of each client response, including lost ones."""

    def __init__(self, test, target):
        self.test, self.target = test, target
        self.endpoint = f"repos/{target}/releases/42"
        self.items = []
        self.writes = []
        self.interrupt = None
        self.hidden_reads = 0

    def verify_run(self, repo, tag, run_id, workflow):
        self.test.assertEqual((repo, tag, run_id, workflow),
                              (self.target + "_pub", TAG + "+ci.2", RUN, WORKFLOW))

    def private_target(self, repo, tag, source):
        self.test.assertEqual((repo, tag, source), (self.target, TAG, SOURCE))

    def releases(self, repo, tag):
        self.test.assertEqual((repo, tag), (self.target, TAG))
        if self.hidden_reads:
            self.hidden_reads -= 1
            return []
        return copy.deepcopy(self.items)

    def read(self, endpoint):
        self.test.assertEqual(endpoint, self.endpoint)
        return copy.deepcopy(self.items[0])

    def invoke(self, *args, **kwargs):
        def value(key):
            return args[args.index(key) + 1]

        if args[:2] == ("release", "create"):
            self.test.assertTrue((self.test.state / "create-requested").is_file())
            self.test.assertEqual((args[2], value("-R")), (TAG, self.target))
            self.test.assertIn("--draft", args)
            self.test.assertIn("--verify-tag", args)
            self.test.assertFalse(self.items)
            self.writes.append("create")
            if self.interrupt == "lost-request":
                return None
            self.items.append(dict(id=42, name=value("--title"), body=value("--notes"),
                                   tag_name=TAG, draft=True, prerelease="--prerelease" in args,
                                   assets=[]))
            if self.interrupt == "delayed":
                self.hidden_reads = 2
        elif value("--method") == "POST":
            file = Path(value("--input"))
            self.test.assertIn(f"https://uploads.github.com/{self.endpoint}/assets?name={file.name}", args)
            assets = self.items[0]["assets"]
            self.test.assertNotIn(file.name, [a["name"] for a in assets])
            self.writes.append(file.name)
            assets.append(dict(name=file.name, size=file.stat().st_size, state="uploaded",
                               digest="sha256:" + publish.sha256(file)))
        else:
            self.test.assertEqual(value("--method"), "PATCH")
            self.test.assertIn(self.endpoint, args)
            self.test.assertIn("draft=false", args)
            self.test.assertIn("make_latest=false", args)
            self.test.assertEqual(self.test.hashes, json.loads((self.test.state / "verified.json").read_text()))
            self.writes.append("patch")
            if self.interrupt == "before-patch":
                raise InterruptedError
            self.items[0]["draft"] = False
        if self.interrupt == self.writes[-1]:
            raise InterruptedError
        return None  # Timeouts are possible even when the write completed.


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir(mode=0o700)
        self.dist = Path(tmp.name) / "dist"
        self.dist.mkdir()
        self.args = SimpleNamespace(state=self.state, tag=TAG, run_id=RUN, retry_create=False)
        for name, value in (("source.sha", SOURCE), ("workflow.sha", WORKFLOW),
                            ("run.id", RUN), ("public.tag", TAG + "+ci.2")):
            publish.write_once(self.state / name, value)
        self.configure(False)
        sleep = patch.object(publish.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.addCleanup(os.umask, os.umask(0o077))

    def configure(self, android):
        self.android = android
        self.gh = FakeGitHub(self, TARGET + ("_android" if android else ""))
        names = publish.ANDROID | {"my_winc_android.apk", "signature.txt"} if android else publish.DESKTOP
        for file in self.dist.iterdir():
            file.unlink()
        for name in names - {"SHA256SUMS"}:
            (self.dist / name).write_text(SOURCE if name == "commit.txt" else name)
        (self.dist / "SHA256SUMS").write_text("".join(
            f"{publish.sha256(self.dist / name)}  {name}\n" for name in sorted(names - {"SHA256SUMS"})))
        self.hashes = publish.validate(self.dist, names, SOURCE)

    def send(self):
        publish.publish(self.gh, self.gh.target, self.args, SOURCE, WORKFLOW,
                        self.dist, self.hashes, self.android)

    def check(self):
        before = {file.name: file.read_bytes() for file in self.state.iterdir()}
        writes = list(self.gh.writes)
        command = ["publish.py", TAG, RUN, "--state", str(self.state), "--check-only"]
        try:
            with patch.object(sys, "argv", command), patch.object(publish, "GitHub", return_value=self.gh), \
                    patch.object(publish, "public_checkout", return_value=self.gh.target + "_pub"):
                publish.main()
        finally:
            self.assertEqual(before, {file.name: file.read_bytes() for file in self.state.iterdir()})
            self.assertEqual(self.gh.writes, writes)

    def interrupt(self, at):
        self.gh.interrupt = at
        with self.assertRaises(InterruptedError):
            self.send()
        self.gh.interrupt = None

    def test_prepared_marker_resumes_without_replacement(self):
        self.check()
        marker = publish.draft_marker(self.args, TARGET, SOURCE, WORKFLOW, True)
        self.check()
        self.send()
        self.assertIn(marker, self.gh.items[0]["body"])
        self.assertEqual(self.gh.writes.count("create"), 1)
        for file in self.state.iterdir():
            self.assertEqual(file.stat().st_mode & 0o077, 0)

    def test_legacy_unknown_request_is_never_replayed_automatically(self):
        scope = f"{TARGET}@{SOURCE}/{TAG}/{RUN}/{WORKFLOW}"
        publish.write_once(self.state / "publication", scope + "\n" + "c" * 32)
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(self.gh.writes, [])
        self.args.retry_create = True
        self.send()
        self.assertIn("c" * 32, self.gh.items[0]["body"])

    def test_dropped_request_requires_explicit_retry(self):
        self.gh.interrupt = "lost-request"
        with self.assertRaises(SystemExit):
            self.send()
        self.gh.interrupt = None
        with self.assertRaises(SystemExit):
            self.check()
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(self.gh.writes, ["create"])
        self.args.retry_create = True
        self.send()
        self.assertEqual(self.gh.writes.count("create"), 2)

    def test_delayed_acceptance_reconciles_without_another_create(self):
        self.gh.interrupt = "delayed"
        self.send()
        self.assertEqual(self.gh.writes.count("create"), 1)
        self.assertFalse(self.gh.items[0]["draft"])

    def test_missing_local_id_recovers_only_matching_draft(self):
        self.interrupt("create")
        self.check()
        self.assertFalse((self.state / "draft-id").exists())
        self.send()
        self.assertEqual(self.gh.writes.count("create"), 1)
        self.assertEqual((self.state / "draft-id").read_text().strip(), "42")

    def test_partial_upload_continues_without_replacing_assets(self):
        self.configure(True)
        self.interrupt(sorted(self.hashes)[1])
        self.check()
        self.send()
        self.assertEqual(self.gh.writes, ["create", *sorted(self.hashes), "patch"])

    def test_confirmed_draft_resumes_before_patch(self):
        self.interrupt("before-patch")
        self.check()
        self.gh.writes.clear()
        self.send()
        self.assertEqual(self.gh.writes, ["patch"])

    def test_lost_patch_response_becomes_read_only_success(self):
        self.interrupt("patch")
        self.check()
        self.gh.writes.clear()
        self.send()
        self.assertEqual(self.gh.writes, [])
        self.gh.items[0]["assets"].pop()
        with self.assertRaises(SystemExit):
            self.check()

    def test_unknown_release_is_not_adopted_even_on_explicit_retry(self):
        self.gh.items = [dict(id=42, tag_name=TAG, draft=True)]
        self.args.retry_create = True
        with self.assertRaises(SystemExit):
            self.send()
        self.assertFalse((self.state / "publication").exists())
        self.assertEqual(self.gh.writes, [])

    def test_conflicts_and_modified_metadata_never_reach_upload(self):
        self.interrupt("create")
        item = self.gh.items[0]
        for field, value in (("name", "unknown"), ("tag_name", "v9.9.9"),
                             ("body", "changed\n" + item["body"]), ("prerelease", False),
                             ("draft", False)):
            with self.subTest(field=field), self.assertRaises(SystemExit):
                self.gh.items = [dict(item, **{field: value})]
                self.send()
        self.gh.items = [item, dict(item, id=43)]
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(self.gh.writes, ["create"])

    def test_bound_draft_cannot_disappear_or_change_identity(self):
        self.interrupt(sorted(self.hashes)[0])
        item = self.gh.items[0]
        self.args.retry_create = True
        self.gh.writes.clear()
        for items in ([], [dict(item, id=43)]):
            self.gh.items = items
            with self.assertRaises(SystemExit):
                self.send()
        self.assertEqual(self.gh.writes, [])

    def test_bad_asset_or_local_receipt_blocks_publication(self):
        self.interrupt("before-patch")
        self.gh.writes.clear()
        asset = self.gh.items[0]["assets"][0]
        digest = asset["digest"]
        asset["digest"] = "sha256:" + "0" * 64
        with self.assertRaises(SystemExit):
            self.send()
        asset["digest"] = digest
        receipt = self.state / "verified.json"
        receipt.chmod(0o644)
        with self.assertRaises(SystemExit):
            self.send()
        receipt.chmod(0o600)
        receipt.write_text("{}")
        with self.assertRaises(SystemExit):
            self.check()
        self.assertEqual(self.gh.writes, [])

    def test_record_from_another_run_never_authorizes_a_write(self):
        self.interrupt("create")
        self.args.run_id = "222"
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(self.gh.writes, ["create"])


if __name__ == "__main__":
    unittest.main()
