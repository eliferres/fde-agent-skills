#!/usr/bin/env python3
"""Validate the skills, subagent specs, reference examples, links and prose of this repository.

Standard library only (Python 3.9+).

Exit codes:
  0  all checks passed
  1  one or more validation findings
  2  usage error, or a file that cannot be read
"""

from __future__ import annotations

import argparse
import ast
import itertools
import json
import os
import posixpath
import re
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

__version__ = "0.2.0"

DOCUMENTS = ("README.md", "METHODOLOGY.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md")
REQUIRED_SECTIONS = (
    "## The failure mode",
    "## Core rules",
    "## Step-by-step protocol",
    "## Worked example",
    "## Verification checklist",
    "## Boundaries",
)

SLUG_RE = re.compile(r"(?=.{2,64}$)[a-z0-9]+(?:-[a-z0-9]+)*")
DASH_RE = re.compile("[\u2013\u2014]")
FILLER_RE = re.compile(
    r"\b(?:delve|crucial|pivotal|landscape|tapestry|testament|underscore|"
    r"showcase|leverage|seamless|robust|comprehensive|streamline|empower|"
    r"elevate|cutting-edge|blazing|effortless)\b",
    re.IGNORECASE,
)
SECRET_RE = re.compile(
    r"sk-(?:ant|proj)-[A-Za-z0-9_-]{10,}|gh[oprsu]_[A-Za-z0-9]{20,}|"
    r"ghs_[0-9]+_eyJ[A-Za-z0-9_-]{10,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[bap]-[0-9A-Za-z-]{10,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
)

# A code block can open next to the marker of a list item, and it closes on a line of its own.
FENCE_RE = re.compile(
    r"\s*(?P<item>(?:[-*+]|\d+[.)])\s+)*(?P<marker>`{3,}|~{3,})(?P<language>[^`]*)"
)
# Code in a sentence runs from some backticks to the next run of as many, in the same paragraph,
# list item or table row. A backslash takes the meaning from the backtick after it.
CODE_SPAN_RE = re.compile(
    r"(?<![\\`])(`+)(?!`)(?:(?!\n\s*(?:\n|[#>|]|[-*+]\s|\d+[.)]\s)).)+?(?<!`)\1(?!`)", re.DOTALL
)
LINK_RE = re.compile(r"\]\((\s*<[^>]*>[^)]*|[^)]*)\)")
LINK_TITLE_RE = re.compile(r"""\s["'].*""")
WEB_ADDRESS_RE = re.compile(r"(?:https?|mailto|tel):|//", re.IGNORECASE)

FRONTMATTER_RE = re.compile(r"---[ \t]*\n(.*?)^---[ \t]*$", re.DOTALL | re.MULTILINE)
# Text without quotes. YAML refuses ": " in it, which would open another field, and " #" ends it.
PLAIN = r"(?:(?!:(?:[ ]|$)|[ ]\#)[^\t])*"
# What a backslash can stand in front of in double quotes.
ESCAPE = r'\\(?:["\\/ 0abefnrtvLNP_]|x[\da-fA-F]{2}|u[\da-fA-F]{4}|U[\da-fA-F]{8})'
# One `key: value` line, with a group for each way to write the value. A comment may follow it.
# Text without quotes cannot start with a character that YAML has another use for.
FIELD_RE = re.compile(
    rf"""(?P<key>[\w-]+)[ ]*:
    (?:[ ]+(?:
        "(?P<double>(?:[^"\\]|{ESCAPE})*)"
      | '(?P<single>(?:[^']|'')*)'
      | (?P<brackets>[\[{{].*[\]}}])
      | (?P<block>[|>](?:[-+][1-9]?|[1-9][-+]?)?)
      | (?P<plain>(?![-?:](?:[ ]|$))[^\s"'`@%,&*!\[\]{{}}\#|>]{PLAIN})
    )|(?P<nested>))
    (?:[ ]+\#.*)?[ ]*""",
    re.VERBOSE,
)
COMMENT_RE = re.compile(r"(?:^|(?<=[ ]))\#.*")
NESTED_RE = re.compile(r"[ ]+(?:-|[\w-]+[ ]*:)(?:[ ].*)?")
# What an indented line below a value can hold, by the way the value is written.
BELOW = {"plain": re.compile(rf"[ ]+(?!\s){PLAIN}"), "nested": re.compile(r"[ ].*")}


