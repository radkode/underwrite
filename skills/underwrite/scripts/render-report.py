#!/usr/bin/env python3
"""
Render an underwrite session into a self-contained report page.

Reads the authoritative session database, falling back to legacy JSON, inlines
assets/report.css, and writes one HTML file that makes no external requests.

Output is a body fragment. Phase 4 passes --standalone for a document shell,
because the finished page is a local file unless the reviewer opts into publishing.

Beats are ordered by what is owed, not by beat number: open flags first, then
decided, then read but not run, then checked, then dropped. That ordering is the whole
point of the page.

Exit 0  every beat validated
Exit 2  the page rendered, but some beat failed validation and carries an
        UNPROVEN chip. Never fail at the last step of a session.
Exit 1  usage or parse error
"""
import argparse
import html
import json
import re
import shlex
import sqlite3
import sys
import textwrap
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from diff_lines import LOCATION_LINE, quote_sources, resolve_path  # noqa: E402
from session_store import (
    AUDIENCE_MODES,
    BEAT_SLOTS as SLOTS,
    SessionStore,
    StoreError,
    canonical_slots,
    read_legacy_beats,
    validate_beat,
)

# state -> (css suffix, token shown before the claim)
# `decided` borrows the accepted palette on purpose: the reviewer said yes to both, and
# they sit in the same section, so the token is what separates them.
STATE_STYLE = {
    "clean": ("clean", "CLEAN"),
    "flag": ("flag", "FLAG"),
    "unverified": ("unver", "UNVERIFIED"),
    "accepted": ("acc", "ACCEPTED"),
    "dropped": ("drop", "DROPPED"),
    "decided": ("acc", "DECIDED"),
}

# (heading, hint, states, expanded by default)
SECTIONS = (
    ("Decisions owed", "out of item order, on purpose", ("flag",), True),
    ("Decided", "your call, and what came of it", ("accepted", "decided"), True),
    ("Read, not run", "nothing owed; this is where your own reading goes", ("unverified",), False),
    ("Checked", "a run backs each one", ("clean",), False),
    ("Dropped", "raised, then set aside", ("dropped",), False),
)

# An accepted finding is named for what the reviewer's button did, so the token and the
# button share a word.
ACCEPTED_TOKEN = {"branch": "IMPLEMENTED", "review": "INCLUDED", "report": "INCLUDED"}


# How the page spells a dropped beat's reason; the store keeps the key.
REASON_LABEL = {
    "wrong": "wrong",
    "intentional": "intentional",
    "not-worth-it": "not worth it",
    "pre-existing": "pre-existing",
}
SECOND_READ_LABEL = {
    "confirmed": "Confirmed by a second read",
    "disputed": "A second read disputed this flag",
    "unread": "Not read twice",
}


def state_token(state, mode, landed=True):
    suffix, token = STATE_STYLE.get(state, ("unver", "UNVERIFIED"))
    if state != "accepted":
        return suffix, token
    # Implemented is a claim about the code, so it waits for the commit.
    if mode == "branch" and not landed:
        return suffix, "TO IMPLEMENT"
    return suffix, ACCEPTED_TOKEN[mode]


LANDS_TAG = {"landed": "Landed", "ready": "Ready", "open": "Your call"}
FRAME_PROSE = (("claim_check", "Claim check"),)
# (session key, the question the reviewer answered before the walk)
FRAME_CALLS = (
    ("orient_call", "Is the summary of this change right?"),
    ("plan_call", "In what order should the items be read?"),
)

# Only for --standalone. The viewport tag is load-bearing: report.css has a
# 620px breakpoint that never fires without it.
SHELL = (
    '<!doctype html>\n<html lang="en">\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
)

