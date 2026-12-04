import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from release_policy import MAIN, PLUGIN, PolicyError, main, release_intent, release_state, verify_tag, publish_release, public_update_pair, read_public_pair


class ReleaseIntentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.base = self.commit("1.2.4")
        (self.root / "ci.txt").write_text("workflow only")
        self.same = self.commit("1.2.4")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True).strip()

    def commit(self, version):
        (self.root / PLUGIN).write_text(f"<?php\n/*\n * Version: {version}\n */\n")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", version)
        return self.git("rev-parse", "HEAD")

    def event(self, before, after):
        return {"ref": MAIN, "before": before, "after": after,
                "forced": False, "deleted": False, "created": False}

    def test_same_version_main_push(self):
        self.assertIsNone(release_intent(self.root, "push", MAIN, self.same, self.event(self.base, self.same)))

    def test_non_release_events(self):
        for event, ref in [("pull_request", "refs/pull/14/merge"), ("push", "refs/heads/verify"),
                           ("workflow_dispatch", "refs/heads/verify"), ("schedule", MAIN)]:
            self.assertIsNone(release_intent(self.root, event, ref, self.same, {"inputs": {"release_version": "1.2.4"}}))

    def test_new_version(self):
        head = self.commit("1.2.5")
        self.assertEqual(release_intent(self.root, "push", MAIN, head, self.event(self.same, head)), "1.2.5")

    def test_rollback_rejected(self):
        head = self.commit("1.2.3")
        with self.assertRaises(PolicyError):
            release_intent(self.root, "push", MAIN, head, self.event(self.same, head))

    def test_missing_or_wrong_push_evidence(self):
        for mutation in ({"before": "0" * 40}, {"before": "f" * 40}, {"after": self.base},
                         {"forced": True}, {"deleted": True}, {"created": True}, {"ref": "refs/heads/other"}):
            event = self.event(self.base, self.same) | mutation
            with self.assertRaises(PolicyError):
                release_intent(self.root, "push", MAIN, self.same, event)
        with self.assertRaises(PolicyError):
            release_intent(self.root, "push", MAIN, self.base, self.event(self.base, self.base))

    def test_dispatch_requires_exact_version(self):
        for inputs in ({}, {"release_version": ""}):
            self.assertIsNone(release_intent(self.root, "workflow_dispatch", MAIN, self.same, {"inputs": inputs}))
        self.assertEqual(release_intent(self.root, "workflow_dispatch", MAIN, self.same,
                                      {"inputs": {"release_version": "1.2.4"}}), "1.2.4")
        for bad in ("1.2.5", "v1.2.4", "1.02.4", "1.2.4\n", None):
            with self.assertRaises(PolicyError):
                release_intent(self.root, "workflow_dispatch", MAIN, self.same, {"inputs": {"release_version": bad}})

    def test_dirty_worktree_does_not_authorize(self):
        (self.root / PLUGIN).write_text(" * Version: 9.9.9\n")
        self.assertIsNone(release_intent(self.root, "push", MAIN, self.same, self.event(self.base, self.same)))

    def test_malformed_header_rejected(self):
        head = self.commit("1.2.5-beta")
        with self.assertRaises(PolicyError):
            release_intent(self.root, "push", MAIN, head, self.event(self.same, head))

    def test_cli_writes_false_and_no_output_on_failure(self):
        event_file = self.root / "event.json"
        output = self.root / "output.txt"
        env = {"GITHUB_EVENT_PATH": str(event_file), "GITHUB_EVENT_NAME": "push", "GITHUB_REF": MAIN,
               "GITHUB_SHA": self.same, "GITHUB_OUTPUT": str(output)}
        event_file.write_text(json.dumps(self.event(self.base, self.same)))
        old_cwd = Path.cwd()
        try:
            os.chdir(self.root)
            with patch.dict(os.environ, env), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(["intent"]), 0)
                self.assertEqual(output.read_text(), "publish=false\nversion=\n")
                output.unlink()
                event_file.write_text("{}")
                self.assertEqual(main(["intent"]), 1)
                self.assertFalse(output.exists())
        finally:
            os.chdir(old_cwd)


class ReleaseStateTest(unittest.TestCase):
    SHA = "a" * 40
    TAG = "v1.2.5"

    def entry(self, **fields):
        return {"tag_name": self.TAG, "draft": False, "prerelease": False,
                "target_commitish": self.SHA} | fields

    def test_published_is_noop(self):
        self.assertEqual(release_state([[self.entry()]], self.TAG, self.SHA), "published")

    def test_missing_requires_complete_success_shape(self):
        self.assertEqual(release_state([[]], self.TAG, self.SHA), "missing")
        self.assertEqual(release_state([[self.entry(tag_name="v1.2.4")], []], self.TAG, self.SHA), "missing")
        for bad in (None, {}, [], [{"message": "API error"}], [[{"tag_name": self.TAG}]]):
            with self.assertRaises(PolicyError):
                release_state(bad, self.TAG, self.SHA)

    def test_draft_requires_exact_target(self):
        self.assertEqual(release_state([[self.entry(draft=True)]], self.TAG, self.SHA), "draft")
        for target in ("main", "b" * 40, None):
            with self.assertRaises(PolicyError):
                release_state([[self.entry(draft=True, target_commitish=target)]], self.TAG, self.SHA)

    def test_ambiguity_and_prerelease_rejected(self):
        for pages in ([[self.entry()], [self.entry(draft=True)]], [[self.entry(prerelease=True)]]):
            with self.assertRaises(PolicyError):
                release_state(pages, self.TAG, self.SHA)

    def test_tag_matches_or_absent(self):
        name = f"refs/tags/{self.TAG}"
        for raw in ("", f"{self.SHA}\t{name}\n", f"{'b' * 40}\t{name}\n{self.SHA}\t{name}^{{}}\n"):
            verify_tag(raw, self.TAG, self.SHA)
        for raw in (f"{'b' * 40}\t{name}\n", f"{self.SHA}\t{name}^{{}}\n", "bad response",
                    f"{self.SHA}\t{name}\n{self.SHA}\t{name}\n"):
            with self.assertRaises(PolicyError):
                verify_tag(raw, self.TAG, self.SHA)


