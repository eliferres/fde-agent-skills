"""The landing check of the exact-head-approvals skill."""

from __future__ import annotations

import datetime as dt
import json
import unittest
from typing import Any

from helpers import ROOT, Done, FolderTest, check_landing, run_program, skill_text

SCRIPT = ROOT / "skills/exact-head-approvals/examples/check_landing.py"
HEAD = "4f2a9c1e0b7d3a5c8e6f1b2d4a7c9e0f3b5d8a1c"
MOVED = "9d1c3e7a2f" + "0" * 30
SCOPE = "invoice export fix"
NOW = dt.datetime(2026, 3, 2, 12, 0, tzinfo=dt.timezone.utc)


def landing(**changes: object) -> dict[str, dict[str, object]]:
    """Return four matching records, with changes such as `lock__owner`."""
    records: dict[str, dict[str, object]] = {
        "approval": {
            "commit": HEAD,
            "approved_by": "R. Okafor",
            "approved_at": "2026-03-02T11:30:00+00:00",
            "scope": SCOPE,
        },
        "review": {"commit": HEAD, "verdict": "SHIP", "must_fix": 0},
        "tests": {"commit": HEAD, "status": "green"},
        "lock": {"commit": HEAD, "owner": "session-b", "expires_at": "2026-03-02T12:10:00+00:00"},
    }
    for name, value in changes.items():
        record, key = name.split("__")
        records[record][key] = value
    return records


def problems(
    head: str = HEAD, owner: str = "session-b", scope: str = SCOPE, **changes: object
) -> list[str]:
    records = landing(**changes)
    return check_landing.check(head, owner, expected_scope=scope, now=NOW, **records)


class TestCheck(unittest.TestCase):
    def assert_one(self, problem: str, **changes: Any) -> None:
        """One change leads to one problem, and to no other."""
        with self.subTest(changes):
            self.assertEqual(problems(**changes), [problem])

    def test_matching_records_are_clear_to_land(self) -> None:
        self.assertEqual(problems(), [])
        self.assertEqual(problems(approval__approved_at="2026-03-02T11:30:00Z"), [])
        self.assertEqual(problems(approval__approved_at="2026-03-02T13:30:00+02:00"), [])
        self.assertEqual(problems(approval__approved_at="2026-03-02T11:30:00"), [])

    def test_a_moved_head_voids_every_record(self) -> None:
        records = ("approval", "review", "test run", "lock")
        moved = f"names {HEAD[:10]} but the head is {MOVED[:10]}: the head moved, so it needs a new"
        self.assertEqual(problems(MOVED), [f"{record} {moved} {record}" for record in records])

    def test_only_a_full_commit_id_counts(self) -> None:
        reason = "does not name a full commit id (short ids and branch names do not count)"
        for commit in (HEAD[:7], "main", f"{HEAD}\n", HEAD.upper(), None, 7):
            self.assert_one(f"approval {reason}", approval__commit=commit)
            self.assert_one(f"test run {reason}", tests__commit=commit)
        for head in (HEAD[:7], "main", f"{HEAD}\n"):
            message = f"head must be a full 40-character commit id, got {head!r}"
            self.assertEqual(problems(head), [message])

    def test_the_approval_names_a_person(self) -> None:
        for approver in ("", " ", None, 123):
            self.assert_one("approval has no approver", approval__approved_by=approver)

    def test_the_approval_is_for_this_change(self) -> None:
        other = f"approval scope is 'docs typo', not {SCOPE!r}"
        self.assert_one(other, approval__scope="docs typo")
        for scope in ("", " ", None):
            self.assert_one("approval has no scope", approval__scope=scope)
        self.assert_one("expected scope must not be empty", scope=" ")

    def test_the_approval_is_from_the_last_24_hours(self) -> None:
        self.assertEqual(problems(approval__approved_at="2026-03-01T12:00:00+00:00"), [])
        for time, problem in (
            ("2026-03-01T11:59:59+00:00", "approval is older than 24 hours: ask again"),
            ("2026-03-02T12:00:01+00:00", "approval is dated in the future"),
            ("yesterday", "approval has no readable approved_at time"),
            (None, "approval has no readable approved_at time"),
        ):
            self.assert_one(problem, approval__approved_at=time)

    def test_the_review_and_the_tests_passed(self) -> None:
        verdict = "review verdict is 'FIX THEN SHIP', not 'SHIP'"
        self.assert_one(verdict, review__verdict="FIX THEN SHIP")
        for must_fix in (1, None, False, "0"):
            self.assert_one("review still lists must-fix items", review__must_fix=must_fix)
        self.assert_one("tests are 'red' on this commit, not 'green'", tests__status="red")

    def test_this_session_holds_the_lock(self) -> None:
        held = "merge lock is held by 'session-a', not 'session-b': one landing at a time"
        expired = "merge lock has expired: take it again before landing"
        self.assert_one(held, lock__owner="session-a")
        for time in ("2026-03-02T12:00:00+00:00", None):
            self.assert_one(expired, lock__expires_at=time)
        self.assertEqual(problems(lock__owner="session-a", lock__expires_at=None), [held, expired])
        self.assert_one("merge lock owner must not be empty", owner="", lock__owner="")


class TestCommand(FolderTest):
    def run_check(self, records: dict[str, dict[str, object]], head: str = HEAD) -> Done:
        """Check four records. An empty one gets no file."""
        paths: list[object] = []
        for name, record in records.items():
            path = self.root / f"{name}.json"
            if record:
                self.write(path.name, json.dumps(record))
            paths += [f"--{name}", path]
        return run_program(SCRIPT, "--head", head, "--owner", "session-b", "--scope", SCOPE, *paths)

    def test_a_clear_landing_exits_0(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        times = {
            "approval__approved_at": now.isoformat(),
            "lock__expires_at": (now + dt.timedelta(minutes=10)).isoformat(),
        }
        self.assertEqual(self.run_check(landing(**times)), (0, f"CLEAR TO LAND: {HEAD}\n", ""))

    def test_a_refused_one_exits_1_with_every_reason(self) -> None:
        done = self.run_check(landing(), head="main")
        reason = "head must be a full 40-character commit id, got 'main'"
        self.assertEqual(done, (1, f"REFUSED: {reason}\n", ""))

    def test_a_record_that_is_not_there_is_named(self) -> None:
        done = self.run_check({**landing(), "approval": {}, "lock": {}})
        lines = [
            f"REFUSED: {name} record is missing, empty or broken: {self.root}/{name}.json\n"
            for name in ("approval", "lock")
        ]
        self.assertEqual(done, (1, "".join(lines), ""))

    def test_a_record_that_cannot_be_read_counts_as_empty(self) -> None:
        for content in (b"{", b'{"commit": "caf\xe9"}', b"[]", b"[" * 100_000):
            with self.subTest(content[:20]):
                path = self.write("approval.json", content)
                self.assertEqual(check_landing.load_record(path), {})
        self.assertEqual(check_landing.load_record(self.root / "gone.json"), {})

    def test_the_skill_shows_what_the_check_prints(self) -> None:
        printed = [f"REFUSED: {problem}\n" for problem in problems(MOVED)]
        self.assertIn("".join(printed), skill_text("exact-head-approvals"))


if __name__ == "__main__":
    unittest.main()