# Only for --live, which serve.py uses. Polls a fingerprint and swaps the body when
# it moves, preserving which beats the reviewer had expanded. Decisions POST back.
LIVE_JS = """<script>
(() => {
  const body = document.getElementById('live-body');
  const NAVIGATION = new Set(['next', 'back', 'skip']);
  const LOST_AFTER_MS = 10000;
  let liveClass = 'live starting', liveText = 'connecting';
  let between = false, lastPhase = null, done = false;
  let armed = null;
  const pendingKey = 'underwrite.pending-action';
  let rev = null, known = new Set(), usable = false, connected = false, sessionId = null;
  let sending = false, pending = null;
  let desiredRev = null, swapPromise = null, swapRetry = null, resumedPending = false;
  let retryWhenIdle = false;
  let observedSeq = 0, awaitingSeq = null;

  // Only a second activation of the same unchanged decision can commit it.
  const ARMS = new Set(['accept', 'drop', 'decide']);

  function disarm() {
    if (!armed) return;
    armed.cancel.remove();
    armed.button.textContent = armed.label;
    armed.button.classList.remove('is-armed');
    // Only take back the prompt disarming makes untrue; a send message outranks it.
    const msg = armed.button.closest('.acts').querySelector('.act-msg');
    if (msg && msg.textContent === armed.message) msg.textContent = '';
    armed = null;
  }

  function arm(button, n) {
    disarm();
    const label = button.textContent;
    const cancel = document.createElement('button');
    cancel.className = 'act';
    cancel.textContent = 'Cancel';
    cancel.onclick = () => { disarm(); button.focus(); };
    const message = button.dataset.action === 'accept' && body.dataset.mode === 'review'
      ? `Queue item ${n} for the GitHub review? You approve the complete review before posting.`
      : `Confirm your decision for item ${n}. Once saved, this decision is final.`;
    armed = { button, label, cancel, message };
    button.textContent = 'Confirm ' + label.toLowerCase();
    button.classList.add('is-armed');
    button.after(cancel);
    return message;
  }

  // A queued action disables the row, so the pill says why and how to get moving.
  // There is no listening variant: serve.py's wait() returns early on a pending head,
  // so a walk can only park when nothing is outstanding. An applied head is already
  // stored, so it is not the reviewer's to repeat; a walk that failed or stopped still
  // needs telling, which is the one thing the page cannot do.
  const NOUNS = {
    accept: 'decision', drop: 'decision', decide: 'decision',
  };
  function held(kind, headState) {
    if (kind === 'next') {
      const message = headState === 'applied'
        ? 'Next item recorded. Waiting for the agent to continue.'
        : 'Next item requested. Waiting for the agent.';
      const draft = document.querySelector('#stage .note');
      return draft?.value.trim() ? message + ' Open item ' + draft.closest('.acts').dataset.acts + ' for your draft.' : message;
    }
    if (kind === 'question') {
      return headState === 'applied'
        ? 'the answer is recorded; waiting for the walk to acknowledge it'
        : 'Question sent. Waiting for the agent to answer.';
    }
    const noun = NOUNS[kind] || kind || 'call';
    return headState === 'applied'
      ? 'your ' + noun + ' is recorded; if the walk has stopped, tell it in the terminal'
      : 'holding your ' + noun + ' until the walk picks it up, or say it in the terminal';
  }

  function paintLive(cls, text) {
    if (cls !== undefined) { liveClass = cls; liveText = text; }
    const live = document.getElementById('live');
    if (live) { live.className = liveClass; live.textContent = liveText; }
  }

  // A Next beat that is produced but not yet applied means the walk is between beats:
  // the stage shows the ghost of what is coming and the beat that just left folds up.
  function paintStage() {
    const stage = document.getElementById('stage');
    if (!stage) return;
    stage.classList.toggle('is-between', between);
    const ghost = stage.querySelector('.ghost');
    const card = stage.querySelector('.beat');
    if (ghost && card) ghost.hidden = !between;
    if (card && between) card.open = false;
  }

  try { pending = JSON.parse(sessionStorage.getItem(pendingKey)); } catch (_) {}
  if (!pending || typeof pending.id !== 'string'
      || typeof pending.session_id !== 'string') {
    pending = null;
    try { sessionStorage.removeItem(pendingKey); } catch (_) {}
  }

  let pendingStored = !!pending;
  function remember(value) {
    pending = value;
    if (!value) clearRetryHints();
    try {
      if (value) sessionStorage.setItem(pendingKey, JSON.stringify(value));
      else sessionStorage.removeItem(pendingKey);
      pendingStored = !!value;
    } catch (_) { pendingStored = false; }
  }

  // A body swap keeps typed notes from the DOM; a reload has only this.
  const draftKey = 'underwrite.note-drafts';
  function storedDrafts() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(draftKey));
      return saved && saved.session_id === sessionId && saved.notes ? saved.notes : {};
    } catch (_) { return {}; }
  }
  function keepDraft(key, value) {
    if (!sessionId) return;
    const notes = storedDrafts();
    if (value) notes[key] = value; else delete notes[key];
    try {
      sessionStorage.setItem(draftKey, JSON.stringify({ session_id: sessionId, notes }));
    } catch (_) {}
  }
  const reasonChip = (row, reason) => reason
    ? [...row.querySelectorAll('.why')].find(chip => chip.dataset.reason === reason)
    : null;
  function restoreDrafts() {
    const notes = storedDrafts();
    document.querySelectorAll('.acts').forEach(row => {
      const note = row.querySelector('.note');
      const saved = notes[row.dataset.acts];
      if (note && !note.value && saved) note.value = saved;
      const why = notes[row.dataset.acts + '/why'];
      if (why && !reasonOf(row)) {
        const chip = reasonChip(row, why);
        if (chip) chip.setAttribute('aria-pressed', 'true');
      }
    });
  }

  // One reason per row, radio-style, and picking one sends nothing: Drop still asks twice,
  // and a pick after arming is another button, so it answers no like any other.
  const reasonOf = row => {
    const picked = row.querySelector('.why[aria-pressed="true"]');
    return picked ? picked.dataset.reason : '';
  };
  function pick(button) {
    disarm();
    const row = button.closest('.acts');
    const on = button.getAttribute('aria-pressed') !== 'true';
    row.querySelectorAll('.why').forEach(b => b.setAttribute('aria-pressed', 'false'));
    if (on) button.setAttribute('aria-pressed', 'true');
    keepDraft(row.dataset.acts + '/why', on ? button.dataset.reason : '');
  }

  const beatIds = () => new Set([...document.querySelectorAll('.beat')].map(d => d.dataset.n));
  const openIds = () => new Set([...document.querySelectorAll('.beat[open]')].map(d => d.dataset.n));

  const rowKey = value => value.draftRow ?? (value.n === null ? 'walk' : String(value.n));
  const sameAction = (left, right) => left.session_id === right.session_id
    && left.n === right.n
    && left.action === right.action && left.note === right.note
    && (left.reason || '') === (right.reason || '');
  const actionRow = value => [...document.querySelectorAll('.acts')]
    .find(row => row.dataset.acts === rowKey(value));

  function editDraft(key, words) {
    if (pending && key === rowKey(pending) && !pending.draftEdited) {
      remember({ ...pending, draftEdited: true });
    }
    keepDraft(key, words);
  }

  function confirmSubmission(value) {
    if (!pending || pending.id !== value.id || pending.session_id !== sessionId) return;
    const key = rowKey(pending);
    const note = actionRow(pending)?.querySelector('.note');
    const drafts = storedDrafts();
    if (!pending.draftEdited) {
      if (note && note.value.trim() === pending.note) note.value = '';
      if (drafts[key]?.trim() === pending.note) keepDraft(key, '');
    }
    if (pending.action === 'drop' && drafts[key + '/why'] === pending.reason) {
      keepDraft(key + '/why', '');
    }
    remember(null);
  }

  function showMessage(value, text) {
    const row = actionRow(value);
    const msg = row && row.querySelector('.act-msg');
    if (msg) msg.textContent = text;
  }

  function clearRetryHints() {
    document.querySelectorAll('.retry-hint').forEach(hint => hint.remove());
  }

  function showPending(row, { blocked = false, detail = '' } = {}) {
    if (!row) return;
    const action = pending.action;
    const noun = action === 'next' ? 'next item request' : NOUNS[action] || action;
    const hint = document.createElement('span');
    hint.className = 'retry-hint';
    hint.textContent = resumedPending
      ? 'Still waiting for confirmation.'
      : `Your ${noun} is pending. Underwrite will retry automatically on the next live update.`;
    hint.textContent += pendingStored
      ? ` Reload to retry the saved ${noun} now.`
      : ' Keep this tab open and try the same action again.';
    if (detail) hint.textContent += ' ' + detail;
    if (blocked) hint.textContent += ' Your new action was not sent. Your draft stays here.';
    row.querySelector('.act-msg').replaceChildren(hint);
  }

  function restorePending() {
    if (!pending || pending.session_id !== sessionId) return;
    const row = actionRow(pending);
    const note = row && row.querySelector('.note');
    if (note && !note.value && !pending.draftEdited) note.value = pending.note || '';
    if (sending) showMessage(pending, 'sending');
    else showPending(row);
  }

  // Acting mid-action races the walk, so the controls close while one is running. They
  // stay open when no walk is listening: the call is appended either way, and a page
  // that goes dead the moment nobody is home is how a session looks broken when it is
  // only unattended.
  function applyState(state) {
    const incomingSessionId = typeof state.session_id === 'string' && state.session_id
      ? state.session_id : null;
    if (!incomingSessionId) {
      usable = false;
      enable(false);
      return;
    }
    if (sessionId && sessionId !== incomingSessionId) {
      remember(null);
      sessionId = null;
      usable = false;
      enable(false);
      location.reload();
      return;
    }
    sessionId = incomingSessionId;
    if (pending && pending.session_id !== sessionId) remember(null);
    const status = state.status || {};
    const phase = status.phase || 'working';
    const listening = state.listening !== false;
    const queued = state.seq !== state.handled_seq;
    observedSeq = state.seq;
    if (awaitingSeq !== null && observedSeq >= awaitingSeq) awaitingSeq = null;
    if (pending && state.head_id === pending.id) {
      confirmSubmission(pending);
    }
    // Done outranks away: a finished walk is not an unattended one, and its last
    // word stays on the page. Beat controls stay open, since Phase 4 has the
    // reviewer make any remaining calls off this page; only Next beat closes.
    done = phase === 'done';
    // `listening` is the server's own count of who is blocked on /await, so it already
    // proves a walk is parked. Gating on the agent also having posted phase:'parked'
    // let a walk that forgot the POST sit waiting for a click the page refused to send.
    usable = !queued;
    paintLive(
      'live ' + (done ? 'done' : listening ? phase : 'away'),
      queued
        ? held(state.head_kind, state.head_state)
        : done ? ('Walk complete. ' + (status.text || '')).trim()
        : listening ? 'Waiting for you. ' + (status.text || 'Choose an action.')
        : 'No walk is listening for input. ' + (status.text ? 'Last update: ' + status.text : 'Your next action will be saved.')
    );
    between = queued && NAVIGATION.has(state.head_kind) && state.head_state === 'produced';
    paintStage();
    // Nothing in the store changes when the agent says done, so the stage would stay;
    // one forced refetch lets the server render the ledger alone.
    if (phase === 'done' && lastPhase !== 'done' && lastPhase !== null) {
      rev = null;
      requestSwap(state.rev);
    }
    lastPhase = phase;
    if (!sending) enable(connected && usable && awaitingSeq === null);
  }

  const enable = on => document.querySelectorAll('.act, .note, .why, .quote-ask')
    .forEach(el => el.disabled = !on || (done && el.dataset.action === 'next'));

  function filterIndex(input) {
    const index = input.closest('details');
    const query = input.value.trim().toLowerCase();
    let matches = 0;
    for (const row of index.querySelectorAll('li')) {
      row.hidden = !row.textContent.toLowerCase().includes(query);
      if (!row.hidden) matches++;
    }
    const status = index.querySelector('[role="status"]');
    if (!query) status.textContent = '';
    else if (!matches) status.textContent = 'No matches. Try another file or finding.';
    else status.textContent = matches === 1 ? '1 match. Enter opens it.'
      : matches + ' matches. Enter opens the first.';
  }

  async function swap(targetRev) {
    const response = await fetch('./fragment');
    if (!response.ok) throw new Error(await response.text() || response.status);
    const fragment = await response.text();
    const open = openIds();
    const drafts = new Map([...document.querySelectorAll('.acts')].map(row => {
      const note = row.querySelector('.note');
      return [row.dataset.acts, note ? note.value : null];
    }));
    const reasons = new Map([...document.querySelectorAll('.acts')]
      .map(row => [row.dataset.acts, reasonOf(row)]));
    const detailsOpen = body.querySelector('.review-details')?.open;
    const index = document.getElementById('review-index');
    const listTop = index?.querySelector('ul').scrollTop;
    const trackLeft = body.querySelector('.track').scrollLeft;
    const active = document.activeElement;
    const browseFocus = index?.contains(active) || active?.matches('.b-body, #review-details-toggle') ? active.id : '';
    const focused = active && active.closest('.acts');
    const focusKey = focused ? focused.dataset.acts : null;
    const selection = active && active.matches('.note, #review-filter')
      ? [active.selectionStart, active.selectionEnd]
      : null;
    body.innerHTML = fragment;
    if (detailsOpen) body.querySelector('.review-details')?.setAttribute('open', '');
    body.querySelector('.track').scrollLeft = trackLeft;
    const filter = document.getElementById('review-filter');
    if (index && filter) {
      filter.closest('details').open = index.open;
      filter.value = index.querySelector('input').value;
      if (filter.value) filterIndex(filter);
      filter.closest('nav').querySelector('ul').scrollTop = listTop;
    }
    document.querySelectorAll('.beat').forEach(d => {
      if (open.has(d.dataset.n)) d.open = true;
      if (!known.has(d.dataset.n)) d.classList.add('is-new');
    });
    if (browseFocus) {
      document.getElementById(browseFocus)?.focus({preventScroll: true});
      if (filter?.id === browseFocus && selection) filter.setSelectionRange(...selection);
    }
    document.querySelectorAll('.acts').forEach(row => {
      const note = row.querySelector('.note');
      if (note && drafts.has(row.dataset.acts) && drafts.get(row.dataset.acts) !== null) {
        note.value = drafts.get(row.dataset.acts) || '';
      }
      if (note && row.dataset.acts === focusKey) {
        note.focus();
        if (selection) note.setSelectionRange(selection[0], selection[1]);
      }
      const chip = reasonChip(row, reasons.get(row.dataset.acts));
      if (chip) chip.setAttribute('aria-pressed', 'true');
    });
    known = beatIds();
    armed = null;
    wire();
    paintLive();
    paintStage();
    restoreDrafts();
    restorePending();
    enable(!sending && connected && usable && awaitingSeq === null);
    rev = targetRev;
  }

  function requestSwap(targetRev) {
    desiredRev = targetRev;
    if (swapPromise || rev === desiredRev) return;
    enable(false);
    swapPromise = swap(desiredRev)
      .catch(() => {})
      .finally(() => {
        swapPromise = null;
        if (connected && rev !== desiredRev) {
          clearTimeout(swapRetry);
          swapRetry = setTimeout(() => requestSwap(desiredRev), 250);
        }
      });
  }

  async function sendAction(submission) {
    const { draftRow, draftEdited, ...payload } = submission;
    if (sending || !connected || !usable || awaitingSeq !== null
        || payload.session_id !== sessionId) return false;
    remember(submission);
    clearRetryHints();
    sending = true;
    enable(false);
    if (payload.action === 'next') paintLive('live working', 'Requesting the next item…');
    showMessage(submission, 'sending');
    let rejected = false;
    let detail = '';
    try {
      const sent = await fetch('./act', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (!sent.ok) {
        detail = (await sent.text()).trim() || sent.status;
        rejected = sent.status >= 400 && sent.status < 500;
        if (rejected) remember(null);
        throw new Error(detail);
      }
      const receipt = await sent.json();
      awaitingSeq = Number.isInteger(receipt.seq) && receipt.seq > observedSeq
        ? receipt.seq : null;
      if (payload.action === 'next' && awaitingSeq !== null) {
        paintLive('live working', held('next', 'produced'));
      }
      confirmSubmission(submission);
      showMessage(submission, payload.action === 'next' ? owedNote() : '');
    } catch (err) {
      if (payload.action === 'next' && connected) paintLive('live', 'Next item request needs attention.');
      if (pending && pending.id === payload.id) showPending(actionRow(pending), { detail });
      else showMessage(submission, rejected ? 'not sent, ' + err.message : 'saved');
    } finally {
      sending = false;
      enable(connected && usable && awaitingSeq === null);
      if (retryWhenIdle) {
        retryWhenIdle = false;
        resumePending();
      }
    }
    return true;
  }

  // Next beat on an unresolved flag is legal and leaves it owed. The track and the
  // ledger both say so; this says it where the click happened.
  function owedNote() {
    const staged = document.querySelector('#stage .beat.s-flag');
    return staged ? `item ${staged.dataset.n} stays owed` : '';
  }

  function resumePending() {
    if (!pending || pending.session_id !== sessionId || resumedPending
        || !connected || !usable || awaitingSeq !== null) return;
    if (sending) {
      retryWhenIdle = true;
      return;
    }
    resumedPending = true;
    sendAction(pending);
  }

  async function act(button) {
    const row = button.closest('.acts');
    const n = row.dataset.acts;
    const note = row.querySelector('.note');
    const msg = row.querySelector('.act-msg');
    const wasArmed = armed && armed.button === button;
    disarm();
    // Ask for the decision before asking them to confirm it, or the second click is
    // the one that discovers the row was never sendable.
    if (['decide', 'question'].includes(button.dataset.action) && !(note && note.value.trim())) {
      msg.textContent = button.dataset.action === 'question'
        ? 'enter the question first' : 'enter the decision first';
      if (note) note.focus();
      return;
    }
    if (button.dataset.action === 'drop') {
      if (!reasonOf(row)) {
        msg.textContent = 'pick why first: wrong, intentional, not worth it, or pre-existing';
        const first = row.querySelector('.why');
        if (first) first.focus();
        return;
      }
      if (!(note && note.value.trim())) {
        msg.textContent = 'say why in your own words first';
        if (note) note.focus();
        return;
      }
    }
    if (ARMS.has(button.dataset.action) && !wasArmed) {
      msg.textContent = arm(button, n);
      return;
    }
    const fresh = {
      id: crypto.randomUUID(),
      draftRow: n,
      session_id: sessionId,
      n: n === 'walk' || button.dataset.action === 'next' ? null : +n,
      action: button.dataset.action,
      note: note && button.dataset.action !== 'next' ? note.value.trim() : '',
    };
    if (fresh.action === 'drop') fresh.reason = reasonOf(row);
    if (pending && !sameAction(pending, fresh)) {
      showPending(row, { blocked: true });
      return;
    }
    await sendAction(pending || fresh);
  }

  function quotedPrefix(row, value) {
    const beat = row.closest('.beat');
    if (!beat) return '';
    const line = [...beat.querySelectorAll('.quote-ask')].find(b => value.startsWith(b.dataset.quote));
    return line ? line.dataset.quote : '';
  }

  function draftLineQuestion(button) {
    disarm();
    const row = button.closest('.beat').querySelector('.acts');
    const note = row.querySelector('.note');
    const previous = quotedPrefix(row, note.value);
    const words = note.value.slice(previous.length) || 'What does this line do?';
    note.value = button.dataset.quote + words;
    editDraft(row.dataset.acts, note.value);
    row.querySelector('.act-msg').textContent = 'Edit your question, then press Enter or Ask question.';
    note.focus();
    note.setSelectionRange(button.dataset.quote.length, note.value.length);
  }

  const wire = () => {
    document.querySelectorAll('.act').forEach(b => b.onclick = () => act(b));
    document.querySelectorAll('.quote-ask').forEach(b => b.onclick = () => draftLineQuestion(b));
    document.querySelectorAll('.why').forEach(b => b.onclick = () => pick(b));
    if (!/Mac|iPhone|iPad/.test(navigator.platform)) {
      document.querySelectorAll('[data-mod]').forEach(k => k.textContent = 'Ctrl+');
    }
  };

  // Enter in the note saves it, or records a decision when the note is the decision;
  // ⌘/Ctrl+Enter fires the row's primary; outside a field, n is Next beat and f goes to
  // the first open flag. Enter never includes or implements on its own: the note field
  // is optional there, and a keystroke that reads as "save this" must not be terminal.
  document.addEventListener('input', event => {
    const target = event.target;
    if (target.id === 'review-filter') filterIndex(target);
    if (target && target.classList && target.classList.contains('note')) {
      disarm();
      editDraft(target.closest('.acts').dataset.acts, target.value);
    }
  });

  document.addEventListener('keydown', event => {
    const target = event.target;
    if (event.key === 'Escape') { disarm(); return; }
    if (target.id === 'review-filter' && event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      if (target.value.trim()) target.closest('nav').querySelector('li:not([hidden]) a')?.click();
      return;
    }
    if (target && target.classList && target.classList.contains('note')) {
      if (event.key !== 'Enter') return;
      const row = target.closest('.acts');
      if (quotedPrefix(row, target.value)) {
        const ask = row.querySelector('[data-action="question"]');
        event.preventDefault();
        if (!ask.disabled) act(ask);
        return;
      }
      const primary = row.querySelector('.act.primary');
      const modified = event.metaKey || event.ctrlKey;
      const usePrimary = primary && (modified || primary.dataset.action === 'decide');
      const button = usePrimary ? primary : row.querySelector('.act[data-action="note"]');
      if (button && !button.disabled) { event.preventDefault(); act(button); }
      return;
    }
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (target && /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName)) return;
    if (event.key === 'n') {
      const next = [...document.querySelectorAll('.act[data-action="next"]')].find(b => !b.disabled);
      if (next) { event.preventDefault(); act(next); }
    } else if (event.key === 'f') {
      const flag = document.querySelector('.beat.s-flag');
      if (!flag) return;
      flag.open = true;
      flag.scrollIntoView({ block: 'start' });
      (flag.querySelector('.act.primary') || flag.querySelector('summary')).focus();
    }
  });

  // A restarted server takes a new port, so this tab can retry forever and never reach
  // it. After a while, say where the walk will be instead.
  const LOST = 'lost the server; if the walk serves again, open the new URL it gives you';
  let lostTimer = null, lost = false;
  const stream = new EventSource('./events');
  stream.onmessage = event => {
    connected = true;
    clearTimeout(lostTimer);
    lostTimer = null;
    lost = false;
    const state = JSON.parse(event.data);
    applyState(state);
    resumePending();
    requestSwap(state.rev);
  };
  stream.onerror = () => {
    connected = false;
    disarm();
    resumedPending = false;
    // Every retry errors again, so the lost message has to survive the next repaint.
    paintLive('live down', lost ? LOST : 'reconnecting');
    enable(false);
    if (!lostTimer) {
      lostTimer = setTimeout(() => {
        lost = true;
        paintLive('live down', LOST);
      }, LOST_AFTER_MS);
    }
  };

  known = beatIds();
  wire();
  enable(false);
})();
</script>"""


