"""The ingestion example of the drop-folder-ingestion skill."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT, Done, FolderTest, ingest, run_program, skill_text

SCRIPT = ROOT / "skills/drop-folder-ingestion/examples/ingest.py"
HEADER = ["date", "reference", "amount"]
GOOD = "date,reference,amount\n2026-03-01,INV-1001,120.00\n2026-03-01,INV-1002,75.50\n"
OTHER = "date,reference,amount\n2026-03-02,INV-1003,9.99\n"


class InboxTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        self.inbox, self.db = self.root / "inbox", self.root / "ledger.db"
        self.inbox.mkdir()
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)

    def drop(self, name: str, content: str | bytes = GOOD) -> None:
        self.write(f"inbox/{name}", content)

    def ingest(
        self, *, dry_run: bool = False, strict_order: bool = True, settle_seconds: float = 0
    ) -> dict[str, int]:
        """Run once, and return the counts that are not 0."""
        report = ingest.run(
            self.inbox,
            self.conn,
            HEADER,
            dry_run=dry_run,
            strict_order=strict_order,
            settle_seconds=settle_seconds,
        )
        self.kept_back = report["kept_back"]
        return {key: value for key, value in report.items() if value and isinstance(value, int)}

    def loaded(self) -> list[tuple[int, list[str]]]:
        """Return the line and the cells of every row in the ledger."""
        rows = self.conn.execute("SELECT line_no, payload FROM ingested_rows ORDER BY rowid")
        return [(line, json.loads(payload)) for line, payload in rows]


class TestRun(InboxTest):
    def test_a_file_is_loaded_once_whatever_its_name(self) -> None:
        self.drop("2026-03-01.csv")
        self.assertEqual(self.ingest(), {"new": 1, "rows": 2})
        self.drop("copy of 2026-03-01.csv")
        self.assertEqual(self.ingest(), {"seen": 2})
        rows = [(2, ["2026-03-01", "INV-1001", "120.00"]), (3, ["2026-03-01", "INV-1002", "75.50"])]
        self.assertEqual(self.loaded(), rows)
        ledger = self.conn.execute("SELECT file_name, row_count FROM ingested_files").fetchall()
        self.assertEqual(ledger, [("2026-03-01.csv", 2)])

    def test_two_equal_files_in_one_run_are_loaded_once(self) -> None:
        self.drop("a.csv")
        self.drop("b.CSV")
        for dry_run in (True, False):
            self.assertEqual(self.ingest(dry_run=dry_run), {"new": 1, "seen": 1, "rows": 2})
        self.assertEqual(len(self.loaded()), 2)

    def test_a_dry_run_writes_nothing(self) -> None:
        self.drop("2026-03-01.csv")
        self.assertEqual(self.ingest(dry_run=True), {"new": 1, "rows": 2})
        self.assertEqual(self.conn.execute("SELECT * FROM sqlite_master").fetchall(), [])
        self.assertEqual([path.name for path in self.inbox.iterdir()], ["2026-03-01.csv"])

    def test_later_files_wait_for_a_held_one_unless_the_order_is_free(self) -> None:
        self.drop("1.csv")
        self.drop("2.csv", "bad,header\n1,2\n")
        self.drop("3.csv", OTHER)
        self.assertEqual(self.ingest(), {"new": 1, "held": 1, "waiting": 1, "rows": 2})
        self.assertEqual(self.kept_back[1], "waiting: 3.csv: an earlier file is held")
        self.assertEqual(
            self.ingest(strict_order=False), {"new": 1, "seen": 1, "held": 1, "rows": 1}
        )

    def test_a_corrected_file_lets_the_others_through(self) -> None:
        self.drop("1.csv", "bad,header\n1,2\n")
        self.drop("2.csv", OTHER)
        self.assertEqual(self.ingest(), {"held": 1, "waiting": 1})
        self.drop("1.csv")
        self.assertEqual(self.ingest(), {"new": 2, "rows": 3})

    def test_a_file_that_just_changed_is_held(self) -> None:
        self.drop("1.csv")
        self.assertEqual(self.ingest(settle_seconds=60), {"held": 1})
        reason = "still being written (changed in the last few seconds)"
        self.assertEqual(self.kept_back, [f"held: 1.csv: {reason}"])
        an_hour_ago = time.time() - 3600
        os.utime(self.inbox / "1.csv", (an_hour_ago, an_hour_ago))
        self.assertEqual(self.ingest(settle_seconds=60), {"new": 1, "rows": 2})

    def test_a_file_that_changes_while_it_is_read_is_held(self) -> None:
        self.drop("1.csv")
        an_hour_ago = time.time() - 3600
        os.utime(self.inbox / "1.csv", (an_hour_ago, an_hour_ago))
        read = Path.read_bytes

        def read_and_change(path: Path) -> bytes:
            data = read(path)
            os.utime(path)
            return data

        with mock.patch.object(Path, "read_bytes", read_and_change):
            self.assertEqual(self.ingest(settle_seconds=60), {"held": 1})

    def test_by_default_no_file_counts_as_still_being_written(self) -> None:
        self.drop("1.csv")
        in_an_hour = time.time() + 3600
        os.utime(self.inbox / "1.csv", (in_an_hour, in_an_hour))
        self.assertEqual(self.ingest(), {"new": 1, "rows": 2})

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_file_that_cannot_be_read_is_held(self) -> None:
        self.drop("1.csv")
        self.drop("2.csv", OTHER)
        (self.inbox / "1.csv").chmod(0)
        self.assertEqual(self.ingest(), {"held": 1, "waiting": 1})
        self.assertEqual(self.kept_back[0], "held: 1.csv: cannot be read: Permission denied")

    def test_a_file_that_another_run_loads_first_counts_as_seen(self) -> None:
        self.drop("1.csv")
        planned = list(ingest.plan(self.inbox, self.conn, HEADER))
        self.assertEqual(self.ingest(), {"new": 1, "rows": 2})
        with mock.patch.object(ingest, "plan", return_value=planned):
            self.assertEqual(self.ingest(), {"seen": 1})
        self.assertEqual(len(self.loaded()), 2)

    def test_only_csv_files_are_looked_at(self) -> None:
        self.drop("notes.txt", "x")
        (self.inbox / "folder.csv").mkdir()
        self.assertEqual(self.ingest(), {})


class TestCheckShape(unittest.TestCase):
    def test_the_rows_of_a_good_file(self) -> None:
        text = (
            '\ufeffDate , reference,AMOUNT\n\n2026-03-01,"two\nlines, one cell",1.00\n,,\na,b,c\n'
        )
        rows, reason = ingest.check_shape(text.encode(), HEADER)
        self.assertEqual(reason, "")
        self.assertEqual(
            rows, [(3, ["2026-03-01", "two\nlines, one cell", "1.00"]), (6, list("abc"))]
        )

    def test_a_wrong_shape_is_refused_with_its_reason(self) -> None:
        """The reason never holds what is in the file, which can be account data."""
        header = "date,reference,amount"
        for text, reason in (
            (b"", "empty file"),
            (b"\n,,\n", "empty file"),
            (header.encode(), "header only, no rows"),
            (b"date,ref,amount\na,b,c\n", f"the first line is not the header {header}"),
            (f"{header}\n\na,b,c\na,b\n".encode(), "line 4 has 2 columns; expected 3"),
            (f"{header}\nCaf\xe9,b,c\n".encode("latin-1"), "not UTF-8 text"),
            (f'{header}\na,"b,c\n'.encode(), "malformed CSV: unexpected end of data"),
        ):
            with self.subTest(reason):
                self.assertEqual(ingest.check_shape(text, HEADER), ([], reason))


class TestCommand(InboxTest):
    def command(self, *args: object, header: str = "date,reference,amount") -> Done:
        return run_program(
            SCRIPT, "--folder", self.inbox, "--db", self.db, "--header", header, *args
        )

    def test_a_dry_run_and_then_a_load(self) -> None:
        self.drop("1.csv")
        self.db = self.root / "ledger #1.db"
        counts = "1 new file(s) with 2 row(s), 0 seen, 0 held, 0 waiting\n"
        dry_run = (0, f"DRY RUN (nothing written): {counts}", "")
        self.assertEqual(self.command("--dry-run"), dry_run)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.command(), (0, f"LOADED: {counts}", ""))
        self.assertIn(" 0 new file(s) with 0 row(s), 1 seen,", self.command("--dry-run").out)

    def test_the_skill_shows_what_a_held_file_prints(self) -> None:
        self.drop("2026-03-02.csv")
        self.assertEqual(self.command().status, 0)
        self.drop("2026-03-03.csv", GOOD.replace("reference", "ref"))
        self.drop("2026-03-04.csv", OTHER)
        done = self.command()
        self.assertEqual((done.status, done.err), (1, ""))
        self.assertIn(f"```text\n{done.out}```", skill_text("drop-folder-ingestion"))
        self.assertEqual(
            self.command("--any-order").out.splitlines()[0][:24], "LOADED: 1 new file(s) wi"
        )

    def test_wrong_usage_exits_2(self) -> None:
        message = "error: --header must name at least one column\n"
        self.assertEqual(self.command(header=" , "), (2, "", message))
        self.inbox = self.root / "gone"
        self.assertEqual(self.command(), (2, "", f"error: not a folder: {self.inbox}\n"))

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_folder_that_cannot_be_read_exits_2(self) -> None:
        self.inbox.chmod(0)
        self.addCleanup(self.inbox.chmod, 0o700)
        message = f"error: [Errno 13] Permission denied: '{self.inbox}'\n"
        self.assertEqual(self.command(), (2, "", message))

    def test_a_ledger_that_cannot_be_used_exits_2(self) -> None:
        self.drop("1.csv")
        self.db = self.write("notes.db", "This is no database. " * 100)
        for option in ("--any-order", "--dry-run"):
            message = f"error: {self.db}: file is not a database\n"
            self.assertEqual(self.command(option), (2, "", message))

    def test_a_dry_run_cannot_write_to_the_ledger(self) -> None:
        self.ingest()
        reader = ingest.open_ledger(self.db, dry_run=True)
        with contextlib.closing(reader), self.assertRaisesRegex(sqlite3.Error, "readonly"):
            reader.execute("DELETE FROM ingested_files")

    def test_a_dry_run_does_not_guess_when_the_ledger_is_locked(self) -> None:
        self.drop("1.csv")
        self.ingest()
        self.conn.execute("BEGIN EXCLUSIVE")
        reader = ingest.open_ledger(self.db, dry_run=True)
        with contextlib.closing(reader), self.assertRaisesRegex(sqlite3.Error, "locked"):
            reader.execute("PRAGMA busy_timeout = 0")
            ingest.run(self.inbox, reader, HEADER, dry_run=True)


if __name__ == "__main__":
    unittest.main()