class Finding(NamedTuple):
    """One broken rule in one file. Line 0 stands for the file as a whole."""

    rule: str
    path: str
    line: int
    message: str


class Line(NamedTuple):
    """One line of a Markdown file, as it is written and as prose, which holds no code."""

    number: int
    text: str
    in_code: bool
    prose: str


class Document(NamedTuple):
    """A Markdown file, named by its path from the repository root."""

    path: str
    text: str
    lines: list[Line]


class Link(NamedTuple):
    """A link to a file: its target as written, and as a path from the repository root."""

    line: int
    target: str
    path: str


class Field(NamedTuple):
    """One frontmatter field: how its value is written, the value, and the line of its key.

    A block text (below `>` or `|`) also has the indent that none of its lines may fall short of.
    """

    kind: str
    value: str
    line: int
    indent: int = 0

    @property
    def text(self) -> str:
        """Return the value when it is a text, and nothing for a list or for nested fields."""
        return "" if self.kind in {"brackets", "nested"} else self.value


NO_FIELD = Field("missing", "", 1)


class Report(NamedTuple):
    """What was checked, and every finding."""

    root: str
    skills_checked: int
    agents_checked: int
    examples_checked: int
    findings: list[Finding]

    @property
    def ok(self) -> bool:
        """Say whether every check passed."""
        return not self.findings

    def as_json(self) -> str:
        """Return the report for a program to read."""
        findings = [finding._asdict() for finding in self.findings]
        return json.dumps({**self._asdict(), "findings": findings, "ok": self.ok}, indent=2)

    def as_text(self) -> str:
        """Return the report for a person to read."""
        if self.ok:
            return (
                f"PASS: {self.skills_checked} skills and {self.agents_checked} agents validated "
                f"with 0 findings ({self.examples_checked} reference examples parsed)"
            )
        lines = [f"FAIL [{f.rule}] {f.path}:{f.line}: {f.message}" for f in self.findings]
        return "\n".join([*lines, f"FAIL: {len(self.findings)} finding(s) in {self.root}"])


def validate_repo(root: Path) -> Report:
    """Run every check on the repository at root."""
    skills = sorted(root.glob("skills/*/SKILL.md"))
    agents = sorted(root.glob("agents/*.md"))
    examples = sorted(root.glob("skills/*/examples/*.py"))
    documents = [root / name for name in DOCUMENTS if (root / name).is_file()]
    shipped = sorted([*root.glob("agents/**/*"), *root.glob("skills/**/*")])
    entries = [path.relative_to(root).as_posix() for path in (*skills, *agents)]

    findings: list[Finding] = []
    if not skills:
        findings.append(Finding("missing-skills", "skills", 0, "no skills/*/SKILL.md files found"))
    for path in (*skills, *agents, *documents):
        findings += check_markdown(root, path, entries)
    for path in examples:
        findings += check_example(root, path)
    for path in (*documents, *filter(Path.is_file, shipped)):
        findings += check_secrets(root, path)
    return Report(str(root), len(skills), len(agents), len(examples), findings)


def check_markdown(root: Path, path: Path, entries: Iterable[str]) -> Iterator[Finding]:
    """Run the checks that fit one Markdown file. README.md has to link every entry."""
    name = path.relative_to(root).as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        line = error.object.count(b"\n", 0, error.start) + 1
        yield Finding("not-utf-8", name, line, "is not UTF-8 text")
        return
    document = Document(name, text, list(markdown_lines(text)))
    if name == "README.md":
        yield from check_index(document, entries)
    elif name not in DOCUMENTS:
        yield from check_entry(document)
    yield from check_prose(document)
    yield from check_links(root, document)


def markdown_lines(text: str) -> Iterator[Line]:
    """Yield the lines of a Markdown text, telling code from prose."""
    lines = text.splitlines()
    in_code = list(in_code_block(lines))
    outside = "\n".join("" if code else line for line, code in zip(lines, in_code))
    prose = CODE_SPAN_RE.sub(lambda span: "\n" * span[0].count("\n"), outside).split("\n")
    return map(Line, itertools.count(1), lines, in_code, prose)


