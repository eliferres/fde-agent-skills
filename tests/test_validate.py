"""The validator, on small made-up repositories and on this one."""

from __future__ import annotations

import contextlib
import io
import json
import os
import time
import unittest

from helpers import ROOT, FolderTest, run_program, validate

SKILL = "skills/demo-skill/SKILL.md"
AGENT = "agents/checker.md"
EXAMPLE = "skills/demo-skill/examples/demo.py"

SECTIONS = "\n".join(f"{heading}\n\nText.\n" for heading in validate.REQUIRED_SECTIONS)
DESCRIPTION = "Use when testing the validator on a small fixture."
GOOD_SKILL = f'---\nname: demo-skill\ndescription: "{DESCRIPTION}"\n---\n\n{SECTIONS}'
GOOD_AGENT = (
    '---\nname: checker\ndescription: "Read-only checker used as a fixture."\n'
    "tools: Read\n---\n\nBody.\n"
)
TOKEN = "ghp_" + "A" * 24


class RepositoryTest(FolderTest):
    """A test on a repository that holds one good skill."""

    def setUp(self) -> None:
        super().setUp()
        self.write(SKILL, GOOD_SKILL)

    def findings(self) -> list[tuple[str, str, int]]:
        """Validate, and return the rule, the file and the line of each finding."""
        return [(f.rule, f.path, f.line) for f in validate.validate_repo(self.root).findings]

    def rules_for(self, added: str) -> list[str]:
        """Return the rules that the good skill breaks with some text added at its end."""
        self.write(SKILL, f"{GOOD_SKILL}\n{added}\n")
        return [rule for rule, _, _ in self.findings()]

    def fields(self, frontmatter: str) -> list[tuple[str, str, int]]:
        """Return what is wrong with a skill that opens with these fields."""
        self.write(SKILL, f"---\n{frontmatter}\n---\n{SECTIONS}")
        return self.findings()


class TestThisRepository(unittest.TestCase):
    def test_it_passes_and_holds_what_the_readme_counts(self) -> None:
        report = validate.validate_repo(ROOT)
        self.assertEqual(report.findings, [])
        counts = (report.skills_checked, report.agents_checked, report.examples_checked)
        self.assertEqual(counts, (18, 6, 3))


