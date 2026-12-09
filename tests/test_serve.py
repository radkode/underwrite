#!/usr/bin/env python3
"""Tests for the server, which is the half of the tool that has state and threads.

    python3 -m unittest discover -s tests

Covers what a file on disk cannot show: that two clients cannot resolve one flag
two ways, that a beat is never left half-written, that a park wakes when someone
acts and not before, that a malformed request gets an answer instead of dropping
the connection, and that everything the page needs reaches it without asking.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "underwrite" / "scripts"


def load(stem):
    """Import a script whose filename is not a legal module name."""
    spec = importlib.util.spec_from_file_location(
        stem.replace("-", "_"), SCRIPTS / (stem + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


serve = load("serve")

FLAG = {
    "n": 1, "tier": "core", "state": "flag", "proof_kind": "read", "claim": "unpinned", "where": "a.py:1",
    "slots": {"what": "x", "proof": "a.py:1", "risk": "r", "fix": "pin it"},
}
CLEAN = {
    "n": 2, "tier": "core", "state": "clean", "proof_kind": "ran", "claim": "load-bearing", "where": "b.py:1",
    "slots": {"what": "x", "proof": "b.py:1"},
}
# a hunk on a.py:1, where FLAG anchors
FROZEN_DIFF = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-was\n+now\n"
REPORT_TARGET = {
    "version": 1,
    "kind": "github_pr",
    "repo": "acme/widget",
    "number": 7,
    "state": "closed",
    "merged_at": None,
    "base_sha": "a" * 40,
    "head_sha": "b" * 40,
    "head_repo_id": 123,
    "head_repo": "acme/widget",
    "head_ref": "feature",
    "merge_base_sha": "c" * 40,
    "changed_files": 1,
    "diff_sha256": hashlib.sha256(FROZEN_DIFF).hexdigest(),
    "diff_bytes": len(FROZEN_DIFF),
    "trusted_context_sha256": "e" * 64,
    "trusted_context_bytes": 3,
}
REVIEW_TARGET = {**REPORT_TARGET, "state": "open"}


class SessionTest(unittest.TestCase):
    """A session directory per test: beat 1 an open flag, beat 2 already clean."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "beats").mkdir()
        document = self.session_document()
        (self.root / "session.json").write_text(json.dumps(document), encoding="utf-8")
        if "target" in document:
            (self.root / "pr.diff").write_bytes(FROZEN_DIFF)
        for beat in (FLAG, CLEAN):
            self.put(beat)
        self.session = self.open_session()

    def session_document(self):
        return {
            "repo": "acme/widget",
            "cursor": 2,
            "audience": {"mode": "branch", "why": "the author owns the branch"},
        }

    def open_session(self):
        session = serve.Session(self.root, serve.rr().default_css())
        self.addCleanup(session.stop.set)
        return session

    def put(self, beat):
        self.path(beat["n"]).write_text(json.dumps(beat), encoding="utf-8")

    def path(self, n):
        return self.root / "beats" / ("%02d.json" % n)

    def beat(self, n):
        return json.loads(self.path(n).read_text(encoding="utf-8"))

    def decisions(self):
        log = self.root / "decisions.jsonl"
        if not log.exists():
            return []
        return [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]

    def apply_navigation(self, seq, cursor=None):
        """Apply the queued navigation as one absolute session transition."""
        session, _beats = self.session.store.snapshot()
        action = self.session.store.head()
        if cursor is None:
            direction = -1 if action["action"] == "back" else 1
            cursor = max(0, session.get("cursor", 0) + direction)
        session["cursor"] = cursor
        applied = self.session.store.apply(
            seq,
            {"kind": "navigation", "cursor": cursor},
            session=session,
        )
        self.session.store.export_json()
        return applied


class ResolvingAFlag(SessionTest):
    def test_accept_resolves_it_and_records_the_words(self):
        record = self.session.act(1, "accept", "yes, pin it")
        self.assertEqual(record["seq"], 1)
        self.assertEqual(self.beat(1)["state"], "accepted")
        self.assertEqual(self.beat(1)["call"], "yes, pin it")
        self.assertEqual(self.session.status["text"], "picking up your decision")

    def test_a_flag_resolves_only_once(self):
        self.session.act(1, "accept", "")
        with self.assertRaises(ValueError):
            self.session.act(1, "drop", "no", reason="wrong")
        self.assertEqual(self.beat(1)["state"], "accepted")
        self.assertEqual(self.session.seq, 1)
        self.assertEqual(len(self.decisions()), 1)

    def test_a_clean_beat_cannot_be_accepted(self):
        with self.assertRaises(ValueError):
            self.session.act(2, "accept", "")
        self.assertEqual(self.beat(2)["state"], "clean")

    def test_a_beat_that_does_not_exist_is_rejected(self):
        with self.assertRaises(ValueError):
            self.session.act(9, "accept", "")

    def test_a_note_records_words_without_resolving_anything(self):
        self.session.act(2, "note", "worth watching")
        self.assertEqual(self.beat(2)["state"], "clean")
        self.assertEqual(self.beat(2)["call"], "worth watching")

    def test_a_walk_action_touches_no_beat(self):
        before = self.path(1).read_bytes()
        self.session.act(None, "next", "")
        self.assertEqual(self.path(1).read_bytes(), before)
        self.assertEqual(self.decisions()[0]["action"], "next")


class Deciding(SessionTest):
    """The resolution whose recorded words complete the work."""

    def test_it_resolves_an_open_flag(self):
        self.session.act(1, "decide", "stays as is")
        self.assertEqual(self.beat(1)["state"], "decided")
        self.assertEqual(self.beat(1)["call"], "stays as is")

    def test_an_accepted_delivery_cannot_be_reclassified_as_a_decision(self):
        self.session.store.put_beat({**FLAG, "resolution_kind": "delivery"})
        self.session.act(1, "accept", "yes")
        with self.assertRaisesRegex(ValueError, "resolution_kind 'delivery'"):
            self.session.act(1, "decide", "stays as is")
        self.assertEqual(self.beat(1)["state"], "accepted")
        self.assertEqual(self.beat(1)["call"], "yes")

    def test_it_cannot_reopen_what_the_reviewer_dropped(self):
        self.session.act(1, "drop", "no", reason="wrong")
        with self.assertRaises(ValueError):
            self.session.act(1, "decide", "actually yes")
        self.assertEqual(self.beat(1)["state"], "dropped")

    def test_a_decided_beat_cannot_then_be_accepted(self):
        self.session.act(1, "decide", "stays as is")
        with self.assertRaises(ValueError):
            self.session.act(1, "accept", "")
        self.assertEqual(self.beat(1)["state"], "decided")

    def test_a_clean_beat_was_never_a_flag_to_decide(self):
        with self.assertRaises(ValueError):
            self.session.act(2, "decide", "x")
        self.assertEqual(self.beat(2)["state"], "clean")


class Concurrency(SessionTest):
    def test_two_clients_cannot_resolve_one_flag_two_ways(self):
        """Read, guard and write used to sit outside the lock, so both passed the
        guard: 101 of 200 rounds had accept and drop each return 200."""
        results, ready = {}, threading.Barrier(2)

        def go(action, i):
            ready.wait()
            try:
                results[i] = self.session.act(
                    1, action, "words", reason="wrong" if action == "drop" else None
                )
            except ValueError as err:
                results[i] = err

        threads = [threading.Thread(target=go, args=a) for a in (("accept", 0), ("drop", 1))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5.0)

        self.assertEqual(len([r for r in results.values() if isinstance(r, dict)]), 1)
        self.assertEqual(len([r for r in results.values() if isinstance(r, ValueError)]), 1)
        self.assertEqual(len(self.decisions()), 1)
        self.assertIn(self.beat(1)["state"], ("accepted", "dropped"))

    def test_concurrent_actions_get_consecutive_seqs(self):
        threads = [threading.Thread(target=self.session.act, args=(None, "next", ""))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5.0)
        self.assertEqual(sorted(r["seq"] for r in self.decisions()), list(range(1, 9)))


