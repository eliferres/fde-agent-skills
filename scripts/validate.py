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
import json
import os
import posixpath
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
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
    r"sk-ant-[A-Za-z0-9_-]{10,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|"
    r"AKIA[0-9A-Z]{16}|xox[bap]-[0-9A-Za-z-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)

FENCE_RE = re.compile(r"\s*(?P<marker>`{3,}|~{3,})(?P<language>[^`]*)")
CODE_SPAN_RE = re.compile(r"`[^`]*`")
LINK_RE = re.compile(r"""\]\(\s*(?P<target><[^>]*>|[^)]*?)(?:\s+["'][^)]*)?\s*\)""")
WEB_ADDRESS_RE = re.compile(r"[a-z][a-z0-9+.-]*:|//", re.IGNORECASE)

FRONTMATTER_RE = re.compile(r"---[ \t]*\n(.*?)^---[ \t]*$", re.DOTALL | re.MULTILINE)
# One `key: value` line. The value is in double quotes, in single quotes or in none, and a comment
# may follow it. Without quotes, YAML refuses a value that holds ": ", which would open another
# field, and one that starts with a character YAML has another use for.
FIELD_RE = re.compile(
    r"""([\w-]+):
    (?:\s+(?:
        "((?:[^"\\]|\\.)*)"
      | '((?:[^']|'')*)'
      | ([\[{].*[\]}] | [^\s"'`@%,&*!\[\]{}\#] (?:(?!:(?:\s|$)|\s\#).)*)
    ))?
    (?:\s+\#.*)?\s*""",
    re.VERBOSE,
)


class Finding(NamedTuple):
    """One broken rule in one file. Line 0 stands for the file as a whole."""

    rule: str
    path: str
    line: int
    message: str


class Line(NamedTuple):
    """One line of a Markdown file, and whether it belongs to a fenced code block."""

    number: int
    text: str
    in_code: bool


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
    """One frontmatter value, and the line its key is on."""

    value: str
    line: int


NO_FIELD = Field("", 1)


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
    entries = [path.relative_to(root).as_posix() for path in (*skills, *agents)]

    findings: list[Finding] = []
    if not skills:
        findings.append(Finding("missing-skills", "skills", 0, "no skills/*/SKILL.md files found"))
    for path in (*skills, *agents, *documents):
        findings += check_markdown(root, path, entries)
    for path in examples:
        findings += check_example(root, path)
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
    if name.startswith("skills/"):
        yield from check_skill(document)
    elif name.startswith("agents/"):
        yield from check_agent(document)
    elif name == "README.md":
        yield from check_index(document, entries)
    yield from check_secrets(name, text)
    yield from check_prose(document)
    yield from check_links(root, document)


def markdown_lines(text: str) -> Iterator[Line]:
    """Yield the lines of a Markdown text, telling fenced code from prose."""
    opened_by = ""
    for number, line in enumerate(text.splitlines(), 1):
        fence = FENCE_RE.fullmatch(line)
        yield Line(number, line, in_code=bool(opened_by or fence))
        if fence and not opened_by:
            opened_by = fence["marker"]
        elif fence and fence["marker"].startswith(opened_by) and not fence["language"].strip():
            opened_by = ""


def check_skill(document: Document) -> Iterator[Finding]:
    """Check a skill's name, description and sections."""
    fields = parse_frontmatter(document.text)
    if fields is None:
        yield malformed_frontmatter(document)
        return
    name = fields.get("name", NO_FIELD)
    description = fields.get("description", NO_FIELD)
    folder = document.path.split("/")[1]
    if not SLUG_RE.fullmatch(name.value):
        message = f"invalid skill name '{name.value}'; expected lowercase kebab-case"
        yield Finding("skill-name-format", document.path, name.line, message)
    if name.value != folder:
        message = f"frontmatter name '{name.value}' does not match folder '{folder}'"
        yield Finding("skill-name-mismatch", document.path, name.line, message)
    if len(description.value) < 25:
        message = "description must clearly state when the skill applies (at least 25 chars)"
        yield Finding("skill-description-short", document.path, description.line, message)
    prose = {line.text.rstrip() for line in document.lines if not line.in_code}
    for heading in REQUIRED_SECTIONS:
        if heading not in prose:
            message = f"missing required section '{heading}'"
            yield Finding("skill-section-missing", document.path, 1, message)


