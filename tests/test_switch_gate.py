"""The switch gate of the switch-gated-go-live skill."""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
import unittest
from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

from helpers import ROOT, Done, FolderTest, run_program, skill_text, switch_gate

SCRIPT = ROOT / "skills/switch-gated-go-live/examples/switch_gate.py"
KEY = "invoice.create"
OUTCOMES = ("written", "switch_off", "over_first_run_limit", "read_back_failed")


def matches(_item: object, _result: object) -> bool:
    """Read back a write that is as planned."""
    return True


class Store(sqlite3.Connection):
    """A connection on which the next statement that holds `fails_on` ends in an error.

    What is in `then` happens once, right after the next statement.
    """

    fails_on = ""
    then: Callable[[], object] | None = None

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        if self.fails_on and self.fails_on in sql:
            self.fails_on = ""
            raise sqlite3.OperationalError("disk I/O error")
        cursor = super().execute(sql, parameters)
        then, self.then = self.then, None
        if then:
            then()
        return cursor


class GateTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.root / "gate.db"
        self.sent: list[object] = []
        self.conn = self.connect()
        switch_gate.init(self.conn)

    def connect(self) -> Store:
        conn = sqlite3.connect(self.db, factory=Store)
        self.addCleanup(conn.close)
        return conn

    def approve(self, limit: int = 2, **changes: str) -> None:
        facts = {
            "approved_by": "R. Okafor",
            "approved_on": "2026-03-02",
            "evidence_ref": "runs/dry-run.txt",
            "undo_ref": "runbooks/void.md",
        }
        switch_gate.turn_on(self.conn, KEY, first_run_limit=limit, **{**facts, **changes})

    def edit(self, column: str, value: object) -> None:
        """Change the row by hand."""
        with self.conn:
            self.conn.execute(f"UPDATE write_switches SET {column} = ?", (value,))

    def send(self, item: object) -> object:
        self.sent.append(item)
        return item

    def run_items(self, *items: object, **callbacks: Any) -> dict[str, object]:
        """Write some items, and return the outcomes that are not 0."""
        write = callbacks.get("write", self.send)
        read_back = callbacks.get("read_back", matches)
        report = switch_gate.guarded_write(self.conn, KEY, items, write, read_back)
        self.assertEqual(tuple(report), OUTCOMES)
        self.assertEqual(sum(report.values()), len(items))
        return {outcome: count for outcome, count in report.items() if count}

    def events(self) -> list[tuple[str, str, str]]:
        return self.conn.execute(
            "SELECT action, actor, note FROM write_switch_events ORDER BY id"
        ).fetchall()


class TestSwitch(GateTest):
    def test_a_path_is_off_until_it_is_approved(self) -> None:
        self.assertFalse(switch_gate.is_on(self.conn, KEY))
        self.approve()
        self.assertTrue(switch_gate.is_on(self.conn, KEY))
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.email"))
        note = "approved 2026-03-02; evidence runs/dry-run.txt; undo runbooks/void.md"
        self.assertEqual(self.events(), [("on", "R. Okafor", note)])

    def test_a_store_that_cannot_be_read_is_off(self) -> None:
        self.approve()
        self.conn.fails_on = "SELECT"
        self.assertFalse(switch_gate.is_on(self.conn, KEY))

    def test_an_incomplete_approval_is_refused(self) -> None:
        date = "approved_on must be a date like 2026-03-02, got"
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"approved_by": ""}, "approval is missing: approved_by"),
            ({"undo_ref": " ", "evidence_ref": ""}, "approval is missing: evidence_ref, undo_ref"),
            ({"approved_on": "March 2"}, f"{date} 'March 2'"),
            ({"approved_on": "20260302"}, f"{date} '20260302'"),
            ({"approved_on": "2026-02-30"}, f"{date} '2026-02-30'"),
        )
        for changes, reason in cases:
            with self.subTest(reason), self.assertRaises(switch_gate.Refused) as refused:
                self.approve(**changes)
            self.assertEqual(str(refused.exception), reason)
        with self.assertRaisesRegex(switch_gate.Refused, "first_run_limit must be 1 or more"):
            self.approve(limit=0)
        self.assertFalse(switch_gate.is_on(self.conn, KEY))
        self.assertEqual(self.events(), [])

    def test_an_approval_from_the_future_is_refused(self) -> None:
        """Today is the latest date that it is anywhere on earth."""

        class Clock(dt.datetime):
            """The evening of 1 March in London, which is 2 March in Auckland."""

            @classmethod
            def now(cls, tz: dt.tzinfo | None = None) -> Clock:
                return cls(2026, 3, 1, 20, tzinfo=dt.timezone.utc).astimezone(tz)

        with mock.patch.object(dt, "datetime", Clock):
            self.approve(approved_on="2026-03-02")
            with self.assertRaisesRegex(switch_gate.Refused, "in the future: 2026-03-03"):
                self.approve(approved_on="2026-03-03")

    def test_turning_off_needs_no_approval_and_leaves_an_event(self) -> None:
        self.approve()
        switch_gate.turn_off(self.conn, KEY, actor="on-call", reason="totals drift")
        self.assertFalse(switch_gate.is_on(self.conn, KEY))
        switch_gate.turn_off(self.conn, "invoice.email", actor="", reason="")
        off = [("off", "on-call", "totals drift"), ("off", "unknown", "no reason given")]
        self.assertEqual(self.events()[1:], off)

    def test_a_broken_event_log_does_not_keep_the_switch_on(self) -> None:
        self.approve()
        self.conn.fails_on = "write_switch_events"
        switch_gate.turn_off(self.conn, KEY, actor="on-call", reason="stop")
        self.assertFalse(switch_gate.is_on(self.conn, KEY))


