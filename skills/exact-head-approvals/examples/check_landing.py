#!/usr/bin/env python3
"""Reference landing check: every record must name the exact commit that lands.

Standard library only (Python 3.9+). Run it as the last step before a merge to a protected branch:

  check_landing.py --head "$(git rev-parse HEAD)" --owner session-b --scope "invoice export fix" \
      --approval landing/approval.json --review landing/review.json \
      --tests landing/tests.json --lock landing/merge.lock.json

Record shapes (JSON; a time without an offset is read as UTC):
  approval  {"commit": "<40 hex>", "approved_by": "...", "approved_at": "<ISO time>",
             "scope": "..."}
  review    {"commit": "<40 hex>", "verdict": "SHIP", "must_fix": 0}
  tests     {"commit": "<40 hex>", "status": "green"}
  lock      {"commit": "<40 hex>", "owner": "...", "expires_at": "<ISO time>"}

Exit codes: 0 clear to land, 1 refused (reasons printed), 2 usage error.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

FULL_SHA = re.compile(r"[0-9a-f]{40}")
MAX_APPROVAL_AGE = dt.timedelta(hours=24)
RECORDS = ("approval", "review", "tests", "lock")

Record = Mapping[str, object]


def check(  # noqa: PLR0913 - four records, and the four facts they are held against
    head: str,
    owner: str,
    *,
    approval: Record,
    review: Record,
    tests: Record,
    lock: Record,
    expected_scope: str,
    now: dt.datetime | None = None,
) -> list[str]:
    """Return every reason the landing must not go ahead. An empty list means clear to land."""
    if not FULL_SHA.fullmatch(head):
        return [f"head must be a full 40-character commit id, got {head!r}"]
    now = now or dt.datetime.now(dt.timezone.utc)
    records = {"approval": approval, "review": review, "test run": tests, "lock": lock}
    return [
        *check_commits(records, head),
        *check_approval(approval, expected_scope, now),
        *check_results(review, tests),
        *check_lock(lock, owner, now),
    ]


def check_commits(records: Mapping[str, Record], head: str) -> Iterator[str]:
    """Check that every record names the head commit in full."""
    for label, record in records.items():
        commit = _text(record, "commit")
        if not FULL_SHA.fullmatch(commit):
            yield (
                f"{label} does not name a full commit id (short ids and branch names do not count)"
            )
        elif commit != head:
            yield (
                f"{label} names {commit[:10]} but the head is {head[:10]}: "
                f"the head moved, so it needs a new {label}"
            )


def check_approval(approval: Record, expected_scope: str, now: dt.datetime) -> Iterator[str]:
    """Check who approved what, and when."""
    scope, approved_at = _text(approval, "scope"), _time(approval, "approved_at")
    if not _text(approval, "approved_by").strip():
        yield "approval has no approver"
    if not expected_scope.strip():
        yield "expected scope must not be empty"
    elif not scope.strip():
        yield "approval has no scope"
    elif scope.strip() != expected_scope.strip():
        yield f"approval scope is {scope!r}, not {expected_scope!r}"
    if approved_at is None:
        yield "approval has no readable approved_at time"
    elif approved_at > now:
        yield "approval is dated in the future"
    elif now - approved_at > MAX_APPROVAL_AGE:
        yield "approval is older than 24 hours: ask again"


def check_results(review: Record, tests: Record) -> Iterator[str]:
    """Check that the review passed the change and the tests are green."""
    if review.get("verdict") != "SHIP":
        yield f"review verdict is {review.get('verdict')!r}, not 'SHIP'"
    must_fix = review.get("must_fix")
    if type(must_fix) is not int or must_fix != 0:  # False == 0, but it is no count
        yield "review still lists must-fix items"
    if tests.get("status") != "green":
        yield f"tests are {tests.get('status')!r} on this commit, not 'green'"


def check_lock(lock: Record, owner: str, now: dt.datetime) -> Iterator[str]:
    """Check that this session holds the merge lock, and that it still counts."""
    expires_at = _time(lock, "expires_at")
    if not owner.strip():
        yield "merge lock owner must not be empty"
    elif lock.get("owner") != owner:
        yield f"merge lock is held by {lock.get('owner')!r}, not {owner!r}: one landing at a time"
    if expires_at is None or expires_at <= now:
        yield "merge lock has expired: take it again before landing"


def _text(record: Record, key: str) -> str:
    value = record.get(key)
    return value if isinstance(value, str) else ""


def _time(record: Record, key: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(_text(record, key).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def load_record(path: Path) -> Record:
    """Read one record. A file that is missing or broken reads as empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(
        description="Refuse a landing unless every record names the exact head commit."
    )
    parser.add_argument("--head", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument(
        "--scope", required=True, help="Expected approval scope matching approval.json."
    )
    for name in RECORDS:
        parser.add_argument(f"--{name}", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Check one landing, print the reasons against it and return the exit code."""
    args = build_parser().parse_args(argv)
    paths = {name: getattr(args, name) for name in RECORDS}
    records = {name: load_record(path) for name, path in paths.items()}
    unread = [
        f"{name} record is missing, empty or broken: {paths[name]}"
        for name, record in records.items()
        if not record
    ]
    problems = unread or check(
        args.head,
        args.owner,
        approval=records["approval"],
        review=records["review"],
        tests=records["tests"],
        lock=records["lock"],
        expected_scope=args.scope,
    )
    for problem in problems:
        print(f"REFUSED: {problem}")
    if not problems:
        print(f"CLEAR TO LAND: {args.head}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