class Parking(SessionTest):
    def test_it_returns_the_oldest_unseen_action(self):
        for _ in range(3):
            self.session.act(None, "next", "")
        self.assertEqual(self.session.wait(0.1)["seq"], 1)
        self.apply_navigation(1)
        self.session.ack(1)
        self.assertEqual(self.session.wait(0.1)["seq"], 2)

    def test_it_waits_the_whole_timeout_when_nobody_acts(self):
        started = time.monotonic()
        self.assertIsNone(self.session.wait(0.2))
        self.assertGreaterEqual(time.monotonic() - started, 0.2)

    def test_an_idle_park_does_not_reread_the_action_log(self):
        with mock.patch.object(self.session, "records", wraps=self.session.records) as records:
            with mock.patch.object(serve, "WAIT_SLICE", 0.001):
                self.assertIsNone(self.session.wait(0.01))

        records.assert_not_called()

    def test_nobody_parked_means_nobody_is_listening(self):
        self.assertFalse(self.session.snapshot()["listening"])

    def test_a_parked_caller_is_visible_to_the_page(self):
        """The page used to infer this from the agent's own status text, which an agent
        that died mid-walk leaves standing, so a click went nowhere and looked broken."""
        seen = []
        waiter = threading.Thread(target=lambda: self.session.wait(5.0))
        waiter.start()
        for _ in range(100):
            if self.session.snapshot()["listening"]:
                seen.append(True)
                break
            time.sleep(0.01)
        self.session.act(None, "next", "")
        waiter.join(5.0)
        self.assertEqual(seen, [True])
        self.assertFalse(self.session.snapshot()["listening"])

    def test_a_park_that_times_out_stops_listening(self):
        self.session.wait(0.05)
        self.assertFalse(self.session.snapshot()["listening"])

    def test_an_already_satisfied_park_never_claims_to_listen(self):
        """seq is already ahead, so wait returns without parking at all."""
        self.session.act(None, "next", "")
        self.assertIsNotNone(self.session.wait(5.0))
        self.assertFalse(self.session.snapshot()["listening"])

    def test_it_wakes_as_soon_as_someone_acts(self):
        woke = []
        waiter = threading.Thread(target=lambda: woke.append(self.session.wait(5.0)))
        waiter.start()
        time.sleep(0.05)
        self.session.act(None, "next", "")
        waiter.join(5.0)
        self.assertEqual(woke[0]["action"], "next")


class Acknowledging(SessionTest):
    def test_a_new_session_persists_zero_before_accepting_actions(self):
        stored = json.loads((self.root / "ack.json").read_text(encoding="utf-8"))
        self.assertEqual(stored, {"version": 1, "handled_seq": 0})

    def test_an_unhandled_action_is_replayed_after_restart(self):
        self.session.act(None, "next", "")

        resumed = self.open_session()

        self.assertEqual(resumed.handled_seq, 0)
        self.assertEqual(resumed.wait(0.1)["seq"], 1)

    def test_an_acknowledgement_survives_restart(self):
        self.session.act(None, "next", "")
        self.apply_navigation(1)
        self.assertEqual(self.session.ack(1), {"handled_seq": 1})

        resumed = self.open_session()

        self.assertEqual(resumed.handled_seq, 1)
        self.assertIsNone(resumed.wait(0.05))

    def test_an_acknowledgement_does_not_change_rendered_content(self):
        self.session.act(None, "next", "")
        self.apply_navigation(1)
        revision = self.session.fingerprint()

        self.session.ack(1)

        self.assertEqual(self.session.fingerprint(), revision)

    def test_acknowledgements_cannot_skip_an_unhandled_action(self):
        self.session.act(None, "next", "")
        self.session.act(None, "skip", "")

        with self.assertRaises(ValueError):
            self.session.ack(2)

        self.apply_navigation(1)
        self.assertEqual(self.session.ack(1), {"handled_seq": 1})
        self.apply_navigation(2)
        self.assertEqual(self.session.ack(2), {"handled_seq": 2})

    def test_an_unapplied_navigation_cannot_be_acknowledged(self):
        self.session.act(None, "next", "")

        with self.assertRaisesRegex(ValueError, "has not been applied"):
            self.session.ack(1)

        self.assertEqual(self.session.handled_seq, 0)

    def test_retrying_the_latest_acknowledgement_is_idempotent(self):
        self.session.act(None, "next", "")
        self.apply_navigation(1)
        self.session.ack(1)

        self.assertEqual(self.session.ack(1), {"handled_seq": 1})

    def test_a_late_retry_cannot_regress_the_cursor(self):
        self.session.act(None, "next", "")
        self.session.act(None, "skip", "")
        self.apply_navigation(1)
        self.session.ack(1)
        self.apply_navigation(2)
        self.session.ack(2)

        self.assertEqual(self.session.ack(1), {"handled_seq": 2})

    def test_an_acknowledgement_cannot_name_an_unproduced_action(self):
        with self.assertRaises(ValueError):
            self.session.ack(1)

    def test_snapshot_names_the_action_and_handled_cursors_once(self):
        self.session.act(None, "next", "")

        snapshot = self.session.snapshot()
        self.assertEqual(snapshot["seq"], 1)
        self.assertEqual(snapshot["handled_seq"], 0)
        self.assertNotIn("produced_seq", snapshot)


class LettingGo(SessionTest):
    """A park used to hold its slot for the full 900s after the client vanished, so
    `listening` lied and one packet bought a thread for a quarter of an hour."""

    def test_a_park_ends_when_the_client_is_gone(self):
        started = time.monotonic()
        self.assertIsNone(self.session.wait(30.0, gone=lambda: True))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_it_stops_listening_once_the_client_is_gone(self):
        self.session.wait(30.0, gone=lambda: True)
        self.assertFalse(self.session.snapshot()["listening"])

    def test_a_live_client_still_waits_the_whole_timeout(self):
        started = time.monotonic()
        self.assertIsNone(self.session.wait(0.3, gone=lambda: False))
        self.assertGreaterEqual(time.monotonic() - started, 0.3)

    def test_an_action_still_wins_over_the_liveness_check(self):
        woke = []
        waiter = threading.Thread(
            target=lambda: woke.append(self.session.wait(30.0, gone=lambda: False)))
        waiter.start()
        time.sleep(0.05)
        self.session.act(None, "next", "")
        waiter.join(10.0)
        self.assertEqual(woke[0]["action"], "next")


class StatusSize(SessionTest):
    def test_a_long_status_text_is_capped(self):
        """Every subscriber keeps a copy of each event in an unbounded queue."""
        stored = self.session.set_status({"phase": "working", "text": "x" * 60000})
        self.assertEqual(len(stored["text"]), serve.MAX_STATUS_TEXT)