def check_agent(document: Document) -> Iterator[Finding]:
    """Check a subagent's name, description and tools."""
    fields = parse_frontmatter(document.text)
    if fields is None:
        yield malformed_frontmatter(document)
        return
    name = fields.get("name", NO_FIELD)
    description = fields.get("description", NO_FIELD)
    tools = fields.get("tools", NO_FIELD)
    stem = posixpath.basename(document.path)[: -len(".md")]
    if name.value != stem or not SLUG_RE.fullmatch(name.value):
        message = f"agent frontmatter name '{name.value}' must match filename stem '{stem}'"
        yield Finding("agent-name-mismatch", document.path, name.line, message)
    if len(description.value) < 20:
        message = "agent description must be at least 20 chars"
        yield Finding("agent-description-short", document.path, description.line, message)
    if not tools.value:
        message = "agent frontmatter must declare 'tools'"
        yield Finding("agent-tools-missing", document.path, tools.line, message)


def parse_frontmatter(text: str) -> dict[str, Field] | None:
    """Read the `key: value` fields that a file opens with, or None when they are not plain YAML.

    An indented line belongs to the field above it, as in a folded or a nested value. A value in
    quotes has to end on the line it starts on.
    """
    block = FRONTMATTER_RE.match(text)
    if not block:
        return None
    fields: dict[str, Field] = {}
    key = ""
    for number, line in enumerate(block[1].splitlines(), 2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if match := FIELD_RE.fullmatch(line):
            key, *value = match.groups("")  # one group for each way to quote, and one matched
            fields[key] = Field("".join(value).strip(), number)
        elif line[:1].isspace() and key:
            above = fields[key]
            fields[key] = above._replace(value=f"{above.value} {line.strip()}".lstrip("|>+- "))
        else:
            return None
    return fields


def malformed_frontmatter(document: Document) -> Finding:
    """Say that a file does not open with fields that can be read."""
    message = "missing or malformed YAML frontmatter"
    return Finding("frontmatter-invalid", document.path, 1, message)


def check_index(readme: Document, entries: Iterable[str]) -> Iterator[Finding]:
    """Check that README.md links every skill and every agent, so nothing ships unlisted."""
    linked = {link.path for link in local_links(readme)}
    for entry in entries:
        if entry not in linked:
            message = f"README.md does not link {entry}"
            yield Finding("readme-entry-missing", readme.path, 0, message)


def check_secrets(path: str, text: str) -> Iterator[Finding]:
    """Find tokens and private keys on every line, code or not."""
    for number, line in enumerate(text.splitlines(), 1):
        if secret := SECRET_RE.search(line):
            message = f"secret-like token matched ({secret[0][:12]}...)"
            yield Finding("secret-pattern", path, number, message)


def check_prose(document: Document) -> Iterator[Finding]:
    """Find dashes and filler words outside code blocks."""
    for line in document.lines:
        if line.in_code:
            continue
        if DASH_RE.search(line.text):
            message = "contains an em or en dash; use plain punctuation"
            yield Finding("no-em-en-dash", document.path, line.number, message)
        if filler := FILLER_RE.search(CODE_SPAN_RE.sub("", line.text)):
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
        if line.in_code:
            continue
        for match in LINK_RE.finditer(CODE_SPAN_RE.sub("", line.text)):
            target = match["target"].strip("<>")
            path = unquote(target.split("#", 1)[0])
            if path and not WEB_ADDRESS_RE.match(target):
                yield Link(line.number, target, posixpath.normpath(posixpath.join(folder, path)))


def check_example(root: Path, path: Path) -> Iterator[Finding]:
    """Check that a reference example is valid Python and holds no secret."""
    name = path.relative_to(root).as_posix()
    source = path.read_bytes()
    try:
        ast.parse(source, filename=name)
    except (SyntaxError, ValueError) as error:  # ValueError: a NUL byte, on older Pythons
        message = f"reference example does not parse: {type(error).__name__}"
        yield Finding("example-syntax", name, getattr(error, "lineno", None) or 0, message)
    yield from check_secrets(name, source.decode("utf-8", errors="replace"))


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
