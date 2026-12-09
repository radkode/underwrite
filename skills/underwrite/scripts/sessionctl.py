#!/usr/bin/env python3
"""Operate an underwrite session through its transactional store."""

import argparse
import base64
import binascii
import json
import os
import sqlite3
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from session_store import DROP_REASONS, FLAG_STATES, NAVIGATION, SessionStore, StoreError  # noqa: E402
from diff_lines import LOCATION_LINE, resolve_path  # noqa: E402
from pr_snapshot import (  # noqa: E402
    ReviewPrePostCheckFailed,
    ReviewSubmissionUncertain,
    ReviewTargetMovedBeforePost,
    TargetMoved,
    capture,
    check,
    check_commit,
    check_controller,
    check_worktree,
    context_log,
    gh_runner,
    moved_lines,
    orphan_review,
    read_blob,
    review_identity,
    review_receipt,
    retire_review,
    submit_review,
)


class Usage(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"sessionctl: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def read_json(source):
    if source == "-":
        return json.load(sys.stdin)
    with open(source, encoding="utf-8") as handle:
        return json.load(handle)


def object_input(source, name):
    value = read_json(source)
    if not isinstance(value, dict):
        raise StoreError(f"{name} must be a JSON object")
    return value


def application_input(source, reconciliation=False):
    value = object_input(source, "application envelope")
    if "result" not in value:
        raise StoreError("application envelope requires result")
    beats = value.get("beats", [])
    if not isinstance(beats, list):
        raise StoreError("application envelope beats must be an array")
    evidence = value.get("evidence", "")
    if reconciliation and (not isinstance(evidence, str) or not evidence.strip()):
        raise StoreError("reconciliation envelope requires evidence")
    return value["result"], value.get("session"), beats, evidence


def path_token(path):
    return base64.urlsafe_b64encode(path.encode("utf-8")).decode("ascii").rstrip("=")


def path_from_token(token):
    if not isinstance(token, str) or not token or any(
        character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for character in token
    ):
        raise StoreError("blob path token must be unpadded URL-safe base64")
    try:
        path = base64.b64decode(
            token + "=" * (-len(token) % 4), altchars=b"-_", validate=True
        ).decode("utf-8")
    except (UnicodeError, binascii.Error) as error:
        raise StoreError("blob path token must encode UTF-8 text") from error
    if path_token(path) != token:
        raise StoreError("blob path token is not canonical")
    return path


LEDGER_COUNTS = (
    "beats", "flags", "open", "accepted", "decided", "dropped", "unverified",
    "confirmed", "disputed", "unread_flags", "questions",
)


def noise_counts(beats):
    counts = dict.fromkeys(LEDGER_COUNTS, 0)
    counts["dropped_by_reason"] = dict.fromkeys((*DROP_REASONS, "unstated"), 0)
    for beat in beats:
        state = beat.get("state")
        counts["beats"] += 1
        counts["questions"] += len(beat.get("questions") or ())
        if state in FLAG_STATES:
            counts["flags"] += 1
        if state == "flag":
            counts["open"] += 1
        elif state in ("accepted", "decided", "unverified"):
            counts[state] += 1
        elif state == "dropped":
            counts["dropped"] += 1
            reason = beat.get("reason")
            counts["dropped_by_reason"][reason if reason in DROP_REASONS else "unstated"] += 1
        verdict = (beat.get("second_read") or {}).get("verdict")
        if verdict in ("confirmed", "disputed"):
            counts[verdict] += 1
        elif verdict == "unread":
            counts["unread_flags"] += 1
    return counts


def add_counts(total, counts):
    for key in LEDGER_COUNTS:
        total[key] += counts[key]
    for reason, value in counts["dropped_by_reason"].items():
        total["dropped_by_reason"][reason] += value


def share(counts):
    beats = counts["beats"]
    counts["unverified_share"] = round(counts["unverified"] / beats, 3) if beats else None
    settled = counts["accepted"] + counts["decided"] + counts["dropped"]
    counts["dropped_share"] = round(counts["dropped"] / settled, 3) if settled else None
    return counts


def ledger(reviews):
    """Count what every stored session raised and how the reviewer answered it. A round that
    a replacement superseded is marked, and its counts stay its own: a replacement carries
    earlier findings as notes, not as beats, so nothing is counted twice."""
    reviews = Path(reviews).expanduser()
    if not reviews.is_dir():
        raise StoreError(f"no reviews directory at {reviews}")
    read = []
    for root in sorted(path for path in reviews.iterdir() if path.is_dir()):
        if not ((root / "session.sqlite3").exists() or (root / "session.json").exists()):
            continue
        entry = {"session": root.name}
        try:
            session, beats = SessionStore.detached_presentation_snapshot(root)
        except (OSError, sqlite3.Error, json.JSONDecodeError, StoreError) as error:
            entry["error"] = str(error)
            read.append((entry, None, None))
            continue
        entry["repo"] = (session.get("target") or {}).get("repo") or session.get("repo")
        read.append((entry, session, noise_counts(beats)))
    replaced = {}
    for entry, session, _counts in read:
        predecessor = (session or {}).get("predecessor")
        if isinstance(predecessor, dict) and isinstance(predecessor.get("session"), str):
            replaced.setdefault(predecessor["session"], []).append(entry["session"])
    sessions = []
    overall = noise_counts(())
    for entry, _session, counts in read:
        if counts is not None:
            if entry["session"] in replaced:
                entry["superseded_by"] = sorted(replaced[entry["session"]])
            add_counts(overall, counts)
            entry.update(share(counts))
        sessions.append(entry)
    return {"sessions": sessions, "overall": share(overall)}


def born(root):
    """When a session's store came to exist, where the filesystem records it. The store keeps
    no creation time, and a modification time moves with every write, so it never stands in."""
    for name in ("session.sqlite3", "session.json"):
        path = root / name
        if path.exists():
            return getattr(path.stat(), "st_birthtime", None)
    return None


def history(root):
    """What earlier sessions on this repository learned: their facts and recommendation, and
    the findings they left on the paths this session touches."""
    root = Path(root).expanduser()
    store = SessionStore(root)
    session, _beats = store.snapshot()
    target = session.get("target") or {}
    repo = target.get("repo") or session.get("repo")
    paths = sorted(store.changed_paths()) if target else None
    found, unreadable = [], []
    now = born(root)
    for sibling in sorted(path for path in root.parent.iterdir() if path.is_dir()):
        if sibling.resolve() == root.resolve() or not (
            (sibling / "session.sqlite3").exists() or (sibling / "session.json").exists()
        ):
            continue
        started = born(sibling)
        if started is not None and now is not None and started >= now:
            continue
        order = "earlier" if started is not None and now is not None else "unknown"
        try:
            prior, beats = SessionStore.detached_presentation_snapshot(sibling)
        except (OSError, sqlite3.Error, json.JSONDecodeError, StoreError) as error:
            unreadable.append({"session": sibling.name, "error": str(error)})
            continue
        prior_target = prior.get("target") or {}
        if (prior_target.get("repo") or prior.get("repo")) != repo:
            continue
        findings = []
        for beat in beats:
            if beat.get("state") not in FLAG_STATES:
                continue
            cited = LOCATION_LINE.match(str(beat.get("where") or "").strip())
            if paths is not None and not (cited and resolve_path(cited["path"], paths)):
                continue
            findings.append({
                key: beat[key]
                for key in ("n", "where", "claim", "state", "reason", "call")
                if beat.get(key) is not None
            })
        found.append({
            "session": sibling.name,
            "number": prior_target.get("number"),
            "head_sha": prior_target.get("head_sha"),
            "round": (prior.get("predecessor") or {}).get("round", 1),
            "order": order,
            "recommendation": prior.get("recommendation"),
            "facts": list(prior.get("facts") or ()),
            "findings": findings,
        })
    return {"repo": repo, "sessions": found, "unreadable": unreadable}


def parser():
    ap = Usage(prog="sessionctl.py")
    commands = ap.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init")
    init.add_argument("session")
    init.add_argument("--handled-seq", type=int)

    snapshot_pr = commands.add_parser("snapshot-pr")
    snapshot_pr.add_argument("session")
    snapshot_pr.add_argument("repo")
    snapshot_pr.add_argument("pr", type=int)
    snapshot_pr.add_argument("--controller-root", required=True)

    check_controller_command = commands.add_parser("check-controller")
    check_controller_command.add_argument("session")
    check_controller_command.add_argument("controller_root")

    freeze_execution = commands.add_parser("freeze-execution")
    freeze_execution.add_argument("session")
    freeze_execution.add_argument(
        "--mode", choices=("no-exec",), required=True
    )

    check_execution = commands.add_parser("check-execution")
    check_execution.add_argument("session")

    trusted_context = commands.add_parser("trusted-context")
    trusted_context.add_argument("session")

    diff = commands.add_parser("diff")
    diff.add_argument("session")
    diff.add_argument("--max-bytes", type=int, default=1_000_000)

    context = commands.add_parser("context-log")
    context.add_argument("session")
    context.add_argument("--limit", type=int, default=20)

    blob = commands.add_parser("read-blob")
    blob.add_argument("session")
    blob.add_argument("side", choices=("base", "head"))
    blob.add_argument("path_token")
    blob.add_argument("--max-bytes", type=int, default=1_000_000)

    check_pr = commands.add_parser("check-pr")
    check_pr.add_argument("session")
    check_pr.add_argument("--require-open", action="store_true")

    check_tree = commands.add_parser("check-worktree")
    check_tree.add_argument("session")
    check_tree.add_argument("repo_root")

    pin_branch = commands.add_parser("pin-branch")
    pin_branch.add_argument("session")
    pin_branch.add_argument("branch")

    marker = commands.add_parser("review-marker")
    marker.add_argument("session")

    prepare = commands.add_parser("prepare-review")
    prepare.add_argument("session")
    prepare.add_argument(
        "--event", choices=("COMMENT", "REQUEST_CHANGES", "APPROVE"), required=True
    )
    prepare.add_argument("--body-file", required=True)
    prepare.add_argument("--comments-file", required=True)
    prepare.add_argument("--replace", action="store_true")

    submit = commands.add_parser("submit-review")
    submit.add_argument("session")
    submit.add_argument("--intent", required=True)
    submit.add_argument("--retry", action="store_true")

    retire = commands.add_parser("retire-review")
    retire.add_argument("session")
    retire.add_argument("--intent", required=True)
    retire.add_argument("--reconcile-delay", type=float, default=30)

    orphan = commands.add_parser("orphan-review")
    orphan.add_argument("session")
    orphan.add_argument("--intent", required=True)
    orphan.add_argument("--reason", required=True)

    receipt = commands.add_parser("review-receipt")
    receipt.add_argument("session")
    receipt.add_argument("source")
    receipt.add_argument("--actor", required=True)

    for name in ("put-session", "patch-session", "put-beat"):
        command = commands.add_parser(name)
        command.add_argument("session")
        command.add_argument("source", nargs="?", default="-")

    get_session = commands.add_parser("get-session")
    get_session.add_argument("session")

    get_beat = commands.add_parser("get-beat")
    get_beat.add_argument("session")
    get_beat.add_argument("beat", type=int)

    apply = commands.add_parser("apply")
    apply.add_argument("session")
    apply.add_argument("seq", type=int)
    apply.add_argument("source", nargs="?", default="-")

    ack = commands.add_parser("ack")
    ack.add_argument("session")
    ack.add_argument("seq", type=int)

    land = commands.add_parser("land")
    land.add_argument("session")
    land.add_argument("seq", type=int)
    land.add_argument("beat", type=int)
    land.add_argument("artifact")
    land.add_argument("--kind", choices=("commit", "review"), required=True)
    land.add_argument("--branch")
    land.add_argument("--entry")
    land.add_argument("--repo-root")

    fail = commands.add_parser("fail")
    fail.add_argument("session")
    fail.add_argument("seq", type=int)
    fail.add_argument("error")
    fail.add_argument("owed")

    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("session")

    reconcile_action = commands.add_parser("reconcile-action")
    reconcile_action.add_argument("session")
    reconcile_action.add_argument("seq", type=int)
    reconcile_action.add_argument("source", nargs="?", default="-")

    abandon = commands.add_parser("abandon-head")
    abandon.add_argument("session")
    abandon.add_argument("seq", type=int)
    abandon.add_argument("--actor", required=True)
    abandon.add_argument("--reason", required=True)

    export = commands.add_parser("export")
    export.add_argument("session")

    stats = commands.add_parser("stats")
    stats.add_argument("reviews")

    link = commands.add_parser("link-predecessor")
    link.add_argument("session")
    link.add_argument("predecessor")

    prior = commands.add_parser("history")
    prior.add_argument("session")
    return ap


def confine(args):
    """Under the eval runner every session path has to resolve inside its scratch root."""
    root = os.environ.get("UNDERWRITE_CONFINE")
    if not root:
        return
    boundary = Path(root).resolve()
    for name in ("session", "predecessor", "reviews", "body_file", "comments_file", "source", "entry"):
        value = getattr(args, name, None)
        if value is None or (
            value == "-"
            and (name in ("entry", "comments_file") or (name == "source" and args.command != "review-receipt"))
        ):
            continue
        target = Path(value).expanduser().resolve()
        if target != boundary and boundary not in target.parents:
            raise StoreError(f"{name} {value} is outside UNDERWRITE_CONFINE {boundary}")


def run(args, *, runner=gh_runner):
    confine(args)
    if args.command == "init":
        store = SessionStore(
            args.session, handled_override=args.handled_seq, create=True
        )
        store.export_json()
        return store.reconcile()

    if args.command == "snapshot-pr":
        store = SessionStore(args.session)
        result = capture(store, args.repo, args.pr, args.controller_root)
    elif args.command == "check-controller":
        return check_controller(SessionStore(args.session), args.controller_root)
    elif args.command == "freeze-execution":
        store = SessionStore(args.session)
        result = store.freeze_execution(args.mode.replace("-", "_"))
    elif args.command == "check-execution":
        return SessionStore(args.session).check_execution()
    elif args.command == "trusted-context":
        return SessionStore(args.session).read_trusted_context()
    elif args.command == "diff":
        return SessionStore(args.session).read_diff(args.max_bytes)
    elif args.command == "context-log":
        result = context_log(SessionStore(args.session), args.limit)
        result["path_tokens"] = [
            {"path": path, "token": path_token(path)} for path in result["paths"]
        ]
        return result
    elif args.command == "read-blob":
        return read_blob(
            SessionStore(args.session),
            args.side,
            path_from_token(args.path_token),
            args.max_bytes,
        )
    elif args.command == "check-pr":
        store = SessionStore(args.session)
        return check(store, require_open=args.require_open)
    elif args.command == "check-worktree":
        store = SessionStore(args.session)
        return check_worktree(store, args.repo_root)
    elif args.command == "pin-branch":
        store = SessionStore(args.session)
        result = store.pin_branch(args.branch)
    elif args.command == "review-marker":
        store = SessionStore(args.session)
        return review_identity(store)
    elif args.command == "prepare-review":
        body = Path(args.body_file).read_text(encoding="utf-8")
        comments = object_input(args.comments_file, "review comments")
        store = SessionStore(args.session)
        result = store.prepare_review(
            args.event, body, comments, replace=args.replace
        )
    elif args.command in ("submit-review", "retire-review", "orphan-review"):
        store = SessionStore(args.session)
        try:
            if args.command == "retire-review":
                result = retire_review(
                    store, args.intent, runner=runner, reconcile_delay=args.reconcile_delay
                )
            elif args.command == "orphan-review":
                result = orphan_review(store, args.intent, args.reason, runner=runner)
            else:
                result = submit_review(
                    store, args.intent, retry=args.retry, runner=runner
                )
        except BaseException:
            store.export_json()
            raise
    elif args.command == "review-receipt":
        store = SessionStore(args.session)
        return review_receipt(store, args.source, args.actor)
    elif args.command == "put-session":
        document = object_input(args.source, "session")
        store = SessionStore(args.session)
        result = store.put_session(document)
    elif args.command == "patch-session":
        document = object_input(args.source, "session patch")
        store = SessionStore(args.session)
        result = store.patch_session(document)
    elif args.command == "put-beat":
        document = object_input(args.source, "beat")
        store = SessionStore(args.session)
        result = store.put_beat(document)
    elif args.command == "get-session":
        return SessionStore(args.session).snapshot()[0]
    elif args.command == "get-beat":
        beats = SessionStore(args.session).snapshot()[1]
        try:
            return next(beat for beat in beats if beat["n"] == args.beat)
        except StopIteration as error:
            raise StoreError(f"no beat {args.beat}") from error
    elif args.command == "apply":
        application, session, beats, _evidence = application_input(args.source)
        store = SessionStore(args.session)
        try:
            result = store.apply(args.seq, application, session=session, beats=beats)
        except StoreError as error:
            head = store.head()
            if (
                head and head["seq"] == args.seq
                and head["state"] == "produced" and head["action"] in NAVIGATION
            ):
                raise StoreError(
                    f"{error}\nThe {head['action']} action {args.seq} is still queued. "
                    f"Correct the input and retry apply for sequence {args.seq}. "
                    "Run ack only after apply succeeds. No new click is needed."
                ) from error
            raise
    elif args.command == "ack":
        store = SessionStore(args.session)
        result = store.ack(args.seq)
    elif args.command == "land":
        entry = object_input(args.entry, "land entry") if args.entry else None
        store = SessionStore(args.session)
        if args.kind == "commit" and "target" in store.snapshot()[0]:
            if not args.repo_root:
                raise StoreError("PR commit delivery requires --repo-root")
            check_commit(
                store,
                args.repo_root,
                args.seq,
                args.beat,
                args.artifact,
                args.branch,
            )
        result = store.land(
            args.seq,
            args.beat,
            args.artifact,
            args.kind,
            branch=args.branch,
            land_entry=entry,
        )
    elif args.command == "fail":
        store = SessionStore(args.session)
        result = store.fail(args.seq, args.error, args.owed)
    elif args.command == "reconcile":
        return SessionStore(args.session).reconcile()
    elif args.command == "reconcile-action":
        application, session, beats, evidence = application_input(
            args.source, reconciliation=True
        )
        store = SessionStore(args.session)
        result = store.reconcile_action(
            args.seq,
            application,
            session=session,
            beats=beats,
            evidence=evidence,
        )
    elif args.command == "abandon-head":
        store = SessionStore(args.session)
        result = store.abandon_head(args.seq, args.actor, args.reason)
    elif args.command == "export":
        return SessionStore(args.session).export_json()
    elif args.command == "stats":
        return ledger(args.reviews)
    elif args.command == "history":
        return history(args.session)
    elif args.command == "link-predecessor":
        store = SessionStore(args.session)
        predecessor = SessionStore(args.predecessor)
        result = store.link_predecessor(predecessor, moved_lines(store, predecessor))
    else:
        raise StoreError(f"unknown command {args.command!r}")

    store.export_json()
    return result


def main(argv=None, *, runner=gh_runner):
    try:
        args = parser().parse_args(argv)
        result = run(args, runner=runner)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except ReviewSubmissionUncertain as error:
        print(f"sessionctl: {error}", file=sys.stderr)
        return 3
    except ReviewTargetMovedBeforePost as error:
        print(f"sessionctl: {error}", file=sys.stderr)
        return 4
    except ReviewPrePostCheckFailed as error:
        print(f"sessionctl: {error}", file=sys.stderr)
        return 5
    except TargetMoved as error:
        print(f"sessionctl: {error}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, json.JSONDecodeError, StoreError) as error:
        print(f"sessionctl: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