def attr(value):
    """Escape for attribute position, quotes included. `md` deliberately leaves them
    alone so its `<code>` output reads right in a text node, which makes it exactly
    the wrong helper here."""
    return html.escape(str(value), quote=True)


def md(text):
    """Escape, then let backticks become <code>. No HTML passthrough."""
    out = html.escape(str(text), quote=False)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", out)


def session_mode(session):
    audience = session.get("audience")
    if isinstance(audience, dict) and audience.get("mode") in AUDIENCE_MODES:
        return audience["mode"]
    return "branch"


def execution_mode(session):
    policy = session.get("execution_policy")
    if isinstance(policy, dict) and policy.get("mode") == "no_exec":
        return policy["mode"]
    legacy_pr = session.get("legacy_pr")
    if (
        "target" not in session
        and isinstance(legacy_pr, dict)
        and isinstance(legacy_pr.get("number"), int)
        and not isinstance(legacy_pr.get("number"), bool)
        and legacy_pr["number"] > 0
    ):
        return "no_exec"
    return None


def frozen_pr_mode(session):
    target = session.get("target")
    if not isinstance(target, dict) or target.get("kind") != "github_pr":
        return None
    if target.get("state") == "open" and target.get("merged_at") is None:
        return "review"
    return "report"


def replacement_required(session):
    target = session.get("target")
    expected = frozen_pr_mode(session)
    if session_mode(session) == "report" and expected != "report":
        return True
    if expected is not None:
        return (
            "trusted_context_sha256" not in target
            or session_mode(session) != expected
        )
    return (
        target is None
        and isinstance(session.get("legacy_pr"), dict)
    )


def validate(beat, mode="branch", final=False):
    """Return a list of problems. Empty means the beat is shippable."""
    return validate_beat(beat, mode, final)


STRING_TOKEN = r'''(?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')'''
PYTHON_TOKEN = re.compile(STRING_TOKEN + r'|(?P<comment>#.*)|(?P<keyword>\b(?:async|await|class|'
                          r'def|else|for|from|if|import|raise|return|try|while|yield)\b)')
JS_TOKEN = re.compile(STRING_TOKEN + r'|(?P<comment>//.*)|(?P<keyword>\b(?:async|await|class|const|'
                      r'else|export|for|from|function|if|import|let|return|throw|try|while|yield)\b)')


def quoted_code(line, path):
    suffix = Path(path).suffix.lower()
    if suffix not in {".py", ".js", ".jsx", ".mjs", ".ts", ".tsx"}:
        return html.escape(line)
    pieces = []
    end = 0
    tokens = PYTHON_TOKEN if suffix == ".py" else JS_TOKEN
    for token in tokens.finditer(line):
        pieces.append(html.escape(line[end:token.start()]))
        pieces.append(f'<span class="tok-{token.lastgroup}">{html.escape(token.group())}</span>')
        end = token.end()
    return "".join(pieces) + html.escape(line[end:])


def diff_html(beat, sources, live, questions):
    where = str(beat.get("where") or "")
    cited = LOCATION_LINE.fullmatch(where)
    candidate = cited["path"] if cited else where
    path = resolve_path(candidate, sources) if sources else None
    locations = sources[path] if path else {}
    out = ['<div class="diff"><span class="diff-cap">Quoted from the change</span>']
    if path or where:
        out.append(f'<code class="quote-path">{html.escape(path or where)}</code>')
    if live:
        out.append('<p class="quote-help">Select a line to draft a question.</p>')
    remaining = list(questions)
    for i, line in enumerate(beat["diff"], 1):
        location = locations.get(line)
        kind = {"+": "add", "-": "del", " ": "ctx"}.get(line[:1], "file")
        if location:
            file, side, number = location
            label = f"{side.title()} {number}"
            if file != path:
                label = f"{file} · {label}"
            name = file if file.isprintable() else repr(file)
            reference = f"{name}:{number} ({side})"
        else:
            label = f"Quote {i}"
            snippet = " ".join(line.split())[:100]
            reference = f"Quote {i} ({snippet})"
        prefix = f"{reference}: "
        contents = (f'<span class="quote-gutter">{html.escape(label)}</span>'
                    f'<code>{quoted_code(line, path or candidate)}</code>')
        if live:
            out.append(f'<button type="button" class="l {kind} quote-ask" data-quote="{attr(prefix)}" '
                       f'aria-label="Ask about {attr(reference)}: {attr(line)}">{contents}</button>')
        else:
            out.append(f'<div class="l {kind}">{contents}</div>')
        replies = [q for q in remaining if q["question"].startswith(prefix)]
        if replies:
            out.append(questions_html(replies))
            remaining = [q for q in remaining if q not in replies]
    if any(not locations.get(line) for line in beat["diff"]):
        out.append('<p class="quote-help">“Quote” numbers show excerpt order. '
                   'The exact source line could not be verified.</p>')
    return "".join(out) + "</div>", remaining


def decision_text(beat, mode, replacement=False, untrusted_pr=False):
    """A flag's (question, recommendation). A session older than the field gets the
    choice its buttons offer, and no guessed recommendation."""
    decision = beat.get("decision")
    if isinstance(decision, dict):
        return (
            decision.get("question", "Decision not recorded."),
            decision.get("recommendation", "Recommended option not recorded."),
        )
    if beat.get("resolution_kind") != "decision" and (
        replacement or (mode == "branch" and untrusted_pr)
    ):
        question = "Replace this blocked session before choosing delivery, or drop this finding?"
    elif beat.get("resolution_kind") == "decision":
        question = "Choose the policy option in FIX or drop this question?"
    else:
        question = {
            "branch": "Implement the proposed fix or drop this finding?",
            "review": "Include in review or drop this finding?",
            "report": "Include in report or drop this finding?",
        }[mode]
    return question, "Recommended option not recorded."


def outcome_html(beat, mode):
    """One plain sentence on an accepted beat: what the reviewer chose and what it did.
    Accepting posts or records a finding; only branch mode changes the code."""
    if beat.get("state") != "accepted":
        return ""
    delivery = beat.get("delivery") if isinstance(beat.get("delivery"), dict) else {}
    if delivery.get("state") in ("pending", "failed"):
        return ""
    landed = bool(beat.get("landed"))
    if mode == "review":
        text = (
            "You included this finding. It was posted to the PR as a review comment; "
            "the change itself is not altered."
            if landed else
            "You included this finding. It goes out with the review you post at the "
            "end; the change itself is not altered."
        )
    elif mode == "report":
        text = "You included this finding in the report. The change itself is not altered."
    else:
        text = (
            "You chose Implement. The fix was applied and committed."
            if landed else "You chose Implement. Nothing has landed yet."
        )
    return f'<p class="outcome">{text}</p>'


