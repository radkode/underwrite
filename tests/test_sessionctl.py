#!/usr/bin/env python3
"""Command-line contracts for the transactional session store."""

import hashlib
import importlib.util
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .sqlite_support import connected
else:
    from sqlite_support import connected


SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "underwrite" / "scripts"
SESSIONCTL = SCRIPTS / "sessionctl.py"
SPEC = importlib.util.spec_from_file_location("session_store", SCRIPTS / "session_store.py")
session_store = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(session_store)

SESSION = {
    "repo": "acme/widget",
    "cursor": 1,
    "lands": [],
    "audience": {"mode": "branch", "why": "the author owns the branch"},
}
FLAG = {
    "n": 1,
    "tier": "core",
    "state": "flag",
    "proof_kind": "read",
    "claim": "unpinned",
    "where": "a.py:1",
    "slots": {"what": "x", "proof": "a.py:1", "risk": "r", "fix": "pin it"},
}


class SessionCtlCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "beats").mkdir()
        (self.root / "session.json").write_text(json.dumps(SESSION), encoding="utf-8")
        (self.root / "beats" / "01.json").write_text(json.dumps(FLAG), encoding="utf-8")

    def invoke(self, *args, value=None, stdin=None, env=None):
        if value is not None:
            stdin = json.dumps(value)
        return subprocess.run(
            [sys.executable, str(SESSIONCTL), *map(str, args)],
            input=stdin,
            text=True,
            capture_output=True,
            env=env,
        )

    def success(self, *args, value=None):
        completed = self.invoke(*args, value=value)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def init(self):
        return self.success("init", self.root)

    def store(self):
        return session_store.SessionStore(self.root)


class OpeningASession(SessionCtlCase):
    def test_a_read_refuses_a_path_that_is_no_session_and_makes_none(self):
        """Answering from a session the read just built is worse than refusing: the
        emptiness reads as a fact about the session the operator meant."""
        missing = self.root / "typo"

        completed = self.invoke("get-session", missing)

        self.assertEqual(completed.returncode, 1)
        self.assertIn(f"no session at {missing}", completed.stderr)
        self.assertFalse(missing.exists())

    def test_a_legacy_directory_is_a_session_and_its_first_read_migrates_it(self):
        """The migration runs on the first open, so session.json has to count as a
        session or a read would refuse the very thing it exists to convert."""
        self.assertFalse((self.root / "session.sqlite3").exists())

        document = self.success("get-session", self.root)

        self.assertEqual(document["repo"], SESSION["repo"])
        self.assertTrue((self.root / "session.sqlite3").exists())

    def test_init_still_makes_a_session_where_there_was_none(self):
        fresh = self.root / "fresh"

        self.success("init", fresh)

        self.assertTrue((fresh / "session.sqlite3").exists())


