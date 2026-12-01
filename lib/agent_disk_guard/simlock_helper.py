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

from .safety import is_mounted_writable, is_under


def simlock_installed() -> bool:
    return bool(shutil.which("simlock"))


def simlock_home(home: str | None = None) -> Path:
    return Path(home or os.path.expanduser("~")) / ".simlock"


def active_leases(home: str | None = None) -> list[tuple[str, str, str]]:
    """Query Simlock's state.db for active leases.

    Raises RuntimeError if state.db is missing, unreadable, or corrupt so callers
    never mistake a broken/missing DB for 0 active leases.
    """
    db = simlock_home(home) / "state.db"
    if not db.is_file():
        raise RuntimeError(f"Simlock lease database not found: {db}")
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as e:
        raise RuntimeError(f"Unable to open Simlock lease database {db}: {e}") from e
    try:
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(leases)").fetchall()
        }
        if not cols:
            raise RuntimeError(f"Simlock lease table missing in {db}")
        if "ttl_deadline" in cols:
            req_col = "requester_id" if "requester_id" in cols else "id"
            rows = conn.execute(
                f"SELECT id, {req_col}, datetime(ttl_deadline/1000,'unixepoch','localtime') "
                "FROM leases WHERE ttl_deadline > (CAST(strftime('%s','now') AS INTEGER) * 1000)"
            ).fetchall()
            return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
        if "released_at" in cols and "expires_at" in cols:
            holder_col = "holder" if "holder" in cols else "id"
            rows = conn.execute(
                f"SELECT id, {holder_col}, expires_at FROM leases "
                "WHERE released_at IS NULL AND expires_at > datetime('now')"
            ).fetchall()
            return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
        # Fallback: treat every row in leases as active fail-closed
        rows = conn.execute("SELECT id FROM leases").fetchall()
        return [(str(r[0]), "unknown", "unknown") for r in rows]
    except sqlite3.Error as e:
        raise RuntimeError(f"Simlock lease query failed on {db}: {e}") from e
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


def _restart_daemon() -> bool:
    res = subprocess.run(["simlock", "daemon", "start"], capture_output=True, text=True)
    if res.returncode != 0:
        print(
            f"simlock-cutover: WARN — failed to restart simlockd ({res.returncode}): "
            f"{res.stderr.strip() or res.stdout.strip()}"
        )
        return False
    return True


def run_simlock_cutover(
    cfg: dict[str, Any],
    wait: bool = False,
    poll_secs: int = 30,
    dry_run: bool = False,
    delete_old_root: bool = False,
    home: str | None = None,
) -> int:
    """Safely switch simlockd to an external deviceRoot once active leases hit 0.

    Owner-initiated only (never triggered automatically by background janitors).
    Restarts simlockd automatically if any post-stop safety check aborts, and preserves
    the staged old internal root by default unless `delete_old_root=True`.

    Returns:
      0  cutover completed (or already complete / simlock not installed / dry-run preview)
      1  daemon stop/start/verification or state.db failure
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
        if not isinstance(scfg, dict):
            print(f"simlock-cutover: malformed Simlock config in {cfg_file}")
            return 1
        new_root = scfg.get("drivers", {}).get("ios", {}).get("deviceRoot", "")
    except (OSError, json.JSONDecodeError) as e:
        print(f"simlock-cutover: unable to read {cfg_file}: {e}")
        return 1

    ext = cfg.get("external_drive")
    if not new_root or not ext or not (
        os.path.normpath(new_root) == os.path.normpath(ext)
        or is_under(os.path.normpath(new_root), os.path.normpath(ext))
    ):
        print("simlock-cutover: Simlock deviceRoot is not configured for an external drive; nothing to cut over.")
        return 0

    if not is_mounted_writable(ext):
        print(f"simlock-cutover: REFUSED — external drive {ext} is not mounted/writable.")
        return 2

    if not old_root.is_dir() or old_root.is_symlink():
        print(f"simlock-cutover: already cut over (old {old_root} absent; root={new_root}).")
        return 0

    while True:
        try:
            leases = active_leases(home)
        except RuntimeError as e:
            print(f"simlock-cutover: ABORTED — {e}")
            return 1
        if not leases:
            break
        print(f"simlock-cutover: {len(leases)} active lease(s): {leases}")
        if not wait or dry_run:
            print("Cutover deferred cleanly (no active session disrupted). Re-run when leases reach 0.")
            return 10
        print(f"Waiting {poll_secs}s for active leases to finish...")
        time.sleep(poll_secs)

    if dry_run:
        after_action = (
            "then remove staged old root"
            if delete_old_root
            else "and preserve staged old root (pass --delete-old-root to remove)"
        )
        print(
            f"[DRY-RUN] 0 active leases: would stop simlockd, stage {old_root}, "
            f"start simlockd on {new_root}, verify config, {after_action}."
        )
        return 0

    os.makedirs(new_root, exist_ok=True)
    print("simlock-cutover: 0 active leases. Stopping simlockd...")
    stop_res = subprocess.run(["simlock", "daemon", "stop"], capture_output=True, text=True)
    if stop_res.returncode != 0:
        print(f"simlock-cutover: ABORTED — `simlock daemon stop` failed ({stop_res.returncode}): {stop_res.stderr.strip() or stop_res.stdout.strip()}")
        return 1
    time.sleep(2)

    # Re-verify zero leases AFTER daemon stop before touching the old device root
    try:
        post_leases = active_leases(home)
    except RuntimeError as e:
        print(f"simlock-cutover: ABORTED after stop — {e}; restarting simlockd...")
        _restart_daemon()
        return 1
    if post_leases:
        print(f"simlock-cutover: ABORTED — lease acquired during stop: {post_leases}; restarting simlockd...")
        _restart_daemon()
        return 10

    # Stage old_root aside rather than deleting before restart & verification succeed
    staged_old = old_root.with_name(f"ios.cutover-old-{os.getpid()}")
    if staged_old.exists():
        print(f"simlock-cutover: ABORTED — stale staging dir exists: {staged_old}; restarting simlockd...")
        _restart_daemon()
        return 1
    try:
        os.rename(old_root, staged_old)
    except OSError as e:
        print(f"simlock-cutover: ABORTED — failed staging {old_root} -> {staged_old}: {e}; restarting simlockd...")
        _restart_daemon()
        return 1

    print(f"simlock-cutover: starting simlockd on {new_root}...")
    start_res = subprocess.run(["simlock", "daemon", "start"], capture_output=True, text=True)
    if start_res.returncode != 0:
        print(f"simlock-cutover: failed to restart simlockd ({start_res.returncode}); restoring {old_root}")
        os.rename(staged_old, old_root)
        return start_res.returncode

    verify_res = subprocess.run(
        ["simlock", "config", "get", "drivers.ios.deviceRoot"],
        capture_output=True, text=True,
    )
    reported = verify_res.stdout.strip().strip('"')
    if verify_res.returncode != 0 or os.path.normpath(reported) != os.path.normpath(new_root):
        print(
            f"simlock-cutover: ABORTED — verification mismatch (rc={verify_res.returncode}, "
            f"got={reported!r}, expected={new_root!r}); preserving staged old root at {staged_old}"
        )
        return 1

    if delete_old_root:
        print(f"simlock-cutover: verified active root {reported}. Removing staged old root {staged_old}...")
        shutil.rmtree(staged_old)
    else:
        print(f"simlock-cutover: verified active root {reported}. Preserved staged old root at {staged_old}")
        print(
            "Verify simulators on the new external root, then remove that staged directory "
            "explicitly or re-run with --delete-old-root."
        )
    print("simlock-cutover: complete.")
    return 0
