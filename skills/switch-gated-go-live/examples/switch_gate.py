#!/usr/bin/env python3
"""Reference switch gate: one switch per write path, off unless a dated approval turned it on.

Standard library only (Python 3.9+). The store is SQLite here; the same shape works in Postgres.

  switch_gate.py --db gate.db status
  switch_gate.py --db gate.db status invoice.create invoice.email   # named paths; unknown ones read as off
  switch_gate.py --db gate.db on invoice.create --by "R. Okafor" --date 2026-03-02 \
      --evidence runs/dry-run-0301.txt --undo runbooks/void-invoices.md --first-run-limit 5
  switch_gate.py --db gate.db off invoice.create --by "R. Okafor" --reason "totals drift"

Exit codes: 0 done, 1 refused, 2 usage error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sqlite3
import sys
from typing import Callable, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS write_switches (
  switch_key          TEXT PRIMARY KEY,
  enabled             INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
  approved_by         TEXT,
  approved_on         TEXT,
  evidence_ref        TEXT,
  undo_ref            TEXT,
  first_run_limit     INTEGER NOT NULL DEFAULT 0,
  first_run_writes    INTEGER NOT NULL DEFAULT 0,
  first_run_verified  INTEGER NOT NULL DEFAULT 0,
  in_flight_writes    INTEGER NOT NULL DEFAULT 0,
  first_run_workers   INTEGER NOT NULL DEFAULT 0,
  activation_id       INTEGER NOT NULL DEFAULT 0,
  live_runs           INTEGER NOT NULL DEFAULT 0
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


class Refused(Exception):
    """The approval record is incomplete or a prior write is still in flight, so the switch stays off."""


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(write_switches)").fetchall()}
    for col in ("first_run_writes", "first_run_verified", "in_flight_writes", "first_run_workers", "activation_id"):
        if col not in cols:
            conn.execute(f"ALTER TABLE write_switches ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")


def is_on(conn: sqlite3.Connection, key: str) -> bool:
    """Fail closed: a missing row, a missing table, or any store error reads as off."""
    try:
        row = conn.execute("SELECT enabled FROM write_switches WHERE switch_key = ?", (key,)).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0] == 1)


def turn_on(conn: sqlite3.Connection, key: str, *, approved_by: str, approved_on: str,
            evidence_ref: str, undo_ref: str, first_run_limit: int) -> None:
    """Turn one write path on. Refuses incomplete approvals or re-enabling while prior writes are in flight."""
    missing = [name for name, value in (("approved_by", approved_by), ("approved_on", approved_on),
                                        ("evidence_ref", evidence_ref), ("undo_ref", undo_ref)) if not value.strip()]
    if missing:
        raise Refused(f"approval is missing: {', '.join(missing)}")
    try:
        dt.date.fromisoformat(approved_on)
    except ValueError as exc:
        raise Refused(f"approved_on must be a date like 2026-03-02, got {approved_on!r}") from exc
    if first_run_limit < 1:
        raise Refused("first_run_limit must be 1 or more: the first live run is a small one")
    with conn:
        conn.execute("INSERT OR IGNORE INTO write_switches (switch_key, enabled) VALUES (?, 0)", (key,))
        cur = conn.execute(
            "UPDATE write_switches SET enabled = 1, approved_by = ?, approved_on = ?, evidence_ref = ?, "
            "undo_ref = ?, first_run_limit = ?, first_run_writes = 0, first_run_verified = 0, "
            "in_flight_writes = 0, first_run_workers = 0, activation_id = activation_id + 1, live_runs = 0 "
            "WHERE switch_key = ? AND in_flight_writes = 0 AND first_run_workers = 0",
            (approved_by, approved_on, evidence_ref, undo_ref, first_run_limit, key),
        )
        if cur.rowcount != 1:
            raise Refused("a prior run still has active writes; wait for it to finish before re-enabling")
        _event(conn, key, "on", approved_by, f"approved {approved_on}; evidence {evidence_ref}; undo {undo_ref}")


def turn_off(conn: sqlite3.Connection, key: str, *, actor: str, reason: str) -> None:
    """Turning off needs no approval. Commits enabled=0 first so an event-log error cannot leave writes on."""
    with conn:
        conn.execute("INSERT INTO write_switches (switch_key, enabled) VALUES (?, 0) "
                     "ON CONFLICT (switch_key) DO UPDATE SET enabled = 0", (key,))
    try:
        with conn:
            _event(conn, key, "off", actor or "unknown", reason or "no reason given")
    except sqlite3.Error:
        pass


def _turn_off_activation(conn: sqlite3.Connection, key: str, *, activation_id: int, actor: str, reason: str) -> None:
    """Disable only the activation that failed, so a stale failure cannot turn off a newer approval."""
    with conn:
        cur = conn.execute(
            "UPDATE write_switches SET enabled = 0 WHERE switch_key = ? AND activation_id = ?",
            (key, activation_id),
        )
    if cur.rowcount == 1:
        try:
            with conn:
                _event(conn, key, "off", actor or "unknown", reason or "no reason given")
        except sqlite3.Error:
            pass


def _event(conn: sqlite3.Connection, key: str, action: str, actor: str, note: str) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    conn.execute("INSERT INTO write_switch_events (switch_key, action, actor, note, at) VALUES (?, ?, ?, ?, ?)",
                 (key, action, actor, note, now))


def _enter_run(conn: sqlite3.Connection, key: str) -> tuple[bool, int] | None:
    """Read switch state and join the first-run barrier when live_runs == 0.
    Returns (first_run, activation_id), or None when off, invalid, or unreadable."""
    try:
        for _ in range(2):
            row = conn.execute(
                "SELECT enabled, first_run_limit, live_runs, activation_id, first_run_workers, in_flight_writes "
                "FROM write_switches WHERE switch_key = ?",
                (key,),
            ).fetchone()
            if not row or row[0] != 1 or row[1] < 1:
                return None
            first_run = row[2] == 0 or row[4] > 0
            activation_id = row[3]
            if not first_run:
                return False, activation_id
            with conn:
                cur = conn.execute(
                    "UPDATE write_switches SET first_run_workers = first_run_workers + 1 "
                    "WHERE switch_key = ? AND enabled = 1 AND activation_id = ? AND live_runs = 0",
                    (key, activation_id),
                )
            if cur.rowcount == 1:
                return True, activation_id
        return None
    except sqlite3.Error:
        return None


def _reserve_slot(conn: sqlite3.Connection, key: str, *, activation_id: int, first_run: bool) -> str:
    """Verify the switch is on for this activation and atomically mark an in-flight write slot.
    Returns 'ok', 'switch_off', 'over_first_run_limit', or 'db_error'."""
    try:
        if first_run:
            with conn:
                cur = conn.execute(
                    "UPDATE write_switches "
                    "SET first_run_writes = first_run_writes + 1, in_flight_writes = in_flight_writes + 1 "
                    "WHERE switch_key = ? AND enabled = 1 AND activation_id = ? "
                    "AND live_runs = 0 AND first_run_writes < first_run_limit",
                    (key, activation_id),
                )
                if cur.rowcount == 1:
                    return "ok"
                row = conn.execute(
                    "SELECT enabled, activation_id FROM write_switches WHERE switch_key = ?", (key,)
                ).fetchone()
            if not row or row[0] != 1 or row[1] != activation_id:
                return "switch_off"
            return "over_first_run_limit"
        with conn:
            cur = conn.execute(
                "UPDATE write_switches SET in_flight_writes = in_flight_writes + 1 "
                "WHERE switch_key = ? AND enabled = 1 AND activation_id = ? "
                "AND live_runs > 0 AND first_run_workers = 0",
                (key, activation_id),
            )
            if cur.rowcount == 1:
                return "ok"
        return "switch_off"
    except sqlite3.Error:
        return "db_error"


def _mark_verified(conn: sqlite3.Connection, key: str, *, activation_id: int) -> None:
    with conn:
        conn.execute(
            "UPDATE write_switches SET first_run_verified = first_run_verified + 1 "
            "WHERE switch_key = ? AND activation_id = ?",
            (key, activation_id),
        )


def _finish_slot(conn: sqlite3.Connection, key: str, *, activation_id: int) -> None:
    try:
        with conn:
            conn.execute(
                "UPDATE write_switches SET in_flight_writes = MAX(in_flight_writes - 1, 0) "
                "WHERE switch_key = ? AND activation_id = ?",
                (key, activation_id),
            )
    except sqlite3.Error:
        pass


def _leave_first_run(conn: sqlite3.Connection, key: str, *, activation_id: int, ok_to_promote: bool) -> None:
    try:
        with conn:
            conn.execute(
                "UPDATE write_switches SET first_run_workers = MAX(first_run_workers - 1, 0) "
                "WHERE switch_key = ? AND activation_id = ?",
                (key, activation_id),
            )
            if ok_to_promote:
                conn.execute(
                    "UPDATE write_switches SET live_runs = live_runs + 1 "
                    "WHERE switch_key = ? AND enabled = 1 AND activation_id = ? "
                    "AND live_runs = 0 AND first_run_workers = 0 AND in_flight_writes = 0 "
                    "AND first_run_verified > 0 AND first_run_verified = first_run_writes",
                    (key, activation_id),
                )
    except sqlite3.Error:
        pass


def guarded_write(conn: sqlite3.Connection, key: str, items: Iterable[object],
                  write: Callable[[object], object], read_back: Callable[[object, object], bool]) -> dict[str, int]:
    """Write items through one switch.

    Fails closed if the switch state or limit cannot be read. On the first live run,
    concurrent callers share the database-enforced first_run_limit until every
    reserved first-run write is explicitly verified for that approval. Any failed or
    errored write or read-back disables that activation immediately (with exception
    text redacted). Re-enabling is refused while prior writes remain in flight.
    """
    report = {"written": 0, "switch_off": 0, "over_first_run_limit": 0, "read_back_failed": 0}
    entered = _enter_run(conn, key)
    if entered is None:
        for _ in items:
            report["switch_off"] += 1
        return report
    first_run, activation_id = entered
    store_failed = False
    write_failed = False
    completed_loop = False
    try:
        for item in items:
            if store_failed:
                report["switch_off"] += 1
                continue
            status = _reserve_slot(conn, key, activation_id=activation_id, first_run=first_run)
            if status == "db_error":
                store_failed = True
                report["switch_off"] += 1
                continue
            if status != "ok":
                report[status] += 1
                continue
            try:
                try:
                    result = write(item)
                except Exception as exc:
                    write_failed = True
                    try:
                        _turn_off_activation(conn, key, activation_id=activation_id, actor="guarded_write",
                                             reason=f"write raised {type(exc).__name__}")
                    except sqlite3.Error:
                        store_failed = True
                    raise
                try:
                    verified = bool(read_back(item, result))
                except Exception as exc:
                    verified = False
                    reason = f"read-back raised {type(exc).__name__}"
                else:
                    reason = "read-back did not match the planned write"
                if not verified:
                    report["read_back_failed"] += 1
                    try:
                        _turn_off_activation(conn, key, activation_id=activation_id, actor="guarded_write",
                                             reason=reason)
                    except sqlite3.Error:
                        store_failed = True
                    continue
                if first_run:
                    try:
                        _mark_verified(conn, key, activation_id=activation_id)
                    except sqlite3.Error:
                        store_failed = True
                        try:
                            _turn_off_activation(conn, key, activation_id=activation_id, actor="guarded_write",
                                                 reason="could not record read-back verification")
                        except sqlite3.Error:
                            pass
                        continue
                report["written"] += 1
            finally:
                _finish_slot(conn, key, activation_id=activation_id)
        completed_loop = True
    finally:
        if first_run:
            _leave_first_run(conn, key, activation_id=activation_id,
                             ok_to_promote=(completed_loop and not report["read_back_failed"]
                                            and not store_failed and not write_failed))
        elif completed_loop and report["written"] and not report["read_back_failed"] and not store_failed and not write_failed:
            try:
                with conn:
                    conn.execute(
                        "UPDATE write_switches SET live_runs = live_runs + 1 "
                        "WHERE switch_key = ? AND enabled = 1 AND activation_id = ?",
                        (key, activation_id),
                    )
            except sqlite3.Error:
                pass
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One switch per write path, off by default.")
    ap.add_argument("--db", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    status = sub.add_parser("status")
    status.add_argument("keys", nargs="*", help="Write paths to report; a path with no row reads as off.")
    on = sub.add_parser("on")
    on.add_argument("key")
    on.add_argument("--by", required=True)
    on.add_argument("--date", required=True)
    on.add_argument("--evidence", required=True)
    on.add_argument("--undo", required=True)
    on.add_argument("--first-run-limit", type=int, required=True)
    off = sub.add_parser("off")
    off.add_argument("key")
    off.add_argument("--by", required=True)
    off.add_argument("--reason", required=True)
    args = ap.parse_args(argv)
    conn = sqlite3.connect(args.db)
    init(conn)
    if args.cmd == "status":
        rows = conn.execute("SELECT switch_key, enabled, approved_by, approved_on FROM write_switches "
                            "ORDER BY switch_key").fetchall()
        known = {row[0] for row in rows}
        rows += [(key, 0, None, None) for key in args.keys if key not in known]
        for key, enabled, by, on_date in sorted(r for r in rows if not args.keys or r[0] in args.keys):
            print(f"{'ON ' if enabled else 'off'}  {key}" + (f"  (approved by {by} on {on_date})" if enabled else ""))
        if not rows:
            print("no switches recorded: every write path is off")
        return 0
    if args.cmd == "on":
        try:
            turn_on(conn, args.key, approved_by=args.by, approved_on=args.date, evidence_ref=args.evidence,
                    undo_ref=args.undo, first_run_limit=args.first_run_limit)
        except Refused as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"ON   {args.key}")
        return 0
    turn_off(conn, args.key, actor=args.by, reason=args.reason)
    print(f"off  {args.key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
