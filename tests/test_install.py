"""The installer, run by the system's own Bash, with a made-up home folder."""

from __future__ import annotations

import os
import unittest
from collections.abc import Mapping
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

    def install(
        self, *args: object, script: Path = INSTALL, env: Mapping[str, str] | None = None
    ) -> Done:
        return run_program("/bin/bash", script, *args, env={"HOME": str(self.home), **(env or {})})

    def installed(self, folder: Path) -> list[str]:
        """Return the names in a folder; none when there is no such folder."""
        return sorted(path.name for path in folder.glob("*"))

    def checkout(self) -> Path:
        """Make a small checkout with one skill, and return its installer."""
        self.write("repo/skills/demo/SKILL.md", "")
        return self.write("repo/scripts/install.sh", INSTALL.read_bytes())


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
        script = INSTALL.relative_to(ROOT)
        done = self.install("--dry-run", script=script, env={"CDPATH": ".:/"})
        self.assertEqual((done.status, done.err), (0, ""))

    def test_a_link_to_it_installs_the_skills_of_its_own_checkout(self) -> None:
        """Run from ~/.claude/bin, it used to take ~/.claude for the checkout."""
        self.write("home/.claude/skills/mine/SKILL.md", "Mine.")
        (self.home / ".claude/bin").mkdir()
        to_script, to_link, to_folder = (
            self.home / ".claude" / name for name in ("bin/install.sh", "bin/again.sh", "scripts")
        )
        to_script.symlink_to(self.checkout())
        to_link.symlink_to("install.sh")
        to_folder.symlink_to(self.root / "repo/scripts")
        for script in (to_script, to_link, to_folder / "install.sh"):
            with self.subTest(script.name):
                dest = self.dest / script.parent.name / script.name
                self.assertEqual(self.install("--dest", dest, script=script).status, 0)
                self.assertEqual(self.installed(dest / "skills"), ["demo"])

    def test_two_installers_at_the_same_time_leave_the_checkout_alone(self) -> None:
        """The other one puts its link back right after this one has removed it."""
        script, link = self.checkout(), self.dest / "skills/demo"
        self.assertEqual(self.install("--dest", self.dest, script=script).status, 0)
        skill = self.root / "repo/skills/demo"
        fake = self.write("bin/rm", f"#!/bin/sh\n/bin/rm '{link}'\n/bin/ln -s '{skill}' '{link}'\n")
        fake.chmod(0o755)
        path = f"{fake.parent}:{os.environ['PATH']}"
        done = self.install("--dest", self.dest, script=script, env={"PATH": path})
        self.assertEqual(done.status, 1)
        self.assertEqual(self.installed(skill), ["SKILL.md"])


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

    def assert_no_folder(self, folder: Path, *options: object) -> None:
        """Say that this folder cannot be used, in a dry run as well, and leave all as it is."""
        before = sorted(self.root.rglob("*"))
        message = "cannot install here, because this is not a folder that you can write to"
        for more in ((), ("--dry-run",)):
            done = self.install(*options, "--with-agents", *more)
            self.assertEqual(done, (1, "", f"error: {message}: {folder}\n"))
            self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_a_link_to_nothing_in_the_place_of_a_folder(self) -> None:
        path = self.dest / "skills"
        path.parent.mkdir()
        path.symlink_to("gone")
        self.assert_no_folder(path, "--dest", self.dest)

    def test_a_file_in_the_place_of_a_folder(self) -> None:
        for name in ("dest/agents", "other/skills", "file"):
            with self.subTest(name):
                path = self.write(name, "")
                path.chmod(0o700)
                base = path if name == "file" else path.parent
                self.assert_no_folder(path, "--dest", base)

    @unittest.skipIf(os.geteuid() == 0, "root writes everywhere")
    def test_a_folder_that_cannot_be_written_to(self) -> None:
        for name, mode in (("dest/agents", 0o500), ("other", 0o500), ("third", 0o600)):
            with self.subTest(name):
                folder = self.root / name
                folder.mkdir(parents=True)
                folder.chmod(mode)
                self.addCleanup(folder.chmod, 0o700)
                base = folder.parent if name == "dest/agents" else folder / "not/there/yet"
                self.assert_no_folder(folder, "--dest", base)

    def test_the_checkout_itself(self) -> None:
        script = self.checkout()
        repo = script.parents[1]
        message = f"error: these files would be installed over themselves: {repo / 'skills'}\n"
        self.assertEqual(self.install("--dest", repo, script=script), (1, "", message))
        self.assertTrue((repo / "skills/demo/SKILL.md").is_file())

    def test_a_checkout_without_the_skills_or_the_agents(self) -> None:
        script = self.checkout()
        (self.root / "repo/skills/demo/SKILL.md").unlink()
        done = self.install(script=script)
        message = f"error: no skills found in {self.root}/repo/skills\n"
        self.assertEqual(done, (1, "", message))
        done = self.install("--with-agents", script=self.checkout())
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