def delivery_html(beat, mode, replacement=False, untrusted_pr=False):
    if beat.get("state") != "accepted":
        return ""
    delivery = beat.get("delivery")
    if (
        mode == "report"
        and not any(field in beat for field in ("landed", "branch", "delivery_kind"))
        and (
            not isinstance(delivery, dict)
            or delivery.get("state") in (None, "none")
        )
    ):
        return (
            '<div class="call delivery"><span class="lbl">'
            "Included in report</span></div>"
        )
    if not isinstance(delivery, dict):
        return ""
    state = delivery.get("state")
    blocked_delivery = (
        replacement
        or (
            untrusted_pr
            and delivery.get("kind") == "commit"
        )
    ) and state in ("pending", "failed")
    if blocked_delivery:
        warning = (
            "Do not publish or execute this delivery. Start a supervised replacement."
            if replacement
            else "Do not execute target code. Start a supervised replacement."
        )
        detail = [
            f'<span class="delivery-error">{warning}</span>'
        ]
        if delivery.get("error"):
            detail.append(
                '<span class="delivery-error">Recorded failure: '
                f'{md(delivery["error"])}</span>'
            )
        if delivery.get("owed"):
            detail.append(
                '<span class="delivery-owed">Previously recorded obligation: '
                f'{md(delivery["owed"])}</span>'
            )
        return (
            '<div class="call delivery failed">'
            '<span class="lbl">Blocked, replacement required</span>'
            f'{" ".join(detail)}</div>'
        )
    intent = delivery.get("review_intent")
    if mode == "review" and state in ("pending", "failed") and isinstance(intent, dict):
        labels = {
            "prepared": "Review prepared, awaiting submission",
            "submitting": "Review submitting, outcome not yet verified",
            "dismissed": "Review dismissed, needs supervised handling",
            "orphaned": "Posted review could not be landed, needs supervised handling",
            "retired": "Review intent retired, delivery still owed",
        }
        bound_prepared = intent.get("state") == "prepared" and intent.get("review_id") is not None
        label = (
            "Posted review found but not landed"
            if bound_prepared else labels.get(str(intent.get("state", "")))
        )
        if label:
            detail = ""
            if bound_prepared:
                detail = (
                    f'<span class="delivery-error">{md(intent.get("review_url") or "")} '
                    "Use submit-review to verify or supervised orphan-review if it cannot land. "
                    "Do not repost.</span>"
                )
            if intent.get("state") in ("dismissed", "orphaned"):
                detail = (
                    f'<span class="delivery-error">{md(intent.get("review_url", ""))} '
                    "Do not retry or repost.</span>"
                )
            if intent.get("state") == "orphaned" and intent.get("orphan_reason"):
                detail += f'<span class="delivery-error">Reason: {md(intent["orphan_reason"])}</span>'
            return (
                '<div class="call delivery pending">'
                f'<span class="lbl">{label}</span>{detail}</div>'
            )
    if state == "pending":
        label = {
            "branch": "Implementation pending",
            "review": "Included, review pending",
            "report": "Report inclusion pending",
        }[mode]
        detail = "You will preview and approve the review before it is posted." if mode == "review" else ""
        return (
            '<div class="call delivery pending">'
            f'<span class="lbl">{label}</span>{detail}</div>'
        )
    if state != "failed":
        return ""
    label = {
        "branch": "Implementation failed",
        "review": "Review publication failed",
        "report": "Report inclusion failed",
    }[mode]
    detail = []
    if delivery.get("error"):
        detail.append(f'<span class="delivery-error">{md(delivery["error"])}</span>')
    if delivery.get("owed"):
        detail.append(
            '<span class="delivery-owed">Next attempt: '
            f'{md(delivery["owed"])}</span>'
        )
    return (
        '<div class="call delivery failed">'
        f'<span class="lbl">{label}</span>{" ".join(detail)}</div>'
    )


# owner/name as GitHub spells it. A dot-led segment is one a browser resolves away.
PULL_REPO = re.compile(r"(?!\.)[A-Za-z0-9_.-]+/(?!\.)[A-Za-z0-9_.-]+")
FULL_SHA = re.compile(r"[0-9a-f]{40}")


def stored(root):
    """Whether the page is rendering a document the store validated. A legacy session
    reaches the page as raw JSON on purpose, and some of them cannot migrate into the
    store at all, so nothing in such a body has been checked by anything."""
    return (root / "session.sqlite3").exists()


def frozen_sources(root, session):
    """Read file names and quoted-line locations from the same verified snapshot."""
    target = session.get("target")
    if not isinstance(target, dict) or target.get("kind") != "github_pr":
        return {}
    if not (target.get("repo") and target.get("head_sha")):
        return {}
    # Reading the allowlist must not attempt the migration write a legacy session needs.
    if not stored(root):
        return {}
    _target, data = SessionStore(root).read_verified_target_diff()
    return quote_sources(data)


def where_html(where, paths, target):
    """`where` is agent prose, so every token is offered to the allowlist and only what
    resolves becomes a link. The href carries a path from the frozen diff, never a token,
    which is what keeps an unvalidated field out of an attribute.
    """
    head = str(target.get("head_sha", "")) if isinstance(target, dict) else ""
    repo = str(target.get("repo", "")) if isinstance(target, dict) else ""
    out = []
    for token in str(where).split(" "):
        bare = token.rstrip(",;+\u00b7")
        cited = LOCATION_LINE.match(bare)
        candidate = cited["path"] if cited else bare
        path = resolve_path(candidate, paths) if paths else None
        if path is None:
            out.append(md(token))
            continue
        href = f"https://github.com/{quote(repo)}/blob/{quote(head)}/{quote(path)}"
        if cited:
            href += f"#L{cited['line']}"
        out.append(
            f'<a href="{attr(href)}" target="_blank" rel="noreferrer noopener"'
            f' title="{attr(path + " at " + head[:7])}">{md(bare)}</a>'
            + md(token[len(bare):])
        )
    return " ".join(out)


def has_attestation(beat):
    return beat.get("proof_kind") == "attested" and isinstance(beat.get("attestation"), dict)


def attestation_html(beat):
    """What the gateway ran for this beat, from the verified receipt the store holds.

    Written by the store from the proof row, never by the walk, so the command and exit
    code here are the signed ones even when the PROOF slot paraphrases them."""
    attestation = beat.get("attestation")
    if not has_attestation(beat):
        return ""
    argv = attestation.get("argv")
    command = shlex.join(argv) if isinstance(argv, list) and all(
        isinstance(part, str) for part in argv
    ) else ""
    output = attestation.get("output") if isinstance(attestation.get("output"), dict) else {}
    streams = [
        f'<pre class="attested-out" aria-label="{name}">{html.escape(text)}</pre>'
        for name in ("stderr", "stdout")
        for text in [output.get(name)]
        if isinstance(text, str) and text.strip()
    ]
    receipt = attestation.get("receipt_sha256")
    receipt = receipt[:12] if isinstance(receipt, str) else "?"
    return (
        '<div class="attested"><span class="lbl">Ran in sandbox</span>'
        f'<p>The gateway ran this on the frozen head and exited '
        f'{md(attestation.get("exit_code"))}, as the claim predicted. '
        'No head code ran on this machine.</p>'
        f'<code class="attested-cmd">{html.escape(command, quote=False)}</code>'
        + "".join(streams)
        + f'<p class="attested-id">proof {md(attestation.get("proof"))} · '
        f'signed receipt {md(receipt)}</p></div>'
    )


def questions_html(questions):
    parts = []
    for question in questions:
        parts.append(
            '<div class="qa">'
            f'<p><strong>Your question:</strong> {md(question["question"])}</p>'
        )
        if question["state"] in ("applied", "acked"):
            parts.append(
                f'<p><strong>Answer:</strong> {md(question["answer"])}</p>'
                f'<p class="qa-evidence"><strong>Evidence and limits:</strong> '
                f'{md(question["evidence"])}</p>'
            )
        else:
            message = (
                "Question closed without an answer"
                if question["state"] == "abandoned" else "Awaiting an answer"
            )
            parts.append(f'<p class="qa-pending">{message}</p>')
        parts.append('</div>')
    return '<div class="questions" aria-label="Questions and answers">' + ''.join(parts) + '</div>'


def why_html(n):
    """Drop asks which kind of miss it was, so a later session can count noise by kind."""
    chips = "".join(
        f'<button type="button" class="why" data-reason="{key}" aria-pressed="false">'
        f"{label}</button>"
        for key, label in REASON_LABEL.items()
    )
    return (
        f'<span class="acts-why" role="group" aria-label="why drop item {attr(n)}">'
        f'<span class="why-lbl">drop as</span>{chips}</span>'
    )


def second_read_html(reading):
    """What the fresh-context read said about a flag: it stands, or it was demoted."""
    if not isinstance(reading, dict) or not isinstance(reading.get("evidence"), str):
        return ""
    label = SECOND_READ_LABEL.get(reading.get("verdict"))
    if label is None:
        return ""
    return (
        f'<div class="second-read {attr(reading["verdict"])}"><span class="lbl">{label}</span>'
        f'<span>{md(reading["evidence"])}</span></div>'
    )


def carried_html(session, mode, live):
    """What a replacement inherits: the lines it walks, and the calls that already stand."""
    predecessor = session.get("predecessor")
    if not isinstance(predecessor, dict):
        return ""
    moved = predecessor.get("moved") if isinstance(predecessor.get("moved"), dict) else {}
    lines = sum(len(v) for v in moved.values() if isinstance(v, list))
    prior = str(predecessor.get("head_sha") or "")[:7]
    earlier = int(predecessor.get("round", 2)) - 1
    files = f"{len(moved)} file" + ("" if len(moved) == 1 else "s")
    walked = (
        f"This round walks {lines} line{'' if lines == 1 else 's'} in {files} that "
        f"moved since {html.escape(prior)}. Everything else was walked "
        + ("in round 1." if earlier == 1 else f"in rounds 1 to {earlier}.")
        + " These calls are not in the counts above."
    )
    entries = [e for e in predecessor.get("carried") or () if isinstance(e, dict)]
    rows = []
    for entry in entries:
        state = entry.get("state")
        if state == "dropped":
            why = REASON_LABEL.get(entry.get("reason"))
            outcome = f"Dropped as {why}" if why else "Dropped"
        elif state == "accepted" and mode != "report" and not entry.get("landed"):
            outcome = "Accepted, never implemented" if mode == "branch" else "Accepted, never posted"
        elif state == "accepted":
            outcome = ACCEPTED_TOKEN.get(mode, "INCLUDED").capitalize()
        elif state == "flag":
            outcome = "Still open, raised again here if it holds"
        else:
            outcome = "Decided"
        if entry.get("line_changed"):
            outcome += f"; its line has changed since round {md(entry['line_changed'])}"
        claim = f" {md(entry['claim'])}." if entry.get("claim") else ""
        call = f" <q>{md(entry['call'])}</q>" if entry.get("call") else ""
        rows.append(
            f'<dt>round {md(entry.get("round", "?"))} · {md(entry.get("where", ""))}</dt>'
            f"<dd><strong>{outcome}.</strong>{claim}{call}</dd>"
        )
    count = f'<span class="sep">·</span>{len(entries)}' if entries else ""
    body = f'<p class="carried-lead">{walked}</p>'
    if rows:
        body += f"<dl>{''.join(rows)}</dl>"
    return (
        f'<details class="frame carried"{"" if live else " open"}>'
        f'<summary><span class="frame-k">Carried from earlier rounds</span>{count}</summary>'
        f"{body}</details>"
    )


