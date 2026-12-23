"""The code that a skill shows in its text, where the skill ships no example file."""

from __future__ import annotations

import fcntl
import os
import re
import unittest
from typing import Any

from helpers import FolderTest, skill_text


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


if __name__ == "__main__":
    unittest.main()