class TestGuardedWrite(GateTest):
    def test_nothing_is_written_while_the_switch_is_off(self) -> None:
        self.assertEqual(self.run_items(1, 2, 3), {"switch_off": 3})
        self.approve()
        self.conn.fails_on = "UPDATE"
        self.assertEqual(self.run_items(1, 2, 3), {"switch_off": 3})
        self.assertEqual(self.sent, [])

    def test_a_switch_that_was_turned_on_without_an_approval_is_off(self) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO write_switches (switch_key, enabled) VALUES (?, 1)", (KEY,)
            )
        self.assertEqual(self.run_items(1), {"switch_off": 1})

    def test_a_value_that_makes_no_sense_lets_nothing_through(self) -> None:
        for column, value, outcome in (
            ("first_run_limit", "many", "switch_off"),
            ("first_run_limit", "", "switch_off"),
            ("first_run_limit", -1, "switch_off"),
            ("live_runs", "some", "switch_off"),
            ("live_runs", -1, "over_first_run_limit"),
            ("first_run_writes", "none", "over_first_run_limit"),
        ):
            with self.subTest(column=column, value=value):
                self.approve(limit=2)
                self.edit(column, value)
                self.assertEqual(self.run_items(1, 2, 3), {outcome: 3})
                self.assertEqual(switch_gate.is_on(self.conn, KEY), outcome != "switch_off")

    def test_a_value_that_is_edited_during_a_run_stops_it(self) -> None:
        for column in ("first_run_limit", "live_runs"):

            def send_and_edit(item: object, column: str = column) -> object:
                self.edit(column, "many")
                return self.send(item)

            with self.subTest(column):
                self.approve(limit=2)
                outcomes = self.run_items(1, 2, 3, write=send_and_edit)
                self.assertEqual(outcomes, {"written": 1, "switch_off": 2})
                self.assertFalse(switch_gate.is_on(self.conn, KEY))

    def test_only_the_first_run_is_limited(self) -> None:
        self.approve(limit=2)
        self.assertEqual(self.run_items(1, 2, 3, 4), {"written": 2, "over_first_run_limit": 2})
        self.assertEqual(self.run_items(3, 4, 5), {"written": 3})
        self.assertEqual(self.sent, [1, 2, 3, 4, 5])
        self.approve(limit=1)
        self.assertEqual(self.run_items(6, 7), {"written": 1, "over_first_run_limit": 1})

    def test_turning_off_stops_a_run_at_the_next_item(self) -> None:
        self.approve(limit=10)

        def send_and_stop(item: object) -> object:
            if item == 2:
                switch_gate.turn_off(self.connect(), KEY, actor="on-call", reason="stop")
            return self.send(item)

        outcomes = self.run_items(1, 2, 3, 4, write=send_and_stop)
        self.assertEqual(outcomes, {"written": 2, "switch_off": 2})
        self.assertEqual(self.sent, [1, 2])

    def test_a_read_back_that_does_not_match_turns_the_switch_off(self) -> None:
        self.approve(limit=10)
        outcomes = self.run_items(1, 2, 3, read_back=lambda item, _result: item != 2)
        self.assertEqual(outcomes, {"written": 1, "switch_off": 1, "read_back_failed": 1})
        self.assertFalse(switch_gate.is_on(self.conn, KEY))
        note = "read-back did not match the planned write"
        self.assertEqual(self.events()[-1], ("off", "guarded_write", note))

    def test_an_error_turns_the_switch_off_and_its_text_is_not_kept(self) -> None:
        def fail(*_args: object) -> bool:
            raise TimeoutError("timed out with Bearer made-up-token")

        self.approve()
        outcomes = self.run_items(1, 2, read_back=fail)
        self.assertEqual(outcomes, {"read_back_failed": 1, "switch_off": 1})
        self.assertEqual(self.events()[-1][2], "read-back raised TimeoutError")
        self.approve()
        with self.assertRaises(TimeoutError):
            self.run_items(1, 2, write=fail)
        self.assertEqual(self.events()[-1][2], "write raised TimeoutError")
        self.assertFalse(switch_gate.is_on(self.conn, KEY))
        self.approve()  # no write is left in flight

    def test_an_interrupted_write_turns_the_switch_off(self) -> None:
        def interrupt(*_args: object) -> bool:
            raise KeyboardInterrupt

        for step in ("write", "read_back"):
            with self.subTest(step):
                self.approve()
                with self.assertRaises(KeyboardInterrupt):
                    self.run_items(1, 2, **{step: interrupt})
                self.assertFalse(switch_gate.is_on(self.conn, KEY))

    def test_a_run_that_did_not_end_keeps_the_limit(self) -> None:
        def items() -> Iterator[int]:
            yield 1
            raise ValueError("the plan could not be read")

        self.approve(limit=2)
        with self.assertRaises(ValueError):
            switch_gate.guarded_write(self.conn, KEY, items(), self.send, matches)
        self.assertEqual(self.run_items(2, 3), {"written": 1, "over_first_run_limit": 1})

    def test_a_run_without_items_does_not_use_up_the_first_run(self) -> None:
        self.approve(limit=1)
        self.assertEqual(self.run_items(), {})
        self.assertEqual(self.run_items(1, 2), {"written": 1, "over_first_run_limit": 1})