def beat_html(
    beat,
    problems,
    expanded,
    live=False,
    mode="branch",
    replacement=False,
    untrusted_pr=False,
    stage=False,
    sources=None,
    target=None,
):
    suffix, token = state_token(beat.get("state"), mode, bool(beat.get("landed")))
    raw_slots = beat.get("slots")
    slots = raw_slots if isinstance(raw_slots, dict) else {}
    n = beat.get("n", "?")
    why = REASON_LABEL.get(beat.get("reason")) if beat.get("state") == "dropped" else None

    chip = '<span class="unproven">unproven</span>' if problems else ""
    rows = []
    for key in SLOTS:
        value = slots.get(key)
        if not value:
            continue
        cls = f' class="{key}"'
        rows.append(f"<dt{cls}>{key}</dt><dd{cls}>{md(value)}</dd>")
    # The quoted lines are evidence for the slots above them, and FIX is the conclusion,
    # so FIX comes after the quote rather than reading as its caption.
    fix_row = [row for row in rows if row.startswith('<dt class="fix"')]
    rows = [row for row in rows if row not in fix_row]

    body = []
    if beat.get("state") == "flag":
        question, recommendation = decision_text(beat, mode, replacement, untrusted_pr)
        body.append(
            '<div class="decision">'
            f'<p><strong>Decision:</strong> {md(question)}</p>'
            f'<p><strong>Recommended:</strong> {md(recommendation)}</p></div>'
        )
    if rows:
        body.append(f'<dl class="slots">{"".join(rows)}</dl>')
    if problems:
        prefix = f"beat {n}: "
        reasons = "".join(
            f"<li>{md(p[len(prefix):] if p.startswith(prefix) else p)}</li>"
            for p in problems
        )
        body.insert(
            0,
            '<div class="unproven-why"><span class="lbl">Unproven</span>'
            f"<ul>{reasons}</ul></div>",
        )
    attested = attestation_html(beat)
    if attested:
        body.append(attested)
    questions = beat.get("questions") or []
    remaining_questions = questions
    if beat.get("diff"):
        excerpt, remaining_questions = diff_html(beat, sources, live, questions)
        body.append(excerpt)
    if fix_row:
        body.append(f'<dl class="slots fix-row">{"".join(fix_row)}</dl>')
    reading = second_read_html(beat.get("second_read"))
    if reading:
        body.append(reading)
    if isinstance(beat.get("over_drop"), str) and beat["over_drop"].strip():
        body.append(
            '<div class="second-read over-drop"><span class="lbl">Raised over an earlier drop</span>'
            f'<span>{md(beat["over_drop"])}</span></div>'
        )
    body.append(outcome_html(beat, mode))
    if beat.get("call"):
        label = f"Dropped as {why}" if why else "Your call"
        body.append(
            f'<div class="call"><span class="lbl">{label} · item '
            f'{n}</span><q>{md(beat["call"])}</q></div>'
        )
    if remaining_questions:
        body.append(questions_html(remaining_questions))
    delivery = delivery_html(beat, mode, replacement, untrusted_pr)
    if delivery:
        body.append(delivery)
    if beat.get("landed") and mode != "report":
        branch = beat.get("branch")
        body.append(
            f'<div class="shipped"><span class="lbl">{"Posted" if mode == "review" else "Landed"}</span>'
            f'<code>{md(beat["landed"])}</code>'
            + (f"<span>on</span><code>{md(branch)}</code>" if branch else "")
            + "</div>"
        )
    if live:
        flag = beat.get("state") == "flag"
        enter, mod = "saves a note", None
        effect = ""
        if flag:
            decision_only = beat.get("resolution_kind") == "decision"
            report_accept_problems = []
            if mode == "report" and not decision_only:
                accepted = dict(beat, state="accepted")
                report_accept_problems = validate(accepted, "report", final=True)
            blocked = not decision_only and (
                replacement
                or (mode == "branch" and untrusted_pr)
                or bool(report_accept_problems)
            )
            if blocked:
                if replacement:
                    message = "PR session requires a supervised replacement"
                elif mode == "branch" and untrusted_pr:
                    message = "No-exec policy blocks implementation"
                else:
                    message = "Complete finding evidence before inclusion"
                controls = (
                    f'<span class="execution-blocked">{message}</span>'
                    '<span class="acts-decide">'
                    '<button class="act" data-action="drop">Drop</button></span>'
                    + why_html(n)
                )
                placeholder = (
                    "record a note before replacing this session"
                    if replacement or (mode == "branch" and untrusted_pr)
                    else "record a note while the finding is completed"
                )
            else:
                action = "decide" if decision_only else "accept"
                if decision_only:
                    label = "Record decision"
                    effect = "Record decision saves your answer and closes this question."
                    placeholder = "record the decision in your own words"
                    enter = "records"
                else:
                    label, effect = {
                        "review": (
                            "Include in review",
                            "Include in review queues the finding. Your words stay on this item. "
                            "The agent drafts the GitHub comment separately. You approve the full review before posting.",
                        ),
                        "report": (
                            "Include in report",
                            "Include in report adds the finding to the local report without posting it.",
                        ),
                        "branch": (
                            "Implement",
                            "Implement asks the agent to apply, verify and commit the proposed fix.",
                        ),
                    }[mode]
                    placeholder = "note, question or reason"
                    mod = "implements" if mode == "branch" else "includes"
                controls = (
                    '<span class="acts-decide">'
                    f'<button class="act primary" data-action="{action}">{label}</button>'
                    '<button class="act" data-action="drop">Drop</button></span>'
                    + why_html(n)
                )
        else:
            controls = ""
            placeholder = "write a note or question"
        advance = keys = ""
        decision_help = ""
        if flag:
            decision_help = (
                '<span class="acts-help"><strong>Final after confirmation</strong>'
                + (f"<span>{effect}</span>" if effect else "")
                + "<span>Drop dismisses this item. Pick a category and type why. Both stay in the local report.</span></span>"
            )
        note_help = (
            "Save note keeps your words on this item without deciding. Notes stay in the local report."
            if flag else "Save note keeps your words on this item in the local report."
        )
        next_help = ""
        if stage:
            advance = '<button class="act" data-action="next">Next item</button>'
            if beat.get("diff"):
                enter += " (asks the agent if your text starts with a selected line reference)"
            hints = [f"<kbd>Enter</kbd> {enter}"]
            if mod:
                hints.append(f'<kbd><span data-mod>⌘</span>Enter</kbd> {mod}')
            hints.append("<kbd>n</kbd> next item")
            keys = f'<span class="keys">{" · ".join(hints)}</span>'
            next_action = "leaves this decision open" if flag else "moves on"
            next_help = f"<span>Next item {next_action}. Your unsent draft stays on this item in this tab.</span>"
        others = (
            '<span class="acts-else">'
            '<button class="act" data-action="note">Save note</button>'
            '<button class="act" data-action="question">Ask question</button>'
            f'{advance}</span>'
        )
        # The note comes first so Tab lands on the primary right after typing.
        body.append(
            f'<div class="acts" data-acts="{attr(n)}">'
            f'<input class="note" aria-label="your words, item {attr(n)}" '
            f'aria-describedby="effects-{attr(n)}" placeholder="{placeholder}">'
            f'{controls}{others}<span class="act-msg" role="status"></span>'
            f'<span class="action-guide" id="effects-{attr(n)}">{decision_help}'
            f'<span><strong>{"Keep reviewing" if flag else "No decision needed"}</strong>'
            f'<span>{note_help}</span>'
            '<span>Ask question sends your text to the agent, who replies here before you move on.</span>'
            f'{next_help}</span></span>{keys}</div>'
        )

    return (
        f'<details class="beat s-{suffix}" id="item-{attr(n)}" data-n="{attr(n)}"'
        f'{" open" if expanded else ""}>'
        f"<summary>"
        f'<span class="b-num">{md(n)}</span>'
        f'<span class="b-claim"><span class="state">{token}</span> &nbsp;'
        f'{md(beat.get("claim", ""))}{chip}</span>'
        f'<span class="b-path">'
        f'{where_html(beat.get("where", ""), sources, target or {})}</span>'
        + (f'<span class="b-call">“{md(beat["call"])}”'
           + (f' <span class="b-why">· {why}</span>' if why else "")
           + "</span>" if beat.get("call") else "")
        + (f'<span class="b-questions">Q&amp;A · {len(questions)} question'
           f'{"s" if len(questions) != 1 else ""}</span>' if questions else "")
        + f"</summary>"
        f'<div class="b-body" id="evidence-{attr(n)}" tabindex="-1" role="group" '
        f'aria-label="Evidence for item {attr(n)}">{"".join(body)}</div>'
        f"</details>"
    )


def file_index_html(beats, live):
    rows = []
    for beat in beats:
        n = beat.get("n")
        if type(n) is not int or n < 1:
            continue
        where = str(beat.get("where") or "")
        location = LOCATION_LINE.fullmatch(where)
        path = location["path"] if location else where
        row = (
            f'<li><a id="index-item-{n}" href="#evidence-{n}">'
            f'<span class="index-number">Item {n}</span> '
            f'<span><code class="index-path">{html.escape(where)}</code> '
            f'<span class="index-claim">{md(beat.get("claim") or "")}</span></span></a></li>'
        )
        rows.append((path.casefold(), n, row))
    if not rows:
        return ""
    search = (
        '<label for="review-filter">Filter by file or finding</label>'
        '<input id="review-filter" type="search" autocomplete="off">'
        '<p role="status"></p>'
    ) if live else ""
    return (
        '<details id="review-index" class="file-index">'
        '<summary id="index-toggle">Browse by file</summary>'
        '<nav aria-label="Reviewed files and findings">' + search
        + '<ul>' + "".join(row for _, _, row in sorted(rows)) + '</ul></nav></details>'
    )


def skipped_tier_set(session):
    raw = session.get("skipped_tiers")
    if not isinstance(raw, list):
        return set()
    return {tier for tier in raw if isinstance(tier, str) and tier}


def walk_entries(session, beats):
    """One entry per planned or walked beat, by n. A beat that was walked off-plan
    still gets a mark; a planned beat not yet walked has no state."""
    skipped = skipped_tier_set(session)
    entries = {}
    for item in session.get("plan") or []:
        if isinstance(item, dict) and isinstance(item.get("n"), int):
            tier = item.get("tier", "")
            entries[item["n"]] = {
                "n": item["n"],
                "tier": tier,
                "where": item.get("where", ""),
                "what": item.get("what", ""),
                "state": None,
                "skipped": isinstance(tier, str) and tier in skipped,
            }
    for beat in beats:
        n = beat.get("n")
        if not isinstance(n, int):
            continue
        entry = entries.setdefault(
            n, {"n": n, "tier": "", "where": "", "what": "", "state": None, "skipped": False}
        )
        entry["state"] = beat.get("state")
        entry["skipped"] = False
        entry["landed"] = bool(beat.get("landed"))
        entry["tier"] = beat.get("tier") or entry["tier"]
        entry["where"] = beat.get("where") or entry["where"]
    return [entries[n] for n in sorted(entries)]