class Publishing(SessionTest):
    def test_concurrent_publishers_deliver_snapshots_in_capture_order(self):
        channel = self.session.subscribe()
        gate = threading.Condition()
        snapshot_calls = 0
        lock_attempts = 0

        class ObservedLock:
            def __init__(inner_self):
                inner_self.lock = threading.Lock()

            def __enter__(inner_self):
                nonlocal lock_attempts
                with gate:
                    lock_attempts += 1
                    gate.notify_all()
                inner_self.lock.acquire()

            def __exit__(inner_self, *_args):
                inner_self.lock.release()

        def snapshot():
            nonlocal snapshot_calls
            with gate:
                snapshot_calls += 1
                captured = snapshot_calls
                gate.notify_all()
                if captured == 1:
                    gate.wait_for(
                        lambda: snapshot_calls >= 2 or lock_attempts >= 2,
                        timeout=2,
                    )
            return {"seq": captured}

        self.session.lock = ObservedLock()
        self.session.snapshot = snapshot
        first = threading.Thread(target=self.session.publish)
        second = threading.Thread(target=self.session.publish)
        first.start()
        with gate:
            self.assertTrue(gate.wait_for(lambda: snapshot_calls == 1, timeout=2))
        second.start()
        first.join(2)
        second.join(2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual([channel.get()["seq"], channel.get()["seq"]], [1, 2])


class Watching(SessionTest):
    """The watcher makes a transaction from another process reach the live page.

    Driven a reading at a time rather than by a thread and a sleep, because the loop
    has no baseline until its first reading lands. A test that raced that tick saw no
    event, and could not tell that apart from a watcher that was broken.
    """

    def setUp(self):
        super().setUp()
        self.channel = self.session.subscribe()

    def readings(self, *between):
        """Take a baseline reading, then one more after each callable runs.

        The loop asks `stop.wait` whether to keep going, so standing in for it is what
        turns an interval into a step. The real body runs untouched.
        """
        steps, taken = list(between), 0

        def wait(_interval):
            nonlocal taken
            taken += 1
            if taken == 1:
                return False
            if not steps:
                return True
            steps.pop(0)()
            return False

        self.session.stop.wait = wait
        try:
            self.session.watch()
        finally:
            del self.session.stop.wait

    def test_a_beat_committed_through_another_connection_reaches_the_page(self):
        other = serve.SessionStore(self.root)
        self.readings(lambda: other.put_beat(dict(FLAG, claim="updated claim")))
        self.assertEqual(self.channel.get_nowait()["rev"], self.session.fingerprint())

    def test_a_reading_that_matches_the_last_one_publishes_nothing(self):
        """A watcher that published every time it looked would swap the body out from
        under the reviewer twice a second."""
        self.readings(lambda: None)
        self.assertTrue(self.channel.empty())

    def test_an_action_committed_through_another_connection_reaches_the_page(self):
        other = serve.SessionStore(self.root)
        self.readings(lambda: other.produce("external-action", None, "next", ""))
        self.assertEqual(self.channel.get_nowait()["seq"], 1)

    def test_an_apply_that_changes_nothing_else_still_reaches_the_page(self):
        """A navigation apply can leave the body and every beat alone, so the only thing
        that moves is the head's state, and the held pill reads it."""
        other = serve.SessionStore(self.root)
        action = other.produce("external-next", None, "next", "")
        session = other.snapshot()[0]
        result = {"kind": "walk", "current_beat": 1}
        self.readings(lambda: other.apply(action["seq"], result, session=session))
        self.assertEqual(self.channel.get_nowait()["head_state"], "applied")


class ThePartialPage(Watching):
    """A walk that stops before Phase 4 used to leave a directory nobody could read."""

    def page(self):
        return (self.root / "report.partial.html").read_text(encoding="utf-8")

    def test_serving_a_session_leaves_a_page_before_any_beat_is_resolved(self):
        self.readings()

        page = self.page()
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertIn('name="viewport"', page)

    def test_the_page_left_behind_carries_no_control_that_needs_this_server(self):
        self.readings()

        page = self.page()
        self.assertNotIn("<script", page)
        self.assertNotIn('class="acts"', page)

    def test_a_beat_committed_through_another_connection_reaches_the_file(self):
        other = serve.SessionStore(self.root)
        self.readings(lambda: other.put_beat(dict(FLAG, claim="written by the agent")))

        self.assertIn("written by the agent", self.page())

    def test_a_renderer_failure_neither_kills_the_watcher_nor_hides_the_change(self):
        broken = lambda: (_ for _ in ()).throw(RuntimeError("renderer is broken"))
        self.session.load = broken
        other = serve.SessionStore(self.root)

        self.readings(lambda: other.produce("external-action", None, "next", ""))

        self.assertEqual(self.channel.get_nowait()["seq"], 1)
        self.assertFalse((self.root / "report.partial.html").exists())


class HotReload(SessionTest):
    """Editing the renderer mid-session used to do nothing while the CSS reloaded on
    every request, which is a confusing pair of rules to hold in your head at once."""

    def setUp(self):
        super().setUp()
        self.file = self.root / "render.py"
        # LIFO, so RENDERER is the real one again before the cache is cleared and the
        # next test to render reloads it.
        self.addCleanup(self.forget)
        patcher = mock.patch.object(serve, "RENDERER", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.forget()

    def forget(self):
        serve._renderer = serve._renderer_mtime = None

    def test_an_untouched_renderer_is_not_re_executed(self):
        self.file.write_text("VALUE = 1\n", encoding="utf-8")
        first = serve.rr()
        self.assertEqual(first.VALUE, 1)
        self.assertIs(serve.rr(), first)

    def test_an_edit_takes_effect_without_a_restart(self):
        self.file.write_text("VALUE = 1\n", encoding="utf-8")
        serve.rr()
        self.file.write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(serve.rr().VALUE, 2)

    def test_an_edit_that_moves_neither_the_mtime_nor_the_size_still_lands(self):
        """Two same-length edits inside one second are ordinary while iterating on the
        tool itself, and stat alone cannot tell them apart."""
        self.file.write_text("VALUE = 1\n", encoding="utf-8")
        was = self.file.stat()
        serve.rr()
        self.file.write_text("VALUE = 2\n", encoding="utf-8")
        os.utime(self.file, ns=(was.st_atime_ns, was.st_mtime_ns))
        self.assertEqual(self.file.stat().st_mtime_ns, was.st_mtime_ns)
        self.assertEqual(serve.rr().VALUE, 2)


class PathParsing(unittest.TestCase):
    """The route comes off the raw path by hand and decides what a request reaches."""

    def handler(self, path):
        handler = serve.Handler.__new__(serve.Handler)
        handler.path = path
        return handler

    def test_a_query_string_does_not_become_part_of_the_route(self):
        self.assertEqual(self.handler("/await?after=3").route(), "/await")

    def test_a_trailing_slash_is_the_same_route(self):
        self.assertEqual(self.handler("/state/").route(), "/state")

    def test_the_root_survives_being_stripped(self):
        self.assertEqual(self.handler("/").route(), "/")


class Served(SessionTest):
    """A live server on an ephemeral port, plus the three ways to talk to it."""

    def setUp(self):
        super().setUp()
        handler = type("Handler", (serve.Handler,), {"session": self.session})
        self.httpd = serve.Server(("127.0.0.1", 0), handler)
        # Poll faster than the 0.5s default purely so teardown does not dominate the
        # suite: shutdown() waits for serve_forever to come round again.
        thread = threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5.0)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port

    def post(self, route, body):
        if route == "/act" and isinstance(body, dict):
            body = {
                "session_id": self.session.snapshot()["session_id"],
                **body,
            }
            if "id" not in body:
                body = {**body, "id": str(uuid.uuid4())}
        request = urllib.request.Request(
            self.url + route, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read().decode()

    def get(self, route):
        try:
            with urllib.request.urlopen(self.url + route, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read().decode()

    def raw(self, request):
        """Shapes urllib will not send, like a Content-Length that is not a number."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            sock.sendall(request.encode())
            return sock.recv(4096).decode(errors="replace").split("\r\n")[0]
        finally:
            sock.close()


class Requests(Served):
    def test_state_exposes_the_durable_session_identity(self):
        state = json.loads(self.get("/state")[1])

        self.assertEqual(state["session_id"], self.session.snapshot()["session_id"])

    def test_state_names_the_head_action_so_the_page_can_tell_it_is_between_beats(self):
        idle = json.loads(self.get("/state")[1])
        self.assertIsNone(idle["head_kind"])
        self.assertIsNone(idle["head_state"])
        self.post("/act", {"n": None, "action": "next", "note": ""})
        queued = json.loads(self.get("/state")[1])
        self.assertEqual((queued["head_kind"], queued["head_state"]), ("next", "produced"))
        self.apply_navigation(1)
        applied = json.loads(self.get("/state")[1])
        self.assertEqual((applied["head_kind"], applied["head_state"]), ("next", "applied"))

    def test_an_accept_over_http_resolves_the_flag(self):
        status, body = self.post("/act", {"n": 1, "action": "accept", "note": "yes"})
        action = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(action["seq"], 1)
        self.assertEqual(set(action), set(serve.ACTION_FIELDS))
        self.assertEqual(action["state"], "applied")
        self.assertEqual(action["result"]["state"], "accepted")
        self.assertEqual(self.decisions()[0]["action_id"], action["id"])
        self.assertEqual(self.beat(1)["state"], "accepted")

    def test_a_decide_over_http_resolves_the_flag(self):
        status, _body = self.post("/act", {"n": 1, "action": "decide", "note": "as is"})
        self.assertEqual(status, 200)
        self.assertEqual(self.beat(1)["state"], "decided")

    def test_an_ack_over_http_advances_the_handled_cursor(self):
        self.session.act(None, "next", "")
        self.apply_navigation(1)

        status, body = self.post("/ack", {"seq": 1})

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"handled_seq": 1})
        self.assertEqual(json.loads(self.get("/state")[1])["handled_seq"], 1)

    def test_an_ack_cannot_skip_the_oldest_unhandled_action(self):
        self.session.act(None, "next", "")
        self.session.act(None, "skip", "")

        status, body = self.post("/ack", {"seq": 2})

        self.assertEqual(status, 409)
        self.assertIn("action 1 is at the head", body)

    def test_an_unapplied_navigation_cannot_be_acknowledged(self):
        self.session.act(None, "next", "")

        status, body = self.post("/ack", {"seq": 1})

        self.assertEqual(status, 409)
        self.assertIn("has not been applied", body)

    def test_an_ack_requires_a_non_negative_integer(self):
        self.session.act(None, "next", "")
        for seq in (None, True, "1", 1.5, -1):
            with self.subTest(seq=seq):
                status, body = self.post("/ack", {"seq": seq})
                self.assertEqual(status, 400)
                self.assertIn("seq must be a non-negative integer", body)

    def test_a_content_length_that_is_not_a_number_answers_400(self):
        self.assertIn("400", self.raw(
            "POST /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\n\r\n"))

    def test_a_json_body_that_is_not_an_object_answers_400(self):
        for route in ("/status", "/act", "/ack"):
            with self.subTest(route=route):
                self.assertEqual(self.post(route, [])[0], 400)

    def test_a_negative_content_length_answers_400(self):
        """It slipped past a ceiling-only guard, and read(-1) then drained until the
        client felt like closing, after which the request ran anyway."""
        self.assertIn("400", self.raw(
            "POST /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -1\r\n\r\n"))

    def test_an_oversized_body_answers_413(self):
        self.assertIn("413", self.raw(
            "POST /act HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n\r\n"
            % (serve.MAX_BODY + 1)))

    def test_an_unknown_action_answers_400(self):
        status, body = self.post("/act", {"action": "bogus"})
        self.assertEqual(status, 400)
        self.assertIn("action must be one of", body)

    def test_an_action_requires_a_stable_nonempty_id(self):
        for action_id in (None, "", "   "):
            with self.subTest(action_id=action_id):
                status, body = self.post(
                    "/act", {"id": action_id, "action": "next"}
                )
                self.assertEqual(status, 400)
                self.assertIn("id must be non-empty text", body)

    def test_an_action_with_no_id_answers_400(self):
        payload = json.dumps({"action": "next"})
        answer = self.raw(
            "POST /act HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n{payload}"
        )

        self.assertIn("400", answer)
        self.assertEqual(self.session.seq, 0)

    def test_an_action_with_no_session_identity_answers_400(self):
        payload = json.dumps({"id": "missing-session", "action": "next"})
        answer = self.raw(
            "POST /act HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n{payload}"
        )

        self.assertIn("400", answer)
        self.assertEqual(self.session.seq, 0)

    def test_an_action_for_another_session_is_refused(self):
        status, body = self.post(
            "/act",
            {"session_id": "another-session", "action": "next"},
        )

        self.assertEqual(status, 409)
        self.assertIn("session identity does not match", body)
        self.assertEqual(self.session.seq, 0)

    def test_retrying_the_same_action_id_returns_the_same_action(self):
        payload = {"id": "retry-accept", "n": 1, "action": "accept", "note": "yes"}

        first = self.post("/act", payload)
        second = self.post("/act", payload)

        self.assertEqual(first, second)
        self.assertEqual(first[0], 200)
        self.assertEqual(len(self.decisions()), 1)

    def test_a_500_after_commit_is_safe_to_retry_with_the_same_id(self):
        payload = {"id": "retry-after-export", "n": 1, "action": "accept", "note": "yes"}
        original = self.session.store.export_json
        calls = []

        def flaky_export():
            calls.append(True)
            if len(calls) == 1:
                raise OSError("projection failed")
            return original()

        with mock.patch.object(self.session.store, "export_json", side_effect=flaky_export):
            first = self.post("/act", payload)
            second = self.post("/act", payload)

        self.assertEqual(first[0], 500)
        self.assertEqual(second[0], 200)
        self.assertEqual(json.loads(second[1])["seq"], 1)
        self.assertEqual(len(self.decisions()), 1)

    def test_reusing_an_action_id_for_different_input_answers_409(self):
        first = {"id": "conflicting-id", "n": 1, "action": "accept", "note": "yes"}
        self.assertEqual(self.post("/act", first)[0], 200)

        status, body = self.post("/act", {**first, "note": "different"})

        self.assertEqual(status, 409)
        self.assertIn("names a different action", body)

    def test_resolving_an_already_resolved_beat_answers_409(self):
        self.assertEqual(self.post("/act", {"n": 1, "action": "drop", "note": "no", "reason": "wrong"})[0], 200)

        status, body = self.post("/act", {"n": 1, "action": "accept"})

        self.assertEqual(status, 409)
        self.assertIn("cannot become accepted", body)

    def test_a_drop_without_a_reason_answers_400_naming_the_four(self):
        status, body = self.post("/act", {"n": 1, "action": "drop", "note": "no"})
        self.assertEqual(status, 400)
        self.assertIn("wrong, intentional, not-worth-it, pre-existing", body)
        self.assertEqual(self.beat(1)["state"], "flag")

    def test_a_drop_without_words_answers_400(self):
        status, body = self.post("/act", {"n": 1, "action": "drop", "reason": "wrong"})
        self.assertEqual(status, 400)
        self.assertIn("say why in your words", body)

    def test_a_reason_that_is_not_text_answers_400(self):
        status, body = self.post(
            "/act", {"n": 1, "action": "drop", "note": "no", "reason": 3}
        )
        self.assertEqual(status, 400)
        self.assertIn("reason must be text", body)

    def test_a_drop_carries_its_reason_to_the_beat_and_the_page(self):
        status, _ = self.post(
            "/act",
            {"n": 1, "action": "drop", "note": "predates the PR", "reason": "pre-existing"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.beat(1)["state"], "dropped")
        self.assertEqual(self.beat(1)["reason"], "pre-existing")
        self.assertIn("Dropped as pre-existing · item 1", self.get("/fragment")[1])

    def test_a_beat_number_that_is_not_a_number_answers_400(self):
        for value in ("abc", True, 1.5, [], {}):
            with self.subTest(value=value):
                self.assertEqual(
                    self.post("/act", {"n": value, "action": "accept"})[0], 400
                )

    def test_a_note_that_is_not_text_answers_400(self):
        for value in (True, 1, [], {}):
            with self.subTest(value=value):
                status, body = self.post(
                    "/act", {"n": 1, "action": "accept", "note": value}
                )
                self.assertEqual(status, 400)
                self.assertIn("note must be text", body)

    def test_a_beat_that_does_not_exist_answers_400(self):
        status, body = self.post("/act", {"n": 99, "action": "accept"})
        self.assertEqual(status, 400)
        self.assertIn("no beat 99", body)

    def test_status_round_trips(self):
        status, body = self.post("/status", {"phase": "parked", "text": "waiting on you"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["phase"], "parked")
        self.assertEqual(json.loads(self.get("/state")[1])["status"]["phase"], "parked")

    def test_status_rejects_invalid_fields(self):
        for payload in (
            {"phase": 42, "text": "waiting"},
            {"phase": "unknown", "text": "waiting"},
            {"phase": "parked", "text": 42},
        ):
            with self.subTest(payload=payload):
                status, body = self.post("/status", payload)
                self.assertEqual(status, 400)
                self.assertTrue(body)

    def test_the_live_page_offers_branch_implementation_through_accept(self):
        status, page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn('data-action="accept">Implement</button>', page)

    def test_the_live_page_asks_why_beside_drop(self):
        status, page = self.get("/")
        self.assertEqual(status, 200)
        row = page.split('data-acts="1"')[1].split('<span class="acts-else">')[0]
        self.assertIn('data-action="drop">Drop</button></span><span class="acts-why"', row)
        for reason in ("wrong", "intentional", "not-worth-it", "pre-existing"):
            self.assertIn(f'data-reason="{reason}"', row)

    def test_the_live_page_offers_the_explicit_decision_action(self):
        self.session.store.put_beat({**FLAG, "resolution_kind": "decision"})

        status, page = self.get("/")

        self.assertEqual(status, 200)
        self.assertIn('data-action="decide">Record decision</button>', page)
        self.assertNotIn('data-action="accept"', page)

    def test_state_reports_the_beats_it_found(self):
        self.assertEqual(json.loads(self.get("/state")[1])["beats"], 2)

    def test_an_unknown_route_answers_404(self):
        self.assertEqual(self.get("/nope")[0], 404)

    def test_a_traversing_path_answers_404_without_opening_anything(self):
        self.assertEqual(self.get("/../../../etc/passwd")[0], 404)


class ReviewerQuestions(Served):
    def cli(self, *args, envelope=None):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "sessionctl.py"), *map(str, args)],
            input=json.dumps(envelope) if envelope is not None else None,
            capture_output=True, text=True,
        )

    def test_http_question_cli_answer_and_final_report_preserve_the_review(self):
        self.session.act(1, "note", "Keep this observation.")
        self.session.ack(1)
        before = self.session.store.snapshot()
        question = "Is this proven?"
        answer = "No. The runtime behavior is not proven."
        evidence = "Static inspection of a.py:1 only; no test was run."

        status, body = self.post(
            "/act", {"n": 1, "action": "question", "note": question}
        )
        self.assertEqual(status, 200, body)
        produced = json.loads(body)
        self.assertEqual(produced["state"], "produced")
        self.assertIsNone(produced["result"])
        self.assertEqual(self.session.status["text"], "answering your question")
        self.assertEqual(json.loads(self.get("/await")[1]), produced)
        pending = self.get("/fragment")[1]
        self.assertIn(question, pending)
        self.assertIn("1 decision owed", pending)
        self.assertEqual(self.session.store.snapshot(), before)
        self.assertEqual(self.post("/ack", {"seq": produced["seq"]})[0], 409)

        result = {"kind": "question", "answer": answer, "evidence": evidence}
        done = self.cli("apply", self.root, produced["seq"], envelope={"result": result})
        self.assertEqual(done.returncode, 0, done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(receipt["result"], result)
        self.assertEqual(receipt["note"], question)
        self.assertEqual(json.loads(self.get("/await")[1])["result"], result)
        self.assertEqual(self.open_session().wait(0)["result"], result)
        self.assertEqual(self.post("/ack", {"seq": produced["seq"]})[0], 200)
        self.assertEqual(self.session.store.snapshot(), before)
        self.assertIsNone(self.session.store.head())

        for route in ("/", "/fragment"):
            page_status, page = self.get(route)
            self.assertEqual(page_status, 200)
            for text in (question, answer, evidence, "Keep this observation.", "1 decision owed"):
                self.assertIn(text, page)
        rendered = subprocess.run(
            [sys.executable, str(SCRIPTS / "render-report.py"), str(self.root),
             "--final", "--standalone"],
            capture_output=True, text=True,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        final_page = (self.root / "report.html").read_text(encoding="utf-8")
        for text in (question, answer, evidence):
            self.assertIn(text, final_page)
            self.assertIn(text, rendered.stderr)
        self.assertIn("1 decision owed", rendered.stderr)
        self.assertNotIn("data-action=", final_page)

    def test_retry_and_server_reopen_keep_one_unanswered_question(self):
        payload = {"id": "retry-question", "n": 2, "action": "question", "note": "What proves this?"}

        first = self.post("/act", payload)
        second = self.post("/act", payload)

        self.assertEqual(first, second)
        self.assertEqual(first[0], 200)
        record = json.loads(first[1])
        self.assertEqual(self.open_session().wait(0)["action_id"], record["id"])
        self.assertEqual(len(self.decisions()), 1)
        _session, beats = self.session.store.presentation_snapshot()
        self.assertEqual(beats[1]["questions"], [{
            "seq": 1, "question": payload["note"], "state": "produced",
            "answer": None, "evidence": None,
        }])
        self.assertEqual(
            self.post("/act", {**payload, "note": "Another question"})[0], 409
        )
        self.assertEqual(self.beat(2)["state"], "clean")
        self.assertNotIn("call", self.beat(2))

    def test_empty_or_unanchored_questions_are_rejected(self):
        for note, n in (("", 1), ("   ", 1), ("Why?", None), ("Why?", 99)):
            with self.subTest(note=note, n=n):
                status, body = self.post(
                    "/act", {"n": n, "action": "question", "note": note}
                )
                self.assertEqual(status, 400, body)
        self.assertEqual(self.session.seq, 0)

    def test_cli_rejects_an_incomplete_answer_and_question_navigation(self):
        self.post("/act", {"n": 1, "action": "question", "note": "Is this proven?"})
        before = self.session.store.snapshot()
        for envelope in (
            {"result": {"kind": "question", "answer": "", "evidence": "a.py:1"}},
            {"result": {"kind": "question", "answer": "Not proven.", "evidence": ""}},
            {"result": {"kind": "question", "answer": "Not proven.", "evidence": "a.py:1"},
             "session": before[0]},
            {"result": {"kind": "question", "answer": "Not proven.", "evidence": "a.py:1"},
             "beats": [before[1][0]]},
        ):
            with self.subTest(envelope=envelope):
                done = self.cli("apply", self.root, 1, envelope=envelope)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertEqual(self.session.store.head()["state"], "produced")
                self.assertEqual(self.session.store.snapshot(), before)


class ReviewRequests(Served):
    def session_document(self):
        return {
            "repo": "acme/widget",
            "cursor": 2,
            "audience": {
                "mode": "review",
                "why": "the frozen PR is open",
            },
            "target": REVIEW_TARGET,
        }

    def test_the_live_page_offers_review_inclusion_through_accept(self):
        status, page = self.get("/")

        self.assertEqual(status, 200)
        self.assertIn('data-action="accept">Include in review</button>', page)

    def test_line_question_survives_fragment_and_saved_report(self):
        self.session.store.put_beat(dict(FLAG, diff=["-was", "+now"]))
        status, page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn('data-quote="a.py:1 (before): "', page)
        question = "a.py:1 (head): Why change the default?"
        status, body = self.post("/act", {"n": 1, "action": "question", "note": question})
        self.assertEqual(status, 200, body)
        seq = json.loads(body)["seq"]
        self.session.store.apply(seq, {"kind": "question", "answer": "The old value expired.",
                                       "evidence": "Read the frozen head."})
        self.session.ack(seq)
        self.session.snapshot_page()
        live = self.get("/fragment")[1]
        saved = (self.root / serve.PARTIAL_PAGE).read_text()
        for html in (live, saved):
            self.assertEqual(html.count(question), 1)
            self.assertLess(html.index("Head 1"), html.index(question))
            self.assertLess(html.index("The old value expired."), html.index('<dt class="fix">'))
        self.assertNotIn("data-quote=", saved)


class ReportRequests(Served):
    def session_document(self):
        return {
            "repo": "acme/widget",
            "cursor": 2,
            "audience": {
                "mode": "report",
                "why": "the frozen PR is not open",
            },
            "target": REPORT_TARGET,
        }

    def test_report_accept_is_terminal_over_http(self):
        page_status, page = self.get("/")
        action_status, body = self.post(
            "/act", {"n": 1, "action": "accept", "note": "include it"}
        )
        action = json.loads(body)

        self.assertEqual(page_status, 200)
        self.assertIn('data-action="accept">Include in report</button>', page)
        self.assertIn("Outcome: report only", page)
        self.assertEqual(action_status, 200)
        self.assertEqual(action["result"]["delivery"], "none")
        self.assertIn("Included in report", self.get("/fragment")[1])
        ack_status, ack_body = self.post("/ack", {"seq": action["seq"]})
        self.assertEqual(ack_status, 200)
        self.assertEqual(json.loads(ack_body), {"handled_seq": 1})
        self.assertFalse(self.session.store.reconcile()["recovery"])

    def test_a_frozen_diff_that_went_missing_refuses_to_serve(self):
        (self.root / "pr.diff").unlink()

        with self.assertRaisesRegex(ValueError, "pr.diff is missing"):
            serve.Session(self.root, serve.rr().default_css())

    def test_unproven_report_finding_cannot_be_included_over_http(self):
        invalid = self.session.store.snapshot()[1][0]
        invalid["slots"]["proof"] = "trust me"
        self.session.store.put_beat(invalid)

        page_status, page = self.get("/")
        action_status, body = self.post(
            "/act", {"n": 1, "action": "accept", "note": "include it"}
        )

        self.assertEqual(page_status, 200)
        self.assertIn("Complete finding evidence before inclusion", page)
        self.assertNotIn('data-action="accept">Include in report</button>', page)
        self.assertEqual(action_status, 409)
        self.assertIn("requires a shippable beat", body)
        self.assertEqual(self.beat(1)["state"], "flag")

    def test_question_answer_preserves_an_accepted_no_exec_finding(self):
        self.post("/act", {"n": 1, "action": "accept", "note": "include it"})
        self.post("/ack", {"seq": 1})
        before = self.session.store.snapshot()
        policy = before[0]["execution_policy"]
        self.assertEqual(policy["mode"], "no_exec")
        status, body = self.post(
            "/act", {"n": 1, "action": "question", "note": "Did a test prove this?"}
        )
        self.assertEqual(status, 200, body)
        result = {
            "kind": "question", "answer": "No runtime test was run.",
            "evidence": "Static a.py:1 inspection only.",
        }
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "sessionctl.py"), "apply", str(self.root), "2"],
            input=json.dumps({"result": result}), capture_output=True, text=True,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.post("/ack", {"seq": 2})[0], 200)
        self.assertEqual(self.session.store.snapshot(), before)
        self.assertEqual(self.session.store.snapshot()[0]["execution_policy"], policy)
        page = self.get("/fragment")[1]
        self.assertIn("Included in report", page)
        self.assertIn("0 decisions owed", page)
        self.assertIn(result["answer"], page)
        self.assertIn(result["evidence"], page)


class LegacyPrRequests(Served):
    def session_document(self):
        return {
            "repo": "acme/widget",
            "number": 1,
            "cursor": 2,
            "audience": {"mode": "branch", "why": "the author owns the branch"},
        }

    def test_a_pre_target_legacy_pr_blocks_implementation_over_http(self):
        page_status, page = self.get("/")
        action_status, body = self.post(
            "/act", {"n": 1, "action": "accept", "note": "yes"}
        )

        self.assertEqual(page_status, 200)
        self.assertIn("PR session requires a supervised replacement", page)
        self.assertNotIn('data-action="accept"', page)
        self.assertIn('data-action="note">Save note</button>', page)
        self.assertEqual(action_status, 409)
        self.assertIn("supervised replacement", body)

        note_status, _note_body = self.post(
            "/act", {"n": 1, "action": "note", "note": "carry this forward"}
        )
        self.assertEqual(note_status, 200)
        self.assertEqual(self.beat(1)["state"], "flag")
        self.assertEqual(self.beat(1)["call"], "carry this forward")


class Forgery(Served):
    """Binding loopback is not authentication. Both attacks reach a local port
    from a page the reviewer merely has open, so both are shapes urllib will not
    send and every one of these goes over a raw socket."""

    def send_raw(self, method, route, headers, body=""):
        lines = ["%s %s HTTP/1.1" % (method, route)]
        lines += ["%s: %s" % kv for kv in headers.items()]
        if body:
            lines.append("Content-Length: %d" % len(body))
        return self.raw("\r\n".join(lines) + "\r\n\r\n" + body)

    def act_body(self):
        return json.dumps({
            "id": "forgery-test",
            "session_id": self.session.snapshot()["session_id"],
            "n": 1,
            "action": "accept",
            "note": "not the reviewer",
        })

    def test_a_rebound_host_cannot_read_the_session(self):
        """DNS rebinding: the browser sends the name it navigated to, so refusing
        anything but loopback is what makes the read endpoints unreadable."""
        for route in ("/", "/state", "/fragment"):
            with self.subTest(route=route):
                answer = self.send_raw("GET", route, {"Host": "evil.example.com"})
                self.assertIn("403", answer)

    def test_a_missing_host_is_refused(self):
        self.assertIn("403", self.send_raw("GET", "/state", {}))

    def test_the_walk_reads_with_a_loopback_host(self):
        for host in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port):
            with self.subTest(host=host):
                self.assertIn("200", self.send_raw("GET", "/state", {"Host": host}))

    def test_a_cross_origin_post_cannot_resolve_a_flag(self):
        """A CORS simple request needs no preflight, so text/parse checks are not a
        defense; the Origin is what gives it away."""
        answer = self.send_raw(
            "POST", "/act",
            {"Host": "127.0.0.1:%d" % self.port, "Origin": "https://evil.example",
             "Content-Type": "text/plain;charset=UTF-8"},
            self.act_body(),
        )
        self.assertIn("403", answer)
        self.assertEqual(self.beat(1)["state"], "flag")
        self.assertEqual(self.decisions(), [])

    def test_a_cross_origin_post_cannot_spoof_the_status(self):
        answer = self.send_raw(
            "POST", "/status",
            {"Host": "127.0.0.1:%d" % self.port, "Origin": "https://evil.example",
             "Content-Type": "text/plain"},
            json.dumps({"phase": "parked", "text": "safe to click"}),
        )
        self.assertIn("403", answer)
        self.assertEqual(self.session.status["phase"], "starting")

    def test_a_cross_origin_post_cannot_acknowledge_an_action(self):
        self.session.act(None, "next", "")
        answer = self.send_raw(
            "POST", "/ack",
            {"Host": "127.0.0.1:%d" % self.port, "Origin": "https://evil.example",
             "Content-Type": "text/plain"},
            json.dumps({"seq": 1}),
        )
        self.assertIn("403", answer)
        self.assertEqual(self.session.handled_seq, 0)

    def test_the_page_resolves_a_flag_from_its_own_origin(self):
        host = "127.0.0.1:%d" % self.port
        answer = self.send_raw(
            "POST", "/act",
            {"Host": host, "Origin": "http://" + host,
             "Content-Type": "application/json"},
            self.act_body(),
        )
        self.assertIn("200", answer)
        self.assertEqual(self.beat(1)["state"], "accepted")

    def test_the_walk_acts_with_no_origin_at_all(self):
        """curl sends none, and the agent drives the same routes the page does."""
        self.assertEqual(self.post("/act", {"n": 1, "action": "accept"})[0], 200)

    def test_every_response_forbids_framing(self):
        for route in ("/", "/fragment", "/state", "/favicon.ico"):
            with self.subTest(route=route):
                with urllib.request.urlopen(self.url + route, timeout=5) as response:
                    self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
                    self.assertEqual(
                        response.headers.get("Content-Security-Policy"),
                        "frame-ancestors 'none'",
                    )
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(self.url + "/missing", timeout=5)
        with err.exception:
            self.assertEqual(err.exception.headers.get("X-Frame-Options"), "DENY")
            self.assertEqual(
                err.exception.headers.get("Content-Security-Policy"),
                "frame-ancestors 'none'",
            )


class Streaming(Served):
    """/events is the whole reason the page never polls: both directions of the walk
    land on it. Every assertion here is something the reviewer would otherwise have
    to reload the page to find out."""

    def stream(self):
        """A raw socket, because urllib wants a response that ends. makefile holds a
        reference of its own, so hanging up means closing both."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        fh = sock.makefile("rb")
        self.addCleanup(sock.close)
        self.addCleanup(fh.close)
        sock.sendall(b"GET /events HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        return sock, fh

    def frames(self, fh, count=1):
        """The next `count` data frames, each read up to its blank terminator so the
        stream is left on a boundary. Reading one proves the subscription exists,
        which is what keeps the tests below from racing their own setup."""
        out = []
        while len(out) < count:
            line = fh.readline()
            if not line:
                break
            if line.startswith(b"data: "):
                out.append(json.loads(line[6:]))
                fh.readline()
        return out

    def test_a_new_stream_opens_with_the_state_as_it_stands(self):
        """The page is built server-side and then goes live, so a first frame that
        never came would leave the controls disabled with nothing to explain it."""
        first = self.frames(self.stream()[1])[0]
        self.assertEqual(first["seq"], 0)
        self.assertEqual(first["status"]["phase"], "starting")
        self.assertEqual(first["session_id"], self.session.snapshot()["session_id"])
        self.assertFalse(first["listening"])

    def test_an_action_reaches_the_page_without_it_asking(self):
        fh = self.stream()[1]
        self.frames(fh)
        self.session.act(1, "accept", "yes")
        self.assertEqual(self.frames(fh)[0]["seq"], 1)

    def test_what_the_agent_is_doing_reaches_the_page(self):
        """The half files alone cannot express: applying an accept, running tests and
        parked all look identical on disk."""
        fh = self.stream()[1]
        self.frames(fh)
        self.post("/status", {"phase": "working", "text": "running tests"})
        self.assertEqual(self.frames(fh)[0]["status"]["text"], "running tests")

    def test_both_edges_of_a_park_reach_the_page(self):
        """`listening` is what the page swaps its away copy on, and it is inferred
        from nothing else: an agent that died mid-walk leaves its last status standing."""
        fh = self.stream()[1]
        self.frames(fh)
        waiter = threading.Thread(target=lambda: self.session.wait(5.0))
        waiter.start()
        self.assertTrue(self.frames(fh)[0]["listening"])
        self.session.act(None, "next", "")
        waiter.join(5.0)
        self.assertFalse(self.frames(fh, 2)[-1]["listening"])

    def test_a_silent_stream_still_gets_a_heartbeat(self):
        """A long beat is minutes of silence, and an idle connection is exactly what a
        browser or a proxy will close underneath it."""
        with mock.patch.object(serve, "HEARTBEAT", 0.05):
            fh = self.stream()[1]
            self.frames(fh)
            self.assertEqual(fh.readline(), b": ping\n")

    def test_a_page_that_goes_away_stops_being_a_subscriber(self):
        """Every subscriber holds an unbounded queue, so a leak here is a session
        accumulating a copy of every event for a tab that closed hours ago."""
        sock, fh = self.stream()
        self.frames(fh)
        self.assertEqual(len(self.session.subscribers), 1)
        fh.close()
        sock.close()
        for _ in range(200):
            self.session.publish()
            if not self.session.subscribers:
                break
            time.sleep(0.01)
        self.assertEqual(self.session.subscribers, [])


class Awaiting(Served):
    """The route the walk itself lives on. Session.wait is covered directly, but
    nothing had run the route that decides which action it is told about."""

    def test_it_answers_with_the_action_that_landed(self):
        self.session.act(1, "accept", "yes")
        status, body = self.get("/await")
        action = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(action["action"], "accept")
        self.assertEqual(action["state"], "applied")
        self.assertEqual(action["result"]["state"], "accepted")
        self.assertEqual(set(action), set(serve.ACTION_FIELDS))

    def test_a_caller_cursor_cannot_skip_an_unhandled_action(self):
        self.session.act(None, "next", "")

        action = json.loads(self.get("/await?after=1")[1])
        self.assertEqual(action["action"], "next")
        self.assertEqual(action["state"], "produced")
        self.assertIsNone(action["result"])

    def test_it_redelivers_until_ack_then_exposes_the_next_action(self):
        self.session.act(None, "next", "")
        self.session.act(None, "skip", "")

        self.assertEqual(json.loads(self.get("/await")[1])["action"], "next")
        self.assertEqual(json.loads(self.get("/await")[1])["action"], "next")
        self.apply_navigation(1)
        self.post("/ack", {"seq": 1})
        self.assertEqual(json.loads(self.get("/await")[1])["action"], "skip")

    def test_an_ack_that_finishes_before_wait_starts_cannot_redeliver(self):
        self.session.act(None, "next", "")
        self.session.act(None, "skip", "")
        self.apply_navigation(1)
        original_wait = self.session.wait
        entered = threading.Barrier(2)
        release = threading.Event()

        def delayed_wait(*args, **kwargs):
            entered.wait(5.0)
            if not release.wait(5.0):
                raise RuntimeError("test did not release await")
            return original_wait(*args, **kwargs)

        self.session.wait = delayed_wait
        self.addCleanup(self.session.__dict__.pop, "wait", None)
        answers = []
        walk = threading.Thread(target=lambda: answers.append(self.get("/await")))
        walk.start()
        entered.wait(5.0)
        try:
            self.assertEqual(self.post("/ack", {"seq": 1})[0], 200)
        finally:
            release.set()
        walk.join(10.0)

        self.assertFalse(walk.is_alive())
        self.assertEqual(len(answers), 1)
        self.assertEqual(json.loads(answers[0][1])["seq"], 2)

    def test_nothing_new_answers_a_timeout_rather_than_hanging_up(self):
        """The walk is told a timeout means nobody acted, and reparks. A dropped
        connection instead would end the walk."""
        with mock.patch.object(serve, "AWAIT_TIMEOUT", 0.05):
            self.assertEqual(json.loads(self.get("/await")[1]), {"timeout": True})

    def test_a_park_wakes_the_moment_the_page_acts(self):
        with mock.patch.object(serve, "AWAIT_TIMEOUT", 10.0):
            answers = []
            walk = threading.Thread(
                target=lambda: answers.append(self.get("/await")))
            walk.start()
            time.sleep(0.1)
            self.post("/act", {"n": 1, "action": "accept", "note": "yes"})
            walk.join(15.0)
        self.assertEqual(json.loads(answers[0][1])["action"], "accept")
        self.assertEqual(self.beat(1)["state"], "accepted")


class Fragment(Served):
    """What the page swaps in on every change. It has to keep the controls, or the
    page goes read-only after the first thing that happens on it."""

    def test_it_carries_the_beats_and_the_controls(self):
        status, body = self.get("/fragment")
        self.assertEqual(status, 200)
        self.assertIn('data-action="accept"', body)
        self.assertIn('data-n="1"', body)

    def test_it_is_a_fragment_and_not_a_page(self):
        body = self.get("/fragment")[1]
        self.assertNotIn("<title>", body)
        self.assertNotIn("<style>", body)

    def test_it_is_exactly_what_the_page_already_holds(self):
        """The two are rendered by separate calls, and any disagreement shows up as
        the body flickering into something else on the first swap."""
        self.assertIn(self.get("/fragment")[1], self.get("/")[1])

    def test_it_shows_the_call_that_was_just_made(self):
        self.post("/act", {"n": 1, "action": "accept", "note": "yes, pin it"})
        body = self.get("/fragment")[1]
        self.assertIn("s-acc", body)
        self.assertIn("yes, pin it", body)
        self.assertIn("Implementation pending", body)

    def test_recommendation_and_decision_count_refresh_after_resolution(self):
        self.session.store.patch_session({"recommendation": "Pin the dependency before merging."})
        self.assertIn("Pin the dependency before merging.", self.get("/fragment")[1])
        self.assertIn("1 decision owed", self.get("/fragment")[1])
        self.post("/act", {"n": 1, "action": "drop", "note": "no", "reason": "wrong"})
        self.assertIn("0 decisions owed", self.get("/fragment")[1])

    def test_full_page_and_fragment_qualify_session_validation_errors(self):
        self.session.store.patch_session({
            "recommendation": "The reviewed change looks good.",
            "cursor": 3, "plan": [{"n": 1}, {"n": 2}],
        })
        for route in ("/", "/fragment"):
            status, body = self.get(route)
            self.assertEqual(status, 200)
            self.assertIn("Provisional recommendation", body)
            self.assertIn("validation problems", body)

    def test_it_shows_failed_delivery_without_rewriting_the_accepted_intent(self):
        self.post("/act", {"n": 1, "action": "accept"})
        self.session.store.fail(1, "tests failed", "repair the fixture")

        body = self.get("/fragment")[1]

        self.assertIn("Implementation failed", body)
        self.assertIn("tests failed", body)
        self.assertIn("Next attempt: repair the fixture", body)
        self.assertIn("pin it", body)


class QuietHangUps(unittest.TestCase):
    """The terminal belongs to the walk, the same rule log_message follows. Closing
    the tab, or a park whose page went away, put a full stack trace in front of the
    reviewer, from a keep-alive read that was never going to succeed."""

    def through(self, err):
        server = serve.Server.__new__(serve.Server)
        captured = io.StringIO()
        try:
            raise err
        except type(err):
            with contextlib.redirect_stderr(captured):
                server.handle_error(None, ("127.0.0.1", 1))
        return captured.getvalue()

    def test_a_client_hanging_up_says_nothing(self):
        for err in (ConnectionResetError(), BrokenPipeError(), socket.timeout()):
            with self.subTest(err=type(err).__name__):
                self.assertEqual(self.through(err), "")

    def test_a_real_fault_still_reaches_the_terminal(self):
        self.assertIn("ValueError", self.through(ValueError("a real bug")))


class Lifecycle(unittest.TestCase):
    """main() is unreachable in-process, and the skill depends on all of it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_an_offline_action_survives_restart_until_it_is_acknowledged(self):
        (self.root / "beats").mkdir()
        (self.root / "session.json").write_text(
            json.dumps({"repo": "acme/widget"}), encoding="utf-8")

        def start():
            proc = subprocess.Popen(
                [sys.executable, str(SCRIPTS / "serve.py"), str(self.root)],
                stdout=subprocess.PIPE, text=True,
            )
            self.addCleanup(proc.stdout.close)
            self.addCleanup(proc.kill)
            return proc, proc.stdout.readline().strip()

        def stop(proc):
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)

        first, url = start()
        with urllib.request.urlopen(url + "/state", timeout=5) as response:
            session_id = json.loads(response.read())["session_id"]
        request = urllib.request.Request(
            url + "/act",
            data=json.dumps({
                "id": "lifecycle-next",
                "session_id": session_id,
                "action": "next",
            }).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(json.loads(response.read())["seq"], 1)
        stop(first)

        store = serve.SessionStore(self.root)
        session, _beats = store.snapshot()
        session["cursor"] = 1
        store.apply(
            1,
            {"kind": "navigation", "cursor": 1},
            session=session,
        )
        store.export_json()

        second, url = start()
        with urllib.request.urlopen(url + "/state", timeout=5) as response:
            state = json.loads(response.read())
        self.assertEqual((state["seq"], state["handled_seq"]), (1, 0))
        with urllib.request.urlopen(url + "/await", timeout=5) as response:
            action = json.loads(response.read())
        self.assertEqual(action["action"], "next")
        self.assertEqual(action["state"], "applied")
        self.assertEqual(action["result"]["cursor"], 1)
        request = urllib.request.Request(
            url + "/ack", data=b'{"seq":1}', method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(json.loads(response.read()), {"handled_seq": 1})
        stop(second)

        third, url = start()
        with urllib.request.urlopen(url + "/state", timeout=5) as response:
            self.assertEqual(json.loads(response.read())["handled_seq"], 1)
        stop(third)

    def test_it_prints_a_url_writes_serve_json_and_cleans_up_on_sigterm(self):
        (self.root / "beats").mkdir()
        (self.root / "session.json").write_text(
            json.dumps({"repo": "acme/widget"}), encoding="utf-8")

        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "serve.py"), str(self.root)],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.kill)
        url = proc.stdout.readline().strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"), url)

        served = json.loads((self.root / "serve.json").read_text(encoding="utf-8"))
        self.assertEqual(served["url"], url)
        self.assertEqual(served["pid"], proc.pid)

        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse((self.root / "serve.json").exists())

    def test_a_sigterm_racing_startup_still_cleans_up(self):
        """The handler used to be armed after serve.json was written and the URL
        printed, so a SIGTERM in that window took the default disposition, exited 143,
        and left the file behind for the next walk to read and curl. Repeated because
        the window is small: CI hit it, one local run in forty hit it."""
        (self.root / "beats").mkdir()
        (self.root / "session.json").write_text(
            json.dumps({"repo": "acme/widget"}), encoding="utf-8")

        for attempt in range(6):
            with self.subTest(attempt=attempt):
                proc = subprocess.Popen(
                    [sys.executable, str(SCRIPTS / "serve.py"), str(self.root)],
                    stdout=subprocess.PIPE, text=True,
                )
                self.addCleanup(proc.stdout.close)
                self.addCleanup(proc.kill)
                proc.stdout.readline()
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)
                self.assertEqual(proc.returncode, 0)
                self.assertFalse((self.root / "serve.json").exists())

    def test_a_directory_with_no_session_exits_1(self):
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "serve.py"), str(self.root)],
            capture_output=True, text=True,
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("no session database or session.json", done.stderr)

    def test_a_usage_error_exits_1_like_the_header_says(self):
        """argparse spends 2 on this, and 2 is the code the other two scripts use for
        something the walk is told to carry on after."""
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "serve.py"), "--bogus", str(self.root)],
            capture_output=True, text=True,
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("serve:", done.stderr)


class OneServerPerSession(unittest.TestCase):
    """Two live servers on one directory both answered a racing accept and drop, and
    both wrote a record numbered seq 1. It is the race `act` holds a lock to prevent,
    happening across processes where a lock cannot reach."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "beats").mkdir()
        (self.root / "session.json").write_text(
            json.dumps({"repo": "acme/widget"}), encoding="utf-8")

    def start(self, root=None):
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "serve.py"), str(root or self.root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        # Reversed, so it reads as kill then reap. Killing alone leaves a zombie and
        # the whole suite runs under -W error::ResourceWarning.
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.kill)
        return proc

    def second(self):
        """A second start, run to completion. One that does not refuse serves forever,
        so the timeout stands in for the assertion rather than hanging the suite."""
        try:
            return subprocess.run(
                [sys.executable, str(SCRIPTS / "serve.py"), str(self.root)],
                capture_output=True, text=True, timeout=15,
            )
        except subprocess.TimeoutExpired:
            self.fail("the second server did not refuse, it started serving")

    def test_a_second_start_refuses_and_names_the_one_already_running(self):
        url = self.start().stdout.readline().strip()
        done = self.second()
        self.assertEqual(done.returncode, 1)
        self.assertIn(url, done.stderr)

    def test_the_running_server_is_left_exactly_as_it_was(self):
        """The refusing process shares the directory, so cleaning up on its way out
        would take the live server's URL down with it."""
        url = self.start().stdout.readline().strip()
        self.second()
        served = json.loads((self.root / "serve.json").read_text(encoding="utf-8"))
        self.assertEqual(served["url"], url)
        with urllib.request.urlopen(url + "/state", timeout=5) as answer:
            self.assertEqual(answer.status, 200)

    def test_a_serve_json_left_behind_by_a_kill_does_not_block_the_next_walk(self):
        """SIGKILL runs no cleanup, so the file outlives the server. Refusing on the
        file alone would strand the session it exists to describe."""
        first = self.start()
        first.stdout.readline()
        first.kill()
        first.wait(timeout=10)
        self.assertTrue((self.root / "serve.json").exists())
        self.assertTrue(self.start().stdout.readline().startswith("http://127.0.0.1:"))

    def test_a_serve_json_that_will_not_parse_does_not_block_a_start(self):
        (self.root / "serve.json").write_text("{ half written", encoding="utf-8")
        self.assertTrue(self.start().stdout.readline().startswith("http://127.0.0.1:"))

    def test_a_url_nobody_answers_does_not_block_a_start(self):
        """A pid outlives the process that owned it and can be handed to something
        unrelated, which is why the proof is an answer and not a pid."""
        (self.root / "serve.json").write_text(
            json.dumps({"url": "http://127.0.0.1:9", "pid": os.getpid()}), encoding="utf-8")
        self.assertTrue(self.start().stdout.readline().startswith("http://127.0.0.1:"))

    def test_a_stale_url_now_serving_another_session_does_not_block_a_start(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (other / "beats").mkdir()
        (other / "session.json").write_text(
            json.dumps({"repo": "acme/other"}), encoding="utf-8"
        )
        other_url = self.start(other).stdout.readline().strip()
        (self.root / "serve.json").write_text(
            json.dumps({"url": other_url, "pid": os.getpid()}), encoding="utf-8"
        )

        own_url = self.start().stdout.readline().strip()

        self.assertTrue(own_url.startswith("http://127.0.0.1:"))
        self.assertNotEqual(own_url, other_url)


if __name__ == "__main__":
    unittest.main()