class TestFrontmatter(RepositoryTest):
    def test_the_ways_to_write_a_value(self) -> None:
        for description in (
            f'"{DESCRIPTION}"',
            f"'{DESCRIPTION}'",
            DESCRIPTION,
            f'"{DESCRIPTION}: with a colon"  # and a comment',
            r'"Use when a \"quoted\" word, a \x74ab or \u00e9 is in the text."',
            "'Use when it''s in single quotes, with a colon: here.'",
            f">\n  {DESCRIPTION}\n  It goes on: here.",
            f"{DESCRIPTION}\n  It goes on here.\n\n  And here.",
            f"\n  {DESCRIPTION}\n  It goes on here.",
            f"{DESCRIPTION}\n  It goes on here.  # and a comment",
            f">2-  # and a comment\n      {DESCRIPTION}\n  It goes on here.",
            f"|\n  {DESCRIPTION}\n  # This is text: it stands under the text.\n # a comment\n",
        ):
            with self.subTest(description):
                self.assertEqual(self.fields(f"name: demo-skill\ndescription: {description}"), [])

    def test_a_nested_field_is_not_one_of_the_skill(self) -> None:
        for nested in (
            "name: other",
            "# a comment\n  name: other",
            "notes: >\n    Any text: this one too.\n  tags:\n    - one",
        ):
            fields = f"name: demo-skill\nmetadata:\n  {nested}\ndescription: {DESCRIPTION}"
            self.assertEqual(self.fields(fields), [])

    def test_comments_and_blank_lines_are_left_out(self) -> None:
        fields = f"# a comment\n\nname : demo-skill  # the folder\n  \ndescription: {DESCRIPTION}"
        self.assertEqual(self.fields(fields), [])

    def test_what_yaml_cannot_read_is_malformed_on_that_line(self) -> None:
        for description, line in (
            ("Use when testing: the validator on a fixture.", 3),
            (f'"{DESCRIPTION}', 3),
            (r'"Use when a name matches \d+ on a small fixture."', 3),
            (f"`code` {DESCRIPTION}", 3),
            (f"*{DESCRIPTION}*", 3),
            (f"- {DESCRIPTION}", 3),
            (f"> {DESCRIPTION}", 3),
            (f"\t{DESCRIPTION}", 3),
            (f"{DESCRIPTION}\tMore.", 3),
            (f"{DESCRIPTION}\n- a list item", 4),
            (f'"{DESCRIPTION}"\n  More text.', 4),
            (f"[Read]\n  {DESCRIPTION}", 4),
            (f"{DESCRIPTION}\n  It goes on: here.", 4),
            (f"\n  {DESCRIPTION}\n  It goes on here:", 5),
            (f">\n\t{DESCRIPTION}", 4),
            (f"{DESCRIPTION}\ntools: [Read, Grep", 4),
            (f"{DESCRIPTION}  # a comment\n  More text.", 4),
            (f"{DESCRIPTION}\n  # a comment\n  More text.", 5),
            (f"{DESCRIPTION}\n  It goes on here.  # a comment\n  More text.", 5),
            (f">\n    {DESCRIPTION}\n  More text.", 5),
            (f">3\n  {DESCRIPTION}", 4),
            (f">\n  {DESCRIPTION}\n # a comment\n  More text.", 6),
            (f">--\n  {DESCRIPTION}", 3),
        ):
            with self.subTest(description):
                fields = f"name: demo-skill\ndescription: {description}"
                self.assertEqual(self.fields(fields), [("frontmatter-invalid", SKILL, line)])
        for start in ("name:demo-skill", "  indented text"):
            fields = f"{start}\ndescription: {DESCRIPTION}"
            self.assertEqual(self.fields(fields), [("frontmatter-invalid", SKILL, 2)])

    def test_a_file_without_frontmatter_is_malformed(self) -> None:
        for text in (SECTIONS, "", "---\nname: demo-skill\n", f"\n{GOOD_SKILL}"):
            with self.subTest(text[:20]):
                self.write(SKILL, text)
                self.assertEqual(self.findings(), [("frontmatter-invalid", SKILL, 1)])

    def test_windows_line_endings_are_read(self) -> None:
        self.write(SKILL, GOOD_SKILL.replace("\n", "\r\n"))
        self.assertEqual(self.findings(), [])


class TestSkill(RepositoryTest):
    def test_a_wrong_name_is_reported_on_its_own_line(self) -> None:
        wrong = f"license: MIT\ndescription: {DESCRIPTION}\nname: other-skill"
        self.assertEqual(self.fields(wrong), [("skill-name-mismatch", SKILL, 4)])

    def test_a_missing_name_and_description_are_reported_on_the_first_line(self) -> None:
        self.assertEqual(
            self.fields("license: MIT"),
            [
                ("skill-name-format", SKILL, 1),
                ("skill-name-mismatch", SKILL, 1),
                ("skill-description-short", SKILL, 1),
            ],
        )

    def test_a_name_is_lowercase_kebab_case(self) -> None:
        for name in ("demo-", "-demo", "demo--skill", "Demo", "demo_skill", "d", "d" * 65):
            with self.subTest(name):
                rules = [rule for rule, _, _ in self.fields(f"name: {name}\ndescription: x")]
                self.assertIn("skill-name-format", rules)

    def test_a_description_has_25_letters_or_more(self) -> None:
        short = [("skill-description-short", SKILL, 3)]
        for start in ("", ">-\n  "):
            fields = f"name: demo-skill\ndescription: {start}"
            self.assertEqual(self.fields(fields + "x" * 24), short)
            self.assertEqual(self.fields(fields + "x" * 25), [])

    def test_a_list_or_a_nested_field_is_no_text(self) -> None:
        for value in (f"\n  - {DESCRIPTION}", f"\n  when: {DESCRIPTION}", f"[{DESCRIPTION}]"):
            fields = f"name: demo-skill\ndescription: {value}"
            self.assertEqual(self.fields(fields), [("skill-description-short", SKILL, 3)])
        fields = f"name:\n  - demo-skill\ndescription: {DESCRIPTION}"
        wrong = [("skill-name-format", SKILL, 2), ("skill-name-mismatch", SKILL, 2)]
        self.assertEqual(self.fields(fields), wrong)

    def test_every_section_has_its_own_heading(self) -> None:
        for changed in (
            GOOD_SKILL.replace("## Boundaries", "### Boundaries"),
            GOOD_SKILL.replace("## Boundaries", "## Boundaries we ignore"),
            GOOD_SKILL.replace("## Boundaries", "```\n## Boundaries\n```"),
            GOOD_SKILL.replace("## Boundaries", "").replace("---", "---\n## Boundaries", 1),
        ):
            with self.subTest(changed[-40:]):
                self.write(SKILL, changed)
                self.assertEqual(self.findings(), [("skill-section-missing", SKILL, 1)])

    def test_a_repository_without_skills_is_reported(self) -> None:
        (self.root / SKILL).unlink()
        self.assertEqual(self.findings(), [("missing-skills", "skills", 0)])


