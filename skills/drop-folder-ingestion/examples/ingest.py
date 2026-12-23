#!/usr/bin/env python3
"""Reference drop-folder ingestion: each CSV file is read once by checksum, in name order.

Standard library only (Python 3.9+). The ledger is SQLite here; the same shape works in Postgres.

  ingest.py --folder inbox --db ledger.db --header date,reference,amount --dry-run
  ingest.py --folder inbox --db ledger.db --header date,reference,amount

A file is one of:
  new      first time these exact bytes are seen, and the shape is right
  seen     these exact bytes were loaded before (whatever the file is called now)
  held     the shape is wrong, or the file cannot be read; nothing from it is loaded
  waiting  an earlier file is held, and order matters, so this one waits

--dry-run writes nothing. Every run prints counts, and the name and reason of each file kept back,
never what is in a file. Originals are never moved or deleted.
Exit codes: 0 nothing held, 1 one or more files held, 2 usage error, or a folder or a ledger that
cannot be used.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import sqlite3
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict

SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_files (
  sha256      TEXT PRIMARY KEY,
  file_name   TEXT NOT NULL,
  row_count   INTEGER NOT NULL,
  loaded_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ingested_rows (
  sha256   TEXT NOT NULL REFERENCES ingested_files (sha256),
  line_no  INTEGER NOT NULL,
  payload  TEXT NOT NULL,
  PRIMARY KEY (sha256, line_no)
);
"""

Status = Literal["new", "seen", "held", "waiting"]


class Row(NamedTuple):
    """One CSV row, and the line of the file that it starts on."""

    line: int
    cells: list[str]


class Decision(NamedTuple):
    """What to do with one file, and why it is kept back when it is."""

    name: str
    sha256: str
    status: Status
    reason: str = ""
    rows: Sequence[Row] = ()


class Report(TypedDict):
    """The number of files in each status, the rows of the new ones, and what was kept back."""

    new: int
    seen: int
    held: int
    waiting: int
    rows: int
    kept_back: list[str]


def run(  # noqa: PLR0913 - the last three are options that a caller names
    folder: Path,
    conn: sqlite3.Connection,
    header: list[str],
    *,
    dry_run: bool,
    strict_order: bool = True,
    settle_seconds: float = 0.0,
) -> Report:
    """Load every new file in the folder. A dry run counts the same files and writes nothing."""
    if not dry_run:
        conn.executescript(SCHEMA)
    report = Report(new=0, seen=0, held=0, waiting=0, rows=0, kept_back=[])
    decisions = plan(folder, conn, header, strict_order=strict_order, settle_seconds=settle_seconds)
    for file in decisions:
        if file.status == "new" and not dry_run and not load(conn, file):
            report["seen"] += 1  # another run loaded it since the plan looked
            continue
        report[file.status] += 1
        report["rows"] += len(file.rows)
        if file.reason:
            report["kept_back"].append(f"{file.status}: {file.name}: {file.reason}")
    return report


def plan(
    folder: Path,
    conn: sqlite3.Connection,
    header: list[str],
    *,
    strict_order: bool = True,
    settle_seconds: float = 0.0,
) -> Iterator[Decision]:
    """Decide what to do with every CSV in the folder, one at a time. Writes nothing."""
    seen = loaded_checksums(conn)
    blocked = False
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            data = path.read_bytes()
            age = time.time() - path.stat().st_mtime
        except OSError as error:
            yield Decision(path.name, "", "held", f"cannot be read: {error.strerror}")
            blocked = strict_order
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            yield Decision(path.name, digest, "seen")
            continue
        if blocked:
            yield Decision(path.name, digest, "waiting", "an earlier file is held")
            continue
        rows, reason = check_shape(data, header)
        if settle_seconds and age < settle_seconds:
            reason = "still being written (changed in the last few seconds)"
        if reason:
            yield Decision(path.name, digest, "held", reason)
            blocked = strict_order
        else:
            yield Decision(path.name, digest, "new", rows=rows)
            seen.add(digest)


