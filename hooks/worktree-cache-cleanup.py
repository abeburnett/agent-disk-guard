#!/usr/bin/env python3
"""Cross-platform WorktreeRemove hook: prune matching BuildCache slot for removed worktree."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    cli = os.environ.get("AGENT_DISK_GUARD_BIN") or shutil.which("agent-disk-guard")
    if not cli:
        cli = str(Path(__file__).resolve().parent.parent / "bin" / "agent-disk-guard")
    if not os.path.isfile(cli):
        return 0
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    wt = data.get("worktree_path") or data.get("path") or ""
    if not isinstance(wt, str) or not wt:
        return 0
    norm = wt.replace("\\", "/")
    marker = "/.claude/worktrees/"
    if marker not in norm:
        return 0
    repo_root = norm.split(marker, 1)[0]
    repo_name = os.path.basename(repo_root)
    if not repo_name:
        return 0
    try:
        res = subprocess.run(
            [sys.executable, cli, "cache-path", "--no-mkdir", "derived", repo_name, wt],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            slot_dir = os.path.dirname(res.stdout.strip())
            if os.path.isdir(slot_dir):
                subprocess.run(
                    [sys.executable, cli, "reclaim", "--min-age-mins", "0", slot_dir],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                )
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