class TestAgent(RepositoryTest):
    def test_a_good_agent_passes(self) -> None:
        self.write(AGENT, GOOD_AGENT)
        self.assertEqual(self.findings(), [])

    def test_name_description_and_tools_are_checked(self) -> None:
        self.write(AGENT, "---\nname: other\ndescription: Too short\ntools:\n---\n")
        self.assertEqual(
            self.findings(),
            [
                ("agent-name-mismatch", AGENT, 2),
                ("agent-description-short", AGENT, 3),
                ("agent-tools-missing", AGENT, 4),
            ],
        )

    def test_tools_can_be_a_list(self) -> None:
        listed = GOOD_AGENT.replace("tools: Read", "tools:\n  - Read\n  - Grep")
        self.write(AGENT, listed)
        self.assertEqual(self.findings(), [])

    def test_frontmatter_is_required_and_has_to_be_yaml(self) -> None:
        more_text = GOOD_AGENT.replace("tools: Read", 'tools: "Read, Grep"\n  Glob, Bash')
        for text, line in (("Body.\n", 1), (more_text, 5)):
            self.write(AGENT, text)
            self.assertEqual(self.findings(), [("frontmatter-invalid", AGENT, line)])


class TestProse(RepositoryTest):
    def test_dashes_and_filler_are_for_prose_only(self) -> None:
        self.assertEqual(self.rules_for("An idea \u2014 with a dash."), ["no-em-en-dash"])
        self.assertEqual(self.rules_for("A Seamless idea."), ["banned-filler"])
        self.assertEqual(self.rules_for("The word `seamless` is banned."), [])
        for fence in ("```", "~~~"):
            self.assertEqual(self.rules_for(f"{fence}text\nseamless \u2013\n{fence}"), [])

    def test_a_code_block_ends_at_its_own_fence(self) -> None:
        inner = "```sh\nseamless\n```"
        for block in (
            f"````markdown\n{inner}\n````",
            f"~~~\n{inner}\n~~~",
            "```\n```sh\n```",
            "```\n- ```\nseamless\n```",
            "1. ```sh\n   seamless\n   ```",
            "- * ~~~\n    seamless\n    ~~~",
        ):
            with self.subTest(block):
                self.assertEqual(self.rules_for(f"{block}\n\nPlain."), [])
                self.assertEqual(self.rules_for(f"{block}\n\nSeamless."), ["banned-filler"])

    def test_a_fence_that_closes_on_the_same_line_opens_no_block(self) -> None:
        self.assertEqual(self.rules_for("```x``` is code.\n\nSeamless."), ["banned-filler"])

    def test_the_line_that_opens_a_block_is_code(self) -> None:
        self.assertEqual(self.rules_for("```seamless \u2014 [x](gone.md)\nx\n```"), [])

    def test_the_documents_at_the_root_are_checked_too(self) -> None:
        self.write("SECURITY.md", f"Fine.\n\nA robust [link](gone.md) {TOKEN}.\n")
        rules = ("banned-filler", "broken-link", "secret-pattern")
        self.assertEqual(self.findings(), [(rule, "SECURITY.md", 3) for rule in rules])

    def test_a_file_that_is_not_utf_8_is_named_with_the_line(self) -> None:
        self.write("SECURITY.md", b"Fine.\nCaf\xe9.\n")
        self.assertEqual(self.findings(), [("not-utf-8", "SECURITY.md", 2)])


