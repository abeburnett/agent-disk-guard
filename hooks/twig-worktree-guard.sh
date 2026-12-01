#!/usr/bin/env bash
# PreToolUse (Bash) wrapper delegating to the single-source Python implementation.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/twig-worktree-guard.py"
