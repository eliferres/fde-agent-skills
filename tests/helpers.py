"""What the tests share: the scripts under test, and one way to run them as a program."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

sys.path.append(str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.extend(map(str, Path(__file__).resolve().parents[1].glob("skills/*/examples")))

import check_landing
import ingest
import switch_gate
import validate

__all__ = [
    "ROOT",
    "Done",
    "FolderTest",
    "check_landing",
    "ingest",
    "run_program",
    "skill_text",
    "switch_gate",
    "validate",
]

ROOT = Path(__file__).resolve().parents[1]


class Done(NamedTuple):
    """How a program ended."""

    status: int
    out: str
    err: str


def run_program(*command: object, cwd: Path = ROOT, env: Mapping[str, str] | None = None) -> Done:
    """Run a program to its end. A Python file runs under the Python that runs the tests."""
    words = [str(word) for word in command]
    if words[0].endswith(".py"):
        words.insert(0, sys.executable)
    done = subprocess.run(
        words,
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        env={**os.environ, **(env or {})},
    )
    return Done(done.returncode, done.stdout, done.stderr)


def skill_text(name: str) -> str:
    """Return the text of one skill."""
    return (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


class FolderTest(unittest.TestCase):
    """A test with an empty folder of its own."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def write(self, name: str, content: str | bytes) -> Path:
        """Write one file, and the folders above it."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path
