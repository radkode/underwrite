#!/usr/bin/env python3
"""Focused contracts for the transactional underwrite session store."""
import importlib.util
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from .sqlite_support import connected
else:
    from sqlite_support import connected


SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "underwrite" / "scripts"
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
CLEAN = {
    "n": 2,
    "tier": "core",
    "state": "clean",
    "proof_kind": "ran",
    "claim": "sound",
    "where": "b.py:1",
    "slots": {"what": "y", "proof": "b.py:1"},
}


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.write_legacy(SESSION, [FLAG, CLEAN])
        self.store = session_store.SessionStore(self.root)

    def write_legacy(self, session, beats):
        (self.root / "beats").mkdir(exist_ok=True)
        (self.root / "session.json").write_text(json.dumps(session), encoding="utf-8")
        for beat in beats:
            (self.root / "beats" / f"{beat['n']:02d}.json").write_text(
                json.dumps(beat), encoding="utf-8"
            )

    def beat(self, n):
        return next(beat for beat in self.store.snapshot()[1] if beat["n"] == n)


class RecommendationAndDecisions(StoreCase):
    def test_recommendation_and_decision_persist_across_reopen(self):
        recommendation = "Resolve the authorization finding before merging."
        decision = {
            "question": "Include the authorization finding in the review?",
            "recommendation": "Include it so the missing check is fixed.",
        }

        written = self.store.put_session(
            dict(SESSION, recommendation=recommendation)
        )
        written_beat = self.store.put_beat(dict(FLAG, decision=decision))

        self.assertEqual(written["recommendation"], recommendation)
        self.assertEqual(written_beat["decision"], decision)
        restored = session_store.SessionStore(self.root)
        session, beats = restored.snapshot()
        self.assertEqual(session["recommendation"], recommendation)
        self.assertEqual(beats[0]["decision"], decision)
        updated = "The authorization finding is resolved; finish the remaining walk."
        restored.patch_session({"recommendation": updated})
        self.assertEqual(
            session_store.SessionStore(self.root).snapshot()[0]["recommendation"],
            updated,
        )

    def test_merge_impact_is_an_optional_boolean_on_findings(self):
        for impact in (True, False):
            self.store.put_beat(dict(FLAG, blocks_merge=impact))
            saved = session_store.SessionStore(self.root).snapshot()[1][0]
            self.assertIs(saved["blocks_merge"], impact)
        for value in ("false", 0, 1, None, []):
            with self.subTest(value=value), self.assertRaisesRegex(session_store.StoreError, "blocks_merge"):
                self.store.put_beat(dict(FLAG, blocks_merge=value))
        with self.assertRaisesRegex(session_store.StoreError, "blocks_merge"):
            self.store.put_beat(dict(CLEAN, blocks_merge=True))
        self.assertIs(self.beat(1)["blocks_merge"], False)

    def test_supplied_recommendation_must_be_nonempty_text(self):
        original = self.store.snapshot()[0]
        for value in (None, "", " \n ", 1, True, [], {}):
            for operation in ("put", "patch"):
                with self.subTest(value=value, operation=operation):
                    with self.assertRaisesRegex(
                        session_store.StoreError, "recommendation"
                    ):
                        if operation == "put":
                            self.store.put_session(
                                dict(SESSION, recommendation=value)
                            )
                        else:
                            self.store.patch_session({"recommendation": value})
                    self.assertEqual(self.store.snapshot()[0], original)

    def test_supplied_decision_requires_exact_nonempty_text_fields(self):
        valid = {
            "question": "Include the finding?", "recommendation": "Include it."
        }
        invalid = [
            None, "Include it.", [], {},
            {"question": "Include it?"}, {"recommendation": "Include it."},
        ]
        invalid.append(dict(valid, extra="not part of the contract"))
        for field in ("question", "recommendation"):
            invalid.extend(
                dict(valid, **{field: value})
                for value in (None, "", " \n ", 1, True, [], {})
            )
        original = self.beat(1)
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaisesRegex(session_store.StoreError, "decision"):
                    self.store.put_beat(dict(FLAG, decision=value))
                self.assertEqual(self.beat(1), original)

    def test_legacy_and_new_documents_may_omit_recommendation_and_decision(self):
        session, beats = self.store.snapshot()
        self.assertNotIn("recommendation", session)
        for beat in beats:
            self.assertNotIn("decision", beat)

        self.store.put_session(SESSION)
        self.store.put_beat(dict(FLAG, n=3))

        session, beats = session_store.SessionStore(self.root).snapshot()
        self.assertNotIn("recommendation", session)
        for beat in beats:
            self.assertNotIn("decision", beat)


class QuestionActions(StoreCase):
    RESULT = {
        "kind": "question",
        "answer": "There is not enough evidence to prove this yet.",
        "evidence": "Static inspection of a.py:1; runtime behavior was not verified.",
    }

    def ask(self, action_id="question-1", n=1):
        return self.store.produce(action_id, n, "question", "Is this proven?")

    def questions(self, n=1):
        return next(
            beat["questions"]
            for beat in self.store.presentation_snapshot()[1]
            if beat["n"] == n
        )

    def test_question_and_answer_preserve_the_canonical_review(self):
        note = self.store.produce("note-1", 1, "note", "Keep the reviewer call.")
        self.store.ack(note["seq"])
        before = self.store.snapshot()
        delivery = self.store.reconcile()["pending_deliveries"]

        asked = self.ask()
        answered = self.store.apply(asked["seq"], self.RESULT)
        self.store.ack(asked["seq"])
        restored = session_store.SessionStore(self.root)

        self.assertEqual(asked["state"], "produced")
        self.assertIsNone(asked["result"])
        self.assertEqual(answered["result"], self.RESULT)
        self.assertEqual(restored.snapshot(), before)
        self.assertEqual(restored.reconcile()["pending_deliveries"], delivery)
        self.assertEqual(restored.presentation_snapshot()[1][0]["questions"], [{
            "seq": asked["seq"], "question": "Is this proven?", "state": "acked",
            "answer": self.RESULT["answer"], "evidence": self.RESULT["evidence"],
        }])

    def test_question_requires_words_and_an_existing_beat(self):
        for n, note in ((1, ""), (1, " \n "), (None, "Why?"), (99, "Why?")):
            with self.subTest(n=n, note=note):
                revision = self.store.delivery_state()["render_revision"]
                with self.assertRaises(session_store.StoreError):
                    self.store.produce("invalid", n, "question", note)
                self.assertIsNone(self.store.head())
                self.assertEqual(self.store.delivery_state()["render_revision"], revision)

    def test_pending_answered_and_abandoned_questions_invalidate_presentation(self):
        revision = self.store.delivery_state()["render_revision"]
        asked = self.ask()
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.assertEqual(self.questions(), [{
            "seq": asked["seq"], "question": "Is this proven?", "state": "produced",
            "answer": None, "evidence": None,
        }])
        self.store.apply(asked["seq"], self.RESULT)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 2)
        self.store.ack(asked["seq"])
        abandoned = self.ask("question-2", 2)
        self.store.abandon_head(abandoned["seq"], "reviewer", "No longer needed.")
        self.assertEqual(self.questions(2)[0]["state"], "abandoned")
        self.assertIsNone(self.questions(2)[0]["answer"])
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 4)

    def test_question_produce_and_answer_replay_without_new_writes(self):
        asked = self.ask()
        revision = self.store.delivery_state()["render_revision"]
        self.assertEqual(self.ask(), asked)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision)
        with self.assertRaisesRegex(session_store.Conflict, "different action"):
            self.store.produce("question-1", 1, "question", "A different question?")
        answered = self.store.apply(asked["seq"], self.RESULT)
        revision = self.store.delivery_state()["render_revision"]
        self.assertEqual(self.store.apply(asked["seq"], self.RESULT), answered)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision)
        with self.assertRaisesRegex(session_store.Conflict, "different application"):
            self.store.apply(asked["seq"], dict(self.RESULT, answer="It is proven."))
        self.store.ack(asked["seq"])
        self.assertEqual(self.ask()["result"], self.RESULT)
        self.assertEqual(self.store.apply(asked["seq"], self.RESULT)["state"], "acked")

    def test_questions_are_answered_and_acknowledged_in_fifo_order(self):
        first = self.ask()
        second = self.ask("question-2", 2)
        with self.assertRaisesRegex(session_store.Conflict, "at the head"):
            self.store.apply(second["seq"], self.RESULT)
        with self.assertRaisesRegex(session_store.Conflict, "has not been applied"):
            self.store.ack(first["seq"])
        with self.assertRaisesRegex(session_store.Conflict, "must be applied"):
            self.store.produce("note-1", 1, "note", "Reviewer note.")
        self.store.apply(first["seq"], self.RESULT)
        self.store.ack(first["seq"])
        self.assertEqual(self.store.head()["seq"], second["seq"])
        self.store.apply(second["seq"], self.RESULT)
        self.store.ack(second["seq"])
        self.assertIsNone(self.store.head())

    def test_apply_and_reconciliation_enforce_the_same_answer_contract(self):
        asked = self.ask()
        invalid = [None, [], {}, {"kind": "question"}, dict(self.RESULT, extra="x")]
        invalid.extend(
            dict(self.RESULT, **{field: value})
            for field in ("answer", "evidence")
            for value in (None, "", " \n ", 1, True, [], {})
        )
        invalid.append(dict(self.RESULT, kind="beat"))
        for operation in ("apply", "reconcile_action"):
            method = getattr(self.store, operation)
            options = {"evidence": "Observed question action."} if operation == "reconcile_action" else {}
            for result in invalid:
                with self.subTest(operation=operation, result=result):
                    with self.assertRaisesRegex(session_store.StoreError, "question result"):
                        method(asked["seq"], result, **options)
                    self.assertEqual(self.store.head(), asked)
            for payload in ({"session": self.store.snapshot()[0]}, {"beats": [FLAG]}):
                with self.subTest(operation=operation, payload=payload):
                    with self.assertRaisesRegex(session_store.StoreError, "cannot change"):
                        method(asked["seq"], self.RESULT, **payload, **options)
                    self.assertEqual(self.store.head(), asked)
        with self.assertRaisesRegex(session_store.StoreError, "evidence must be"):
            self.store.reconcile_action(asked["seq"], self.RESULT)

    def test_question_reconciliation_is_a_stable_receipt(self):
        asked = self.ask()
        answered = self.store.reconcile_action(
            asked["seq"], self.RESULT, evidence="Observed the persisted question."
        )
        self.assertEqual(answered["result"], self.RESULT)
        self.assertEqual(self.store.apply(asked["seq"], self.RESULT), answered)
        self.assertEqual(self.store.reconcile_action(
            asked["seq"], self.RESULT, evidence="Observed the persisted answer."
        ), answered)

    def test_question_production_and_answer_faults_roll_back_receipt_and_revision(self):
        before = self.store.snapshot()
        revision = self.store.delivery_state()["render_revision"]
        with mock.patch.object(self.store, "_bump_render", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.ask()
        self.assertIsNone(self.store.head())
        self.assertEqual(self.store.delivery_state()["render_revision"], revision)
        asked = self.ask()
        revision = self.store.delivery_state()["render_revision"]
        with mock.patch.object(self.store, "_bump_render", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store.apply(asked["seq"], self.RESULT)
        self.assertEqual(self.store.head(), asked)
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision)

    def test_question_does_not_change_an_accepted_delivery(self):
        accepted = self.store.produce("accept-1", 1, "accept", "Implement it.")
        self.store.land(accepted["seq"], 1, "abc1234", "commit", branch="jacek/fix")
        self.store.ack(accepted["seq"])
        before = self.store.snapshot()
        delivery = self.store.presentation_snapshot()[1][0]["delivery"]
        asked = self.ask()
        self.store.apply(asked["seq"], self.RESULT)
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.store.presentation_snapshot()[1][0]["delivery"], delivery)

    def test_questions_are_projected_only_from_action_receipts(self):
        spoof = [{"question": "Spoofed?", "answer": "Yes."}]
        written = self.store.put_beat(dict(FLAG, questions=spoof))
        self.assertNotIn("questions", written)
        self.assertEqual(self.questions(), [])
        with self.store._write() as db:
            db.execute("UPDATE beats SET body_json = ? WHERE n = 1", (json.dumps(dict(FLAG, questions=spoof)),))
        self.assertEqual(self.questions(), [])
        asked = self.ask()
        self.assertEqual(self.questions()[0]["seq"], asked["seq"])

    def test_export_import_preserves_pending_and_answered_question_receipts(self):
        answered = self.ask()
        self.store.apply(answered["seq"], self.RESULT)
        self.store.ack(answered["seq"])
        pending = self.ask("question-2", 2)
        before = self.store.presentation_snapshot()[1]
        self.store.export_json()
        (self.root / "session.sqlite3").unlink()
        restored = session_store.SessionStore(self.root)
        self.assertEqual(restored.head(), pending)
        self.assertEqual(restored.presentation_snapshot()[1], before)
        self.assertEqual(restored.apply(answered["seq"], self.RESULT)["state"], "acked")

    def test_export_import_keeps_an_applied_answer_unacknowledged(self):
        asked = self.ask()
        answered = self.store.apply(asked["seq"], self.RESULT)
        self.store.export_json()
        (self.root / "session.sqlite3").unlink()
        restored = session_store.SessionStore(self.root)
        self.assertEqual(restored.head(), answered)
        restored.ack(asked["seq"])
        self.assertIsNone(restored.head())

    def test_export_import_keeps_abandoned_questions_unanswered(self):
        asked = self.ask()
        self.store.abandon_head(asked["seq"], "reviewer", "No longer needed.")
        self.store.export_json()
        (self.root / "session.sqlite3").unlink()
        restored = session_store.SessionStore(self.root)
        question = restored.presentation_snapshot()[1][0]["questions"][0]
        self.assertEqual(question["state"], "abandoned")
        self.assertIsNone(question["answer"])
        self.assertIsNone(restored.head())
        self.assertEqual(restored.abandon_head(
            asked["seq"], "reviewer", "No longer needed."
        )["state"], "abandoned")

    def test_import_rejects_a_handled_question_without_an_answer(self):
        asked = self.ask()
        self.store.export_json()
        (self.root / "session.sqlite3").unlink()
        (self.root / "ack.json").write_text(json.dumps({"version": 1, "handled_seq": asked["seq"]}), encoding="utf-8")
        with self.assertRaisesRegex(session_store.MigrationError, "handled sequence"):
            session_store.SessionStore(self.root)


class QuestionMigration(StoreCase):
    @staticmethod
    def downgrade(store):
        db = sqlite3.connect(str(store.path), isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute(store._actions_schema("legacy_actions").replace(", 'question'", ""))
            db.execute("INSERT INTO legacy_actions SELECT * FROM actions")
            db.execute("DROP TABLE actions")
            db.execute("ALTER TABLE legacy_actions RENAME TO actions")
            db.execute("PRAGMA user_version = 6")
            db.execute("COMMIT")
        finally:
            db.close()

    def database_state(self):
        db = sqlite3.connect(str(self.store.path))
        try:
            return (
                db.execute("PRAGMA user_version").fetchone()[0],
                db.execute("SELECT sql FROM sqlite_master WHERE name = 'actions'").fetchone()[0],
                db.execute("SELECT * FROM actions ORDER BY seq").fetchall(),
            )
        finally:
            db.close()

    def test_v6_migration_preserves_actions_canonical_state_and_replay(self):
        noted = self.store.produce("note-1", 1, "note", "Reviewer words.")
        self.store.ack(noted["seq"])
        abandoned = self.store.produce("nav-1", None, "next", "")
        self.store.abandon_head(abandoned["seq"], "reviewer", "Skip this navigation.")
        pending = self.store.produce("nav-2", None, "back", "")
        before = self.store.snapshot()
        self.downgrade(self.store)
        actions = self.database_state()[2]

        self.store = session_store.SessionStore(self.root)

        self.assertEqual(self.database_state()[0], 9)
        self.assertEqual(self.database_state()[2], actions)
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.store.head(), pending)
        self.assertEqual(self.store.produce("note-1", 1, "note", "Reviewer words.")["state"], "acked")
        self.store.abandon_head(pending["seq"], "reviewer", "Done with navigation.")
        asked = self.store.produce("question-1", 1, "question", "Is this proven?")
        self.assertEqual(self.store.apply(asked["seq"], QuestionActions.RESULT)["state"], "applied")
        db = self.store._connect()
        try:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            db.close()

    def test_v6_migration_failure_rolls_back_and_reopen_retries(self):
        self.store.produce("note-1", 1, "note", "Reviewer words.")
        self.downgrade(self.store)
        before = self.database_state()
        upgrade = session_store.SessionStore._upgrade_actions

        def fail(store, db):
            upgrade(store, db)
            raise OSError("Migration interrupted.")

        with mock.patch.object(session_store.SessionStore, "_upgrade_actions", fail):
            with self.assertRaisesRegex(OSError, "Migration interrupted"):
                session_store.SessionStore(self.root)
        self.assertEqual(self.database_state(), before)
        restored = session_store.SessionStore(self.root)
        self.assertEqual(restored.head()["note"], "Reviewer words.")
        self.assertEqual(self.database_state()[0], 9)

    def test_v6_migration_rejects_orphaned_references_without_advancing_version(self):
        self.downgrade(self.store)
        db = sqlite3.connect(str(self.store.path))
        try:
            db.execute("CREATE TABLE bad_reference (seq INTEGER REFERENCES actions(seq))")
            db.execute("INSERT INTO bad_reference VALUES (999)")
            db.commit()
        finally:
            db.close()
        before = self.database_state()
        with self.assertRaisesRegex(session_store.StoreError, "violates foreign keys"):
            session_store.SessionStore(self.root)
        self.assertEqual(self.database_state(), before)