class InitializingAndDocuments(SessionCtlCase):
    def test_init_can_supervise_a_legacy_cursor_and_exports_it(self):
        (self.root / "decisions.jsonl").write_text(
            json.dumps({
                "seq": 1,
                "action_id": "legacy-nav",
                "n": None,
                "action": "next",
                "note": "",
                "delivery_version": 1,
            })
            + "\n",
            encoding="utf-8",
        )

        result = self.success("init", self.root, "--handled-seq", 1)

        self.assertIsNone(result["head"])
        self.assertTrue((self.root / "session.sqlite3").exists())
        ack = json.loads((self.root / "ack.json").read_text(encoding="utf-8"))
        self.assertEqual(ack["handled_seq"], 1)

    def test_put_session_and_beat_accept_stdin_or_a_file_and_export(self):
        self.init()
        session = dict(SESSION, cursor=2, current_beat=1)
        result = self.success("put-session", self.root, value=session)
        self.assertEqual(result["cursor"], 2)

        beat = dict(FLAG, claim="inspect the release")
        source = self.root / "beat-input.json"
        source.write_text(json.dumps(beat), encoding="utf-8")
        result = self.success("put-beat", self.root, source)

        self.assertEqual(result["claim"], "inspect the release")
        self.assertNotIn("call", result)
        exported = json.loads((self.root / "beats" / "01.json").read_text(encoding="utf-8"))
        self.assertEqual(exported, beat)
        exported_session = json.loads((self.root / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(exported_session["cursor"], 2)

        (self.root / "session.json").unlink()
        projection = self.success("export", self.root)
        self.assertEqual(projection["beats"], 1)
        self.assertTrue((self.root / "session.json").exists())

    def test_get_and_patch_never_read_the_legacy_projection(self):
        self.init()
        patched = self.success(
            "patch-session", self.root, value={"title": "authoritative"}
        )
        self.assertEqual(patched["title"], "authoritative")
        (self.root / "session.json").write_text("{ stale", encoding="utf-8")
        (self.root / "beats" / "01.json").write_text("{ stale", encoding="utf-8")

        session = self.success("get-session", self.root)
        beat = self.success("get-beat", self.root, 1)

        self.assertEqual(session["title"], "authoritative")
        self.assertEqual(beat["claim"], "unpinned")


class ApplyingAndRecovering(SessionCtlCase):
    def test_refused_next_can_be_corrected_and_acknowledged_without_another_click(self):
        self.init()
        store = self.store()
        action = store.produce("nav-1", None, "next", "")
        seq = action["seq"]
        before = store.snapshot()
        beat = dict(FLAG, n=2, slots=dict(FLAG["slots"], what="word " * 26))
        envelope = {
            "result": {"kind": "walk", "cursor": 2, "current_beat": 2},
            "session": dict(before[0], cursor=2, current_beat=2),
            "beats": [beat],
        }

        refused = self.invoke("apply", self.root, seq, value=envelope)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("beat 2: what is 26 words, over 25", refused.stderr)
        self.assertIn(f"next action {seq} is still queued", refused.stderr)
        self.assertIn(f"retry apply for sequence {seq}", refused.stderr)
        self.assertIn("ack only after apply succeeds", refused.stderr)
        self.assertEqual(store.head(), action)
        self.assertEqual(store.snapshot(), before)

        beat["slots"]["what"] = "The release is unpinned."
        applied = self.success("apply", self.root, seq, value=envelope)
        self.assertEqual(applied["action_id"], action["action_id"])
        self.assertEqual(self.success("ack", self.root, seq), {"handled_seq": seq})
        self.assertIsNone(store.head())
        session, beats = store.snapshot()
        self.assertEqual(session["current_beat"], 2)
        self.assertEqual([entry["n"] for entry in beats], [1, 2])

        beat["slots"]["what"] = "A different application."
        replay = self.invoke("apply", self.root, seq, value=envelope)
        self.assertEqual(replay.returncode, 1)
        self.assertIn("already has a different application", replay.stderr)
        self.assertNotIn("still queued", replay.stderr)

    def test_retry_hint_requires_the_requested_navigation_to_be_at_the_head(self):
        self.init()
        store = self.store()
        question = store.produce("ask-1", 1, "question", "Which release?")
        navigation = store.produce("nav-1", None, "next", "")
        for action in (question, navigation):
            with self.subTest(action=action["action"]):
                refused = self.invoke("apply", self.root, action["seq"], value={"result": {}})
                self.assertEqual(refused.returncode, 1)
                self.assertNotIn("still queued", refused.stderr)
        self.assertEqual(store.head(), question)

    def test_apply_and_ack_publish_the_committed_absolute_result(self):
        self.init()
        store = self.store()
        action = store.produce("nav-1", None, "next", "")
        session = dict(store.snapshot()[0], cursor=2, current_beat=1)
        envelope = {
            "result": {"kind": "walk", "cursor": 2, "current_beat": 1},
            "session": session,
            "beats": [],
        }

        applied = self.success("apply", self.root, action["seq"], value=envelope)
        acknowledged = self.success("ack", self.root, action["seq"])

        self.assertEqual(applied["state"], "applied")
        self.assertEqual(acknowledged, {"handled_seq": 1})
        exported = json.loads((self.root / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(exported["cursor"], 2)
        ack = json.loads((self.root / "ack.json").read_text(encoding="utf-8"))
        self.assertEqual(ack["handled_seq"], 1)

    def test_fail_and_land_export_the_delivery_saga(self):
        self.init()
        action = self.store().produce("accept-1", 1, "accept", "yes")

        failed = self.success(
            "fail", self.root, action["seq"], "tests failed", "pin the release"
        )
        entry = self.root / "land-entry.json"
        entry.write_text(
            json.dumps({"state": "landed", "what": "pin it", "where": "abc1234"}),
            encoding="utf-8",
        )
        landed = self.success(
            "land",
            self.root,
            action["seq"],
            1,
            "abc1234",
            "--kind",
            "commit",
            "--branch",
            "jacek/pin",
            "--entry",
            entry,
        )

        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["owed"], "pin the release")
        self.assertEqual(landed["state"], "landed")
        beat = json.loads((self.root / "beats" / "01.json").read_text(encoding="utf-8"))
        self.assertEqual(beat["slots"]["fix"], "pin it")
        self.assertEqual(beat["landed"], "abc1234")
        session = json.loads((self.root / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(session["lands"][0]["where"], "abc1234")

    def test_confined_branch_land_entry_accepts_stdin_with_cwd_outside_boundary(self):
        self.init()
        action = self.store().produce("accept-1", 1, "accept", "yes")
        env = dict(os.environ, UNDERWRITE_CONFINE=str(self.root))
        entry = {"state": "landed", "what": "pin it", "where": "abc1234"}
        with tempfile.TemporaryDirectory() as outside:
            completed = subprocess.run(
                [sys.executable, str(SESSIONCTL), "land", str(self.root),
                 str(action["seq"]), "1", "abc1234", "--kind", "commit",
                 "--branch", "jacek/pin", "--entry", "-"],
                input=json.dumps(entry), text=True, capture_output=True, env=env, cwd=outside,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["state"], "landed")
        session, beats = self.store().snapshot()
        self.assertEqual(session["lands"], [entry])
        self.assertEqual(beats[0]["landed"], "abc1234")
        self.assertEqual(beats[0]["branch"], "jacek/pin")

    def test_reconcile_action_requires_evidence_and_abandon_requires_the_head(self):
        self.init()
        store = self.store()
        first = store.produce("nav-1", None, "back", "")
        second = store.produce("nav-2", None, "skip", "")
        session, beats = store.snapshot()
        envelope = {
            "result": {"kind": "walk", "cursor": session["cursor"]},
            "session": session,
            "beats": beats,
            "evidence": "the authoritative documents already show this position",
        }

        reconciled = self.success(
            "reconcile-action", self.root, first["seq"], value=envelope
        )
        self.success("ack", self.root, first["seq"])
        abandoned = self.success(
            "abandon-head",
            self.root,
            second["seq"],
            "--actor",
            "jacek",
            "--reason",
            "the pre-kernel navigation was ambiguous",
        )

        self.assertEqual(reconciled["state"], "applied")
        self.assertEqual(abandoned["state"], "abandoned")
        state = self.success("reconcile", self.root)
        self.assertEqual(state["handled_seq"], second["seq"])
        self.assertIsNone(state["head"])


class TargetCommands(SessionCtlCase):
    def setUp(self):
        super().setUp()
        (self.root / "beats" / "01.json").unlink()
        self.init()
        self.repo = self.root / "worktree"
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "user.name", "Underwrite Test"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "user.email", "test@example.test"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "commit.gpgsign", "false"],
            check=True,
        )
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "base.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "commit", "-m", "base"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "branch", "-M", "feature"], check=True
        )
        self.base = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        (self.repo / "base.txt").write_text("base\nhead\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "base.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "commit", "-m", "head"],
            check=True,
            capture_output=True,
        )
        self.head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.metadata = {
            "number": 7,
            "state": "open",
            "merged_at": None,
            "base": {
                "ref": "main",
                "sha": self.base,
                "repo": {
                    "full_name": "acme/widget",
                    "clone_url": "https://example.test/acme/widget.git",
                },
            },
            "head": {
                "ref": "feature",
                "sha": self.head,
                "repo": {"id": 123, "full_name": "acme/widget"},
            },
        }
        diff = self.root / "captured.diff"
        metadata = self.root / "captured.json"
        trusted_context = self.root / "trusted-context-input.json"
        # a hunk on a.py:1, where FLAG anchors
        diff.write_text(
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-was\n+now\n",
            encoding="utf-8",
        )
        metadata.write_text(json.dumps(self.metadata), encoding="utf-8")
        trusted_context.write_text(
            json.dumps(
                {"version": 1, "base_sha": self.base, "files": []},
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        self.store().freeze_target(
            {
                "version": 1,
                "kind": "github_pr",
                "repo": "acme/widget",
                "number": 7,
                "state": "open",
                "merged_at": None,
                "base_sha": self.base,
                "head_sha": self.head,
                "head_repo_id": 123,
                "head_repo": "acme/widget",
                "head_ref": "feature",
                "merge_base_sha": self.base,
                "changed_files": 1,
            },
            diff,
            metadata,
            trusted_context,
            self.bundle(),
        )

    def bundle(self):
        bundle = self.root / "captured.bundle"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "update-ref",
                "refs/underwrite/base",
                self.base,
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "update-ref",
                "refs/underwrite/head",
                self.head,
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "bundle",
                "create",
                str(bundle),
                "refs/underwrite/base",
                "refs/underwrite/head",
            ],
            check=True,
            capture_output=True,
        )
        return bundle

    def gh(self, metadata):
        binary = self.root / "bin"
        binary.mkdir(exist_ok=True)
        script = binary / "gh"
        script.write_text(
            "#!/usr/bin/env python3\nprint(%r)\n" % json.dumps(metadata),
            encoding="utf-8",
        )
        script.chmod(0o755)
        return dict(os.environ, PATH=f"{binary}:{os.environ.get('PATH', '')}")

    def review_inputs(self):
        store = self.store()
        for number in (1, 2):
            store.put_beat(dict(FLAG, n=number))
            action = store.produce(f"accept-{number}", number, "accept", "include it")
            store.ack(action["seq"])
        body = self.root / "body.txt"
        comments = self.root / "comments.json"
        body.write_text("Résumé", encoding="utf-8")
        comments.write_text(json.dumps({
            "1": {"path": "a.py", "line": 3, "side": "RIGHT", "body": "Snap it."},
            "2": {"path": "outside.py", "line": 99, "side": "RIGHT", "body": "Fold it."},
        }), encoding="utf-8")
        return [
            "prepare-review", self.root, "--event", "REQUEST_CHANGES",
            "--body-file", body, "--comments-file", comments,
        ]

    def test_prepare_review_prints_the_bound_payload_summary(self):
        result = self.success(*self.review_inputs())

        self.assertRegex(result["intent_id"], r"^[0-9a-f]{64}$")
        self.assertEqual(result["event"], "REQUEST_CHANGES")
        self.assertEqual([item["beat_n"] for item in result["beats"]], [1, 2])
        self.assertEqual(result["anchors_snapped"], 1)
        self.assertEqual(result["anchors_folded"], 1)
        fixed = self.root / "review.fixed.json"
        self.assertEqual(result["payload_file"], str(fixed))
        payload_bytes = fixed.read_bytes()
        self.assertEqual(result["payload_sha256"], hashlib.sha256(payload_bytes).hexdigest())
        payload = json.loads(payload_bytes)
        self.assertEqual(payload["commit_id"], self.head)
        self.assertEqual(payload["event"], "REQUEST_CHANGES")
        self.assertTrue(payload["body"].startswith("Résumé\n\n`outside.py:99` Fold it."))
        self.assertEqual(payload["comments"], [
            {"path": "a.py", "line": 1, "side": "RIGHT", "body": "Snap it."}
        ])
        self.assertEqual(self.store().review_intent(result["intent_id"])["state"], "prepared")

    def test_confined_prepare_review_accepts_stdin_comments_from_outside_cwd(self):
        args = self.review_inputs()
        comments = (self.root / "comments.json").read_text(encoding="utf-8")
        args[args.index("--comments-file") + 1] = "-"
        env = dict(os.environ, UNDERWRITE_CONFINE=str(self.root))
        with tempfile.TemporaryDirectory() as outside:
            completed = subprocess.run(
                [sys.executable, str(SESSIONCTL), *map(str, args)],
                input=comments, text=True, capture_output=True, env=env, cwd=outside,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["state"], "prepared")
        self.assertEqual([item["beat_n"] for item in result["beats"]], [1, 2])
        self.assertEqual(result["comment_count"], 1)
        payload = json.loads((self.root / "review.fixed.json").read_bytes())
        self.assertEqual(payload["comments"], [
            {"path": "a.py", "line": 1, "side": "RIGHT", "body": "Snap it."}
        ])
        self.assertIn("Fold it.", payload["body"])

    def test_prepare_review_missing_beat_exits_one_without_an_intent(self):
        args = self.review_inputs()
        comments = self.root / "comments.json"
        document = json.loads(comments.read_text(encoding="utf-8"))
        del document["2"]
        comments.write_text(json.dumps(document), encoding="utf-8")

        refused = self.invoke(*args)

        self.assertEqual(refused.returncode, 1)
        self.assertIn("missing beats 2", refused.stderr)
        self.assertEqual(self.store().review_intents(), [])
        self.assertFalse((self.root / "review.fixed.json").exists())

    def test_prepare_review_replace_is_required_for_a_changed_prepared_payload(self):
        args = self.review_inputs()
        first = self.success(*args)
        (self.root / "body.txt").write_text("Changed summary", encoding="utf-8")

        refused = self.invoke(*args)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--replace", refused.stderr)
        replaced = self.success(*args, "--replace")

        self.assertNotEqual(first["intent_id"], replaced["intent_id"])
        self.assertEqual(self.store().review_intent(first["intent_id"])["state"], "replaced")
        self.assertEqual(self.store().review_intent(replaced["intent_id"])["state"], "prepared")
        self.assertTrue(json.loads((self.root / "review.fixed.json").read_bytes())["body"].startswith("Changed summary"))

    def test_prepare_review_confines_session_and_input_paths_including_symlinks(self):
        args = self.review_inputs()
        env = dict(os.environ, UNDERWRITE_CONFINE=str(self.root))
        with tempfile.TemporaryDirectory() as outside:
            external = Path(outside) / "input"
            external.write_text("{}", encoding="utf-8")
            link = self.root / "escaped-input"
            link.symlink_to(external)
            for option in ("--body-file", "--comments-file"):
                for path in (external, link):
                    with self.subTest(option=option, path=path):
                        changed = list(args)
                        changed[changed.index(option) + 1] = path
                        refused = self.invoke(*changed, env=env)
                        self.assertEqual(refused.returncode, 1)
                        self.assertIn("outside UNDERWRITE_CONFINE", refused.stderr)
            changed = list(args)
            changed[1] = outside
            refused = self.invoke(*changed, env=env)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("outside UNDERWRITE_CONFINE", refused.stderr)
        accepted = self.invoke(*args, env=env)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)

    def test_confines_review_receipt_source_and_land_entry_including_symlinks(self):
        env = dict(os.environ, UNDERWRITE_CONFINE=str(self.root))
        with tempfile.TemporaryDirectory() as outside:
            external = Path(outside) / "input.json"
            external.write_text("{}", encoding="utf-8")
            link = self.root / "escaped-receipt"
            link.symlink_to(external)
            for path in (external, link):
                commands = (
                    ("review-receipt", self.root, path, "--actor", "reviewer"),
                    ("land", self.root, "1", "1", "https://example.test/reviews/17", "--kind", "review", "--entry", path),
                )
                for args in commands:
                    with self.subTest(command=args[0], path=path):
                        refused = self.invoke(*args, env=env)
                        self.assertEqual(refused.returncode, 1)
                        self.assertIn("outside UNDERWRITE_CONFINE", refused.stderr)
        dash = self.invoke("review-receipt", self.root, "-", "--actor", "reviewer", env=env)
        self.assertEqual(dash.returncode, 1)
        self.assertIn("outside UNDERWRITE_CONFINE", dash.stderr)
        inside = self.root / "receipt.json"
        inside.write_text("{}", encoding="utf-8")
        accepted_path = self.invoke("review-receipt", self.root, inside, "--actor", "reviewer", env=env)
        self.assertNotIn("outside UNDERWRITE_CONFINE", accepted_path.stderr)
        stdin = self.invoke("patch-session", self.root, value={"status": "Still reviewing"}, env=env)
        self.assertEqual(stdin.returncode, 0, stdin.stderr)

    def test_prepare_review_requires_comments_to_be_a_json_object(self):
        args = self.review_inputs()
        (self.root / "comments.json").write_text("[]", encoding="utf-8")

        refused = self.invoke(*args)

        self.assertEqual(refused.returncode, 1)
        self.assertIn("review comments must be a JSON object", refused.stderr)
        self.assertEqual(self.store().review_intents(), [])

    def test_check_pr_uses_exit_two_for_target_movement(self):
        exact = self.invoke("check-pr", self.root, env=self.gh(self.metadata))
        self.assertEqual(exact.returncode, 0, exact.stderr)
        self.assertEqual(json.loads(exact.stdout)["head_sha"], self.head)

        moved = json.loads(json.dumps(self.metadata))
        moved["head"]["sha"] = "d" * 40
        changed = self.invoke("check-pr", self.root, env=self.gh(moved))
        self.assertEqual(changed.returncode, 2)
        self.assertIn("head_sha changed", changed.stderr)

    def test_check_controller_off_the_base_prints_the_command_to_proceed(self):
        moved = self.invoke("check-controller", self.root, self.repo)
        self.assertEqual(moved.returncode, 2)
        self.assertIn(f"not the frozen base {self.base}", moved.stderr)
        launcher = Path(__file__).resolve().parents[1] / "scripts" / "underwrite"
        command = shlex.split(moved.stderr.split("exact base: ", 1)[1])
        self.assertEqual(command, [str(launcher), "https://github.com/acme/widget/pull/7"])
        subprocess.run(["git", "-C", str(self.repo), "checkout", "--detach", self.base],
                       check=True, capture_output=True)
        exact = self.invoke("check-controller", self.root, self.repo)
        self.assertEqual(exact.returncode, 0, exact.stderr)
        self.assertEqual(json.loads(exact.stdout)["base_sha"], self.base)

    def test_open_pr_uses_review_and_never_enters_commit_delivery(self):
        pinned = self.invoke("pin-branch", self.root, "feature")
        hostile = self.root / "missing-hostile-repo"
        checked = self.invoke("check-worktree", self.root, hostile)
        landed = self.invoke(
            "land",
            self.root,
            "1",
            "1",
            "c" * 40,
            "--kind",
            "commit",
            "--branch",
            "feature",
            "--repo-root",
            hostile,
        )
        self.assertEqual(pinned.returncode, 1)
        self.assertIn("not in branch delivery mode", pinned.stderr)
        self.assertEqual(checked.returncode, 1)
        self.assertIn("forbids target code execution", checked.stderr)
        self.assertEqual(landed.returncode, 1)
        self.assertIn("not in branch delivery mode", landed.stderr)
        store = self.store()
        store.put_beat(FLAG)
        action = store.produce("accept-1", 1, "accept", "include it")
        self.assertEqual(action["result"]["delivery"], "pending")
        self.assertEqual(
            store.reconcile()["pending_deliveries"][0]["kind"], "review"
        )

    def test_execution_policy_commands_are_target_bound_and_fail_closed(self):
        context = self.success("trusted-context", self.root)
        self.assertEqual(context, {"version": 1, "base_sha": self.base, "files": []})

        policy = self.success(
            "freeze-execution", self.root, "--mode", "no-exec"
        )
        self.assertEqual(policy["mode"], "no_exec")
        self.assertEqual(
            self.success("freeze-execution", self.root, "--mode", "no-exec"),
            policy,
        )
        blocked = self.invoke("check-execution", self.root)
        changed = self.invoke(
            "freeze-execution", self.root, "--mode", "sandboxed"
        )

        self.assertEqual(blocked.returncode, 1)
        self.assertIn("forbids target code execution", blocked.stderr)
        self.assertEqual(changed.returncode, 1)
        self.assertIn("invalid choice", changed.stderr)

    def test_check_execution_never_authorizes_target_code(self):
        blocked = self.invoke("check-execution", self.root)

        self.assertEqual(blocked.returncode, 1)
        self.assertIn("forbids target code execution", blocked.stderr)

    def test_static_object_commands_read_only_the_frozen_bundle(self):
        context = self.success("context-log", self.root, "--limit", 20)
        token = context["path_tokens"][0]["token"]
        base = self.success("read-blob", self.root, "base", token)
        head = self.success("read-blob", self.root, "head", token)

        self.assertEqual(base["content"], "base\n")
        self.assertEqual(head["content"], "base\nhead\n")
        self.assertEqual(base["encoding"], "utf-8")
        self.assertEqual(context["paths"], ["base.txt"])
        self.assertEqual(
            context["path_tokens"], [{"path": "base.txt", "token": "YmFzZS50eHQ"}]
        )
        self.assertEqual(context["commits"][0]["subject"], "base")

        invalid = self.invoke("read-blob", self.root, "head", "../base.txt")
        self.assertEqual(invalid.returncode, 1)
        self.assertIn("path token", invalid.stderr)

    def test_review_receipt_returns_only_a_response_for_the_frozen_head(self):
        marker = self.success("review-marker", self.root)["marker"]
        response = self.root / "response.json"
        response.write_text(
            json.dumps({
                "id": 17,
                "commit_id": self.head,
                "body": marker,
                "user": {"login": "reviewer"},
                "state": "COMMENTED",
                "html_url": "https://example.test/r/1",
            }),
            encoding="utf-8",
        )

        receipt = self.success(
            "review-receipt", self.root, response, "--actor", "reviewer"
        )

        self.assertEqual(receipt["url"], "https://example.test/r/1")
        self.assertEqual(receipt["commit_id"], self.head)
        self.assertEqual(receipt["marker"], marker)
        self.assertEqual(receipt["state"], "COMMENTED")


