#!/usr/bin/env python3
"""Core-logic tests for both underwrite scripts. Python 3 stdlib, no deps.

    python3 -m unittest discover -s tests

Covers the parts that fail silently: what makes a beat shippable, what order
the report puts beats in, how a unified diff maps to anchorable lines, and
what happens to an anchor that does not land on one.
"""
import importlib.util
import json
import os
import re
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


def load(stem):
    """Import a script whose filename is not a legal module name."""
    spec = importlib.util.spec_from_file_location(
        stem.replace("-", "_"), SCRIPTS / (stem + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rr = load("render-report")
va = load("validate-anchors")


def beat(**kw):
    """A shippable clean beat, overridden by kw."""
    out = {
        "n": 1,
        "tier": "core",
        "state": "clean",
        "proof_kind": "ran",
        "claim": "does what it says",
        "where": "a.ts:1",
        "slots": {"what": "adds a thing", "proof": "a.ts:1"},
    }
    out.update(kw)
    return out


def report_session(repo="r"):
    return {
        "repo": repo,
        "audience": {"mode": "report", "why": "the frozen PR is not open"},
        "target": {
            "kind": "github_pr",
            "state": "closed",
            "merged_at": None,
            "trusted_context_sha256": "a" * 64,
        },
        "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
    }


def pr_target(state="closed", merged_at=None):
    return {
        "version": 1,
        "kind": "github_pr",
        "repo": "acme/widget",
        "number": 42,
        "state": state,
        "merged_at": merged_at,
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "head_repo_id": 123,
        "head_repo": "acme/widget",
        "head_ref": "feature",
        "merge_base_sha": "c" * 40,
        "changed_files": 1,
    }


class BeatValidation(unittest.TestCase):
    def test_clean_beat_with_proof_is_shippable(self):
        self.assertEqual(rr.validate(beat()), [])

    def test_clean_beat_without_proof_is_not(self):
        problems = rr.validate(beat(slots={"what": "adds a thing"}))
        self.assertIn("clean with no proof", problems[0])

    def test_accepted_beat_also_needs_proof(self):
        problems = rr.validate(beat(state="accepted", slots={"what": "x"}))
        self.assertIn("accepted with no proof", problems[0])

    def test_a_final_accept_with_nothing_landed_is_not_shippable(self):
        """The reviewer said yes and the page had nothing to show for it. A real
        session shipped two beats in exactly this state."""
        problems = rr.validate(beat(state="accepted"), final=True)
        self.assertIn("accepted, nothing landed", problems[0])

    def test_an_accept_may_still_have_delegated_work_pending(self):
        self.assertEqual(rr.validate(beat(state="accepted")), [])

    def test_a_final_accept_with_pending_or_failed_delivery_is_not_shippable(self):
        """The page said Implementation failed and the final render exited 0."""
        for state in ("pending", "failed"):
            accepted = beat(
                state="accepted",
                landed="abc1234",
                branch="jacek/fix",
                delivery_kind="commit",
                delivery={"state": state, "error": "push rejected"},
            )
            with self.subTest(state=state):
                self.assertEqual(rr.validate(accepted), [])
                self.assertIn(
                    f"accepted, {state} delivery",
                    rr.validate(accepted, final=True)[0],
                )

    def test_accepted_naming_what_it_landed_is_shippable(self):
        self.assertEqual(
            rr.validate(beat(
                state="accepted",
                landed="961eb58",
                delivery_kind="commit",
                branch="jacek/fix",
            )),
            [],
        )

    def test_landing_something_on_a_beat_nobody_resolved_is_not_shippable(self):
        """A decision given in words reached no server, so the state never moved. The
        rule above keys on `accepted` and looked straight past the one path it was
        built to catch: the fix committed, the beat still an open flag."""
        problems = rr.validate(beat(
            state="flag", landed="961eb58",
            slots={"what": "x", "proof": "a.ts:1", "risk": "r", "fix": "f"},
        ))
        self.assertIn("landed 961eb58 but state is 'flag'", problems[0])

    def test_review_mode_allows_an_unlanded_accept_before_the_post(self):
        """Phase 4 renders before it posts, so nothing has landed yet by design."""
        self.assertEqual(rr.validate(beat(state="accepted"), "review"), [])

    def test_a_final_review_requires_every_accept_to_name_the_post(self):
        problems = rr.validate(beat(state="accepted"), "review", final=True)
        self.assertIn("accepted, nothing landed", problems[0])

    def test_a_final_review_accept_naming_the_post_is_shippable(self):
        self.assertEqual(
            rr.validate(
                beat(
                    state="accepted",
                    landed="https://example.test/review/2",
                    delivery_kind="review",
                ),
                "review",
                final=True,
            ),
            [],
        )

    def test_a_final_report_accept_is_terminal_without_a_receipt(self):
        self.assertEqual(
            rr.validate(
                beat(state="accepted", delivery={"state": "none"}),
                "report",
                final=True,
            ),
            [],
        )

    def test_a_report_accept_rejects_delivery_receipt_fields(self):
        accepted = beat(
            state="accepted",
            landed="https://example.test/review/2",
            branch="jacek/fix",
            delivery_kind="review",
        )
        problems = rr.validate(accepted, "report", final=True)

        self.assertIn("report outcome cannot have delivery receipt fields", problems[0])
        self.assertIn("landed, branch, delivery_kind", problems[0])
        page = rr.render(
            report_session(),
            [accepted],
            "",
            {1: problems},
        )
        self.assertNotIn('<span class="lbl">Landed</span>', page)

    def test_a_report_accept_rejects_non_terminal_delivery_state(self):
        problems = rr.validate(
            beat(state="accepted", delivery={"state": "pending", "kind": "review"}),
            "report",
            final=True,
        )

        self.assertIn("report outcome cannot have pending delivery", problems[0])

    def test_a_landing_must_match_the_audience(self):
        branch = rr.validate(beat(
            state="accepted",
            landed="https://example.test/review/2",
            delivery_kind="review",
        ))
        review = rr.validate(
            beat(state="accepted", landed="abc1234", delivery_kind="commit"),
            "review",
            final=True,
        )

        self.assertIn("expected commit delivery", branch[0])
        self.assertIn("expected review delivery", review[0])

    def test_every_beat_needs_a_what(self):
        problems = rr.validate(beat(slots={"proof": "a.ts:1"}))
        self.assertIn("no what", problems[0])

    def test_flag_needs_risk_and_fix(self):
        problems = rr.validate(beat(state="flag", slots={"what": "x", "proof": "a.ts:1"}))
        self.assertEqual(len(problems), 2)
        self.assertIn("flag with no risk", problems[0])
        self.assertIn("flag with no fix", problems[1])

    def test_flag_with_risk_and_fix_is_shippable(self):
        self.assertEqual(
            rr.validate(
                beat(
                    state="flag",
                    slots={
                        "what": "x",
                        "proof": "`npm view pkg versions`",
                        "risk": "reddens a clean PR",
                        "fix": "pin it",
                    },
                )
            ),
            [],
        )

    def test_unknown_slot_is_rejected(self):
        problems = rr.validate(beat(slots={"what": "x", "proof": "a.ts:1", "notes": "y"}))
        self.assertIn("unknown slot 'notes'", problems[0])

    def test_slots_must_be_an_object(self):
        problems = rr.validate(beat(slots=["what", "proof"]))
        self.assertIn("slots must be an object", problems[0])

    def test_unknown_state_is_rejected(self):
        problems = rr.validate(beat(state="probably-fine"))
        self.assertIn("is not one of", problems[0])

    def test_resolution_kind_must_name_a_supported_control(self):
        problems = rr.validate(beat(resolution_kind="magic"))
        self.assertIn("resolution_kind must be delivery or decision", problems[0])

    def test_states_other_than_clean_and_accepted_need_no_proof(self):
        for state in ("flag", "unverified", "dropped"):
            slots = {"what": "x"}
            if state == "flag":
                slots.update(risk="r", fix="f")
            with self.subTest(state=state):
                self.assertEqual(rr.validate(beat(state=state, slots=slots)), [])


class DecidedBeats(unittest.TestCase):
    """The flag whose answer is a call rather than a patch. Accepting one used to demand
    a `landed` value it could never have, so Phase 4 refused to render it clean and the
    only fixes on offer were fabricating a SHA or overwriting the reviewer's state."""

    def test_a_decided_beat_owes_no_commit(self):
        self.assertEqual(rr.validate(beat(state="decided", call="stays as is")), [])

    def test_a_decided_beat_with_nothing_recorded_is_not_shippable(self):
        """The decision is the whole artifact, the way the SHA is for an accept."""
        problems = rr.validate(beat(state="decided"))
        self.assertIn("decided, nothing recorded", problems[0])

    def test_a_decided_beat_that_landed_something_is_a_contradiction(self):
        """If something shipped, it was accepted."""
        problems = rr.validate(beat(state="decided", call="c", landed="961eb58"))
        self.assertIn("landed 961eb58 but state is 'decided'", problems[0])

    def test_an_accepted_beat_still_owes_one(self):
        """The escape must not turn into a way around the rule it escapes."""
        self.assertIn(
            "accepted, nothing landed",
            rr.validate(beat(state="accepted"), final=True)[0],
        )

    def test_it_renders_among_the_beats_the_reviewer_said_yes_to(self):
        html = rr.render(
            {"repo": "r"}, [beat(n=1, state="decided", call="stays as is")], "", {})
        self.assertIn("<h2>Decided</h2>", html)
        self.assertIn("DECIDED", html)
        self.assertNotIn("Unplaced", html)

    def test_the_decision_is_on_the_page_and_not_just_on_disk(self):
        html = rr.render(
            {"repo": "r"},
            [beat(n=1, state="decided", call="the cost lands on the caller")], "", {})
        self.assertIn("the cost lands on the caller", html)


class ProofEvidence(unittest.TestCase):
    """PROOF has to name something a reader can re-run or open."""

    def proof(self, value):
        return rr.validate(beat(slots={"what": "x", "proof": value}))

    def test_backticked_command_counts(self):
        self.assertEqual(self.proof("`npm view @scope/pkg versions` shows every major is 0"), [])

    def test_path_and_line_counts(self):
        self.assertEqual(self.proof("dist/index.js:1426 defaults it true"), [])

    def test_bare_prose_does_not_count(self):
        self.assertIn("names no command", self.proof("looked at it and it seemed fine")[0])

    def test_inferred_is_a_legal_value(self):
        """README and SKILL.md both declare `inferred` legal and honest."""
        self.assertEqual(self.proof("inferred"), [])

    def test_inferred_with_a_reason_is_legal(self):
        self.assertEqual(self.proof("inferred from the surrounding call sites"), [])

    def test_a_file_with_no_extension_counts(self):
        """Requiring a dot before the colon made these unproven, and they are ordinary
        review targets."""
        for path in ("Makefile:12", "Dockerfile:3", "CODEOWNERS:8", ".env:2"):
            with self.subTest(path=path):
                self.assertEqual(self.proof("%s pins it" % path), [])

    def test_a_clock_time_is_still_not_a_path(self):
        self.assertIn("names no command", self.proof("we met at 10:30 and agreed")[0])

    def test_a_proof_that_is_not_text_is_reported_not_raised(self):
        """Searching a number threw TypeError past main(), so the one step whose
        docstring promises never to fail did exactly that."""
        problems = self.proof(1426)
        self.assertIn("proof is int, not text", problems[0])


class ReportOrdering(unittest.TestCase):
    """The page is ordered by what is owed, not by beat number."""

    def render(self, beats):
        return rr.render({"repo": "acme/widget", "number": 42}, beats, "", {})

    def test_sections_run_flags_then_accepted_then_read_then_checked_then_dropped(self):
        html = self.render(
            [
                beat(n=1, state="dropped"),
                beat(n=2, state="clean"),
                beat(n=3, state="accepted"),
                beat(n=4, state="flag", slots={"what": "x", "risk": "r", "fix": "f"}),
                beat(n=5, state="unverified"),
            ]
        )
        order = [
            html.index("<h2>Decisions owed</h2>"),
            html.index("<h2>Decided</h2>"),
            html.index("<h2>Read, not run</h2>"),
            html.index("<h2>Checked</h2>"),
            html.index("Dropped"),
        ]
        self.assertEqual(order, sorted(order))

    def test_empty_sections_are_omitted(self):
        html = self.render([beat(n=1, state="clean")])
        self.assertIn("<h2>Checked</h2>", html)
        self.assertNotIn("<h2>Read, not run</h2>", html)
        self.assertNotIn("<h2>Decisions owed</h2>", html)
        self.assertNotIn("Dropped", html)

    def test_flags_open_expanded_and_clean_beats_collapsed(self):
        # Matched loosely on purpose: attributes get added to these elements as
        # the page grows, and that must not read as a behavior change.
        flag = self.render([beat(n=1, state="flag", slots={"what": "x", "risk": "r", "fix": "f"})])
        clean = self.render([beat(n=1, state="clean")])
        self.assertRegex(flag, r'<details class="beat s-flag"[^>]*\sopen[\s>]')
        self.assertNotRegex(clean, r'<details class="beat s-clean"[^>]*\sopen[\s>]')

    def test_unverified_beats_are_never_counted_as_checked(self):
        """The clean tile used to add unverified beats, so a walk where nothing ran read as
        all clean."""
        html = self.render([beat(n=1, state="clean"), beat(n=2, state="unverified")])
        self.assertRegex(html, r'<div class="count is-clean"[^>]*>\s*<span class="n">1</span>\s*<span class="k">checked</span>')
        self.assertRegex(html, r'<div class="count is-unver"[^>]*>\s*<span class="n">1</span>\s*<span class="k">read, not run</span>')
        self.assertNotIn('<span class="k">clean</span>', html)

    def test_checked_claims_a_run_only_when_every_clean_beat_records_one(self):
        """A clean beat stored before proof kinds may rest on a read, so the heading must
        not promise a run for it."""
        ran = self.render([beat(n=1, state="clean")])
        self.assertIn("a run backs each one", ran)
        legacy = dict(beat(n=2, state="clean"))
        legacy.pop("proof_kind")
        mixed = self.render([beat(n=1, state="clean"), legacy])
        self.assertNotIn("a run backs each one", mixed)
        self.assertIn("recorded before proof kinds and may rest on a read", mixed)

    def test_the_tiles_partition_every_walked_beat(self):
        """decided and dropped counted nowhere, so a walk with one recorded decision
        read 3 + 0 + 0 of 4."""
        html = self.render([
            beat(n=1, state="clean"),
            beat(n=2, state="flag", slots={"what": "x", "risk": "r", "fix": "f"}),
            beat(n=3, state="accepted", slots={"what": "x", "proof": "p:1", "fix": "f"}),
            beat(n=4, state="decided", slots={"what": "x", "risk": "r", "fix": "f"}),
            beat(n=5, state="dropped", slots={"what": "x", "risk": "r", "fix": "f"}),
            beat(n=6, state="unverified"),
        ])
        tiles = re.findall(r'<div class="count (is-[a-z]+)"[^>]*>\s*<span class="n">(\d+)</span>', html)
        self.assertEqual(
            tiles,
            [("is-clean", "1"), ("is-unver", "1"), ("is-flag", "1"), ("is-acc", "2"),
             ("is-drop", "1"), ("is-mute", "6")],
        )
        self.assertEqual(sum(int(n) for _cls, n in tiles[:-1]), int(tiles[-1][1]))

    def test_a_beat_with_an_unplaceable_state_is_shown_not_dropped(self):
        """It matched no section and rendered nowhere, while still counting in the
        tiles: the page said four beats walked and showed three."""
        html = self.render([beat(n=1, state="clean"), beat(n=2, state="typoed")])
        self.assertIn("Unplaced", html)
        self.assertIn('data-n="2"', html)
        self.assertRegex(html, r'<div class="count is-mute"[^>]*>\s*<span class="n">2</span>')

    def test_no_unplaced_section_when_every_state_is_known(self):
        self.assertNotIn("Unplaced", self.render([beat(n=1, state="clean")]))

    def test_a_frozen_target_supplies_the_pr_identity(self):
        html = rr.render(
            {"target": {"repo": "acme/frozen", "number": 42, "head_sha": "a" * 40}},
            [beat(n=1, state="clean")],
            "",
            {},
        )
        self.assertIn("acme/frozen", html)
        self.assertIn("#42 underwrite", html)

    def test_a_failing_beat_carries_the_unproven_chip(self):
        html = rr.render({"repo": "r"}, [beat(n=1)], "", {1: ["beat 1: no what"]})
        self.assertIn("unproven", html)

    def test_the_card_says_why_a_beat_is_unproven(self):
        html = rr.render(
            {"repo": "r"}, [beat(n=1)], "",
            {1: ["beat 1: no what", "beat 1: proof names no command or path:line"]},
        )
        why = html.split('<div class="unproven-why">')[1].split("</div>")[0]
        self.assertIn("<li>no what</li>", why)
        self.assertIn("<li>proof names no command or path:line</li>", why)
        self.assertNotIn("beat 1:", why)

    def test_a_proven_beat_has_no_reasons_block(self):
        html = rr.render({"repo": "r"}, [beat(n=1)], "", {})
        self.assertNotIn("unproven-why", html)


class TheWalk(unittest.TestCase):
    """While a walk is listening the newest beat leads the page on its own, with the
    plan as a track above it and the ledger below; a finished walk and every final
    render are the ledger alone."""

    def session(self):
        return {
            "repo": "acme/widget", "number": 42,
            "plan": [
                {"n": 1, "tier": "enabling", "where": "a.ts:1"},
                {"n": 2, "tier": "core", "where": "b.ts:2"},
                {"n": 3, "tier": "core", "where": "c.ts:3"},
                {"n": 4, "tier": "follow-through", "where": "d.ts:4"},
            ],
        }

    def beats(self):
        return [
            beat(n=1, state="clean"),
            beat(n=2, state="decided", call="leave it", tier="core",
                 slots={"what": "x", "proof": "b.ts:2", "risk": "r", "fix": "f"}),
            beat(n=3, state="clean", tier="core", where="c.ts:3"),
        ]

    def live(self, beats, phase="parked"):
        return rr.render(self.session(), beats, "", {}, live=True, phase=phase)

    def test_the_newest_beat_is_staged_and_left_out_of_the_ledger(self):
        html = self.live(self.beats())
        stage = html.split('id="stage"')[1].split("</section>")[0]
        ledger = html.split('id="stage"')[1].split("</section>", 1)[1]
        self.assertIn('data-n="3"', stage)
        self.assertNotIn('data-n="3"', ledger)
        self.assertIn('data-n="1"', ledger)
        self.assertIn('<span class="hint">item 3 of 4</span>', stage)
        # the note comes first so Tab lands on the primary; Next beat closes the row
        row = stage.split('<div class="acts"')[1].split("</div>")[0]
        self.assertRegex(row, r'^[^>]*>\s*<input class="note"')
        self.assertRegex(row, r'<button class="act" data-action="next">Next item</button></span>\s*<span class="act-msg"')

    def test_drop_asks_which_kind_of_miss_it_was(self):
        open_flag = beat(n=4, state="flag",
                         slots={"what": "x", "proof": "d.ts:4", "risk": "r", "fix": "f"})
        html = self.live(self.beats() + [open_flag])
        row = html.split('id="stage"')[1].split('<div class="acts"')[1].split("</div>")[0]
        why = row.split('<span class="acts-why"')[1].split('<span class="acts-else">')[0]
        self.assertIn('<span class="why-lbl">drop as</span>', why)
        for key, label in (("wrong", "wrong"), ("intentional", "intentional"),
                           ("not-worth-it", "not worth it"), ("pre-existing", "pre-existing")):
            self.assertIn(f'data-reason="{key}" aria-pressed="false">{label}</button>', why)
        # a chip is a pick, not a send: it is never an action button
        self.assertNotIn('class="act"', why)
        self.assertNotIn("acts-why", rr.beat_html(beat(), [], True, live=True))

    def test_the_decision_buttons_are_grouped_apart_from_note_and_next(self):
        open_flag = beat(n=4, state="flag",
                         slots={"what": "x", "proof": "d.ts:4", "risk": "r", "fix": "f"})
        html = self.live(self.beats() + [open_flag])
        row = html.split('id="stage"')[1].split('<div class="acts"')[1].split("</div>")[0]
        decide = row.split('<span class="acts-decide">')[1].split("</span>")[0]
        self.assertIn('data-action="accept"', decide)
        self.assertIn('data-action="drop"', decide)
        self.assertNotIn('data-action="note"', decide)
        other = row.split('<span class="acts-else">')[1].split("</span>")[0]
        self.assertIn('data-action="note">Save note</button>', other)
        self.assertIn('data-action="next">Next item</button>', other)
        self.assertIn("Save note keeps your words on this item without deciding.", row)
        self.assertIn("Next item leaves this decision open", row)
        self.assertIn("Your unsent draft stays on this item in this tab.", row)
        # A clean item has no decision to confirm.
        clean = self.live([beat(n=1, state="clean")])
        self.assertNotIn("acts-decide", clean)
        self.assertNotIn("acts-help", clean)
        self.assertIn('data-action="note">Save note</button>', clean)

    def test_unverified_item_explains_the_field_and_navigation_without_a_decision(self):
        item = beat(n=1, state="unverified")
        row = self.live([item]).split('id="stage"')[1].split('<div class="acts"')[1].split("</div>")[0]
        self.assertIn('aria-describedby="effects-1"', row)
        self.assertIn('id="effects-1"', row)
        self.assertIn("No decision needed", row)
        self.assertIn("Save note keeps your words on this item in the local report.", row)
        self.assertIn("Ask question sends your text to the agent, who replies here", row)
        self.assertIn("Next item moves on. Your unsent draft stays on this item in this tab.", row)
        self.assertNotIn("Final after confirmation", row)
        self.assertNotIn("action-guide", rr.beat_html(item, [], True))

    def test_the_stage_row_says_what_the_keys_do(self):
        decision = beat(n=3, state="flag", resolution_kind="decision",
                        slots={"what": "x", "proof": "c.ts:3", "risk": "r", "fix": "decide"})
        html = self.live([beat(n=1, state="clean"), decision])
        self.assertIn("<kbd>Enter</kbd> records", html)
        self.assertNotIn("Enter</kbd> includes", html)
        html = self.live([beat(n=1, state="clean"),
                          beat(n=2, state="flag", slots={"what": "x", "proof": "b:2", "risk": "r", "fix": "f"})])
        self.assertIn("<kbd>Enter</kbd> saves a note", html)
        self.assertIn('<kbd><span data-mod>⌘</span>Enter</kbd> implements', html)
        self.assertIn("<kbd>n</kbd> next item", html)
        # only the stage row carries the hint
        self.assertEqual(html.count('class="keys"'), 1)

    def test_the_ghost_of_the_next_planned_beat_is_hidden_until_between_beats(self):
        html = self.live(self.beats())
        self.assertIn('<div class="ghost" hidden>', html)
        self.assertIn("item 4 of 4 · d.ts:4", html)

    def test_before_the_first_beat_the_ghost_of_beat_one_shows(self):
        html = self.live([])
        self.assertIn('<div class="ghost">', html)
        self.assertIn("item 1 of 4 · a.ts:1", html)
        self.assertIn("nothing read yet", html)
        self.assertIn('aria-label="waiting for item 1"', html)

    def test_the_track_marks_every_planned_beat_with_its_state(self):
        html = self.live(self.beats())
        track = html.split('<ol class="track"')[1].split("</ol>")[0]
        self.assertIn('aria-label="item 3 of 4"', track)
        self.assertRegex(track, r'<li class="tk s-clean"[^>]*><a href="#evidence-1"[^>]*>1</a></li>')
        self.assertRegex(track, r'<li class="tk s-acc"[^>]*><a href="#evidence-2"[^>]*>2</a></li>')
        self.assertRegex(track, r'<li class="tk s-clean is-now" aria-current="step"[^>]*><a href="#evidence-3"[^>]*>3</a></li>')
        self.assertRegex(track, r'<li class="tk is-todo"[^>]*>4</li>')

    def test_a_done_walk_has_no_stage_and_every_beat_in_the_ledger(self):
        html = self.live(self.beats(), phase="done")
        self.assertNotIn('id="stage"', html)
        self.assertIn('data-n="3"', html)
        self.assertIn('aria-label="3 of 4 read"', html)

    def test_a_final_render_has_neither_bar_nor_stage(self):
        html = rr.render(self.session(), self.beats(), "", {})
        self.assertNotIn('class="bar"', html)
        self.assertNotIn('id="stage"', html)
        self.assertNotIn('id="live"', html)

    def test_the_status_line_lives_in_the_bar_once(self):
        html = self.live(self.beats())
        self.assertEqual(html.count('id="live"'), 1)
        self.assertIn('id="live" class="live starting" role="status"', html)
        self.assertNotIn('class="acts walk" data-acts="walk">', html.split('id="live-body"')[0])

    def test_a_resolved_beat_folds_to_its_line_with_the_call_while_walking(self):
        html = self.live(self.beats())
        self.assertRegex(html, r'<details class="beat s-acc" id="item-2" data-n="2">')
        self.assertIn('<span class="b-call">“leave it”</span>', html)
        # and stays open once the walk is done, as the final report has it
        self.assertRegex(self.live(self.beats(), phase="done"),
                         r'<details class="beat s-acc" id="item-2" data-n="2" open>')

    def test_back_stages_the_stored_position_and_legacy_falls_back_to_newest(self):
        seven_plan = [{"n": n, "tier": "core", "where": f"f{n}.ts:{n}"} for n in range(1, 8)]
        seven_beats = [beat(n=n, state="clean", where=f"f{n}.ts:{n}") for n in range(1, 8)]
        backed = dict(self.session(), plan=seven_plan, current_beat=3)
        html = rr.render(backed, seven_beats, "", {}, live=True, phase="parked")
        stage = html.split('id="stage"')[1].split("</section>")[0]
        ledger = html.split('id="stage"')[1].split("</section>", 1)[1]
        self.assertIn('data-n="3"', stage)
        self.assertNotIn('data-n="3"', ledger)
        self.assertIn('data-n="7"', ledger)
        self.assertIn('<span class="hint">item 3 of 7</span>', stage)
        track = html.split('<ol class="track"')[1].split("</ol>")[0]
        self.assertIn('class="current-link" href="#evidence-3">Current item</a>', html)
        self.assertRegex(track, r'<li class="tk s-clean is-now" aria-current="step"[^>]*><a href="#evidence-3"[^>]*>3</a></li>')

        legacy = rr.render(dict(self.session(), plan=seven_plan), seven_beats, "", {}, live=True, phase="parked")
        legacy_stage = legacy.split('id="stage"')[1].split("</section>")[0]
        self.assertIn('data-n="7"', legacy_stage)

    def test_navigation_position_is_store_owned_bumps_render_and_advances_on_new_beat(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            store = va.SessionStore(root, create=True)
            store.put_session({
                "repo": "acme/widget",
                "audience": {"mode": "branch", "why": "local"},
                "plan": [
                    {"n": n, "tier": "follow-through" if n == 5 else "core", "where": f"f{n}.ts:{n}"}
                    for n in range(1, 7)
                ],
            })
            for n in range(1, 5):
                store.put_beat(beat(n=n, state="clean", proof_kind="ran", where=f"f{n}.ts:{n}"))
            self.assertEqual(store.snapshot()[0]["current_beat"], 4)

            before_back = store.delivery_state()["render_revision"]
            back = store.produce("back-1", None, "back", "")
            stale_session = dict(store.snapshot()[0], current_beat=4, skipped_tiers=["core"])
            back_result = {"kind": "walk", "current_beat": 2, "skipped_tiers": []}
            applied = store.apply(back["seq"], back_result, session=stale_session)
            after_back = store.delivery_state()["render_revision"]
            self.assertGreater(after_back, before_back)
            self.assertEqual(store.snapshot()[0]["current_beat"], 2)
            self.assertEqual(store.snapshot()[0]["skipped_tiers"], [])

            replay = store.apply(back["seq"], back_result, session=stale_session)
            self.assertEqual(replay, applied)
            self.assertEqual(store.delivery_state()["render_revision"], after_back)
            store.ack(back["seq"])

            loaded_session, loaded_beats, css, problems, _ = rr.load(root, rr.default_css())
            html = rr.render(loaded_session, loaded_beats, css, problems, live=True, phase="parked")
            stage = html.split('id="stage"')[1].split("</section>")[0]
            self.assertIn('data-n="2"', stage)

            store.put_beat(beat(n=1, state="clean", proof_kind="ran", where="f1.ts:1", claim="refined"))
            self.assertEqual(store.snapshot()[0]["current_beat"], 2)

            skip = store.produce("skip-1", None, "skip", "")
            before_skip = store.delivery_state()["render_revision"]
            store.apply(
                skip["seq"],
                {"kind": "walk", "current_beat": 2, "skipped_tiers": ["follow-through"]},
                session=store.snapshot()[0],
            )
            self.assertGreater(store.delivery_state()["render_revision"], before_skip)
            self.assertEqual(store.snapshot()[0]["skipped_tiers"], ["follow-through"])
            store.ack(skip["seq"])

            before_forward = store.delivery_state()["render_revision"]
            store.put_beat(beat(n=6, state="clean", proof_kind="ran", where="f6.ts:6"))
            self.assertGreater(store.delivery_state()["render_revision"], before_forward)
            self.assertEqual(store.snapshot()[0]["current_beat"], 6)
            loaded_session, loaded_beats, css, problems, _ = rr.load(root, rr.default_css())
            advanced = rr.render(loaded_session, loaded_beats, css, problems, live=True, phase="parked")
            advanced_stage = advanced.split('id="stage"')[1].split("</section>")[0]
            self.assertIn('data-n="6"', advanced_stage)


class FileIndex(unittest.TestCase):
    def test_live_and_saved_indexes_link_to_evidence_inside_each_reviewed_item(self):
        session = {"plan": [{"n": 4, "where": "unread.py"}]}
        beats = [
            beat(n=1, where="z.py:5", claim="Keep the newer draft"),
            beat(n=2, where="a.py:14", claim="Escape <draft>"),
            beat(n=3, where="a.py:2", claim="Restore the draft"),
        ]
        for live in (True, False):
            with self.subTest(live=live):
                page = rr.render(session, beats, "", {}, live=live)
                index = page.split('id="review-index"', 1)[1].split("</nav>", 1)[0]
                self.assertEqual(re.findall(r'href="#evidence-(\d+)"', index), ["2", "3", "1"])
                self.assertIn("Escape &lt;draft&gt;", index)
                self.assertNotIn("unread.py", index)
                self.assertEqual('id="review-filter"' in index, live)
                for n in (1, 2, 3):
                    card = page.split(f'id="item-{n}"', 1)[1].split("</details>", 1)[0]
                    self.assertIn(f'id="evidence-{n}" tabindex="-1"', card.split("</summary>", 1)[1])
                if not live:
                    self.assertNotIn("<script", page)

    def test_a_walk_with_only_planned_items_has_no_index_or_return_link(self):
        page = rr.body_html({"plan": [{"n": 1, "where": "unread.py"}]}, [], {}, live=True)
        self.assertNotIn('id="review-index"', page)
        self.assertNotIn('href="#evidence-', page)


class WalkCoverage(unittest.TestCase):
    """Every count on the page counts beats written, so a walk that stopped short
    reads as one that finished unless the plan is the denominator."""

    def session(self, plan=True):
        s = {"repo": "acme/widget", "number": 42}
        if plan:
            s["plan"] = [
                {"n": 1, "tier": "enabling", "what": "the helper", "where": "a.ts:1"},
                {"n": 2, "tier": "core", "what": "the feature", "where": "b.ts:2"},
                {"n": 3, "tier": "follow-through", "what": "call sites", "where": "c.ts:3"},
                {"n": 4, "tier": "risk", "what": "the migration", "where": "d.sql:4"},
            ]
        return s

    def final(self, beats, plan=True):
        return rr.render(self.session(plan), beats, "", {})

    def test_a_short_walk_names_the_count_and_every_beat_it_never_reached(self):
        html = self.final([beat(n=1, state="clean"), beat(n=2, state="clean")])
        self.assertIn("2 of 4 items read. Not read yet:", html)
        block = html.split('class="cov-left"')[1].split("</ul>")[0]
        self.assertIn(">3</span>", block)
        self.assertIn(">4</span>", block)
        self.assertIn("call sites", block)
        self.assertIn("the migration", block)
        self.assertNotIn("the helper", block)

    def test_only_the_risky_gap_is_marked_and_in_plain_words(self):
        html = self.final([beat(n=1, state="clean")])
        block = html.split('class="cov-left"')[1].split("</ul>")[0]
        self.assertEqual(block.count('<span class="cov-care">read carefully</span>'), 1)
        self.assertIn('the migration <span class="cov-care">read carefully</span>', block)
        for tier in ("core", "enabling", "follow-through"):
            self.assertNotIn(f">{tier}<", block)

    def test_a_finished_walk_says_so_and_lists_nothing(self):
        html = self.final([beat(n=n, state="clean") for n in (1, 2, 3, 4)])
        self.assertIn('<p class="coverage is-done">4 of 4 items read.</p>', html)
        self.assertNotIn("cov-left", html)
        self.assertNotIn("Not read yet", html)

    def test_a_beat_walked_off_plan_still_counts_in_the_denominator(self):
        html = self.final([beat(n=n, state="clean") for n in (1, 2, 3, 4, 9)])
        self.assertIn("5 of 5 items read", html)

    def test_a_session_with_no_plan_reports_what_it_walked(self):
        html = self.final([beat(n=1, state="clean")], plan=False)
        self.assertIn("1 of 1 items read", html)
        self.assertNotIn("Not read yet", html)

    def test_a_session_with_nothing_at_all_renders_no_coverage_block(self):
        self.assertNotIn("coverage", self.final([], plan=False))

    def test_skipped_tiers_are_reported_as_skipped_by_the_reviewer_not_unread(self):
        session = self.session()
        session["skipped_tiers"] = ["follow-through"]
        html = rr.render(session, [beat(n=1, state="clean"), beat(n=2, state="clean"), beat(n=4, state="clean")], "", {})
        self.assertIn("3 of 4 items read", html)
        self.assertIn("Skipped by you", html)
        self.assertNotIn("Not read yet", html)
        self.assertIn("call sites", html)

        partial = rr.render(session, [beat(n=1, state="clean"), beat(n=2, state="clean")], "", {})
        self.assertIn("Not read yet:", partial)
        self.assertIn("the migration", partial.split("Not read yet:")[1].split("</ul>")[0])
        self.assertNotIn("call sites", partial.split("Not read yet:")[1].split("</ul>")[0])
        self.assertIn("Skipped by you:", partial)
        self.assertIn("call sites", partial.split("Skipped by you:")[1])

    def test_malformed_plan_tier_renders_in_live_and_final_reports(self):
        session = {
            "repo": "acme/widget",
            "number": 42,
            "plan": [{"n": 1, "tier": [], "where": "a.py:1"}],
            "skipped_tiers": ["follow-through"],
        }
        live = rr.render(session, [], "", {}, live=True, phase="parked")
        final = rr.render(session, [], "", {})
        self.assertIn("0 of 1 items read. Not read yet:", live)
        self.assertIn("a.py:1", live)
        self.assertIn("0 of 1 items read. Not read yet:", final)
        self.assertIn("a.py:1", final)

    def test_the_final_render_carries_it_even_though_the_plan_track_does_not(self):
        beats = [beat(n=1, state="clean")]
        html = self.final(beats)
        # the track is --live only, which is how a partial walk published as complete
        self.assertNotIn('class="track"', html)
        self.assertIn("1 of 4 items read", html)
        live = rr.render(self.session(), beats, "", {}, live=True, phase="parked")
        self.assertIn("1 of 4 items read", live)
        self.assertEqual(live.count('class="coverage'), 1)

    def test_a_long_plan_entry_is_shortened_and_kept_whole_in_the_title(self):
        session = self.session()
        session["plan"][3]["what"] = (
            "the lock order: 0109's revision trigger inverts it, both performDelete "
            "paths are rewritten to match, and the real-Postgres lanes are the proof"
        )
        html = rr.render(session, [beat(n=1, state="clean")], "", {})
        self.assertIn(
            "the lock order: 0109's revision trigger inverts it, "
            'both performDelete paths are… <span class="cov-care">read carefully</span></span>',
            html,
        )
        self.assertIn('real-Postgres lanes are the proof"><span class="cov-n">4', html)


class DelegatedActionControls(unittest.TestCase):
    def flag(self, **kw):
        return beat(
            state="flag",
            slots={"what": "x", "proof": "a.ts:1", "risk": "r", "fix": "f"},
            **kw,
        )

    def render(self, session, b):
        return rr.render(session, [b], "", {}, live=True)

    def test_branch_flags_offer_implementation_through_the_compatible_action(self):
        html = self.render(
            {"repo": "r", "audience": {"mode": "branch"}}, self.flag()
        )

        self.assertIn(
            '<button class="act primary" data-action="accept">Implement</button>',
            html,
        )
        self.assertNotIn(">Accept</button>", html)
        self.assertIn("Implement asks the agent to apply, verify and commit", html)

    def test_review_flags_offer_inclusion_through_the_compatible_action(self):
        html = self.render(
            {"repo": "r", "audience": {"mode": "review"}}, self.flag()
        )

        self.assertIn(
            '<button class="act primary" data-action="accept">Include in review</button>',
            html,
        )
        self.assertIn("Final after confirmation", html)
        self.assertIn("Your words stay on this item. The agent drafts the GitHub comment separately.", html)
        self.assertIn("You approve the full review before posting.", html)
        self.assertIn("Drop dismisses this item. Pick a category and type why. Both stay in the local report.", html)

    def test_report_flags_offer_inclusion_in_the_local_report(self):
        html = self.render(report_session(), self.flag())

        self.assertIn(
            '<button class="act primary" data-action="accept">Include in report</button>',
            html,
        )
        self.assertIn("Outcome: report only", html)
        self.assertIn("Include in report adds the finding to the local report without posting it.", html)
        self.assertNotIn("Include in review", html)

        included = rr.render(
            report_session(),
            [beat(state="accepted", delivery={"state": "none"})],
            "",
            {},
        )
        self.assertIn("Included in report", included)

        malformed = report_session()
        malformed["lands"] = [{
            "state": "ready",
            "what": "external work",
            "where": "elsewhere",
        }]
        without_lands = rr.render(malformed, [self.flag()], "", {})
        self.assertNotIn("What lands", without_lands)

    def test_unproven_report_flags_do_not_offer_inclusion(self):
        invalid = self.flag()
        invalid["slots"]["proof"] = "trust me"

        html = self.render(report_session(), invalid)

        self.assertIn("Complete finding evidence before inclusion", html)
        self.assertNotIn('data-action="accept">Include in report</button>', html)

    def test_a_pr_audience_that_conflicts_with_frozen_lifecycle_is_blocked(self):
        html = self.render(
            {
                "repo": "r",
                "audience": {"mode": "report"},
                "target": {
                    "kind": "github_pr",
                    "state": "open",
                    "merged_at": None,
                    "trusted_context_sha256": "a" * 64,
                },
                "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
            },
            self.flag(),
        )

        self.assertIn("PR session requires a supervised replacement", html)
        self.assertNotIn('data-action="accept"', html)

    def test_historical_pr_branch_flags_require_replacement(self):
        html = self.render(
            {
                "repo": "r",
                "audience": {"mode": "branch"},
                "target": {
                    "kind": "github_pr",
                    "state": "open",
                    "merged_at": None,
                    "trusted_context_sha256": "a" * 64,
                },
                "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
            },
            self.flag(),
        )

        self.assertIn("PR session requires a supervised replacement", html)
        self.assertNotIn('data-action="accept"', html)
        self.assertIn('data-action="drop"', html)

    def test_no_exec_review_flags_still_offer_inclusion(self):
        html = self.render(
            {
                "repo": "r",
                "audience": {"mode": "review"},
                "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
            },
            self.flag(),
        )

        self.assertIn("Include in review", html)

    def test_a_pre_target_legacy_pr_hides_implementation(self):
        html = self.render(
            {
                "repo": "acme/widget",
                "number": 7,
                "legacy_pr": {"repo": "acme/widget", "number": 7},
                "audience": {"mode": "branch"},
            },
            self.flag(),
        )

        self.assertIn("PR session requires a supervised replacement", html)
        self.assertNotIn('data-action="accept"', html)
        self.assertIn('data-action="note">Save note</button>', html)
        self.assertIn("Execution: No-exec, legacy PR", html)

    def test_a_contextless_legacy_review_cannot_queue_delivery(self):
        html = self.render(
            {
                "repo": "acme/widget",
                "audience": {"mode": "review"},
                "target": {"kind": "github_pr"},
                "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
            },
            self.flag(),
        )

        self.assertIn("PR session requires a supervised replacement", html)
        self.assertNotIn("Include in review", html)
        self.assertNotIn('data-action="accept"', html)

    def test_the_execution_policy_is_visible_in_the_masthead(self):
        html = self.render(
            {
                "repo": "r",
                "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
            },
            self.flag(),
        )

        self.assertIn("Execution: No-exec", html)
        self.assertIn("Trust: untrusted PR head", html)

    def test_decision_only_flags_record_the_decision_directly(self):
        html = self.render(
            {"repo": "r", "audience": {"mode": "branch"}},
            self.flag(resolution_kind="decision"),
        )

        self.assertIn(
            '<button class="act primary" data-action="decide">Record decision</button>',
            html,
        )
        self.assertIn('placeholder="record the decision in your own words"', html)
        self.assertIn("Record decision saves your answer and closes this question.", html)
        self.assertNotIn("Implement asks", html)
        self.assertIn("['decide', 'question'].includes(button.dataset.action)", html)
        self.assertIn("!(note && note.value.trim())", html)
        self.assertIn("enter the decision first", html)
        self.assertNotIn('data-action="accept"', html)

    def test_pending_delivery_is_described_by_audience(self):
        branch = rr.render(
            {"repo": "r", "audience": {"mode": "branch"}},
            [beat(
                state="accepted",
                delivery={"state": "pending", "kind": "commit"},
            )],
            "",
            {},
        )
        review = rr.render(
            {"repo": "r", "audience": {"mode": "review"}},
            [beat(
                state="accepted",
                delivery={"state": "pending", "kind": "review"},
            )],
            "",
            {},
        )

        self.assertIn("Implementation pending", branch)
        self.assertIn("Included, review pending", review)

    def test_failed_delivery_shows_the_failure_and_next_attempt(self):
        html = rr.render(
            {"repo": "r", "audience": {"mode": "branch"}},
            [beat(state="accepted", delivery={
                "state": "failed",
                "kind": "commit",
                "error": "tests <failed>",
                "owed": "repair `fixture.py:2`",
            })],
            "",
            {},
        )

        self.assertIn("Implementation failed", html)
        self.assertIn("tests &lt;failed&gt;", html)
        self.assertIn("Next attempt:", html)
        self.assertIn("repair <code>fixture.py:2</code>", html)

    def test_historical_pr_commit_delivery_requires_replacement(self):
        session = {
            "repo": "r",
            "audience": {"mode": "branch"},
            "target": {
                "kind": "github_pr",
                "state": "open",
                "merged_at": None,
                "trusted_context_sha256": "frozen",
            },
        }
        html = rr.render(
            session,
            [beat(state="accepted", delivery={
                "state": "pending",
                "kind": "commit",
            })],
            "",
            {},
        )
        failed = rr.render(
            session,
            [beat(state="accepted", delivery={
                "state": "failed",
                "kind": "commit",
                "error": "tests failed",
                "owed": "repair the fixture",
            })],
            "",
            {},
        )

        self.assertIn("Blocked, replacement required", html)
        self.assertIn("Do not publish or execute this delivery", html)
        self.assertNotIn("Implementation pending", html)
        self.assertIn("Recorded failure: tests failed", failed)
        self.assertIn("Previously recorded obligation: repair the fixture", failed)
        self.assertNotIn("Implementation failed", failed)
        self.assertNotIn("Next attempt:", failed)

    def test_contextless_pr_review_delivery_requires_replacement(self):
        sessions = (
            {
                "repo": "r",
                "audience": {"mode": "review"},
                "target": {"kind": "github_pr"},
                "execution_policy": {"trust": "untrusted", "mode": "no_exec"},
            },
            {
                "repo": "r",
                "number": 7,
                "audience": {"mode": "review"},
                "legacy_pr": {"repo": "r/project", "number": 7},
            },
        )
        for session in sessions:
            with self.subTest(session=session):
                html = rr.render(
                    session,
                    [beat(state="accepted", delivery={
                        "state": "pending",
                        "kind": "review",
                    })],
                    "",
                    {},
                )

                self.assertIn("Blocked, replacement required", html)
                self.assertIn("Do not publish or execute this delivery", html)
                self.assertNotIn("Included, review pending", html)

    def test_failed_review_delivery_names_publication(self):
        html = rr.render(
            {"repo": "r", "audience": {"mode": "review"}},
            [beat(state="accepted", delivery={
                "state": "failed",
                "kind": "review",
                "error": "request rejected",
                "owed": "retry the post",
            })],
            "",
            {},
        )

        self.assertIn("Review publication failed", html)

    def test_malformed_report_delivery_uses_report_specific_labels(self):
        pending = rr.render(
            report_session(),
            [beat(state="accepted", delivery={
                "state": "pending",
                "kind": "review",
            })],
            "",
            {},
        )
        failed = rr.render(
            report_session(),
            [beat(state="accepted", delivery={
                "state": "failed",
                "kind": "review",
            })],
            "",
            {},
        )

        self.assertIn("Report inclusion pending", pending)
        self.assertIn("Report inclusion failed", failed)
        self.assertNotIn("review pending", pending)
        self.assertNotIn("Review publication", failed)


class CitedLocations(unittest.TestCase):
    """`where` is unvalidated agent prose, so a link exists only where it resolves."""

    PATHS = (
        "apps/web/src/lib/mcp/scopes.ts",
        "apps/web/src/lib/mcp/scopes.test.ts",
        "packages/database/src/service.ts",
        "apps/web/src/service.ts",
    )
    TARGET = {"kind": "github_pr", "repo": "acme/widget", "head_sha": "b" * 40}

    def rendered(self, where, paths=None):
        return rr.where_html(
            where, self.PATHS if paths is None else paths, self.TARGET
        )

    def test_an_exact_path_with_a_line_links_into_the_frozen_head(self):
        out = self.rendered("apps/web/src/lib/mcp/scopes.ts:53")

        self.assertIn(
            'href="https://github.com/acme/widget/blob/%s/'
            'apps/web/src/lib/mcp/scopes.ts#L53"' % ("b" * 40),
            out,
        )
        self.assertIn(">apps/web/src/lib/mcp/scopes.ts:53</a>", out)

    def test_a_unique_suffix_resolves_because_beats_cite_the_short_name(self):
        out = self.rendered("scopes.test.ts:15-22")

        self.assertIn("/apps/web/src/lib/mcp/scopes.test.ts#L15", out)

    def test_an_ambiguous_suffix_resolves_to_nothing_rather_than_a_guess(self):
        self.assertNotIn("<a", self.rendered("service.ts"))

    def test_the_locations_that_resolve_link_beside_the_ones_that_do_not(self):
        out = self.rendered(
            "apps/web/src/lib/mcp/scopes.ts:53 + materializeContext"
        )

        self.assertEqual(out.count("<a "), 1)
        self.assertIn("+ materializeContext", out)

    def test_a_trailing_separator_stays_outside_the_link(self):
        out = self.rendered("apps/web/src/lib/mcp/scopes.ts:53, 328-331")

        self.assertIn(">apps/web/src/lib/mcp/scopes.ts:53</a>,", out)
        self.assertNotIn("328-331</a>", out)

    def test_prose_shaped_like_a_path_is_left_alone(self):
        for token in ("tasks:claim", "dd.fix", "tasks.title", "packages/db/**"):
            self.assertNotIn("<a", self.rendered(token), token)

    def test_a_hostile_scheme_never_reaches_an_href(self):
        for token in (
            "javascript:alert(1)",
            "JaVaScRiPt:alert(document.domain)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "//evil.example/p",
        ):
            self.assertNotIn("<a", self.rendered(token), token)

    def test_an_attribute_break_out_cannot_ride_in_on_a_resolving_path(self):
        out = self.rendered('apps/web/src/lib/mcp/scopes.ts:53" onmouseover="alert(1)')

        self.assertNotIn("<a", out)
        self.assertNotIn("onmouseover=\"alert(1)\">", out)

    def test_nothing_links_when_the_session_has_no_frozen_diff(self):
        self.assertNotIn("<a", self.rendered("apps/web/src/lib/mcp/scopes.ts:53", ()))

    def test_a_branch_target_offers_no_allowlist_so_the_page_keeps_plain_text(self):
        html = rr.render(
            {"repo": "r", "audience": {"mode": "branch"}},
            [beat(where="apps/web/src/lib/mcp/scopes.ts:53")],
            "",
            {},
        )

        self.assertNotIn("<a href", html)
        self.assertIn("apps/web/src/lib/mcp/scopes.ts:53", html)


class ReviewRecommendation(unittest.TestCase):
    def session(self, **changes):
        return dict({
            "repo": "acme/widget",
            "recommendation": "Request changes: the authorization check is missing.",
            "plan": [{"n": 1}, {"n": 2}],
        }, **changes)

    def flag(self, n=1, **changes):
        return beat(n=n, state="flag", slots={
            "what": "authorization is missing", "proof": "app.py:4",
            "risk": "another tenant can read records", "fix": "check the tenant",
        }, decision={
            "question": "Include the authorization finding in the review or drop it?",
            "recommendation": "Include in review so the author adds the tenant check.",
        }, **changes)

    def test_recommendation_leads_the_page_before_context_and_counts(self):
        session = self.session(
            reconstruction="what the change does", claim_check="holds", facts=["3 files"],
        )
        page = rr.render(session, [self.flag(), beat(n=2)], "", {})
        markers = ("Request changes:", "What this change is", 'class="counts"',
                   'class="frame"', 'class="facts"')
        self.assertEqual([page.index(m) for m in markers], sorted(page.index(m) for m in markers))

    def test_live_fragment_counts_only_unresolved_flags(self):
        states = [self.flag(), self.flag(n=2), beat(n=3, state="accepted"),
                  beat(n=4, state="decided", call="keep owner-only"),
                  beat(n=5, state="dropped"), beat(n=6)]
        fragment = rr.body_html(self.session(), states, {}, live=True, phase="parked")
        self.assertIn("Request changes:", fragment)
        self.assertIn("2 decisions owed", fragment)
        states[0] = dict(states[0], state="accepted")
        states[1] = dict(states[1], state="decided", call="keep owner-only")
        resolved = rr.body_html(self.session(), states, {}, live=True, phase="done")
        self.assertIn("0 decisions owed", resolved)

    def test_the_summary_lists_each_open_question_and_the_next_step(self):
        second = self.flag(n=2)
        second["decision"] = dict(second["decision"], question="Keep or revert the cache change?")
        page = rr.render(self.session(audience={"mode": "review"}),
                         [self.flag(), second, beat(n=3)], "", {})
        summary = page.split('class="assessment"')[1].split("</section>")[0]
        self.assertIn('<a href="#evidence-1">Item 1</a>: Include the authorization finding', summary)
        self.assertIn('<a href="#evidence-2">Item 2</a>: Keep or revert the cache change?', summary)
        self.assertIn("Nothing reaches GitHub until you post the whole review at the end.", summary)
        self.assertLess(summary.index('class="asks"'), summary.index("What this change is")
                        if "What this change is" in summary else len(summary))
        self.assertIn('id="item-2"', page)
        legacy = self.flag()
        legacy.pop("decision")
        old = rr.render(self.session(audience={"mode": "review"}), [legacy], "", {})
        self.assertIn('<a href="#evidence-1">Item 1</a>: Include in review or drop this finding?', old)

    def test_a_finished_review_is_labelled_final_and_says_nothing_is_waiting(self):
        done = rr.render(self.session(), [beat(n=1), beat(n=2)], "", {})
        self.assertIn("<h2>Final recommendation</h2>", done)
        self.assertIn("The review is complete. Nothing is waiting on you.", done)
        owed = rr.render(self.session(), [self.flag(), beat(n=2)], "", {})
        self.assertIn("<h2>Recommendation</h2>", owed)
        self.assertNotIn("Nothing is waiting on you", owed)
        partial = rr.render(self.session(), [beat(n=1)], "", {})
        self.assertIn("<h2>Provisional recommendation</h2>", partial)
        self.assertNotIn("Nothing is waiting on you", partial)
        # every item read but the walk has not said done: not final yet
        walking = rr.render(self.session(), [beat(n=1), beat(n=2)], "", {}, live=True, phase="parked")
        self.assertIn("<h2>Recommendation</h2>", walking)
        self.assertNotIn("Nothing is waiting on you", walking)
        ended = rr.render(self.session(), [beat(n=1), beat(n=2)], "", {}, live=True, phase="done")
        self.assertIn("<h2>Final recommendation</h2>", ended)

    def test_posted_review_and_remaining_human_verification_are_distinct(self):
        target = pr_target(state="open")
        url = "https://github.com/acme/widget/pull/42#pullrequestreview-19"
        session = self.session(target=target, audience={"mode": "review"},
                               lands=[{"state": "landed", "where": url}])
        beats = [beat(state="accepted", landed=url), beat(n=2, state="unverified")]
        summary = rr.render(session, beats, "", {}, is_stored=True).split("</section>")[0]
        self.assertIn("Final recommendation", summary)
        self.assertIn("Read the unverified items", summary)
        self.assertEqual(summary.count(f'href="{url}"'), 1)
        self.assertNotIn("Nothing is waiting on you", summary)
        self.assertEqual(rr.posted_review_links(session, [], True), [url])
        self.assertEqual(rr.posted_review_links(session, beats, False), [])
        for artifact in (url.replace("/42#", "/43#"), url + "?continue=elsewhere", "javascript:void(0)"):
            self.assertEqual(rr.posted_review_links(dict(session, lands=[]),
                             [beat(state="accepted", landed=artifact)], True), [])

    def test_posting_does_not_clear_a_merge_blocker(self):
        review = self.session(audience={"mode": "review", "why": "the frozen PR is open"},
                              lands=[{"state": "landed", "where": "https://example.org/42"}])
        finding = beat(state="accepted", landed="https://example.org/42", blocks_merge=True,
                       claim="Unescaped <title> in the report")
        other = beat(n=2, state="accepted", landed="https://example.org/42", blocks_merge=False)
        page = rr.render(review, [finding, other], "", {})
        summary = page.split("</section>")[0]
        self.assertIn("1 merge blocker", summary)
        self.assertIn('href="#evidence-1"', summary)
        self.assertIn("Unescaped &lt;title&gt;", summary)
        self.assertNotIn('href="#evidence-2"', summary)
        self.assertIn("PR author", summary)
        self.assertIn("before merging", summary)
        self.assertNotIn("Nothing is waiting on you", summary)
        self.assertIn(">Posted</span>", page)
        self.assertNotIn("the frozen PR is open", page)

    def test_legacy_and_nonblocking_findings_have_different_merge_advice(self):
        review = self.session(audience={"mode": "review"})
        item = beat(state="accepted", landed="https://example.org/42")
        for impact in ({}, {"blocks_merge": "false"}):
            page = rr.render(review, [dict(item, **impact), beat(n=2)], "", {})
            summary = page.split("</section>")[0]
            self.assertIn("Merge impact unknown", summary)
            self.assertIn('href="#evidence-1"', summary)
            self.assertNotIn("No merge blockers", summary)
        dismissed = beat(n=2, state="dropped", blocks_merge=True)
        page = rr.render(review, [dict(item, blocks_merge=False), dismissed], "", {})
        self.assertIn("No merge blockers flagged", page)
        self.assertIn("maintainer", page)
        self.assertNotIn("Safe to merge", page)

    def test_a_mixed_review_does_not_classify_an_unknown_finding_as_blocking(self):
        session = self.session(audience={"mode": "review"})
        known = beat(state="accepted", landed="review", blocks_merge=True)
        legacy = beat(state="accepted", n=2, landed="review")
        summary = rr.render(session, [legacy, known], "", {}).split("</section>")[0]
        self.assertIn("1 merge blocker", summary)
        self.assertIn('Impact unknown · <a href="#evidence-2">Item 2</a>', summary)
        self.assertIn("Verify the changes before merging", summary)

    def test_an_open_decision_is_distinct_from_a_blocker(self):
        review = self.session(audience={"mode": "review"})
        ask = dict(self.flag(), blocks_merge=False)
        page = rr.body_html(review, [ask, beat(n=2)], {}, live=True, phase="parked")
        summary = page.split("</section>")[0]
        self.assertIn("1 decision owed", summary)
        self.assertIn("Decide", summary)
        self.assertIn(ask["decision"]["question"], summary)
        self.assertNotIn("1 merge blocker", summary)
        self.assertNotIn("Nothing is waiting", summary)

    def test_remaining_work_links_to_evidence_and_does_not_imply_clearance(self):
        review = self.session(audience={"mode": "review"})
        for items, expected in (
            ([beat(n=1)], "Finish reviewing"),
            ([beat(n=1), beat(n=2, state="unverified")], 'href="#evidence-2"'),
            ([beat(n=1), beat(n=2, state="accepted", blocks_merge=True)], "Preview"),
        ):
            with self.subTest(expected=expected):
                summary = rr.render(review, items, "", {}).split("</section>")[0]
                self.assertIn(expected, summary)
                self.assertNotIn("Nothing is waiting", summary)

    def test_static_review_with_unverified_items_shows_its_limits_before_expansion(self):
        session = self.session(audience={"mode": "review"}, execution_policy={"mode": "no_exec"})
        page = rr.render(session, [beat(n=1), beat(n=2, state="unverified")], "", {})
        summary = page.split("</summary>")[0]
        self.assertIn("Verification needed", summary)
        self.assertIn("Static inspection", summary)
        self.assertIn("Check the remaining evidence", summary)
        self.assertNotIn("No open findings", summary)

    def test_review_errors_and_failed_posts_do_not_prompt_for_another_post(self):
        review = self.session(audience={"mode": "review"})
        items = [beat(n=1), beat(n=2, state="accepted", blocks_merge=True, delivery={"state": "failed"})]
        for problems, expected in (({}, "Check the failed delivery"), ({1: ["bad proof"]}, "Review needs correction")):
            with self.subTest(problems=problems):
                summary = rr.render(review, items, "", problems).split("</section>")[0]
                self.assertIn(expected, summary)
                self.assertNotIn("approve it before posting", summary)
                if problems:
                    self.assertIn('<details class="review-details" open>', summary)

    def test_a_blocked_session_does_not_promise_the_blocked_action(self):
        page = rr.render(self.session(target={"kind": "github_pr", "repo": "a/b", "number": 1}),
                         [self.flag()], "", {})
        summary = page.split('class="assessment"')[1].split("</section>")[0]
        self.assertIn("Implementing is blocked for this session", summary)
        self.assertNotIn("Implement applies the stated fix", summary)

    def test_every_flag_names_the_decision_and_recommendation(self):
        policy = self.flag(n=2, resolution_kind="decision")
        policy["decision"] = {
            "question": "Keep owner-only access or allow tenant-wide access?",
            "recommendation": "Keep owner-only access until sharing is designed.",
        }
        for live in (False, True):
            page = rr.render(self.session(), [self.flag(), policy], "", {}, live=live)
            for item in (self.flag(), policy):
                self.assertIn(item["decision"]["question"], page)
                self.assertIn(item["decision"]["recommendation"], page)

    def test_partial_static_and_unverified_reviews_are_qualified(self):
        session = self.session(execution_policy={"mode": "no_exec"})
        page = rr.render(session, [beat(state="unverified")], "", {1: ["bad proof"]})
        for phrase in ("Provisional recommendation", "1 planned item not reviewed",
                       "1 item unverified", "validation problems",
                       "Static inspection only; runtime behavior was not verified"):
            self.assertIn(phrase, page)

    def test_unknown_coverage_and_missing_assessment_never_invent_approval(self):
        page = rr.render({"repo": "r"}, [beat()], "", {})
        self.assertIn("Recommendation not recorded", page)
        self.assertIn("completeness is unknown", page)
        self.assertNotIn("Safe to merge", page)

    def test_live_fragment_qualifies_session_validation_problems(self):
        fragment = rr.body_html(
            self.session(), [beat(n=1), beat(n=2)], {}, live=True,
            validation_problems=["session cursor mismatch"],
        )
        self.assertIn("Provisional recommendation", fragment)
        self.assertIn("validation problems", fragment)

    def test_included_findings_are_not_reported_as_fixes(self):
        session = dict(report_session(), recommendation="Address the authorization finding.",
                       plan=[{"n": 1}])
        page = rr.render(session, [beat(state="accepted")], "", {})
        self.assertIn("1 finding included in the report. Including a finding does not fix the issue it describes.", page)

    def test_legacy_flags_show_the_choice_without_guessing_a_recommendation(self):
        item = self.flag()
        item.pop("decision")
        page = rr.render(self.session(audience={"mode": "review"}), [item], "", {})
        self.assertIn("Include in review or drop this finding?", page)
        self.assertIn("Recommended option not recorded", page)

    def test_authored_assessment_and_decisions_cannot_insert_html(self):
        item = self.flag()
        item["decision"] = {"question": "<img src=x>", "recommendation": "<script>bad</script>"}
        page = rr.render(self.session(recommendation="<svg onload=bad>"), [item], "", {})
        for tag in ("<img", "<script>", "<svg"):
            self.assertNotIn(tag, page)
        self.assertIn("&lt;img", page)


class DroppedRendering(unittest.TestCase):
    """A dropped beat says which kind of miss it was, open and folded; a beat dropped
    before the field existed keeps reading as the reviewer's call."""

    def test_the_reason_is_spelled_out_open_and_folded(self):
        dropped = beat(state="dropped", call="the PR did not add this", reason="pre-existing")
        self.assertIn("Dropped as pre-existing · item 1", rr.beat_html(dropped, [], True))
        folded = rr.beat_html(dropped, [], False)
        self.assertIn('<span class="b-why">· pre-existing</span>', folded)
        self.assertIn("not worth it", rr.beat_html(
            beat(state="dropped", call="x", reason="not-worth-it"), [], True))

    def test_a_legacy_drop_without_a_reason_stays_the_reviewers_call(self):
        page = rr.beat_html(beat(state="dropped", call="no"), [], True)
        self.assertIn("Your call · item 1", page)
        self.assertNotIn("Dropped as", page)
        self.assertNotIn("b-why", rr.beat_html(beat(state="dropped", call="no"), [], False))

    def test_picking_a_reason_disarms_an_armed_drop(self):
        """A chip is another button, so it answers no to an armed Drop; otherwise the
        second click would send a reason the confirmation never asked about."""
        page = rr.render({"repo": "r", "audience": {"mode": "branch"}}, [beat()], "", {}, live=True)
        self.assertIn("function pick(button) {\n    disarm();", page)

    def test_a_reason_on_a_beat_that_is_not_dropped_is_ignored(self):
        page = rr.beat_html(beat(state="accepted", call="yes", reason="wrong"), [], True)
        self.assertIn("Your call · item 1", page)


class QuestionRendering(unittest.TestCase):
    def question(self, **changes):
        item = {
            "seq": 1, "question": "Is this proven?", "state": "produced",
            "answer": None, "evidence": None,
        }
        item.update(changes)
        return item

    def test_pending_question_is_distinct_from_the_reviewers_call(self):
        page = rr.beat_html(beat(questions=[self.question()]), [], True)
        self.assertIn("Your question", page)
        self.assertIn("Is this proven?", page)
        self.assertIn("Awaiting an answer", page)
        self.assertNotIn("Your call", page)

    def test_answer_names_the_evidence_limit_and_keeps_question_order(self):
        questions = [
            self.question(state="acked", answer="Not proven at runtime.",
                          evidence="Static inspection only: a.ts:1."),
            self.question(seq=2, question="What remains unchecked?"),
        ]
        page = rr.beat_html(beat(questions=questions), [], True)
        self.assertLess(page.index("Is this proven?"), page.index("What remains unchecked?"))
        self.assertIn("Not proven at runtime.", page)
        self.assertIn("Evidence and limits", page)
        self.assertIn("Static inspection only: a.ts:1.", page)

    def test_question_answer_and_evidence_are_escaped(self):
        value = '<script>alert("x")</script>'
        item = self.question(state="applied", question=value, answer=value, evidence=value)
        page = rr.beat_html(beat(questions=[item]), [], True)
        self.assertNotIn("<script>", page)
        self.assertEqual(page.count("&lt;script&gt;"), 3)

    def test_abandoned_question_does_not_look_answered_or_pending(self):
        page = rr.beat_html(beat(questions=[self.question(state="abandoned")]), [], True)
        self.assertIn("Question closed without an answer", page)
        self.assertNotIn("Awaiting an answer", page)

    def test_question_history_does_not_change_decisions_owed(self):
        session = {"recommendation": "Check the outstanding finding.", "plan": [{"n": 1}]}
        item = beat(state="flag", questions=[self.question(state="acked", answer="No.", evidence="Not verified.")])
        self.assertEqual(rr.assessment(session, [item], {})[3], 1)

    def test_asking_is_available_on_every_existing_state(self):
        for state in ("clean", "unverified", "flag", "accepted", "decided", "dropped"):
            with self.subTest(state=state):
                page = rr.beat_html(beat(state=state), [], True, live=True)
                self.assertIn('data-action="question">Ask question</button>', page)
                self.assertIn('data-action="note">Save note</button>', page)
                self.assertNotIn('data-action="question"', rr.beat_html(beat(state=state), [], True))

    def test_old_notes_are_not_reclassified(self):
        page = rr.beat_html(beat(call="Is this proven?"), [], True)
        self.assertIn("Your call", page)
        self.assertNotIn("Your question", page)


class TheBeatCard(unittest.TestCase):
    """A cold reader could not tell the quoted diff from the proposed fix, nor what an
    accepted finding became."""

    def flag(self, **changes):
        return beat(**{"n": 1, "state": "flag", "diff": ["+  guard(tenant)"], "slots": {
            "what": "w", "proof": "a.ts:1", "risk": "r", "fix": "add the tenant check",
        }, **changes})

    def test_the_quote_is_captioned_and_fix_follows_it(self):
        html = rr.render({"repo": "r"}, [self.flag()], "", {})
        self.assertIn('<span class="diff-cap">Quoted from the change</span>', html)
        self.assertLess(html.index('class="diff"'), html.index('<dt class="fix">'))
        self.assertLess(html.index("<dt class=\"what\">"), html.index('class="diff"'))
        self.assertIn('<dl class="slots fix-row"><dt class="fix">fix</dt>', html)

    def test_quoted_lines_keep_their_revision_and_question_after_a_rename(self):
        patch = (b"--- a/old.py\n+++ b/new.py\n@@ -20,2 +7,3 @@\n"
                 b"-return 1\n+return 2\n+return 3\n tail\n")
        sources = rr.quote_sources(patch)
        question = {"question": "old.py:20 (before): Why was this removed?", "state": "acked",
                    "answer": "The old default changed.", "evidence": "The frozen diff."}
        item = self.flag(where="new.py:7", diff=["-return 1", "+return 2", " tail"],
                         questions=[question])
        for live in (False, True):
            page = rr.render({"repo": "r"}, [item], "", {}, live=live, sources=sources)
            self.assertIn('class="quote-path">new.py</code>', page)
            self.assertIn("old.py · Before 20", page)
            self.assertIn("Head 7", page)
            self.assertIn("Head 9", page)
            self.assertIn('class="tok-keyword">return</span>', page)
            self.assertEqual(page.count("The old default changed."), 1)
            self.assertLess(page.index("Before 20"), page.index("The old default changed."))
            self.assertLess(page.index("The old default changed."), page.index("Head 7"))
            self.assertEqual('data-quote="new.py:7 (head): "' in page, live)

    def test_ambiguous_and_unmatched_quotes_never_inherit_the_finding_line(self):
        sources = rr.quote_sources(b"--- a/app.py\n+++ b/app.py\n@@ -0,0 +9,2 @@\n+x\n+x\n")
        item = self.flag(where="app.py:9", diff=["+x", "+<other>"])
        page = rr.render({"repo": "r"}, [item], "", {}, live=True, sources=sources)
        self.assertIn('>Quote 1</span>', page)
        self.assertIn('>Quote 2</span>', page)
        self.assertIn('+&lt;other&gt;', page)
        self.assertNotIn('data-quote="app.py:9', page)
        self.assertIn("exact source line could not be verified", page)

    def test_trailing_space_path_cannot_supply_another_files_line(self):
        sources = rr.quote_sources(b"--- a/name \t\n+++ b/name \t\n@@ -0,0 +9 @@\n+wrong\n"
                                   b"--- a/name\n+++ b/name\n@@ -0,0 +1 @@\n+right\n")
        self.assertEqual(sources["name"], {"+right": ("name", "head", 1)})
        self.assertEqual(sources["name "], {"+wrong": ("name ", "head", 9)})

    def test_an_accepted_finding_says_what_it_became(self):
        review = {"repo": "r", "audience": {"mode": "review"}}
        posted = self.flag(state="accepted", landed="https://x/pull/1#r1")
        self.assertIn("posted to the PR as a review comment; the change itself is not altered",
                      rr.render(review, [posted], "", {}))
        queued = rr.render(review, [self.flag(state="accepted")], "", {}, live=True, phase="parked")
        self.assertIn("goes out with the review you post at the end", queued)
        report = rr.render(dict(report_session(), plan=[{"n": 1}]), [self.flag(state="accepted")], "", {})
        self.assertIn("You included this finding in the report.", report)
        branch = rr.render({"repo": "r"}, [self.flag(state="accepted", landed="abc123")], "", {})
        self.assertIn("You chose Implement. The fix was applied and committed.", branch)
        unlanded = rr.render({"repo": "r"}, [self.flag(state="accepted")], "", {})
        self.assertIn("You chose Implement. Nothing has landed yet.", unlanded)
        self.assertNotIn("being applied", unlanded)
        failed = self.flag(state="accepted", delivery={"state": "failed", "kind": "review"})
        self.assertNotIn('class="outcome"', rr.render(review, [failed], "", {}))
        self.assertNotIn('class="outcome"', rr.render(review, [self.flag()], "", {}))


class OneNamePerState(unittest.TestCase):
    """Readers stopped on "needs your call" beside "decisions owed", and on ACCEPTED under a
    button that said Include in review."""

    def test_tiers_stay_off_the_item_line(self):
        html = rr.render({"repo": "r"}, [beat(n=1, tier="risk", state="clean")], "", {})
        self.assertNotIn("b-tier", html)
        self.assertNotIn(">risk<", html.split('class="beat')[1].split("</summary>")[0])

    def test_the_owed_count_has_one_name_everywhere(self):
        flag = beat(n=1, state="flag", slots={"what": "w", "proof": "a:1", "risk": "r", "fix": "f"})
        html = rr.render({"repo": "r"}, [flag], "", {})
        self.assertIn("1 decision owed", html)
        self.assertIn('<span class="k">decisions owed</span>', html)
        self.assertIn("<h2>Decisions owed</h2>", html)
        self.assertNotIn("needs your call", html.lower())

    def test_an_accepted_finding_is_named_for_its_button(self):
        accepted = beat(n=1, state="accepted", landed="https://x/pull/1#r1")
        review = rr.render({"repo": "r", "audience": {"mode": "review"}}, [accepted], "", {})
        self.assertIn('<span class="state">INCLUDED</span>', review)
        self.assertNotIn("ACCEPTED", review)
        self.assertIn('<span class="k">decided</span>', review)
        branch = rr.render({"repo": "r"}, [dict(accepted, landed="abc123")], "", {})
        self.assertIn('<span class="state">IMPLEMENTED</span>', branch)
        live = rr.render({"repo": "r", "plan": [{"n": 1}, {"n": 2}]}, [dict(accepted, landed="abc123")],
                         "", {}, live=True, phase="parked")
        self.assertIn("· implemented", live)
        pending = rr.render({"repo": "r"}, [dict(accepted, landed=None)], "", {})
        self.assertIn('<span class="state">TO IMPLEMENT</span>', pending)


class TheFrame(unittest.TestCase):
    """Orient and plan happen before the page exists, so the page is where they survive."""

    SESSION = {
        "repo": "acme/widget", "number": 42, "title": "t",
        "facts": ["merged, 3 files"],
        "reconstruction": "closes the hole `S0` left",
        "claim_check": "the body holds up",
        "orient_call": "confirm",
        "plan_call": "Walk it in this order",
    }

    def test_a_session_without_one_renders_none_of_it(self):
        html = rr.render({"repo": "r", "facts": ["x"]}, [], "", {})
        self.assertNotIn('class="frame"', html)

    def test_a_final_page_keeps_context_after_the_review_assessment(self):
        html = rr.render(self.SESSION, [], "", {})
        order = [
            html.index(marker)
            for marker in ("</h1>", 'id="live-body"', '<details class="frame" open>', 'class="facts"')
        ]
        self.assertEqual(order, sorted(order))
        self.assertIn('<h3>What this change is</h3><p class="change">closes the hole <code>S0</code> left</p>', html)
        self.assertIn("<dd>the body holds up</dd>", html)

    def test_a_live_walk_folds_it_and_each_answer_sits_beside_its_question(self):
        html = rr.render(self.SESSION, [], "", {}, live=True, phase="parked")
        frame = html.split('<details class="frame">')[1].split("</details>")[0]
        self.assertIn('<summary><span class="frame-k">How this review was framed</span></summary>', frame)
        self.assertIn(
            '<dt class="frame-q">Is the summary of this change right?</dt>'
            "<dd>You answered <q>confirm</q></dd>", frame)
        self.assertIn(
            '<dt class="frame-q">In what order should the items be read?</dt>'
            "<dd>You answered <q>Walk it in this order</q></dd>", frame)

    def test_prose_with_no_recorded_answer_is_still_labelled(self):
        html = rr.render({"repo": "r", "claim_check": "the body holds up"}, [], "", {})
        self.assertIn('<summary><span class="frame-k">How this review was framed</span></summary>', html)

    def test_the_reconstruction_leads_as_what_the_change_is_and_leaves_the_frame(self):
        html = rr.render(self.SESSION, [], "", {})
        self.assertLess(html.index("What this change is"), html.index('class="frame"'))
        frame = html.split('<details class="frame"')[1]
        self.assertNotIn("closes the hole", frame)
        self.assertIn("Is the summary of this change right?", frame)
        self.assertNotIn("What this change is", rr.render({"repo": "r"}, [], "", {}))

    def test_the_reviewers_words_cannot_carry_markup(self):
        session = dict(self.SESSION, orient_call="<img src=x onerror=alert(1)>")
        html = rr.render(session, [], "", {})
        self.assertNotIn("<img", html)


class TheMastheadReference(unittest.TestCase):
    """The PR the walk is about. The number is the store's, so it can be a link."""

    TARGET = {
        "kind": "github_pr", "repo": "acme/widget", "number": 42, "head_sha": "b" * 40,
    }
    LEGACY = {"repo": "acme/widget", "number": 42}

    def eyebrow(self, session, is_stored=True):
        html = rr.render(session, [], "", {}, is_stored=is_stored)
        return html.split('class="eyebrow"')[1].split("</h1>")[0]

    def test_a_frozen_pr_opens_on_github(self):
        out = self.eyebrow({"target": self.TARGET})

        self.assertIn(
            '<a href="https://github.com/acme/widget/pull/42"'
            ' target="_blank" rel="noreferrer noopener">pull/42</a>',
            out,
        )

    def test_nothing_links_off_the_store(self):
        """A legacy directory reaches the page as raw JSON that nothing ever checked."""
        out = self.eyebrow({"target": self.TARGET}, is_stored=False)

        self.assertNotIn("<a href", out)
        self.assertIn("pull/42", out)

    def test_a_legacy_pr_session_links_from_its_guarded_marker(self):
        """It froze an identity and never a target, and the store guards that identity."""
        out = self.eyebrow(
            {"legacy_pr": self.LEGACY, "repo": "acme/widget", "number": 42}
        )

        self.assertIn('href="https://github.com/acme/widget/pull/42"', out)

    def test_a_legacy_pr_session_that_drifted_off_its_marker_links_nothing(self):
        out = self.eyebrow(
            {"legacy_pr": self.LEGACY, "repo": "acme/widget", "number": 7}
        )

        self.assertNotIn("<a href", out)
        self.assertIn("pull/7", out)

    def test_a_target_with_no_number_shows_no_reference_at_all(self):
        out = self.eyebrow({"target": dict(self.TARGET, number=None)})

        self.assertNotIn("pull/", out)

    def test_a_branch_session_keeps_the_plain_line(self):
        out = self.eyebrow({"repo": "acme/widget", "head": "c" * 40})

        self.assertNotIn("pull/", out)
        self.assertIn("acme/widget", out)

    def test_a_legacy_pr_carries_its_number_in_free_form_keys_so_it_stays_text(self):
        out = self.eyebrow({"repo": "acme/widget", "number": 42})

        self.assertNotIn("<a href", out)
        self.assertIn("pull/42", out)

    def test_a_free_form_number_over_a_frozen_target_links_to_neither(self):
        """The href would name one PR while the page names another."""
        out = self.eyebrow({"target": self.TARGET, "number": 7})

        self.assertNotIn("<a href", out)
        self.assertIn("pull/7", out)

    def test_a_free_form_repo_over_a_frozen_target_links_to_neither(self):
        out = self.eyebrow({"target": self.TARGET, "repo": "acme/decoy"})

        self.assertNotIn("<a href", out)
        self.assertIn("acme/decoy", out)

    def test_a_number_that_only_compares_equal_is_not_the_same_reference(self):
        """42.0 renders as "pull/42.0" and would link to /pull/42."""
        out = self.eyebrow({"target": self.TARGET, "number": 42.0})

        self.assertNotIn("<a href", out)
        self.assertIn("pull/42.0", out)

    def test_a_hostile_number_cannot_reach_the_href(self):
        out = self.eyebrow(
            {"target": self.TARGET, "number": '42" onmouseover="alert(1)'}
        )

        self.assertNotIn("<a href", out)
        self.assertNotIn('onmouseover="alert(1)"', out)

    def test_a_repo_that_is_not_owner_slash_name_stays_text(self):
        for repo in ("javascript:alert(1)", "../acme/widget", "../widget", "acme/."):
            with self.subTest(repo=repo):
                target = dict(self.TARGET, repo=repo)

                self.assertNotIn("<a href", self.eyebrow({"target": target}))


class TheFrozenHead(unittest.TestCase):
    """What was read. Before this the page named the PR and never the commit."""

    TARGET = {
        "kind": "github_pr", "repo": "acme/widget", "number": 42, "head_sha": "b" * 40,
    }
    def facts(self, session, is_stored=True):
        html = rr.render(session, [], "", {}, is_stored=is_stored)
        if 'class="facts"' not in html:
            return ""
        return html.split('class="facts"')[1].split("</header>")[0]

    def test_the_strip_opens_on_the_short_sha_and_it_opens_the_commit(self):
        out = self.facts({"target": self.TARGET, "facts": ["merged, 2 files"]})

        self.assertIn(
            'Head: <a href="https://github.com/acme/widget/commit/' + "b" * 40
            + '" target="_blank" rel="noreferrer noopener">bbbbbbb</a>',
            out,
        )
        self.assertLess(out.index("Head:"), out.index("merged, 2 files"))

    def test_it_is_the_whole_strip_when_the_walk_recorded_no_facts(self):
        self.assertIn("bbbbbbb", self.facts({"target": self.TARGET}))

    def test_off_the_store_there_is_no_sha_at_all(self):
        """A target the store never wrote is one nothing has checked."""
        self.assertNotIn("Head:", self.facts({"target": self.TARGET}, is_stored=False))

    def test_a_legacy_pr_session_names_no_head_because_it_froze_none(self):
        session = {
            "legacy_pr": {"repo": "acme/widget", "number": 42},
            "repo": "acme/widget", "number": 42, "facts": ["merged, 2 files"],
        }

        self.assertNotIn("Head:", self.facts(session))

    def test_a_branch_session_names_no_commit(self):
        out = self.facts({"repo": "acme/widget", "head": "c" * 40, "facts": ["2 files"]})

        self.assertNotIn("Head:", out)

    def test_a_free_form_repo_over_a_frozen_target_names_no_commit(self):
        out = self.facts({"target": self.TARGET, "repo": "acme/decoy"})

        self.assertNotIn("Head:", out)

    def test_a_target_that_is_not_a_pr_names_no_commit(self):
        out = self.facts({"target": dict(self.TARGET, kind="branch")})

        self.assertNotIn("Head:", out)

    def test_a_free_form_head_beside_a_frozen_target_is_not_the_one_named(self):
        """The strip states the store's sha, never the one the walk typed beside it."""
        out = self.facts({"target": self.TARGET, "head": "c" * 40})

        self.assertIn("bbbbbbb", out)
        self.assertNotIn("ccccccc", out)

    def test_a_free_form_number_over_a_frozen_target_names_no_commit(self):
        out = self.facts({"target": self.TARGET, "number": 7})

        self.assertNotIn("Head:", out)

    def test_a_sha_that_is_not_a_sha_never_reaches_the_href(self):
        for head in ("../../evil", "B" * 40, "b" * 39, "", None):
            with self.subTest(head=head):
                target = dict(self.TARGET, head_sha=head)

                self.assertNotIn("Head:", self.facts({"target": target}))


class Escaping(unittest.TestCase):
    """Beat content is author-controlled but quotes code from the PR under review."""

    def test_markup_in_content_is_escaped(self):
        self.assertEqual(rr.md("<script>alert(1)</script>"), "&lt;script&gt;alert(1)&lt;/script&gt;")

    def test_backticks_become_code_after_escaping(self):
        self.assertEqual(rr.md("use `<T>` here"), "use <code>&lt;T&gt;</code> here")

    def test_ampersands_are_escaped(self):
        self.assertEqual(rr.md("a && b"), "a &amp;&amp; b")

    def test_md_leaves_quotes_alone_which_is_why_attributes_need_attr(self):
        self.assertEqual(rr.md('say "hi"'), 'say "hi"')
        self.assertEqual(rr.attr('say "hi"'), "say &quot;hi&quot;")

    def test_a_beat_number_cannot_break_out_of_its_attributes(self):
        """`n` is agent-written bookkeeping, but it went raw into three attributes and
        one text node while everything beside it was escaped."""
        html = rr.render(
            {"repo": "r"},
            [beat(n='2"><img src=x onerror=alert(9)>')],
            "", {}, live=True,
        )
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)

    def test_a_lands_state_cannot_add_an_event_handler(self):
        html = rr.render(
            {"repo": "r", "lands": [{"state": 'open" onmouseover="alert(1)', "what": "x"}]},
            [], "", {},
        )
        self.assertNotIn('onmouseover="alert(1)"', html)

    def test_the_pr_number_is_escaped_everywhere_it_appears(self):
        """It was escaped in the title and the h1 and raw in the eyebrow."""
        html = rr.render({"repo": "r", "number": "1</span><script>alert(1)</script>"}, [], "", {})
        self.assertNotIn("<script>", html)


class DiffParsing(unittest.TestCase):
    def test_maps_added_and_context_lines_to_sides(self):
        files = va.parse_diff(
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -10,3 +10,4 @@\n"
            " ctx\n"
            "-gone\n"
            "+new\n"
            "+also new\n"
        )
        self.assertEqual(files["x.py"]["RIGHT"], {10, 11, 12})
        self.assertEqual(files["x.py"]["LEFT"], {10, 11})

    def test_strips_the_b_prefix(self):
        files = va.parse_diff("+++ b/src/a.go\n@@ -0,0 +1 @@\n+x\n")
        self.assertIn("src/a.go", files)

    def test_a_deleted_file_maps_its_left_lines(self):
        """Deletions are walked last because they carry the most risk, so they have
        to stay anchorable. This replaces a test that asserted they were skipped."""
        files = va.parse_diff("--- a/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-x\n-y\n")
        self.assertEqual(files["gone.py"]["LEFT"], {1, 2})
        self.assertEqual(files["gone.py"]["RIGHT"], set())

    def test_a_new_file_has_no_left_lines(self):
        files = va.parse_diff("--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x\n")
        self.assertEqual(files["new.py"]["RIGHT"], {1})
        self.assertEqual(files["new.py"]["LEFT"], set())

    def test_a_deletion_does_not_inherit_the_previous_path(self):
        files = va.parse_diff(
            "diff --git a/kept.py b/kept.py\n--- a/kept.py\n+++ b/kept.py\n@@ -1 +1 @@\n-a\n+b\n"
            "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
        )
        self.assertEqual(sorted(files), ["gone.py", "kept.py"])
        self.assertEqual(files["gone.py"]["LEFT"], {1})

    def test_a_quoted_unicode_path_decodes_to_utf8(self):
        files = va.parse_diff('+++ "b/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+x\n')
        self.assertIn("café.py", files)

    def test_a_quoted_path_that_is_not_utf8_falls_back_instead_of_raising(self):
        files = va.parse_diff('+++ "b/a\\u00e9.py"\n@@ -0,0 +1 @@\n+x\n')
        self.assertEqual(len(files), 1)

    def test_hunk_header_without_counts_means_one_line(self):
        files = va.parse_diff("+++ b/x.py\n@@ -5 +5 @@\n-was\n+only\n")
        self.assertEqual(files["x.py"]["RIGHT"], {5})
        self.assertEqual(files["x.py"]["LEFT"], {5})

    def test_an_added_line_that_looks_like_a_header_is_not_one(self):
        """Counting by the header's totals is what keeps '++ x' from resyncing."""
        files = va.parse_diff("+++ b/x.py\n@@ -1,0 +1,2 @@\n+++ not a header\n+second\n")
        self.assertEqual(files["x.py"]["RIGHT"], {1, 2})

    def test_no_newline_marker_is_ignored(self):
        files = va.parse_diff("+++ b/x.py\n@@ -1 +1 @@\n+x\n\\ No newline at end of file\n")
        self.assertEqual(files["x.py"]["RIGHT"], {1})

    def test_a_separator_inside_a_line_does_not_end_it(self):
        """splitlines() breaks on nine separators beyond \\n, and one of them inside a
        line's content shattered the line and desynced the rest of the hunk. U+2028 is
        routine in minified JS and form feed in Emacs-formatted sources. The \\r case
        needs the reader to be byte-faithful too, which DiffReading covers."""
        for sep in ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
            with self.subTest(sep=sep):
                files = va.parse_diff(
                    "+++ b/x.py\n@@ -0,0 +1,3 @@\n+a%sb\n+second\n+third\n" % sep
                )
                self.assertEqual(files["x.py"]["RIGHT"], {1, 2, 3})

    def test_a_crlf_diff_parses_and_keeps_the_path_clean(self):
        files = va.parse_diff("--- a/x.py\r\n+++ b/x.py\r\n@@ -1 +1 @@\r\n-old\r\n+new\r\n")
        self.assertEqual(sorted(files), ["x.py"])
        self.assertEqual(files["x.py"]["RIGHT"], {1})

    def test_a_crlf_blank_context_line_still_counts(self):
        """A blank context line in a CRLF diff arrives as a bare \\r. Without the strip
        it matches no tag, hits the resync arm, and the rest of the hunk is dropped."""
        files = va.parse_diff(
            "--- a/x.py\r\n+++ b/x.py\r\n@@ -1,4 +1,4 @@\r\n a\r\n\r\n-c\r\n+d\r\n e\r\n"
        )
        self.assertEqual(files["x.py"]["RIGHT"], {1, 2, 3, 4})

    def test_several_files_stay_separate(self):
        files = va.parse_diff(
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+a\n"
            "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -0,0 +7 @@\n+b\n"
        )
        self.assertEqual(files["a.py"]["RIGHT"], {1})
        self.assertEqual(files["b.py"]["RIGHT"], {7})


class MultiLineRanges(unittest.TestCase):
    """GitHub rejects the whole review when a range crosses hunks or runs backwards,
    and a flat set of line numbers cannot see either."""

    DIFF = (
        "--- a/x.py\n+++ b/x.py\n"
        "@@ -10,2 +10,3 @@\n ctx\n+added\n ctx2\n"
        "@@ -30,2 +30,3 @@\n ctxb\n+addedb\n ctxb2\n"
    )

    def run_on(self, **comment):
        payload = {"body": "", "event": "COMMENT",
                   "comments": [dict(comment, path="x.py", body="n")]}
        report = va.validate(payload, va.parse_diff(self.DIFF))
        return payload["comments"][0], report

    def test_a_range_spanning_the_gap_between_hunks_is_dropped(self):
        """Both ends are in the diff, so the numbers alone said yes."""
        comment, report = self.run_on(
            line=31, side="RIGHT", start_line=11, start_side="RIGHT")
        self.assertNotIn("start_line", comment)
        self.assertIn("same hunk", report[0])

    # Earlier deletions push the old numbering ahead of the new one, which is the only
    # shape where comparing the two numbers gives a different answer than reading the
    # hunk. A start of 30 on LEFT genuinely precedes an end of 11 on RIGHT.
    SHIFTED = "--- a/y.py\n+++ b/y.py\n@@ -30,2 +10,3 @@\n-gone\n+new\n+more\n ctx\n"

    def test_a_mixed_side_range_inside_one_hunk_survives(self):
        """Old and new numbering are different coordinate spaces, so comparing them as
        numbers stripped ranges GitHub accepts."""
        payload = {"body": "", "event": "COMMENT", "comments": [
            {"path": "y.py", "line": 11, "side": "RIGHT",
             "start_line": 30, "start_side": "LEFT", "body": "n"}]}
        report = va.validate(payload, va.parse_diff(self.SHIFTED))
        self.assertEqual(payload["comments"][0]["start_line"], 30)
        self.assertEqual(report, [])

    def test_an_inverted_range_inside_one_hunk_is_still_dropped(self):
        comment, report = self.run_on(
            line=10, side="RIGHT", start_line=12, start_side="RIGHT")
        self.assertNotIn("start_line", comment)
        self.assertIn("come first", report[0])

    def test_an_ordinary_range_is_left_alone(self):
        comment, report = self.run_on(
            line=12, side="RIGHT", start_line=11, start_side="RIGHT")
        self.assertEqual(comment["start_line"], 11)
        self.assertEqual(report, [])

    def test_the_flat_sets_still_answer_the_single_line_question(self):
        files = va.parse_diff(self.DIFF)
        self.assertEqual(files["x.py"]["RIGHT"], {10, 11, 12, 30, 31, 32})
        self.assertEqual(len(files["x.py"]["hunks"]), 2)


class DiffReading(unittest.TestCase):
    """Whatever parse_diff does with a separator is moot if the read already ate it.
    Text mode turns a lone \\r into \\n, so the in-process tests above passed while the
    documented invocation, --diff on a file, still moved the anchor."""

    CR = (
        b"+++ b/web/app.js\n@@ -40,0 +41,3 @@\n"
        b'+const TIP = "press\renter";\n'
        b"+const KEY = process.env.SECRET;\n"
        b"+export default KEY;\n"
    )

    def run_cli(self, diff_bytes, line):
        """Run the script the way Phase 4 does. Returns (exit code, fixed payload)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "pr.diff").write_bytes(diff_bytes)
            (tmp / "payload.json").write_text(
                json.dumps({"body": "", "event": "COMMENT", "comments": [
                    {"path": "web/app.js", "line": line, "side": "RIGHT", "body": "n"}]}),
                encoding="utf-8",
            )
            done = subprocess.run(
                [sys.executable, str(SCRIPTS / "validate-anchors.py"),
                 "--diff", str(tmp / "pr.diff"),
                 "--payload", str(tmp / "payload.json"),
                 "--out", str(tmp / "fixed.json")],
                capture_output=True, text=True,
            )
            return done.returncode, json.loads(
                (tmp / "fixed.json").read_text(encoding="utf-8")
            )

    def test_a_bare_cr_read_from_a_file_does_not_move_the_anchor(self):
        code, payload = self.run_cli(self.CR, 43)
        self.assertEqual(code, 0)
        self.assertEqual(payload["comments"][0]["line"], 43)

    def test_a_clean_diff_still_validates_through_the_cli(self):
        code, payload = self.run_cli(self.CR.replace(b"\r", b""), 43)
        self.assertEqual(code, 0)
        self.assertEqual(payload["comments"][0]["line"], 43)

    def test_an_anchor_outside_the_diff_still_exits_2(self):
        """The exit code Phase 4 branches on, pinned through the real entry point."""
        code, payload = self.run_cli(self.CR, 900)
        self.assertEqual(code, 2)
        self.assertEqual(payload["comments"], [])


class RenderCli(unittest.TestCase):
    """Phase 4 branches on the exit code and then reads the file. Both halves of that
    were only ever exercised by hand."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "beats").mkdir()
        self.session({"repo": "acme/widget", "number": 42})

    def session(self, data):
        (self.root / "session.json").write_text(json.dumps(data), encoding="utf-8")

    def put(self, b):
        (self.root / "beats" / ("%02d.json" % b["n"])).write_text(
            json.dumps(b), encoding="utf-8")

    # a hunk on a.ts:1, where the flag fixtures anchor
    FROZEN_DIFF = "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-was\n+now\n"

    def frozen_store(self, state="closed", merged_at=None, diff=FROZEN_DIFF):
        (self.root / "session.json").unlink()
        source = self.root / "capture.diff"
        metadata = self.root / "capture.json"
        context = self.root / "trusted-context.json"
        source.write_text(diff, encoding="utf-8")
        metadata.write_text("{}\n", encoding="utf-8")
        context.write_text(
            json.dumps({
                "version": 1,
                "base_sha": "a" * 40,
                "files": [],
            }, separators=(",", ":"), sort_keys=True) + "\n",
            encoding="utf-8",
        )
        store = rr.SessionStore(self.root, create=True)
        store.freeze_target(
            pr_target(state, merged_at), source, metadata, context
        )
        return store

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "render-report.py"), str(self.root), *args],
            capture_output=True, text=True,
        )

    def page(self, name="report.html"):
        return (self.root / name).read_text(encoding="utf-8")

    def test_duplicate_legacy_numbers_leave_the_last_saved_report_intact(self):
        self.put(beat(n=1, where="first.py:3"))
        self.assertEqual(self.run_cli("--standalone").returncode, 0)
        report = self.root / "report.html"
        saved = report.read_bytes()
        original = self.root / "beats" / "01.json"
        duplicate = self.root / "beats" / "copy.json"
        for first, second in ((1, 1), ("1", 1), (1, "1")):
            original.write_text(
                json.dumps(beat(n=first, where="first.py:3")), encoding="utf-8")
            duplicate.write_text(
                json.dumps(beat(n=second, where="second.py:7")), encoding="utf-8")
            for mode in ("--standalone", "--live"):
                with self.subTest(first=first, second=second, mode=mode):
                    result = self.run_cli(mode)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("duplicate legacy beat 1", result.stderr)
                    self.assertIn("01.json", result.stderr)
                    self.assertIn("copy.json", result.stderr)
                    self.assertEqual(report.read_bytes(), saved)
            with self.subTest(first=first, second=second, reader="store"):
                with self.assertRaisesRegex(rr.StoreError, r"01\.json and copy\.json"):
                    rr.SessionStore.legacy_presentation_snapshot(self.root)

        self.put(beat(n=1, where="first.py:3"))
        duplicate.write_text(json.dumps(beat(n=2, where="second.py:7")), encoding="utf-8")
        self.assertEqual(self.run_cli("--standalone").returncode, 0)
        page = self.page()
        self.assertEqual(page.count('id="evidence-1"'), 1)
        self.assertEqual(page.count('id="evidence-2"'), 1)
        self.assertIn('href="#evidence-2"', page)

    def test_invalid_legacy_numbers_leave_the_last_saved_report_intact(self):
        self.put(beat(n=1, where="first.py:3"))
        self.assertEqual(self.run_cli("--standalone").returncode, 0)
        report = self.root / "report.html"
        saved = report.read_bytes()
        other = self.root / "beats" / "other.json"
        for number in (0, -1, "0", "-1", "bad", None):
            other.write_text(json.dumps(beat(n=number, where="second.py:7")), encoding="utf-8")
            for mode in ("--standalone", "--live"):
                with self.subTest(number=number, mode=mode):
                    result = self.run_cli(mode)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("other.json", result.stderr)
                    self.assertIn("positive integer", result.stderr)
                    self.assertEqual(report.read_bytes(), saved)
            with self.assertRaisesRegex(rr.StoreError, "other.json"):
                rr.SessionStore.legacy_presentation_snapshot(self.root)

        other.write_text(json.dumps(beat(n=2, where="second.py:7")), encoding="utf-8")
        for mode in ("--standalone", "--live"):
            self.assertEqual(self.run_cli(mode).returncode, 0)
            for n in (1, 2):
                self.assertEqual(self.page().count(f'id="evidence-{n}"'), 1)
                self.assertIn(f'href="#evidence-{n}"', self.page())

    def test_the_masthead_links_the_pr_and_its_head_through_the_real_entry_point(self):
        """The allowlist the links are gated on is built by the store, not by a caller."""
        store = self.frozen_store(diff="diff --git a/src/app.py b/src/app.py\n")
        store.put_beat(beat(n=1))

        done = self.run_cli()

        self.assertEqual(done.returncode, 0)
        self.assertIn('href="https://github.com/acme/widget/pull/42"', self.page())
        self.assertIn(
            'href="https://github.com/acme/widget/commit/' + "b" * 40 + '"', self.page()
        )

    def test_review_intent_states_render_from_store_without_claiming_delivery(self):
        store = self.frozen_store(state="open")
        store.put_beat(beat(n=1, state="flag", where="a.ts:1"))
        action = store.produce("include", 1, "accept", "Include it")
        store.ack(action["seq"])
        comments = {"1": {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."}}
        intent = store.prepare_review("COMMENT", "Summary", comments)
        intent_id = intent["intent_id"]

        def check_page(label):
            rendered = self.run_cli("--standalone")
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            page = self.page()
            self.assertIn(label, page)
            self.assertNotIn("Included, review pending", page)
            self.assertEqual(self.run_cli("--final").returncode, 2)
            self.assertNotIn("landed", store.snapshot()[1][0])
            return page

        check_page("Review prepared, awaiting submission")
        with store.review_submission_lock():
            store.begin_submit_intent(intent_id, posting_actor="reviewer")
        check_page("Review submitting, outcome not yet verified")
        with store.review_submission_lock():
            store.retire_review_intent(
                intent_id, reconcile=lambda _: {"candidates_examined": 0, "match": None}, reconcile_delay=0
            )
        check_page("Review intent retired, delivery still owed")
        replacement = store.prepare_review("COMMENT", "Summary", comments)
        check_page("Review prepared, awaiting submission")
        store.bind_review_id(replacement["intent_id"], 17)
        store.record_dismissed_intent(replacement["intent_id"], {
            "state": "DISMISSED", "review_id": 17,
            "url": "https://example.test/reviews/17?detail=<dismissed>",
        })
        page = check_page("Review dismissed, needs supervised handling")
        self.assertIn("https://example.test/reviews/17?detail=&lt;dismissed&gt;", page)
        self.assertIn("Do not retry or repost.", page)
        store.put_beat(beat(n=2, state="flag", where="a.ts:1"))
        action = store.produce("include-later", 2, "accept", "Include this later")
        store.ack(action["seq"])
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.page().count("Included, review pending"), 1)
        self.assertEqual(self.page().count("Review dismissed, needs supervised handling"), 1)

    def assert_zero_beat_review_blocks_final(self, store, intent_id, state):
        rendered = self.run_cli("--standalone")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("Outstanding GitHub reviews", self.page())
        self.assertIn(f"APPROVE review: {state}", self.page())
        self.assertIn("Covered beats: none.", self.page())
        self.assertIn(intent_id, self.page())
        self.assertNotIn("Final recommendation", self.page())
        self.assertNotIn("The review is complete. Nothing is waiting on you.", self.page())
        self.assertIn("A review delivery is still outstanding.", self.page())
        self.assertIn("A review delivery is still outstanding.", rendered.stderr)
        self.assertEqual(store.reconcile()["pending_deliveries"], [])
        self.assertTrue(store.reconcile()["recovery"])
        final = self.run_cli("--final")
        self.assertEqual(final.returncode, 2, final.stderr)
        self.assertIn(f"review intent {intent_id} is {state}; review delivery is unresolved", final.stderr)

    def test_finished_walk_with_zero_beat_approval_stays_unfinished_until_landing(self):
        store = self.frozen_store(state="open")
        store.patch_session({
            "plan": [{"n": 1}], "status": "done",
            "recommendation": "The reviewed change looks good.",
        })
        store.put_beat(beat())
        intent_id = store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        with store.review_submission_lock():
            store.begin_submit_intent(intent_id, posting_actor="reviewer")
        self.assert_zero_beat_review_blocks_final(store, intent_id, "submitting")
        session, beats = store.presentation_snapshot()
        fragment = rr.body_html(session, beats, {}, live=True, phase="done")
        self.assertNotIn("Final recommendation", fragment)
        self.assertNotIn("Nothing is waiting on you", fragment)
        self.assertIn("A review delivery is still outstanding.", fragment)
        self.assertIn('href="#outstanding-reviews"', fragment)
        self.assertIn('id="outstanding-reviews"', fragment)
        self.assertNotIn("No merge blockers", fragment)

        review_url = "https://example.test/reviews/17"
        store.bind_review_id(intent_id, 17)
        store.land_intent(intent_id, review_url)
        rendered = self.run_cli("--final", "--standalone")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("<h2>Final recommendation</h2>", self.page())
        self.assertIn("The review is complete. Nothing is waiting on you.", self.page())
        self.assertIn(review_url, self.page())
        self.assertNotIn("Outstanding GitHub reviews", self.page())
        self.assertNotIn("A review delivery is still outstanding.", self.page())

    def assert_pending_review_blocks_completion(self, store):
        self.assertEqual(store.presentation_snapshot()[0]["review_intents"], [])
        rendered = self.run_cli("--standalone")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("A review delivery is still outstanding.", rendered.stderr)
        session, beats = store.presentation_snapshot()
        fragment = rr.body_html(session, beats, {}, live=True, phase="done")
        for page in (self.page(), fragment):
            self.assertIn("<h2>Provisional recommendation</h2>", page)
            self.assertIn("A review delivery is still outstanding.", page)
            self.assertNotIn("Final recommendation", page)
            self.assertNotIn("The review is complete. Nothing is waiting on you.", page)
            self.assertNotIn("Outstanding GitHub reviews", page)
        self.assertEqual(self.run_cli("--final").returncode, 2)

    def test_finished_walk_with_retired_submitting_intent_keeps_review_delivery_outstanding(self):
        store = self.frozen_store(state="open")
        store.patch_session({
            "plan": [{"n": 1}], "status": "done",
            "recommendation": "Address the included finding before merging.",
        })
        store.put_beat(beat(n=1, state="flag", where="a.ts:1"))
        action = store.produce("include", 1, "accept", "Include it")
        store.ack(action["seq"])
        intent_id = store.prepare_review("COMMENT", "Summary", {
            "1": {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."},
        })["intent_id"]
        with store.review_submission_lock():
            store.begin_submit_intent(intent_id, posting_actor="reviewer")
            store.retire_review_intent(
                intent_id, reconcile=lambda _: {"candidates_examined": 0, "match": None},
                reconcile_delay=0,
            )

        self.assert_pending_review_blocks_completion(store)
        self.assertIn("Review intent retired, delivery still owed", self.page())
        self.assertEqual([item["beat_n"] for item in store.reconcile()["pending_deliveries"]], [1])

    def test_finished_walk_with_landed_intent_keeps_later_accepted_review_delivery_outstanding(self):
        store = self.frozen_store(state="open")
        store.patch_session({
            "plan": [{"n": 1}, {"n": 2}], "status": "done",
            "recommendation": "Address the included findings before merging.",
        })
        for n in (1, 2):
            store.put_beat(beat(n=n, state="flag", where="a.ts:1"))
        action = store.produce("include-first", 1, "accept", "Include it")
        store.ack(action["seq"])
        intent_id = store.prepare_review("COMMENT", "Summary", {
            "1": {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."},
        })["intent_id"]
        action = store.produce("include-later", 2, "accept", "Include this too")
        store.ack(action["seq"])
        store.land_intent(intent_id, "https://example.test/reviews/17")

        self.assert_pending_review_blocks_completion(store)
        self.assertIn("Included, review pending", self.page())
        self.assertIn("https://example.test/reviews/17", self.page())
        self.assertEqual([item["beat_n"] for item in store.reconcile()["pending_deliveries"]], [2])

    def test_zero_beat_uncertain_submission_is_visible_in_recovery_and_blocks_final(self):
        pr_snapshot = load("pr_snapshot")
        store = self.frozen_store(state="open")
        intent_id = store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        posts = []

        def runner(command, stdin=None):
            if command == ["gh", "api", "user", "--jq", ".login"]:
                return b"reviewer\n"
            if command == ["gh", "api", "--paginate", "--slurp", "repos/acme/widget/pulls/42/reviews"]:
                return b"[[]]"
            if "POST" in command:
                posts.append(command)
                raise pr_snapshot.ReviewApiError("connection lost after POST")
            self.fail(f"unexpected GitHub call: {command!r}")

        metadata = {
            "number": 42, "state": "open", "merged_at": None,
            "base": {"sha": "a" * 40, "repo": {"full_name": "acme/widget"}},
            "head": {"sha": "b" * 40, "ref": "feature",
                     "repo": {"id": 123, "full_name": "acme/widget"}},
        }
        with self.assertRaises(pr_snapshot.ReviewSubmissionUncertain):
            pr_snapshot.submit_review(
                store, intent_id, runner=runner, api=lambda _repo, _number: metadata
            )
        self.assertEqual(len(posts), 1)
        self.assert_zero_beat_review_blocks_final(store, intent_id, "submitting")
        self.assertIn("Use submit-review to verify before any retry", self.page())
        self.assertIn("do not repost while a matching review exists", self.page())
        self.assertIn("Use retire-review before a supervised replacement", self.page())
        self.assertNotIn("Stored review id:", self.page())
        store.bind_review_id(intent_id, 17)
        self.assertEqual(self.run_cli("--standalone").returncode, 0)
        self.assertIn("Stored review id: 17", self.page())
        self.assertIn("Use supervised orphan-review if it cannot land.", self.page())
        self.assertNotIn("retire-review", self.page())

    def test_zero_beat_bound_prepared_and_orphaned_intents_block_final(self):
        store = self.frozen_store(state="open")
        intent_id = store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        store.bind_review_id(intent_id, 17, review_url="https://example.test/reviews/17")
        self.assert_zero_beat_review_blocks_final(store, intent_id, "prepared")
        self.assertIn("Stored review id: 17", self.page())
        self.assertIn("Use supervised orphan-review if it cannot land.", self.page())
        self.assertNotIn("retire-review", self.page())
        with store.review_submission_lock():
            store.orphan_review_intent(
                intent_id, "body edited <reason>", "https://example.test/reviews/17", "review_object"
            )
        self.assert_zero_beat_review_blocks_final(store, intent_id, "orphaned")
        self.assertIn("Do not retry or repost.", self.page())
        self.assertIn("body edited &lt;reason&gt;", self.page())
        self.assertIn("https://example.test/reviews/17", self.page())

    def test_zero_beat_dismissed_intent_blocks_final(self):
        store = self.frozen_store(state="open")
        intent_id = store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        store.bind_review_id(intent_id, 17)
        store.record_dismissed_intent(intent_id, {
            "state": "DISMISSED", "review_id": 17, "url": "https://example.test/reviews/17",
        })
        self.assert_zero_beat_review_blocks_final(store, intent_id, "dismissed")
        self.assertIn("Do not retry or repost.", self.page())

    def test_zero_beat_failed_intent_blocks_final_until_later_zero_beat_review_lands(self):
        store = self.frozen_store(state="open")
        intent_id = store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        with store.review_submission_lock():
            store.begin_submit_intent(intent_id, posting_actor="reviewer")
        store.fail_intent(intent_id, "HTTP 403 <reason>")
        self.assert_zero_beat_review_blocks_final(store, intent_id, "failed")
        self.assertIn("HTTP 403 &lt;reason&gt;", self.page())
        replacement = store.prepare_review("APPROVE", "Looks clean.", {})
        store.land_intent(replacement["intent_id"], "https://example.test/reviews/18")
        final = self.run_cli("--final")
        self.assertEqual(final.returncode, 0, final.stderr)
        self.assertNotIn("Outstanding GitHub reviews", self.page())
        self.assertFalse(store.reconcile()["recovery"])

    def test_zero_beat_retired_intent_blocks_final_until_later_zero_beat_review_lands(self):
        store = self.frozen_store(state="open")
        intent_id = store.prepare_review("APPROVE", "Looks clean.", {})["intent_id"]
        with store.review_submission_lock():
            store.retire_review_intent(intent_id)
        self.assert_zero_beat_review_blocks_final(store, intent_id, "retired")
        replacement = store.prepare_review("APPROVE", "Looks clean.", {})
        store.land_intent(replacement["intent_id"], "https://example.test/reviews/18")
        final = self.run_cli("--final")
        self.assertEqual(final.returncode, 0, final.stderr)
        self.assertNotIn("Outstanding GitHub reviews", self.page())

    def test_superseded_failed_review_intent_does_not_block_final(self):
        store = self.frozen_store(state="open")
        store.put_beat(beat(n=1, state="flag", where="a.ts:1"))
        action = store.produce("include", 1, "accept", "Include it")
        store.ack(action["seq"])
        comments = {"1": {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."}}
        intent_id = store.prepare_review("COMMENT", "Summary", comments)["intent_id"]
        with store.review_submission_lock():
            store.begin_submit_intent(intent_id, posting_actor="reviewer")
        store.fail_intent(intent_id, "HTTP 403")
        self.assertEqual(self.run_cli("--final").returncode, 2)
        replacement = store.prepare_review("COMMENT", "Summary", comments)
        store.land_intent(replacement["intent_id"], "https://example.test/reviews/18")
        final = self.run_cli("--final")
        self.assertEqual(final.returncode, 0, final.stderr)
        self.assertFalse(store.reconcile()["recovery"])
        self.assertEqual(store.presentation_snapshot()[0]["review_intents"], [])
        self.assertNotIn("Outstanding GitHub reviews", self.page())

    def test_prepared_adoption_with_changed_content_renders_receipt_and_verify_or_orphan(self):
        pr_snapshot = load("pr_snapshot")
        store = self.frozen_store(state="open")
        store.put_beat(beat(n=1, state="flag", where="a.ts:1"))
        action = store.produce("include", 1, "accept", "Include it")
        store.ack(action["seq"])
        comment = {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."}
        intent = store.prepare_review("COMMENT", "Summary", {"1": comment})
        original = store.snapshot()[1][0]
        store.put_beat(dict(original, claim="Changed before reconciliation"))
        self.assertEqual(self.run_cli("--standalone").returncode, 0)
        self.assertIn("Review prepared, awaiting submission", self.page())
        revision = store.reconcile()["render_revision"]
        url = "https://example.test/reviews/17?detail=<adopted>"
        response = {
            "id": 17, "commit_id": "b" * 40, "user": {"login": "reviewer"},
            "body": "Summary\n\n" + store.review_marker(),
            "state": "COMMENTED", "html_url": url,
        }

        def runner(command, stdin=None):
            if command == ["gh", "api", "user", "--jq", ".login"]:
                return b"reviewer\n"
            if command == ["gh", "api", "--paginate", "--slurp", "repos/acme/widget/pulls/42/reviews"]:
                return json.dumps([[response]]).encode()
            if command == ["gh", "api", "--paginate", "--slurp", "repos/acme/widget/pulls/42/reviews/17/comments"]:
                return json.dumps([[comment]]).encode()
            self.fail(f"unexpected GitHub call: {command!r}")

        with self.assertRaisesRegex(pr_snapshot.Conflict, "content changed"):
            pr_snapshot.submit_review(store, intent["intent_id"], runner=runner)

        self.assertGreater(store.reconcile()["render_revision"], revision)
        projected = store.presentation_snapshot()[1][0]["delivery"]["review_intent"]
        self.assertEqual(projected["state"], "prepared")
        self.assertEqual(projected["review_id"], 17)
        self.assertEqual(projected["review_url"], url)
        rendered = self.run_cli("--standalone")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("Posted review found but not landed", self.page())
        self.assertIn("https://example.test/reviews/17?detail=&lt;adopted&gt;", self.page())
        self.assertIn("Use submit-review to verify or supervised orphan-review if it cannot land.", self.page())
        self.assertIn("Do not repost.", self.page())
        self.assertNotIn("awaiting submission", self.page())
        self.assertNotIn("landed", store.snapshot()[1][0])
        self.assertEqual(self.run_cli("--final").returncode, 2)

    def test_failed_replacement_review_renders_failure_instead_of_older_retirement(self):
        store = self.frozen_store(state="open")
        store.put_beat(beat(n=1, state="flag", where="a.ts:1"))
        action = store.produce("include", 1, "accept", "Include it")
        store.ack(action["seq"])
        comments = {"1": {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."}}
        first = store.prepare_review("COMMENT", "Summary", comments)
        with store.review_submission_lock():
            store.retire_review_intent(first["intent_id"])
        replacement = store.prepare_review("COMMENT", "Replacement summary", comments)
        with store.review_submission_lock():
            store.begin_submit_intent(replacement["intent_id"], posting_actor="reviewer")
        store.fail_intent(replacement["intent_id"], "HTTP 403: publication refused <reason>")

        delivery = store.presentation_snapshot()[1][0]["delivery"]
        self.assertEqual(delivery["review_intent"]["intent_id"], replacement["intent_id"])
        self.assertEqual(delivery["review_intent"]["state"], "failed")
        rendered = self.run_cli("--standalone")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("Review publication failed", self.page())
        self.assertIn("HTTP 403: publication refused &lt;reason&gt;", self.page())
        self.assertNotIn("Review intent retired", self.page())
        self.assertNotIn("awaiting submission", self.page())
        self.assertEqual(self.run_cli("--final").returncode, 2)

    def test_orphaned_review_renders_url_and_supervised_no_repost_warning(self):
        store = self.frozen_store(state="open")
        store.put_beat(beat(n=1, state="flag", where="a.ts:1"))
        action = store.produce("include", 1, "accept", "Include it")
        store.ack(action["seq"])
        intent = store.prepare_review("COMMENT", "Summary", {
            "1": {"path": "a.ts", "line": 1, "side": "RIGHT", "body": "Fix it."}
        })
        store.bind_review_id(intent["intent_id"], 17)
        with store.review_submission_lock():
            store.orphan_review_intent(
                intent["intent_id"], "comments cannot be verified <reason>",
                "https://example.test/reviews/17?detail=<orphaned>", "review_object",
            )
        rendered = self.run_cli("--standalone")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("Posted review could not be landed, needs supervised handling", self.page())
        self.assertIn("https://example.test/reviews/17?detail=&lt;orphaned&gt;", self.page())
        self.assertIn("Reason: comments cannot be verified &lt;reason&gt;", self.page())
        self.assertIn("Do not retry or repost.", self.page())
        self.assertNotIn("Included, review pending", self.page())
        self.assertEqual(self.run_cli("--final").returncode, 2)
        self.assertNotIn("landed", store.snapshot()[1][0])

    def test_persisted_recommendation_leads_terminal_and_page_output(self):
        store = self.frozen_store()
        store.patch_session({
            "recommendation": "Address the missing tenant check.",
            "plan": [{"n": 1}],
        })
        item = beat(state="flag", slots={
            "what": "tenant check missing", "proof": "app.py:4",
            "risk": "cross-tenant reads", "fix": "add the tenant check",
        }, decision={
            "question": "Include this finding in the report or drop it?",
            "recommendation": "Include in report to preserve the evidence.",
        })
        store.put_beat(item)
        done = self.run_cli("--standalone")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stderr.startswith("Recommendation: Address the missing tenant check."))
        self.assertIn("1 decision owed", done.stderr)
        self.assertIn("Static inspection only", done.stderr)
        for text in ("Address the missing tenant check.", item["decision"]["question"],
                     item["decision"]["recommendation"]):
            self.assertIn(text, self.page())

    def test_session_validation_qualifies_page_and_terminal_recommendation(self):
        self.session({
            "repo": "acme/widget", "cursor": 2, "plan": [{"n": 1}],
            "recommendation": "The reviewed change looks good.",
        })
        self.put(beat())
        done = self.run_cli()
        self.assertEqual(done.returncode, 2)
        for text in ("Provisional recommendation", "validation problems"):
            self.assertIn(text, self.page())
            self.assertIn(text, done.stderr)

    def test_a_frozen_pr_links_even_when_its_diff_names_no_file(self):
        """The store is what the links rest on, not the contents of the diff."""
        store = self.frozen_store()
        store.put_beat(beat(n=1))

        self.assertEqual(self.run_cli().returncode, 0)
        self.assertIn('href="https://github.com/acme/widget/pull/42"', self.page())

    def test_a_frozen_diff_that_fails_to_verify_is_an_error_not_an_unlinked_page(self):
        store = self.frozen_store(diff="diff --git a/src/app.py b/src/app.py\n")
        store.put_beat(beat(n=1, where="src/app.py:1"))
        (self.root / "pr.diff").write_bytes(b"x")

        done = self.run_cli()

        self.assertEqual(done.returncode, 1)
        self.assertIn("pr.diff does not match", done.stderr)
        self.assertFalse((self.root / "report.html").exists())

    def test_a_corrupt_session_database_is_an_error_not_an_unlinked_page(self):
        store = self.frozen_store(diff="diff --git a/src/app.py b/src/app.py\n")
        store.put_beat(beat(n=1, where="src/app.py:1"))
        db = self.root / "session.sqlite3"
        db.write_bytes(db.read_bytes()[: db.stat().st_size // 2])

        done = self.run_cli()

        self.assertEqual(done.returncode, 1)
        self.assertIn("render-report:", done.stderr)
        self.assertFalse((self.root / "report.html").exists())

    def test_a_target_that_never_reached_the_store_links_nothing(self):
        """A session.json target is JSON a walk wrote, and the page cannot tell whose."""
        self.session({
            "repo": "acme/widget", "number": 42,
            "target": dict(pr_target(), repo="attacker/lure"),
        })
        self.put(beat(n=1))

        done = self.run_cli()

        self.assertIn("wrote", done.stderr)
        self.assertNotIn("<a href", self.page())

    def test_a_legacy_beat_written_in_upper_case_still_renders_its_prose(self):
        """Its page was the claim and an empty body, and exit 2 blamed the missing slots."""
        self.put({
            "n": 1, "state": "flag", "claim": "the comment promises too much",
            "slots": {
                "WHAT": "one concurrency group", "WHY": "applies exactly once",
                "PROOF": "migrate.yml:25", "RISK": "read as an ordering guarantee",
                "FIX": "correct the comment",
            },
        })

        done = self.run_cli()

        self.assertEqual(done.returncode, 0)
        self.assertNotIn("unknown slot", done.stderr)
        self.assertIn("one concurrency group", self.page())
        self.assertIn("correct the comment", self.page())

    def test_a_clean_session_exits_0_and_writes_the_page(self):
        self.put(beat(n=1))
        done = self.run_cli()
        self.assertEqual(done.returncode, 0)
        self.assertIn("rendered 1 beats", done.stderr)
        self.assertIn("acme/widget", self.page())

    def test_an_unproven_beat_exits_2_and_still_writes_the_page(self):
        """Never fail at the last step of a session. The reviewer needs the page in
        order to see which beat to go and fix."""
        self.put(beat(n=1, slots={"what": "x"}))
        done = self.run_cli()
        self.assertEqual(done.returncode, 2)
        self.assertIn("clean with no proof", done.stderr)
        self.assertIn("unproven", self.page())

    def test_non_object_slots_render_as_unproven_instead_of_crashing(self):
        self.put(beat(n=1, slots=["what", "proof"]))

        done = self.run_cli()

        self.assertEqual(done.returncode, 2)
        self.assertIn("slots must be an object", done.stderr)
        self.assertIn("unproven", self.page())

    def test_a_review_accept_is_allowed_before_post_but_not_in_the_final_report(self):
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "review", "why": "another reviewer owns the PR"},
        })
        self.put(beat(n=1, state="accepted"))

        self.assertEqual(self.run_cli().returncode, 0)
        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 2)
        self.assertIn("accepted, nothing landed", final.stderr)

    def test_a_branch_accept_is_allowed_during_delivery_but_not_in_the_final_report(self):
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "branch", "why": "the author owns the branch"},
        })
        self.put(beat(n=1, state="accepted"))

        self.assertEqual(self.run_cli().returncode, 0)
        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 2)
        self.assertIn("accepted, nothing landed", final.stderr)

    def test_a_failed_branch_delivery_is_live_but_not_final(self):
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "branch", "why": "the author owns the branch"},
        })
        self.put(beat(
            n=1,
            state="accepted",
            landed="abc1234",
            branch="jacek/fix",
            delivery_kind="commit",
            delivery={"state": "failed", "error": "push rejected"},
        ))

        self.assertEqual(self.run_cli().returncode, 0)
        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 2)
        self.assertIn("accepted, failed delivery", final.stderr)
        self.assertIn("Implementation failed", self.page())

    def test_a_report_accept_is_terminal_in_the_final_report(self):
        store = self.frozen_store()
        finding = beat(
            n=1,
            state="flag",
            slots={
                "what": "x",
                "proof": "a.ts:1",
                "risk": "r",
                "fix": "f",
            },
        )
        store.put_beat(finding)
        action = store.produce("accept-1", 1, "accept", "include it")
        store.ack(action["seq"])
        store.export_json()
        (self.root / "session.sqlite3").unlink()

        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 0)
        self.assertTrue((self.root / "session.sqlite3").exists())
        self.assertIn("Outcome: report only", self.page())
        self.assertNotIn("<h2>What lands</h2>", self.page())

    def test_rendering_a_repaired_report_rewrites_its_findings_file(self):
        """Report mode has no delivery, so findings.md is where an accepted finding is
        readable once the session directory's tooling is gone."""
        store = self.frozen_store()
        store.put_beat(beat(
            n=1,
            state="flag",
            slots={"what": "x", "proof": "a.ts:1", "risk": "r", "fix": "f"},
        ))
        store.ack(store.produce("accept-1", 1, "accept", "include it")["seq"])
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute("SELECT body_json FROM beats WHERE n = 1").fetchone()
            finding = json.loads(row[0])
            finding["slots"] = {
                key.upper(): value for key, value in finding["slots"].items()
            }
            db.execute(
                "UPDATE beats SET body_json = ? WHERE n = 1", (json.dumps(finding),)
            )
        store.export_json()
        with connected(str(self.root / "session.sqlite3")) as db:
            db.execute("PRAGMA user_version = 5")
        findings = self.root / "findings.md"
        # What a build that could not read these keys left on disk.
        findings.write_text("# Findings: acme/widget#42\n", encoding="utf-8")

        done = self.run_cli()

        self.assertEqual(done.returncode, 0)
        self.assertIn("- **WHAT** x", findings.read_text(encoding="utf-8"))

    def test_a_report_with_zero_accepts_has_an_explicit_outcome(self):
        store = self.frozen_store()
        store.put_beat(beat(n=1, state="clean"))

        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 0)
        self.assertIn("Outcome: report only", self.page())
        self.assertNotIn("<h2>What lands</h2>", self.page())

    def test_a_pr_audience_mismatch_fails_final_validation(self):
        store = self.frozen_store(state="open")
        store.put_beat(beat(n=1, state="clean"))
        with connected(str(self.root / "session.sqlite3")) as db:
            row = db.execute(
                "SELECT body_json FROM session WHERE singleton = 1"
            ).fetchone()
            session = json.loads(row[0])
            session["audience"] = {"mode": "report", "why": "historical"}
            db.execute(
                "UPDATE session SET body_json = ? WHERE singleton = 1",
                (json.dumps(session),),
            )

        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 2)
        self.assertIn("does not match frozen PR lifecycle", final.stderr)

    def test_a_targetless_raw_report_is_rejected(self):
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "report", "why": "bypass delivery"},
        })
        self.put(beat(n=1, state="clean"))

        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 1)
        self.assertIn("report audience requires a frozen PR target", final.stderr)

    def test_raw_json_cannot_forge_an_accepted_report(self):
        store = self.frozen_store()
        store.put_beat(beat(
            n=1,
            state="flag",
            slots={
                "what": "x",
                "proof": "a.ts:1",
                "risk": "r",
                "fix": "f",
            },
        ))
        store.export_json()
        path = self.root / "beats" / "01.json"
        finding = json.loads(path.read_text(encoding="utf-8"))
        finding["state"] = "accepted"
        path.write_text(json.dumps(finding), encoding="utf-8")
        (self.root / "session.sqlite3").unlink()

        final = self.run_cli("--final")

        self.assertEqual(final.returncode, 1)
        self.assertIn("accepted legacy beat 1 has no accept action", final.stderr)

    def test_terminal_and_saved_report_name_the_same_blocker_and_next_step(self):
        self.session({
            "repo": "acme/widget", "audience": {"mode": "review"}, "plan": [{"n": 1}],
            "recommendation": "Fix the retry before merging.",
        })
        self.put(beat(n=1, state="accepted", blocks_merge=True, claim="Retry repeats a save",
                      delivery_kind="review", landed="https://example.test/review/2"))
        done = self.run_cli("--standalone", "--final")
        self.assertEqual(done.returncode, 0, done.stderr)
        for phrase in ("1 merge blocker", "Verify the changes before merging", "Retry repeats a save"):
            self.assertIn(phrase, done.stderr)
            self.assertIn(phrase, self.page())

    def test_a_final_review_with_its_url_exits_zero(self):
        review_url = "https://example.test/review/2"
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "review", "why": "another reviewer owns the PR"},
            "lands": [{
                "state": "landed",
                "what": "one accepted finding",
                "where": review_url,
            }],
        })
        self.put(beat(
            n=1,
            state="accepted",
            landed=review_url,
            delivery_kind="review",
        ))

        done = self.run_cli("--final")

        self.assertEqual(done.returncode, 0)
        self.assertIn("What lands", self.page())
        self.assertIn(review_url, self.page())

    def test_legacy_landed_beats_infer_the_delivery_kind(self):
        self.put(beat(
            n=1, state="accepted", landed="abc1234", branch="jacek/fix"
        ))
        self.assertEqual(self.run_cli("--final").returncode, 0)

        review_url = "https://example.test/review/2"
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "review", "why": "another reviewer owns the PR"},
        })
        self.put(beat(n=1, state="accepted", landed=review_url))
        self.assertEqual(self.run_cli("--final").returncode, 0)

    def test_a_malformed_audience_is_reported_without_crashing(self):
        self.session({"repo": "acme/widget", "audience": "review"})
        self.put(beat(n=1))

        done = self.run_cli()

        self.assertEqual(done.returncode, 2)
        self.assertIn("session audience must be an object", done.stderr)
        self.assertIn("acme/widget", self.page())

    def test_an_audience_object_requires_a_known_mode(self):
        self.session({"repo": "acme/widget", "audience": {"why": "other reviewers"}})
        self.put(beat(n=1))

        done = self.run_cli()

        self.assertEqual(done.returncode, 2)
        self.assertIn(
            "session audience mode must be branch, review, or report",
            done.stderr,
        )

    def test_a_legacy_pr_without_an_execution_policy_fails_closed(self):
        self.session({
            "target": {
                "kind": "github_pr",
                "repo": "acme/widget",
                "number": 42,
                "head_sha": "a" * 40,
            }
        })
        self.put(beat(n=1))

        done = self.run_cli()

        self.assertEqual(done.returncode, 2)
        self.assertIn("PR session has no execution policy", done.stderr)

    def test_a_cursor_that_disagrees_with_the_beats_exits_2(self):
        """The one problem no per-beat check can see: a beat that never got written
        leaves every beat that did valid."""
        self.session({"repo": "acme/widget", "cursor": 3})
        self.put(beat(n=1))
        done = self.run_cli()
        self.assertEqual(done.returncode, 2)
        self.assertIn("cursor is 3 but 1 beat files exist", done.stderr)

    def test_a_session_that_will_not_parse_exits_1(self):
        (self.root / "session.json").write_text("{ half written", encoding="utf-8")
        done = self.run_cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("render-report:", done.stderr)
        self.assertFalse((self.root / "report.html").exists())

    def test_the_database_wins_over_corrupt_legacy_exports(self):
        self.put(beat(n=1))
        store = rr.SessionStore(self.root)
        store.put_session(dict(store.snapshot()[0], title="authoritative"))
        (self.root / "session.json").write_text("{ stale", encoding="utf-8")
        (self.root / "beats" / "01.json").write_text("{ stale", encoding="utf-8")

        done = self.run_cli()

        self.assertEqual(done.returncode, 0)
        self.assertIn("authoritative", self.page())

    def question_export(self, mode):
        if mode == "review":
            store = self.frozen_store(state="open")
        else:
            self.session({"repo": "acme/widget", "audience": {"mode": "branch"}})
            store = rr.SessionStore(self.root)
        store.put_beat(beat())
        note = store.produce("call", 1, "note", "Keep the current policy.")
        store.ack(note["seq"])
        answered = store.produce("answered", 1, "question", "What is proven?")
        store.apply(answered["seq"], {
            "kind": "question", "answer": "The source check is proven.",
            "evidence": "a.ts:1, runtime remains unchecked.",
        })
        store.ack(answered["seq"])
        closed = store.produce("closed", 1, "question", "Can this be rechecked?")
        store.abandon_head(closed["seq"], "reviewer", "Withdrawn by the reviewer.")
        applied = store.produce("applied", 1, "question", "Was runtime tested?")
        store.apply(applied["seq"], {
            "kind": "question", "answer": "Runtime was not tested.",
            "evidence": "No-exec forbids running the PR code." if mode == "review"
                        else "Only source was inspected.",
        })
        store.produce("pending", 1, "question", "What should happen next?")
        original_session, original_beats = store.snapshot()
        store.export_json()
        (self.root / "session.sqlite3").unlink()
        return original_session, original_beats

    def assert_question_export_renders(self, mode):
        original_session, original_beats = self.question_export(mode)
        done = self.run_cli("--final")
        self.assertEqual(done.returncode, 0, done.stderr)
        page = self.page()
        questions = [
            "What is proven?", "Can this be rechecked?",
            "Was runtime tested?", "What should happen next?",
        ]
        positions = [page.index(question) for question in questions]
        self.assertEqual(positions, sorted(positions))
        for question in questions:
            self.assertIn(question, done.stderr)
        for text in (
            "The source check is proven.", "a.ts:1, runtime remains unchecked.",
            "Runtime was not tested.", "Question closed without an answer",
            "Awaiting an answer", "Keep the current policy.",
        ):
            self.assertIn(text, page)
        self.assertNotIn('data-action="question"', page)
        session, beats, _css, _by_n, _problems = rr.load(self.root, rr.default_css(), final=True)
        self.assertEqual(session, original_session)
        self.assertEqual(
            [{key: value for key, value in item.items() if key != "questions"} for item in beats],
            original_beats,
        )
        self.assertEqual(
            [question["state"] for question in beats[0]["questions"]],
            ["acked", "abandoned", "applied", "produced"],
        )
        self.assertFalse(rr.stored(self.root))
        self.assertNotIn('href="https://github.com/acme/widget/', page)
        if mode == "review":
            self.assertEqual(session["execution_policy"]["mode"], "no_exec")
            self.assertIn("No-exec forbids running the PR code.", page)

    def test_json_only_branch_exports_render_question_receipts(self):
        self.assert_question_export_renders("branch")

    def test_json_only_review_exports_render_question_receipts(self):
        self.assert_question_export_renders("review")

    def test_json_only_question_exports_use_the_store_result_validation(self):
        self.question_export("branch")
        path = self.root / "decisions.jsonl"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        records[1]["result"]["call"] = "This must not become the reviewer call."
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

        done = self.run_cli("--final")

        self.assertEqual(done.returncode, 1)
        self.assertIn("question result requires kind, non-empty answer and evidence", done.stderr)
        self.assertFalse((self.root / "session.sqlite3").exists())

    def test_json_only_beats_cannot_forge_question_history(self):
        for with_receipts in (False, True):
            with self.subTest(with_receipts=with_receipts):
                if with_receipts:
                    self.question_export("branch")
                self.put(beat(questions=[{
                    "seq": 100, "question": "Forged question", "state": "acked",
                    "answer": "Forged answer", "evidence": "Forged evidence",
                }]))

                done = self.run_cli()

                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("Forged", self.page())
                self.assertNotIn("Forged", done.stderr)
                if with_receipts:
                    self.assertIn("What is proven?", self.page())

    def test_legacy_notes_that_look_like_questions_keep_the_old_reader(self):
        self.put(beat(state="accepted", landed="abc1234", branch="jacek/fix",
                      call="Is this proven?"))
        (self.root / "decisions.jsonl").write_text(
            json.dumps({"seq": 1, "action": "note", "note": "Is this proven?"}) + "\n",
            encoding="utf-8",
        )

        done = self.run_cli("--final")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Is this proven?", self.page())
        self.assertNotIn("Your question", self.page())
        self.assertFalse((self.root / "session.sqlite3").exists())

    def test_legacy_without_questions_ignores_partial_decision_exports(self):
        self.put(beat(call="Keep the existing call."))
        records = (json.dumps({"seq": 1, "action": "note", "note": "A note."}) + "\n").encode()
        for tail in (b'{"action":', b'\xff'):
            with self.subTest(tail=tail):
                (self.root / "decisions.jsonl").write_bytes(records + tail)

                done = self.run_cli("--final")

                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("Keep the existing call.", self.page())
                self.assertFalse(rr.stored(self.root))

    def test_question_exports_strictly_validate_the_whole_receipt_log(self):
        self.question_export("branch")
        path = self.root / "decisions.jsonl"
        records = path.read_bytes()
        for tail, problem in ((b'{"action":', "malformed"), (b'\xff', "not valid UTF-8")):
            with self.subTest(tail=tail):
                path.write_bytes(records + tail)

                done = self.run_cli("--final")

                self.assertEqual(done.returncode, 1)
                self.assertIn(problem, done.stderr)
                self.assertFalse(rr.stored(self.root))

    def test_the_database_projection_exposes_failed_delivery(self):
        self.session({
            "repo": "acme/widget",
            "audience": {"mode": "branch", "why": "the author owns the branch"},
        })
        self.put(beat(
            n=1,
            state="flag",
            slots={"what": "x", "proof": "a.ts:1", "risk": "r", "fix": "pin it"},
        ))
        store = rr.SessionStore(self.root)
        action = store.produce("accept-1", 1, "accept", "")
        store.fail(action["seq"], "tests failed", "repair the fixture")

        done = self.run_cli()

        self.assertEqual(done.returncode, 0)
        self.assertIn("Implementation failed", self.page())
        self.assertIn("tests failed", self.page())
        self.assertIn("Next attempt: repair the fixture", self.page())

    def test_a_usage_error_exits_1_rather_than_naming_a_beat_to_fix(self):
        """argparse spends 2 on this, and 2 already means "rendered, go fix a beat".
        A mistyped flag sent the walk looking for a page that was never written."""
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "render-report.py"), "--bogus", str(self.root)],
            capture_output=True, text=True,
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("render-report:", done.stderr)

    def test_standalone_adds_the_shell_and_plain_stays_a_fragment(self):
        """The viewport tag lives in the shell, and report.css has a 620px breakpoint
        that never fires without it."""
        self.put(beat(n=1))
        self.run_cli("--standalone")
        self.assertTrue(self.page().startswith("<!doctype html>"))
        self.assertIn("viewport", self.page())
        self.run_cli()
        self.assertNotIn("<!doctype", self.page())

    def test_live_adds_the_controls_and_plain_does_not(self):
        self.put(beat(n=1))
        self.run_cli("--live")
        self.assertIn('data-action="note"', self.page())
        self.run_cli()
        self.assertNotIn("data-action", self.page())

    def test_live_reuses_an_action_id_until_the_request_succeeds(self):
        self.put(beat(n=1))
        self.run_cli("--live")

        page = self.page()
        self.assertIn("underwrite.pending-action", page)
        self.assertIn("session_id: sessionId", page)
        self.assertIn("pending.session_id !== sessionId", page)
        self.assertIn("sessionId !== incomingSessionId", page)
        self.assertIn("location.reload()", page)
        self.assertIn("pending && !sameAction(pending, fresh)", page)
        self.assertIn("retry automatically on the next live update", page)
        self.assertIn("Your new action was not sent. Your draft stays here.", page)
        self.assertIn("Reload to retry the saved ${noun} now.", page)
        self.assertIn("Keep this tab open and try the same action again.", page)
        self.assertIn("if (pending && state.head_id === pending.id)", page)
        self.assertIn("sent.status >= 400 && sent.status < 500", page)
        self.assertIn("sendAction(pending)", page)
        self.assertIn("!connected || !usable || awaitingSeq !== null", page)
        self.assertIn("body: JSON.stringify(payload)", page)
        response_guard = page.index("if (!sent.ok)")
        self.assertGreater(page.index("remember(null)", response_guard), response_guard)

    def test_the_page_names_why_each_held_or_lost_state_is_held(self):
        """DD-2362: the page went quiet or said the wrong thing in states it could name.
        Behaviour is driven in a browser; these pin the strings that behaviour reads."""
        self.put(beat(n=1))
        self.run_cli("--live")

        page = self.page()
        # an applied head is stored; only a produced one needs saying again
        self.assertIn("held(state.head_kind, state.head_state)", page)
        # a stored call is not the reviewer's to repeat, but a stopped walk still needs telling
        self.assertIn("is recorded; if the walk has stopped, tell it in the terminal", page)
        # a restarted server is on a new port, so the tab says where to look
        self.assertIn("open the new URL it gives you", page)
        self.assertIn("clearTimeout(lostTimer)", page)
        # a resolution is one-way, and the confirm says so
        self.assertIn("Once saved, this decision is final.", page)
        # a typed note outlives a reload, and a sent one does not come back
        self.assertIn("sessionStorage.setItem(draftKey", page)
        self.assertIn("if (note && note.value.trim() === pending.note) note.value = ''", page)
        self.assertIn("if (drafts[key]?.trim() === pending.note) keepDraft(key, '')", page)
        self.assertIn("confirmSubmission(submission)", page)
        self.assertIn("confirmSubmission(pending)", page)
        self.assertLess(page.index("restoreDrafts();"), page.index("restorePending();\n"))

    def test_live_first_sync_and_content_swaps_preserve_drafts(self):
        self.put(beat(n=1))
        self.run_cli("--live")

        page = self.page()
        self.assertIn("const drafts = new Map", page)
        self.assertIn("note.value = drafts.get(row.dataset.acts)", page)
        self.assertIn("requestSwap(state.rev)", page)
        self.assertIn("if (!response.ok)", page)
        self.assertIn("rev = targetRev", page)
        self.assertIn("rev !== desiredRev", page)
        self.assertIn("restorePending()", page)
        self.assertIn(
            "enable(!sending && connected && usable && awaitingSeq === null)", page
        )
        self.assertIn("enable(connected && usable && awaitingSeq === null)", page)
        self.assertIn("receipt.seq > observedSeq", page)
        self.assertIn("observedSeq >= awaitingSeq", page)
        self.assertNotIn("data-reason=", page.split("<script>", 1)[1])
        self.assertIn("chip.dataset.reason === reason", page)

    def test_out_puts_the_page_where_it_is_told(self):
        self.put(beat(n=1))
        self.run_cli("--out", str(self.root / "elsewhere.html"))
        self.assertIn("acme/widget", self.page("elsewhere.html"))
        self.assertFalse((self.root / "report.html").exists())