class TestSecrets(RepositoryTest):
    def test_a_secret_is_found_wherever_it_is(self) -> None:
        for text in (f"The key is {TOKEN}.", f"```sh token={TOKEN}\nls\n```", f"```\n{TOKEN}\n```"):
            with self.subTest(text):
                self.assertEqual(self.rules_for(text), ["secret-pattern"])

    def test_every_kind_of_token_is_known_by_its_start(self) -> None:
        dashed = map("{}-".format, ("sk-ant", "sk-proj", "xoxb"))
        for start in (*map("gh{}_".format, "oprsu"), "ghs_1_eyJ", "github_pat_", *dashed):
            with self.subTest(start):
                self.assertEqual(self.rules_for(f"{start}{'A' * 24}"), ["secret-pattern"])
                self.assertEqual(self.rules_for(f"A key that starts with `{start}`."), [])

    def test_every_file_that_can_be_installed_is_read(self) -> None:
        for name in (
            "skills/demo-skill/examples/config.json",
            "skills/demo-skill/references/api.md",
            "skills/demo-skill/scripts/run.sh",
            "agents/notes.txt",
            "agents/drafts/reviewer.md",
        ):
            with self.subTest(name):
                path = self.write(name, f"key:\n{TOKEN}\n".encode() + b"\xff\n")
                self.assertEqual(self.findings(), [("secret-pattern", name, 2)])
                path.unlink()


class TestLinks(RepositoryTest):
    def test_links_that_lead_somewhere(self) -> None:
        self.write("skills/demo-skill/my notes.md", "")
        self.write("skills/demo-skill/my notes (old).md", "")
        for target in (
            "SKILL.md",
            "../../skills",
            "SKILL.md#core-rules",
            "#core-rules",
            'SKILL.md "A title"',
            "my%20notes.md",
            "<my notes.md>",
            '<my notes (old).md> "A title"',
            "https://example.com/x",
            "mailto:a@example.com",
            "tel:+15550100",
            "HTTPS://example.com",
            "//example.com/x",
        ):
            with self.subTest(target):
                self.assertEqual(self.rules_for(f"See [this]({target})."), [])

    def test_links_that_do_not(self) -> None:
        for target in (
            "gone.md",
            "gone file.md",
            f"{'x' * 300}.md",
            "a%00b.md",
            "gone.py:12",
            "docs:12",
            "C:/gone.md",
        ):
            with self.subTest(target):
                self.write(SKILL, f"{GOOD_SKILL}\nSee [this]({target}).\n")
                (finding,) = validate.validate_repo(self.root).findings
                self.assertEqual(finding.message, f"broken local link: {target}")

    def test_links_out_of_the_repository(self) -> None:
        for target in ("../../..", "../../../other/README.md", "/etc/hosts"):
            with self.subTest(target):
                self.write(SKILL, f"{GOOD_SKILL}\nSee [this]({target}).\n")
                (finding,) = validate.validate_repo(self.root).findings
                self.assertEqual(finding.message, f"link escapes repository root: {target}")

    def test_a_link_shown_as_code_is_not_followed(self) -> None:
        for text in (
            "Write `[text](gone.md)`.",
            "Write ``a ` and [text](gone.md)``.",
            "Write `a link:\n[text](gone.md)` here.",
            "```\n[text](gone.md)\n```",
        ):
            with self.subTest(text):
                self.assertEqual(self.rules_for(text), [])

    def test_a_backtick_that_starts_no_code_hides_no_link(self) -> None:
        for text in (
            r"A \` and [text](gone.md) and \` again.",
            "A ` and [text](gone.md) and `` again.",
            "- A ` in one item\n- [text](gone.md) and ` in the next",
            "A ` in one paragraph.\n\n[text](gone.md) and ` in the next.",
        ):
            with self.subTest(text):
                self.assertEqual(self.rules_for(text), ["broken-link"])

    def test_a_long_line_takes_no_time(self) -> None:
        start = time.perf_counter()
        self.assertEqual(self.rules_for("[text](" + " " * 2_000), [])
        self.assertLess(time.perf_counter() - start, 5)