class Failures(SessionCtlCase):
    def test_usage_and_bad_input_exit_one_without_a_traceback(self):
        missing = self.invoke()
        malformed = self.invoke("put-session", self.root, stdin="{broken")

        self.assertEqual(missing.returncode, 1)
        self.assertIn("usage:", missing.stderr)
        self.assertEqual(malformed.returncode, 1)
        self.assertIn("sessionctl:", malformed.stderr)
        self.assertNotIn("Traceback", malformed.stderr)

    def test_reconcile_action_rejects_missing_evidence_without_mutating_the_head(self):
        self.init()
        action = self.store().produce("nav-1", None, "next", "")
        session, _beats = self.store().snapshot()
        envelope = {
            "result": {"kind": "walk", "cursor": session["cursor"]},
            "session": session,
        }

        failed = self.invoke(
            "reconcile-action", self.root, action["seq"], value=envelope
        )

        self.assertEqual(failed.returncode, 1)
        self.assertIn("requires evidence", failed.stderr)
        self.assertEqual(self.store().head()["state"], "produced")

    def test_a_store_conflict_exits_one_and_preserves_queue_order(self):
        self.init()
        store = self.store()
        first = store.produce("nav-1", None, "next", "")
        second = store.produce("nav-2", None, "skip", "")

        failed = self.invoke(
            "abandon-head",
            self.root,
            second["seq"],
            "--actor",
            "jacek",
            "--reason",
            "wrong head",
        )

        self.assertEqual(failed.returncode, 1)
        self.assertIn("at the head", failed.stderr)
        self.assertEqual(self.store().head()["seq"], first["seq"])


