#!/usr/bin/env bash
# Install fde-agent-skills into Claude Code, OpenAI Codex / Antigravity, or a project repo.
# Works with the Bash 3.2 that macOS ships.
set -euo pipefail

# Find this checkout, also when the script runs through a link to it or to its folder.
SCRIPT="${BASH_SOURCE[0]}"
while [ -L "$SCRIPT" ]; do
  LINK="$(readlink "$SCRIPT")"
  case "$LINK" in
    /*) SCRIPT="$LINK" ;;
    *) SCRIPT="$(dirname "$SCRIPT")/$LINK" ;;
  esac
done
# An exported CDPATH would make cd print the folder it found, or find another one.
REPO_ROOT="$(CDPATH='' cd -P "$(dirname "$SCRIPT")/.." && pwd)"

TARGET="claude"
MODE="symlink"
DEST=""
WITH_AGENTS=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: ./scripts/install.sh [options]

Options:
  --target <claude|agents|project>  Destination runtime (default: claude)
                                    claude  -> ~/.claude/skills (and ~/.claude/agents with --with-agents)
                                    agents  -> ~/.agents/skills
                                    project -> <dest>/.claude/skills (requires --dest)
  --dest <path>                     Custom base directory (required for --target project; overrides home)
  --mode <symlink|copy>             Install via symlinks or standalone copies (default: symlink)
  --with-agents                     Also install the subagent specs from agents/
  --dry-run                         Print planned actions without changing any files
  -h, --help                        Show this help message
EOF
}

fail() { # <exit code> <message>
  echo "error: $2" >&2
  exit "$1"
}

need_value() { # <option> [<value>]
  case "${2:-}" in
    "" | -*) fail 2 "$1 requires a value" ;;
  esac
}

while [ $# -gt 0 ]; do
  case "$1" in
    --target)
      need_value "$@"
      TARGET="$2"
      shift 2
      ;;
    --dest)
      need_value "$@"
      DEST="$2"
      shift 2
      ;;
    --mode)
      need_value "$@"
      MODE="$2"
      shift 2
      ;;
    --with-agents)
      WITH_AGENTS=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  symlink | copy) ;;
  *) fail 2 "--mode must be 'symlink' or 'copy', got '$MODE'" ;;
esac

case "$TARGET" in
  claude | agents)
    BASE="${DEST:-$HOME/.$TARGET}"
    ;;
  project)
    [ -n "$DEST" ] || fail 2 "--target project requires --dest <repo-path>"
    BASE="$DEST/.claude"
    ;;
  *) fail 2 "--target must be 'claude', 'agents', or 'project', got '$TARGET'" ;;
esac

# What to install, and where each item goes: two lists in the same order.
SOURCES=()
DESTINATIONS=()

plan() { # <source> <folder it goes into>
  SOURCES+=("$1")
  DESTINATIONS+=("$2/$(basename "$1")")
}

for skill in "$REPO_ROOT"/skills/*/SKILL.md; do
  [ -f "$skill" ] || fail 1 "no skills found in $REPO_ROOT/skills"
  plan "$(dirname "$skill")" "$BASE/skills"
done
SKILL_COUNT=${#SOURCES[@]}

if [ "$WITH_AGENTS" -eq 1 ]; then
  for agent in "$REPO_ROOT"/agents/*.md; do
    [ -f "$agent" ] || fail 1 "no agents found in $REPO_ROOT/agents"
    plan "$agent" "$BASE/agents"
  done
fi
AGENT_COUNT=$((${#SOURCES[@]} - SKILL_COUNT))

# Look at every folder and every destination before the first change, so a refusal leaves nothing
# half installed.
check_folder() { # <folder in this checkout> <folder to install into>
  local folder="$2"
  [ ! "$1" -ef "$folder" ] || fail 1 "these files would be installed over themselves: $folder"
  # A folder that is not there yet is made in the nearest one above it.
  until [ -e "$folder" ] || [ -L "$folder" ]; do
    folder="$(dirname "$folder")"
  done
  if [ ! -d "$folder" ] || [ ! -w "$folder" ] || [ ! -x "$folder" ]; then
    fail 1 "cannot install here, because this is not a folder that you can write to: $folder"
  fi
}

check_folder "$REPO_ROOT/skills" "$BASE/skills"
[ "$WITH_AGENTS" -eq 0 ] || check_folder "$REPO_ROOT/agents" "$BASE/agents"

TAKEN=0
for destination in "${DESTINATIONS[@]}"; do
  if [ -e "$destination" ] && [ ! -L "$destination" ]; then
    echo "error: destination already exists and is not a symlink (move or remove it first): $destination" >&2
    TAKEN=1
  fi
done
[ "$TAKEN" -eq 0 ] || exit 1

install_item() { # <source> <destination>
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] $MODE $1 -> $2"
    return
  fi
  [ ! -L "$2" ] || rm "$2"
  if [ "$MODE" = "symlink" ]; then
    ln -sn "$1" "$2" # -n: never into the folder that a link at this place leads to
  else
    cp -R "$1" "$2"
  fi
  echo "installed ($MODE): $2"
}

if [ "$DRY_RUN" -eq 0 ]; then
  mkdir -p "$BASE/skills"
  [ "$WITH_AGENTS" -eq 0 ] || mkdir -p "$BASE/agents"
fi
for index in "${!SOURCES[@]}"; do
  install_item "${SOURCES[$index]}" "${DESTINATIONS[$index]}"
done

echo "done: $SKILL_COUNT skill(s), $AGENT_COUNT agent(s) ($MODE -> $BASE)"
