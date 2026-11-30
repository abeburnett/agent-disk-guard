#!/usr/bin/env python3
"""Cross-platform SessionStart advisory hook: warn on low disk headroom or unmounted external SSD."""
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
        subprocess.run([sys.executable, cli, "check"], check=False, timeout=10)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