class TestReadmeIndex(RepositoryTest):
    def test_every_skill_and_agent_has_a_link(self) -> None:
        self.write(AGENT, GOOD_AGENT)
        self.write("README.md", f"[demo](./{SKILL}#core-rules) and [checker]({AGENT})\n")
        self.assertEqual(self.findings(), [])

    def test_one_that_has_none_is_named(self) -> None:
        self.write(AGENT, GOOD_AGENT)
        self.write("README.md", f"[demo]({SKILL})\n\n```\n[checker]({AGENT})\n```\n")
        (finding,) = validate.validate_repo(self.root).findings
        self.assertEqual(finding.rule, "readme-entry-missing")
        self.assertEqual(finding.message, f"README.md does not link {AGENT}")


class TestExamples(RepositoryTest):
    def test_what_python_runs_is_accepted(self) -> None:
        for source in (b"x = 1\n", b"\xef\xbb\xbfx = 1\n", b"# coding: latin-1\nx = '\xe9'\n"):
            with self.subTest(source):
                self.write(EXAMPLE, source)
                report = validate.validate_repo(self.root)
                self.assertEqual((report.findings, report.examples_checked), ([], 1))

    def test_what_python_does_not_run_is_reported(self) -> None:
        for source, line in ((b"x = 1\ndef broken(:\n", 2), (b"x = 1\0\n", 0)):
            with self.subTest(source):
                self.write(EXAMPLE, source)
                self.assertEqual(self.findings(), [("example-syntax", EXAMPLE, line)])

    def test_a_secret_in_an_example_is_found(self) -> None:
        self.write(EXAMPLE, f"x = 1\nKEY = '{TOKEN}'\n")
        self.assertEqual(self.findings(), [("secret-pattern", EXAMPLE, 2)])


class TestCommand(RepositoryTest):
    def command(self, *args: object) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = validate.main(["--root", str(self.root), *map(str, args)])
        return status, out.getvalue(), err.getvalue()

    def test_a_clean_repository_exits_0(self) -> None:
        line = "PASS: 1 skills and 0 agents validated with 0 findings (0 reference examples parsed)"
        self.assertEqual(self.command(), (0, f"{line}\n", ""))

    def test_findings_are_listed_and_exit_1(self) -> None:
        self.write(SKILL, f"{GOOD_SKILL}\nSee [this](gone.md).\n")
        line = GOOD_SKILL.count("\n") + 2
        text = (
            f"FAIL [broken-link] {SKILL}:{line}: broken local link: gone.md\n"
            f"FAIL: 1 finding(s) in {self.root}\n"
        )
        self.assertEqual(self.command(), (1, text, ""))

    def test_the_json_report(self) -> None:
        self.write("SECURITY.md", "A robust plan.\n")
        status, out, _ = self.command("--json")
        self.assertEqual(status, 1)
        finding = {
            "rule": "banned-filler",
            "path": "SECURITY.md",
            "line": 1,
            "message": "contains banned filler word 'robust'",
        }
        self.assertEqual(
            json.loads(out),
            {
                "root": str(self.root),
                "skills_checked": 1,
                "agents_checked": 0,
                "examples_checked": 0,
                "findings": [finding],
                "ok": False,
            },
        )

    def test_a_root_that_is_not_there_exits_2(self) -> None:
        gone = self.root / "gone"
        message = f"error: root directory does not exist: {gone}\n"
        self.assertEqual(self.command("--root", gone), (2, "", message))

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_file_that_cannot_be_read_exits_2(self) -> None:
        (self.root / SKILL).chmod(0)
        status, out, err = self.command()
        self.assertEqual((status, out), (2, ""))
        self.assertRegex(err, r"^error: .*SKILL\.md'\n$")

    def test_it_runs_as_a_program_on_this_repository(self) -> None:
        script = ROOT / "scripts" / "validate.py"
        self.assertEqual(run_program(script, "--version"), (0, "validate.py 0.2.0\n", ""))
        done = run_program(script, cwd=self.root)
        line = (
            "PASS: 18 skills and 6 agents validated with 0 findings (3 reference examples parsed)"
        )
        self.assertEqual(done, (0, f"{line}\n", ""))


if __name__ == "__main__":
    unittest.main()
