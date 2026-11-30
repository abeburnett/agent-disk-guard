"""Optional Simlock integration: zero-lease-checked external deviceRoot cutover & TTL setup."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

from .safety import is_mounted_writable


def simlock_installed() -> bool:
    return bool(shutil.which("simlock"))


def simlock_home(home: str | None = None) -> Path:
    return Path(home or os.path.expanduser("~")) / ".simlock"


def active_leases(home: str | None = None) -> list[tuple[str, str, str]]:
    db = simlock_home(home) / "state.db"
    if not db.is_file():
        return []
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT id, holder, expires_at FROM leases "
            "WHERE released_at IS NULL AND expires_at > datetime('now')"
        ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def configure_simlock(cfg: dict[str, Any], dry_run: bool = False) -> int:
    if not simlock_installed():
        print("simlock is not installed; skipping Simlock configuration.")
        return 0
    sim_cfg = cfg.get("simlock", {})
    ext = cfg.get("external_drive")
    dev_root = cfg.get("simlock_device_root")

    commands: list[list[str]] = [
        ["simlock", "config", "set", "idle.shutdownAfterMs", str(sim_cfg.get("idle_shutdown_ms", 600000))],
        ["simlock", "config", "set", "idle.deleteAfterMs", str(sim_cfg.get("idle_delete_ms", 172800000))],
        ["simlock", "config", "set", "warmPool.reserveRunning.ios", str(sim_cfg.get("warm_pool_ios", 2))],
    ]
    if ext and dev_root:
        if not is_mounted_writable(ext):
            print(f"simlock configure: external drive {ext} is not mounted/writable.")
            return 2
        if not dry_run:
            os.makedirs(dev_root, exist_ok=True)
        commands.insert(0, ["simlock", "config", "set", "drivers.ios.deviceRoot", dev_root])

    for cmd in commands:
        if dry_run:
            print("  [DRY-RUN]", " ".join(cmd))
        else:
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                print(f"simlock config failed ({' '.join(cmd)}): {res.stderr.strip() or res.stdout.strip()}")
                return res.returncode
    print("simlock configuration updated." + (" (dry-run)" if dry_run else ""))
    if ext and dev_root:
        print("Run `agent-disk-guard simlock-cutover` when active leases reach 0 to restart simlockd on the new root.")
    return 0


def run_simlock_cutover(
    cfg: dict[str, Any],
    wait: bool = False,
    poll_secs: int = 30,
    home: str | None = None,
) -> int:
    """Safely restart simlockd onto external deviceRoot once active leases hit 0.

    Returns:
      0  cutover completed (or already complete / simlock not installed)
      2  configured external drive not mounted/writable
      10 deferred cleanly because active Simlock leases are currently held
    """
    if not simlock_installed():
        return 0

    shome = simlock_home(home)
    old_root = shome / "devices" / "ios"
    cfg_file = shome / "config.json"
    if not cfg_file.is_file():
        return 0

    try:
        scfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        new_root = scfg.get("drivers", {}).get("ios", {}).get("deviceRoot", "")
    except (OSError, json.JSONDecodeError):
        return 0

    ext = cfg.get("external_drive")
    if not new_root or not ext or not new_root.startswith(ext):
        print("simlock-cutover: Simlock deviceRoot is not configured for an external drive; nothing to cut over.")
        return 0

    if not is_mounted_writable(ext):
        print(f"simlock-cutover: REFUSED — external drive {ext} is not mounted/writable.")
        return 2

    if not old_root.is_dir():
        print(f"simlock-cutover: already cut over (old {old_root} absent; root={new_root}).")
        return 0

    while True:
        leases = active_leases(home)
        if not leases:
            break
        print(f"simlock-cutover: {len(leases)} active lease(s): {leases}")
        if not wait:
            print("Cutover deferred cleanly (no active session disrupted). Re-run when leases reach 0.")
            return 10
        print(f"Waiting {poll_secs}s for active leases to finish...")
        time.sleep(poll_secs)

    os.makedirs(new_root, exist_ok=True)
    print("simlock-cutover: 0 active leases. Stopping simlockd...")
    subprocess.run(["simlock", "daemon", "stop"], check=False)
    time.sleep(2)
    print(f"simlock-cutover: removing old internal simulator root {old_root}...")
    shutil.rmtree(old_root)
    print(f"simlock-cutover: starting simlockd on {new_root}...")
    res = subprocess.run(["simlock", "daemon", "start"], capture_output=True, text=True)
    if res.returncode != 0:
        print(f"simlock-cutover: failed to restart simlockd: {res.stderr.strip() or res.stdout.strip()}")
        return res.returncode
    print("simlock-cutover: complete.")
    return 0
