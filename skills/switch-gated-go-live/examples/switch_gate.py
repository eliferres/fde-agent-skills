#!/usr/bin/env python3
"""Reference switch gate: one switch per write path, off unless a dated approval turned it on.

Standard library only (Python 3.9+). The store is SQLite here; the same shape works in Postgres.

  switch_gate.py --db gate.db status
  switch_gate.py --db gate.db status invoice.create invoice.email   # an unknown path reads as off
  switch_gate.py --db gate.db on invoice.create --by "R. Okafor" --date 2026-03-02 \
      --evidence runs/dry-run-0302.txt --undo runbooks/void-invoices.md --first-run-limit 5
  switch_gate.py --db gate.db off invoice.create --by "R. Okafor" --reason "totals drift"

Only `on` creates the store. `status` and `off` need the one that the job reads.
Exit codes: 0 done, 1 refused, 2 usage error or a store that is not there or cannot be used.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict, TypeVar

SCHEMA = """
CREATE TABLE IF NOT EXISTS write_switches (
  switch_key          TEXT PRIMARY KEY,            -- one per write path: 'invoice.create'
  enabled             INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
  approved_by         TEXT,
  approved_on         TEXT,
  evidence_ref        TEXT,                        -- the dry-run output the approver saw
  undo_ref            TEXT,                        -- the tested undo runbook or script
  activation_id       INTEGER NOT NULL DEFAULT 0,  -- goes up with every approval
  first_run_limit     INTEGER NOT NULL DEFAULT 0,  -- holds while live_runs is 0
  first_run_workers   INTEGER NOT NULL DEFAULT 0,  -- runs that share that limit now
  first_run_writes    INTEGER NOT NULL DEFAULT 0,  -- writes started under that limit
  first_run_verified  INTEGER NOT NULL DEFAULT 0,  -- of those, the ones read back as planned
  in_flight_writes    INTEGER NOT NULL DEFAULT 0,  -- writes started and not yet read back
  live_runs           INTEGER NOT NULL DEFAULT 0   -- runs that ended with every write verified
);
CREATE TABLE IF NOT EXISTS write_switch_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  switch_key  TEXT NOT NULL,
  action      TEXT NOT NULL CHECK (action IN ('on', 'off')),
  actor       TEXT NOT NULL,
  note        TEXT NOT NULL,
  at          TEXT NOT NULL
);
"""
# What counts as on, for every reader. SQLite keeps any text in an INTEGER column, and ranks a text
# above every number, so a limit that somebody edits to "many" would never be reached.
IS_ON = (
    "enabled = 1 AND first_run_limit > 0 "
    "AND typeof(first_run_limit) = 'integer' AND typeof(live_runs) = 'integer'"
)

Item = TypeVar("Item")
Result = TypeVar("Result")
Outcome = Literal["written", "switch_off", "over_first_run_limit", "read_back_failed"]


class Report(TypedDict):
    """How many items ended in each outcome."""

    written: int
    switch_off: int
    over_first_run_limit: int
    read_back_failed: int


class Refused(Exception):  # noqa: N818 - it names the outcome: the switch-on was refused
    """The approval is incomplete, or an earlier run is still writing, so the switch stays off."""


def init(conn: sqlite3.Connection) -> None:
    """Create the tables that are not there yet."""
    conn.executescript(SCHEMA)


def is_on(conn: sqlite3.Connection, key: str) -> bool:
    """Say whether a switch is on. A missing row or table, or any store error, reads as off."""
    query = f"SELECT 1 FROM write_switches WHERE switch_key = ? AND {IS_ON}"
    try:
        return conn.execute(query, (key,)).fetchone() is not None
    except sqlite3.Error:
        return False


def turn_on(  # noqa: PLR0913 - an approval is five facts, and the caller names each one
    conn: sqlite3.Connection,
    key: str,
    *,
    approved_by: str,
    approved_on: str,
    evidence_ref: str,
    undo_ref: str,
    first_run_limit: int,
) -> None:
    """Turn one write path on, or raise Refused.

    The approval has to be complete, and no write from before it may still be in flight.
    """
    facts = {
        "approved_by": approved_by,
        "approved_on": approved_on,
        "evidence_ref": evidence_ref,
        "undo_ref": undo_ref,
    }
    _check_approval(facts, first_run_limit)
    with conn:
        conn.execute(
            "INSERT INTO write_switches (switch_key) VALUES (?) ON CONFLICT DO NOTHING", (key,)
        )
        switch = conn.execute(
            """
            UPDATE write_switches
            SET enabled = 1, activation_id = activation_id + 1, live_runs = 0,
                approved_by = :approved_by, approved_on = :approved_on,
                evidence_ref = :evidence_ref, undo_ref = :undo_ref,
                first_run_limit = :limit, first_run_writes = 0, first_run_verified = 0
            WHERE switch_key = :key AND in_flight_writes = 0 AND first_run_workers = 0
            """,
            {**facts, "limit": first_run_limit, "key": key},
        )
        if switch.rowcount != 1:
            raise Refused(
                "a prior run still has active writes; wait for it to finish before re-enabling "
                "(if it was killed, turn the switch off with --forget-runs)"
            )
        note = f"approved {approved_on}; evidence {evidence_ref}; undo {undo_ref}"
        _log_event(conn, key, "on", approved_by, note)


def turn_off(
    conn: sqlite3.Connection, key: str, *, actor: str, reason: str, forget_runs: bool = False
) -> None:
    """Turn one write path off. It needs no approval, and takes effect on the next item.

    A run that was killed cannot say that it ended, so it blocks every later switch-on.
    `forget_runs` clears it. Look in the target system first: its last write may have landed.
    """
    with conn:
        conn.execute(
            "INSERT INTO write_switches (switch_key, enabled) VALUES (?, 0) "
            "ON CONFLICT (switch_key) DO UPDATE SET enabled = 0",
            (key,),
        )
        if forget_runs:  # the new activation_id shuts out such a run, should it be alive after all
            conn.execute(
                "UPDATE write_switches SET activation_id = activation_id + 1, "
                "first_run_workers = 0, in_flight_writes = 0 WHERE switch_key = ?",
                (key,),
            )
    _log_off(conn, key, actor, reason)


def guarded_write(
    conn: sqlite3.Connection,
    key: str,
    items: Iterable[Item],
    write: Callable[[Item], Result],
    read_back: Callable[[Item, Result], bool],
) -> Report:
    """Write items through one switch, which is read again before every item.

    - With the switch off, or its state unreadable, nothing is written.
    - Until a first run ends with every write verified, all runs together share first_run_limit.
    - A write or a read-back that raises, or a read-back that does not match, turns the switch off.
      The caller gets the error of a write; the error of a read-back is only counted.
    """
    report = Report(written=0, switch_off=0, over_first_run_limit=0, read_back_failed=0)
    run = _start_run(conn, key)
    if run is None:
        report["switch_off"] = sum(1 for _ in items)
        return report
    finished = False
    try:
        for item in items:
            report[_write_item(run, item, write, read_back)] += 1
        finished = True
    finally:
        run.leave(clean=finished and not run.stopped)
    return report


@dataclass
class _Run:
    """One run of guarded_write, under the approval that was in force when it started.

    A run stops for good at its first failure, be it of a write, a read-back or the store.
    """

    conn: sqlite3.Connection
    key: str
    activation_id: int
    first: bool
    stopped: bool = False

    def reserve(self) -> Outcome | None:
        """Take the right to write one item, or return why there is none."""
        if self.stopped:
            return "switch_off"
        try:
            with self.conn:
                slot = self.conn.execute(
                    "UPDATE write_switches SET in_flight_writes = in_flight_writes + 1, "
                    "first_run_writes = first_run_writes + ? "
                    f"WHERE switch_key = ? AND activation_id = ? AND {IS_ON} "
                    "AND (live_runs > 0 OR (? AND first_run_writes < first_run_limit))",
                    (self.first, self.key, self.activation_id, self.first),
                )
                if slot.rowcount == 1:
                    return None
                still_on = self.conn.execute(
                    "SELECT 1 FROM write_switches "
                    f"WHERE switch_key = ? AND activation_id = ? AND {IS_ON}",
                    (self.key, self.activation_id),
                ).fetchone()
        except sqlite3.Error:
            self.stopped = True
            return "switch_off"
        return "over_first_run_limit" if still_on else "switch_off"

    def settle(self, problem: str) -> None:
        """Record the end of one write. A problem with it turns the switch off first."""
        if problem:
            self.fail(problem)
        try:
            with self.conn:
                self.conn.execute(
                    "UPDATE write_switches SET in_flight_writes = in_flight_writes - 1, "
                    "first_run_verified = first_run_verified + ? "
                    "WHERE switch_key = ? AND activation_id = ?",
                    (self.first and not problem, self.key, self.activation_id),
                )
        except sqlite3.Error:
            self.fail("could not record read-back verification")

    def fail(self, reason: str) -> None:
        """Stop this run, and turn the switch off for every run under the same approval."""
        self.stopped = True
        with contextlib.suppress(sqlite3.Error):
            _turn_off_activation(
                self.conn,
                self.key,
                activation_id=self.activation_id,
                actor="guarded_write",
                reason=reason,
            )

    def leave(self, *, clean: bool) -> None:
        """End the run. The last of the first runs lifts the limit, if every write was verified."""
        with contextlib.suppress(sqlite3.Error), self.conn:
            self.conn.execute(
                "UPDATE write_switches SET first_run_workers = first_run_workers - ? "
                "WHERE switch_key = ? AND activation_id = ?",
                (self.first, self.key, self.activation_id),
            )
            if clean:
                self.conn.execute(
                    "UPDATE write_switches SET live_runs = live_runs + 1 "
                    f"WHERE switch_key = ? AND activation_id = ? AND {IS_ON} "
                    "AND (live_runs > 0 OR (first_run_workers = 0 "
                    "AND first_run_verified > 0 AND first_run_verified = first_run_writes))",
                    (self.key, self.activation_id),
                )


def _start_run(conn: sqlite3.Connection, key: str) -> _Run | None:
    """Start a run under the current approval; None when the switch is off or cannot be read.

    On a connection in autocommit mode, an approval can land between the two statements. That run
    is not counted as a first run, so `reserve` gives it nothing until the limit is lifted.
    """
    try:
        with conn:
            first = conn.execute(
                "UPDATE write_switches SET first_run_workers = first_run_workers + 1 "
                f"WHERE switch_key = ? AND {IS_ON} AND live_runs = 0",
                (key,),
            )
            row = conn.execute(
                f"SELECT activation_id FROM write_switches WHERE switch_key = ? AND {IS_ON}",
                (key,),
            ).fetchone()
    except sqlite3.Error:
        return None
    return _Run(conn, key, row[0], first=first.rowcount == 1) if row else None


def _write_item(
    run: _Run,
    item: Item,
    write: Callable[[Item], Result],
    read_back: Callable[[Item, Result], bool],
) -> Outcome:
    """Write one item and read it back, if the switch still allows it."""
    refusal = run.reserve()
    if refusal:
        return refusal
    step = "write"
    try:
        result = write(item)
        step = "read-back"
        problem = "" if read_back(item, result) else "read-back did not match the planned write"
    except BaseException as error:
        problem = f"{step} raised {type(error).__name__}"  # not its text, which can hold a secret
        if step == "write" or not isinstance(error, Exception):
            raise
    finally:
        run.settle(problem)
    return "read_back_failed" if problem else "written"


def _turn_off_activation(
    conn: sqlite3.Connection, key: str, *, activation_id: int, actor: str, reason: str
) -> None:
    """Turn a switch off for one approval only: a late failure must not undo a newer one."""
    with conn:
        switch = conn.execute(
            "UPDATE write_switches SET enabled = 0 WHERE switch_key = ? AND activation_id = ?",
            (key, activation_id),
        )
    if switch.rowcount == 1:
        _log_off(conn, key, actor, reason)


def _log_off(conn: sqlite3.Connection, key: str, actor: str, reason: str) -> None:
    """Record a switch-off that is already in force, so a broken event log cannot stop it."""
    with contextlib.suppress(sqlite3.Error), conn:
        _log_event(conn, key, "off", actor or "unknown", reason or "no reason given")


def _log_event(conn: sqlite3.Connection, key: str, action: str, actor: str, note: str) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO write_switch_events (switch_key, action, actor, note, at) "
        "VALUES (?, ?, ?, ?, ?)",
        (key, action, actor, note, now),
    )


def _check_approval(facts: Mapping[str, str], first_run_limit: int) -> None:
    """Raise Refused when a fact is missing, or when the date or the limit cannot be right."""
    missing = [name for name, value in facts.items() if not value.strip()]
    if missing:
        raise Refused(f"approval is missing: {', '.join(missing)}")
    approved_on = facts["approved_on"]
    if not _is_date(approved_on):
        raise Refused(f"approved_on must be a date like 2026-03-02, got {approved_on!r}")
    first_zone_of_a_day = dt.timezone(dt.timedelta(hours=14))
    if approved_on > dt.datetime.now(first_zone_of_a_day).date().isoformat():
        raise Refused(f"approved_on is in the future: {approved_on}")
    if first_run_limit < 1:
        raise Refused("first_run_limit must be 1 or more: the first live run is a small one")


def _is_date(text: str) -> bool:
    try:
        return dt.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def _run_status(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    query = f"SELECT switch_key, {IS_ON}, approved_by, approved_on FROM write_switches"
    switches = {key: approval for key, *approval in conn.execute(query)}
    for key in sorted(set(args.keys) or switches):
        on, approver, date = switches.get(key, (0, None, None))
        print(f"ON   {key}  (approved by {approver} on {date})" if on else f"off  {key}")
    if not args.keys and not switches:
        print("no switches recorded: every write path is off")


def _run_on(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    init(conn)
    turn_on(
        conn,
        args.key,
        approved_by=args.by,
        approved_on=args.date,
        evidence_ref=args.evidence,
        undo_ref=args.undo,
        first_run_limit=args.first_run_limit,
    )
    print(f"ON   {args.key}")


def _run_off(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    query = "SELECT 1 FROM write_switches WHERE switch_key = ?"
    known = conn.execute(query, (args.key,)).fetchone()
    turn_off(conn, args.key, actor=args.by, reason=args.reason, forget_runs=args.forget_runs)
    note = "" if known else "  (this store had no such switch: check the name)"
    print(f"off  {args.key}{note}")


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(description="One switch per write path, off by default.")
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="cmd", required=True)
    status = commands.add_parser("status")
    status.add_argument(
        "keys", nargs="*", help="Write paths to report; a path with no row reads as off."
    )
    status.set_defaults(run=_run_status)
    on = commands.add_parser("on")
    on.add_argument("key")
    on.add_argument("--by", required=True)
    on.add_argument("--date", required=True)
    on.add_argument("--evidence", required=True)
    on.add_argument("--undo", required=True)
    on.add_argument("--first-run-limit", type=int, required=True)
    on.set_defaults(run=_run_on)
    off = commands.add_parser("off")
    off.add_argument("key")
    off.add_argument("--by", required=True)
    off.add_argument("--reason", required=True)
    off.add_argument(
        "--forget-runs",
        action="store_true",
        help="Also clear runs that were killed. Check first whether their last write landed.",
    )
    off.set_defaults(run=_run_off)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    args = build_parser().parse_args(argv)
    # Only a switch-on creates a store. At a wrong path, `off` would stop nothing and look fine.
    mode = "rwc" if args.cmd == "on" else "rw"
    store = f"{args.db.absolute().as_uri()}?mode={mode}"
    try:
        with contextlib.closing(sqlite3.connect(store, uri=True)) as conn:
            args.run(conn, args)
    except Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(f"error: {args.db}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