def in_code_block(lines: Iterable[str]) -> Iterator[bool]:
    """Say of each line whether it belongs to a fenced code block."""
    opened_by = ""
    for line in lines:
        fence = FENCE_RE.fullmatch(line)
        yield bool(opened_by or fence)
        if not fence:
            continue
        alone = not fence["item"] and not fence["language"].strip()
        if not opened_by:
            opened_by = fence["marker"]
        elif alone and fence["marker"].startswith(opened_by):
            opened_by = ""


def check_entry(document: Document) -> Iterator[Finding]:
    """Check the frontmatter of a skill or an agent, and what that kind of file has to hold."""
    fields, broken_line = parse_frontmatter(document.text)
    if broken_line:
        message = "missing or malformed YAML frontmatter"
        yield Finding("frontmatter-invalid", document.path, broken_line, message)
    elif document.path.startswith("skills/"):
        yield from check_skill(document, fields)
    else:
        yield from check_agent(document, fields)


def check_skill(document: Document, fields: Mapping[str, Field]) -> Iterator[Finding]:
    """Check a skill's name, description and sections."""
    name = fields.get("name", NO_FIELD)
    description = fields.get("description", NO_FIELD)
    folder = document.path.split("/")[1]
    if not SLUG_RE.fullmatch(name.text):
        message = f"invalid skill name '{name.text}'; expected lowercase kebab-case"
        yield Finding("skill-name-format", document.path, name.line, message)
    if name.text != folder:
        message = f"frontmatter name '{name.text}' does not match folder '{folder}'"
        yield Finding("skill-name-mismatch", document.path, name.line, message)
    if len(description.text) < 25:
        message = "description must clearly state when the skill applies (at least 25 chars)"
        yield Finding("skill-description-short", document.path, description.line, message)
    body = FRONTMATTER_RE.sub("", document.text, count=1)
    written = {line.text.rstrip() for line in markdown_lines(body) if not line.in_code}
    for heading in REQUIRED_SECTIONS:
        if heading not in written:
            message = f"missing required section '{heading}'"
            yield Finding("skill-section-missing", document.path, 1, message)


def check_agent(document: Document, fields: Mapping[str, Field]) -> Iterator[Finding]:
    """Check a subagent's name, description and tools."""
    name = fields.get("name", NO_FIELD)
    description = fields.get("description", NO_FIELD)
    tools = fields.get("tools", NO_FIELD)
    stem = posixpath.basename(document.path)[: -len(".md")]
    if name.text != stem or not SLUG_RE.fullmatch(name.text):
        message = f"agent frontmatter name '{name.text}' must match filename stem '{stem}'"
        yield Finding("agent-name-mismatch", document.path, name.line, message)
    if len(description.text) < 20:
        message = "agent description must be at least 20 chars"
        yield Finding("agent-description-short", document.path, description.line, message)
    if not tools.value:
        message = "agent frontmatter must declare 'tools'"
        yield Finding("agent-tools-missing", document.path, tools.line, message)


def parse_frontmatter(text: str) -> tuple[dict[str, Field], int]:
    """Read the `key: value` fields that a file opens with.

    The number is that of the first line that YAML would refuse, or 0. A value in quotes or in
    brackets has to end on the line it starts on, and what a nested field holds is not checked.
    """
    block = FRONTMATTER_RE.match(text)
    if not block:
        return {}, 1
    fields: dict[str, Field] = {}
    key, field = "", NO_FIELD
    for number, line in enumerate(block[1].splitlines(), 2):
        if match := FIELD_RE.fullmatch(line):
            key, field = match["key"], open_field(match, number)
        elif line.strip():
            longer = add_block_line(field, line) if field.kind == "block" else add_line(field, line)
            if longer is None:
                return fields, number
            field = longer
        if key:
            fields[key] = field
    return fields, 0


def open_field(match: re.Match[str], number: int) -> Field:
    """Read the value that stands on the line of its key."""
    kind = str(match.lastgroup)
    value = match[kind].strip()
    if kind == "block":  # a digit after the `>` or `|` is the indent of the text below it
        return Field(kind, "", number, int(value.strip("|>+-") or 0))
    if kind == "plain" and COMMENT_RE.search(match[0]):
        kind = "ended"  # a comment ends a text without quotes
    return Field(kind, value, number)


