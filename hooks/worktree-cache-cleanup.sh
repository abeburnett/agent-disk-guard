#!/usr/bin/env bash
# WorktreeRemove hook: prune the matching centralized BuildCache slot for the
# removed worktree using `agent-disk-guard reclaim` (live-safe, allowlisted).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLI="${AGENT_DISK_GUARD_BIN:-$(command -v agent-disk-guard 2>/dev/null || echo "$SCRIPT_DIR/../bin/agent-disk-guard")}"
[ -x "$CLI" ] || exit 0

WORKTREE_PATH="$(python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
p = data.get("worktree_path") or data.get("path") or ""
if isinstance(p, str) and p:
    print(p)
' || true)"

[ -n "$WORKTREE_PATH" ] || exit 0

# Derive repo name from parent checkout when worktree sits under <repo>/.claude/worktrees/<name>
REPO_NAME=""
if [[ "$WORKTREE_PATH" == */.claude/worktrees/* ]]; then
  REPO_ROOT="${WORKTREE_PATH%%/.claude/worktrees/*}"
  REPO_NAME="$(basename "$REPO_ROOT")"
fi

if [ -n "$REPO_NAME" ]; then
  DERIVED_PATH="$("$CLI" cache-path --no-mkdir derived "$REPO_NAME" "$WORKTREE_PATH" 2>/dev/null || true)"
  if [ -n "$DERIVED_PATH" ]; then
    SLOT_DIR="$(dirname "$DERIVED_PATH")"
    if [ -d "$SLOT_DIR" ]; then
      "$CLI" reclaim --min-age-mins 0 "$SLOT_DIR" >/dev/null 2>&1 || true
    fi
  fi
fi

exit 0