class FrozenTargets(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.store = session_store.SessionStore(self.root, create=True)

    def target(self, suffix="1"):
        return {
            "version": 1,
            "kind": "github_pr",
            "repo": "acme/widget",
            "number": 7,
            "state": "open",
            "merged_at": None,
            "base_sha": ("a" if suffix == "1" else "c") * 40,
            "head_sha": ("b" if suffix == "1" else "d") * 40,
            "head_repo_id": 123,
            "head_repo": "acme/widget",
            "head_ref": "feature",
            "merge_base_sha": ("e" if suffix == "1" else "f") * 40,
            "changed_files": 1,
        }

    def diff_text(self, suffix="1"):
        """A real hunk on a.py:1, where FLAG anchors; the suffix keeps two captures apart."""
        return (
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
            f"@@ -1 +1 @@\n-was\n+capture {suffix}\n"
        )

    def inputs(self, suffix="1"):
        diff = self.root / f"capture-{suffix}.diff"
        metadata = self.root / f"capture-{suffix}.json"
        diff.write_bytes(self.diff_text(suffix).encode())
        metadata.write_text(json.dumps({"capture": suffix}), encoding="utf-8")
        return diff, metadata

    def context_input(self, suffix="1", document=None):
        if document is None:
            document = {
                "version": 1,
                "base_sha": self.target(suffix)["base_sha"],
                "files": [],
            }
        path = self.root / f"trusted-context-{suffix}.json"
        path.write_text(
            json.dumps(
                document,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        return path

    def freeze(self, suffix="1"):
        diff, metadata = self.inputs(suffix)
        return self.store.freeze_target(self.target(suffix), diff, metadata)

    def set_historical_audience(self, mode):
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body["audience"] = {"mode": mode, "why": "historical session"}
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )

    def test_freeze_records_one_hash_verified_target(self):
        target = self.freeze()

        self.assertEqual(self.store.snapshot()[0]["target"], target)
        self.assertEqual(self.store.verify_target_files(), target)
        self.assertEqual((self.root / "pr.diff").read_bytes(), self.diff_text().encode())
        self.assertEqual(json.loads((self.root / "pr.json").read_text()), {"capture": "1"})

    def test_generic_mutations_cannot_add_remove_or_change_a_target(self):
        diff, metadata = self.inputs()
        with self.assertRaisesRegex(session_store.Conflict, "freeze-target"):
            self.store.put_session(dict(SESSION, target={
                **self.target(),
                "diff_sha256": "0" * 64,
                "diff_bytes": 0,
            }))

        target = self.store.freeze_target(self.target(), diff, metadata)
        self.store.freeze_execution("no_exec")
        with self.assertRaisesRegex(session_store.Conflict, "cannot change"):
            self.store.put_session(SESSION)
        with self.assertRaisesRegex(session_store.Conflict, "freeze-target"):
            self.store.patch_session({"target": target})

        action = self.store.produce("nav-1", None, "next", "")
        without_target = dict(self.store.snapshot()[0])
        without_target.pop("target")
        without_target.pop("execution_policy")
        with self.assertRaisesRegex(session_store.StoreError, "frozen PR target"):
            self.store.apply(action["seq"], {"kind": "walk"}, session=without_target)
        self.assertEqual(self.store.head()["state"], "produced")

    def test_first_freeze_is_refused_after_the_walk_starts(self):
        self.store.put_beat(FLAG)
        diff, metadata = self.inputs()

        with self.assertRaisesRegex(session_store.Conflict, "before beats or actions"):
            self.store.freeze_target(self.target(), diff, metadata)

        self.assertNotIn("target", self.store.snapshot()[0])
        self.assertFalse((self.root / "pr.diff").exists())

    def test_target_audience_and_no_exec_policy_are_frozen_atomically(self):
        target = self.freeze()

        session = self.store.snapshot()[0]
        policy = session["execution_policy"]
        self.assertEqual(session["audience"]["mode"], "review")
        self.assertEqual(policy["trust"], "untrusted")
        self.assertEqual(policy["mode"], "no_exec")
        self.assertEqual(policy["target"]["head_sha"], target["head_sha"])
        self.store.put_beat(FLAG)
        self.store.produce("nav-1", None, "next", "")

    def test_non_open_prs_freeze_report_audience(self):
        cases = (
            ("closed", None),
            ("closed", "2026-08-26T00:00:00Z"),
        )
        for index, (state, merged_at) in enumerate(cases, 1):
            with self.subTest(state=state, merged_at=merged_at):
                root = self.root / f"case-{index}"
                store = session_store.SessionStore(root, create=True)
                target = dict(
                    self.target(), state=state, merged_at=merged_at
                )
                diff = self.root / f"case-{index}.diff"
                metadata = self.root / f"case-{index}.json"
                context = self.root / f"case-{index}-context.json"
                diff.write_text("diff\n", encoding="utf-8")
                metadata.write_text("{}\n", encoding="utf-8")
                context.write_text(
                    json.dumps({
                        "version": 1,
                        "base_sha": target["base_sha"],
                        "files": [],
                    }, separators=(",", ":"), sort_keys=True) + "\n",
                    encoding="utf-8",
                )

                store.freeze_target(target, diff, metadata, context)

                self.assertEqual(store.snapshot()[0]["audience"]["mode"], "report")

    def test_report_audience_requires_a_frozen_pr(self):
        with self.assertRaisesRegex(
            session_store.StoreError, "frozen PR target"
        ):
            self.store.put_session({
                **SESSION,
                "audience": {"mode": "report", "why": "bypass delivery"},
            })

    def test_question_does_not_change_an_accepted_report_finding(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            dict(self.target(), state="closed"), diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)
        accepted = self.store.produce("accept-1", 1, "accept", "Include it.")
        self.store.ack(accepted["seq"])
        before = self.store.snapshot()
        asked = self.store.produce("question-1", 1, "question", "Is this proven?")
        self.store.apply(asked["seq"], QuestionActions.RESULT)
        self.store.ack(asked["seq"])
        self.assertEqual(self.store.snapshot(), before)

    def test_review_audience_requires_a_frozen_or_legacy_pr(self):
        with self.assertRaisesRegex(
            session_store.StoreError, "frozen PR target or legacy PR marker"
        ):
            self.store.put_session({
                **SESSION,
                "audience": {"mode": "review", "why": "bypass delivery"},
            })

    def test_report_audience_cannot_carry_lands(self):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        session = self.store.snapshot()[0]
        session["lands"] = [{
            "state": "ready",
            "what": "external work",
            "where": "somewhere else",
        }]

        with self.assertRaisesRegex(
            session_store.StoreError, "report audience cannot have lands"
        ):
            self.store.put_session(session)

    def test_freeze_overrides_a_prefreeze_pr_audience(self):
        self.store.put_session(dict(SESSION, delivery_branch="stale"))
        diff, metadata = self.inputs()

        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )

        self.assertEqual(self.store.snapshot()[0]["audience"]["mode"], "review")
        self.assertNotIn("delivery_branch", self.store.snapshot()[0])

    def test_exact_replay_preserves_a_historical_audience(self):
        diff, metadata = self.inputs()
        target = self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        self.set_historical_audience("branch")

        diff, metadata = self.inputs()
        replay = self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )

        self.assertEqual(replay, target)
        self.assertEqual(self.store.snapshot()[0]["audience"]["mode"], "branch")
        self.store.put_beat(FLAG)
        with self.assertRaisesRegex(session_store.Conflict, "frozen lifecycle"):
            self.store.produce("accept-1", 1, "accept", "yes")

    def test_report_accept_is_terminal_and_freezes_agent_content(self):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)

        action = self.store.produce("accept-1", 1, "accept", "include it")

        self.assertEqual(action["result"]["delivery"], "none")
        self.assertEqual(
            self.store.presentation_snapshot()[1][0]["delivery"]["state"],
            "none",
        )
        with self.assertRaisesRegex(session_store.Conflict, "cannot change slots"):
            changed = self.store.snapshot()[1][0]
            changed["slots"]["proof"] = "changed.py:1"
            self.store.put_beat(changed)
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE beats SET delivery_state = 'pending', delivery_json = ? "
                "WHERE n = 1",
                (json.dumps({"kind": "review", "cause_seq": action["seq"]}),),
            )
        with self.assertRaisesRegex(session_store.Conflict, "has not landed"):
            self.store.ack(action["seq"])
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE beats SET delivery_state = 'none', delivery_json = NULL "
                "WHERE n = 1"
            )
        self.assertEqual(self.store.ack(action["seq"]), {"handled_seq": 1})
        self.assertFalse(self.store.reconcile()["recovery"])
        with self.assertRaisesRegex(session_store.Conflict, "does not match"):
            self.store.land(action["seq"], 1, "review-url", "review")
        with self.assertRaisesRegex(session_store.Conflict, "no external delivery"):
            self.store.fail(action["seq"], "failed", "retry")

    def test_report_accept_requires_shippable_frozen_content(self):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        invalid = dict(FLAG)
        invalid["slots"] = dict(FLAG["slots"], proof="trust me")
        self.store.put_beat(invalid)

        with self.assertRaisesRegex(
            session_store.Conflict, "report acceptance requires a shippable beat"
        ):
            self.store.produce("accept-1", 1, "accept", "include it")

        self.assertEqual(self.store.snapshot()[1][0]["state"], "flag")
        self.assertIsNone(self.store.head())

    def test_accepted_report_freezes_the_decision_and_recommendation(self):
        decision = {
            "question": "Include the finding in the report?",
            "recommendation": "Include it so the missing check is visible.",
        }
        self._report_session(dict(FLAG, decision=decision, blocks_merge=True))
        self.store.produce("accept-1", 1, "accept", "include it")
        accepted = self.store.snapshot()[1][0]
        self.assertIs(accepted["blocks_merge"], True)
        with self.assertRaisesRegex(session_store.Conflict, "cannot change blocks_merge"):
            self.store.put_beat(dict(accepted, blocks_merge=False))
        changes = (
            dict(decision, question="Drop the finding instead?"),
            dict(decision, recommendation="Drop it."),
            None,
        )

        for replacement in changes:
            with self.subTest(replacement=replacement):
                changed = dict(accepted)
                if replacement is None:
                    changed.pop("decision")
                else:
                    changed["decision"] = replacement
                with self.assertRaisesRegex(
                    session_store.Conflict, "cannot change decision"
                ):
                    self.store.put_beat(changed)
                self.assertEqual(self.store.snapshot()[1][0], accepted)

        self.assertEqual(self.store.put_beat(accepted)["decision"], decision)

    def test_report_accept_ack_requires_the_accepted_beat(self):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)
        action = self.store.produce("accept-1", 1, "accept", "include it")
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM beats WHERE n = 1"
            ).fetchone()
            body = json.loads(row[0])
            body["state"] = "flag"
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1",
                (json.dumps(body),),
            )

        with self.assertRaisesRegex(
            session_store.Conflict, "no longer resolves to an accepted beat"
        ):
            self.store.ack(action["seq"])

    def test_report_accept_keeps_reviewer_notes_mutable(self):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)
        accepted = self.store.produce("accept-1", 1, "accept", "include it")
        self.store.ack(accepted["seq"])

        noted = self.store.produce("note-1", 1, "note", "reviewer follow-up")
        self.store.ack(noted["seq"])

        self.assertEqual(self.store.snapshot()[1][0]["call"], "reviewer follow-up")

    def test_report_accept_survives_export_and_reimport_without_delivery(self):
        target = dict(
            self.target(), state="closed", merged_at="2026-08-26T00:00:00Z"
        )
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)
        action = self.store.produce("accept-1", 1, "accept", "include it")
        self.store.ack(action["seq"])
        self.store.export_json()
        (self.root / "session.sqlite3").unlink()

        restored = session_store.SessionStore(self.root)

        beat = restored.presentation_snapshot()[1][0]
        self.assertEqual(beat["state"], "accepted")
        self.assertEqual(beat["delivery"]["state"], "none")
        self.assertFalse(restored.reconcile()["recovery"])

    def _report_session(self, beat=FLAG):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(target, diff, metadata, self.context_input())
        self.store.put_beat(beat)
        return self.store

    def test_a_report_accept_writes_the_finding_to_a_file_that_outlives_the_store(self):
        self._report_session()
        action = self.store.produce("accept-1", 1, "accept", "include it")
        self.store.ack(action["seq"])

        exported = self.store.export_json()
        findings = self.root / "findings.md"

        self.assertEqual(exported["findings"], str(findings))
        text = findings.read_text(encoding="utf-8")
        self.assertIn("# Findings: acme/widget#7", text)
        self.assertIn("1 finding included.", text)
        self.assertIn("## Beat 1: unpinned", text)
        self.assertIn("- **Where** `a.py:1`", text)
        self.assertIn("- **Tier** core", text)
        self.assertIn("- **FIX** pin it", text)
        self.assertIn("**Your call.** include it", text)

    def test_the_findings_file_is_derived_so_a_second_export_changes_no_bytes(self):
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.store.export_json()
        findings = self.root / "findings.md"
        first = findings.read_bytes()

        self.store.export_json()

        self.assertEqual(findings.read_bytes(), first)

    def test_a_later_note_rewrites_the_call_in_place_rather_than_stacking_a_copy(self):
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.store.ack(self.store.produce("note-1", 1, "note", "second thoughts")["seq"])

        self.store.export_json()

        text = (self.root / "findings.md").read_text(encoding="utf-8")
        self.assertIn("**Your call.** second thoughts", text)
        self.assertNotIn("include it", text)
        self.assertEqual(text.count("## Beat 1:"), 1)

    def test_agent_text_cannot_start_a_line_of_the_findings_document(self):
        injected = dict(FLAG)
        injected["claim"] = "### not a heading"
        injected["slots"] = dict(FLAG["slots"], fix="pin it\n# nor this")
        self._report_session(injected)
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])

        self.store.export_json()

        text = (self.root / "findings.md").read_text(encoding="utf-8")
        self.assertIn("## Beat 1: ### not a heading", text)
        self.assertIn("- **FIX** pin it # nor this", text)
        for line in text.splitlines():
            self.assertFalse(line.startswith("# ") and "nor this" in line)

    def test_a_report_session_with_nothing_included_still_says_so(self):
        self._report_session()

        self.store.export_json()

        self.assertIn(
            "0 findings included.",
            (self.root / "findings.md").read_text(encoding="utf-8"),
        )

    def test_only_the_report_audience_gets_a_findings_file(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)
        self.store.produce("accept-1", 1, "accept", "ship it")

        exported = self.store.export_json()

        self.assertIsNone(exported["findings"])
        self.assertFalse((self.root / "findings.md").exists())

    def test_a_failed_findings_write_leaves_the_accepted_finding_durable(self):
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        real = session_store._atomic_write

        def refuse(path, payload):
            if path.name == "findings.md":
                raise OSError("no space left on device")
            return real(path, payload)

        with mock.patch.object(session_store, "_atomic_write", refuse):
            with self.assertRaisesRegex(OSError, "no space left"):
                self.store.export_json()

        self.assertEqual(self.store.snapshot()[1][0]["state"], "accepted")
        self.assertFalse((self.root / "findings.md").exists())
        self.store.export_json()
        self.assertIn(
            "## Beat 1: unpinned",
            (self.root / "findings.md").read_text(encoding="utf-8"),
        )

    def test_a_repair_rewrites_the_findings_it_could_not_read_before(self):
        """findings.md is the only copy of the prose off the store, and a build that
        could not read these keys is what left the copy on disk without it."""
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.shout_slots(1)
        self.store.export_json()
        (self.root / "findings.md").write_text(
            "# Findings: acme/widget#7\n\n## Beat 1: unpinned\n", encoding="utf-8"
        )

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(upgraded.snapshot()[1][0]["slots"], FLAG["slots"])
        self.assertIn(
            "- **WHAT** x", (self.root / "findings.md").read_text(encoding="utf-8")
        )
        exported = json.loads(
            (self.root / "beats" / "01.json").read_text(encoding="utf-8")
        )
        self.assertEqual(exported["slots"], FLAG["slots"])

    def test_a_failed_export_leaves_the_repair_for_the_next_open(self):
        """The export runs before the version bump commits, so the one signal that the
        exports are stale is not spent on a write that did not land."""
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.shout_slots(1)
        self.store.export_json()
        real = session_store._atomic_write

        def refuse(path, payload):
            if path.name == "session.json":
                raise OSError("no space left on device")
            return real(path, payload)

        with mock.patch.object(session_store, "_atomic_write", refuse):
            with self.assertRaisesRegex(OSError, "no space left"):
                session_store.SessionStore(self.root)

        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
        retried = session_store.SessionStore(self.root)
        self.assertEqual(retried.snapshot()[1][0]["slots"], FLAG["slots"])
        self.assertIn(
            "- **WHAT** x", (self.root / "findings.md").read_text(encoding="utf-8")
        )

    def shout_slots(self, n, downgrade=True):
        """Put a beat back the way a pre-SQLite walk wrote it, on a database to match."""
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM beats WHERE n = ?", (n,)
            ).fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {
                key.upper(): value for key, value in beat["slots"].items()
            }
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = ?", (json.dumps(beat), n)
            )
            if downgrade:
                db.execute("PRAGMA user_version = 5")

    def test_the_findings_read_a_beat_the_repair_had_to_leave_alone(self):
        """An authorization pins a beat's bytes, so upper case outlives the repair there.
        The prose is still what the reviewer included, and this file is where it lives."""
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.shout_slots(1, downgrade=False)

        self.store.export_json()

        self.assertIn(
            "- **WHAT** x", (self.root / "findings.md").read_text(encoding="utf-8")
        )
        stored = json.loads(
            (self.root / "beats" / "01.json").read_text(encoding="utf-8")
        )
        self.assertEqual(sorted(stored["slots"]), ["FIX", "PROOF", "RISK", "WHAT"])

    def test_opening_a_report_session_repairs_findings_that_drifted(self):
        """A delivered session has no next mutation to rewrite this file, and the page
        would otherwise say one thing while the only copy off the store says another."""
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.store.export_json()
        findings = self.root / "findings.md"
        findings.write_text("# Findings: acme/widget#7\n", encoding="utf-8")

        session_store.SessionStore(self.root)

        self.assertIn("- **WHAT** x", findings.read_text(encoding="utf-8"))
        stamp = findings.stat().st_mtime_ns
        session_store.SessionStore(self.root)
        self.assertEqual(findings.stat().st_mtime_ns, stamp)

    def test_a_report_beat_may_be_written_back_but_still_not_changed(self):
        """Upper case survives where an authorization pinned it, and the frozen-field
        rule has to read the two spellings as the same slots."""
        self._report_session()
        self.store.ack(self.store.produce("accept-1", 1, "accept", "include it")["seq"])
        self.shout_slots(1, downgrade=False)
        store = session_store.SessionStore(self.root)
        read_back = store.snapshot()[1][0]

        store.put_beat(read_back)

        self.assertEqual(sorted(store.snapshot()[1][0]["slots"]), sorted(read_back["slots"]))
        edited = dict(read_back, slots=dict(read_back["slots"], RISK="a different risk"))
        with self.assertRaisesRegex(session_store.Conflict, "cannot change slots"):
            store.put_beat(edited)

    def test_invalid_accepted_report_cannot_be_reimported(self):
        target = dict(self.target(), state="closed", merged_at=None)
        diff, metadata = self.inputs()
        self.store.freeze_target(
            target, diff, metadata, self.context_input()
        )
        self.store.put_beat(FLAG)
        action = self.store.produce("accept-1", 1, "accept", "include it")
        self.store.ack(action["seq"])
        self.store.export_json()
        path = self.root / "beats" / "01.json"
        exported = json.loads(path.read_text(encoding="utf-8"))
        exported["slots"]["proof"] = "trust me"
        path.write_text(json.dumps(exported), encoding="utf-8")
        (self.root / "session.sqlite3").unlink()

        with self.assertRaisesRegex(
            session_store.MigrationError, "accepted report beat 1 is not shippable"
        ):
            session_store.SessionStore(self.root)

    def test_execution_policy_is_target_bound_write_once_and_idempotent(self):
        diff, metadata = self.inputs()
        target = self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        before = self.store.delivery_state()["render_revision"]
        policy = self.store.freeze_execution("no_exec")
        after = self.store.delivery_state()["render_revision"]

        self.assertEqual(policy, {
            "version": 1,
            "trust": "untrusted",
            "mode": "no_exec",
            "target": {
                "repo": target["repo"],
                "number": target["number"],
                "base_sha": target["base_sha"],
                "head_sha": target["head_sha"],
                "diff_sha256": target["diff_sha256"],
                "trusted_context_sha256": target["trusted_context_sha256"],
            },
        })
        self.assertEqual(after, before)
        self.assertEqual(self.store.freeze_execution("no_exec"), policy)
        self.assertEqual(self.store.delivery_state()["render_revision"], after)
        with self.assertRaisesRegex(session_store.StoreError, "one of no_exec"):
            self.store.freeze_execution("sandboxed")
        with self.assertRaisesRegex(session_store.Conflict, "freeze-execution"):
            self.store.patch_session({"execution_policy": policy})
        without_policy = dict(self.store.snapshot()[0])
        without_policy.pop("execution_policy")
        with self.assertRaisesRegex(session_store.Conflict, "cannot change"):
            self.store.put_session(without_policy)

    def test_target_code_execution_is_not_a_supported_policy(self):
        self.freeze()

        with self.assertRaisesRegex(session_store.StoreError, "one of no_exec"):
            self.store.freeze_execution("sandboxed")

        policy = self.store.freeze_execution("no_exec")
        self.assertEqual(policy["mode"], "no_exec")
        with self.assertRaisesRegex(session_store.Conflict, "forbids"):
            self.store.check_execution()

    def test_the_frozen_diff_is_read_through_the_store_and_hash_verified(self):
        """SKILL.md says to inspect the frozen diff through Underwrite's own tools, and
        read-blob covered only the blobs; opening pr.diff by hand was the only way."""
        diff, metadata = self.inputs()
        target = self.store.freeze_target(self.target(), diff, metadata)

        read = self.store.read_diff()
        self.assertEqual(read["sha256"], target["diff_sha256"])
        self.assertEqual(read["bytes"], target["diff_bytes"])
        self.assertEqual(read["encoding"], "utf-8")
        self.assertEqual(
            read["content"], (self.root / "pr.diff").read_text(encoding="utf-8")
        )

    def test_reading_the_diff_refuses_a_projection_that_no_longer_matches(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(self.target(), diff, metadata)

        (self.root / "pr.diff").write_text("not the frozen diff\n", encoding="utf-8")
        with self.assertRaisesRegex(session_store.Conflict, "does not match"):
            self.store.read_diff()

        (self.root / "pr.diff").unlink()
        with self.assertRaisesRegex(session_store.Conflict, "is missing"):
            self.store.read_diff()

    def test_reading_the_diff_fails_closed_above_max_bytes_without_reading_the_file(self):
        diff, metadata = self.inputs()
        target = self.store.freeze_target(self.target(), diff, metadata)

        with mock.patch.object(
            session_store, "_bounded_file_bytes",
            side_effect=AssertionError("pr.diff should not be read above max_bytes"),
        ), mock.patch.object(
            Path, "read_bytes",
            side_effect=AssertionError("Path.read_bytes should not be called"),
        ):
            with self.assertRaisesRegex(session_store.Conflict, "above max_bytes"):
                self.store.read_diff(max_bytes=target["diff_bytes"] - 1)
        self.assertEqual(
            self.store.read_diff(max_bytes=target["diff_bytes"])["bytes"],
            target["diff_bytes"],
        )
        with self.assertRaisesRegex(session_store.StoreError, "diff max_bytes"):
            self.store.read_diff(max_bytes=0)

    def test_frozen_artifact_reads_refuse_symlinks_and_fifos(self):
        content = "review from the frozen base\n"
        encoded = content.encode("utf-8")
        blob_sha = hashlib.sha1(
            b"blob " + str(len(encoded)).encode("ascii") + b"\0" + encoded
        ).hexdigest()
        context = {
            "version": 1,
            "base_sha": self.target()["base_sha"],
            "files": [{
                "path": "AGENTS.md",
                "mode": "100644",
                "blob_sha": blob_sha,
                "content": content,
            }],
        }
        diff, metadata = self.inputs()
        bundle = self.root / "captured.bundle"
        bundle.write_bytes(b"exact Git objects\n")
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input(document=context), bundle
        )

        elsewhere_diff = self.root / "elsewhere.diff"
        elsewhere_diff.write_bytes((self.root / "pr.diff").read_bytes())
        (self.root / "pr.diff").unlink()
        (self.root / "pr.diff").symlink_to(elsewhere_diff)
        with self.assertRaises(session_store.Conflict):
            self.store.read_diff()
        with self.assertRaises(session_store.Conflict):
            self.store.read_verified_target_diff()
        (self.root / "pr.diff").unlink()
        os.mkfifo(self.root / "pr.diff")
        with self.assertRaises(session_store.Conflict):
            self.store.read_diff()
        with self.assertRaises(session_store.Conflict):
            self.store.read_verified_target_diff()
        (self.root / "pr.diff").unlink()
        elsewhere_diff.replace(self.root / "pr.diff")

        elsewhere_ctx = self.root / "elsewhere.json"
        elsewhere_ctx.write_bytes((self.root / "trusted-context.json").read_bytes())
        (self.root / "trusted-context.json").unlink()
        (self.root / "trusted-context.json").symlink_to(elsewhere_ctx)
        with self.assertRaises(session_store.Conflict):
            self.store.read_trusted_context()
        (self.root / "trusted-context.json").unlink()
        os.mkfifo(self.root / "trusted-context.json")
        with self.assertRaises(session_store.Conflict):
            self.store.read_trusted_context()
        (self.root / "trusted-context.json").unlink()
        elsewhere_ctx.replace(self.root / "trusted-context.json")

        elsewhere_bundle = self.root / "elsewhere.bundle"
        elsewhere_bundle.write_bytes((self.root / "pr.bundle").read_bytes())
        (self.root / "pr.bundle").unlink()
        (self.root / "pr.bundle").symlink_to(elsewhere_bundle)
        copied = self.root / "copy-symlink.bundle"
        with self.assertRaises(session_store.Conflict):
            self.store.copy_verified_object_bundle(copied)
        self.assertFalse(copied.exists())
        (self.root / "pr.bundle").unlink()
        os.mkfifo(self.root / "pr.bundle")
        copied_fifo = self.root / "copy-fifo.bundle"
        with self.assertRaises(session_store.Conflict):
            self.store.copy_verified_object_bundle(copied_fifo)
        self.assertFalse(copied_fifo.exists())

    def test_trusted_context_is_semantically_validated_and_hash_verified(self):
        content = "review from the frozen base\n"
        encoded = content.encode("utf-8")
        blob_sha = hashlib.sha1(
            b"blob " + str(len(encoded)).encode("ascii") + b"\0" + encoded
        ).hexdigest()
        context = {
            "version": 1,
            "base_sha": self.target()["base_sha"],
            "files": [{
                "path": "AGENTS.md",
                "mode": "100644",
                "blob_sha": blob_sha,
                "content": content,
            }],
        }
        diff, metadata = self.inputs()
        target = self.store.freeze_target(
            self.target(), diff, metadata, self.context_input(document=context)
        )

        self.assertEqual(self.store.read_trusted_context(), context)
        policy = self.store.freeze_execution("no_exec")
        with self.assertRaisesRegex(session_store.Conflict, "forbids"):
            self.store.check_execution()
        self.assertEqual(
            policy["target"]["trusted_context_sha256"],
            target["trusted_context_sha256"],
        )

        (self.root / "trusted-context.json").write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(session_store.Conflict, "does not match"):
            self.store.read_trusted_context()
        with self.assertRaisesRegex(session_store.Conflict, "one exact regular file"):
            self.store.check_execution()

    def test_trusted_context_rejects_a_governing_symlink(self):
        content = "rules.md"
        encoded = content.encode("utf-8")
        blob_sha = hashlib.sha1(
            b"blob " + str(len(encoded)).encode("ascii") + b"\0" + encoded
        ).hexdigest()
        context = {
            "version": 1,
            "base_sha": self.target()["base_sha"],
            "files": [{
                "path": "AGENTS.md",
                "mode": "120000",
                "blob_sha": blob_sha,
                "content": content,
            }],
        }
        diff, metadata = self.inputs()

        with self.assertRaisesRegex(session_store.StoreError, "regular file"):
            self.store.freeze_target(
                self.target(), diff, metadata, self.context_input(document=context)
            )

        self.assertNotIn("target", self.store.snapshot()[0])

    def test_a_context_for_a_different_base_is_never_frozen(self):
        context = {
            "version": 1,
            "base_sha": "f" * 40,
            "files": [],
        }
        diff, metadata = self.inputs()

        with self.assertRaisesRegex(session_store.StoreError, "base_sha"):
            self.store.freeze_target(
                self.target(), diff, metadata, self.context_input(document=context)
            )

        self.assertNotIn("target", self.store.snapshot()[0])
        self.assertFalse((self.root / "trusted-context.json").exists())

    def test_open_pr_uses_review_without_relaxing_no_exec(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        policy = self.store.freeze_execution("no_exec")
        self.store.put_beat(FLAG)

        with self.assertRaisesRegex(session_store.Conflict, "target is frozen"):
            self.store.patch_session({"audience": {"mode": "branch"}})
        accepted = self.store.produce("accept-1", 1, "accept", "include it")
        self.assertEqual(self.store.ack(accepted["seq"]), {"handled_seq": 1})
        self.assertTrue(self.store.delivery_state()["recovery"])
        intent = self.store.prepare_review("COMMENT", "Summary", {
            "1": {"path": "a.py", "line": 1, "side": "RIGHT", "body": "Pin it."}
        })
        landed = self.store.land_intent(
            intent["intent_id"], "https://example.test/review/1"
        )
        self.assertEqual(landed["deliveries"][0]["kind"], "review")
        self.assertFalse(self.store.delivery_state()["recovery"])
        session = self.store.snapshot()[0]
        self.assertEqual(session["audience"]["mode"], "review")
        self.assertEqual(session["execution_policy"], policy)

    def test_a_v3_pr_without_trusted_context_requires_replacement(self):
        self.freeze()
        self.store.freeze_execution("no_exec")
        self.store.put_beat(FLAG)
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.pop("execution_policy")
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            db.execute("PRAGMA user_version = 3")

        self.store = session_store.SessionStore(self.root)

        self.assertEqual(
            self.store.snapshot()[0]["execution_policy"]["mode"], "no_exec"
        )
        with self.assertRaisesRegex(
            session_store.Conflict, "no frozen trusted context.*replacement"
        ):
            self.store.produce("accept-1", 1, "accept", "include it")

    def test_a_v3_contextless_review_delivery_requires_replacement(self):
        self.freeze()
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.pop("execution_policy")
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
        with mock.patch.object(
            session_store, "EXECUTION_MODES", ("sandboxed", "no_exec")
        ), mock.patch.object(
            session_store.SessionStore, "_replacement_reason", return_value=None
        ):
            self.store.freeze_execution("sandboxed")
            self.store.put_beat(FLAG)
            action = self.store.produce("accept-1", 1, "accept", "include it")
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA user_version = 3")

        upgraded = session_store.SessionStore(self.root)
        pending = upgraded.reconcile()["pending_deliveries"]

        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]["blocked"])
        self.assertIn("do not perform external delivery", pending[0]["blocked_reason"])
        with self.assertRaisesRegex(session_store.Conflict, "supervised replacement"):
            upgraded.land(
                action["seq"], 1, "https://example.test/review/1", "review"
            )

    def test_v3_pr_sessions_discard_claimed_sandboxing_and_block_new_commit_land(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.pop("execution_policy")
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
        with mock.patch.object(
            session_store, "EXECUTION_MODES", ("sandboxed", "no_exec")
        ), mock.patch.object(
            session_store.SessionStore, "_replacement_reason", return_value=None
        ):
            self.store.freeze_execution("sandboxed")
            self.set_historical_audience("branch")
            self.store.put_beat(FLAG)
            action = self.store.produce("accept-1", 1, "accept", "yes")
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA user_version = 3")

        self.store = session_store.SessionStore(self.root)

        self.assertEqual(
            self.store.snapshot()[0]["execution_policy"]["mode"], "no_exec"
        )
        pending = self.store.reconcile()["pending_deliveries"]
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]["blocked"])
        self.assertIn("frozen lifecycle", pending[0]["blocked_reason"])
        with self.assertRaisesRegex(session_store.Conflict, "supervised replacement"):
            self.store.land(action["seq"], 1, "c" * 40, "commit", branch="feature")

    def test_v3_applied_navigation_replay_uses_the_migrated_execution_policy(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        action = self.store.produce("nav-1", None, "next", "")
        moved = dict(self.store.snapshot()[0], cursor=2, current_beat=2)
        original_v3_session = dict(moved)
        original_v3_session.update({
            "execution_policy": {"mode": "user metadata"},
            "legacy_pr": {"repo": "other/project", "number": 99},
        })
        result = {"kind": "walk", "cursor": 2, "current_beat": 2, "tier": "core"}
        applied = self.store.apply(action["seq"], result, session=moved)

        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.update({
                "execution_policy": {"mode": "user metadata"},
                "legacy_pr": {"repo": "other/project", "number": 99},
            })
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            row = db.execute(
                "SELECT result_json FROM actions WHERE seq = ?", (action["seq"],)
            ).fetchone()
            application = json.loads(row[0])
            application["session"] = dict(original_v3_session)
            db.execute(
                "UPDATE actions SET result_json = ? WHERE seq = ?",
                (json.dumps(application), action["seq"]),
            )
            db.execute("PRAGMA user_version = 3")

        self.store = session_store.SessionStore(self.root)
        current, _beats = self.store.snapshot()

        self.assertEqual(
            self.store.apply(
                action["seq"], result, session=original_v3_session
            ),
            applied,
        )
        self.assertEqual(
            self.store.apply(action["seq"], result, session=current), applied
        )
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT result_json FROM actions WHERE seq = ?", (action["seq"],)
            ).fetchone()
        application = json.loads(row[0])
        self.assertEqual(
            application["session"]["execution_policy"],
            current["execution_policy"],
        )

    def test_v3_produced_navigation_uses_the_migrated_execution_policy(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        first = self.store.produce("nav-1", None, "next", "")
        second = self.store.produce("nav-2", None, "back", "")
        original = dict(self.store.snapshot()[0])
        original.pop("execution_policy")
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.pop("execution_policy")
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            db.execute("PRAGMA user_version = 3")

        self.store = session_store.SessionStore(self.root)
        moved = dict(original, cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2}
        self.assertEqual(
            self.store.apply(first["seq"], result, session=moved)["state"],
            "applied",
        )
        self.store.ack(first["seq"])
        current, beats = self.store.snapshot()
        current.pop("execution_policy")
        self.assertEqual(
            self.store.reconcile_action(
                second["seq"],
                result,
                session=current,
                beats=beats,
                evidence="the migrated target session is already on disk",
            )["state"],
            "applied",
        )

    def test_no_exec_migration_keeps_an_exact_landed_commit_replay_idempotent(self):
        diff, metadata = self.inputs()
        self.store.freeze_target(
            self.target(), diff, metadata, self.context_input()
        )
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.pop("execution_policy")
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
        with mock.patch.object(
            session_store, "EXECUTION_MODES", ("sandboxed", "no_exec")
        ), mock.patch.object(
            session_store.SessionStore, "_replacement_reason", return_value=None
        ):
            self.store.freeze_execution("sandboxed")
            self.set_historical_audience("branch")
            self.store.put_beat(FLAG)
            action = self.store.produce("accept-1", 1, "accept", "yes")
            landed = self.store.land(
                action["seq"], 1, "c" * 40, "commit", branch="feature"
            )
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.pop("execution_policy")
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            db.execute("PRAGMA user_version = 3")

        self.store = session_store.SessionStore(self.root)

        self.assertEqual(
            self.store.land(
                action["seq"], 1, "c" * 40, "commit", branch="feature"
            ),
            landed,
        )

    def test_a_delivery_branch_is_write_once_through_its_gateway(self):
        self.freeze()
        self.set_historical_audience("branch")

        pinned = self.store.pin_branch("feature")

        self.assertEqual(pinned["delivery_branch"], "feature")
        self.assertEqual(self.store.pin_branch("feature"), pinned)
        with self.assertRaisesRegex(session_store.Conflict, "cannot change"):
            self.store.pin_branch("another")
        with self.assertRaisesRegex(session_store.Conflict, "pin-branch"):
            self.store.patch_session({"delivery_branch": "another"})
        without_branch = dict(self.store.snapshot()[0])
        without_branch.pop("delivery_branch")
        with self.assertRaisesRegex(session_store.Conflict, "cannot change"):
            self.store.put_session(without_branch)

    def test_exact_replay_repairs_a_corrupt_projection(self):
        target = self.freeze()
        (self.root / "pr.diff").write_bytes(b"tampered")
        with self.assertRaisesRegex(session_store.Conflict, "one exact regular file"):
            self.store.verify_target_files()

        replay = self.freeze()

        self.assertEqual(replay, target)
        self.assertEqual(self.store.verify_target_files(), target)

    def test_verified_diff_returns_the_exact_hashed_bytes(self):
        target = self.freeze()

        read_target, data = self.store.read_verified_target_diff()
        (self.root / "pr.diff").write_bytes(b"changed\n")

        self.assertEqual(read_target, target)
        self.assertEqual(data, self.diff_text().encode())
        with self.assertRaisesRegex(session_store.Conflict, "does not match"):
            self.store.read_verified_target_diff()

    def test_object_bundle_is_hash_bound_and_verified_on_every_read(self):
        diff, metadata = self.inputs()
        bundle = self.root / "captured.bundle"
        bundle.write_bytes(b"exact Git objects\n")

        target = self.store.freeze_target(
            self.target(), diff, metadata, None, bundle
        )

        self.assertEqual(self.store.read_object_bundle(), b"exact Git objects\n")
        copied = self.root / "verified-copy.bundle"
        self.assertEqual(self.store.copy_verified_object_bundle(copied), target)
        self.assertEqual(copied.read_bytes(), b"exact Git objects\n")
        with mock.patch.object(
            session_store, "MAX_OBJECT_BUNDLE_MEMORY_BYTES", 1
        ):
            with self.assertRaisesRegex(session_store.Conflict, "too large"):
                self.store.read_object_bundle()
        self.assertEqual(
            target["object_bundle_sha256"],
            hashlib.sha256(b"exact Git objects\n").hexdigest(),
        )
        self.assertEqual(target["object_bundle_bytes"], 18)
        self.assertEqual(
            self.store.snapshot()[0]["execution_policy"]["target"][
                "object_bundle_sha256"
            ],
            target["object_bundle_sha256"],
        )

        (self.root / "pr.bundle").write_bytes(b"tampered\n")
        bad_copy = self.root / "bad-copy.bundle"
        with self.assertRaisesRegex(session_store.Conflict, "does not match"):
            self.store.copy_verified_object_bundle(bad_copy)
        self.assertFalse(bad_copy.exists())
        with self.assertRaisesRegex(session_store.Conflict, "one exact regular file"):
            self.store.read_object_bundle()
        with self.assertRaisesRegex(session_store.Conflict, "one exact regular file"):
            self.store.verify_target_files()

    def test_concurrent_different_freezes_cannot_split_identity_and_diff(self):
        first = self.inputs("1")
        second = self.inputs("2")
        ready = threading.Barrier(2)
        results, errors = [], []

        def freeze(target, inputs):
            ready.wait()
            try:
                results.append(self.store.freeze_target(target, *inputs))
            except session_store.Conflict as error:
                errors.append(error)

        threads = [
            threading.Thread(target=freeze, args=(self.target("1"), first)),
            threading.Thread(target=freeze, args=(self.target("2"), second)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        frozen = self.store.verify_target_files()
        expected = self.diff_text("1" if frozen["base_sha"] == "a" * 40 else "2").encode()
        self.assertEqual((self.root / "pr.diff").read_bytes(), expected)

    def test_target_publication_serializes_with_the_first_beat(self):
        diff, metadata = self.inputs()
        publishing = threading.Event()
        release = threading.Event()
        beat_started = threading.Event()
        frozen, freeze_errors, beat_errors = [], [], []
        replace = session_store.os.replace

        def paused_replace(source, destination):
            if Path(destination) == self.root / "pr.json":
                publishing.set()
                if not release.wait(5):
                    raise RuntimeError("timed out waiting to publish target")
            return replace(source, destination)

        def freeze():
            try:
                frozen.append(
                    self.store.freeze_target(self.target(), diff, metadata)
                )
            except Exception as error:
                freeze_errors.append(error)

        def add_beat():
            beat_started.set()
            try:
                self.store.put_beat(FLAG)
            except Exception as error:
                beat_errors.append(error)

        with mock.patch.object(session_store.os, "replace", paused_replace):
            freeze_thread = threading.Thread(target=freeze)
            freeze_thread.start()
            self.assertTrue(publishing.wait(5))

            beat_thread = threading.Thread(target=add_beat)
            beat_thread.start()
            self.assertTrue(beat_started.wait(5))
            beat_thread.join(0.5)
            beat_was_blocked = beat_thread.is_alive()

            release.set()
            freeze_thread.join(5)
            beat_thread.join(5)

        self.assertTrue(beat_was_blocked)
        self.assertFalse(freeze_thread.is_alive())
        self.assertFalse(beat_thread.is_alive())
        self.assertEqual(freeze_errors, [])
        self.assertEqual(len(frozen), 1)
        self.assertEqual(beat_errors, [])
        self.assertEqual(self.store.snapshot()[1][0]["n"], 1)
        self.assertEqual(
            self.store.snapshot()[0]["execution_policy"]["mode"], "no_exec"
        )
        self.assertEqual(self.store.verify_target_files(), frozen[0])

    def test_a_failed_database_save_publishes_no_target_and_retry_repairs_it(self):
        diff, metadata = self.inputs()
        with mock.patch.object(
            self.store, "_save_session", side_effect=OSError("database unavailable")
        ):
            with self.assertRaisesRegex(OSError, "database unavailable"):
                self.store.freeze_target(self.target(), diff, metadata)

        self.assertNotIn("target", self.store.snapshot()[0])
        target = self.store.freeze_target(self.target(), diff, metadata)
        self.assertEqual(self.store.verify_target_files(), target)


class CreatingAndMigrating(StoreCase):
    def test_v3_produced_navigation_uses_the_migrated_legacy_marker(self):
        first = self.store.produce("nav-1", None, "next", "")
        second = self.store.produce("nav-2", None, "back", "")
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            original = json.loads(row[0])
            original["number"] = 7
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(original),),
            )
            db.execute("PRAGMA user_version = 3")

        upgraded = session_store.SessionStore(self.root)
        moved = dict(original, cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2}
        self.assertEqual(
            upgraded.apply(first["seq"], result, session=moved)["state"],
            "applied",
        )
        upgraded.ack(first["seq"])
        current, beats = upgraded.snapshot()
        current.pop("legacy_pr")
        self.assertEqual(
            upgraded.reconcile_action(
                second["seq"],
                result,
                session=current,
                beats=beats,
                evidence="the migrated legacy session is already on disk",
            )["state"],
            "applied",
        )

    def test_legacy_marker_wins_over_changed_visible_identity_on_replay(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(
            json.dumps({**SESSION, "number": 7}), encoding="utf-8"
        )
        store = session_store.SessionStore(root)
        store.patch_session({"repo": "other/project", "number": 99})
        first = store.produce("nav-1", None, "next", "")
        moved = dict(store.snapshot()[0], cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2}
        applied = store.apply(first["seq"], result, session=moved)

        self.assertEqual(store.apply(first["seq"], result, session=moved), applied)
        store.ack(first["seq"])
        second = store.produce("nav-2", None, "back", "")
        current, beats = store.snapshot()
        reconciled = store.reconcile_action(
            second["seq"],
            result,
            session=current,
            beats=beats,
            evidence="the diverged legacy identity is already on disk",
        )
        self.assertEqual(
            store.reconcile_action(
                second["seq"],
                result,
                session=current,
                beats=beats,
                evidence="the same receipt is replayed",
            ),
            reconciled,
        )

    def test_v3_navigation_receipt_keeps_its_own_historical_identity(self):
        action = self.store.produce("nav-1", None, "next", "")
        moved = dict(self.store.snapshot()[0], cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2}
        applied = self.store.apply(action["seq"], result, session=moved)

        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            current = json.loads(row[0])
            current["number"] = 7
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(current),),
            )
            db.execute("PRAGMA user_version = 3")

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(
            upgraded.snapshot()[0]["legacy_pr"],
            {"repo": "acme/widget", "number": 7},
        )
        self.assertEqual(
            upgraded.apply(action["seq"], result, session=moved), applied
        )
        self.assertEqual(
            session_store.SessionStore(self.root).snapshot()[0],
            upgraded.snapshot()[0],
        )

    def test_v3_targetless_pr_navigation_replays_old_and_current_envelopes(self):
        action = self.store.produce("nav-1", None, "next", "")
        moved = dict(self.store.snapshot()[0], cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2}
        applied = self.store.apply(action["seq"], result, session=moved)
        original_v3_session = dict(moved)
        original_v3_session.update({
            "number": 7,
            "legacy_pr": {"repo": "other/project", "number": 99},
            "execution_policy": {"mode": "sandboxed"},
        })

        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body.update(original_v3_session)
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            row = db.execute(
                "SELECT result_json FROM actions WHERE seq = ?", (action["seq"],)
            ).fetchone()
            application = json.loads(row[0])
            application["session"] = dict(original_v3_session)
            db.execute(
                "UPDATE actions SET result_json = ? WHERE seq = ?",
                (json.dumps(application), action["seq"]),
            )
            db.execute("PRAGMA user_version = 3")

        self.store = session_store.SessionStore(self.root)
        current, _beats = self.store.snapshot()

        self.assertEqual(
            current["legacy_pr"], {"repo": "acme/widget", "number": 7}
        )
        self.assertNotIn("execution_policy", current)
        self.assertEqual(
            self.store.apply(
                action["seq"], result, session=original_v3_session
            ),
            applied,
        )
        self.assertEqual(
            self.store.apply(action["seq"], result, session=current), applied
        )

    def test_legacy_import_discards_a_user_execution_policy(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(
            json.dumps({
                **SESSION,
                "number": 7,
                "execution_policy": {"mode": "sandboxed"},
            }),
            encoding="utf-8",
        )

        session = session_store.SessionStore(root).snapshot()[0]

        self.assertNotIn("execution_policy", session)
        self.assertEqual(
            session["legacy_pr"], {"repo": "acme/widget", "number": 7}
        )

    def test_legacy_import_preserves_a_valid_legacy_pr_marker_fail_closed(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(
            json.dumps({
                **SESSION,
                "legacy_pr": {"repo": "other/project", "number": 99},
            }),
            encoding="utf-8",
        )

        store = session_store.SessionStore(root)

        self.assertEqual(
            store.snapshot()[0]["legacy_pr"],
            {"repo": "other/project", "number": 99},
        )

    def test_export_reimport_preserves_legacy_pr_after_visible_identity_is_removed(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(
            json.dumps({
                **SESSION,
                "number": 7,
                "audience": {"mode": "branch", "why": "the author owns the branch"},
            }),
            encoding="utf-8",
        )
        (root / "beats" / "01.json").write_text(
            json.dumps(FLAG), encoding="utf-8"
        )
        store = session_store.SessionStore(root)
        marker = store.snapshot()[0]["legacy_pr"]
        store.patch_session({"repo": None, "number": None})
        store.export_json()
        (root / "session.sqlite3").unlink()

        restored = session_store.SessionStore(root)

        self.assertEqual(restored.snapshot()[0]["legacy_pr"], marker)
        with self.assertRaisesRegex(
            session_store.Conflict, "supervised replacement"
        ):
            restored.produce("accept-1", 1, "accept", "yes")

    def test_v3_upgrade_discards_a_user_legacy_pr_field(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body["legacy_pr"] = "user metadata"
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            db.execute("PRAGMA user_version = 3")

        upgraded = session_store.SessionStore(self.root)

        self.assertNotIn("legacy_pr", upgraded.snapshot()[0])

    def test_v3_targetless_pr_discards_a_user_execution_policy(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body["number"] = 7
            body["execution_policy"] = {"mode": "sandboxed"}
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            db.execute("PRAGMA user_version = 3")

        session = session_store.SessionStore(self.root).snapshot()[0]

        self.assertNotIn("execution_policy", session)
        self.assertEqual(
            session["legacy_pr"], {"repo": "acme/widget", "number": 7}
        )

    def test_v3_targetless_non_pr_discards_a_user_execution_policy(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            body = json.loads(row[0])
            body["execution_policy"] = {"mode": "user metadata"}
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(body),),
            )
            db.execute("PRAGMA user_version = 3")

        first = session_store.SessionStore(self.root).snapshot()[0]
        second = session_store.SessionStore(self.root).snapshot()[0]

        self.assertNotIn("execution_policy", first)
        self.assertEqual(second, first)

    def test_a_pre_target_legacy_pr_requires_supervised_replacement(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(
            json.dumps({**SESSION, "number": 7}), encoding="utf-8"
        )
        (root / "beats" / "01.json").write_text(
            json.dumps(FLAG), encoding="utf-8"
        )
        store = session_store.SessionStore(root)

        with self.assertRaisesRegex(
            session_store.Conflict, "supervised replacement"
        ):
            store.produce("accept-1", 1, "accept", "yes")

        session, _beats = store.snapshot()
        without_marker = dict(session)
        without_marker.pop("legacy_pr")
        without_marker.pop("repo")
        without_marker.pop("number")
        with self.assertRaisesRegex(
            session_store.Conflict, "legacy PR identity cannot change"
        ):
            store.put_session(without_marker)

        store.patch_session({"repo": None, "number": None})
        with self.assertRaisesRegex(
            session_store.Conflict, "supervised replacement"
        ):
            store.produce("accept-2", 1, "accept", "yes")

        action = store.produce("nav-1", None, "next", "")
        moved = dict(store.snapshot()[0], cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2}
        self.assertEqual(
            store.apply(action["seq"], result, session=moved)["state"],
            "applied",
        )
        store.ack(action["seq"])
        recovery = store.produce("nav-2", None, "back", "")
        current, beats = store.snapshot()
        self.assertEqual(
            store.reconcile_action(
                recovery["seq"],
                {"kind": "walk", "cursor": 2, "current_beat": 2},
                session=current,
                beats=beats,
                evidence="the legacy session is already on disk",
            )["state"],
            "applied",
        )

        self.assertEqual(store.snapshot()[1][0]["state"], "flag")

    def downgrade_to_pre_identity_v1(self, format_version=1):
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("""CREATE TABLE legacy_session (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                format_version INTEGER NOT NULL,
                render_revision INTEGER NOT NULL DEFAULT 0 CHECK (render_revision >= 0),
                body_json TEXT NOT NULL
            )""")
            db.execute(
                "INSERT INTO legacy_session "
                "SELECT singleton, ?, render_revision, body_json FROM session",
                (format_version,),
            )
            db.execute("DROP TABLE session")
            db.execute("ALTER TABLE legacy_session RENAME TO session")
            db.execute("PRAGMA user_version = 1")

    def test_the_database_and_export_format_are_versioned(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        db = self.store._connect()
        try:
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 3)
        finally:
            db.close()

        session, beats = self.store.snapshot()
        self.assertEqual(session["schema_version"], 1)
        self.assertEqual([beat["n"] for beat in beats], [1, 2])

    def test_v3_non_pr_sessions_do_not_gain_a_pr_execution_policy(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA user_version = 3")

        upgraded = session_store.SessionStore(self.root)

        self.assertNotIn("execution_policy", upgraded.snapshot()[0])
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)

    def test_the_session_identity_survives_restart_but_not_recreation(self):
        first = self.store.delivery_state()["session_id"]

        self.assertEqual(
            session_store.SessionStore(self.root).delivery_state()["session_id"],
            first,
        )
        (self.root / "session.sqlite3").unlink()

        recreated = session_store.SessionStore(self.root).delivery_state()["session_id"]
        self.assertNotEqual(recreated, first)

    def test_a_pre_identity_v1_database_upgrades_without_losing_state(self):
        action = self.store.produce("legacy-nav", None, "next", "")
        before = self.store.snapshot()
        self.downgrade_to_pre_identity_v1()

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(upgraded.snapshot(), before)
        self.assertEqual(upgraded.head()["action_id"], action["action_id"])
        self.assertTrue(upgraded.delivery_state()["session_id"])
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            columns = {row[1] for row in db.execute("PRAGMA table_info(session)")}
        self.assertIn("session_id", columns)

    def test_a_v2_upgrade_restores_the_fix_approved_before_delivery_failed(self):
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.fail(action["seq"], "tests failed", "retry with the fixture")
        beat = self.beat(1)
        beat["slots"]["fix"] = "retry with the fixture"
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1",
                (json.dumps(beat),),
            )
            db.execute("PRAGMA user_version = 2")

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(upgraded.snapshot()[1][0]["slots"]["fix"], "pin it")
        failed = upgraded.presentation_snapshot()[1][0]["delivery"]
        self.assertEqual(failed["owed"], "retry with the fixture")
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)

    def test_a_v2_upgrade_strips_a_failure_injected_fix_written_in_upper_case(self):
        """The restore reads the six lowercase keys, so the slot repair has to run before
        it or the delivery error is what the beat ends up presenting as its fix."""
        beat = self.beat(1)
        beat["slots"].pop("fix")
        self.store.put_beat(beat)
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.fail(action["seq"], "tests failed", "retry with the fixture")
        beat = self.beat(1)
        beat["slots"] = {key.upper(): value for key, value in beat["slots"].items()}
        beat["slots"]["FIX"] = "retry with the fixture"
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1",
                (json.dumps(beat),),
            )
            db.execute("PRAGMA user_version = 2")

        upgraded = session_store.SessionStore(self.root)

        slots = upgraded.snapshot()[1][0]["slots"]

        self.assertNotIn("fix", slots)
        self.assertNotIn("FIX", slots)
        self.assertEqual(slots["what"], beat["slots"]["WHAT"])

    def test_a_v2_upgrade_removes_a_failure_injected_fix(self):
        beat = self.beat(1)
        beat["slots"].pop("fix")
        self.store.put_beat(beat)
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.fail(action["seq"], "tests failed", "retry with the fixture")
        beat = self.beat(1)
        beat["slots"]["fix"] = "retry with the fixture"
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1",
                (json.dumps(beat),),
            )
            db.execute("PRAGMA user_version = 2")

        upgraded = session_store.SessionStore(self.root)

        self.assertNotIn("fix", upgraded.snapshot()[1][0]["slots"])
        failed = upgraded.presentation_snapshot()[1][0]["delivery"]
        self.assertEqual(failed["owed"], "retry with the fixture")

    def test_an_unsupported_document_is_not_partially_upgraded(self):
        self.downgrade_to_pre_identity_v1(format_version=99)

        with self.assertRaisesRegex(
            session_store.StoreError, "unsupported session format version 99"
        ):
            session_store.SessionStore(self.root)

        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            columns = {row[1] for row in db.execute("PRAGMA table_info(session)")}
        self.assertNotIn("session_id", columns)

    def test_a_failed_v1_upgrade_rolls_back_its_schema_change(self):
        self.downgrade_to_pre_identity_v1()

        with mock.patch.object(
            session_store.uuid, "uuid4", side_effect=OSError("identity unavailable")
        ):
            with self.assertRaisesRegex(OSError, "identity unavailable"):
                session_store.SessionStore(self.root)

        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            columns = {row[1] for row in db.execute("PRAGMA table_info(session)")}
        self.assertNotIn("session_id", columns)

    def test_concurrent_first_open_runs_one_migration(self):
        (self.root / "session.sqlite3").unlink()
        original = session_store.SessionStore._migrate_legacy
        calls, errors = [], []
        ready = threading.Barrier(2)

        def migrate(store, override):
            calls.append(store)
            time.sleep(0.05)
            return original(store, override)

        def start():
            ready.wait()
            try:
                session_store.SessionStore(self.root)
            except Exception as error:
                errors.append(error)

        with mock.patch.object(session_store.SessionStore, "_migrate_legacy", migrate):
            threads = [threading.Thread(target=start) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)

        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)

    def test_an_action_applied_before_the_repair_still_replays_after_it(self):
        """The action snapshot keeps the spelling it was written with, and a replay of
        an interrupted effect is the documented recovery."""
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {"WHAT": "does a thing", "RISK": "r", "FIX": "f"}
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1", (json.dumps(beat),)
            )
        produced = self.store.produce("nav-1", None, "next", "")
        session, beats = self.store.snapshot()
        applied = self.store.apply(
            produced["seq"], {"kind": "walk", "cursor": 2}, session=session, beats=beats
        )
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA user_version = 5")

        upgraded = session_store.SessionStore(self.root)
        replayed = upgraded.apply(
            produced["seq"], {"kind": "walk", "cursor": 2}, session=session, beats=beats
        )

        self.assertEqual(replayed["state"], applied["state"])
        self.assertEqual(upgraded.snapshot()[1][0]["slots"]["what"], "does a thing")

    def test_a_v5_upgrade_reads_the_slots_a_pre_sqlite_walk_wrote_in_upper_case(self):
        """The prose was never lost, only unread: every reader iterates BEAT_SLOTS."""
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {"WHAT": "does a thing", "PROOF": "a.ts:1"}
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1", (json.dumps(beat),)
            )
            db.execute("PRAGMA user_version = 5")

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(
            upgraded.snapshot()[1][0]["slots"],
            {"what": "does a thing", "proof": "a.ts:1"},
        )

    def test_an_upgrade_with_nothing_to_repair_leaves_the_exports_untouched(self):
        """Every session in the wild is one version behind, and almost none of them need
        repairing. Rewriting their exports for nothing is churn under a reader."""
        self.store.export_json()
        derived = sorted(
            [self.root / "session.json", self.root / "decisions.jsonl"]
            + list((self.root / "beats").glob("*.json"))
        )
        before = {path: path.stat().st_mtime_ns for path in derived}
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA user_version = 5")

        session_store.SessionStore(self.root)

        self.assertEqual({path: path.stat().st_mtime_ns for path in derived}, before)
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)

    def test_a_current_session_opens_in_a_directory_it_cannot_write(self):
        """Reading a published review out of a directory someone locked down."""
        self.addCleanup(os.chmod, self.root, 0o755)
        os.chmod(self.root / "beats", 0o555)
        self.addCleanup(os.chmod, self.root / "beats", 0o755)
        os.chmod(self.root, 0o555)

        opened = session_store.SessionStore(self.root)

        self.assertEqual(len(opened.snapshot()[1]), 2)

    def test_the_upgrade_leaves_a_beat_whose_keys_would_collide(self):
        """Folding one onto the other would drop a slot, which is the bug, not the fix."""
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {"what": "lower", "WHAT": "upper"}
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1", (json.dumps(beat),)
            )
            db.execute("PRAGMA user_version = 5")

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(
            upgraded.snapshot()[1][0]["slots"], {"what": "lower", "WHAT": "upper"}
        )

    def test_a_beat_written_in_upper_case_is_stored_as_the_contract_spells_it(self):
        self.store.put_beat(
            {"n": 2, "state": "clean", "proof_kind": "ran", "claim": "c",
             "slots": {"WHAT": "does a thing", "PROOF": "a.ts:1"}}
        )

        stored = next(b for b in self.store.snapshot()[1] if b["n"] == 2)

        self.assertEqual(stored["slots"], {"what": "does a thing", "proof": "a.ts:1"})

    def test_a_key_that_is_no_slot_at_all_is_left_for_validation_to_report(self):
        self.store.put_beat(
            {"n": 2, "state": "clean", "proof_kind": "ran", "claim": "c",
             "slots": {"WHAT": "does a thing", "BANANA": "x"}}
        )

        stored = next(b for b in self.store.snapshot()[1] if b["n"] == 2)

        self.assertEqual(sorted(stored["slots"]), ["BANANA", "what"])
        self.assertIn(
            "beat 2: unknown slot 'BANANA'", session_store.validate_beat(stored)
        )

    def test_a_slot_spelled_two_ways_is_refused_while_the_walk_can_retype_it(self):
        """The canonical form keeps both keys rather than drop one, and then every reader
        takes the canonical spelling and the other one's prose reaches nothing."""
        colliding = {
            "n": 3, "state": "clean", "proof_kind": "ran", "claim": "c",
            "slots": {"WHAT": "the real finding", "what": "x", "proof": "b.py:1"},
        }

        with self.assertRaisesRegex(
            session_store.StoreError, "beat 3 spells slot what as WHAT and what"
        ):
            self.store.put_beat(colliding)
        self.assertEqual([beat["n"] for beat in self.store.snapshot()[1]], [1, 2])

        colliding["slots"] = {"what": "the real finding", "proof": "b.py:1"}
        self.assertEqual(
            self.store.put_beat(colliding)["slots"],
            {"what": "the real finding", "proof": "b.py:1"},
        )

    def test_a_navigation_replay_cannot_open_a_beat_that_spells_one_slot_twice(self):
        """apply creates a beat it has never seen, with the same gate and no other."""
        produced = self.store.produce("nav-1", None, "next", "")
        session, beats = self.store.snapshot()
        colliding = {
            "n": 3, "state": "clean", "proof_kind": "ran", "claim": "c",
            "slots": {"PROOF": "c.py:1", "proof": "d.py:2", "what": "x"},
        }

        with self.assertRaisesRegex(
            session_store.StoreError, "beat 3 spells slot proof as PROOF and proof"
        ):
            self.store.apply(
                produced["seq"], {"kind": "walk", "cursor": 3},
                session=session, beats=list(beats) + [colliding],
            )

        self.assertEqual([beat["n"] for beat in self.store.snapshot()[1]], [1, 2])

    def test_a_slot_spelled_two_ways_is_refused_on_a_beat_that_already_exists(self):
        stored = self.beat(1)
        stored["slots"] = dict(stored["slots"], WHY="a second why", why="a third")

        with self.assertRaisesRegex(
            session_store.StoreError, "beat 1 spells slot why as WHY and why"
        ):
            self.store.put_beat(stored)

        self.assertEqual(self.beat(1), FLAG)

    def test_a_legacy_session_that_already_spells_one_slot_twice_still_migrates(self):
        """The refusal is on what a walk sends, never on what is already on disk, or an
        old session carrying the collision could never be opened to repair it."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(json.dumps(SESSION), encoding="utf-8")
        (root / "beats" / "01.json").write_text(
            json.dumps(dict(FLAG, slots={"WHAT": "does a thing", "what": "x"})),
            encoding="utf-8",
        )

        store = session_store.SessionStore(root)

        self.assertEqual(sorted(store.snapshot()[1][0]["slots"]), ["WHAT", "what"])
        with self.assertRaisesRegex(session_store.StoreError, "spells slot what"):
            store.put_beat(store.snapshot()[1][0])

    def test_a_future_database_is_refused_without_changing_its_journal_mode(self):
        (self.root / "session.sqlite3").unlink()
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
            db.execute("PRAGMA user_version = 10")

        with self.assertRaisesRegex(session_store.StoreError, "newer than supported"):
            session_store.SessionStore(self.root)

        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_v8_database_upgrades_with_review_intents_table_and_keeps_data(self):
        action = self.store.produce("click-1", 1, "accept", "yes")
        before_snapshot = self.store.snapshot()
        before_reconcile = self.store.reconcile()
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("DROP TABLE review_intents")
            db.execute("PRAGMA user_version = 8")

        upgraded = session_store.SessionStore(self.root)

        self.assertEqual(upgraded.snapshot(), before_snapshot)
        self.assertEqual(upgraded.reconcile(), before_reconcile)
        self.assertEqual(upgraded.head()["seq"], action["seq"])
        with connected(str(self.root / "session.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            columns = {row[1] for row in db.execute("PRAGMA table_info(review_intents)")}
            self.assertIn("review_id", columns)
            self.assertIn("dismissed_at", columns)
            self.assertIn("retired_at", columns)
            self.assertIn("retirement_reconciliation_json", columns)
            for column in ("orphan_reason", "orphaned_at", "review_url_source"):
                self.assertIn(column, columns)
            payload = b'{"comments": []}'
            db.execute(
                "INSERT INTO review_intents "
                "(intent_id, event, payload, payload_sha256, beats_json, report_json, "
                "state, review_id, review_url, created_at, dismissed_at) "
                "VALUES (?, 'COMMENT', ?, ?, '[]', '[]', 'dismissed', 17, ?, ?, ?)",
                ("c" * 64, payload, hashlib.sha256(payload).hexdigest(),
                 "https://example.test/reviews/17", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"),
            )
            db.execute(
                "INSERT INTO review_intents "
                "(intent_id, event, payload, payload_sha256, beats_json, report_json, "
                "state, created_at, retired_at, retirement_reconciliation_json) "
                "VALUES (?, 'COMMENT', ?, ?, '[]', '[]', 'retired', ?, ?, ?)",
                ("d" * 64, payload, hashlib.sha256(payload).hexdigest(),
                 "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z",
                 json.dumps({"candidates_examined": 2, "reconciled_at": "2026-01-02T00:00:00Z"})),
            )
            db.execute(
                "INSERT INTO review_intents "
                "(intent_id, event, payload, payload_sha256, beats_json, report_json, "
                "state, review_id, review_url, review_url_source, orphan_reason, created_at, orphaned_at) "
                "VALUES (?, 'COMMENT', ?, ?, '[]', '[]', 'orphaned', 18, ?, 'review_object', ?, ?, ?)",
                ("e" * 64, payload, hashlib.sha256(payload).hexdigest(),
                 "https://example.test/reviews/18", "cannot land", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"),
            )
        orphaned = upgraded.review_intent("e" * 64)
        self.assertEqual(orphaned["state"], "orphaned")
        self.assertEqual(orphaned["orphan_reason"], "cannot land")
        self.assertEqual(orphaned["orphaned_at"], "2026-01-02T00:00:00Z")
        self.assertEqual(orphaned["review_url_source"], "review_object")
        self.assertIn("review_intents", tables)
        dismissed = upgraded.review_intent("c" * 64)
        self.assertEqual(dismissed["state"], "dismissed")
        self.assertEqual(dismissed["review_id"], 17)
        self.assertEqual(dismissed["dismissed_at"], "2026-01-02T00:00:00Z")
        retired = upgraded.review_intent("d" * 64)
        self.assertEqual(retired["state"], "retired")
        self.assertEqual(retired["retired_at"], "2026-01-02T00:00:00Z")
        self.assertEqual(retired["retirement_reconciliation"], {
            "candidates_examined": 2, "reconciled_at": "2026-01-02T00:00:00Z",
        })

    def test_legacy_actions_without_an_ack_migrate_as_handled(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "decisions.jsonl").write_text(
            json.dumps({"seq": 1, "n": None, "action": "next", "note": ""}) + "\n",
            encoding="utf-8",
        )

        store = session_store.SessionStore(self.root)

        self.assertIsNone(store.head())
        self.assertEqual(store.ack(1), {"handled_seq": 1})

    def test_a_pending_legacy_accept_keeps_its_cause_sequence(self):
        (self.root / "session.sqlite3").unlink()
        accepted = dict(FLAG, state="accepted", call="yes")
        (self.root / "beats" / "01.json").write_text(
            json.dumps(accepted), encoding="utf-8"
        )
        (self.root / "decisions.jsonl").write_text(
            json.dumps({
                "seq": 1,
                "action_id": "legacy-accept",
                "n": 1,
                "action": "accept",
                "note": "yes",
                "delivery_version": 1,
            }) + "\n",
            encoding="utf-8",
        )
        (self.root / "ack.json").write_text(
            json.dumps({"version": 1, "handled_seq": 0}), encoding="utf-8"
        )

        store = session_store.SessionStore(self.root)

        self.assertEqual(
            store.reconcile()["pending_deliveries"],
            [{"beat_n": 1, "cause_seq": 1, "kind": "commit"}],
        )

    def test_a_landed_legacy_accept_needs_no_historical_action_log(self):
        (self.root / "session.sqlite3").unlink()
        accepted = dict(
            FLAG,
            state="accepted",
            landed="a" * 40,
            delivery_kind="commit",
            branch="feature",
        )
        (self.root / "beats" / "01.json").write_text(
            json.dumps(accepted), encoding="utf-8"
        )

        store = session_store.SessionStore(self.root)

        delivered = store.presentation_snapshot()[1][0]["delivery"]
        self.assertEqual(delivered["state"], "landed")
        self.assertEqual(delivered["artifact"], "a" * 40)

    def test_a_pending_legacy_pr_review_is_blocked_for_replacement(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "session.json").write_text(
            json.dumps({
                **SESSION,
                "number": 7,
                "audience": {"mode": "review", "why": "another reviewer owns the PR"},
            }),
            encoding="utf-8",
        )
        accepted = dict(FLAG, state="accepted", call="include it")
        (self.root / "beats" / "01.json").write_text(
            json.dumps(accepted), encoding="utf-8"
        )
        (self.root / "decisions.jsonl").write_text(
            json.dumps({
                "seq": 1,
                "action_id": "legacy-review",
                "n": 1,
                "action": "accept",
                "note": "include it",
                "delivery_version": 1,
            }) + "\n",
            encoding="utf-8",
        )
        (self.root / "ack.json").write_text(
            json.dumps({"version": 1, "handled_seq": 0}), encoding="utf-8"
        )

        pending = session_store.SessionStore(self.root).reconcile()[
            "pending_deliveries"
        ]

        self.assertEqual(pending[0]["kind"], "review")
        self.assertTrue(pending[0]["blocked"])
        self.assertIn("do not perform external delivery", pending[0]["blocked_reason"])

    def test_a_pending_legacy_accept_without_an_action_is_refused(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "beats" / "01.json").write_text(
            json.dumps(dict(FLAG, state="accepted")), encoding="utf-8"
        )

        with self.assertRaisesRegex(session_store.MigrationError, "no accept action"):
            session_store.SessionStore(self.root)

    def test_a_legacy_navigation_does_not_freeze_a_missing_audience(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "session.json").write_text(
            json.dumps({"repo": "acme/widget", "cursor": 1}), encoding="utf-8"
        )
        (self.root / "decisions.jsonl").write_text(
            json.dumps({"seq": 1, "n": None, "action": "next", "note": ""}) + "\n",
            encoding="utf-8",
        )

        store = session_store.SessionStore(self.root)
        updated = store.patch_session({
            "audience": {"mode": "branch", "why": "the author owns the branch"}
        })

        self.assertEqual(updated["audience"]["mode"], "branch")

    def test_cursor_aware_actions_with_no_ack_require_a_supervised_override(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "decisions.jsonl").write_text(
            json.dumps({
                "seq": 1,
                "n": None,
                "action": "next",
                "note": "",
                "delivery_version": 1,
            }) + "\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(session_store.MigrationError, "--handled-seq"):
            session_store.SessionStore(self.root)

        overridden = session_store.SessionStore(self.root, handled_override=1)
        self.assertIsNone(overridden.head())

    def test_corrupt_ack_and_noncontiguous_actions_are_refused(self):
        (self.root / "session.sqlite3").unlink()
        records = (
            {"seq": 1, "n": None, "action": "next", "note": ""},
            {"seq": 3, "n": None, "action": "skip", "note": ""},
        )
        (self.root / "decisions.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8",
        )
        (self.root / "ack.json").write_text("{broken", encoding="utf-8")

        with self.assertRaisesRegex(session_store.MigrationError, "not contiguous"):
            session_store.SessionStore(self.root)

        (self.root / "decisions.jsonl").write_text(
            json.dumps(records[0]) + "\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(session_store.MigrationError, "--handled-seq"):
            session_store.SessionStore(self.root)

    def test_a_malformed_action_line_is_not_silently_discarded(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "decisions.jsonl").write_text(
            '{"seq":1,"action":"next"}\n{"seq":2', encoding="utf-8"
        )

        with self.assertRaisesRegex(session_store.MigrationError, "line 2 is malformed"):
            session_store.SessionStore(self.root)

    def test_delivery_versions_require_integers_and_utf8(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "decisions.jsonl").write_text(
            json.dumps({
                "seq": 1, "n": None, "action": "next", "note": "",
                "delivery_version": 1.0,
            }) + "\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(session_store.MigrationError, "unsupported"):
            session_store.SessionStore(self.root)

        (self.root / "decisions.jsonl").write_bytes(b"\xff")
        with self.assertRaisesRegex(session_store.MigrationError, "valid UTF-8"):
            session_store.SessionStore(self.root)

    def test_a_failed_import_never_publishes_the_temporary_database(self):
        (self.root / "session.sqlite3").unlink()
        (self.root / "session.json").write_text("{broken", encoding="utf-8")

        with self.assertRaises(json.JSONDecodeError):
            session_store.SessionStore(self.root)

        self.assertFalse((self.root / "session.sqlite3").exists())

    def test_a_failed_publish_fsync_is_retried_on_the_next_open(self):
        (self.root / "session.sqlite3").unlink()
        with mock.patch.object(
            session_store, "_fsync_directory", side_effect=OSError("disk")
        ):
            with self.assertRaises(OSError):
                session_store.SessionStore(self.root)

        self.assertTrue((self.root / "session.sqlite3").exists())
        with mock.patch.object(
            session_store,
            "_fsync_directory",
            wraps=session_store._fsync_directory,
        ) as synced:
            session_store.SessionStore(self.root)
        synced.assert_called_with(self.root)

    def test_a_handled_override_cannot_silently_change_an_existing_database(self):
        with self.assertRaisesRegex(session_store.StoreError, "only valid"):
            session_store.SessionStore(self.root, handled_override=0)


class ProducingAndApplying(StoreCase):
    def test_a_deterministic_action_mutates_the_beat_and_records_one_applied_action(self):
        action = self.store.produce("click-1", 1, "accept", "yes")

        self.assertEqual((action["seq"], action["state"]), (1, "applied"))
        self.assertEqual(self.beat(1)["state"], "accepted")
        self.assertEqual(self.beat(1)["call"], "yes")
        self.assertEqual(self.store.reconcile()["pending_deliveries"][0]["beat_n"], 1)

    def test_action_id_deduplicates_an_http_retry(self):
        first = self.store.produce("click-1", 1, "accept", "yes")
        again = self.store.produce("click-1", 1, "accept", "yes")

        self.assertEqual(again, first)
        self.assertEqual(self.store.head()["seq"], 1)
        with self.assertRaises(session_store.Conflict):
            self.store.produce("click-1", 1, "drop", "no")

    def test_a_fault_between_beat_and_action_rolls_the_whole_transaction_back(self):
        before = self.beat(1)
        with mock.patch.object(self.store, "_insert_action", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store.produce("click-1", 1, "accept", "yes")

        self.assertEqual(self.beat(1), before)
        self.assertIsNone(self.store.head())

    def test_navigation_apply_is_absolute_and_idempotent(self):
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], cursor=2, current_beat=2)
        result = {"kind": "walk", "cursor": 2, "current_beat": 2, "tier": "core"}

        applied = self.store.apply(action["seq"], result, session=session, beats=(CLEAN,))
        revision = self.store.reconcile()["render_revision"]
        replay = self.store.apply(action["seq"], result, session=session, beats=(CLEAN,))

        self.assertEqual(applied, replay)
        self.assertEqual(self.store.snapshot()[0]["current_beat"], 2)
        self.assertEqual(self.store.reconcile()["render_revision"], revision)
        with self.assertRaises(session_store.Conflict):
            self.store.apply(action["seq"], dict(result, current_beat=3), session=session)

        with self.assertRaisesRegex(session_store.Conflict, "different application"):
            self.store.apply(
                action["seq"], result, session=dict(session, title="different")
            )

    def test_navigation_result_owns_walk_position_and_put_beat_advances_it(self):
        for n in (3, 4, 5):
            self.store.put_beat(dict(CLEAN, n=n, where=f"b{n}.py:1"))
        self.assertEqual(self.store.snapshot()[0]["current_beat"], 5)

        back = self.store.produce("back-1", None, "back", "")
        stale_session = dict(self.store.snapshot()[0], current_beat=5, skipped_tiers=["core"])
        before = self.store.delivery_state()["render_revision"]
        result = {"kind": "walk", "current_beat": 2, "skipped_tiers": []}

        applied = self.store.apply(back["seq"], result, session=stale_session)
        after = self.store.delivery_state()["render_revision"]
        self.assertGreater(after, before)
        self.assertEqual(self.store.snapshot()[0]["current_beat"], 2)
        self.assertEqual(self.store.snapshot()[0]["skipped_tiers"], [])
        self.assertEqual(self.store.presentation_snapshot()[0]["current_beat"], 2)

        replay = self.store.apply(back["seq"], result, session=stale_session)
        self.assertEqual(replay, applied)
        self.assertEqual(self.store.delivery_state()["render_revision"], after)
        self.store.ack(back["seq"])

        self.store.put_beat(dict(CLEAN, n=6, where="b6.py:1"))
        self.assertEqual(self.store.snapshot()[0]["current_beat"], 6)

    def test_a_navigation_receipt_from_before_the_store_owned_position_still_replays(self):
        """A receipt stored before the store wrote the position into the session can carry a
        session that lacks a key its result names; an identical retry must still match."""
        action = self.store.produce("nav-old", None, "back", "")
        session = dict(self.store.snapshot()[0], current_beat=2)
        session.pop("skipped_tiers", None)
        result = {"kind": "walk", "current_beat": 2, "skipped_tiers": []}
        self.store.apply(action["seq"], result, session=session)
        db = sqlite3.connect(str(self.store.path))
        try:
            with db:
                receipt = json.loads(db.execute(
                    "SELECT result_json FROM actions WHERE seq = ?", (action["seq"],)
                ).fetchone()[0])
                receipt["session"].pop("skipped_tiers", None)
                db.execute(
                    "UPDATE actions SET result_json = ? WHERE seq = ?",
                    (json.dumps(receipt), action["seq"]),
                )
        finally:
            db.close()
        before = self.store.delivery_state()["render_revision"]

        self.store.apply(action["seq"], result, session=session)
        self.store.ack(action["seq"])
        self.store.apply(action["seq"], result, session=session)

        self.assertEqual(self.store.delivery_state()["render_revision"], before)
        with self.assertRaisesRegex(session_store.Conflict, "different application"):
            self.store.apply(action["seq"], dict(result, current_beat=3), session=session)

    def test_navigation_apply_refuses_a_session_that_drops_a_stored_key(self):
        """An apply replaced the body wholesale, so a document built from memory rather
        than get-session silently erased the plan and the coverage that reads it."""
        self.store.patch_session({"plan": [{"n": 1, "tier": "core"}], "orient_call": "confirm"})
        action = self.store.produce("nav-1", None, "next", "")
        stored = self.store.snapshot()[0]
        result = {"kind": "walk", "current_beat": 2}
        partial = {k: v for k, v in stored.items() if k not in ("plan", "orient_call")}

        with self.assertRaisesRegex(
            session_store.Conflict, "omits orient_call, plan; send the complete"
        ):
            self.store.apply(action["seq"], result, session=dict(partial, cursor=2))

        self.assertEqual(self.store.snapshot()[0], stored)
        self.assertEqual(self.store.head()["state"], "produced")
        applied = self.store.apply(action["seq"], result, session=dict(stored, cursor=2))
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(self.store.snapshot()[0]["plan"], [{"n": 1, "tier": "core"}])

    def test_a_navigation_fault_rolls_back_the_absolute_state_and_receipt(self):
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], cursor=2, current_beat=2)

        with mock.patch.object(self.store, "_bump_render", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store.apply(
                    action["seq"], {"kind": "walk", "cursor": 2}, session=session
                )

        self.assertNotIn("current_beat", self.store.snapshot()[0])
        self.assertEqual(self.store.head()["state"], "produced")

    def test_a_beat_action_cannot_overtake_unapplied_navigation(self):
        navigation = self.store.produce("nav-1", None, "next", "")

        with self.assertRaisesRegex(session_store.Conflict, "must be applied"):
            self.store.produce("click-1", 1, "accept", "yes")

        self.assertEqual(self.beat(1)["state"], "flag")
        self.assertEqual(self.store.delivery_state()["seq"], navigation["seq"])

    def test_process_death_inside_navigation_rolls_back_on_restart(self):
        action = self.store.produce("nav-1", None, "next", "")
        code = "\n".join((
            "import importlib.util, os",
            f"spec = importlib.util.spec_from_file_location('store', {str(SCRIPTS / 'session_store.py')!r})",
            "module = importlib.util.module_from_spec(spec)",
            "spec.loader.exec_module(module)",
            f"store = module.SessionStore({str(self.root)!r})",
            "session = dict(store.snapshot()[0], cursor=2, current_beat=2)",
            "store._bump_render = lambda db: os._exit(91)",
            f"store.apply({action['seq']}, {{'kind':'walk','cursor':2}}, session=session)",
        ))

        died = subprocess.run([sys.executable, "-c", code])

        self.assertEqual(died.returncode, 91)
        resumed = session_store.SessionStore(self.root)
        self.assertNotIn("current_beat", resumed.snapshot()[0])
        self.assertEqual(resumed.head()["state"], "produced")

    def test_ack_requires_the_applied_head_and_preserves_order(self):
        first = self.store.produce("nav-1", None, "next", "")
        second = self.store.produce("nav-2", None, "skip", "")

        with self.assertRaises(session_store.Conflict):
            self.store.ack(first["seq"])
        with self.assertRaises(session_store.Conflict):
            self.store.apply(second["seq"], {"kind": "walk", "cursor": 3})

        session = dict(self.store.snapshot()[0], cursor=2, current_beat=2)
        self.store.apply(first["seq"], {"kind": "walk", "cursor": 2}, session=session)
        self.assertEqual(self.store.ack(first["seq"]), {"handled_seq": 1})
        self.assertEqual(self.store.head()["seq"], 2)

    def test_a_legacy_accept_can_be_refined_into_a_decision(self):
        self.assertNotIn("resolution_kind", self.beat(1))
        accepted = self.store.produce("click-1", 1, "accept", "yes")
        decided = self.store.produce("decision-1", 1, "decide", "stays as is")

        self.assertEqual(self.beat(1)["state"], "decided")
        self.assertNotIn("resolution_kind", self.beat(1))
        self.assertEqual(self.store.ack(accepted["seq"]), {"handled_seq": 1})
        self.assertEqual(self.store.ack(decided["seq"]), {"handled_seq": 2})

    def test_new_flags_default_to_delivery_and_reject_decide(self):
        stored = self.store.put_beat(dict(FLAG, n=3))

        self.assertEqual(stored["resolution_kind"], "delivery")
        with self.assertRaisesRegex(session_store.Conflict, "resolution_kind 'delivery'"):
            self.store.produce("decision-1", 3, "decide", "leave it")

        accepted = self.store.produce("click-1", 3, "accept", "implement it")
        self.assertEqual(accepted["result"]["state"], "accepted")

    def test_clean_beats_do_not_carry_unused_resolution_metadata(self):
        stored = self.store.put_beat(dict(CLEAN, n=3))

        self.assertNotIn("resolution_kind", stored)

    def test_explicit_decision_beats_reject_accept_and_require_words(self):
        self.store.put_beat(dict(FLAG, n=3, resolution_kind="decision"))

        with self.assertRaisesRegex(session_store.Conflict, "resolution_kind 'decision'"):
            self.store.produce("click-1", 3, "accept", "yes")
        with self.assertRaisesRegex(session_store.StoreError, "non-empty note"):
            self.store.produce("decision-1", 3, "decide", "")

        decided = self.store.produce("decision-2", 3, "decide", "leave it")
        self.assertEqual(decided["result"]["state"], "decided")
        self.assertEqual(decided["result"]["delivery"], "none")

    def test_invalid_resolution_kinds_are_rejected(self):
        for resolution_kind in (None, "patch", 1):
            with self.subTest(resolution_kind=resolution_kind):
                with self.assertRaisesRegex(session_store.StoreError, "resolution_kind"):
                    self.store.put_beat(
                        dict(FLAG, n=3, resolution_kind=resolution_kind)
                    )

    def test_navigation_defaults_a_new_beat_to_delivery_idempotently(self):
        new = dict(FLAG, n=3)
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], current_beat=3)
        result = {"kind": "walk", "current_beat": 3}

        applied = self.store.apply(
            action["seq"], result, session=session, beats=(new,)
        )
        replay = self.store.apply(
            action["seq"], result, session=session, beats=(new,)
        )

        self.assertEqual(replay, applied)
        self.assertEqual(self.beat(3)["resolution_kind"], "delivery")

    def test_put_beat_preserves_store_owned_reviewer_fields(self):
        stale = self.beat(1)
        self.store.produce("click-1", 1, "accept", "reviewer words")
        stale["slots"]["proof"] = "`python -m unittest`"

        updated = self.store.put_beat(stale)

        self.assertEqual(updated["state"], "accepted")
        self.assertEqual(updated["call"], "reviewer words")
        self.assertEqual(updated["slots"]["proof"], "`python -m unittest`")

    def test_put_beat_cannot_change_a_resolved_resolution_kind(self):
        stored = self.store.put_beat(
            dict(FLAG, n=3, resolution_kind="delivery")
        )
        self.store.produce("click-1", 3, "accept", "implement it")
        stored["resolution_kind"] = "decision"

        updated = self.store.put_beat(stored)

        self.assertEqual(updated["resolution_kind"], "delivery")

    def test_put_beat_preserves_an_omitted_open_resolution_kind(self):
        self.store.put_beat(dict(FLAG, n=3, resolution_kind="delivery"))
        stale = dict(FLAG, n=3, claim="clearer claim")

        updated = self.store.put_beat(stale)

        self.assertEqual(updated["resolution_kind"], "delivery")
        with self.assertRaisesRegex(session_store.Conflict, "resolution_kind 'delivery'"):
            self.store.produce("decision-1", 3, "decide", "leave it")

    def test_put_beat_can_explicitly_change_an_open_resolution_kind(self):
        stored = self.store.put_beat(dict(FLAG, n=3))
        stored["resolution_kind"] = "decision"

        updated = self.store.put_beat(stored)

        self.assertEqual(updated["resolution_kind"], "decision")
        with self.assertRaisesRegex(session_store.Conflict, "resolution_kind 'decision'"):
            self.store.produce("click-1", 3, "accept", "implement it")

    def test_an_older_empty_decide_still_deduplicates_by_action_id(self):
        self.store.produce("decision-1", 1, "decide", "stays as is")
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE actions SET note = '' WHERE action_id = 'decision-1'"
            )

        replay = self.store.produce("decision-1", 1, "decide", "")

        self.assertEqual(replay["action_id"], "decision-1")
        self.assertEqual(replay["note"], "")

    def test_new_beats_must_open_unresolved(self):
        accepted = dict(FLAG, n=3, state="accepted")
        with self.assertRaisesRegex(session_store.StoreError, "new beat state"):
            self.store.put_beat(accepted)

        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], current_beat=3)
        with self.assertRaisesRegex(session_store.StoreError, "new beat state"):
            self.store.apply(
                action["seq"],
                {"kind": "walk", "current_beat": 3},
                session=session,
                beats=(accepted,),
            )
        self.assertEqual(self.store.head()["state"], "produced")

    def test_new_beats_cannot_preload_store_owned_delivery_fields(self):
        prelanded = dict(
            FLAG,
            n=3,
            landed="abc1234",
            branch="jacek/fix",
            delivery_kind="commit",
            delivery={"state": "landed"},
        )

        with self.assertRaisesRegex(session_store.StoreError, "store-owned"):
            self.store.put_beat(prelanded)

    def test_navigation_cannot_replace_a_beat_changed_after_it_was_queued(self):
        stale = self.beat(1)
        action = self.store.produce("nav-1", None, "next", "")
        self.store.put_beat(dict(stale, claim="newer claim"))
        session = dict(self.store.snapshot()[0], current_beat=2)

        with self.assertRaisesRegex(session_store.Conflict, "cannot replace existing"):
            self.store.apply(
                action["seq"], {"kind": "walk", "current_beat": 2},
                session=session, beats=(stale,),
            )

        self.assertEqual(self.beat(1)["claim"], "newer claim")
        self.assertEqual(self.store.head()["state"], "produced")

    def test_invalid_audience_never_bypasses_branch_delivery(self):
        for audience in ({"mode": None}, {"mode": "typo"}, "review"):
            with self.subTest(audience=audience):
                with self.assertRaises(session_store.StoreError):
                    self.store.put_session(
                        dict(self.store.snapshot()[0], audience=audience)
                    )

    def test_audience_cannot_change_after_an_accept(self):
        action = self.store.produce("click-1", 1, "accept", "yes")

        with self.assertRaisesRegex(session_store.StoreError, "frozen PR target"):
            self.store.patch_session({"audience": {"mode": "review", "why": "changed"}})

        self.assertEqual(self.store.snapshot()[0]["audience"]["mode"], "branch")
        with self.assertRaisesRegex(session_store.Conflict, "has not landed"):
            self.store.ack(action["seq"])

    def test_separate_connections_deduplicate_and_observe_the_same_action(self):
        stores = (self.store, session_store.SessionStore(self.root))
        ready = threading.Barrier(2)
        results = []

        def submit(store):
            ready.wait()
            results.append(store.produce("nav-1", None, "next", ""))

        threads = [threading.Thread(target=submit, args=(store,)) for store in stores]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual([result["seq"] for result in results], [1, 1])
        self.assertEqual(stores[1].delivery_state()["seq"], 1)

    def test_separate_connections_resolve_one_flag_only_once(self):
        stores = (self.store, session_store.SessionStore(self.root))
        ready = threading.Barrier(2)
        results = []

        def resolve(store, action):
            ready.wait()
            try:
                results.append(store.produce(
                    action, 1, action, "words", reason="wrong" if action == "drop" else None
                ))
            except session_store.Conflict as error:
                results.append(error)

        threads = [
            threading.Thread(target=resolve, args=(store, action))
            for store, action in zip(stores, ("accept", "drop"))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        committed = [result for result in results if isinstance(result, dict)]
        self.assertEqual(len(committed), 1)
        self.assertEqual(self.beat(1)["state"], committed[0]["result"]["state"])
        self.assertEqual(self.store.delivery_state()["seq"], 1)

    def test_reconcile_records_only_an_absolute_result_already_on_disk(self):
        action = self.store.produce("nav-1", None, "back", "")
        current_session, current_beats = self.store.snapshot()
        result = {"kind": "walk", "cursor": current_session["cursor"], "current_beat": 1}

        receipt = self.store.reconcile_action(
            action["seq"], result, session=current_session, beats=current_beats,
            evidence="session files already show beat 1",
        )

        self.assertEqual(receipt["state"], "applied")
        with self.assertRaises(session_store.Conflict):
            self.store.reconcile_action(
                action["seq"],
                dict(result, current_beat=2),
                evidence="the stored state was inspected",
            )


class TheBeatBudget(StoreCase):
    """Rule 2 as a number the store enforces. It binds a beat being written now and
    never one already on disk, so tightening it cannot unship a stored session."""

    def wordy(self, words, **kw):
        beat = {
            "n": 3, "tier": "core", "state": "clean", "proof_kind": "ran", "claim": "sound",
            "where": "c.py:1",
            "slots": {"what": " ".join(["word"] * words), "proof": "c.py:1"},
        }
        beat.update(kw)
        return beat

    def test_a_slot_over_budget_is_refused_with_the_fix_named(self):
        with self.assertRaisesRegex(
            session_store.StoreError, r"what is 26 words, over 25; split the beat or cut it"
        ):
            self.store.put_beat(self.wordy(26))
        self.store.put_beat(self.wordy(25))
        self.assertEqual(self.beat(3)["state"], "clean")

    def test_a_clean_beat_may_fill_three_slots_and_no_more(self):
        four = self.wordy(5, slots={"what": "w", "why": "y", "proof": "c.py:1", "prior": "p"})
        with self.assertRaisesRegex(session_store.StoreError, r"fills 4 slots, over 3"):
            self.store.put_beat(four)
        # a flag earns the extra lines, because it has a risk and a fix to carry
        flag = dict(four, state="flag",
                    slots={"what": "w", "why": "y", "proof": "c.py:1",
                           "risk": "r", "fix": "f"})
        self.store.put_beat(flag)
        self.assertEqual(self.beat(3)["state"], "flag")

    def test_quoted_lines_stay_under_the_stated_cap(self):
        with self.assertRaisesRegex(session_store.StoreError, r"11 quoted lines, over 10"):
            self.store.put_beat(self.wordy(5, diff=["+ line"] * 11))
        self.store.put_beat(self.wordy(5, diff=["+ line"] * 10))

    def test_a_claim_that_runs_on_is_refused(self):
        with self.assertRaisesRegex(session_store.StoreError, r"claim is 21 words, over 20"):
            self.store.put_beat(self.wordy(5, claim=" ".join(["word"] * 21)))

    def test_clean_is_reserved_for_a_proof_that_ran(self):
        # 15 of 22 real proofs were "read file:lines and saw"; none opened UNVERIFIED
        with self.assertRaisesRegex(
            session_store.StoreError,
            r"clean on a read proof; write it unverified, or name the command you ran",
        ):
            self.store.put_beat(self.wordy(5, proof_kind="read"))
        with self.assertRaisesRegex(session_store.StoreError, r"clean on a inferred proof"):
            self.store.put_beat(self.wordy(5, proof_kind="inferred"))
        self.store.put_beat(self.wordy(5, state="unverified", proof_kind="read"))
        self.assertEqual(self.beat(3)["state"], "unverified")
        self.assertEqual(self.beat(3)["proof_kind"], "read")

    def test_a_new_beat_says_what_its_proof_is(self):
        nameless = self.wordy(5)
        del nameless["proof_kind"]
        with self.assertRaisesRegex(
            session_store.StoreError, r"proof_kind must be one of ran, read, inferred"
        ):
            self.store.put_beat(nameless)
        with self.assertRaisesRegex(session_store.StoreError, r"proof_kind must be one of"):
            self.store.put_beat(self.wordy(5, proof_kind="checked"))
        flag = self.wordy(5, state="flag", proof_kind="inferred",
                          slots={"what": "w", "proof": "inferred", "risk": "r", "fix": "f"})
        self.store.put_beat(flag)
        self.assertEqual(self.beat(3)["proof_kind"], "inferred")

    def test_a_risk_belongs_to_a_flag(self):
        risky = {"what": "w", "proof": "c.py:1", "risk": "r"}
        with self.assertRaisesRegex(
            session_store.StoreError,
            r"clean carries a risk; raise a flag with its decision, or drop the slot",
        ):
            self.store.put_beat(self.wordy(5, slots=risky))
        with self.assertRaisesRegex(session_store.StoreError, r"unverified carries a risk"):
            self.store.put_beat(self.wordy(5, state="unverified", proof_kind="read", slots=risky))
        self.store.put_beat(self.wordy(5, state="flag", proof_kind="read",
                                       slots=dict(risky, fix="f")))
        self.assertEqual(self.beat(3)["state"], "flag")

    def test_rewriting_a_beat_answers_to_the_same_rule(self):
        # the review of #100 rewrote a clean/ran beat as read with a risk and the store
        # took it, because only the first write of a beat number was judged
        self.store.put_beat(self.wordy(5))
        with self.assertRaisesRegex(session_store.StoreError, r"clean on a read proof"):
            self.store.put_beat(self.wordy(5, proof_kind="read"))
        with self.assertRaisesRegex(session_store.StoreError, r"clean carries a risk"):
            self.store.put_beat(self.wordy(5, slots={"what": "w", "proof": "c.py:1", "risk": "r"}))
        nameless = self.wordy(5)
        del nameless["proof_kind"]
        with self.assertRaisesRegex(session_store.StoreError, r"proof_kind must be one of"):
            self.store.put_beat(nameless)
        self.store.put_beat(self.wordy(6))
        self.assertEqual(self.beat(3)["slots"]["what"], " ".join(["word"] * 6))
        self.assertEqual(self.beat(3)["proof_kind"], "ran")

    def test_a_beat_stored_before_proof_kinds_keeps_its_verdict(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        (root / "session.json").write_text(json.dumps(SESSION), encoding="utf-8")
        before = {
            "n": 1, "tier": "core", "state": "clean", "claim": "sound", "where": "c.py:1",
            "slots": {"what": "w", "proof": "c.py:1", "risk": "already happened"},
        }
        (root / "beats" / "01.json").write_text(json.dumps(before), encoding="utf-8")
        store = session_store.SessionStore(root)
        stored = store.snapshot()[1][0]
        self.assertEqual(stored["state"], "clean")
        self.assertNotIn("proof_kind", stored)
        self.assertEqual(session_store.validate_beat(stored), [])
        # a rewrite that does not adopt the field is still the legacy beat
        rewritten = store.put_beat(dict(before, claim="still sound"))
        self.assertEqual(rewritten["claim"], "still sound")
        self.assertEqual(rewritten["slots"]["risk"], "already happened")
        # adopting the field brings the rule with it
        with self.assertRaisesRegex(session_store.StoreError, r"clean on a read proof"):
            store.put_beat(dict(before, proof_kind="read"))
        self.assertEqual(
            session_store.validate_beat(dict(stored, proof_kind="checked")),
            ["beat 1: proof_kind 'checked' is not one of ran, read, inferred, attested"],
        )

    def test_a_refusal_inside_apply_leaves_the_action_replayable(self):
        # the hazard: apply carries new beats, so a refusal there could strand the
        # reviewer's click at seq > handled_seq with nothing written
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], cursor=3, current_beat=3)
        result = {"kind": "walk", "cursor": 3, "current_beat": 3}

        with self.assertRaises(session_store.StoreError):
            self.store.apply(action["seq"], result, session=session,
                             beats=(self.wordy(40),))
        self.assertEqual(self.store.head()["state"], "produced")
        self.assertNotIn(3, [b["n"] for b in self.store.snapshot()[1]])

        applied = self.store.apply(action["seq"], result, session=session,
                                   beats=(self.wordy(20),))
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(self.beat(3)["state"], "clean")

    def test_a_beat_already_on_disk_keeps_its_meaning(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "beats").mkdir()
        over = self.wordy(60, n=1)
        (root / "session.json").write_text(json.dumps(SESSION), encoding="utf-8")
        (root / "beats" / "01.json").write_text(json.dumps(over), encoding="utf-8")

        stored = next(b for b in session_store.SessionStore(root).snapshot()[1])

        self.assertTrue(session_store.beat_budget_problems(stored))
        self.assertEqual(session_store.validate_beat(stored, "report"), [])


class RecoveringAndDelivering(StoreCase):
    def test_supervised_abandon_only_moves_the_exact_head(self):
        first = self.store.produce("nav-1", None, "next", "")
        second = self.store.produce("nav-2", None, "skip", "")

        with self.assertRaises(session_store.Conflict):
            self.store.abandon_head(second["seq"], "jacek", "wrong action")
        abandoned = self.store.abandon_head(first["seq"], "jacek", "legacy move is ambiguous")

        self.assertEqual(abandoned["state"], "abandoned")
        self.assertEqual(self.store.head()["seq"], second["seq"])
        self.assertEqual(self.store.reconcile()["handled_seq"], first["seq"])

    def test_an_applied_action_cannot_be_abandoned(self):
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], current_beat=2)
        self.store.apply(
            action["seq"], {"kind": "walk", "current_beat": 2}, session=session
        )

        with self.assertRaisesRegex(session_store.Conflict, "cannot be abandoned"):
            self.store.abandon_head(action["seq"], "jacek", "changed my mind")

    def test_fail_is_durable_and_land_can_complete_the_same_accept(self):
        action = self.store.produce("click-1", 1, "accept", "yes")
        failed = self.store.fail(action["seq"], "tests failed", "fix the fixture")

        self.assertEqual(failed["state"], "failed")
        self.assertEqual(self.store.fail(action["seq"], "tests failed", "fix the fixture"), failed)
        self.assertEqual(failed["owed"], "fix the fixture")
        self.assertEqual(self.beat(1)["slots"]["fix"], "pin it")
        self.assertEqual(self.store.head()["seq"], action["seq"])
        with self.assertRaisesRegex(session_store.Conflict, "has not landed"):
            self.store.ack(action["seq"])

        landed = self.store.land(
            action["seq"], 1, "abc1234", "commit", branch="jacek/fix",
            land_entry={"state": "landed", "what": "pin it", "where": "abc1234"},
        )
        self.assertEqual(landed["state"], "landed")
        replay = self.store.land(
            action["seq"], 1, "abc1234", "commit", branch="jacek/fix"
        )
        self.assertEqual(replay["artifact"], "abc1234")
        self.assertEqual(self.beat(1)["landed"], "abc1234")
        self.assertEqual(len(self.store.snapshot()[0]["lands"]), 1)
        with self.assertRaisesRegex(session_store.Conflict, "already landed"):
            self.store.land(
                action["seq"],
                1,
                "abc1234",
                "commit",
                branch="jacek/fix",
                land_entry={"state": "landed", "what": "different", "where": "abc1234"},
            )

    def test_a_later_failure_replaces_the_nonterminal_failure(self):
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.fail(action["seq"], "lint failed", "fix lint")

        latest = self.store.fail(action["seq"], "tests failed", "fix tests")

        self.assertEqual(latest["error"], "tests failed")
        self.assertEqual(latest["owed"], "fix tests")
        self.assertEqual(self.beat(1)["slots"]["fix"], "pin it")
        self.assertEqual(
            self.store.reconcile()["failed_deliveries"][0]["error"],
            "tests failed",
        )

    def test_delivery_kind_matches_the_frozen_audience(self):
        action = self.store.produce("click-1", 1, "accept", "yes")

        with self.assertRaisesRegex(session_store.Conflict, "does not match"):
            self.store.land(action["seq"], 1, "review-url", "review")
        with self.assertRaisesRegex(session_store.StoreError, "requires a branch"):
            self.store.land(action["seq"], 1, "abc1234", "commit")

        self.store.land(
            action["seq"], 1, "abc1234", "commit", branch="jacek/fix"
        )
        with self.assertRaisesRegex(session_store.Conflict, "already landed"):
            self.store.produce("decision-1", 1, "decide", "undo it")

    def test_delivery_cannot_overtake_the_action_head(self):
        third = dict(FLAG, n=3, claim="another flag")
        self.store.put_beat(third)
        first = self.store.produce("click-1", 1, "accept", "yes")
        second = self.store.produce("click-2", 3, "accept", "yes")

        with self.assertRaisesRegex(session_store.Conflict, "at the head"):
            self.store.land(
                second["seq"], 3, "def5678", "commit", branch="jacek/second"
            )
        self.store.fail(first["seq"], "tests failed", "fix tests")

    def test_a_land_fault_rolls_back_both_the_beat_and_session_entry(self):
        action = self.store.produce("click-1", 1, "accept", "yes")

        with mock.patch.object(self.store, "_save_session", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store.land(
                    action["seq"], 1, "abc1234", "commit", branch="jacek/fix"
                )

        session, beats = self.store.snapshot()
        self.assertEqual(session["lands"], [])
        self.assertNotIn("landed", next(beat for beat in beats if beat["n"] == 1))
        self.assertEqual(self.store.reconcile()["pending_deliveries"][0]["beat_n"], 1)

    def test_a_session_patch_cannot_erase_or_forge_a_landed_entry(self):
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.land(
            action["seq"], 1, "abc1234", "commit", branch="jacek/fix"
        )

        self.store.patch_session({"title": "new title"})
        with self.assertRaisesRegex(session_store.Conflict, "through land"):
            self.store.patch_session({
                "lands": [{"state": "landed", "what": "fake", "where": "bad"}]
            })
        with self.assertRaisesRegex(session_store.Conflict, "before actions"):
            self.store.put_session(dict(self.store.snapshot()[0], title="replacement"))

        session = self.store.snapshot()[0]
        self.assertEqual(session["title"], "new title")
        self.assertEqual(session["lands"][0]["where"], "abc1234")

    def test_a_stale_beat_write_cannot_replace_the_approved_fix(self):
        stale = self.beat(1)
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.fail(action["seq"], "tests failed", "fix the fixture")
        stale["claim"] = "clearer claim"
        stale["slots"]["fix"] = "different implementation intent"

        updated = self.store.put_beat(stale)

        self.assertEqual(updated["claim"], "clearer claim")
        self.assertEqual(updated["slots"]["fix"], "pin it")
        presented = self.store.presentation_snapshot()[1][0]
        self.assertEqual(presented["delivery"]["owed"], "fix the fixture")

    def test_a_fix_cannot_be_written_under_a_second_spelling(self):
        """The fix on an accepted beat is the store's to set, and the second spelling is
        the one shape the canonical form has to leave alone."""
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.land(action["seq"], 1, "abc1234", "commit", branch="jacek/fix")
        self.store.ack(action["seq"])
        stale = self.beat(1)
        stale["slots"] = dict(stale["slots"], FIX="injected", fix="injected")

        with self.assertRaisesRegex(
            session_store.StoreError, "spells slot fix as FIX and fix"
        ):
            self.store.put_beat(stale)

        self.assertEqual(self.beat(1)["slots"]["fix"], "pin it")
        self.assertNotIn("FIX", self.beat(1)["slots"])

    def test_presentation_snapshot_projects_delivery_without_persisting_it(self):
        raw_session, raw_beats = self.store.snapshot()
        presented_session, presented_beats = self.store.presentation_snapshot()

        self.assertEqual(presented_session, {**raw_session, "review_intents": []})
        self.assertNotIn("review_intents", raw_session)
        self.assertNotIn("delivery", raw_beats[0])
        self.assertEqual(presented_beats[0]["delivery"], {"state": "none"})

        action = self.store.produce("click-1", 1, "accept", "yes")
        pending = self.store.presentation_snapshot()[1][0]["delivery"]
        self.assertEqual(
            pending,
            {"state": "pending", "cause_seq": action["seq"], "kind": "commit"},
        )

        self.store.fail(action["seq"], "tests failed", "fix the fixture")
        failed = self.store.presentation_snapshot()[1][0]["delivery"]
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"], "tests failed")
        self.assertEqual(failed["owed"], "fix the fixture")
        self.assertNotIn("delivery", self.beat(1))

    def test_export_regenerates_the_legacy_projection(self):
        first = self.store.produce("click-1", 1, "accept", "yes")
        self.store.land(
            first["seq"], 1, "abc1234", "commit", branch="jacek/fix"
        )
        self.store.ack(first["seq"])
        self.store.export_json()

        session = json.loads((self.root / "session.json").read_text(encoding="utf-8"))
        beat = json.loads((self.root / "beats" / "01.json").read_text(encoding="utf-8"))
        decisions = [
            json.loads(line)
            for line in (self.root / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        ack = json.loads((self.root / "ack.json").read_text(encoding="utf-8"))

        self.assertEqual(session["schema_version"], 1)
        self.assertEqual(beat["state"], "accepted")
        self.assertEqual(decisions[0]["action"], "accept")
        self.assertEqual(decisions[0]["action_id"], "click-1")
        self.assertEqual(ack, {"version": 1, "handled_seq": 1})

    def test_an_export_failure_never_rolls_back_authoritative_state(self):
        action = self.store.produce("click-1", 1, "accept", "yes")
        self.store.land(
            action["seq"], 1, "abc1234", "commit", branch="jacek/fix"
        )

        with mock.patch.object(session_store, "_atomic_write", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store.export_json()

        resumed = session_store.SessionStore(self.root)
        beat = next(beat for beat in resumed.snapshot()[1] if beat["n"] == 1)
        self.assertEqual(beat["landed"], "abc1234")
        resumed.export_json()
        self.assertEqual(
            json.loads((self.root / "beats" / "01.json").read_text(encoding="utf-8"))["landed"],
            "abc1234",
        )

    def test_an_older_export_cannot_overwrite_a_newer_one(self):
        self.store.put_session(dict(self.store.snapshot()[0], title="old"))
        entered, release = threading.Event(), threading.Event()
        original = session_store._atomic_write
        blocked = []

        def delayed(path, payload):
            if threading.current_thread().name == "old-export" and not blocked:
                blocked.append(True)
                entered.set()
                release.wait(5)
            return original(path, payload)

        old = threading.Thread(target=self.store.export_json, name="old-export")

        def update_and_export():
            newer = session_store.SessionStore(self.root)
            newer.put_session(dict(newer.snapshot()[0], title="new"))
            newer.export_json()

        new = threading.Thread(target=update_and_export, name="new-export")
        with mock.patch.object(session_store, "_atomic_write", delayed):
            old.start()
            self.assertTrue(entered.wait(5))
            new.start()
            time.sleep(0.05)
            self.assertTrue(new.is_alive())
            release.set()
            old.join(5)
            new.join(5)

        exported = json.loads(
            (self.root / "session.json").read_text(encoding="utf-8")
        )
        self.assertEqual(exported["title"], "new")


class Dropping(StoreCase):
    """A drop says which kind of miss it was, in the reviewer's words and in a fixed set,
    so a later session can count what the walk got wrong."""

    def test_a_drop_without_words_is_refused(self):
        with self.assertRaisesRegex(session_store.StoreError, "drop requires a non-empty note"):
            self.store.produce("click-1", 1, "drop", "", reason="wrong")
        self.assertEqual(self.beat(1)["state"], "flag")
        self.assertIsNone(self.store.head())

    def test_a_drop_without_a_reason_names_the_four(self):
        with self.assertRaisesRegex(
            session_store.StoreError, "wrong, intentional, not-worth-it, pre-existing"
        ):
            self.store.produce("click-1", 1, "drop", "no")
        with self.assertRaisesRegex(session_store.StoreError, "one of"):
            self.store.produce("click-1", 1, "drop", "no", reason="meh")
        self.assertEqual(self.beat(1)["state"], "flag")

    def test_a_drop_records_its_reason_on_the_beat_and_the_receipt(self):
        action = self.store.produce(
            "click-1", 1, "drop", "the PR did not add this", reason="pre-existing"
        )
        self.assertEqual(self.beat(1)["state"], "dropped")
        self.assertEqual(self.beat(1)["reason"], "pre-existing")
        self.assertEqual(self.beat(1)["call"], "the PR did not add this")
        self.assertEqual(action["result"]["reason"], "pre-existing")

    def test_a_retry_with_another_reason_is_a_different_action(self):
        first = self.store.produce("click-1", 1, "drop", "no", reason="wrong")
        self.assertEqual(self.store.produce("click-1", 1, "drop", "no", reason="wrong"), first)
        with self.assertRaises(session_store.Conflict):
            self.store.produce("click-1", 1, "drop", "no", reason="intentional")

    def test_a_reason_belongs_to_drop_only(self):
        with self.assertRaisesRegex(session_store.StoreError, "drop only"):
            self.store.produce("click-1", 1, "accept", "yes", reason="wrong")
        self.assertEqual(self.beat(1)["state"], "flag")

    def test_a_beat_cannot_write_its_own_reason(self):
        with self.assertRaisesRegex(session_store.StoreError, "store-owned field reason"):
            self.store.put_beat({**FLAG, "n": 9, "reason": "wrong"})


class FlagAnchors(unittest.TestCase):
    """Rule 4 forbids flagging what the PR did not touch; the store now checks the
    anchor against the frozen diff instead of trusting the prose."""

    DIFF = (
        "diff --git a/src/a.py b/src/a.py\n"
        "--- a/src/a.py\n"
        "+++ b/src/a.py\n"
        "@@ -10,3 +10,4 @@\n"
        " ctx10\n"
        "-old11\n"
        "+new11\n"
        "+new12\n"
        " ctx13\n"
    )

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.store = session_store.SessionStore(self.root, create=True)
        diff, metadata = self.root / "capture.diff", self.root / "capture.json"
        diff.write_text(self.DIFF, encoding="utf-8")
        metadata.write_text("{}", encoding="utf-8")
        self.store.freeze_target(FrozenTargets.target(self), diff, metadata)

    def flag(self, where, **kw):
        beat = {**FLAG, "where": where, "slots": {**FLAG["slots"], "proof": where}}
        beat.update(kw)
        return beat

    def test_a_flag_on_an_added_line_lands(self):
        self.store.put_beat(self.flag("src/a.py:11"))
        self.assertEqual(self.store.snapshot()[1][0]["where"], "src/a.py:11")

    def test_context_lines_count_as_touched(self):
        self.store.put_beat(self.flag("src/a.py:10"))
        self.store.put_beat(self.flag("src/a.py:13", n=2))
        self.assertEqual(len(self.store.snapshot()[1]), 2)

    def test_a_removed_line_is_cited_in_the_base_numbering(self):
        """A pure deletion touches base lines 50 to 52 and no head line near them; the
        flag that says "you removed this" still has somewhere to land."""
        self.DIFF = self.DIFF + "@@ -50,3 +49,0 @@\n-a\n-b\n-c\n"
        self.setUp()
        self.store.put_beat(self.flag("src/a.py:52"))
        with self.assertRaisesRegex(
            session_store.StoreError, "nearest touched line is src/a.py:52"
        ):
            self.store.put_beat(self.flag("src/a.py:60", n=2))

    def test_a_deleted_file_anchors_in_the_base_numbering(self):
        self.DIFF = (
            "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-x\n-y\n"
        )
        self.setUp()
        self.store.put_beat(self.flag("gone.py:2"))
        with self.assertRaisesRegex(
            session_store.StoreError, "nearest touched line is gone.py:2"
        ):
            self.store.put_beat(self.flag("gone.py:3", n=2))

    def test_one_landing_citation_is_enough_when_where_cites_several(self):
        self.store.put_beat(self.flag("src/a.py:11 and src/a.py:12"))
        self.store.put_beat(self.flag("src/b.py:1, src/a.py:12", n=2))
        with self.assertRaisesRegex(
            session_store.StoreError, "nearest touched line is src/a.py:13"
        ):
            self.store.put_beat(self.flag("src/a.py:20 and src/b.py:1", n=3))

    def test_navigation_cannot_introduce_a_flag_off_the_diff(self):
        """apply is the other door a new beat comes through, and it was unguarded."""
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], cursor=1, current_beat=1)
        result = {"kind": "walk", "cursor": 1, "current_beat": 1, "tier": "core"}
        with self.assertRaisesRegex(session_store.StoreError, "outside the frozen diff"):
            self.store.apply(action["seq"], result, session, beats=[self.flag("src/a.py:20")])
        self.assertEqual(self.store.snapshot()[1], [])
        self.assertEqual(self.store.head()["state"], "produced")
        self.store.apply(action["seq"], result, session, beats=[self.flag("src/a.py:11")])
        self.assertEqual(self.store.snapshot()[1][0]["where"], "src/a.py:11")

    def test_a_path_with_a_space_is_tried_whole_before_being_split(self):
        self.DIFF = (
            "diff --git a/src/my file.py b/src/my file.py\n--- a/src/my file.py\n"
            "+++ b/src/my file.py\n@@ -1 +1 @@\n-x\n+y\n"
        )
        self.setUp()
        self.store.put_beat(self.flag("src/my file.py:1"))

    def test_a_unique_suffix_resolves_and_prose_after_the_anchor_is_fine(self):
        self.store.put_beat(self.flag("a.py:12 and its caller"))

    def test_a_flag_on_an_untouched_line_is_refused_with_the_nearest_named(self):
        with self.assertRaisesRegex(
            session_store.StoreError,
            r"beat 1: flag at src/a.py:20 is outside the frozen diff; "
            r"nearest touched line is src/a.py:13",
        ):
            self.store.put_beat(self.flag("src/a.py:20"))
        self.assertEqual(self.store.snapshot()[1], [])

    def test_a_flag_on_an_untouched_file_is_refused(self):
        with self.assertRaisesRegex(
            session_store.StoreError, "flag names src/b.py, which the frozen diff does not touch"
        ):
            self.store.put_beat(self.flag("src/b.py:1"))

    def test_a_flag_with_no_anchor_is_refused(self):
        with self.assertRaisesRegex(
            session_store.StoreError, "flag needs a path:line anchor inside the frozen diff"
        ):
            self.store.put_beat(self.flag("somewhere in the handler"))

    def test_clean_and_unverified_beats_are_not_anchored(self):
        self.store.put_beat({**CLEAN, "n": 1, "where": "src/a.py:40"})
        self.store.put_beat({**CLEAN, "n": 2, "state": "unverified", "proof_kind": "read",
                             "where": "src/zzz.py:1"})
        self.assertEqual(len(self.store.snapshot()[1]), 2)

    def test_moving_an_open_flag_off_the_diff_is_refused(self):
        self.store.put_beat(self.flag("src/a.py:11"))
        with self.assertRaisesRegex(session_store.StoreError, "outside the frozen diff"):
            self.store.put_beat(self.flag("src/a.py:20"))
        self.assertEqual(self.store.snapshot()[1][0]["where"], "src/a.py:11")


class ChangedPathsAllowlist(unittest.TestCase):
    def store_for_diff(self, raw_diff):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        store = session_store.SessionStore(root, create=True)
        diff, metadata = root / "capture.diff", root / "capture.json"
        diff.write_bytes(raw_diff if isinstance(raw_diff, bytes) else raw_diff.encode("utf-8"))
        metadata.write_text("{}", encoding="utf-8")
        store.freeze_target(FrozenTargets.target(self), diff, metadata)
        return store

    def test_changed_paths_parses_spaces_quoted_non_ascii_binary_mode_only_and_b_slash(self):
        diff = (
            'diff --git a/has space.txt b/has space.txt\n'
            'index 1111111..2222222 100644\n'
            '--- a/has space.txt\t\n'
            '+++ b/has space.txt\t\n'
            '@@ -1 +1 @@\n-old\n+new\n'
            'diff --git "a/caf\\303\\251.bin" "b/caf\\303\\251.bin"\n'
            'index 3333333..4444444 100644\n'
            'Binary files "a/caf\\303\\251.bin" and "b/caf\\303\\251.bin" differ\n'
            'diff --git "a/mode \\"exec\\".sh" "b/mode \\"exec\\".sh"\n'
            'old mode 100644\n'
            'new mode 100755\n'
            'diff --git a/tricky b/file.py b/tricky b/file.py\n'
            'old mode 100644\n'
            'new mode 100755\n'
            'diff --git a/tricky b/old.bin b/tricky b/new.bin\n'
            'similarity index 100%\n'
            'rename from tricky b/old.bin\n'
            'rename to tricky b/new.bin\n'
        )
        store = self.store_for_diff(diff)

        self.assertEqual(
            store.changed_paths(),
            [
                "café.bin",
                "has space.txt",
                'mode "exec".sh',
                "tricky b/file.py",
                "tricky b/new.bin",
                "tricky b/old.bin",
            ],
        )

    def test_changed_paths_matches_git_diff_with_quotepath_enabled(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, True)
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith("GIT_")
        }
        env.update({
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        })
        subprocess.run(["git", "init", "--template=", str(repo)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.test"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True, env=env)
        (repo / "with space.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "café.bin").write_bytes(b"\x00\x01\x02")
        (repo / "mode.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (repo / "dir b").mkdir()
        (repo / "dir b" / "item.py").write_text("y = 1\n", encoding="utf-8")
        (repo / r"lit\u0030.txt").write_text("z = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True, env=env)

        (repo / "with space.py").write_text("x = 2\n", encoding="utf-8")
        (repo / "café.bin").write_bytes(b"\x00\x01\x03\xff")
        (repo / "mode.sh").chmod(0o755)
        (repo / "dir b" / "item.py").chmod(0o755)
        (repo / r"lit\u0030.txt").write_text("z = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True, env=env)

        raw = subprocess.run(
            [
                "git", "-c", "core.quotePath=true", "-C", str(repo),
                "diff", "--binary", "--src-prefix=a/", "--dst-prefix=b/",
                "HEAD~1...HEAD", "--",
            ],
            check=True,
            capture_output=True,
            env=env,
        ).stdout
        store = self.store_for_diff(raw)

        self.assertEqual(
            store.changed_paths(),
            ["café.bin", "dir b/item.py", r"lit\u0030.txt", "mode.sh", "with space.py"],
        )

    def test_changed_paths_preserves_literal_a_and_b_directories_on_rename_and_copy(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, True)
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith("GIT_")
        }
        env.update({
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        })
        subprocess.run(["git", "init", "--template=", str(repo)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.test"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True, env=env)
        (repo / "a").mkdir()
        (repo / "b").mkdir()
        (repo / "a" / "pure.txt").write_text("same line\n" * 8, encoding="utf-8")
        (repo / "b" / "blob.bin").write_bytes(b"\x00\x01\x02\x03" * 32)
        (repo / "a" / "copied.txt").write_text("copied line\n" * 8, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True, env=env)

        (repo / "a" / "pure.txt").rename(repo / "b" / "pure.txt")
        (repo / "b" / "blob.bin").rename(repo / "a" / "blob.bin")
        (repo / "b" / "copied.txt").write_text("copied line\n" * 8, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True, env=env)

        raw = subprocess.run(
            [
                "git", "-c", "core.quotePath=true", "-C", str(repo),
                "diff", "--find-copies-harder", "-M", "--src-prefix=a/", "--dst-prefix=b/",
                "HEAD~1...HEAD", "--",
            ],
            check=True,
            capture_output=True,
            env=env,
        ).stdout
        self.assertIn(b"rename from a/pure.txt\nrename to b/pure.txt\n", raw)
        self.assertIn(b"rename from b/blob.bin\nrename to a/blob.bin\n", raw)
        self.assertIn(b"copy from a/copied.txt\ncopy to b/copied.txt\n", raw)
        store = self.store_for_diff(raw)

        self.assertEqual(
            store.changed_paths(),
            ["a/blob.bin", "a/copied.txt", "a/pure.txt", "b/blob.bin", "b/copied.txt", "b/pure.txt"],
        )

    def test_changed_paths_preserves_significant_filename_whitespace_in_git_diff(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, True)
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith("GIT_")
        }
        env.update({
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        })
        subprocess.run(["git", "init", "--template=", str(repo)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.test"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True, env=env)
        (repo / "name ").write_text("before\n", encoding="utf-8")
        (repo / "plain.txt").write_text("move me\n" * 8, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True, env=env)

        (repo / "name ").write_text("after\n", encoding="utf-8")
        (repo / "plain.txt").rename(repo / " leading.txt")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True, env=env)

        raw = subprocess.run(
            [
                "git", "-c", "core.quotePath=true", "-C", str(repo),
                "diff", "-M", "--src-prefix=a/", "--dst-prefix=b/",
                "HEAD~1...HEAD", "--",
            ],
            check=True,
            capture_output=True,
            env=env,
        ).stdout
        store = self.store_for_diff(raw)

        self.assertEqual(
            store.changed_paths(),
            [" leading.txt", "name ", "plain.txt"],
        )


class FlagAnchorsWithoutATarget(StoreCase):
    def test_a_branch_walk_has_no_frozen_diff_to_check(self):
        self.store.put_beat({**FLAG, "n": 3, "where": "nowhere.py:999"})
        self.assertEqual(self.beat(3)["where"], "nowhere.py:999")


class LinkedImplementations(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.source_root = self.root / "source"
        self.source = session_store.SessionStore(self.source_root, create=True)
        self.target = {
            "version": 1,
            "kind": "github_pr",
            "repo": "acme/widget",
            "number": 17,
            "state": "open",
            "merged_at": None,
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "head_repo_id": 123,
            "head_repo": "acme/widget",
            "head_ref": "feature",
            "merge_base_sha": "c" * 40,
            "changed_files": 1,
        }
        diff = self.root / "pr.diff"
        metadata = self.root / "pr.json"
        context = self.root / "trusted-context.json"
        bundle = self.root / "pr.bundle"
        diff.write_bytes(
            b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-was\n+now\n"
        )
        metadata.write_text('{"number":17}\n', encoding="utf-8")
        context.write_text(
            json.dumps(
                {"version": 1, "base_sha": "a" * 40, "files": []},
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        bundle.write_bytes(b"frozen object bundle")
        self.target = self.source.freeze_target(
            self.target, diff, metadata, context, bundle
        )
        self.source.put_beat(FLAG)
        action = self.source.produce("accept-source", 1, "accept", "approved finding")
        self.source.ack(action["seq"])
        self.source_action = action["seq"]

    def profile(self):
        return {
            "version": 1,
            "keyId": "sha256:" + "d" * 64,
            "signerId": "urn:underwrite:signer:test",
            "executorId": "urn:underwrite:executor:test",
            "job": {"argv": ["python3", "fix.py"]},
            "sandbox": {"limits": {"workspaceBytes": 1024, "outputBytes": 1024}},
            "exitCode": 0,
        }

    def authorize(self, actor="reviewer", approval="implement this finding"):
        return self.source.authorize_implementation(
            self.source_action, 1, actor, approval
        )

    def create_child(self):
        link = self.authorize()
        created = self.source.create_linked_implementation(link["link_id"])
        ready = self.source.complete_implementation_link(
            link["link_id"], created["child_session_id"]
        )
        self.assertEqual(ready["state"], "ready")
        return session_store.SessionStore(created["child_root"]), link, created

    def evidence(self, attempt, capability=b"capability", receipt=b"receipt"):
        profile = attempt["trusted_profile"]
        return capability, receipt, {
            "version": 1,
            "requestSha256": attempt["request_sha256"],
            "keyId": profile["keyId"],
            "signerId": profile["signerId"],
            "executorId": profile["executorId"],
            "capabilitySha256": hashlib.sha256(capability).hexdigest(),
            "receiptSha256": hashlib.sha256(receipt).hexdigest(),
            "inputTree": "e" * 64,
            "outputTree": "f" * 64,
            "outputBundle": {"sha256": "1" * 64, "bytes": 19},
            "stdout": {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0, "truncated": False},
            "stderr": {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0, "truncated": False},
            "exitCode": profile["exitCode"],
        }

    def test_authorization_is_distinct_idempotent_and_does_not_mutate_the_source(self):
        with connected(str(self.source_root / "session.sqlite3")) as db:
            before = db.execute(
                "SELECT body_json, render_revision FROM session WHERE singleton = 1"
            ).fetchone()
            beat_before = db.execute("SELECT * FROM beats WHERE n = 1").fetchone()

        link = self.authorize()
        self.assertEqual(self.authorize(), link)
        self.assertEqual(link["source_beat"], 1)
        self.assertEqual(link["child_path"], f"implementations/{link['link_id']}")
        self.assertEqual(
            link["branch"], f"underwrite/implementation-{link['link_id'][:16]}"
        )
        with self.assertRaisesRegex(session_store.Conflict, "different implementation"):
            self.authorize(approval="different approval")
        with self.assertRaisesRegex(session_store.Conflict, "not the accept"):
            self.source.authorize_implementation(self.source_action, 2, "reviewer", "yes")

        with connected(str(self.source_root / "session.sqlite3")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT body_json, render_revision FROM session WHERE singleton = 1"
                ).fetchone(),
                before,
            )
            self.assertEqual(db.execute("SELECT * FROM beats WHERE n = 1").fetchone(), beat_before)

    def test_v8_linked_child_upgrades_on_create_replay_and_link_completion(self):
        link = self.authorize()
        created = self.source.create_linked_implementation(link["link_id"])
        database = Path(created["child_root"]) / "session.sqlite3"
        for operation in ("create", "complete"):
            with self.subTest(operation=operation):
                with connected(str(database)) as db:
                    db.execute("PRAGMA user_version = 8")
                if operation == "create":
                    self.assertEqual(
                        self.source.create_linked_implementation(link["link_id"]), created
                    )
                else:
                    ready = self.source.complete_implementation_link(
                        link["link_id"], created["child_session_id"]
                    )
                    self.assertEqual(ready["state"], "ready")
                with connected(str(database)) as db:
                    self.assertEqual(
                        db.execute("PRAGMA user_version").fetchone()[0],
                        session_store.DB_SCHEMA_VERSION,
                    )

    def test_create_is_recoverable_and_seeds_one_immutable_gateway_child(self):
        link = self.authorize()
        with connected(str(self.source_root / "session.sqlite3")) as db:
            source_before = db.execute(
                "SELECT body_json, render_revision FROM session WHERE singleton = 1"
            ).fetchone()
            beat_before = db.execute("SELECT * FROM beats WHERE n = 1").fetchone()
        created = self.source.create_linked_implementation(link["link_id"])
        replay = self.source.create_linked_implementation(link["link_id"])
        self.assertEqual(replay, created)
        self.source.complete_implementation_link(
            link["link_id"], created["child_session_id"]
        )
        with connected(str(self.source_root / "session.sqlite3")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT body_json, render_revision FROM session WHERE singleton = 1"
                ).fetchone(),
                source_before,
            )
            self.assertEqual(
                db.execute("SELECT * FROM beats WHERE n = 1").fetchone(), beat_before
            )
        child = session_store.SessionStore(created["child_root"])
        session, beats = child.snapshot()
        self.assertEqual(session["audience"]["mode"], "branch")
        self.assertEqual(session["delivery_branch"], link["branch"])
        self.assertEqual(session["execution_policy"]["mode"], "gateway_attested")
        self.assertEqual(session["execution_policy"]["link_id"], link["link_id"])
        self.assertEqual(session["linked_implementation"]["target_sha256"], link["target_sha256"])
        self.assertEqual([beat["n"] for beat in beats], [1])
        self.assertEqual(beats[0]["state"], "accepted")
        self.assertEqual(child.head()["action_id"], f"implementation:{link['link_id']}")
        pending = child.reconcile()["pending_deliveries"]
        self.assertEqual(pending[0]["kind"], "commit")
        self.assertEqual(child.verify_target_files(), self.source.verify_target_files())

        with self.assertRaisesRegex(session_store.Conflict, "verified output application"):
            child.check_execution()
        with self.assertRaisesRegex(session_store.Conflict, "reserved for the attested gateway"):
            child.produce("ordinary-action", 1, "note", "bypass")
        with self.assertRaisesRegex(session_store.Conflict, "implementation gateway"):
            child.land(1, 1, "9" * 40, "commit", branch=link["branch"])
        with self.assertRaisesRegex(session_store.Conflict, "finding is immutable"):
            child.put_beat(beats[0])
        with self.assertRaisesRegex(session_store.Conflict, "must use the implementation gateway"):
            child.fail(1, "bypass", "retry")
        changed = dict(session["linked_implementation"], actor="attacker")
        with self.assertRaisesRegex(session_store.Conflict, "metadata is immutable"):
            child.patch_session({"linked_implementation": changed})

    def test_precreated_symlink_cannot_redirect_the_child_session(self):
        link = self.authorize()
        implementation_root = self.source_root / "implementations"
        implementation_root.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (implementation_root / link["link_id"]).symlink_to(
            outside, target_is_directory=True
        )

        with self.assertRaisesRegex(session_store.Conflict, "real directory"):
            self.source.create_linked_implementation(link["link_id"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_foreign_child_session_is_rejected_before_projection_replacement(self):
        link = self.authorize()
        child_root = self.source_root / link["child_path"]
        foreign = session_store.SessionStore(child_root, create=True)
        foreign.patch_session({"title": "foreign session"})
        marker = child_root / "pr.diff"
        marker.write_bytes(b"foreign projection\n")
        before = {
            path.name: path.read_bytes()
            for path in child_root.iterdir()
            if path.is_file()
        }

        with self.assertRaisesRegex(session_store.Conflict, "projection pr.diff changed"):
            self.source.create_linked_implementation(link["link_id"])

        after = {
            path.name: path.read_bytes()
            for path in child_root.iterdir()
            if path.is_file()
        }
        self.assertEqual(after, before)

    def test_foreign_directory_without_database_is_never_adopted(self):
        link = self.authorize()
        child_root = self.source_root / link["child_path"]
        child_root.mkdir(parents=True)
        (child_root / "session.json").write_bytes(b'{"title":"foreign"}\n')
        (child_root / "notes.txt").write_bytes(b"keep me\n")
        before = {
            path.name: path.read_bytes()
            for path in child_root.iterdir()
        }

        with self.assertRaisesRegex(session_store.Conflict, "database cannot be inspected"):
            self.source.create_linked_implementation(link["link_id"])

        self.assertEqual(
            {path.name: path.read_bytes() for path in child_root.iterdir()},
            before,
        )

    def test_hard_linked_foreign_database_is_never_opened_as_a_child(self):
        link = self.authorize()
        foreign_root = self.root / "foreign"
        foreign = session_store.SessionStore(foreign_root, create=True)
        foreign.patch_session({"title": "foreign session"})
        database = foreign_root / "session.sqlite3"
        before = database.read_bytes()
        child_root = self.source_root / link["child_path"]
        child_root.mkdir(parents=True)
        os.link(database, child_root / "session.sqlite3")
        (child_root / ".session.lock").write_bytes(b"")

        with self.assertRaisesRegex(session_store.Conflict, "database"):
            self.source.create_linked_implementation(link["link_id"])

        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(foreign.snapshot()[0]["title"], "foreign session")
        self.assertFalse((child_root / "pr.diff").exists())

    def test_child_database_replacement_blocks_link_completion(self):
        link = self.authorize()
        created = self.source.create_linked_implementation(link["link_id"])
        child_root = Path(created["child_root"])
        database = child_root / "session.sqlite3"
        external = self.root / "external-child.sqlite3"
        database.rename(external)
        database.symlink_to(external)
        before = external.read_bytes()

        with self.assertRaisesRegex(session_store.Conflict, "database must be"):
            self.source.complete_implementation_link(
                link["link_id"], created["child_session_id"]
            )

        self.assertEqual(external.read_bytes(), before)

    def test_crash_before_child_publish_leaves_no_partial_final_directory(self):
        link = self.authorize()
        with mock.patch.object(
            session_store.SessionStore,
            "_initialize_linked_child",
            side_effect=RuntimeError("stopped before child publish"),
        ):
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                self.source.create_linked_implementation(link["link_id"])

        child_root = self.source_root / link["child_path"]
        self.assertFalse(child_root.exists())
        self.assertEqual(list(child_root.parent.iterdir()), [])
        created = self.source.create_linked_implementation(link["link_id"])
        ready = self.source.complete_implementation_link(
            link["link_id"], created["child_session_id"]
        )

        self.assertEqual(ready["state"], "ready")
        child = session_store.SessionStore(child_root)
        self.assertEqual(
            child.snapshot()[0]["linked_implementation"]["link_id"],
            link["link_id"],
        )

    def test_published_child_with_a_hot_journal_is_not_opened_or_recovered(self):
        link = self.authorize()
        self.source.create_linked_implementation(link["link_id"])
        child_root = self.source_root / link["child_path"]
        database = child_root / "session.sqlite3"
        crashed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os,sqlite3,sys; "
                "db=sqlite3.connect(sys.argv[1]); "
                "db.execute('PRAGMA journal_mode=DELETE'); "
                "db.execute('BEGIN IMMEDIATE'); "
                "db.execute(\"UPDATE session SET body_json='{\\\"partial\\\":true}'\"); "
                "os._exit(0)",
                str(database),
            ],
            check=False,
        )
        self.assertEqual(crashed.returncode, 0)
        self.assertTrue((child_root / "session.sqlite3-journal").exists())
        before = {
            path.name: path.read_bytes()
            for path in child_root.iterdir()
            if path.is_file()
        }

        with self.assertRaisesRegex(session_store.Conflict, "unfinished journal"):
            self.source.create_linked_implementation(link["link_id"])

        self.assertEqual(
            {
                path.name: path.read_bytes()
                for path in child_root.iterdir()
                if path.is_file()
            },
            before,
        )

    def test_changed_source_beat_cannot_seed_an_authorized_child(self):
        link = self.authorize()
        with connected(str(self.source_root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"]["what"] = "changed after authorization"
            db.execute(
                "UPDATE beats SET revision = revision + 1, body_json = ? WHERE n = 1",
                (json.dumps(beat, separators=(",", ":"), sort_keys=True),),
            )

        with self.assertRaisesRegex(session_store.Conflict, "content moved"):
            self.source.create_linked_implementation(link["link_id"])
        self.assertFalse((self.source_root / link["child_path"] / "session.sqlite3").exists())

    def test_attempt_reservation_and_failure_replay_are_exact(self):
        child, _link, _created = self.create_child()
        first = child.reserve_implementation_attempt(1, self.profile())
        self.assertEqual(first["state"], "reserved")
        self.assertEqual(child.reserve_implementation_attempt(1, self.profile()), first)
        self.assertEqual(len(first["challenge"]), 64)
        self.assertEqual(first["request"]["challenge"], first["challenge"])
        self.assertEqual(first["request"]["action"], {"seq": 1, "beat": 1, "attempt": 1})
        changed = dict(self.profile(), executorId="different")
        with self.assertRaisesRegex(session_store.Conflict, "different trusted profile"):
            child.reserve_implementation_attempt(1, changed)

        failed = child.fail_implementation_attempt(1, 1, "gateway unavailable")
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(
            child.fail_implementation_attempt(1, 1, "gateway unavailable"), failed
        )
        with self.assertRaisesRegex(session_store.Conflict, "different reason"):
            child.fail_implementation_attempt(1, 1, "another failure")
        resumed = session_store.SessionStore(child.root)
        second = resumed.reserve_implementation_attempt(1, self.profile())
        self.assertEqual(second["attempt"], 2)
        self.assertNotEqual(second["challenge"], first["challenge"])
        self.assertEqual(resumed.reconcile()["pending_deliveries"][0]["attempt"], 2)

    def test_attempt_profile_bounds_fail_before_reservation(self):
        child, _link, _created = self.create_child()
        profiles = []
        oversized = self.profile()
        oversized["job"]["argv"].append(
            "x" * session_store.MAX_IMPLEMENTATION_PROFILE_BYTES
        )
        profiles.append(("byte limit", oversized))
        exit_code = self.profile()
        exit_code["exitCode"] = 256
        profiles.append(("exitCode", exit_code))

        for name, profile in profiles:
            with self.subTest(name=name):
                with self.assertRaises(session_store.StoreError):
                    child.reserve_implementation_attempt(1, profile)
                with connected(str(child.root / "session.sqlite3")) as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT COUNT(*) FROM implementation_attempts"
                        ).fetchone()[0],
                        0,
                    )

    def test_verified_plan_survives_restart_and_only_exact_commit_lands(self):
        child, link, _created = self.create_child()
        attempt = child.reserve_implementation_attempt(1, self.profile())
        capability, receipt, evidence = self.evidence(attempt)
        verified = child.record_verified_implementation(
            1, 1, capability, receipt, evidence
        )
        self.assertEqual(verified["state"], "verified")
        self.assertEqual(
            child.record_verified_implementation(1, 1, capability, receipt, evidence),
            verified,
        )
        plan = {
            "version": 1,
            "commit": "2" * 40,
            "parent": self.target["head_sha"],
            "tree": "3" * 40,
            "outputTree": evidence["outputTree"],
            "branch": link["branch"],
        }
        prepared = child.prepare_implementation_land(1, 1, plan)
        self.assertEqual(prepared["state"], "prepared")
        restarted = session_store.SessionStore(child.root)
        self.assertEqual(restarted.implementation_attempt(1, 1)["commit_plan"], plan)
        with self.assertRaisesRegex(session_store.Conflict, "persisted plan"):
            restarted.finish_implementation_land(1, 1, "4" * 40, link["branch"])
        landed = restarted.finish_implementation_land(
            1, 1, plan["commit"], plan["branch"]
        )
        self.assertEqual(landed["artifact"], plan["commit"])
        self.assertEqual(
            restarted.finish_implementation_land(1, 1, plan["commit"], plan["branch"]),
            landed,
        )
        self.assertEqual(restarted.implementation_attempt(1, 1)["state"], "landed")
        self.assertFalse(restarted.delivery_state()["recovery"])

    def test_plan_rejects_a_moved_parent_and_unverified_output(self):
        child, link, _created = self.create_child()
        attempt = child.reserve_implementation_attempt(1, self.profile())
        capability, receipt, evidence = self.evidence(attempt)
        child.record_verified_implementation(1, 1, capability, receipt, evidence)
        base = {
            "version": 1,
            "commit": "2" * 40,
            "parent": "4" * 40,
            "tree": "3" * 40,
            "outputTree": evidence["outputTree"],
            "branch": link["branch"],
        }
        with self.assertRaisesRegex(session_store.Conflict, "frozen target head"):
            child.prepare_implementation_land(1, 1, base)
        base["parent"] = self.target["head_sha"]
        base["outputTree"] = "5" * 64
        with self.assertRaisesRegex(session_store.Conflict, "verified output"):
            child.prepare_implementation_land(1, 1, base)

    def test_the_slot_repair_leaves_a_beat_an_authorization_froze(self):
        """The repair passes over a beat an authorization froze, and the child it seeds
        gets the canonical spelling either way."""
        link = self.authorize()
        with connected(str(self.source_root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {"WHAT": "does a thing", "FIX": "pin it"}
            body = json.dumps(beat)
            db.execute("UPDATE beats SET body_json = ? WHERE n = 1", (body,))
            db.execute(
                "UPDATE implementation_links SET source_beat_json = ?, "
                "source_beat_sha256 = ?",
                (body, hashlib.sha256(body.encode("utf-8")).hexdigest()),
            )
            db.execute("PRAGMA user_version = 5")

        upgraded = session_store.SessionStore(self.source_root)

        self.assertEqual(
            sorted(upgraded.snapshot()[1][0]["slots"]), ["FIX", "WHAT"]
        )
        created = upgraded.create_linked_implementation(link["link_id"])
        child = session_store.SessionStore(Path(created["child_root"]))

        self.assertTrue(created["child_session_id"])
        self.assertEqual(
            child.snapshot()[1][0]["slots"], {"what": "does a thing", "fix": "pin it"}
        )

    def test_the_page_reads_the_beat_the_authorization_froze(self):
        """Only the reading changes: the bytes stay as the link signed them, and it
        still creates the child it was signed for."""
        link = self.authorize()
        with connected(str(self.source_root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {"WHAT": "does a thing", "FIX": "pin it"}
            body = json.dumps(beat)
            db.execute("UPDATE beats SET body_json = ? WHERE n = 1", (body,))
            db.execute(
                "UPDATE implementation_links SET source_beat_json = ?, "
                "source_beat_sha256 = ?",
                (body, hashlib.sha256(body.encode("utf-8")).hexdigest()),
            )
        store = session_store.SessionStore(self.source_root)

        shown = store.presentation_snapshot()[1][0]

        self.assertEqual(shown["slots"], {"what": "does a thing", "fix": "pin it"})
        self.assertEqual(sorted(store.snapshot()[1][0]["slots"]), ["FIX", "WHAT"])
        created = store.create_linked_implementation(link["link_id"])
        self.assertTrue(created["child_session_id"])

    def shout_pinned_slots(self):
        """The beat as a pre-SQLite walk wrote it, with the link signed on those bytes."""
        with connected(str(self.source_root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            beat = json.loads(row[0])
            beat["slots"] = {key.upper(): value for key, value in beat["slots"].items()}
            body = json.dumps(beat)
            db.execute("UPDATE beats SET body_json = ? WHERE n = 1", (body,))
            db.execute(
                "UPDATE implementation_links SET source_beat_json = ?, "
                "source_beat_sha256 = ?",
                (body, hashlib.sha256(body.encode("utf-8")).hexdigest()),
            )
        return beat["slots"]

    def frozen_row(self):
        with connected(str(self.source_root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT revision, body_json FROM beats WHERE n = 1"
            ).fetchone()
        return row[0], json.loads(row[1])["slots"]

    def test_writing_back_the_beat_it_read_leaves_the_authorization_alone(self):
        """SKILL.md sends an agent through get-beat and put-beat with the whole object,
        and the store canonicalizes on the way in, so the bytes have to survive it."""
        link = self.authorize()
        slots = self.shout_pinned_slots()
        store = session_store.SessionStore(self.source_root)

        store.put_beat(store.snapshot()[1][0])

        self.assertEqual(self.frozen_row(), (2, slots))
        self.assertTrue(store.create_linked_implementation(link["link_id"]))

    def test_a_note_that_changes_nothing_leaves_the_authorization_alone(self):
        """produce writes the beat back as well, and its note is the only thing it has
        to say, so repeating one cannot be what breaks the link."""
        link = self.authorize()
        slots = self.shout_pinned_slots()
        store = session_store.SessionStore(self.source_root)

        store.produce("note-1", 1, "note", "approved finding")

        self.assertEqual(self.frozen_row(), (2, slots))
        self.assertTrue(store.create_linked_implementation(link["link_id"]))

    def test_delivering_the_review_still_resumes_the_authorized_child(self):
        """link seeds the child and can still die before it completes, and the review it
        leaves behind is a live session: the reviewer says more, the comment goes out."""
        link = self.authorize()
        created = self.source.create_linked_implementation(link["link_id"])
        store = session_store.SessionStore(self.source_root)
        store.produce("note-1", 1, "note", "worth doing first")
        intent = store.prepare_review("COMMENT", "Summary", {
            "1": {"path": "a.py", "line": 1, "side": "RIGHT", "body": "Pin it."}
        })
        store.land_intent(intent["intent_id"], "review-url")

        resumed = store.authorize_implementation(
            self.source_action, 1, "reviewer", "implement this finding"
        )
        again = store.create_linked_implementation(link["link_id"])
        ready = store.complete_implementation_link(
            link["link_id"], again["child_session_id"]
        )

        self.assertEqual(resumed, link)
        self.assertEqual(again["child_session_id"], created["child_session_id"])
        self.assertEqual(ready["state"], "ready")
        child = session_store.SessionStore(Path(again["child_root"]))
        self.assertEqual(child.snapshot()[1][0]["slots"], FLAG["slots"])
        self.assertNotIn("landed", child.snapshot()[1][0])

    def test_a_note_still_resumes_a_child_authorized_in_the_old_spelling(self):
        """A link signed before the slot keys were canonical is the one place the two
        spellings meet, and the first write rewrites the beat under it."""
        link = self.authorize()
        self.shout_pinned_slots()
        store = session_store.SessionStore(self.source_root)

        store.produce("note-1", 1, "note", "worth doing first")

        self.assertEqual(self.frozen_row(), (3, FLAG["slots"]))
        resumed = store.authorize_implementation(
            self.source_action, 1, "reviewer", "implement this finding"
        )
        self.assertEqual(resumed["link_id"], link["link_id"])
        self.assertTrue(store.create_linked_implementation(link["link_id"]))

    def test_a_reworded_finding_is_refused_at_the_write(self):
        """The approval names a finding, and nothing here can take a second one, so the
        words it was given are the words it goes on standing on."""
        link = self.authorize()
        store = session_store.SessionStore(self.source_root)
        beat = store.snapshot()[1][0]
        beat["slots"] = dict(beat["slots"], what="something else entirely")

        with self.assertRaisesRegex(session_store.Conflict, "was approved for"):
            store.put_beat(beat)

        self.assertEqual(store.snapshot()[1][0]["slots"], FLAG["slots"])
        self.assertTrue(store.create_linked_implementation(link["link_id"]))

    def test_a_finding_that_drifted_is_written_back_to_the_one_approved(self):
        """A store an older build let drift is still readable, and the one write it takes
        is the one that puts the approved finding back."""
        link = self.authorize()
        with connected(str(self.source_root / "session.sqlite3")) as db:
            beat = json.loads(
                db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()[0]
            )
            beat["slots"]["what"] = "something else entirely"
            db.execute(
                "UPDATE beats SET revision = revision + 1, body_json = ? WHERE n = 1",
                (json.dumps(beat, separators=(",", ":"), sort_keys=True),),
            )
        store = session_store.SessionStore(self.source_root)
        with self.assertRaisesRegex(
            session_store.Conflict,
            f"different implementation authorization {link['link_id']}",
        ):
            store.authorize_implementation(
                self.source_action, 1, "reviewer", "implement this finding"
            )
        with self.assertRaisesRegex(session_store.Conflict, "content moved"):
            store.create_linked_implementation(link["link_id"])
        self.assertFalse((self.source_root / link["child_path"]).exists())

        drifted = store.snapshot()[1][0]
        store.put_beat(drifted)
        store.put_beat(dict(drifted, slots=dict(drifted["slots"], what=FLAG["slots"]["what"])))

        self.assertEqual(store.snapshot()[1][0]["slots"], FLAG["slots"])
        self.assertTrue(store.create_linked_implementation(link["link_id"]))

    def test_a_built_child_leaves_the_source_delivery_alone(self):
        """Nothing about an authorization may stand between a review and its PR."""
        _child, link, _created = self.create_child()

        intent = self.source.prepare_review("COMMENT", "Summary", {
            "1": {"path": "a.py", "line": 1, "side": "RIGHT", "body": "Pin it."}
        })
        landed = self.source.land_intent(intent["intent_id"], "review-url")

        self.assertEqual(landed["state"], "landed")
        self.assertEqual(self.source.implementation_link(link["link_id"])["state"], "ready")

    def test_v4_upgrade_adds_authority_tables_without_changing_session_state(self):
        before = self.source.snapshot()
        with connected(str(self.source_root / "session.sqlite3")) as db:
            db.execute("DROP TABLE implementation_attempts")
            db.execute("DROP TABLE implementation_links")
            db.execute("PRAGMA user_version = 4")

        upgraded = session_store.SessionStore(self.source_root)

        self.assertEqual(upgraded.snapshot(), before)
        self.assertEqual(upgraded.implementation_links(), [])
        with connected(str(self.source_root / "session.sqlite3")) as db:
            names = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
        self.assertIn("implementation_links", names)
        self.assertIn("implementation_attempts", names)

    def test_v6_question_migration_preserves_implementation_links_and_attempts(self):
        child, link, _created = self.create_child()
        attempt = child.reserve_implementation_attempt(1, self.profile())
        before_source = self.source.snapshot()
        before_child = child.snapshot()
        before_link = self.source.implementation_link(link["link_id"])
        QuestionMigration.downgrade(self.source)
        QuestionMigration.downgrade(child)

        source = session_store.SessionStore(self.source_root)
        restored_child = session_store.SessionStore(child.root)

        self.assertEqual(source.snapshot(), before_source)
        self.assertEqual(restored_child.snapshot(), before_child)
        self.assertEqual(source.implementation_link(link["link_id"]), before_link)
        self.assertEqual(restored_child.implementation_attempt(1), attempt)
        for store in (source, restored_child):
            db = store._connect()
            try:
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                tables = {
                    row["table"]
                    for name in ("implementation_links", "implementation_attempts")
                    for row in db.execute(f"PRAGMA foreign_key_list({name})")
                }
                self.assertIn("actions", tables)
                self.assertNotIn("legacy_actions", tables)
            finally:
                db.close()

    def test_question_answer_leaves_the_authorized_finding_pinned(self):
        link = self.authorize()
        before = self.source.snapshot()
        asked = self.source.produce("question-1", 1, "question", "Is this proven?")
        self.source.apply(asked["seq"], QuestionActions.RESULT)
        self.source.ack(asked["seq"])
        self.assertEqual(self.source.snapshot(), before)
        self.assertEqual(self.source.authorize_implementation(
            self.source_action, 1, "reviewer", "implement this finding"
        )["link_id"], link["link_id"])
        self.assertTrue(self.source.create_linked_implementation(link["link_id"]))

    def test_linked_json_export_cannot_be_reimported_without_attempt_authority(self):
        child, _link, _created = self.create_child()
        child.reserve_implementation_attempt(1, self.profile())
        child.export_json()
        (child.root / "session.sqlite3").unlink()

        with self.assertRaisesRegex(session_store.MigrationError, "authoritative database"):
            session_store.SessionStore(child.root)


class SecondRead(StoreCase):
    """A flag is one model's opinion until a fresh-context read agrees with it. A
    confirmed read rides on the flag; a disputed one demotes it before it is written."""

    CONFIRMED = {"verdict": "confirmed", "evidence": "a.py:1 is new in this diff and unpinned"}
    DISPUTED = {"verdict": "disputed", "evidence": "the base pins it at a.py:1; not introduced here"}

    def demoted(self, **extra):
        slots = {"what": "x", "proof": "a.py:1"}
        return dict(FLAG, n=3, state="unverified", slots=slots, **extra)

    def test_a_confirmed_read_rides_on_the_flag_through_its_drop(self):
        self.store.put_beat(dict(FLAG, n=3, second_read=self.CONFIRMED))
        self.store.produce("drop-3", 3, "drop", "not this time", reason="not-worth-it")

        beat = self.beat(3)
        self.assertEqual(beat["state"], "dropped")
        self.assertEqual(beat["second_read"], self.CONFIRMED)
        self.assertEqual(session_store.validate_beat(beat), [])

    def test_a_disputed_read_is_written_as_an_unverified_beat(self):
        written = self.store.put_beat(self.demoted(second_read=self.DISPUTED))

        self.assertEqual(written["state"], "unverified")
        self.assertEqual(written["second_read"], self.DISPUTED)

    def test_a_disputed_read_on_a_flag_is_refused(self):
        with self.assertRaisesRegex(session_store.StoreError, "demotes the flag"):
            self.store.put_beat(dict(FLAG, n=3, second_read=self.DISPUTED))
        self.assertNotIn(3, [beat["n"] for beat in self.store.snapshot()[1]])

    def test_a_confirmed_read_on_a_beat_that_is_no_flag_is_refused(self):
        with self.assertRaisesRegex(session_store.StoreError, "belongs to a flag"):
            self.store.put_beat(self.demoted(second_read=self.CONFIRMED))

    def test_a_misshapen_or_long_read_is_refused(self):
        for reading in (
            {"verdict": "agreed", "evidence": "x"},
            {"verdict": "confirmed", "evidence": " "},
            {"verdict": "confirmed"},
            "confirmed",
        ):
            with self.subTest(reading=reading):
                with self.assertRaisesRegex(session_store.StoreError, "second_read requires"):
                    self.store.put_beat(dict(FLAG, n=3, second_read=reading))
        long = {"verdict": "confirmed", "evidence": " ".join(["word"] * 26)}
        with self.assertRaisesRegex(session_store.StoreError, "evidence is 26 words"):
            self.store.put_beat(dict(FLAG, n=3, second_read=long))

    def test_a_flag_written_without_a_read_says_so(self):
        unread = {"verdict": "unread", "evidence": "the harness has no subagent tool"}
        written = self.store.put_beat(dict(FLAG, n=3, second_read=unread))
        self.assertEqual(written["second_read"], unread)
        with self.assertRaisesRegex(session_store.StoreError, "belongs to a flag"):
            self.store.put_beat(dict(self.demoted(second_read=unread), n=4))

    def test_navigation_answers_to_the_same_second_read_rule(self):
        action = self.store.produce("nav-1", None, "next", "")
        session = dict(self.store.snapshot()[0], current_beat=3)
        result = {"kind": "walk", "current_beat": 3}
        with self.assertRaisesRegex(session_store.StoreError, "demotes the flag"):
            self.store.apply(
                action["seq"], result, session=session,
                beats=(dict(FLAG, n=3, second_read=self.DISPUTED),),
            )
        self.assertNotIn(3, [beat["n"] for beat in self.store.snapshot()[1]])

    def test_over_drop_belongs_to_a_flag_and_has_words(self):
        for beat, message in (
            (self.demoted(over_drop="different"), "belongs to a flag"),
            (dict(FLAG, n=3, over_drop=" "), "nonempty text"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(session_store.StoreError, message):
                    self.store.put_beat(beat)

    def test_a_stored_flag_cannot_be_demoted_by_a_rewrite(self):
        self.store.put_beat(dict(FLAG, n=3))
        with self.assertRaisesRegex(session_store.StoreError, "demotes the flag"):
            self.store.put_beat(self.demoted(second_read=self.DISPUTED))
        self.assertEqual(self.beat(3)["state"], "flag")


class ReviewIntents(unittest.TestCase):
    DIFF = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -10,2 +10,3 @@\n ctx\n+line eleven\n+line twelve\n"
    )

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.store = session_store.SessionStore(self.root, create=True)
        target = {
            "version": 1,
            "kind": "github_pr",
            "repo": "acme/widget",
            "number": 7,
            "state": "open",
            "merged_at": None,
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "head_repo_id": 123,
            "head_repo": "acme/widget",
            "head_ref": "feature",
            "merge_base_sha": "e" * 40,
            "changed_files": 1,
        }
        diff = self.root / "source.diff"
        metadata = self.root / "source.json"
        context = self.root / "source-context.json"
        diff.write_bytes(self.DIFF.encode("utf-8"))
        metadata.write_text(json.dumps({"number": 7}), encoding="utf-8")
        context.write_text(
            json.dumps(
                {"version": 1, "base_sha": target["base_sha"], "files": []},
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        self.target = self.store.freeze_target(target, diff, metadata, context)
        self.store.freeze_execution("no_exec")
        self.store.put_beat(dict(FLAG, n=1, where="a.py:11", claim="first finding"))
        self.store.put_beat(dict(FLAG, n=2, where="a.py:12", claim="second finding"))

    def accept(self, n):
        action = self.store.produce(f"accept-{n}", n, "accept", f"yes {n}")
        self.store.ack(action["seq"])
        return action

    def comment(self, line=11, path="a.py", body="Fix this."):
        return {"path": path, "line": line, "side": "RIGHT", "body": body}

    def prepare_two_and_start(self):
        self.accept(1)
        self.accept(2)
        prepared = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment(), "2": self.comment(line=12)}
        )
        with self.store.review_submission_lock():
            self.store.begin_submit_intent(prepared["intent_id"], posting_actor="reviewer")
        return prepared["intent_id"]

    def test_begin_submit_intent_requires_submission_lock_even_on_retry(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        intent_id = prepared["intent_id"]
        with self.assertRaisesRegex(session_store.StoreError, "requires the review submission lock"):
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer")
        self.assertEqual(self.store.review_intent(intent_id)["state"], "prepared")
        with self.store.review_submission_lock():
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer")
        with self.assertRaisesRegex(session_store.StoreError, "requires the review submission lock"):
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer", retry=True)
        with self.store.review_submission_lock():
            retry = self.store.begin_submit_intent(intent_id, posting_actor="REVIEWER", retry=True)
        self.assertEqual(retry["state"], "submitting")
        self.assertEqual(retry["posting_actor"], "reviewer")

    def test_begin_submit_persists_actor_and_refuses_account_switch_on_retry(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        intent_id = prepared["intent_id"]
        self.assertIsNone(prepared["posting_actor"])
        before = self.store.review_intent(intent_id)
        with self.store.review_submission_lock():
            for actor in (None, "", " "):
                with self.subTest(actor=actor), self.assertRaisesRegex(
                    session_store.StoreError, "posting actor must be non-empty"
                ):
                    self.store.begin_submit_intent(intent_id, posting_actor=actor)
            self.assertEqual(self.store.review_intent(intent_id), before)
            self.store.begin_submit_intent(intent_id, posting_actor="account-A")
        reopened = session_store.SessionStore(self.root)
        before = reopened.review_intent(intent_id)
        self.assertEqual(before["state"], "submitting")
        self.assertEqual(before["posting_actor"], "account-A")
        with reopened.review_submission_lock(), self.assertRaisesRegex(
            session_store.Conflict, "posting actor account-A; current actor account-B cannot POST"
        ):
            reopened.begin_submit_intent(intent_id, posting_actor="account-B", retry=True)
        self.assertEqual(reopened.review_intent(intent_id), before)

    def test_begin_submit_intent_refuses_changed_pins_including_retry(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        intent_id = prepared["intent_id"]
        original = self.store.snapshot()[1][0]
        for retry in (False, True):
            with self.subTest(retry=retry):
                if retry:
                    self.store.put_beat(original)
                    with self.store.review_submission_lock():
                        self.store.begin_submit_intent(intent_id, posting_actor="reviewer")
                self.store.put_beat(dict(original, claim="rewritten finding"))
                before = self.store.review_intent(intent_id)
                with self.store.review_submission_lock(), self.assertRaisesRegex(
                    session_store.Conflict, "content changed since review intent"
                ):
                    self.store.begin_submit_intent(intent_id, posting_actor="reviewer", retry=retry)
                self.assertEqual(self.store.review_intent(intent_id), before)

    def test_begin_submit_intent_refuses_beat_no_longer_accepted(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 2").fetchone()
            legacy = json.loads(row[0])
            legacy.pop("resolution_kind")
            db.execute("UPDATE beats SET body_json = ? WHERE n = 2", (json.dumps(legacy),))
        intent_id = self.prepare_two_and_start()
        decision = self.store.produce("decide-2", 2, "decide", "Handle this separately")
        self.store.ack(decision["seq"])
        before = self.store.review_intent(intent_id)
        with self.store.review_submission_lock(), self.assertRaisesRegex(
            session_store.Conflict, "beat 2 is decided, not accepted"
        ):
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer", retry=True)
        self.assertEqual(self.store.review_intent(intent_id), before)

    def test_prepare_review_with_stored_id_allows_only_identical_replay(self):
        intent_id = self.prepare_two_and_start()
        self.store.bind_review_id(intent_id, 17)
        before = self.store.review_intent(intent_id)
        comments = {"1": self.comment(), "2": self.comment(line=12)}
        for replace in (False, True):
            with self.subTest(replace=replace):
                replay = self.store.prepare_review("COMMENT", "Summary", comments, replace=replace)
                self.assertEqual(replay["intent_id"], intent_id)
                self.assertEqual(replay["review_id"], 17)
                with self.assertRaisesRegex(
                    session_store.Conflict, "stored review id; use submit-review.*orphan-review"
                ):
                    self.store.prepare_review("COMMENT", "Changed", comments, replace=replace)
                self.assertEqual(self.store.review_intent(intent_id), before)
                self.assertEqual(len(self.store.review_intents()), 1)

    def test_orphan_review_intent_requires_lock_stored_id_and_reason(self):
        intent_id = self.prepare_two_and_start()
        args = (intent_id, "cannot land", "https://example.test/reviews/17", "review_object")
        with self.assertRaisesRegex(session_store.StoreError, "requires the review submission lock"):
            self.store.orphan_review_intent(*args)
        with self.store.review_submission_lock():
            with self.assertRaisesRegex(session_store.Conflict, "has no stored review id"):
                self.store.orphan_review_intent(*args)
            self.store.bind_review_id(intent_id, 17)
            with self.assertRaisesRegex(session_store.StoreError, "reason must be non-empty"):
                self.store.orphan_review_intent(intent_id, " ", args[2], args[3])
            orphaned = self.store.orphan_review_intent(*args)
            self.assertEqual(self.store.orphan_review_intent(*args), orphaned)
            with self.assertRaisesRegex(session_store.Conflict, "different reason"):
                self.store.orphan_review_intent(intent_id, "other", args[2], args[3])
        self.assertEqual(session_store.SessionStore(self.root).review_intent(intent_id), orphaned)
        self.assertEqual(orphaned["state"], "orphaned")
        self.assertIsNone(orphaned["failed_at"])
        with self.assertRaisesRegex(session_store.Conflict, "cannot land"):
            self.store.land_intent(intent_id, args[2])
        with self.assertRaisesRegex(session_store.Conflict, "cannot fail"):
            self.store.fail_intent(intent_id, "error")
        self.assertEqual([item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]], [1, 2])

    def test_retire_review_intent_requires_submission_lock_and_zero_match_evidence(self):
        intent_id = self.prepare_two_and_start()
        with self.assertRaisesRegex(session_store.StoreError, "requires the review submission lock"):
            self.store.retire_review_intent(intent_id, reconcile=lambda _: None)
        with self.store.review_submission_lock():
            with self.assertRaisesRegex(session_store.Conflict, "requires reconciliation"):
                self.store.retire_review_intent(intent_id)
            for result in (None, {}, {"candidates_examined": -1, "match": None},
                           {"candidates_examined": True, "match": None}):
                with self.subTest(result=result), self.assertRaisesRegex(
                    session_store.Conflict, "requires reconciliation evidence"
                ):
                    self.store.retire_review_intent(intent_id, reconcile=lambda _, result=result: result)
            with self.assertRaisesRegex(session_store.Conflict, "a matching review exists"):
                self.store.retire_review_intent(
                    intent_id, reconcile=lambda _: {"candidates_examined": 1, "match": {"review_id": 17}}
                )
        self.assertEqual(self.store.review_intent(intent_id)["state"], "submitting")

    def test_retire_submitting_intent_persists_reconciliation_and_leaves_beats_pending(self):
        intent_id = self.prepare_two_and_start()
        calls = []

        def reconcile(intent):
            self.assertEqual(intent["intent_id"], intent_id)
            self.assertEqual(self.store._review_submission_owner, (os.getpid(), threading.get_ident()))
            with self.store._write():
                calls.append(intent_id)
            return {"candidates_examined": 3, "match": None}

        with self.store.review_submission_lock():
            retired = self.store.retire_review_intent(intent_id, reconcile=reconcile, reconcile_delay=0)
        self.assertEqual(calls, [intent_id, intent_id])
        self.assertEqual(retired["state"], "retired")
        self.assertTrue(retired["retired_at"])
        evidence = retired["retirement_reconciliation"]
        self.assertEqual(evidence["delay_seconds"], 0)
        self.assertEqual([item["candidates_examined"] for item in evidence["observations"]], [3, 3])
        self.assertTrue(all(item["reconciled_at"] for item in evidence["observations"]))
        self.assertEqual(session_store.SessionStore(self.root).review_intent(intent_id), retired)
        self.assertEqual([item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]], [1, 2])
        prepared = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment(), "2": self.comment(line=12)}
        )
        self.assertEqual(prepared["state"], "prepared")
        self.assertNotEqual(prepared["intent_id"], intent_id)

    def test_retire_second_read_error_does_not_persist_retirement(self):
        intent_id = self.prepare_two_and_start()
        before = self.store.review_intent(intent_id)
        reconcile = mock.Mock(side_effect=[
            {"candidates_examined": 0, "match": None}, session_store.StoreError("read failed")
        ])
        with self.store.review_submission_lock(), self.assertRaisesRegex(session_store.StoreError, "read failed"):
            self.store.retire_review_intent(intent_id, reconcile=reconcile, reconcile_delay=0)
        self.assertEqual(reconcile.call_count, 2)
        self.assertEqual(self.store.review_intent(intent_id), before)

    def test_retire_review_refuses_stored_id_even_on_prepared_intent(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        intent_id = prepared["intent_id"]
        self.store.bind_review_id(intent_id, 17)
        reconcile = mock.Mock()
        with self.store.review_submission_lock(), self.assertRaisesRegex(
            session_store.Conflict, "has a stored review id; cannot retire"
        ):
            self.store.retire_review_intent(intent_id, reconcile=reconcile)
        reconcile.assert_not_called()
        self.assertEqual(self.store.review_intent(intent_id)["state"], "prepared")

    def test_review_id_binding_is_durable_unique_and_immutable(self):
        self.accept(1)
        first = self.store.prepare_review("COMMENT", "First", {"1": self.comment()})
        self.store.bind_review_id(first["intent_id"], 17)
        reopened = session_store.SessionStore(self.root)
        self.assertEqual(reopened.review_intent(first["intent_id"])["review_id"], 17)
        reopened.bind_review_id(first["intent_id"], 17)
        with self.assertRaisesRegex(session_store.Conflict, "already has review id 17"):
            reopened.bind_review_id(first["intent_id"], 18)
        with (
            reopened.review_submission_lock(),
            self.assertRaisesRegex(session_store.Conflict, "verify that review without reposting"),
        ):
            reopened.begin_submit_intent(first["intent_id"], posting_actor="reviewer", retry=True)
        reopened.land_intent(first["intent_id"], "https://example.test/reviews/17")
        self.accept(2)
        second = self.store.prepare_review("COMMENT", "Second", {"2": self.comment(line=12)})
        with self.assertRaisesRegex(session_store.Conflict, "already bound to intent"):
            self.store.bind_review_id(second["intent_id"], 17)
        self.assertIsNone(self.store.review_intent(second["intent_id"])["review_id"])
        self.store.bind_review_id(second["intent_id"], 18)

    def test_dismissed_intent_blocks_prepare_for_its_pending_beats(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        receipt = {"url": "https://example.test/reviews/17", "state": "DISMISSED", "review_id": 17}
        self.store.bind_review_id(prepared["intent_id"], 17)
        dismissed = self.store.record_dismissed_intent(prepared["intent_id"], receipt)
        self.assertEqual(dismissed["state"], "dismissed")
        self.assertIsNotNone(dismissed["dismissed_at"])
        self.assertIsNone(dismissed["failed_at"])
        self.assertEqual(self.store.record_dismissed_intent(prepared["intent_id"], receipt), dismissed)
        for replace in (False, True):
            with self.subTest(replace=replace), self.assertRaisesRegex(
                session_store.Conflict, "stop for supervised handling without reposting"
            ):
                self.store.prepare_review("COMMENT", "Another review", {"1": self.comment()}, replace=replace)
        self.assertEqual([item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]], [1])
        self.assertEqual(len(self.store.review_intents()), 1)

    def test_fail_intent_rolls_back_all_beats_and_intent_on_later_write_fault(self):
        intent_id = self.prepare_two_and_start()
        before = self.store.delivery_state()
        save = self.store._save_beat
        saved = []

        def fail_second(db, beat, *args, **kwargs):
            if beat["n"] == 2:
                raise OSError("disk full")
            saved.append(beat["n"])
            return save(db, beat, *args, **kwargs)

        with (
            mock.patch.object(self.store, "_save_beat", side_effect=fail_second),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            self.store.fail_intent(intent_id, "HTTP 403")
        self.assertEqual(saved, [1])
        self.assertEqual(self.store.review_intent(intent_id)["state"], "submitting")
        self.assertEqual(self.store.delivery_state(), before)
        self.assertEqual([item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]], [1, 2])
        self.assertEqual(self.store.reconcile()["failed_deliveries"], [])

    def test_fail_intent_refuses_changed_digest_without_partially_failing(self):
        intent_id = self.prepare_two_and_start()
        second = next(beat for beat in self.store.snapshot()[1] if beat["n"] == 2)
        self.store.put_beat(dict(second, claim="rewritten finding"))
        with self.assertRaisesRegex(session_store.Conflict, "content changed since review intent"):
            self.store.fail_intent(intent_id, "HTTP 403")
        self.assertEqual(self.store.review_intent(intent_id)["state"], "submitting")
        self.assertEqual([item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]], [1, 2])
        self.assertEqual(self.store.reconcile()["failed_deliveries"], [])

    def test_fail_intent_replay_refuses_a_changed_pinned_digest(self):
        intent_id = self.prepare_two_and_start()
        self.store.fail_intent(intent_id, "HTTP 403")
        second = next(beat for beat in self.store.snapshot()[1] if beat["n"] == 2)
        self.store.put_beat(dict(second, claim="rewritten after failure"))
        with self.assertRaisesRegex(session_store.Conflict, "content changed since review intent"):
            self.store.fail_intent(intent_id, "HTTP 403")
        self.assertEqual(self.store.review_intent(intent_id)["state"], "failed")

    def test_fail_intent_refuses_decided_beat_without_partially_failing(self):
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 2").fetchone()
            legacy = json.loads(row[0])
            legacy.pop("resolution_kind")
            db.execute("UPDATE beats SET body_json = ? WHERE n = 2", (json.dumps(legacy),))
        intent_id = self.prepare_two_and_start()
        decision = self.store.produce("decide-2", 2, "decide", "Handle this separately")
        self.store.ack(decision["seq"])
        before = self.store.snapshot()
        with self.assertRaisesRegex(session_store.Conflict, "beat 2 is decided, not accepted"):
            self.store.fail_intent(intent_id, "HTTP 403")
        self.assertEqual(self.store.review_intent(intent_id)["state"], "submitting")
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.store.reconcile()["failed_deliveries"], [])

    def test_direct_review_land_requires_a_landed_intent_for_the_same_beat_and_url(self):
        first = self.accept(1)
        url = "https://example.test/review/1"
        with self.assertRaisesRegex(session_store.Conflict, "land_intent / submit-review"):
            self.store.land(first["seq"], 1, url, "review")
        intent = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment()}
        )
        with self.assertRaisesRegex(session_store.Conflict, "land_intent / submit-review"):
            self.store.land(first["seq"], 1, url, "review")
        self.store.land_intent(intent["intent_id"], url)
        replay = self.store.land(first["seq"], 1, url, "review")
        self.assertEqual(replay["state"], "landed")
        self.assertEqual(replay["intent_id"], intent["intent_id"])
        with self.assertRaisesRegex(session_store.Conflict, "land_intent / submit-review"):
            self.store.land(first["seq"], 1, url + "-other", "review")
        second = self.accept(2)
        with self.assertRaisesRegex(session_store.Conflict, "land_intent / submit-review"):
            self.store.land(second["seq"], 2, url, "review")
        self.assertEqual(
            [item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]], [2]
        )

    def test_prepare_review_persists_intent_validates_anchors_and_writes_fixed_json(self):
        first = self.accept(1)
        second = self.accept(2)

        prepared = self.store.prepare_review(
            "REQUEST_CHANGES",
            "Review summary",
            {
                "1": self.comment(line=15, body="Near hunk snaps to 12."),
                "2": self.comment(line=99, path="outside.py", body="Folds into body."),
            },
        )

        self.assertEqual(prepared["event"], "REQUEST_CHANGES")
        self.assertEqual(prepared["state"], "prepared")
        self.assertEqual(prepared["comment_count"], 1)
        self.assertEqual(prepared["anchors_snapped"], 1)
        self.assertEqual(prepared["anchors_folded"], 1)
        self.assertEqual(
            [(item["beat_n"], item["action_seq"]) for item in prepared["beats"]],
            [(1, first["seq"]), (2, second["seq"])],
        )
        for item in prepared["beats"]:
            self.assertEqual(item["beat_revision"], 2)
            self.assertRegex(item["beat_sha256"], r"^[0-9a-f]{64}$")

        fixed_path = self.root / "review.fixed.json"
        self.assertEqual(prepared["payload_file"], str(fixed_path))
        disk_bytes = fixed_path.read_bytes()
        self.assertEqual(
            hashlib.sha256(disk_bytes).hexdigest(), prepared["payload_sha256"]
        )
        stored = self.store.review_intent(prepared["intent_id"], include_payload=True)
        self.assertEqual(stored["payload"], disk_bytes)

        payload = json.loads(disk_bytes.decode("utf-8"))
        marker = self.store.review_marker()
        self.assertEqual(payload["commit_id"], self.target["head_sha"])
        self.assertEqual(payload["event"], "REQUEST_CHANGES")
        self.assertEqual(
            payload["comments"],
            [{"path": "a.py", "line": 12, "side": "RIGHT", "body": "Near hunk snaps to 12."}],
        )
        self.assertTrue(payload["body"].startswith("Review summary\n\n`outside.py:99` Folds into body."))
        self.assertTrue(payload["body"].endswith("\n\n" + marker))

    def test_prepare_review_writes_preview_only_after_commit(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "First", {"1": self.comment()})
        preview = self.root / "review.fixed.json"
        original = preview.read_bytes()
        connect = self.store._connect

        def fail_commit():
            db = connect()
            proxy = mock.Mock(wraps=db)

            def execute(sql, *args):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("injected commit failure")
                return db.execute(sql, *args)

            proxy.execute.side_effect = execute
            return proxy

        with (
            mock.patch.object(self.store, "_connect", side_effect=fail_commit),
            mock.patch.object(session_store, "_atomic_write") as write,
            self.assertRaisesRegex(sqlite3.OperationalError, "injected commit failure"),
        ):
            self.store.prepare_review("COMMENT", "Replacement", {"1": self.comment()}, replace=True)
        write.assert_not_called()
        self.assertEqual(preview.read_bytes(), original)
        self.assertEqual(self.store.review_intents(), [self.store.review_intent(prepared["intent_id"])])
        self.assertEqual(self.store.review_intent(prepared["intent_id"])["state"], "prepared")

        atomic_write = session_store._atomic_write
        observed_states = []

        def check_commit(path, payload):
            with connected(str(self.root / "session.sqlite3")) as db:
                observed_states.extend(db.execute(
                    "SELECT state FROM review_intents ORDER BY rowid"
                ).fetchall())
            atomic_write(path, payload)

        with mock.patch.object(session_store, "_atomic_write", side_effect=check_commit):
            self.store.prepare_review("COMMENT", "Replacement", {"1": self.comment()}, replace=True)
        self.assertEqual(observed_states, [("replaced",), ("prepared",)])
        self.assertNotEqual(preview.read_bytes(), original)

    def test_prepare_review_preserves_submitting_preview_unless_missing(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        with self.store.review_submission_lock():
            self.store.begin_submit_intent(prepared["intent_id"], posting_actor="reviewer")
        preview = self.root / "review.fixed.json"
        payload = preview.read_bytes()
        for changed in (False, True):
            with self.subTest(changed=changed):
                if changed:
                    preview.write_bytes(payload.replace(b"Summary", b"Changed"))
                before = preview.stat()
                with mock.patch.object(session_store, "_atomic_write") as write:
                    replay = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
                self.assertEqual(replay["state"], "submitting")
                write.assert_not_called()
                self.assertEqual(preview.stat(), before)
        preview.unlink()
        self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        self.assertEqual(preview.read_bytes(), payload)
        preview.unlink()
        preview.symlink_to(self.root / "missing.json")
        self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        self.assertTrue(preview.is_symlink())

    def test_verify_intent_payload_file_refuses_unsafe_or_unbounded_files(self):
        self.accept(1)
        prepared = self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})
        preview = self.root / "review.fixed.json"
        payload = preview.read_bytes()
        other = self.root / "other.json"
        other.write_bytes(payload)
        for kind in ("symlink", "hardlink", "fifo", "oversized"):
            with self.subTest(kind=kind):
                preview.unlink()
                if kind == "symlink":
                    preview.symlink_to(other)
                elif kind == "hardlink":
                    os.link(other, preview)
                elif kind == "fifo":
                    os.mkfifo(preview)
                else:
                    preview.write_bytes(payload + b" " * 100_000)
                with self.assertRaises(session_store.Conflict):
                    self.store.verify_intent_payload_file(prepared["intent_id"])
        preview.write_bytes(payload)
        self.assertEqual(self.store.verify_intent_payload_file(prepared["intent_id"]), payload)

    def test_prepare_review_requires_exact_pending_accepted_beat_coverage(self):
        self.accept(1)
        self.accept(2)

        with self.assertRaisesRegex(
            session_store.Conflict, "missing beats 2"
        ):
            self.store.prepare_review("COMMENT", "Summary", {"1": self.comment()})

        with self.assertRaisesRegex(
            session_store.Conflict, "extra beats 3"
        ):
            self.store.prepare_review(
                "COMMENT",
                "Summary",
                {"1": self.comment(), "2": self.comment(line=12), "3": self.comment()},
            )

        with self.assertRaisesRegex(
            session_store.Conflict, "missing beats 2; extra beats 3"
        ):
            self.store.prepare_review(
                "COMMENT",
                "Summary",
                {"1": self.comment(), "3": self.comment()},
            )
        self.assertEqual(self.store.review_intents(), [])

    def test_prepare_review_covers_failed_review_deliveries_and_excludes_landed_ones(self):
        first = self.accept(1)
        prepared_one = self.store.prepare_review(
            "COMMENT", "Round one", {"1": self.comment()}
        )
        self.store.land_intent(prepared_one["intent_id"], "https://example.test/r/1")

        second = self.accept(2)
        self.store.fail(second["seq"], "rejected", "retry review")

        with self.assertRaisesRegex(session_store.Conflict, "extra beats 1"):
            self.store.prepare_review(
                "COMMENT", "Round two", {"1": self.comment(), "2": self.comment(line=12)}
            )

        prepared_two = self.store.prepare_review(
            "COMMENT", "Round two", {"2": self.comment(line=12)}
        )
        self.assertEqual(
            [(item["beat_n"], item["action_seq"]) for item in prepared_two["beats"]],
            [(2, second["seq"])],
        )
        self.assertNotEqual(first["seq"], second["seq"])

    def test_prepare_review_enforces_marker_neutralization_and_body_size_limit(self):
        self.accept(1)
        foreign = "<!-- underwrite-review:" + "0" * 32 + " -->"

        with self.assertRaisesRegex(
            session_store.StoreError, "conflicting delivery marker"
        ):
            self.store.prepare_review(
                "COMMENT", f"Summary\n\n{foreign}", {"1": self.comment()}
            )

        with self.assertRaisesRegex(session_store.StoreError, "65,536"):
            self.store.prepare_review(
                "COMMENT", "x" * 65_530, {"1": self.comment()}
            )

        folded = self.store.prepare_review(
            "COMMENT",
            "Summary",
            {"1": self.comment(path="outside.py", line=1, body=f"Quoted {foreign}")},
        )
        payload = json.loads(
            self.store.review_intent(folded["intent_id"], include_payload=True)["payload"].decode("utf-8")
        )
        self.assertNotIn(foreign, payload["body"])
        self.assertTrue(payload["body"].endswith(self.store.review_marker()))

    def test_prepare_review_idempotency_single_nonterminal_and_replace_rules(self):
        self.accept(1)
        first = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment()}
        )
        again = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment()}
        )
        self.assertEqual(again["intent_id"], first["intent_id"])
        self.assertEqual(len(self.store.review_intents()), 1)

        with self.assertRaisesRegex(session_store.Conflict, "pass --replace"):
            self.store.prepare_review(
                "APPROVE", "Summary", {"1": self.comment()}
            )

        replaced = self.store.prepare_review(
            "APPROVE", "Summary", {"1": self.comment()}, replace=True
        )
        self.assertNotEqual(replaced["intent_id"], first["intent_id"])
        self.assertEqual(
            self.store.review_intent(first["intent_id"])["state"], "replaced"
        )
        self.assertEqual(replaced["state"], "prepared")

        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute(
                "UPDATE review_intents SET state = 'submitting', submitting_at = '2026-01-01T00:00:00Z' "
                "WHERE intent_id = ?",
                (replaced["intent_id"],),
            )
        same_while_submitting = self.store.prepare_review(
            "APPROVE", "Summary", {"1": self.comment()}
        )
        self.assertEqual(same_while_submitting["intent_id"], replaced["intent_id"])
        self.assertEqual(same_while_submitting["state"], "submitting")

        with self.assertRaisesRegex(
            session_store.Conflict, "only a never-posted prepared intent can be replaced"
        ):
            self.store.prepare_review(
                "REQUEST_CHANGES", "Summary", {"1": self.comment()}, replace=True
            )

    def test_land_intent_lands_only_covered_beats_atomically_and_leaves_later_accepts_pending(self):
        self.accept(1)
        prepared = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment()}
        )
        later = self.accept(2)
        entry = {
            "state": "landed",
            "what": "beat 1 review",
            "where": "https://example.test/reviews/99",
        }

        landed = self.store.land_intent(
            prepared["intent_id"], "https://example.test/reviews/99", entry=entry
        )

        self.assertEqual(landed["state"], "landed")
        self.assertEqual(landed["review_url"], "https://example.test/reviews/99")
        self.assertEqual(len(landed["deliveries"]), 1)
        self.assertEqual(landed["deliveries"][0]["beat_n"], 1)

        idempotent = self.store.land_intent(
            prepared["intent_id"], "https://example.test/reviews/99", entry=entry
        )
        self.assertEqual(idempotent["state"], "landed")
        with self.assertRaisesRegex(session_store.Conflict, "already landed"):
            self.store.land_intent(
                prepared["intent_id"], "https://example.test/reviews/other"
            )

        session, beats = self.store.snapshot()
        by_n = {beat["n"]: beat for beat in beats}
        self.assertEqual(by_n[1]["landed"], "https://example.test/reviews/99")
        self.assertEqual(by_n[1]["delivery_kind"], "review")
        self.assertNotIn("landed", by_n[2])
        self.assertEqual(session["lands"], [entry])

        reconciled = self.store.reconcile()
        self.assertEqual(
            [(item["beat_n"], item["cause_seq"]) for item in reconciled["pending_deliveries"]],
            [(2, later["seq"])],
        )

    def test_land_intent_rolls_back_atomically_on_fault(self):
        self.accept(1)
        self.accept(2)
        prepared = self.store.prepare_review(
            "COMMENT",
            "Summary",
            {"1": self.comment(), "2": self.comment(line=12)},
        )

        with (
            mock.patch.object(
                self.store, "_save_session", side_effect=OSError("disk full")
            ),
            self.assertRaises(OSError),
        ):
            self.store.land_intent(
                prepared["intent_id"], "https://example.test/reviews/5"
            )

        self.assertEqual(
            self.store.review_intent(prepared["intent_id"])["state"], "prepared"
        )
        session, beats = self.store.snapshot()
        self.assertEqual(session.get("lands", []), [])
        for beat in beats:
            self.assertNotIn("landed", beat)
        self.assertEqual(
            [item["beat_n"] for item in self.store.reconcile()["pending_deliveries"]],
            [1, 2],
        )

    def assert_zero_beat_review_blocks_reprepare(self, intent_id):
        self.assert_unresolved_zero_beat_review(intent_id, self.store.review_intent(intent_id)["state"])
        for replace in (False, True):
            with self.subTest(replace=replace), self.assertRaisesRegex(
                session_store.Conflict, "stop for supervised handling without reposting"
            ):
                self.store.prepare_review("APPROVE", "Looks clean.", {}, replace=replace)
        self.assertEqual([item["intent_id"] for item in self.store.review_intents()], [intent_id])

    def test_dismissed_zero_beat_intent_blocks_identical_reprepare(self):
        intent_id = self.store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        self.store.bind_review_id(intent_id, 17)
        revision = self.store.delivery_state()["render_revision"]
        receipt = {
            "state": "DISMISSED", "review_id": 17, "url": "https://example.test/reviews/17",
        }
        self.store.record_dismissed_intent(intent_id, receipt)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.store.record_dismissed_intent(intent_id, receipt)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.assert_zero_beat_review_blocks_reprepare(intent_id)

    def test_orphaned_zero_beat_intent_blocks_identical_reprepare(self):
        intent_id = self.store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        self.store.bind_review_id(intent_id, 17)
        revision = self.store.delivery_state()["render_revision"]
        with self.store.review_submission_lock():
            for _ in range(2):
                self.store.orphan_review_intent(
                    intent_id, "cannot verify body", "https://example.test/reviews/17", "review_object"
                )
                self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.assert_zero_beat_review_blocks_reprepare(intent_id)

    def assert_unresolved_zero_beat_review(self, intent_id, state):
        projected = self.store.presentation_snapshot()[0]["review_intents"]
        self.assertEqual([(item["intent_id"], item["state"]) for item in projected], [(intent_id, state)])
        self.assertEqual(projected[0]["beats"], [])
        recovery = self.store.reconcile()
        self.assertEqual(recovery["review_intents"], projected)
        self.assertEqual(recovery["pending_deliveries"], [])
        self.assertEqual(recovery["failed_deliveries"], [])
        self.assertTrue(recovery["recovery"])
        self.assertTrue(self.store.delivery_state()["recovery"])

    def test_zero_beat_prepared_intent_needs_stored_id_before_recovery(self):
        intent_id = self.store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        self.assertEqual(self.store.presentation_snapshot()[0]["review_intents"], [])
        self.assertFalse(self.store.reconcile()["recovery"])
        self.assertFalse(self.store.delivery_state()["recovery"])
        self.store.bind_review_id(intent_id, 17)
        self.assert_unresolved_zero_beat_review(intent_id, "prepared")

    def test_zero_beat_submitting_and_retired_intents_remain_in_recovery_until_later_landing(self):
        intent_id = self.store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        with self.store.review_submission_lock():
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer")
            self.assert_unresolved_zero_beat_review(intent_id, "submitting")
            revision = self.store.delivery_state()["render_revision"]
            self.store.retire_review_intent(
                intent_id, reconcile=lambda _: {"candidates_examined": 0, "match": None},
                reconcile_delay=0,
            )
            self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.assert_unresolved_zero_beat_review(intent_id, "retired")
        replacement = self.store.prepare_review("APPROVE", "Looks clean.", {})
        self.store.land_intent(replacement["intent_id"], "https://example.test/reviews/18")
        self.assertEqual(self.store.presentation_snapshot()[0]["review_intents"], [])
        self.assertFalse(self.store.reconcile()["recovery"])
        self.assertFalse(self.store.delivery_state()["recovery"])

    def test_zero_beat_failed_intent_stays_in_recovery_until_later_zero_beat_landing(self):
        earlier = self.store.prepare_review("APPROVE", "Earlier approval.", {})
        self.store.land_intent(earlier["intent_id"], "https://example.test/reviews/16")
        intent_id = self.store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        with self.store.review_submission_lock():
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer")
        revision = self.store.delivery_state()["render_revision"]
        self.store.fail_intent(intent_id, "HTTP 403")
        self.assertGreater(self.store.delivery_state()["render_revision"], revision)
        self.assert_unresolved_zero_beat_review(intent_id, "failed")
        replacement = self.store.prepare_review("APPROVE", "Looks clean.", {})
        self.store.land_intent(replacement["intent_id"], "https://example.test/reviews/18")
        self.assertEqual(self.store.presentation_snapshot()[0]["review_intents"], [])
        self.assertFalse(self.store.reconcile()["recovery"])
        self.assertFalse(self.store.delivery_state()["recovery"])

    def test_zero_beat_review_prepare_submit_bind_and_land_advance_revision_once(self):
        revision = self.store.delivery_state()["render_revision"]
        prepared = self.store.prepare_review("APPROVE", "Looks clean.", {})
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.assertEqual(prepared["beats"], [])
        self.assertEqual(prepared["comment_count"], 0)
        intent_id = prepared["intent_id"]
        self.store.prepare_review("APPROVE", "Looks clean.", {})
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        with self.store.review_submission_lock():
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer")
            self.assertEqual(self.store.delivery_state()["render_revision"], revision + 2)
            self.store.begin_submit_intent(intent_id, posting_actor="reviewer", retry=True)
            self.assertEqual(self.store.delivery_state()["render_revision"], revision + 2)
        self.store.bind_review_id(intent_id, 17)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 3)
        self.store.bind_review_id(intent_id, 17)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 3)

        review_url = "https://example.test/reviews/clean"
        landed = self.store.land_intent(intent_id, review_url)
        self.assertEqual(landed["state"], "landed")
        self.assertEqual(landed["deliveries"], [])
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 4)
        self.assertEqual(self.store.snapshot()[0]["lands"], [{
            "state": "landed", "what": "GitHub review", "where": review_url,
        }])
        self.assertEqual(self.store.land_intent(intent_id, review_url), landed)
        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 4)
        self.assertEqual(len(self.store.snapshot()[0]["lands"]), 1)

    def test_zero_beat_landing_advances_revision_even_when_shared_entry_already_exists(self):
        review_url = "https://example.test/reviews/clean"
        earlier = self.store.prepare_review("APPROVE", "Looks clean.", {})
        self.store.land_intent(earlier["intent_id"], review_url)
        later = self.store.prepare_review("APPROVE", "Still clean.", {})
        revision = self.store.delivery_state()["render_revision"]

        self.store.land_intent(later["intent_id"], review_url)

        self.assertEqual(self.store.delivery_state()["render_revision"], revision + 1)
        self.assertEqual(len(self.store.snapshot()[0]["lands"]), 1)

    def test_land_intent_refuses_if_covered_beat_changed_after_prepare(self):
        self.accept(1)
        prepared = self.store.prepare_review(
            "COMMENT", "Summary", {"1": self.comment()}
        )
        changed = dict(self.store.snapshot()[1][0], claim="rewritten claim")
        self.store.put_beat(changed)

        with self.assertRaisesRegex(
            session_store.Conflict, "content changed since review intent"
        ):
            self.store.land_intent(
                prepared["intent_id"], "https://example.test/reviews/99"
            )
        self.assertEqual(
            self.store.review_intent(prepared["intent_id"])["state"], "prepared"
        )


if __name__ == "__main__":
    unittest.main()
