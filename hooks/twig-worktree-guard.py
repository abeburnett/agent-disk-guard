#!/usr/bin/env python3
"""Cross-platform PreToolUse (Bash) guard: redirect raw `git worktree add` to `git twig new`."""
import json
import re
import shutil
import sys


def main() -> int:
    if not shutil.which("git-twig"):
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    tool_input = payload.get("tool_input") or {}
    cmd = tool_input.get("command") or ""
    if not isinstance(cmd, str) or "worktree" not in cmd:
        return 0
    pattern = re.compile(r"(?:^|[;&|]\s*|&&\s*|\|\|\s*)git(?:\s+-C\s+\S+)?\s+worktree\s+add\b")
    if not pattern.search(cmd) or "--no-checkout" in cmd:
        return 0
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "Blocked raw `git worktree add` because `git-twig` is installed. "
                "Use `git twig new -b <branch> <path> [start-point]` (or `git twig new --detach <path> <ref>`) "
                "so your filesystem (APFS / XFS / Btrfs / ReFS Dev Drive) clones unchanged files copy-on-write."
            ),
        }
    }
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
