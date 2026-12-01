#!/usr/bin/env bash
# Wrapper delegating BuildCache slot cleanup to hooks/worktree-cache-cleanup.py.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/worktree-cache-cleanup.py"