def add_line(field: Field, line: str) -> Field | None:
    """Add a line to the field above it, or return None when it cannot stand there."""
    kind, text = field.kind, COMMENT_RE.sub("", line)
    if not text.strip():
        return field._replace(kind="ended") if kind == "plain" else field
    if kind == "nested" and not field.value and not NESTED_RE.fullmatch(text):
        kind = "plain"  # a text can start on the line below its key
    if kind not in BELOW or not BELOW[kind].fullmatch(text):
        return None
    if kind == "plain" and text != line:
        kind = "ended"
    return Field(kind, f"{field.value} {text.strip()}".strip(), field.line)


def add_block_line(field: Field, line: str) -> Field | None:
    """Add a line to a block text, where a `#` is text too, unless it stands left of the text."""
    indent = len(line) - len(line.lstrip(" "))
    if indent >= max(field.indent, 1):
        value = f"{field.value} {line.strip()}".strip()
        return Field("block", value, field.line, field.indent or indent)
    return field._replace(kind="ended") if COMMENT_RE.match(line.lstrip()) else None


def check_index(readme: Document, entries: Iterable[str]) -> Iterator[Finding]:
    """Check that README.md links every skill and every agent, so nothing ships unlisted."""
    linked = {link.path for link in local_links(readme)}
    for entry in entries:
        if entry not in linked:
            message = f"README.md does not link {entry}"
            yield Finding("readme-entry-missing", readme.path, 0, message)


def check_secrets(root: Path, path: Path) -> Iterator[Finding]:
    """Find tokens and private keys on every line of a file, whatever its type."""
    name = path.relative_to(root).as_posix()
    text = path.read_bytes().decode("utf-8", errors="replace")
    for number, line in enumerate(text.splitlines(), 1):
        if secret := SECRET_RE.search(line):
            message = f"secret-like token matched ({secret[0][:12]}...)"
            yield Finding("secret-pattern", name, number, message)


def check_prose(document: Document) -> Iterator[Finding]:
    """Find dashes and filler words outside code blocks."""
    for line in document.lines:
        if line.in_code:
            continue
        if DASH_RE.search(line.text):
            message = "contains an em or en dash; use plain punctuation"
            yield Finding("no-em-en-dash", document.path, line.number, message)
        if filler := FILLER_RE.search(line.prose):
            message = f"contains banned filler word '{filler[0]}'"
            yield Finding("banned-filler", document.path, line.number, message)


def check_links(root: Path, document: Document) -> Iterator[Finding]:
    """Find links that leave the repository or lead to nothing."""
    for link in local_links(document):
        if link.path.split("/")[0] in {"", ".."}:
            message = f"link escapes repository root: {link.target}"
        elif not os.path.exists(root / link.path):  # Path.exists can raise on an impossible name
            message = f"broken local link: {link.target}"
        else:
            continue
        yield Finding("broken-link", document.path, link.line, message)


def local_links(document: Document) -> Iterator[Link]:
    """Yield the links to files, leaving out web addresses, anchors and anything shown as code."""
    folder = posixpath.dirname(document.path)
    for line in document.lines:
        for match in LINK_RE.finditer(line.prose):
            target = LINK_TITLE_RE.sub("", match[1]).strip().strip("<>")
            path = unquote(target.split("#", 1)[0])
            if path and not WEB_ADDRESS_RE.match(target):
                yield Link(line.number, target, posixpath.normpath(posixpath.join(folder, path)))


def check_example(root: Path, path: Path) -> Iterator[Finding]:
    """Check that a reference example is valid Python."""
    name = path.relative_to(root).as_posix()
    try:
        ast.parse(path.read_bytes(), filename=name)
    except (SyntaxError, ValueError) as error:  # ValueError: a NUL byte, on older Pythons
        message = f"reference example does not parse: {type(error).__name__}"
        yield Finding("example-syntax", name, getattr(error, "lineno", None) or 0, message)


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(
        prog="validate.py",
        description="Validate Agent Skills, subagent specs, reference examples, local links, "
        "and prose rules.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (default: parent of scripts/).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.add_argument("--version", action="version", version=f"validate.py {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Validate one repository, print the report and return the exit code."""
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    if not root.is_dir():
        print(f"error: root directory does not exist: {root}", file=sys.stderr)
        return 2
    try:
        report = validate_repo(root)
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(report.as_json() if args.json else report.as_text())
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