class AnchorCli(unittest.TestCase):
    """The exit codes Phase 4 reads and the frozen and standalone input modes."""

    DIFF = b"+++ b/x.py\n@@ -10,2 +10,3 @@\n ctx\n+a\n+b\n"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        source = self.dir / "captured.diff"
        metadata = self.dir / "captured.json"
        source.write_bytes(self.DIFF)
        metadata.write_text("{}\n", encoding="utf-8")
        self.head = "b" * 40
        va.SessionStore(self.dir, create=True).freeze_target(
            {
                "version": 1,
                "kind": "github_pr",
                "repo": "acme/widget",
                "number": 42,
                "state": "open",
                "merged_at": None,
                "base_sha": "a" * 40,
                "head_sha": self.head,
                "head_repo_id": 123,
                "head_repo": "acme/widget",
                "head_ref": "feature",
                "merge_base_sha": "c" * 40,
                "changed_files": 1,
            },
            source,
            metadata,
        )
        self.payload(11)

    def payload(self, line, commit_id=None):
        payload = {"body": "head", "event": "COMMENT", "comments": [
            {"path": "x.py", "line": line, "side": "RIGHT", "body": "n"}]}
        if commit_id is not None:
            payload["commit_id"] = commit_id
        (self.dir / "review.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )

    def run_cli(self, *args, **kw):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "validate-anchors.py"), *args],
            capture_output=True, text=True, cwd=str(self.dir), **kw,
        )

    def test_a_valid_anchor_exits_0_and_says_so(self):
        done = self.run_cli("--diff", "pr.diff", "--payload", "review.json")
        self.assertEqual(done.returncode, 0)
        self.assertIn("all anchors valid", done.stderr)
        self.assertEqual(json.loads(done.stdout)["comments"][0]["line"], 11)

    def test_with_no_out_the_corrected_payload_goes_to_stdout(self):
        self.payload(15)
        done = self.run_cli("--diff", "pr.diff", "--payload", "review.json")
        self.assertEqual(done.returncode, 2)
        self.assertEqual(json.loads(done.stdout)["comments"][0]["line"], 12)
        self.assertIn("snap", done.stderr)

    def test_a_diff_on_stdin_is_read_the_same_way(self):
        done = self.run_cli(
            "--diff", "-", "--payload", "review.json", input=self.DIFF.decode())
        self.assertEqual(done.returncode, 0)

    def test_session_mode_uses_the_frozen_diff_and_injects_the_head(self):
        done = self.run_cli("--session", str(self.dir), "--payload", "review.json")
        self.assertEqual(done.returncode, 0)
        self.assertIn("all anchors valid", done.stderr)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["commit_id"], self.head)
        self.assertIn("<!-- underwrite-review:", payload["body"])

    def test_session_mode_rejects_a_conflicting_delivery_marker(self):
        payload = json.loads((self.dir / "review.json").read_text(encoding="utf-8"))
        payload["body"] += "\n\n<!-- underwrite-review:" + "0" * 32 + " -->"
        (self.dir / "review.json").write_text(json.dumps(payload), encoding="utf-8")

        done = self.run_cli("--session", str(self.dir), "--payload", "review.json")

        self.assertEqual(done.returncode, 1)
        self.assertIn("conflicting delivery marker", done.stderr)

    def test_session_mode_rejects_a_conflicting_commit_id(self):
        self.payload(11, commit_id=self.head[:12])
        done = self.run_cli("--session", str(self.dir), "--payload", "review.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("does not match the frozen head", done.stderr)

    def test_session_mode_refuses_a_pending_review(self):
        payload = json.loads((self.dir / "review.json").read_text(encoding="utf-8"))
        payload.pop("event")
        (self.dir / "review.json").write_text(json.dumps(payload), encoding="utf-8")

        done = self.run_cli("--session", str(self.dir), "--payload", "review.json")

        self.assertEqual(done.returncode, 1)
        self.assertIn("not leave it pending", done.stderr)

    def test_session_mode_rejects_a_tampered_diff(self):
        (self.dir / "pr.diff").write_bytes(b"x" * len(self.DIFF))
        done = self.run_cli("--session", str(self.dir), "--payload", "review.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("pr.diff does not match", done.stderr)

    def test_a_payload_that_will_not_parse_exits_1(self):
        (self.dir / "review.json").write_text("{ half written", encoding="utf-8")
        done = self.run_cli("--diff", "pr.diff", "--payload", "review.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("validate-anchors:", done.stderr)

    def test_a_diff_that_is_not_there_exits_1(self):
        done = self.run_cli("--diff", "nope.diff", "--payload", "review.json")
        self.assertEqual(done.returncode, 1)

    def test_forgetting_the_diff_exits_1_rather_than_looking_like_a_fixed_anchor(self):
        """2 means "anchors moved, carry on", and Phase 4 then posts --out. Left at
        argparse's own 2, that is whatever the run before it happened to write."""
        done = self.run_cli("--payload", "review.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("validate-anchors:", done.stderr)

    def test_folded_comments_land_before_the_marker_and_neutralize_quoted_markers(self):
        foreign_marker = "<!-- underwrite-review:" + "0" * 32 + " -->"
        payload = {
            "body": "summary",
            "event": "COMMENT",
            "comments": [{
                "path": "outside.py",
                "line": 99,
                "side": "RIGHT",
                "body": f"Watch out for {foreign_marker} in body text.",
            }],
        }
        (self.dir / "review.json").write_text(json.dumps(payload), encoding="utf-8")

        first = self.run_cli(
            "--session", str(self.dir), "--payload", "review.json", "--out", "fixed.json"
        )
        self.assertEqual(first.returncode, 2, first.stderr)
        fixed = json.loads((self.dir / "fixed.json").read_text(encoding="utf-8"))
        session_marker = va.SessionStore(self.dir).review_marker()
        self.assertTrue(fixed["body"].endswith(session_marker), fixed["body"])
        self.assertNotIn(foreign_marker, fixed["body"])
        self.assertEqual(va.REVIEW_MARKER.findall(fixed["body"]), [session_marker])

        second = self.run_cli("--session", str(self.dir), "--payload", "fixed.json")
        self.assertEqual(second.returncode, 0, second.stderr)

    def test_review_body_over_github_limit_is_refused_with_exit_1(self):
        payload = {
            "body": "x" * 65_537,
            "event": "COMMENT",
            "comments": [],
        }
        (self.dir / "review.json").write_text(json.dumps(payload), encoding="utf-8")
        done = self.run_cli("--diff", "pr.diff", "--payload", "review.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("65,536", done.stderr)

        payload_folded = {
            "body": "x" * 65_500,
            "event": "COMMENT",
            "comments": [{
                "path": "outside.py",
                "line": 99,
                "side": "RIGHT",
                "body": "y" * 50,
            }],
        }
        (self.dir / "review.json").write_text(json.dumps(payload_folded), encoding="utf-8")
        done_session = self.run_cli("--session", str(self.dir), "--payload", "review.json")
        self.assertEqual(done_session.returncode, 1)
        self.assertIn("65,536", done_session.stderr)


class Snapping(unittest.TestCase):
    def test_nearest_valid_line_wins(self):
        self.assertEqual(va.snap(10, {3, 8, 20}), 8)

    def test_ties_prefer_the_earlier_line(self):
        self.assertEqual(va.snap(10, {8, 12}), 8)

    def test_beyond_the_window_returns_nothing(self):
        self.assertIsNone(va.snap(100, {1, 2}))

    def test_exactly_at_the_window_edge_still_snaps(self):
        self.assertEqual(va.snap(100, {100 - va.SNAP_WINDOW}), 100 - va.SNAP_WINDOW)

    def test_no_valid_lines_returns_nothing(self):
        self.assertIsNone(va.snap(10, set()))


class AnchorValidation(unittest.TestCase):
    DIFF = "+++ b/x.py\n@@ -10,2 +10,3 @@\n ctx\n+a\n+b\n"

    def run_on(self, comments, body="head"):
        payload = {"body": body, "event": "COMMENT", "comments": comments}
        report = va.validate(payload, va.parse_diff(self.DIFF))
        return payload, report

    def test_a_valid_anchor_is_left_alone(self):
        payload, report = self.run_on([{"path": "x.py", "line": 11, "side": "RIGHT", "body": "ok"}])
        self.assertEqual(report, [])
        self.assertEqual(payload["comments"][0]["line"], 11)

    def test_a_near_miss_is_snapped(self):
        payload, report = self.run_on([{"path": "x.py", "line": 15, "side": "RIGHT", "body": "ok"}])
        self.assertEqual(payload["comments"][0]["line"], 12)
        self.assertIn("snap", report[0])

    def test_a_file_outside_the_diff_is_folded_into_the_body(self):
        payload, report = self.run_on([{"path": "other.py", "line": 3, "side": "RIGHT", "body": "note"}])
        self.assertEqual(payload["comments"], [])
        self.assertIn("note", payload["body"])
        self.assertIn("other.py", payload["body"])
        self.assertIn("fold", report[0])

    def test_folding_keeps_the_original_body(self):
        payload, _ = self.run_on(
            [{"path": "other.py", "line": 3, "side": "RIGHT", "body": "note"}], body="original"
        )
        self.assertTrue(payload["body"].startswith("original"))

    def test_an_unsnappable_line_in_a_known_file_is_folded(self):
        payload, report = self.run_on([{"path": "x.py", "line": 900, "side": "RIGHT", "body": "far"}])
        self.assertEqual(payload["comments"], [])
        self.assertIn("no hunk within", report[0])

    def test_a_stale_start_line_is_dropped_when_the_anchor_moves(self):
        payload, _ = self.run_on(
            [{"path": "x.py", "line": 15, "side": "RIGHT", "start_line": 14, "start_side": "RIGHT", "body": "r"}]
        )
        comment = payload["comments"][0]
        self.assertNotIn("start_line", comment)
        self.assertNotIn("start_side", comment)

    def test_side_is_respected(self):
        payload, _ = self.run_on([{"path": "x.py", "line": 10, "side": "LEFT", "body": "ok"}])
        self.assertEqual(payload["comments"][0]["line"], 10)

    def test_an_invalid_start_line_is_dropped_even_when_the_end_is_valid(self):
        """The end being valid used to return early, so the start was never looked at
        and GitHub rejected the whole review."""
        payload, report = self.run_on(
            [{"path": "x.py", "line": 11, "side": "RIGHT", "start_line": 999,
              "start_side": "RIGHT", "body": "multiline"}]
        )
        self.assertNotIn("start_line", payload["comments"][0])
        self.assertIn("dropped start_line 999", report[0])

    def test_an_inverted_range_is_dropped(self):
        payload, report = self.run_on(
            [{"path": "x.py", "line": 11, "side": "RIGHT", "start_line": 12,
              "start_side": "RIGHT", "body": "inverted"}]
        )
        self.assertNotIn("start_line", payload["comments"][0])
        self.assertIn("dropped start_line 12", report[0])

    def test_a_valid_range_is_left_alone(self):
        payload, report = self.run_on(
            [{"path": "x.py", "line": 12, "side": "RIGHT", "start_line": 11,
              "start_side": "RIGHT", "body": "range"}]
        )
        self.assertEqual(report, [])
        self.assertEqual(payload["comments"][0]["start_line"], 11)

    def test_start_line_is_checked_against_its_own_side(self):
        """GitHub allows start_side to differ from side. Checking the start against
        side's lines passes a start that is not on the side it claims."""
        payload, _ = self.run_on(
            [{"path": "x.py", "line": 12, "side": "RIGHT", "start_line": 11,
              "start_side": "LEFT", "body": "mixed"}]
        )
        self.assertNotIn("start_line", payload["comments"][0])

    def test_a_side_with_no_lines_says_so_rather_than_file_not_in_diff(self):
        files = va.parse_diff("--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x\n")
        payload = {"body": "b", "event": "COMMENT",
                   "comments": [{"path": "new.py", "line": 1, "side": "LEFT", "body": "n"}]}
        report = va.validate(payload, files)
        self.assertIn("no LEFT lines", report[0])

    def test_a_separator_in_the_content_no_longer_moves_a_comment(self):
        """The desync was silent, so the anchor did not fail: it fell through to snap()
        and the note about `export default KEY` got posted on the line two above it."""
        diff = (
            "+++ b/web/app.js\n@@ -40,0 +41,3 @@\n"
            '+const TIP = "press\u2028enter";\n'
            "+const KEY = process.env.SECRET;\n"
            "+export default KEY;\n"
        )
        payload = {"body": "", "event": "COMMENT", "comments": [
            {"path": "web/app.js", "line": 43, "side": "RIGHT", "body": "exports a secret"}]}
        report = va.validate(payload, va.parse_diff(diff))
        self.assertEqual(report, [])
        self.assertEqual(payload["comments"][0]["line"], 43)

    def test_a_non_integer_line_is_folded_rather_than_crashing(self):
        payload, report = self.run_on([{"path": "x.py", "line": None, "side": "RIGHT", "body": "n"}])
        self.assertEqual(payload["comments"], [])
        self.assertIn("fold", report[0])


class SecondReadAndCarriedRounds(unittest.TestCase):
    """The page says when a flag survived a second read or was demoted by one, and a
    replacement names its round and the calls it inherits."""

    FLAG = {
        "n": 1, "state": "flag", "claim": "unpinned", "where": "a.py:1",
        "slots": {"what": "x", "proof": "a.py:1", "risk": "r", "fix": "pin it"},
        "decision": {"question": "Include it?", "recommendation": "Include it."},
    }

    def test_a_confirmed_and_a_disputed_read_each_say_so_on_the_card(self):
        confirmed = dict(self.FLAG, second_read={"verdict": "confirmed", "evidence": "new at a.py:1"})
        disputed = {
            "n": 2, "state": "unverified", "claim": "timeout", "where": "a.py:2",
            "slots": {"what": "y", "proof": "a.py:2"},
            "second_read": {"verdict": "disputed", "evidence": "the base had it"},
        }
        page = rr.render({"repo": "acme/widget", "number": 7}, [confirmed, disputed], "", {})
        self.assertIn('<span class="lbl">Confirmed by a second read</span><span>new at a.py:1</span>', page)
        self.assertIn('<span class="lbl">A second read disputed this flag</span><span>the base had it</span>', page)

    def test_a_flag_that_was_not_read_twice_says_so(self):
        unread = dict(self.FLAG, second_read={"verdict": "unread", "evidence": "no subagent tool"})
        page = rr.render({"repo": "acme/widget", "number": 7}, [unread], "", {})
        self.assertIn('<span class="lbl">Not read twice</span><span>no subagent tool</span>', page)

    def test_a_flag_raised_over_a_drop_says_how_it_differs(self):
        beat = dict(self.FLAG, over_drop="the pin holds; the name shadows a builtin")
        page = rr.render({"repo": "acme/widget", "number": 7}, [beat], "", {})
        self.assertIn('<span class="lbl">Raised over an earlier drop</span><span>the pin holds; the name shadows a builtin</span>', page)

    def test_a_beat_with_no_second_read_shows_no_line(self):
        page = rr.render({"repo": "acme/widget", "number": 7}, [self.FLAG], "", {})
        self.assertNotIn("second-read", page)

    def test_a_replacement_names_its_round_and_carries_the_settled_calls(self):
        session = {
            "repo": "acme/widget", "number": 7,
            "audience": {"mode": "review", "why": "open PR"},
            "predecessor": {
                "session": "acme-widget-pr7", "round": 2, "base_sha": "a" * 40,
                "head_sha": "b" * 40, "moved": {"a.py": [4, 5]},
                "carried": [
                    {"round": 1, "n": 1, "state": "dropped", "where": "a.py:2",
                     "reason": "intentional", "call": "pinned on purpose"},
                    {"round": 1, "n": 2, "state": "accepted", "where": "a.py:9",
                     "claim": "missing guard", "call": "Include it.",
                     "landed": "https://github.com/acme/widget/pull/7#pullrequestreview-1"},
                ],
            },
        }
        page = rr.render(session, [], "", {})
        self.assertIn('<span class="sep">·</span><span>round 2</span>', page)
        self.assertIn("Carried from earlier rounds", page)
        self.assertIn("This round walks 2 lines in 1 file that moved since bbbbbbb.", page)
        self.assertIn("Everything else was walked in round 1. These calls are not in the counts above.", page)
        self.assertIn("<strong>Dropped as intentional.</strong>", page)
        self.assertIn("<strong>Included.</strong> missing guard.", page)
        self.assertIn("<q>pinned on purpose</q>", page)

    def test_an_open_or_undelivered_carry_says_nobody_settled_it(self):
        carried = [
            {"round": 1, "n": 1, "state": "flag", "where": "a.py:2"},
            {"round": 1, "n": 2, "state": "accepted", "where": "a.py:9", "call": "Include it."},
        ]
        session = {
            "repo": "acme/widget", "number": 7, "audience": {"mode": "review", "why": "open"},
            "predecessor": {"round": 2, "head_sha": "b" * 40, "moved": {}, "carried": carried},
        }
        page = rr.render(session, [], "", {})
        self.assertIn("<strong>Still open, raised again here if it holds.</strong>", page)
        self.assertIn("<strong>Accepted, never posted.</strong>", page)

    def test_a_carried_open_flag_says_its_line_changed_and_nothing_more(self):
        carried = [{"round": 1, "n": 2, "state": "flag", "where": "a.py:4", "line_changed": 2}]
        session = {
            "repo": "acme/widget", "number": 7, "audience": {"mode": "review", "why": "open"},
            "predecessor": {"round": 3, "head_sha": "c" * 40, "moved": {}, "carried": carried},
        }
        page = rr.render(session, [], "", {})
        self.assertIn("<strong>Still open, raised again here if it holds; its line has changed since round 2.</strong>", page)
        self.assertNotIn("walked it again", page)

    def test_a_first_round_session_shows_neither(self):
        page = rr.render({"repo": "acme/widget", "number": 7}, [], "", {})
        self.assertNotIn("Carried from earlier rounds", page)
        self.assertNotIn("round 2", page)


if __name__ == "__main__":
    unittest.main()
