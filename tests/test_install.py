"""The installer, run by the system's own Bash, with a made-up home folder."""

from __future__ import annotations

import unittest
from pathlib import Path

from helpers import ROOT, Done, FolderTest, run_program

INSTALL = ROOT / "scripts" / "install.sh"
SKILLS = sorted(path.parent.name for path in ROOT.glob("skills/*/SKILL.md"))
AGENTS = sorted(path.name for path in ROOT.glob("agents/*.md"))
USAGE = "Usage: ./scripts/install.sh [options]\n"


class InstallTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        self.home, self.dest = self.root / "home", self.root / "dest"

    def install(self, *args: object, script: Path = INSTALL) -> Done:
        return run_program("/bin/bash", script, *args, env={"HOME": str(self.home)})

    def installed(self, folder: Path) -> list[str]:
        """Return the names in a folder; none when there is no such folder."""
        return sorted(path.name for path in folder.glob("*"))


class TestInstall(InstallTest):
    def test_links_follow_the_checkout_and_can_be_installed_again(self) -> None:
        for _ in range(2):
            done = self.install("--dest", self.dest, "--with-agents")
            self.assertEqual((done.status, done.err), (0, ""))
            last_line = f"done: 18 skill(s), 6 agent(s) (symlink -> {self.dest})"
            self.assertEqual(done.out.splitlines()[-1], last_line)
        self.assertEqual(self.installed(self.dest / "skills"), SKILLS)
        self.assertEqual(self.installed(self.dest / "agents"), AGENTS)
        for name in SKILLS:
            self.assertEqual((self.dest / "skills" / name).resolve(), ROOT / "skills" / name)
        for name in AGENTS:
            self.assertEqual((self.dest / "agents" / name).resolve(), ROOT / "agents" / name)

    def test_copies_stand_alone_and_replace_links(self) -> None:
        self.install("--dest", self.dest, "--with-agents")
        done = self.install("--dest", self.dest, "--with-agents", "--mode", "copy")
        self.assertEqual((done.status, done.err), (0, ""))
        self.assertEqual(self.installed(self.dest / "skills"), SKILLS)
        self.assertEqual([path for path in self.dest.rglob("*") if path.is_symlink()], [])
        for name in ("skills/safe-postgres-migrations/SKILL.md", "agents/scout.md"):
            self.assertEqual((self.dest / name).read_bytes(), (ROOT / name).read_bytes())

    def test_each_target_has_its_own_folder(self) -> None:
        for args, folder in (
            ((), self.home / ".claude"),
            (("--target", "claude"), self.home / ".claude"),
            (("--target", "agents"), self.home / ".agents"),
            (("--target", "project", "--dest", self.dest), self.dest / ".claude"),
        ):
            with self.subTest(args):
                self.assertEqual(self.install(*args).status, 0)
                self.assertEqual(self.installed(folder), ["skills"])
                self.assertEqual(self.installed(folder / "skills"), SKILLS)

    def test_a_dry_run_lists_every_step_and_changes_nothing(self) -> None:
        done = self.install("--dest", self.dest, "--with-agents", "--dry-run")
        self.assertEqual((done.status, done.err), (0, ""))
        *steps, last_line = done.out.splitlines()
        self.assertEqual(len(steps), 24)
        source, target = ROOT / "agents" / AGENTS[-1], self.dest / "agents" / AGENTS[-1]
        self.assertEqual(steps[-1], f"[dry-run] symlink {source} -> {target}")
        self.assertEqual(last_line, f"done: 18 skill(s), 6 agent(s) (symlink -> {self.dest})")
        self.assertFalse(self.dest.exists())

    def test_an_exported_cdpath_does_not_mislead_it(self) -> None:
        env = {"HOME": str(self.home), "CDPATH": ".:/"}
        done = run_program("/bin/bash", "scripts/install.sh", "--dry-run", env=env)
        self.assertEqual((done.status, done.err), (0, ""))


class TestRefusal(InstallTest):
    """A refused install changes nothing."""

    def test_a_destination_that_is_taken(self) -> None:
        mine = [self.write(f"dest/skills/{SKILLS[-1]}/SKILL.md", "Mine."), self.dest / "agents"]
        self.write(f"dest/agents/{AGENTS[0]}", "Mine as well.")
        for option in ("--dry-run", "--with-agents"):
            with self.subTest(option):
                done = self.install("--dest", self.dest, "--with-agents", option)
                self.assertEqual((done.status, done.out), (1, ""))
                taken = (self.dest / "skills" / SKILLS[-1], self.dest / "agents" / AGENTS[0])
                reason = "already exists and is not a symlink (move or remove it first)"
                lines = [f"error: destination {reason}: {path}" for path in taken]
                self.assertEqual(done.err.splitlines(), lines)
                self.assertEqual(self.installed(self.dest / "skills"), [SKILLS[-1]])
                self.assertEqual(mine[0].read_text(), "Mine.")

    def test_copies_that_are_there_already(self) -> None:
        self.assertEqual(self.install("--dest", self.dest, "--mode", "copy").status, 0)
        done = self.install("--dest", self.dest, "--mode", "copy")
        self.assertEqual((done.status, len(done.err.splitlines())), (1, len(SKILLS)))

    def test_a_file_in_the_place_of_a_folder(self) -> None:
        self.write("dest/agents", "")
        done = self.install("--dest", self.dest, "--with-agents")
        self.assertEqual((done.status, done.out), (1, ""))
        self.assertEqual(self.installed(self.dest / "skills"), [])

    def test_a_checkout_without_the_skills_or_the_agents(self) -> None:
        script = self.write("repo/scripts/install.sh", INSTALL.read_bytes())
        done = self.install(script=script)
        message = f"error: no skills found in {self.root}/repo/skills\n"
        self.assertEqual(done, (1, "", message))
        self.write("repo/skills/demo/SKILL.md", "")
        done = self.install("--with-agents", script=script)
        self.assertEqual(done, (1, "", f"error: no agents found in {self.root}/repo/agents\n"))
        self.assertFalse(self.home.exists())


class TestUsage(InstallTest):
    def test_help(self) -> None:
        for option in ("-h", "--help"):
            done = self.install(option)
            self.assertEqual((done.status, done.err), (0, ""))
            self.assertTrue(done.out.startswith(USAGE))

    def test_wrong_usage_exits_2_and_installs_nothing(self) -> None:
        for args, message in (
            (("--target",), "--target requires a value"),
            (("--dest", ""), "--dest requires a value"),
            (("--dest", "--dry-run"), "--dest requires a value"),
            (("--mode", "hardlink"), "--mode must be 'symlink' or 'copy', got 'hardlink'"),
            (("--target", "x"), "--target must be 'claude', 'agents', or 'project', got 'x'"),
            (("--target", "project"), "--target project requires --dest <repo-path>"),
        ):
            with self.subTest(args):
                self.assertEqual(self.install(*args), (2, "", f"error: {message}\n"))
        done = self.install("--force")
        self.assertEqual((done.status, done.out), (2, ""))
        self.assertTrue(done.err.startswith(f"error: unknown option: --force\n{USAGE}"))
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    unittest.main()
