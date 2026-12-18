"""Tests for the runnable reference examples that ship inside skill folders."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS = REPO_ROOT / "skills"


def load_module(skill: str, file_name: str):
    path = SKILLS / skill / "examples" / file_name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


switch_gate = load_module("switch-gated-go-live", "switch_gate.py")
check_landing = load_module("exact-head-approvals", "check_landing.py")
ingest = load_module("drop-folder-ingestion", "ingest.py")

APPROVAL = dict(approved_by="R. Okafor", approved_on="2026-03-02", evidence_ref="runs/dry-run.txt",
                undo_ref="runbooks/void.md", first_run_limit=2)


class SwitchGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        switch_gate.init(self.conn)
        self.sent: list[object] = []

    def write(self, item: object) -> object:
        self.sent.append(item)
        return item

    def test_unknown_switch_and_missing_table_read_as_off(self) -> None:
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.create"))
        self.assertFalse(switch_gate.is_on(sqlite3.connect(":memory:"), "invoice.create"))

    def test_turn_on_refuses_an_incomplete_approval(self) -> None:
        for field, bad in (("approved_by", ""), ("undo_ref", " "), ("evidence_ref", ""), ("approved_on", "March 2"), ("first_run_limit", 0)):
            with self.subTest(field=field), self.assertRaises(switch_gate.Refused):
                switch_gate.turn_on(self.conn, "invoice.create", **{**APPROVAL, field: bad})
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.create"))

    def test_cli_status_reads_an_unrecorded_path_as_off(self) -> None:
        script = SKILLS / "switch-gated-go-live" / "examples" / "switch_gate.py"
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "gate.db")
            base = [sys.executable, str(script), "--db", db]
            on = subprocess.run([*base, "on", "invoice.create", "--by", "R. Okafor", "--date", "2026-03-02",
                                 "--evidence", "runs/dry-run.txt", "--undo", "runbooks/void.md",
                                 "--first-run-limit", "5"], capture_output=True, text=True, check=False)
            self.assertEqual(on.returncode, 0, on.stderr)
            out = subprocess.run([*base, "status", "invoice.create", "invoice.email"],
                                 capture_output=True, text=True, check=False)
        self.assertEqual(out.stdout.splitlines(), ["ON   invoice.create  (approved by R. Okafor on 2026-03-02)",
                                                   "off  invoice.email"])

    def test_switch_is_per_write_path(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **APPROVAL)
        self.assertTrue(switch_gate.is_on(self.conn, "invoice.create"))
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.email"))

    def test_off_switch_writes_nothing(self) -> None:
        report = switch_gate.guarded_write(self.conn, "invoice.create", [1, 2, 3], self.write, lambda i, r: True)
        self.assertEqual(self.sent, [])
        self.assertEqual(report["switch_off"], 3)

    def test_guarded_write_fails_closed_when_table_is_missing(self) -> None:
        report = switch_gate.guarded_write(sqlite3.connect(":memory:"), "invoice.create", [1, 2], self.write,
                                           lambda i, r: True)
        self.assertEqual(self.sent, [])
        self.assertEqual(report["switch_off"], 2)

    def test_first_live_run_stops_at_the_limit_and_later_runs_do_not(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **APPROVAL)
        first = switch_gate.guarded_write(self.conn, "invoice.create", [1, 2, 3, 4], self.write, lambda i, r: True)
        self.assertEqual((first["written"], first["over_first_run_limit"]), (2, 2))
        second = switch_gate.guarded_write(self.conn, "invoice.create", [3, 4, 5], self.write, lambda i, r: True)
        self.assertEqual(second["written"], 3)

    def test_turning_off_mid_run_stops_the_rest(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **{**APPROVAL, "first_run_limit": 10})

        def write_then_trip(item: object) -> object:
            self.sent.append(item)
            if item == 2:
                switch_gate.turn_off(self.conn, "invoice.create", actor="on-call", reason="stop")
            return item

        report = switch_gate.guarded_write(self.conn, "invoice.create", [1, 2, 3, 4], write_then_trip, lambda i, r: True)
        self.assertEqual(self.sent, [1, 2])
        self.assertEqual((report["written"], report["switch_off"]), (2, 2))

    def test_failed_read_back_turns_the_switch_off_and_leaves_an_event(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **{**APPROVAL, "first_run_limit": 10})
        report = switch_gate.guarded_write(self.conn, "invoice.create", [1, 2, 3], self.write, lambda i, r: i != 2)
        self.assertEqual((report["written"], report["read_back_failed"], report["switch_off"]), (1, 1, 1))
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.create"))
        actions = [row[0] for row in self.conn.execute("SELECT action FROM write_switch_events ORDER BY id")]
        self.assertEqual(actions, ["on", "off"])

    def test_transient_db_read_error_fails_closed_with_zero_writes(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **APPROVAL)

        class FlakyConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner
                self._failed_once = False

            def execute(self, *args: object, **kwargs: object):
                if not self._failed_once:
                    self._failed_once = True
                    raise sqlite3.OperationalError("database is temporarily locked")
                return self._inner.execute(*args, **kwargs)

            def __enter__(self):
                return self._inner.__enter__()

            def __exit__(self, *exc: object):
                return self._inner.__exit__(*exc)

        report = switch_gate.guarded_write(FlakyConn(self.conn), "invoice.create", [1, 2, 3, 4],
                                           self.write, lambda i, r: True)
        self.assertEqual(self.sent, [])
        self.assertEqual((report["written"], report["switch_off"]), (0, 4))

    def test_read_back_exception_turns_the_switch_off(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **{**APPROVAL, "first_run_limit": 10})

        def flaky_read_back(item: object, result: object) -> bool:
            if item == 2:
                raise TimeoutError("gateway timed out with Bearer sk_live_secret_123")
            return True

        report = switch_gate.guarded_write(self.conn, "invoice.create", [1, 2, 3], self.write, flaky_read_back)
        self.assertEqual((report["written"], report["read_back_failed"], report["switch_off"]), (1, 1, 1))
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.create"))
        last_event = self.conn.execute(
            "SELECT action, note FROM write_switch_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(last_event[0], "off")
        self.assertEqual(last_event[1], "read-back raised TimeoutError")
        self.assertNotIn("sk_live_secret_123", last_event[1])

    def test_event_log_failure_still_disables_switch(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **{**APPROVAL, "first_run_limit": 5})
        self.conn.execute("DROP TABLE write_switch_events")
        report = switch_gate.guarded_write(self.conn, "invoice.create", [1, 2, 3], self.write, lambda i, r: i != 2)
        self.assertEqual((report["written"], report["read_back_failed"], report["switch_off"]), (1, 1, 1))
        self.assertFalse(switch_gate.is_on(self.conn, "invoice.create"))

    def test_first_run_limit_holds_while_concurrent_verification_is_in_flight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "inflight.db")
            setup = sqlite3.connect(db)
            switch_gate.init(setup)
            switch_gate.turn_on(setup, "invoice.create", **APPROVAL)  # first_run_limit=2
            setup.close()

            in_verify = threading.Event()
            release_verify = threading.Event()
            sent: list[object] = []
            sent_lock = threading.Lock()
            reports: dict[str, dict[str, int]] = {}

            def record(item: object) -> object:
                with sent_lock:
                    sent.append(item)
                return item

            def worker_a() -> None:
                conn = sqlite3.connect(db, timeout=5.0)
                def slow_read_back(item: object, result: object) -> bool:
                    in_verify.set()
                    release_verify.wait(timeout=5.0)
                    return True
                reports["a"] = switch_gate.guarded_write(conn, "invoice.create", [1], record, slow_read_back)
                conn.close()

            t_a = threading.Thread(target=worker_a)
            t_a.start()
            self.assertTrue(in_verify.wait(timeout=5.0))

            # Worker B consumes slot 2 and finishes while Worker A is still verifying slot 1.
            conn_b = sqlite3.connect(db, timeout=5.0)
            reports["b"] = switch_gate.guarded_write(conn_b, "invoice.create", [2, 3], record, lambda i, r: True)
            conn_b.close()

            # Worker C enters AFTER Worker B finished, while Worker A's verification is still in flight.
            conn_c = sqlite3.connect(db, timeout=5.0)
            reports["c"] = switch_gate.guarded_write(conn_c, "invoice.create", [4, 5, 6, 7], record, lambda i, r: True)
            conn_c.close()

            release_verify.set()
            t_a.join(timeout=5.0)

            # Once all first-run verifications complete cleanly, a subsequent run is unrestricted.
            conn_d = sqlite3.connect(db, timeout=5.0)
            reports["d"] = switch_gate.guarded_write(conn_d, "invoice.create", [8, 9, 10], record, lambda i, r: True)
            conn_d.close()

        self.assertEqual(reports["a"]["written"], 1)
        self.assertEqual((reports["b"]["written"], reports["b"]["over_first_run_limit"]), (1, 1))
        self.assertEqual((reports["c"]["written"], reports["c"]["over_first_run_limit"]), (0, 4))
        self.assertEqual(reports["d"]["written"], 3)

    def test_turn_on_refuses_reapproval_while_prior_write_is_in_flight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "reapprove.db")
            setup = sqlite3.connect(db)
            switch_gate.init(setup)
            switch_gate.turn_on(setup, "invoice.create", **APPROVAL)
            setup.close()

            in_verify = threading.Event()
            release_verify = threading.Event()
            sent: list[object] = []

            def worker_old() -> None:
                conn = sqlite3.connect(db, timeout=5.0)
                def hold(item: object, result: object) -> bool:
                    in_verify.set()
                    release_verify.wait(timeout=5.0)
                    return True
                switch_gate.guarded_write(conn, "invoice.create", [1], lambda x: sent.append(x) or x, hold)
                conn.close()

            t = threading.Thread(target=worker_old)
            t.start()
            self.assertTrue(in_verify.wait(timeout=5.0))

            # Turning off stops new writes, and re-enabling is refused until the in-flight worker finishes.
            op = sqlite3.connect(db, timeout=5.0)
            switch_gate.turn_off(op, "invoice.create", actor="on-call", reason="reset")
            with self.assertRaises(switch_gate.Refused):
                switch_gate.turn_on(op, "invoice.create", **{**APPROVAL, "first_run_limit": 1})
            release_verify.set()
            t.join(timeout=5.0)

            # Once drained, re-approval succeeds and strictly enforces its fresh first_run_limit of 1.
            switch_gate.turn_on(op, "invoice.create", **{**APPROVAL, "first_run_limit": 1})
            rep = switch_gate.guarded_write(op, "invoice.create", [2, 3, 4], lambda x: sent.append(x) or x, lambda i, r: True)
            op.close()

        self.assertEqual((rep["written"], rep["over_first_run_limit"]), (1, 2))

    def test_failed_write_callback_disables_switch_and_never_promotes_live_runs(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **{**APPROVAL, "first_run_limit": 1})

        def boom(item: object) -> object:
            raise RuntimeError("api_key=sk_live_secret_999 failed")

        with self.assertRaises(RuntimeError):
            switch_gate.guarded_write(self.conn, "invoice.create", [1], boom, lambda i, r: True)

        self.assertFalse(switch_gate.is_on(self.conn, "invoice.create"))
        row = self.conn.execute(
            "SELECT enabled, live_runs, first_run_verified, in_flight_writes, first_run_workers "
            "FROM write_switches WHERE switch_key = ?",
            ("invoice.create",),
        ).fetchone()
        self.assertEqual(row, (0, 0, 0, 0, 0))
        note = self.conn.execute(
            "SELECT note FROM write_switch_events ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        self.assertEqual(note, "write raised RuntimeError")
        self.assertNotIn("sk_live_secret_999", note)
        next_rep = switch_gate.guarded_write(self.conn, "invoice.create", [2, 3, 4, 5, 6], self.write, lambda i, r: True)
        self.assertEqual((next_rep["written"], next_rep["switch_off"]), (0, 5))

    def test_stale_activation_shutdown_cannot_disable_newer_approval(self) -> None:
        switch_gate.turn_on(self.conn, "invoice.create", **APPROVAL)
        old_id = self.conn.execute(
            "SELECT activation_id FROM write_switches WHERE switch_key = ?", ("invoice.create",)
        ).fetchone()[0]
        switch_gate.turn_off(self.conn, "invoice.create", actor="on-call", reason="reset")
        switch_gate.turn_on(self.conn, "invoice.create", **APPROVAL)
        switch_gate._turn_off_activation(
            self.conn, "invoice.create", activation_id=old_id, actor="guarded_write", reason="stale fail"
        )
        self.assertTrue(switch_gate.is_on(self.conn, "invoice.create"))

    def test_concurrent_first_runs_share_the_first_run_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "concurrent.db")
            setup = sqlite3.connect(db)
            switch_gate.init(setup)
            switch_gate.turn_on(setup, "invoice.create", **APPROVAL)
            setup.close()

            barrier = threading.Barrier(2)
            sent: list[object] = []
            sent_lock = threading.Lock()
            reports: list[dict[str, int]] = []
            errors: list[Exception] = []

            def worker(batch: list[int]) -> None:
                try:
                    conn = sqlite3.connect(db, timeout=5.0)
                    barrier.wait()

                    def record(item: object) -> object:
                        with sent_lock:
                            sent.append(item)
                        return item

                    rep = switch_gate.guarded_write(
                        conn, "invoice.create", batch, record, lambda i, r: (time.sleep(0.03), True)[1]
                    )
                    with sent_lock:
                        reports.append(rep)
                    conn.close()
                except Exception as exc:
                    with sent_lock:
                        errors.append(exc)

            t1 = threading.Thread(target=worker, args=([1, 2, 3, 4],))
            t2 = threading.Thread(target=worker, args=([5, 6, 7, 8],))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(sent), 2)
        self.assertEqual(sum(r["written"] for r in reports), 2)
        self.assertEqual(sum(r["over_first_run_limit"] for r in reports), 6)


HEAD = "a" * 40
SCOPE = "invoice export fix"
NOW = dt.datetime(2026, 3, 2, 12, 0, tzinfo=dt.timezone.utc)


def landing(**changes: object) -> dict:
    records = {
        "approval": {"commit": HEAD, "approved_by": "R. Okafor",
                     "approved_at": "2026-03-02T11:30:00+00:00", "scope": SCOPE},
        "review": {"commit": HEAD, "verdict": "SHIP", "must_fix": 0},
        "tests": {"commit": HEAD, "status": "green"},
        "lock": {"commit": HEAD, "owner": "session-b", "expires_at": "2026-03-02T12:10:00+00:00"},
    }
    for dotted, value in changes.items():
        record, key = dotted.split("__")
        records[record][key] = value
    return records


def problems(head: str = HEAD, expected_scope: str = SCOPE, **changes: object) -> list[str]:
    return check_landing.check(head, "session-b", expected_scope=expected_scope, now=NOW, **landing(**changes))


class CheckLandingTests(unittest.TestCase):
    def test_matching_records_are_clear_to_land(self) -> None:
        self.assertEqual(problems(), [])

    def test_a_moved_head_voids_approval_review_tests_and_lock(self) -> None:
        found = problems(head="b" * 40)
        self.assertEqual(len(found), 4)
        self.assertTrue(all("head moved" in p for p in found))

    def test_short_ids_and_branch_names_do_not_count(self) -> None:
        self.assertTrue(any("full commit id" in p for p in problems(approval__commit="aaaaaaa")))
        self.assertTrue(any("full commit id" in p for p in problems(lock__commit="aaaaaaa")))
        self.assertTrue(any("full 40-character" in p for p in problems(head="main")))

    def test_trailing_newline_in_head_or_record_commit_is_refused(self) -> None:
        self.assertTrue(any("full 40-character" in p for p in problems(head=HEAD + "\n")))
        for field in ("approval__commit", "review__commit", "tests__commit", "lock__commit"):
            with self.subTest(field=field):
                self.assertEqual(len(problems(**{field: HEAD + "\n"})), 1)

    def test_each_single_fault_is_refused(self) -> None:
        cases = {
            "approval__approved_by": " ",
            "approval__approved_at": "2026-02-27T11:30:00+00:00",
            "approval__scope": "unrelated docs typo",
            "review__verdict": "FIX THEN SHIP",
            "review__must_fix": 1,
            "tests__status": "red",
            "lock__commit": "b" * 40,
            "lock__owner": "session-a",
            "lock__expires_at": "2026-03-02T11:59:00+00:00",
        }
        for dotted, value in cases.items():
            with self.subTest(case=dotted):
                self.assertEqual(len(problems(**{dotted: value})), 1)

    def test_null_approver_missing_scope_bool_must_fix_and_empty_owner_are_refused(self) -> None:
        self.assertEqual(len(problems(approval__approved_by=None)), 1)
        self.assertEqual(len(problems(approval__approved_by=123)), 1)
        self.assertEqual(len(problems(approval__scope=None)), 1)
        self.assertEqual(len(problems(approval__scope=" ")), 1)
        self.assertEqual(len(problems(expected_scope="")), 1)
        self.assertEqual(len(problems(review__must_fix=False)), 1)
        self.assertEqual(len(check_landing.check(HEAD, "", expected_scope=SCOPE, now=NOW, **landing(lock__owner=""))), 1)

    def test_cli_refuses_when_a_record_file_is_missing(self) -> None:
        script = SKILLS / "exact-head-approvals" / "examples" / "check_landing.py"
        out = subprocess.run([sys.executable, str(script), "--head", HEAD, "--owner", "session-b", "--scope", SCOPE,
                              "--approval", "none.json", "--review", "none.json", "--tests", "none.json",
                              "--lock", "none.json"],
                             capture_output=True, text=True, check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("REFUSED", out.stdout)


HEADER = ["date", "reference", "amount"]
GOOD = "date,reference,amount\n2026-03-01,INV-1001,120.00\n2026-03-01,INV-1002,75.50\n"


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.conn = sqlite3.connect(":memory:")

    def drop(self, name: str, text: str) -> None:
        (self.folder / name).write_text(text, encoding="utf-8")

    def run_ingest(self, **kwargs: object) -> dict:
        return ingest.run(self.folder, self.conn, HEADER, **{"dry_run": False, **kwargs})

    def count(self, table: str) -> int:
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_dry_run_counts_and_writes_nothing(self) -> None:
        self.drop("2026-03-01.csv", GOOD)
        counts = self.run_ingest(dry_run=True)
        self.assertEqual((counts["new"], counts["rows"]), (1, 2))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0], 0)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["2026-03-01.csv"])

    def test_a_file_is_loaded_once_even_when_renamed(self) -> None:
        self.drop("2026-03-01.csv", GOOD)
        self.assertEqual(self.run_ingest()["new"], 1)
        self.drop("copy of 2026-03-01.csv", GOOD)
        again = self.run_ingest()
        self.assertEqual((again["new"], again["seen"]), (0, 2))
        self.assertEqual(self.count("ingested_rows"), 2)

    def test_wrong_shapes_are_held_whole(self) -> None:
        shapes = {
            "wrong header": "date,ref,amount\n2026-03-01,INV-1,1.00\n",
            "ragged row": GOOD + "2026-03-01,INV-1003\n",
            "header only": "date,reference,amount\n",
            "empty": "",
        }
        for label, text in shapes.items():
            with self.subTest(shape=label):
                rows, reason = ingest.check_shape(text.encode("utf-8"), HEADER)
                self.assertEqual(rows, [])
                self.assertTrue(reason)
        self.drop("2026-03-02.csv", shapes["ragged row"])
        self.assertEqual(self.run_ingest()["held"], 1)
        self.assertEqual(self.count("ingested_rows"), 0)

    def test_later_files_wait_for_a_held_one_unless_order_is_free(self) -> None:
        self.drop("2026-03-01.csv", "bad,header\n1,2\n")
        self.drop("2026-03-02.csv", GOOD)
        strict = self.run_ingest()
        self.assertEqual((strict["held"], strict["waiting"], strict["new"]), (1, 1, 0))
        free = self.run_ingest(strict_order=False)
        self.assertEqual((free["held"], free["new"]), (1, 1))

    def test_a_file_still_being_written_is_held(self) -> None:
        self.drop("2026-03-01.csv", GOOD)
        self.assertEqual(self.run_ingest(settle_seconds=3600)["held"], 1)

    def test_cli_exit_code_reports_a_held_file(self) -> None:
        self.drop("2026-03-01.csv", "bad\n1\n")
        script = SKILLS / "drop-folder-ingestion" / "examples" / "ingest.py"
        out = subprocess.run([sys.executable, str(script), "--folder", str(self.folder), "--db",
                              str(self.folder / "ledger.db"), "--header", "date,reference,amount", "--dry-run"],
                             capture_output=True, text=True, check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("DRY RUN (nothing written)", out.stdout)
        self.assertFalse((self.folder / "ledger.db").exists())

    def test_quoted_commas_are_preserved_losslessly_in_payload(self) -> None:
        self.drop("2026-03-01.csv", 'date,reference,amount\n2026-03-01,"INV-1, part A",120.00\n')
        self.assertEqual(self.run_ingest()["new"], 1)
        raw = self.conn.execute("SELECT payload FROM ingested_rows").fetchone()[0]
        self.assertEqual(json.loads(raw), ["2026-03-01", "INV-1, part A", "120.00"])

    def test_cli_empty_header_exits_two_and_dry_run_handles_uri_chars(self) -> None:
        script = SKILLS / "drop-folder-ingestion" / "examples" / "ingest.py"
        bad = subprocess.run([sys.executable, str(script), "--folder", str(self.folder), "--db",
                              str(self.folder / "ledger.db"), "--header", " , "],
                             capture_output=True, text=True, check=False)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("at least one column", bad.stderr)
        tricky_db = self.folder / "ledger #1.db"
        sqlite3.connect(tricky_db).close()
        self.drop("2026-03-01.csv", GOOD)
        out = subprocess.run([sys.executable, str(script), "--folder", str(self.folder), "--db", str(tricky_db),
                              "--header", "date,reference,amount", "--dry-run"],
                             capture_output=True, text=True, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("1 new file(s)", out.stdout)

    def test_duplicate_identical_files_in_one_batch_load_once(self) -> None:
        self.drop("2026-03-01a.csv", GOOD)
        self.drop("2026-03-01b.csv", GOOD)
        dry = self.run_ingest(dry_run=True)
        self.assertEqual((dry["new"], dry["seen"], dry["held"], dry["rows"]), (1, 1, 0, 2))
        live = self.run_ingest(dry_run=False)
        self.assertEqual((live["new"], live["seen"], live["held"], live["rows"]), (1, 1, 0, 2))
        self.assertEqual(self.count("ingested_files"), 1)
        self.assertEqual(self.count("ingested_rows"), 2)

    def test_unterminated_quoted_field_is_held_whole(self) -> None:
        broken = 'date,reference,amount\n2026-03-01,"INV-1001,120.00\n2026-03-01,INV-1002,75.50\n'
        rows, reason = ingest.check_shape(broken.encode("utf-8"), HEADER)
        self.assertEqual(rows, [])
        self.assertIn("malformed CSV", reason)
        self.drop("2026-03-01.csv", broken)
        counts = self.run_ingest()
        self.assertEqual((counts["new"], counts["held"]), (0, 1))
        self.assertEqual(self.count("ingested_rows"), 0)


if __name__ == "__main__":
    unittest.main()