class TestFailingStore(GateTest):
    """A run writes nothing more once its store has failed, and it still counts every item."""

    def test_before_a_write(self) -> None:
        self.approve(limit=10)
        self.conn.fails_on = "in_flight_writes + 1"
        self.assertEqual(self.run_items(1, 2, 3), {"switch_off": 3})
        self.assertEqual(self.sent, [])

    def test_after_a_verified_write(self) -> None:
        self.approve(limit=10)
        self.conn.fails_on = "in_flight_writes - 1"
        self.assertEqual(self.run_items(1, 2, 3), {"written": 1, "switch_off": 2})
        self.assertFalse(switch_gate.is_on(self.conn, KEY))
        self.assertEqual(self.events()[-1][2], "could not record read-back verification")

    def test_while_the_switch_is_turned_off(self) -> None:
        self.approve(limit=10)
        self.conn.fails_on = "SET enabled = 0"
        outcomes = self.run_items(1, 2, 3, read_back=lambda _item, _result: False)
        self.assertEqual(outcomes, {"read_back_failed": 1, "switch_off": 2})
        self.assertEqual(self.sent, [1])

    def test_a_failure_that_was_not_recorded_still_keeps_the_limit(self) -> None:
        def fail_in_another_run(_item: object, _result: object) -> bool:
            self.conn.fails_on = "SET enabled = 0"
            self.run_items(2, read_back=lambda _item, _result: False)
            return True

        self.approve(limit=2)
        self.assertEqual(self.run_items(1, read_back=fail_in_another_run), {"written": 1})
        self.assertEqual(self.run_items(3), {"over_first_run_limit": 1})

    def test_at_the_end_of_a_run(self) -> None:
        self.approve(limit=1)
        self.conn.fails_on = "first_run_workers - ?"
        self.assertEqual(self.run_items(1), {"written": 1})
        self.assertEqual(self.run_items(2), {"over_first_run_limit": 1})