class PublishGuardTest(unittest.TestCase):
    SHA = "a" * 40
    TAG = "v1.2.5"

    def call(self, pages, tag_refs="", fail_lookup=False):
        reads = iter(pages)
        self.operations = []
        def run(*args):
            if args[:2] == ("gh", "api"):
                if fail_lookup:
                    raise PolicyError("API unavailable")
                return json.dumps(next(reads))
            if args[:2] == ("git", "ls-remote"):
                return tag_refs
            self.operations.append(args[2])
            return ""
        with redirect_stdout(StringIO()):
            publish_release("example/project", self.TAG, self.SHA, run)

    def entry(self, draft=False, **fields):
        return {"tag_name": self.TAG, "draft": draft, "prerelease": False,
                "target_commitish": self.SHA} | fields

    def test_api_error_cannot_create_release(self):
        for pages, failed in (([], True), ([{"message": "bad evidence"}], False)):
            with self.assertRaises(PolicyError):
                self.call(pages, fail_lookup=failed)
            self.assertEqual(self.operations, [])

    def test_published_no_mutation(self):
        self.call([[[self.entry()]]])
        self.assertEqual(self.operations, [])

    def test_missing_and_matching_draft_paths(self):
        draft = [[self.entry(draft=True)]]
        self.call([[[]], draft, draft])
        self.assertEqual(self.operations, ["create", "upload", "edit"])
        self.call([draft, draft, draft])
        self.assertEqual(self.operations, ["upload", "edit"])

    def test_wrong_tag_or_draft_stops_before_mutation(self):
        with self.assertRaises(PolicyError):
            self.call([[[]]], tag_refs=f"{'b' * 40}\trefs/tags/{self.TAG}\n")
        self.assertEqual(self.operations, [])
        with self.assertRaises(PolicyError):
            self.call([[[self.entry(draft=True, target_commitish="main")]]])
        self.assertEqual(self.operations, [])

    def test_recheck_blocks_upload_or_edit(self):
        draft, published = [[self.entry(draft=True)]], [[self.entry()]]
        with self.assertRaises(PolicyError):
            self.call([[[]], published])
        self.assertEqual(self.operations, ["create"])
        with self.assertRaises(PolicyError):
            self.call([draft, draft, published])
        self.assertEqual(self.operations, ["upload"])


class PublicUpdatePairTest(unittest.TestCase):
    def entry(self, tag, **fields):
        return {"tag_name": tag, "draft": False, "prerelease": False,
                "assets": [{"name": "at-head-tag.zip", "size": 1, "state": "uploaded"}]} | fields

    def test_selects_previous_stable_version(self):
        pages = [[self.entry("v1.4.0"), self.entry("v2.0.0", draft=True)],
                 [self.entry("v1.4.2"), self.entry("v1.4.1"), self.entry("v1.5.0-rc", prerelease=True)]]
        self.assertEqual(public_update_pair(pages, "1.4.2"), ("v1.4.1", "v1.4.2"))

    def test_missing_duplicate_or_newer_stable_fails(self):
        prior, current = self.entry("v1.4.1"), self.entry("v1.4.2")
        for pages in ([[current]], [[prior]], [[prior, current, current]],
                      [[prior, current, self.entry("v1.4.3")]], [], [{"message": "error"}]):
            with self.assertRaises(PolicyError):
                public_update_pair(pages, "1.4.2")

    def test_incomplete_release_asset_fails(self):
        for assets in ([], [{"name": "wrong.zip", "size": 1, "state": "uploaded"}],
                       [{"name": "at-head-tag.zip", "size": 0, "state": "uploaded"}],
                       [{"name": "at-head-tag.zip", "size": 1, "state": "new"}]):
            with self.assertRaises(PolicyError):
                public_update_pair([[self.entry("v1.4.1"), self.entry("v1.4.2", assets=assets)]], "1.4.2")

    def test_latest_read_is_verified(self):
        pages = [[self.entry("v1.4.1"), self.entry("v1.4.2")]]
        operations = []
        def run(*args):
            operations.append(args)
            if args[-1].endswith("/latest"):
                return json.dumps(self.entry("v1.4.2"))
            return json.dumps(pages)
        self.assertEqual(read_public_pair("example/project", "1.4.2", run), ("v1.4.1", "v1.4.2"))
        self.assertTrue(all("GET" in args and args[:2] == ("gh", "api") for args in operations))
        with self.assertRaises(PolicyError):
            read_public_pair("example/project", "1.4.2", lambda *a: json.dumps(self.entry("v1.4.1") if a[-1].endswith("/latest") else pages))

    def test_api_failure_cannot_select_update_pair(self):
        def unavailable(*args):
            raise PolicyError("API unavailable")
        with self.assertRaises(PolicyError):
            read_public_pair("example/project", "1.4.2", unavailable)


if __name__ == "__main__":
    unittest.main()