def coverage_rows(entries):
    rows = []
    for entry in entries:
        what = entry["what"] or entry["where"]
        care = (
            ' <span class="cov-care">read carefully</span>' if entry["tier"] == "risk" else ""
        )
        rows.append(
            f'<li title="{attr(what)}"><span class="cov-n">{entry["n"]}</span>'
            f'<span class="cov-what">'
            f'{md(textwrap.shorten(what, 88, placeholder="…"))}{care}</span></li>'
        )
    return "".join(rows)


def coverage_html(session, beats):
    """What the walk covered against what it planned to. A partial walk otherwise
    renders as a complete one, because every count on the page counts beats written."""
    entries = walk_entries(session, beats)
    if not entries:
        return ""
    left = [e for e in entries if e["state"] is None]
    walked = len(entries) - len(left)
    head = f"{walked} of {len(entries)} items read"
    if not left:
        return f'<p class="coverage is-done">{md(head)}.</p>'
    unread = [e for e in left if not e.get("skipped")]
    skipped = [e for e in left if e.get("skipped")]
    if unread and not skipped:
        return (
            f'<div class="coverage"><p>{md(head)}. Not read yet:</p>'
            f'<ul class="cov-left">{coverage_rows(unread)}</ul></div>'
        )
    if skipped and not unread:
        return (
            f'<div class="coverage"><p>{md(head)}. Skipped by you:</p>'
            f'<ul class="cov-left">{coverage_rows(skipped)}</ul></div>'
        )
    return (
        f'<div class="coverage"><p>{md(head)}. Not read yet:</p>'
        f'<ul class="cov-left">{coverage_rows(unread)}</ul>'
        f'<p>Skipped by you:</p>'
        f'<ul class="cov-left">{coverage_rows(skipped)}</ul></div>'
    )


def bar_html(session, beats, current, phase):
    """The sticky strip: the plan as a track, the agent's status, and Next beat."""
    entries = walk_entries(session, beats)
    total = len(entries)
    current_n = current.get("n") if current else None
    marks = []
    for entry in entries:
        state = entry["state"]
        if state is None:
            cls = "is-todo"
            word = "skipped by you" if entry.get("skipped") else "not read yet"
        else:
            suffix, token = state_token(state, session_mode(session), entry.get("landed", False))
            cls, word = f"s-{suffix}", token.lower()
        now = entry["n"] == current_n
        current_attr = ' aria-current="step"' if now else ""
        title = " · ".join(
            part for part in (
                f"item {entry['n']}", entry["where"], word
            ) if part
        )
        number = md(entry["n"])
        if state is not None:
            number = f'<a href="#evidence-{attr(entry["n"])}" aria-label="View {attr(title)}">{number}</a>'
        marks.append(
            f'<li class="tk {cls}{" is-now" if now else ""}"'
            f'{current_attr} title="{attr(title)}">'
            f"{number}</li>"
        )
    if current_n:
        position = f"item {current_n} of {total}" if total else f"item {current_n}"
    elif phase == "done":
        position = f"{len(beats)} of {total} read" if total else f"{len(beats)} read"
    else:
        position = "waiting for item 1"
    current_link = (
        f'<a class="current-link" href="#evidence-{attr(current_n)}">Current item</a>'
        if current_n else ""
    )
    return (
        '<div class="bar">'
        f'<ol class="track" aria-label="{attr(position)}">{"".join(marks)}</ol>'
        '<span id="live" class="live starting" role="status">connecting</span>'
        '<div class="acts walk" data-acts="walk">'
        f'{current_link}'
        '<button class="act" data-action="next">Next item</button>'
        '<span class="act-msg" role="status"></span></div>'
        "</div>"
    )


def stage_html(session, beats, current, card):
    """Where the walk is right now: the current beat, and a ghost of the next planned
    one that the client reveals while a Next beat is queued."""
    entries = walk_entries(session, beats)
    total = len(entries)
    current_n = current.get("n") if current else 0
    upcoming = next((e for e in entries if e["n"] == current_n + 1), None)
    if current:
        hint = f"item {current_n} of {total}" if total else f"item {current_n}"
    else:
        hint = "nothing read yet"
    ghost = ""
    if upcoming:
        line = " · ".join(
            part for part in (
                f"item {upcoming['n']} of {total}", upcoming["where"]
            ) if part
        )
        ghost = (
            f'<div class="ghost"{" hidden" if current else ""}>'
            f'<span class="ghost-n">{md(upcoming["n"])}</span>'
            f'<span class="ghost-what">{md(line)}</span>'
            '<span class="ghost-wait">waiting on the walk</span></div>'
        )
    return (
        '<section class="sec stage" id="stage">'
        f'<div class="sec-head"><h2>Now</h2><span class="hint">{md(hint)}</span></div>'
        f"{ghost}{card}</section>"
    )


def pending_review(beat):
    delivery = beat.get("delivery")
    return beat.get("state") == "accepted" and (
        not beat.get("landed")
        or isinstance(delivery, dict) and delivery.get("state") in ("pending", "failed")
    )


def assessment(session, beats, problems_by_n, validation_problems=(), walking=False):
    text = session.get("recommendation")
    if not isinstance(text, str) or not text.strip():
        text = "Recommendation not recorded. Do not infer merge readiness from the counts."
    limits = []
    plan = session.get("plan")
    if not plan:
        limits.append("The review was not planned; completeness is unknown.")
    else:
        left = sum(entry["state"] is None for entry in walk_entries(session, beats))
        if left:
            limits.append(f"{left} planned item{'s' if left != 1 else ''} not reviewed.")
    if problems_by_n or validation_problems:
        limits.append("The report has validation problems; resolve them before relying on it.")
    if session.get("review_intents") or (
        session_mode(session) == "review" and any(map(pending_review, beats))
    ):
        limits.append("A review delivery is still outstanding. Resolve the outstanding GitHub reviews.")
    owed = sum(beat.get("state") == "flag" for beat in beats)
    unverified = sum(beat.get("state") == "unverified" for beat in beats)
    posted = session_mode(session) == "review" and any(
        beat.get("state") == "accepted" and beat.get("landed") for beat in beats
    )
    if limits or (unverified and not posted):
        label = "Provisional recommendation"
    else:
        label = "Recommendation" if owed or walking else "Final recommendation"
    if unverified:
        limits.append(f"{unverified} item{'s' if unverified != 1 else ''} unverified.")
    if execution_mode(session) == "no_exec":
        attested = sum(map(has_attestation, beats))
        if attested:
            limits.append(
                f"{attested} item{'s' if attested != 1 else ''} ran in the gateway "
                "sandbox with a signed receipt; everything else is static inspection."
            )
        else:
            limits.append("Static inspection only; runtime behavior was not verified.")
    mode = session_mode(session)
    included = sum(beat.get("state") == "accepted" for beat in beats)
    if mode in ("review", "report") and included:
        limits.append(
            f"{included} finding{'s' if included != 1 else ''} included in the {mode}. "
            "Including a finding does not fix the issue it describes."
        )
    return label, text, limits, owed


def review_guidance(session, beats, invalid, walking):
    """Only an explicit finding assessment speaks to merge impact. Delivery is separate."""
    findings = [b for b in beats if b.get("state") in ("flag", "accepted")]
    blockers = [b for b in findings if b.get("blocks_merge") is True]
    unknown = [b for b in findings if type(b.get("blocks_merge")) is not bool]
    unverified = [b for b in beats if b.get("state") == "unverified"]
    incomplete = not session.get("plan") or any(e["state"] is None for e in walk_entries(session, beats))
    awaiting = [b for b in findings if b.get("state") == "flag"]
    pending = [b for b in findings if pending_review(b)]
    intents = session.get("review_intents")
    posted = any(b.get("state") == "accepted" and b.get("landed") for b in findings) or any(
        entry.get("state") == "landed" for entry in session.get("lands") or []
    )

    if invalid:
        title = "Review needs correction"
    elif blockers:
        title = f"{len(blockers)} merge blocker{'s' if len(blockers) != 1 else ''}"
    elif unknown:
        title = "Merge impact unknown"
    elif incomplete or walking:
        title = "Review in progress" if walking else "Review incomplete"
    elif intents:
        title = "Review delivery pending"
    elif not session.get("recommendation"):
        title = "Merge impact unknown"
    elif unverified and not findings:
        title = "Verification needed"
    elif not findings:
        title = "No open findings"
    else:
        title = "No merge blockers flagged"

    if invalid:
        action = "Resolve the report errors before relying on this review."
    elif replacement_required(session) and (awaiting or pending or intents):
        action = "Start a supervised replacement before posting this review."
    elif intents:
        action = "Check the outstanding GitHub review. Do not post it twice."
    elif awaiting:
        action = (
            "Decide how to answer the open questions."
            if any(b.get("resolution_kind") == "decision" for b in awaiting)
            else "Decide which findings to include in the review."
        )
    elif incomplete and session.get("plan"):
        action = "Finish reviewing the remaining items before deciding whether to merge."
    elif walking:
        action = "Continue the review. The recommendation may change."
    elif any(isinstance(b.get("delivery"), dict) and b["delivery"].get("state") == "failed" for b in pending):
        action = "Check the failed delivery before retrying the review."
    elif pending:
        action = "Preview the GitHub review and approve it before posting."
    elif blockers:
        action = "The PR author needs to fix the blocking issues. Verify the changes before merging."
    elif unknown:
        action = "Review the findings with the PR maintainer before merging."
    elif incomplete:
        action = "Confirm which changes were reviewed. No review plan was recorded."
    elif unverified:
        action = "Check the remaining evidence before deciding whether to merge."
    elif not session.get("recommendation"):
        action = "Ask for a recommendation before deciding whether to merge."
    elif posted:
        action = "The review is complete. Nothing is waiting on you. A maintainer decides whether to merge."
    else:
        action = "Choose a verdict and preview the review before posting it to GitHub."
    return title, action, blockers, unknown, unverified


def merge_summary_html(session, beats, invalid, walking, asks):
    title, action, blockers, unknown, unverified = review_guidance(session, beats, invalid, walking)
    rows = []
    for beat in blockers + unknown:
        number = beat["n"]
        impact = "Impact unknown · " if blockers and beat.get("blocks_merge") is not True else ""
        rows.append(
            f'<li>{impact}<a href="#evidence-{attr(number)}">Item {md(number)}</a> '
            f'{md(beat.get("claim") or beat.get("where") or "Review finding")}</li>'
        )
    issues = f'<ul class="merge-findings">{"".join(rows)}</ul>' if rows else ""
    if session.get("review_intents"):
        action += ' <a href="#outstanding-reviews">Check delivery</a>'
    checks = ""
    if unverified:
        links = ", ".join(
            f'<a href="#evidence-{attr(b["n"])}">Item {md(b["n"])}</a>' for b in unverified
        )
        checks = f'<p class="verify-items">Read the unverified items &middot; {links}</p>'
    tone = "needs-work" if invalid or blockers else "review-status"
    return (
        f'<div class="merge-summary {tone}"><h2>{title}</h2>{issues}'
        f'<p><strong>Next step</strong> {action}</p>{asks}{checks}</div>'
    )


NEXT_STEP = {
    "review": "Nothing reaches GitHub until you post the whole review at the end.",
    "report": "Including a finding records it in this report and posts nothing.",
    "branch": "Implement applies the stated fix and commits it.",
}


