"""The code that a skill shows in its text, where the skill ships no example file."""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import unittest
from typing import Any

from helpers import FolderTest, skill_text

Rows = list[tuple[Any, ...]]


class TestAdvisoryLock(FolderTest):
    """The lock of the two-layer-agent-orchestration skill."""

    def setUp(self) -> None:
        super().setUp()
        text = skill_text("two-layer-agent-orchestration")
        (shown,) = re.findall(r"```python\n(.*?)```", text, re.DOTALL)
        names: dict[str, Any] = {}
        exec(shown, names)
        self.advisory_lock = names["advisory_lock"]
        self.path = self.root / "locks" / "merge.lock"

    def is_free(self) -> bool:
        with self.path.open("a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def test_a_worker_that_was_forked_inside_does_not_keep_the_lock(self) -> None:
        waits_for, held_open = os.pipe()
        with self.advisory_lock(self.path):
            self.assertFalse(self.is_free())
            worker = os.fork()
            if worker == 0:
                os.close(held_open)
                os.read(waits_for, 1)  # returns when the test closes the other end
                os._exit(0)
        self.addCleanup(os.waitpid, worker, 0)
        self.addCleanup(os.close, held_open)
        self.addCleanup(os.close, waits_for)
        self.assertTrue(self.is_free())


class TestRedaction(unittest.TestCase):
    """The check on what a run may say, in the production-job-observability skill."""

    def setUp(self) -> None:
        shown = re.findall(r"!~ '(.+?)'\)", skill_text("production-job-observability"))
        self.assertEqual(len(shown), 2)
        (pattern,) = set(shown)  # one for a run and its steps
        self.pattern: re.Pattern[str] = re.compile(
            pattern.replace(r"\m", r"\b")
        )  # Postgres: a word starts here

    def test_money_and_tokens_are_refused(self) -> None:
        old, new = "A1" * 18, "15368_eyJhbGciOiJSUzI1NiJ9.e30.c2ln"  # new in 2026
        for text in (
            *("paid $1,250", "€5", "key sk-abc", "keysk-ant-1", "github_pat_1", "xoxb-1"),
            *(f"token gh{kind}_{old}" for kind in "oprsu"),
            *(f"https://x-access-token:ghs_{new}@github.com", f"cut short: ghs_{new[:7]}"),
            f"token%3Dghs_{new}",
            rf"a line\nghp_{old}",
        ):
            with self.subTest(text):
                self.assertRegex(text, self.pattern)

    def test_plain_words_are_taken(self) -> None:
        for text in ("disk-full", "1,250 rows", "highs_and_lows", "weighs_approximately_10"):
            with self.subTest(text):
                self.assertNotRegex(text, self.pattern)


class TestDailyScan(unittest.TestCase):
    """The two queries of the idempotent-external-writes skill."""

    def scan(self, writes: Rows, records: Rows) -> tuple[Rows, Rows]:
        """List the keys without exactly one record, and the records with two keys.

        A write is a key and the record it was confirmed with; a record is an id and a reference.
        """
        blocks = re.findall(
            r"```sql\n(.*?)```", skill_text("idempotent-external-writes"), re.DOTALL
        )
        (keys, twice, _) = blocks[1].split(";")
        store = sqlite3.connect(":memory:")
        self.addCleanup(store.close)
        store.executescript(
            "CREATE TABLE remote_records (external_id, reference);"
            "CREATE TABLE external_writes (idempotency_key, external_id, target_system, step_name,"
            " status DEFAULT 'confirmed')"
        )
        store.executemany("INSERT INTO remote_records VALUES (?, ?)", records)
        store.executemany(
            "INSERT INTO external_writes VALUES (?, ?, 'books', 'create', 'confirmed')", writes
        )
        return store.execute(keys).fetchall(), store.execute(twice).fetchall()

    def test_what_is_listed(self) -> None:
        ours, by_hand = ("1", "SO-1"), ("9", None)
        for day, writes, records, keys, twice in (
            ("a clean day", [("SO-1", "1")], [ours], [], []),
            ("a lost write", [("SO-1", "1")], [], [("SO-1", 0)], []),
            ("a duplicate", [("SO-1", "1")], [ours, ("2", "SO-1")], [("SO-1", 2)], []),
            ("a record made by hand", [("SO-1", "9")], [by_hand], [], []),
            (
                "one made by hand for two keys",
                [("SO-1", "9"), ("SO-2", "9")],
                [by_hand],
                [],
                [("books", "create", "9", 2)],
            ),
            (
                "a key confirmed with the record of another",
                [("SO-1", "1"), ("SO-2", "1")],
                [ours],
                [("SO-2", 0)],
                [("books", "create", "1", 2)],
            ),
        ):
            with self.subTest(day):
                self.assertEqual(self.scan(writes, records), (keys, twice))


if __name__ == "__main__":
    unittest.main()