def loaded_checksums(conn: sqlite3.Connection) -> set[str]:
    """Return the checksum of every file in the ledger; none when there is no ledger yet."""
    table = "SELECT 1 FROM sqlite_master WHERE name = 'ingested_files'"
    if not conn.execute(table).fetchone():
        return set()
    return {checksum for (checksum,) in conn.execute("SELECT sha256 FROM ingested_files")}


def check_shape(data: bytes, header: list[str]) -> tuple[list[Row], str]:
    """Return (rows, "") when the file has the agreed shape, else ([], reason)."""
    try:
        table = read_table(data)
    except UnicodeDecodeError:
        return [], "not UTF-8 text"
    except csv.Error as error:
        return [], f"malformed CSV: {error}"
    if not table:
        return [], "empty file"
    first, *rows = table
    if [cell.strip().lower() for cell in first.cells] != header:
        return [], f"the first line is not the header {','.join(header)}"
    ragged = [row for row in rows if len(row.cells) != len(header)]
    if ragged:
        line, cells = ragged[0]
        return [], f"line {line} has {len(cells)} columns; expected {len(header)}"
    return rows, ("" if rows else "header only, no rows")


def read_table(data: bytes) -> list[Row]:
    """Read the rows of a CSV file, leaving out blank ones."""
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    table = []
    line = 1
    for cells in reader:
        if any(cell.strip() for cell in cells):
            table.append(Row(line, cells))
        line = reader.line_num + 1  # a quoted cell can hold line breaks
    return table


def load(conn: sqlite3.Connection, file: Decision) -> bool:
    """Load one new file, or return False when the ledger holds it already.

    The ledger row and every data row land together or not at all.
    """
    with conn:
        claim = conn.execute(
            "INSERT INTO ingested_files (sha256, file_name, row_count) VALUES (?, ?, ?) "
            "ON CONFLICT (sha256) DO NOTHING",
            (file.sha256, file.name, len(file.rows)),
        )
        if claim.rowcount == 0:
            return False
        conn.executemany(
            "INSERT INTO ingested_rows (sha256, line_no, payload) VALUES (?, ?, ?)",
            [(file.sha256, row.line, json.dumps(row.cells)) for row in file.rows],
        )
    return True


def open_ledger(db: Path, *, dry_run: bool) -> sqlite3.Connection:
    """Open the ledger. A dry run opens it read-only, and never creates one."""
    if not dry_run:
        return sqlite3.connect(db)
    if not db.exists():
        return sqlite3.connect(":memory:")
    return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(
        description="Read each dropped CSV once, by checksum, in name order."
    )
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--header", required=True, help="Agreed column names, comma separated.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Print what a run would do; write nothing."
    )
    parser.add_argument(
        "--any-order", action="store_true", help="Do not make later files wait for a held one."
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=0.0,
        help="Hold a file that changed less than this many seconds ago (default: 0, hold none).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Ingest one folder, print the counts and return the exit code."""
    args = build_parser().parse_args(argv)
    header = [name.strip().lower() for name in args.header.split(",") if name.strip()]
    if not args.folder.is_dir():
        print(f"error: not a folder: {args.folder}", file=sys.stderr)
        return 2
    if not header:
        print("error: --header must name at least one column", file=sys.stderr)
        return 2
    try:
        with contextlib.closing(open_ledger(args.db, dry_run=args.dry_run)) as conn:
            report = run(
                args.folder,
                conn,
                header,
                dry_run=args.dry_run,
                strict_order=not args.any_order,
                settle_seconds=args.settle_seconds,
            )
    except sqlite3.Error as error:
        print(f"error: {args.db}: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    mode = "DRY RUN (nothing written)" if args.dry_run else "LOADED"
    print(
        f"{mode}: {report['new']} new file(s) with {report['rows']} row(s), {report['seen']} seen, "
        f"{report['held']} held, {report['waiting']} waiting"
    )
    for line in report["kept_back"]:
        print(f"  {line}")
    return 1 if report["held"] else 0


if __name__ == "__main__":
    sys.exit(main())