def assessment_html(
    session, beats, problems_by_n, validation_problems=(),
    replacement=False, untrusted_pr=False, walking=False, posted_links=(),
):
    label, text, limits, owed = assessment(
        session, beats, problems_by_n, validation_problems, walking,
    )
    change = session.get("reconstruction")
    mode = session_mode(session)
    asks = "".join(
        f'<li><a href="#evidence-{attr(beat.get("n", "?"))}">Item {md(beat.get("n", "?"))}</a>: '
        f'{md(decision_text(beat, mode, replacement, untrusted_pr)[0])}</li>'
        for beat in beats if beat.get("state") == "flag"
    )
    decisions = f'{owed} decision{"s" if owed != 1 else ""} owed'
    advice = f'<h2>{label}</h2><p class="recommendation">{md(text)}</p>'
    details = "".join(f'<p class="qualification">{md(limit)}</p>' for limit in limits)
    if change:
        details += f'<h3>What this change is</h3><p class="change">{md(change)}</p>'
    waiting = ""
    if asks:
        blocked = replacement or (mode == "branch" and untrusted_pr)
        step = NEXT_STEP[mode]
        if blocked:
            step = (
                "Posting is blocked for this session. You can drop a finding or leave a note."
                if mode == "review"
                else "Implementing is blocked for this session; a finding can only be dropped or noted."
            )
        waiting = f'<ul class="asks">{asks}</ul><p class="next-step">{step}</p>'

    if mode == "review":
        invalid = bool(problems_by_n or validation_problems)
        overview = merge_summary_html(session, beats, invalid, walking, waiting)
        posted = "".join(
            f'<a href="{attr(url)}" target="_blank" rel="noreferrer noopener">View posted review on GitHub</a>'
            for url in posted_links
        )
        if details or not owed:
            toggle = "Review details"
            if execution_mode(session) == "no_exec":
                toggle += " · Includes sandbox checks" if any(map(has_attestation, beats)) else " · Static inspection"
            details = (
                f'<details class="review-details"{" open" if invalid else ""}>'
                f'<summary id="review-details-toggle">{toggle}</summary>'
                f'<p class="decisions-owed">{decisions} in this review</p>{details}</details>'
            )
        else:
            details = f'<p class="decisions-owed">{decisions}</p>'
        body = overview + advice + posted + details
    else:
        if label == "Final recommendation":
            waiting = (
                '<p class="next-step">The walk is complete. Read the unverified items before deciding whether to merge.</p>'
                if any(b.get("state") == "unverified" for b in beats)
                else '<p class="next-step">The review is complete. Nothing is waiting on you.</p>'
            )
        body = advice + f'<p class="decisions-owed">{decisions}</p>' + waiting + details
    return f'<section class="assessment" aria-label="Review recommendation">{body}</section>'


def review_intents_html(session):
    intents = session.get("review_intents") or []
    if not intents:
        return ""
    rows = []
    for intent in intents:
        state = intent["state"]
        if state in ("dismissed", "orphaned"):
            guidance = "Stop for supervised handling. Do not retry or repost."
        elif state in ("failed", "retired"):
            guidance = "Review delivery is still owed. Prepare and preview a replacement for approval."
        else:
            guidance = (
                "Use submit-review to verify before any retry; do not repost while a matching "
                "review exists. "
            )
            if intent.get("review_id") is not None:
                guidance += "Use supervised orphan-review if it cannot land."
            else:
                guidance += "Use retire-review before a supervised replacement; it requires reconciliation if submitting."
        covered = ", ".join(str(item["beat_n"]) for item in intent["beats"]) or "none"
        detail = (
            f'<span class="delivery-owed">Covered beats: {md(covered)}. {guidance}</span>'
        )
        if intent.get("review_id") is not None:
            detail += f'<span>Stored review id: {md(intent["review_id"])}</span>'
        if intent.get("review_url"):
            detail += f'<span class="delivery-error">{md(intent["review_url"])}</span>'
        if intent.get("orphan_reason") or intent.get("failure"):
            reason = intent.get("orphan_reason") or intent["failure"]
            detail += f'<span class="delivery-error">Reason: {md(reason)}</span>'
        rows.append(
            '<div class="call delivery pending">'
            f'<span class="lbl">{md(intent["event"])} review: {md(state)}</span>'
            f'<span>Intent: <code>{md(intent["intent_id"])}</code></span>{detail}</div>'
        )
    return (
        '<section class="sec" id="outstanding-reviews"><div class="sec-head"><h2>Outstanding GitHub reviews</h2>'
        '<span class="hint">Delivery is unresolved, including reviews with no findings.</span>'
        f'</div>{"".join(rows)}</section>'
    )


def posted_review_links(session, beats, is_stored):
    identity = frozen_identity(session)
    if session_mode(session) != "review" or not is_stored or not identity:
        return []
    number = session.get("number") or identity.get("number")
    repo = linked_repo(identity, session.get("repo") or identity.get("repo"), number, is_stored)
    if not repo:
        return []
    prefix = f"https://github.com/{repo}/pull/{number}#pullrequestreview-"
    candidates = [beat.get("landed") for beat in beats if beat.get("state") == "accepted"]
    candidates.extend(
        entry.get("where") for entry in session.get("lands") or []
        if isinstance(entry, dict) and entry.get("state") == "landed"
    )
    links = []
    for url in candidates:
        if isinstance(url, str) and re.fullmatch(re.escape(prefix) + r"[1-9][0-9]*", url) and url not in links:
            links.append(url)
    return links


def body_html(
    session, beats, problems_by_n, live=False, phase=None, sources=None,
    validation_problems=(), is_stored=False,
):
    """Everything below the masthead. This is what /fragment re-serves on a change."""
    mode = session_mode(session)
    replacement = replacement_required(session)
    target = session.get("target")
    untrusted_pr = (
        isinstance(target, dict) and target.get("kind") == "github_pr"
    ) or isinstance(session.get("legacy_pr"), dict)
    # While a walk is listening, the stored walk position (or the newest beat for a
    # legacy session) leads the page on its own; the ledger below holds the rest. A
    # finished walk, and every final render, is the ledger alone.
    current = None
    if live and beats and phase != "done":
        numbered = [
            b for b in beats
            if not isinstance(b.get("n"), bool) and isinstance(b.get("n"), int)
        ]
        position = session.get("current_beat")
        if not isinstance(position, bool) and isinstance(position, int):
            current = next((b for b in numbered if b["n"] == position), None)
        if current is None:
            current = max(numbered, key=lambda b: b["n"], default=None)
    parts = [assessment_html(
        session, beats, problems_by_n, validation_problems, replacement, untrusted_pr,
        walking=live and phase != "done", posted_links=posted_review_links(session, beats, is_stored),
    )]
    parts.append(file_index_html(beats, live))
    if live:
        parts.append(bar_html(session, beats, current, phase))
        if phase != "done":
            card = beat_html(
                current, problems_by_n.get(current.get("n")), True,
                live=True, mode=mode, replacement=replacement,
                untrusted_pr=untrusted_pr, stage=True,
                sources=sources, target=session.get("target"),
            ) if current else ""
            parts.append(stage_html(session, beats, current, card))
    ledger = [b for b in beats if b is not current]

    parts.append(coverage_html(session, beats))
    parts.append(review_intents_html(session))

    counts = {}
    for beat in beats:
        counts[beat.get("state")] = counts.get(beat.get("state"), 0) + 1

    # One tile per section, so the first five always sum to the last.
    tiles = [
        ("is-clean", counts.get("clean", 0), "checked"),
        ("is-unver", counts.get("unverified", 0), "read, not run"),
        ("is-flag", counts.get("flag", 0), "decisions owed"),
        ("is-acc", counts.get("accepted", 0) + counts.get("decided", 0), "decided"),
        ("is-drop", counts.get("dropped", 0), "dropped"),
        ("is-mute", len(beats), "items read"),
    ]
    parts.append(
        '<div class="counts">'
        + "".join(
            f'<div class="count {cls}"><span class="n">{n}</span>'
            f'<span class="k">{k}</span></div>'
            for cls, n, k in tiles
        )
        + "</div>"
    )

    # A state outside the six matches no section, and a beat that matches no section
    # used to render nowhere while still counting in the tiles. The page exists to say
    # what is owed, so an unplaceable beat is shown, not dropped.
    placed = {state for _h, _t, states, _e in SECTIONS for state in states}
    sections = (*SECTIONS, ("Unplaced", "state is not one of the six", None, True))

    for heading, hint, states, expanded in sections:
        if states is None:
            picked = [b for b in ledger if b.get("state") not in placed]
        else:
            picked = [b for b in ledger if b.get("state") in states]
        if not picked:
            continue
        if states == ("clean",) and any(
            b.get("proof_kind") not in ("ran", "attested") for b in picked
        ):
            hint = "some were recorded before proof kinds and may rest on a read"
        if current and states and "accepted" in states:
            expanded = False
        cards = "".join(
            beat_html(
                b,
                problems_by_n.get(b.get("n")),
                expanded,
                live=live,
                mode=mode,
                replacement=replacement,
                untrusted_pr=untrusted_pr,
                sources=sources,
                target=session.get("target"),
            )
            for b in picked
        )
        parts.append(
            f'<section class="sec"><div class="sec-head"><h2>{heading}</h2>'
            f'<span class="hint">{hint}</span></div>{cards}</section>'
        )

    if session.get("lands") and mode != "report":
        tags = dict(LANDS_TAG, landed="Posted") if mode == "review" else LANDS_TAG
        rows = "".join(
            f'<div class="next-row {attr(l.get("state", "open"))}">'
            f'<span class="tag">{tags.get(l.get("state"), "Your call")}</span>'
            f'<span class="what">{md(l.get("what", ""))}</span>'
            f'<span class="where">{md(l.get("where", ""))}</span></div>'
            for l in session["lands"]
        )
        audience = session.get("audience")
        hint = audience.get("why", "") if isinstance(audience, dict) else ""
        if mode == "review":
            hint = "A posted review leaves the merge decision to a PR maintainer."
        parts.append(
            '<section class="sec"><div class="sec-head"><h2>What lands</h2>'
            f'<span class="hint">{md(hint)}</span></div>'
            f'<div class="next">{rows}</div></section>'
        )
    return "\n".join(parts)


def frame_html(session, live):
    """Pre-walk context, folded live and open on the finished page."""
    prose = [(label, session.get(key)) for key, label in FRAME_PROSE if session.get(key)]
    calls = [(label, session.get(key)) for key, label in FRAME_CALLS if session.get(key)]
    if not prose and not calls:
        return ""
    summary = '<span class="frame-k">How this review was framed</span>'
    body = "".join(
        f'<dt class="frame-q">{label}</dt><dd>You answered <q>{md(text)}</q></dd>'
        for label, text in calls
    ) + "".join(f"<dt>{label}</dt><dd>{md(text)}</dd>" for label, text in prose)
    if body:
        body = f"<dl>{body}</dl>"
    return (
        f'<details class="frame"{"" if live else " open"}>'
        f"<summary>{summary}</summary>{body}</details>"
    )


