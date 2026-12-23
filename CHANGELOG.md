# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `switch_gate.py off --forget-runs` clears a run that was killed. Such a run used to block every later approval.
- Validator rule `not-utf-8`: a document that is not UTF-8 is a finding that names the line. It used to end in a traceback.

### Changed

- The validator accepts a required section only as a `##` heading of its own, outside a code block. A `###` heading, a line in a code block and a longer title used to count.
- The validator reads frontmatter more like YAML. A value with an unquoted `: `, an unclosed quote or a reserved first character is `frontmatter-invalid`, and a skill name may not end in a hyphen.
- The validator does not count a link in a code block of `README.md` as an entry in the index.
- The installer looks at every destination before it changes anything, names all that are taken, and does the same in a dry run. It used to stop with half of the skills installed.
- `check_landing.py` says "test run" where it said "tests", and it reports a lock that is both expired and held by another session with both reasons.
- `check()` in `check_landing.py` takes the four records by name only, so two of them cannot be swapped.
- An interrupted write or read-back turns the switch of `switch_gate.py` off.

### Fixed

- The secret check reads the reference examples and the first line of a code block. It skipped both.
- Code marked with three backticks inside one line no longer hides the rest of a document from the checks, and a `~~~` block is read as code.
- A link with a title, a space written as `%20`, angle brackets or a `tel:` address is no longer reported as broken, and neither is a link that is shown as code.
- Folded descriptions and nested `metadata` fields are accepted, and a frontmatter finding names the line it is about.
- The installer refuses an empty `--dest`, which used to install into the home folder. It works with an exported `CDPATH`, and it no longer reports success when it finds no skills.
- `switch_gate.py` still counts a verified write when its store fails right after it.
- `ingest.py` counts blank lines in its line numbers, holds a file it cannot read, and lets two runs at the same time load a file once. A dry run on a locked ledger is an error; it used to report loaded files as new.
- `check_landing.py` refuses a landing when a record is not UTF-8. It used to end in a traceback.
- The examples close their database connections. A store, a ledger or an inbox folder that cannot be used gives one line and exit code 2.
- `safe-postgres-migrations`: the `search_path` rule left room for a temporary table that hides a real one, `current_user` was named as the caller inside a `SECURITY DEFINER` function, and two schema dumps can only be equal with one `--restrict-key`.
- `idempotent-external-writes`: a changed payload is checked before a confirmed row is skipped, and rows that are `failed` or `held` have a next step.
- `production-job-observability`: the redaction pattern refused words such as "disk-full" and knew one currency sign.
- `financial-reconciliation-discipline`: the example query also lists a line that has lost its account.
- `two-layer-agent-orchestration`: tests, review and approval come before the merge lock, as its rules say.
- `drop-folder-ingestion`: the skill names `--settle-seconds`, which its checklist relied on.
- The README no longer links a repository that cannot be opened.

## [0.2.0] - 2026-11-25

### Added

- Eight Agent Skills: `switch-gated-go-live`, `exact-head-approvals`, `source-sweep-before-figures`, `fact-checked-drafts`, `read-only-system-integration`, `drop-folder-ingestion`, `executive-decision-briefs`, and `session-handover-at-limits`.
- One read-only subagent specification: `design-reviewer`.
- Three runnable, standard-library reference examples inside skill folders (`switch_gate.py`, `check_landing.py`, `ingest.py`) with a `unittest` suite (`tests/test_examples.py`).
- Validator rule `readme-entry-missing`: `README.md` must link every skill and every agent.
- Validator rule `example-syntax`: every `skills/*/examples/*.py` file must parse.

### Changed

- All ten original skills gain a `Worked example` section on made-up data. Six of them gain new rules, one new protocol step, and new checks: `safe-postgres-migrations`, `idempotent-external-writes`, `human-in-the-loop-exceptions`, `production-job-observability`, `two-layer-agent-orchestration`, and `financial-reconciliation-discipline`.
- `Worked example` is now a required skill section in the validator.
- Two example figures inside skills were replaced with made-up values.
- The validator report now includes `examples_checked`.
- The installer help text no longer states a fixed number of subagent specs.

## [0.1.0] - 2026-11-24

### Added

- Ten production forward-deployed engineering Agent Skills (`idempotent-external-writes`, `human-in-the-loop-exceptions`, `safe-postgres-migrations`, `financial-reconciliation-discipline`, `safe-spreadsheet-writes`, `fresh-read-only-reviewer`, `two-layer-agent-orchestration`, `upfront-fde-discovery`, `production-job-observability`, and `plain-english-engineering-comms`).
- Five portable read-only and builder subagent specifications (`reviewer`, `scout`, `researcher`, `implementer`, `advisor`).
- End-to-end engineering architecture and methodology guide (`METHODOLOGY.md`).
- Symlink/copy installer script (`scripts/install.sh`) supporting Claude Code, OpenAI Codex / Antigravity, and project-local directories.
- Zero-dependency Python 3.9+ validator (`scripts/validate.py`), `unittest` test suite, and GitHub Actions CI matrix across Linux and macOS.
