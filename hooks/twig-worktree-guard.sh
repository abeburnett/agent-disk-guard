#!/usr/bin/env bash
# PreToolUse (Bash) guard: when `git-twig` is installed, block raw `git worktree add`
# and instruct the agent to use APFS CoW `git twig new` instead.
set -euo pipefail

if ! command -v git-twig >/dev/null 2>&1; then
  exit 0
fi

python3 -c '
import json
import re
import sys

try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)

tool_input = payload.get("tool_input") or {}
cmd = tool_input.get("command") or ""
if not isinstance(cmd, str) or "worktree" not in cmd:
    sys.exit(0)

# Match `git [-C <dir>] worktree add ...` (ignore git twig or other subcommands like list/prune/remove)
pattern = re.compile(r"(?:^|[;&|]\s*|&&\s*|\|\|\s*)git(?:\s+-C\s+\S+)?\s+worktree\s+add\b")
if not pattern.search(cmd):
    sys.exit(0)

# Allow explicit sparse --no-checkout worktrees (git-twig delegates those to stock git anyway)
if "--no-checkout" in cmd:
    sys.exit(0)

out = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": (
            "Blocked raw `git worktree add` because `git-twig` is installed. "
            "Use `git twig new -b <branch> <path> [start-point]` (or `git twig new --detach <path> <ref>`) "
            "so macOS APFS clones unchanged files copy-on-write instead of duplicating gigabytes."
        ),
    }
}
print(json.dumps(out))
'