class TestRunsAtTheSameTime(GateTest):
    def start_run(self, *items: object, read_back: bool = True) -> threading.Event:
        """Start a run that waits in its first read-back. Set the event to let it end."""
        reading, go_on = threading.Event(), threading.Event()

        def wait(_item: object, _result: object) -> bool:
            reading.set()
            return go_on.wait(timeout=10) and read_back

        def run() -> None:
            conn = sqlite3.connect(self.db)
            switch_gate.guarded_write(conn, KEY, items, self.send, wait)
            conn.close()

        self.thread = threading.Thread(target=run)
        self.thread.start()
        self.addCleanup(self.end_run, go_on)
        self.assertTrue(reading.wait(timeout=10))
        return go_on

    def end_run(self, go_on: threading.Event) -> None:
        go_on.set()
        self.thread.join(timeout=10)

    def test_the_limit_holds_until_the_last_first_run_is_verified(self) -> None:
        self.approve(limit=2)
        slow_run = self.start_run(1)
        self.assertEqual(self.run_items(2, 3), {"written": 1, "over_first_run_limit": 1})
        self.assertEqual(self.run_items(4, 5), {"over_first_run_limit": 2})
        self.end_run(slow_run)
        self.assertEqual(self.run_items(6, 7, 8), {"written": 3})

    def test_runs_that_start_together_share_the_limit(self) -> None:
        self.approve(limit=2)
        started = threading.Barrier(4)
        reports: list[switch_gate.Report] = []

        def items() -> Iterator[int]:
            started.wait(timeout=10)  # no run writes before every run has started
            yield from range(4)

        def run() -> None:
            conn = sqlite3.connect(self.db, timeout=30)
            reports.append(switch_gate.guarded_write(conn, KEY, items(), self.send, matches))
            conn.close()

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(sum(report["written"] for report in reports), 2)
        self.assertEqual(sum(report["over_first_run_limit"] for report in reports), 14)

    def test_an_approval_that_lands_while_a_run_starts_keeps_the_limit(self) -> None:
        """A connection in autocommit mode sees it between the statements that start the run."""
        run, self.conn = self.conn, self.connect()
        run.isolation_level = None
        run.then = lambda: self.approve(limit=2)
        report = switch_gate.guarded_write(run, KEY, range(8), self.send, matches)
        self.assertEqual((report["over_first_run_limit"], self.sent), (8, []))
        self.assertEqual(self.run_items(1, 2, 3), {"written": 2, "over_first_run_limit": 1})

    def test_no_new_approval_while_a_write_is_in_flight(self) -> None:
        for limit in (2, 1):  # the first run, and then a later one
            with self.subTest(limit=limit):
                self.approve(limit=1)
                if limit == 1:
                    self.run_items(0)
                slow_run = self.start_run(1)
                self.assert_no_approval()
                self.end_run(slow_run)
                self.approve(limit=1)
                self.assertEqual(self.run_items(2, 3), {"written": 1, "over_first_run_limit": 1})

    def test_no_new_approval_between_two_writes_of_a_first_run(self) -> None:
        def items() -> Iterator[int]:
            yield 1
            self.assert_no_approval()
            yield 2

        self.approve(limit=5)
        report = switch_gate.guarded_write(self.conn, KEY, items(), self.send, matches)
        self.assertEqual((report["written"], report["switch_off"]), (1, 1))

    def assert_no_approval(self) -> None:
        switch_gate.turn_off(self.conn, KEY, actor="on-call", reason="stop")
        with self.assertRaisesRegex(switch_gate.Refused, "a prior run still has active writes"):
            self.approve()

    def test_a_forgotten_run_neither_writes_nor_touches_the_next_approval(self) -> None:
        self.approve(limit=10)
        slow_run = self.start_run(1, 2, 3, read_back=False)
        switch_gate.turn_off(self.conn, KEY, actor="on-call", reason="killed", forget_runs=True)
        self.approve(limit=1)
        self.end_run(slow_run)
        self.assertEqual(self.sent, [1])
        self.assertTrue(switch_gate.is_on(self.conn, KEY))
        self.assertEqual(self.run_items(4, 5), {"written": 1, "over_first_run_limit": 1})
        self.assertEqual(self.run_items(5), {"written": 1})

    def test_a_forgotten_run_that_ends_late_does_not_block_the_next_approval(self) -> None:
        self.approve()
        slow_run = self.start_run(1)
        switch_gate.turn_off(self.conn, KEY, actor="on-call", reason="killed", forget_runs=True)
        self.end_run(slow_run)
        self.approve(limit=1)
        self.assertEqual(self.run_items(2, 3), {"written": 1, "over_first_run_limit": 1})