class NoiseLedger(unittest.TestCase):
    """Judging whether a skill change made the walk noisier meant opening each session by
    hand. The ledger counts what every stored session raised and how the reviewer answered,
    and reading it never upgrades a session in place."""

    def setUp(self):
        self.reviews = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.reviews, True)

    def beat(self, n, state, **extra):
        slots = {"what": f"beat {n}", "proof": f"a.py:{n}"}
        if state == "flag":
            slots.update(risk="r", fix="pin it")
        return {
            "n": n, "tier": "core", "state": state, "proof_kind": "read",
            "claim": "c", "where": f"a.py:{n}", "slots": slots, **extra,
        }

    def walked(self):
        root = self.reviews / "acme-widget-pr1"
        store = session_store.SessionStore(root, create=True)
        store.put_session(dict(SESSION, cursor=1))
        for n in (1, 2):
            store.put_beat(self.beat(n, "flag"))
        store.put_beat(self.beat(
            3, "flag", second_read={"verdict": "confirmed", "evidence": "new at a.py:3"}
        ))
        store.put_beat(self.beat(4, "unverified"))
        store.put_beat(self.beat(
            5, "unverified", second_read={"verdict": "disputed", "evidence": "the base has it"}
        ))
        store.produce("drop-1", 1, "drop", "the base already did this", reason="pre-existing")
        store.ack(store.head()["seq"])
        asked = store.produce("question-4", 4, "question", "Is this proven?")
        store.apply(asked["seq"], {
            "kind": "question",
            "answer": "Not yet.",
            "evidence": "Static inspection of a.py:4.",
        })
        store.ack(asked["seq"])
        store.produce("accept-2", 2, "accept", "Implement it.")
        return root

    def legacy(self):
        root = self.reviews / "acme-widget-pr2"
        (root / "beats").mkdir(parents=True)
        (root / "session.json").write_text(json.dumps(SESSION), encoding="utf-8")
        dropped = dict(self.beat(1, "dropped"), call="noise")
        (root / "beats" / "01.json").write_text(json.dumps(dropped), encoding="utf-8")
        return root

    def stats(self):
        completed = subprocess.run(
            [sys.executable, str(SESSIONCTL), "stats", str(self.reviews)],
            text=True, capture_output=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def test_two_sessions_yield_counts_per_session_and_overall(self):
        self.walked()
        self.legacy()
        (self.reviews / "acme-widget-pr3.diff").write_text("", encoding="utf-8")

        ledger = self.stats()

        names = [entry["session"] for entry in ledger["sessions"]]
        self.assertEqual(names, ["acme-widget-pr1", "acme-widget-pr2"])
        walked, legacy = ledger["sessions"]
        self.assertEqual(
            {key: walked[key] for key in (
                "beats", "flags", "open", "accepted", "dropped", "unverified",
                "confirmed", "disputed", "questions",
            )},
            {
                "beats": 5, "flags": 3, "open": 1, "accepted": 1, "dropped": 1,
                "unverified": 2, "confirmed": 1, "disputed": 1, "questions": 1,
            },
        )
        self.assertEqual(walked["dropped_by_reason"]["pre-existing"], 1)
        self.assertEqual(walked["unverified_share"], 0.4)
        self.assertEqual(walked["dropped_share"], 0.5)
        self.assertEqual(legacy["dropped_by_reason"]["unstated"], 1)
        self.assertEqual(legacy["dropped_share"], 1.0)
        overall = ledger["overall"]
        self.assertEqual((overall["beats"], overall["flags"], overall["dropped"]), (6, 4, 2))
        self.assertAlmostEqual(overall["dropped_share"], 0.667)
        self.assertEqual(overall["dropped_by_reason"]["pre-existing"], 1)
        self.assertEqual(overall["dropped_by_reason"]["unstated"], 1)

    def test_a_replaced_round_is_marked_and_keeps_its_own_counts(self):
        """A replacement carries earlier findings as notes, not as beats, so a replaced
        round's open flag is counted once, in that round, and stays in the total."""
        first = self.walked()
        second = self.reviews / "acme-widget-pr1-r2"
        store = session_store.SessionStore(second, create=True)
        store.put_session(dict(SESSION, cursor=1))
        store.put_beat(self.beat(1, "flag"))
        db = sqlite3.connect(str(second / "session.sqlite3"))
        try:
            with db:
                body = json.loads(db.execute("SELECT body_json FROM session").fetchone()[0])
                body["predecessor"] = {"session": first.name, "round": 2}
                db.execute("UPDATE session SET body_json = ?", (json.dumps(body),))
        finally:
            db.close()

        ledger = self.stats()

        replaced, current = ledger["sessions"]
        self.assertEqual(replaced["superseded_by"], ["acme-widget-pr1-r2"])
        self.assertEqual((replaced["flags"], replaced["open"]), (3, 1))
        self.assertNotIn("superseded_by", current)
        overall = ledger["overall"]
        self.assertEqual((overall["flags"], overall["open"]), (4, 2))

    def test_reading_the_ledger_never_writes_a_session(self):
        root = self.walked()
        legacy = self.legacy()
        database = root / "session.sqlite3"
        with connected(str(database)) as db:
            db.execute("PRAGMA user_version = 6")
        before = {
            path: path.read_bytes()
            for base in (root, legacy) for path in base.rglob("*") if path.is_file()
        }

        self.stats()

        after = {
            path: path.read_bytes()
            for base in (root, legacy) for path in base.rglob("*") if path.is_file()
        }
        self.assertEqual(after, before)
        self.assertFalse((legacy / "session.sqlite3").exists())

    def test_an_unreadable_session_is_reported_and_the_rest_still_count(self):
        self.walked()
        broken = self.reviews / "acme-widget-pr9"
        broken.mkdir()
        (broken / "session.sqlite3").write_bytes(b"not a database")

        ledger = self.stats()

        entry = next(item for item in ledger["sessions"] if item["session"] == "acme-widget-pr9")
        self.assertIn("error", entry)
        self.assertEqual(ledger["overall"]["beats"], 5)

    def test_a_missing_directory_is_refused(self):
        completed = subprocess.run(
            [sys.executable, str(SESSIONCTL), "stats", str(self.reviews / "typo")],
            text=True, capture_output=True,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("no reviews directory", completed.stderr)


class ReplacementRounds(unittest.TestCase):
    """A moved head used to mean a fresh walk of the whole PR that knew nothing of the
    last one. The replacement links its predecessor, walks only what moved, carries the
    reviewer's calls forward, and never raises again a finding the reviewer dropped."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "worktree"
        self.reviews = self.tmp / "reviews"
        self.reviews.mkdir()
        self.git("init", "-q", str(self.repo), cwd=self.tmp)
        for key, value in (
            ("user.name", "Underwrite Test"),
            ("user.email", "test@example.test"),
            ("commit.gpgsign", "false"),
        ):
            self.git("config", key, value)
        self.base = self.commit("one\ntwo\nthree\nfour\nfive\n")
        self.first = self.commit("one\nTWO = unpinned\nthree\nFOUR = slow\nfive\n")
        self.second = self.commit("one\nTWO = unpinned\nthree\nFOUR = fast\nfive\n")

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, text):
        (self.repo / "a.py").write_text(text, encoding="utf-8")
        self.git("add", "a.py")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def session(self, name, head, number=7, diff_text=None, **target_overrides):
        root = self.reviews / name
        store = session_store.SessionStore(root, create=True)
        scratch = self.tmp / f"{name}-input"
        scratch.mkdir()
        diff = scratch / "pr.diff"
        diff.write_text(
            diff_text
            if diff_text is not None
            else self.git("diff", f"{self.base}...{head}") + "\n",
            encoding="utf-8",
        )
        metadata = scratch / "pr.json"
        metadata.write_text(json.dumps({"number": number}), encoding="utf-8")
        context = scratch / "trusted.json"
        context.write_text(
            json.dumps({"version": 1, "base_sha": self.base, "files": []},
                       separators=(",", ":"), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self.git("update-ref", "refs/underwrite/base", self.base)
        self.git("update-ref", "refs/underwrite/head", head)
        bundle = scratch / "pr.bundle"
        self.git("bundle", "create", "-q", str(bundle), "refs/underwrite/base", "refs/underwrite/head")
        target = {
            "version": 1, "kind": "github_pr", "repo": "acme/widget", "number": number,
            "state": "open", "merged_at": None, "base_sha": self.base, "head_sha": head,
            "head_repo_id": 123, "head_repo": "acme/widget", "head_ref": "feature",
            "merge_base_sha": self.base, "changed_files": 1,
        }
        target.update(target_overrides)
        store.freeze_target(
            target,
            diff, metadata, context, bundle,
        )
        return root

    def flag(self, n, line, **extra):
        return {
            "n": n, "tier": "core", "state": "flag", "proof_kind": "read",
            "claim": "c", "where": f"a.py:{line}",
            "slots": {"what": "w", "proof": f"a.py:{line}", "risk": "r", "fix": "f"},
            "decision": {"question": "Include it?", "recommendation": "Include it."},
            **extra,
        }

    def reviewed(self):
        root = self.session("acme-widget-pr7", self.first)
        store = session_store.SessionStore(root)
        store.put_beat(self.flag(1, 2))
        store.put_beat(self.flag(2, 4))
        store.produce("drop-1", 1, "drop", "pinned upstream on purpose", reason="intentional")
        store.ack(store.head()["seq"])
        return root

    def run_ctl(self, *args):
        return subprocess.run(
            [sys.executable, str(SESSIONCTL), *map(str, args)],
            text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
        )

    def link(self, root, prior):
        completed = self.run_ctl("link-predecessor", root, prior)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def test_the_replacement_scopes_to_moved_lines_and_carries_the_calls(self):
        prior = self.reviewed()
        replacement = self.session("acme-widget-pr7-r2", self.second)

        linked = self.link(replacement, prior)

        self.assertEqual(linked["round"], 2)
        self.assertEqual(linked["session"], "acme-widget-pr7")
        self.assertEqual(linked["head_sha"], self.first)
        self.assertEqual(linked["moved"], {"a.py": [4]})
        dropped = next(entry for entry in linked["carried"] if entry["n"] == 1)
        self.assertEqual(dropped["state"], "dropped")
        self.assertEqual(dropped["reason"], "intentional")
        self.assertEqual(dropped["anchor"], {"path": "a.py", "text": "TWO = unpinned"})
        self.assertEqual(
            [(entry["n"], entry["state"]) for entry in linked["carried"]],
            [(1, "dropped"), (2, "flag")],
        )

    def test_a_dropped_finding_is_refused_while_its_line_reads_the_same(self):
        prior = self.reviewed()
        replacement = self.session("acme-widget-pr7-r2", self.second)
        self.link(replacement, prior)
        store = session_store.SessionStore(replacement)

        with self.assertRaisesRegex(session_store.StoreError, "dropped this finding in round 1 as intentional"):
            store.put_beat(self.flag(1, 2))
        written = store.put_beat(self.flag(1, 4))

        self.assertEqual(written["where"], "a.py:4")

    def test_the_link_is_write_once_and_comes_before_the_first_beat(self):
        prior = self.reviewed()
        replacement = self.session("acme-widget-pr7-r2", self.second)
        self.link(replacement, prior)

        again = self.run_ctl("link-predecessor", replacement, prior)
        self.assertEqual(again.returncode, 1)
        self.assertIn("already linked", again.stderr)
        store = session_store.SessionStore(replacement)
        with self.assertRaisesRegex(session_store.Conflict, "link-predecessor"):
            store.patch_session({"predecessor": {"round": 9}})
        self.assertEqual(store.snapshot()[0]["predecessor"]["round"], 2)

        late = self.session("acme-widget-pr7-r3", self.second)
        session_store.SessionStore(late).put_beat(self.flag(1, 4))
        refused = self.run_ctl("link-predecessor", late, prior)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("before the first beat", refused.stderr)

    def test_a_link_to_another_pull_request_or_the_same_head_is_refused(self):
        prior = self.reviewed()
        other = self.session("acme-widget-pr8", self.second, number=8)
        same = self.session("acme-widget-pr7-again", self.first)

        for root, message in ((other, "different pull request"), (same, "resume it instead")):
            with self.subTest(root=root.name):
                completed = self.run_ctl("link-predecessor", root, prior)
                self.assertEqual(completed.returncode, 1)
                self.assertIn(message, completed.stderr)

    def test_a_lifecycle_or_route_change_on_the_same_shas_links_with_empty_moved_lines(self):
        prior = self.reviewed()
        merged = self.session(
            "acme-widget-pr7-r2", self.first,
            state="closed", merged_at="2026-08-30T12:00:00Z",
        )
        rerouted = self.session(
            "acme-widget-pr7-route", self.first,
            head_repo=None, head_repo_id=None, head_ref="deleted-fork",
        )

        for root in (merged, rerouted):
            with self.subTest(root=root.name):
                linked = self.link(root, prior)
                self.assertEqual(linked["round"], 2)
                self.assertEqual(linked["moved"], {})
                self.assertEqual(
                    [(entry["n"], entry["state"]) for entry in linked["carried"]],
                    [(1, "dropped"), (2, "flag")],
                )
        with self.assertRaisesRegex(session_store.StoreError, "dropped this finding in round 1"):
            session_store.SessionStore(merged).put_beat(self.flag(1, 2))
        unmoved_with_lines = self.session(
            "acme-widget-pr7-bad-moved", self.first,
            state="closed", merged_at="2026-08-30T12:00:00Z",
        )
        with self.assertRaisesRegex(session_store.StoreError, "empty when the head did not move"):
            session_store.SessionStore(unmoved_with_lines).link_predecessor(
                session_store.SessionStore(prior),
                {"prior_head_sha": self.first, "head_sha": self.first, "lines": {"a.py": [2]}},
            )
        different_diff = self.session(
            "acme-widget-pr7-drifted-diff", self.first,
            diff_text="diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-one\n+altered\n",
            state="closed", merged_at="2026-08-30T12:00:00Z",
        )
        completed = self.run_ctl("link-predecessor", different_diff, prior)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("not lifecycle or route drift", completed.stderr)

    def test_a_third_round_still_remembers_the_first_rounds_drop(self):
        prior = self.reviewed()
        second = self.session("acme-widget-pr7-r2", self.second)
        self.link(second, prior)
        third_head = self.commit("one\nTWO = unpinned\nthree\nFOUR = faster\nfive\n")
        third = self.session("acme-widget-pr7-r3", third_head)

        linked = self.link(third, second)

        self.assertEqual(linked["round"], 3)
        # Round 1's open flag sat on line 4, whose words round 2's head changed.
        self.assertEqual(
            [(entry["round"], entry["n"], entry.get("line_changed")) for entry in linked["carried"]],
            [(1, 1, None), (1, 2, 2)],
        )
        with self.assertRaisesRegex(session_store.StoreError, "round 1"):
            session_store.SessionStore(third).put_beat(self.flag(1, 2))

    def test_a_deletion_between_heads_moves_the_lines_around_it(self):
        prior = self.reviewed()
        trimmed = self.commit("one\nTWO = unpinned\nthree\nfive\n")
        replacement = self.session("acme-widget-pr7-r2", trimmed)

        linked = self.link(replacement, prior)

        self.assertEqual(linked["moved"], {"a.py": [3, 4]})

    def test_a_line_whose_words_repeat_in_the_diff_is_not_refused(self):
        self.base = self.commit("one\nx = 1\nthree\nx = 1\nfive\n")
        first = self.commit("one\nx = 2\nthree\nx = 2\nfive\n")
        second = self.commit("one\nx = 2\nthree\nx = 2\nsix\n")
        prior = self.session("acme-widget-pr7", first)
        store = session_store.SessionStore(prior)
        store.put_beat(self.flag(1, 2))
        store.produce("drop-1", 1, "drop", "fine here", reason="intentional")
        replacement = self.session("acme-widget-pr7-r2", second)

        linked = self.link(replacement, prior)

        self.assertNotIn("anchor", linked["carried"][0])
        written = session_store.SessionStore(replacement).put_beat(self.flag(1, 4))
        self.assertEqual(written["state"], "flag")

    def test_history_names_a_session_it_could_not_read(self):
        broken = self.reviews / "acme-widget-pr6"
        broken.mkdir()
        (broken / "session.sqlite3").write_bytes(b"not a database")
        current = self.session("acme-widget-pr7-r2", self.second)

        result = json.loads(self.run_ctl("history", current).stdout)

        self.assertEqual([entry["session"] for entry in result["unreadable"]], ["acme-widget-pr6"])

    def history_module(self, born):
        spec = importlib.util.spec_from_file_location("sessionctl_module", SESSIONCTL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.born = born
        return module

    def test_history_carries_earlier_facts_and_skips_later_sessions(self):
        prior = self.reviewed()
        session_store.SessionStore(prior).patch_session({
            "facts": ["ADR-039 governs claims"], "recommendation": "Fix the pin first.",
        })
        current = self.session("acme-widget-pr7-r2", self.second)
        self.session("acme-widget-pr9", self.second, number=9)
        created = {"acme-widget-pr7": 1.0, "acme-widget-pr7-r2": 2.0, "acme-widget-pr9": 3.0}
        module = self.history_module(lambda root: created[Path(root).name])

        result = module.history(current)

        self.assertEqual([entry["session"] for entry in result["sessions"]], ["acme-widget-pr7"])
        entry = result["sessions"][0]
        self.assertEqual(entry["order"], "earlier")
        self.assertEqual(entry["facts"], ["ADR-039 governs claims"])
        self.assertEqual(entry["recommendation"], "Fix the pin first.")

    def test_deleting_the_file_between_heads_moves_it_whole(self):
        prior = self.reviewed()
        (self.repo / "a.py").unlink()
        self.git("rm", "-q", "a.py")
        self.git("commit", "-q", "-m", "drop a.py")
        gone = self.git("rev-parse", "HEAD")
        replacement = self.session("acme-widget-pr7-r2", gone)

        linked = self.link(replacement, prior)

        self.assertEqual(linked["moved"], {"a.py": []})

    def test_navigation_cannot_raise_a_dropped_finding_either(self):
        prior = self.reviewed()
        replacement = self.session("acme-widget-pr7-r2", self.second)
        self.link(replacement, prior)
        store = session_store.SessionStore(replacement)
        action = store.produce("nav-1", None, "next", "")
        session = dict(store.snapshot()[0], current_beat=1)

        with self.assertRaisesRegex(session_store.StoreError, "dropped this finding"):
            store.apply(action["seq"], {"kind": "walk", "current_beat": 1}, session=session,
                        beats=(self.flag(1, 2),))
        self.assertEqual(store.snapshot()[1], [])

    def test_over_drop_raises_a_different_finding_on_a_dropped_line(self):
        prior = self.reviewed()
        replacement = self.session("acme-widget-pr7-r2", self.second)
        self.link(replacement, prior)
        store = session_store.SessionStore(replacement)

        written = store.put_beat(self.flag(1, 2, over_drop="the pin is fine; the name now shadows a builtin"))
        self.assertEqual(written["state"], "flag")
        with self.assertRaisesRegex(session_store.StoreError, "names no earlier drop"):
            store.put_beat(self.flag(2, 4, over_drop="nothing was dropped here"))

    def test_a_binary_change_between_heads_moves_the_file_whole(self):
        (self.repo / "logo.bin").write_bytes(b"\x00\x01old")
        self.git("add", "logo.bin")
        self.git("commit", "-q", "-m", "binary")
        first = self.git("rev-parse", "HEAD")
        (self.repo / "logo.bin").write_bytes(b"\x00\x01new")
        self.git("commit", "-q", "-am", "binary again")
        second = self.git("rev-parse", "HEAD")
        prior = self.session("acme-widget-pr7", first)
        replacement = self.session("acme-widget-pr7-r2", second)

        linked = self.link(replacement, prior)

        self.assertEqual(linked["moved"], {"logo.bin": []})

    def test_a_later_round_supersedes_what_an_earlier_round_left_open(self):
        prior = self.reviewed()
        second = self.session("acme-widget-pr7-r2", self.second)
        self.link(second, prior)
        store = session_store.SessionStore(second)
        store.put_beat(self.flag(1, 4))
        store.produce("drop-1", 1, "drop", "fast is intended", reason="intentional")
        store.ack(store.head()["seq"])
        third_head = self.commit("one\nTWO = unpinned\nthree\nFOUR = fast\nfive\nsix\n")
        third = self.session("acme-widget-pr7-r3", third_head)

        linked = self.link(third, second)

        self.assertEqual(
            [(entry["round"], entry["n"], entry["state"], entry.get("line_changed"))
             for entry in linked["carried"]],
            [(1, 1, "dropped", None), (1, 2, "flag", 2), (2, 1, "dropped", None)],
        )

    def test_a_flag_raised_over_a_drop_leaves_the_drop_carried(self):
        prior = self.reviewed()
        second = self.session("acme-widget-pr7-r2", self.second)
        self.link(second, prior)
        store = session_store.SessionStore(second)
        store.put_beat(self.flag(1, 2, over_drop="the pin holds; the name shadows a builtin"))
        third_head = self.commit("one\nTWO = unpinned\nthree\nFOUR = fast\nfive\nsix\n")
        third = self.session("acme-widget-pr7-r3", third_head)

        linked = self.link(third, second)

        drops = [e for e in linked["carried"] if e["state"] == "dropped"]
        self.assertEqual([(e["round"], e["n"]) for e in drops], [(1, 1)])
        with self.assertRaisesRegex(session_store.StoreError, "dropped this finding in round 1"):
            session_store.SessionStore(third).put_beat(self.flag(1, 2))

    def test_history_marks_order_unknown_where_creation_time_is_not_recorded(self):
        self.reviewed()
        current = self.session("acme-widget-pr7-r2", self.second)
        result = self.history_module(lambda root: None).history(current)

        self.assertEqual([(e["session"], e["order"]) for e in result["sessions"]], [("acme-widget-pr7", "unknown")])

    def test_confinement_refuses_a_session_outside_the_eval_root(self):
        current = self.session("acme-widget-pr7-r2", self.second)
        env = dict(os.environ, UNDERWRITE_CONFINE=str(self.reviews / "scratch"))
        (self.reviews / "scratch").mkdir()
        escape = self.reviews / "scratch" / ".." / "acme-widget-pr7-r2"
        for target in (current, escape):
            with self.subTest(target=str(target)):
                completed = subprocess.run(
                    [sys.executable, str(SESSIONCTL), "get-session", str(target)],
                    text=True, capture_output=True, env=env, stdin=subprocess.DEVNULL,
                )
                self.assertEqual(completed.returncode, 1)
                self.assertIn("outside UNDERWRITE_CONFINE", completed.stderr)

    def test_history_lists_earlier_findings_on_the_paths_this_session_touches(self):
        self.reviewed()
        current = self.session("acme-widget-pr7-r2", self.second)

        completed = self.run_ctl("history", current)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["repo"], "acme/widget")
        sessions = {entry["session"]: entry for entry in result["sessions"]}
        self.assertEqual(set(sessions), {"acme-widget-pr7"})
        findings = sessions["acme-widget-pr7"]["findings"]
        self.assertEqual([(item["n"], item["state"]) for item in findings], [(1, "dropped"), (2, "flag")])
        self.assertEqual(findings[0]["reason"], "intentional")


if __name__ == "__main__":
    unittest.main()
