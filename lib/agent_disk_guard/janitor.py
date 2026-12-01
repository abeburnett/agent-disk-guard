"""Daily low-priority background storage janitor (LaunchAgent entrypoint)."""
from __future__ import annotations

import datetime as dt
import os
import subprocess
from typing import Any

from .archives import run_archive_logs
from .captures import prune_captures
from .reclaim import run_reclaim
from .safety import free_gib, internal_volume_mount, is_mounted_writable
from .simlock_helper import run_simlock_cutover


def _log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _prune_dead_worktrees(workspace_roots: list[str]) -> int:
    pruned = 0
    seen: set[str] = set()
    for root in workspace_roots:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if not os.path.exists(os.path.join(entry.path, ".git")):
                continue
            real = os.path.realpath(entry.path)
            if real in seen:
                continue
            seen.add(real)
            try:
                res = subprocess.run(
                    ["git", "-C", real, "worktree", "prune", "-v"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if res.stdout.strip():
                    pruned += len(res.stdout.strip().splitlines())
            except Exception:
                pass
    return pruned


def run_janitor(cfg: dict[str, Any], dry_run: bool = False) -> int:
    mount = internal_volume_mount()
    before = free_gib(mount)
    _log(f"agent-disk-guard janitor start (mode={cfg.get('mode')}, internal free={before:.2f} GiB)")

    had_failure = False

    # 1. Reclaim stale rebuildable caches (>48h by default)
    res = run_reclaim(cfg, janitor=True, dry_run=dry_run, quiet=True)
    _log(
        f"reclaim: deleted={res['deleted_count']} "
        f"(chrome_clones={res['chrome_clone_count']}, chrome_headless={res['chrome_headless_count']}), "
        f"held={res['held_count']}, errors={res['errors']}, non_chrome_gb={res['deleted_kb']/1048576:.2f}"
    )
    if res["errors"] > 0 or not res.get("scan_complete", True):
        had_failure = True

    # 2. Enforce capture & .xcresult retention bounds
    cap_cfg = cfg.get("captures", {})
    runs_root = cfg.get("runs_root")
    if runs_root and os.path.isdir(runs_root):
        cap_res = prune_captures(
            runs_root,
            keep_last=int(cap_cfg.get("keep_last", 3)),
            max_age_days=int(cap_cfg.get("max_age_days", 14)),
            max_gb=float(cap_cfg.get("max_gb", 10.0)),
            dry_run=dry_run,
            quiet=True,
        )
        if cap_res["pruned"] or cap_res.get("errors"):
            _log(
                f"captures: pruned={cap_res['pruned']} ({cap_res['reclaimed_kb']/1048576:.2f} GiB), "
                f"kept={cap_res['kept']}, held={cap_res['held']}, errors={cap_res.get('errors', 0)}"
            )
        if cap_res.get("errors", 0) > 0:
            had_failure = True

    # 3. Archive >30d agent logs (Dual-Drive) or compress if opted in (Single-Drive)
    ext = cfg.get("external_drive")
    if ext and not is_mounted_writable(ext):
        _log(f"external drive {ext} unmounted; skipped log archiving & Simlock cutover")
    else:
        arch_res = run_archive_logs(cfg, dry_run=dry_run, quiet=True)
        if arch_res["files"] or arch_res.get("errors"):
            _log(
                f"archives ({arch_res['mode']}): {arch_res['files']} file(s), "
                f"{arch_res['bytes']/1048576:.1f} MiB, errors={arch_res.get('errors', 0)}"
            )
        if arch_res.get("errors", 0) > 0:
            had_failure = True

    # 4. Prune dead git worktree registrations (metadata only)
    if not dry_run:
        pruned_wt = _prune_dead_worktrees(cfg.get("workspace_roots", []))
        if pruned_wt:
            _log(f"worktrees: pruned {pruned_wt} dead registration(s)")

    # 5. Auto-complete staged Simlock external cutover if leases == 0
    if not dry_run and ext and is_mounted_writable(ext):
        rc = run_simlock_cutover(cfg, wait=False)
        if rc == 10:
            _log("simlock-cutover deferred: active leases present")
        elif rc != 0:
            _log(f"simlock-cutover failed with exit code {rc}")
            had_failure = True

    after = free_gib(mount)
    _log(f"agent-disk-guard janitor done (internal free={after:.2f} GiB, delta={after - before:+.2f} GiB, ok={not had_failure})")
    return 1 if had_failure else 0