class TestCommand(GateTest):
    def command(self, *args: object) -> Done:
        return run_program(SCRIPT, "--db", self.db, *args)

    def turn_on(self, date: str = "2026-03-02") -> Done:
        facts = ("--by", "R. Okafor", "--date", date, "--evidence", "e", "--undo", "u")
        return self.command("on", KEY, *facts, "--first-run-limit", 5)

    def test_on_status_and_off(self) -> None:
        nothing = "no switches recorded: every write path is off\n"
        self.assertEqual(self.command("status"), (0, nothing, ""))
        self.assertEqual(self.command("status", KEY), (0, f"off  {KEY}\n", ""))
        self.assertEqual(self.turn_on(), (0, f"ON   {KEY}\n", ""))
        status = self.command("status", KEY, "invoice.email")
        self.assertEqual((status.status, status.err), (0, ""))
        self.assertIn(f"```text\n{status.out}```", skill_text("switch-gated-go-live"))
        self.edit("first_run_limit", "many")
        self.assertEqual(self.command("status"), (0, f"off  {KEY}\n", ""))
        off = ("off", KEY, "--by", "R. Okafor", "--reason", "totals drift")
        self.assertEqual(self.command(*off), (0, f"off  {KEY}\n", ""))
        self.assertEqual(self.command("status"), (0, f"off  {KEY}\n", ""))
        note = "(this store had no such switch: check the name)"
        off = ("off", "invoice.crate", "--by", "R. Okafor", "--reason", "totals drift")
        self.assertEqual(self.command(*off), (0, f"off  invoice.crate  {note}\n", ""))

    def test_only_a_switch_on_creates_the_store(self) -> None:
        self.db = self.root / "store #2.db"
        message = f"error: {self.db}: unable to open database file\n"
        for args in (("status",), ("off", KEY, "--by", "R. Okafor", "--reason", "totals drift")):
            self.assertEqual(self.command(*args), (2, "", message))
            self.assertFalse(self.db.exists())
        self.assertEqual(self.turn_on().status, 0)
        self.assertEqual(self.command("status", KEY).out[:4], "ON  ")

    def test_a_refusal_exits_1(self) -> None:
        reason = "approved_on must be a date like 2026-03-02, got 'today'"
        self.assertEqual(self.turn_on("today"), (1, "", f"refused: {reason}\n"))

    def test_a_run_that_was_killed_is_forgotten_on_request(self) -> None:
        self.approve()
        self.edit("in_flight_writes", 1)
        refused = self.turn_on()
        self.assertEqual((refused.status, refused.out), (1, ""))
        self.assertIn("(if it was killed, turn the switch off with --forget-runs)", refused.err)
        self.command("off", KEY, "--by", "R. Okafor", "--reason", "killed", "--forget-runs")
        self.assertEqual(self.turn_on().status, 0)

    def test_a_store_that_cannot_be_used_exits_2(self) -> None:
        self.db = self.write("notes.db", "This is no database. " * 100)
        message = f"error: {self.db}: file is not a database\n"
        self.assertEqual(self.command("status"), (2, "", message))
        self.db = self.root / "loop.db"
        self.db.symlink_to(self.db.name)
        message = f"error: {self.db}: unable to open database file\n"
        self.assertEqual(self.turn_on(), (2, "", message))


if __name__ == "__main__":
    unittest.main()