def frozen_identity(session):
    """What the store says the session is about. A frozen target, or the legacy PR marker
    for a session that predates targets: both are guarded and immutable once written,
    where the repo and number beside them in the body are free-form."""
    target = session.get("target")
    if isinstance(target, dict) and target.get("kind") == "github_pr":
        return target
    legacy = session.get("legacy_pr")
    return legacy if isinstance(legacy, dict) else None


def linked_repo(identity, repo, number, is_stored):
    """The repo the masthead's links may name: the frozen one, and only when the identity
    the page displays is that same one, so a link can never send the reviewer somewhere
    the page did not say. Nothing links off the store, where nothing was ever checked."""
    if not is_stored or identity is None:
        return None
    if identity.get("repo") != repo or not PULL_REPO.fullmatch(str(repo)):
        return None
    frozen = identity.get("number")
    if any(isinstance(n, bool) or not isinstance(n, int) for n in (frozen, number)):
        return None
    if frozen != number:
        return None
    return quote(repo)


def head_html(linked, identity):
    """The head the walk is frozen against, which the page never named before. A legacy
    PR session has none: it froze an identity and never a commit, so it says nothing
    here rather than naming the tip of a branch that has moved since."""
    head = identity.get("head_sha") if identity else None
    if linked is None or not isinstance(head, str) or not FULL_SHA.fullmatch(head):
        return None
    href = f"https://github.com/{linked}/commit/{head}"
    return (
        f'<span>Head: <a href="{attr(href)}" target="_blank" rel="noreferrer noopener">'
        f"{html.escape(head[:7])}</a></span>"
    )


def render(
    session, beats, css, problems_by_n, live=False, phase=None, sources=None,
    is_stored=False, validation_problems=(),
):
    target = session.get("target") if isinstance(session.get("target"), dict) else {}
    number = session.get("number") or target.get("number")
    repo = session.get("repo") or target.get("repo", "")
    head = session.get("head") or target.get("head_sha", "")
    label = f"#{number}" if number else head[:7]
    identity = frozen_identity(session)
    linked = linked_repo(identity, repo, number, is_stored)

    parts = [
        f'<title>{html.escape(label)} underwrite · {html.escape(repo)}</title>',
        f"<style>\n{css}\n</style>",
        '<div class="page">',
        '<header class="masthead"><div class="eyebrow">'
        f'<span>{md(repo)}</span>',
    ]
    if number:
        ref = f"pull/{md(number)}"
        if linked:
            href = f"https://github.com/{linked}/pull/{number}"
            ref = (
                f'<a href="{attr(href)}" target="_blank" rel="noreferrer noopener">'
                f"{ref}</a>"
            )
        parts.append(f'<span class="sep">/</span><span>{ref}</span>')
    parts.append('<span class="sep">·</span><span>underwrite</span>')
    if session.get("date"):
        parts.append(f'<span class="sep">·</span><span>{md(session["date"])}</span>')
    predecessor = session.get("predecessor")
    if isinstance(predecessor, dict) and predecessor.get("round"):
        parts.append(f'<span class="sep">·</span><span>round {md(predecessor["round"])}</span>')
    parts.append(
        f'</div><h1><span class="num">{html.escape(label)}</span> '
        f'{md(session.get("title", ""))}</h1>'
    )
    parts.append("</header>")
    parts.append(f'<div id="live-body" data-mode="{session_mode(session)}">')
    parts.append(body_html(
        session, beats, problems_by_n, live, phase, sources,
        validation_problems=validation_problems, is_stored=is_stored,
    ))
    parts.append("</div>")

    frame = frame_html(session, live)
    if frame:
        parts.append(frame)
    carried = carried_html(session, session_mode(session), live)
    if carried:
        parts.append(carried)
    facts_values = list(session.get("facts") or [])
    if session_mode(session) == "report":
        facts_values.append("Outcome: report only")
    policy = session.get("execution_policy")
    execution = execution_mode(session)
    if isinstance(policy, dict):
        policy_mode = {
            "no_exec": "No-exec",
        }.get(policy.get("mode"), str(policy.get("mode", "unknown")))
        facts_values.append(f"Execution: {policy_mode}")
        if policy.get("trust"):
            facts_values.append(f"Trust: {policy['trust']} PR head")
    elif execution == "no_exec":
        facts_values.append("Execution: No-exec, legacy PR")
        facts_values.append("Trust: untrusted PR head")
    facts = [f"<span>{md(f)}</span>" for f in facts_values]
    frozen_head = head_html(linked, identity)
    if frozen_head:
        facts.insert(0, frozen_head)
    if facts:
        parts.append(f'<div class="facts">{"".join(facts)}</div>')
    if session.get("footer"):
        parts.append(f"<footer>{md(session['footer'])}</footer>")
    parts.append("</div>")
    if live:
        parts.append(LIVE_JS)
    return "\n".join(parts)


def load(root, css_path, final=False):
    """Read a session off disk. Returns (session, beats, problems_by_n, problems)."""
    legacy = not (root / "session.sqlite3").exists()
    if legacy:
        session = json.loads((root / "session.json").read_text(encoding="utf-8"))
        decisions = root / "decisions.jsonl"
        has_questions = False
        if decisions.exists():
            for line in decisions.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("action") == "question":
                    has_questions = True
                    break
        if session_mode(session) == "report":
            session, beats = SessionStore(root).presentation_snapshot()
            legacy = False
        elif has_questions:
            session, beats = SessionStore.legacy_presentation_snapshot(root)
        else:
            # The store canonicalizes these keys on the way in. A legacy session
            # never went through it, and an unread slot renders as an empty beat.
            beats = []
            for stored_beat in read_legacy_beats(root):
                if isinstance(stored_beat, dict):
                    stored_beat.pop("questions", None)
                if isinstance(stored_beat, dict) and isinstance(
                    stored_beat.get("slots"), dict
                ):
                    stored_beat["slots"] = canonical_slots(stored_beat["slots"])
                beats.append(stored_beat)
    else:
        session, beats = SessionStore(root).presentation_snapshot()
    css = css_path.read_text(encoding="utf-8")

    problems_by_n, problems = {}, []
    audience = session.get("audience")
    if audience is None:
        mode = "branch"
    elif not isinstance(audience, dict):
        problems.append("session audience must be an object")
        session["audience"] = {}
        mode = "branch"
    else:
        if audience.get("mode") not in AUDIENCE_MODES:
            problems.append("session audience mode must be branch, review, or report")
        mode = session_mode(session)
    policy = session.get("execution_policy")
    target = session.get("target")
    expected_mode = frozen_pr_mode(session)
    if mode == "report" and expected_mode != "report":
        problems.append("report audience requires a frozen non-open PR target")
    if isinstance(target, dict) and target.get("kind") == "github_pr":
        if policy is None:
            problems.append("PR session has no execution policy")
        elif not isinstance(policy, dict):
            problems.append("session execution_policy must be an object")
        else:
            if policy.get("trust") != "untrusted":
                problems.append("session execution_policy trust must be untrusted")
            if policy.get("mode") != "no_exec":
                problems.append("session execution_policy mode must be no_exec")
        if mode != expected_mode:
            problems.append(
                f"session audience mode {mode} does not match frozen PR lifecycle "
                f"mode {expected_mode}"
            )
    if legacy:
        expected_delivery = {
            "branch": "commit",
            "review": "review",
            "report": None,
        }[mode]
        for beat in beats:
            if (
                expected_delivery is not None
                and beat.get("state") == "accepted"
                and beat.get("landed")
            ):
                beat.setdefault("delivery_kind", expected_delivery)
    if final:
        for intent in session.get("review_intents") or []:
            problems.append(
                f"review intent {intent['intent_id']} is {intent['state']}; "
                "review delivery is unresolved"
            )
    for beat in beats:
        found = validate(beat, mode, final)
        if found:
            problems_by_n[beat.get("n")] = found
            problems += found
    cursor = session.get("cursor")
    if cursor is not None and cursor != len(beats):
        problems.append(f"session cursor is {cursor} but {len(beats)} beat files exist")
    return session, beats, css, problems_by_n, problems


def default_css():
    return HERE.parent / "assets" / "report.css"


class Usage(argparse.ArgumentParser):
    """argparse exits 2 on a usage error, and 2 already means "rendered, but a beat
    is unproven" to Phase 4. A typo'd flag read as a beat to go and fix, with no page
    on disk to fix it against."""

    def error(self, message):
        sys.exit(f"render-report: {message}")


def main():
    ap = Usage(description="Render an underwrite session to HTML.")
    ap.add_argument("session_dir", help="directory holding session.json and beats/")
    ap.add_argument("--out", help="output file (default <session-dir>/report.html)")
    ap.add_argument("--css", help="override assets/report.css")
    ap.add_argument(
        "--standalone",
        action="store_true",
        help="wrap in a document shell for opening as a local file",
    )
    ap.add_argument(
        "--live",
        action="store_true",
        help="include the polling and decision controls (serve.py uses this)",
    )
    ap.add_argument(
        "--final",
        action="store_true",
        help="require every accepted beat and outstanding review intent to have its audience outcome",
    )
    args = ap.parse_args()

    root = Path(args.session_dir).expanduser()
    css_path = Path(args.css).expanduser() if args.css else default_css()
    try:
        session, beats, css, problems_by_n, all_problems = load(
            root, css_path, args.final
        )
        sources = frozen_sources(root, session)
    except (OSError, sqlite3.Error, StoreError, json.JSONDecodeError) as err:
        sys.exit(f"render-report: {err}")

    out = Path(args.out).expanduser() if args.out else root / "report.html"
    page = render(
        session, beats, css, problems_by_n, args.live,
        sources=sources, is_stored=stored(root), validation_problems=all_problems,
    )
    out.write_text(SHELL + page if args.standalone else page, encoding="utf-8")

    label, recommendation, limits, owed = assessment(
        session, beats, problems_by_n, all_problems, walking=args.live,
    )
    print(f"{label}: {recommendation}", file=sys.stderr)
    if session_mode(session) == "review":
        title, action, blockers, unknown, _ = review_guidance(session, beats, bool(all_problems), args.live)
        print(title, file=sys.stderr)
        for beat in blockers + unknown:
            impact = "Blocks merge" if beat.get("blocks_merge") is True else "Impact unknown"
            print(f"{impact} · Item {beat['n']} · {beat.get('claim', '')}", file=sys.stderr)
        print(f"Next step: {action}", file=sys.stderr)
    print(f"{owed} decision{'s' if owed != 1 else ''} owed", file=sys.stderr)
    for limit in limits:
        print(limit, file=sys.stderr)
    for beat in beats:
        for question in beat.get("questions") or []:
            print(f'Question (item {beat["n"]}): {question["question"]}', file=sys.stderr)
            if question["state"] in ("applied", "acked"):
                print(f'Answer: {question["answer"]}', file=sys.stderr)
                print(f'Evidence and limits: {question["evidence"]}', file=sys.stderr)
            elif question["state"] == "abandoned":
                print("Question closed without an answer", file=sys.stderr)
            else:
                print("Awaiting an answer", file=sys.stderr)

    if all_problems:
        print("render-report: rendered with problems", file=sys.stderr)
        for problem in all_problems:
            print(f"  {problem}", file=sys.stderr)
        print(f"  wrote {out}", file=sys.stderr)
        sys.exit(2)
    print(f"rendered {len(beats)} beats to {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
