"""Bounded capture, screenshot, and .xcresult retention engine.

Prevents visual-proof captures, survey outputs, and Xcode .xcresult bundles from
growing unboundedly on either a single-drive MacBook or an external SSD.

Expected layout under <runs_root>:
  <runs_root>/<repo>/<lane>/<run-dir-or-xcresult>
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from .safety import (
    collect_live_state,
    dir_kb,
    is_in_use,
    newest_mtime,
    verified_copy_file,
)


def _archive_tree_verified(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    sums: list[str] = []
    if src.is_file():
        digest = verified_copy_file(src, dst / src.name)
        sums.append(f"{digest}  {src.name}\n")
    else:
        for root, dirs, files in os.walk(src):
            rel_root = os.path.relpath(root, src)
            dst_root = dst if rel_root == "." else dst / rel_root
            dst_root.mkdir(parents=True, exist_ok=True)
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            for fn in sorted(files):
                sp = Path(root) / fn
                if sp.is_symlink():
                    continue
                dp = dst_root / fn
                rel = os.path.relpath(sp, src)
                digest = verified_copy_file(sp, dp)
                sums.append(f"{digest}  {rel}\n")
    (dst / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")


def _discover_lane_runs(runs_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Return { 'repo/lane': [ {path, mtime, kb, is_xcresult}, ... ] } sorted newest-first."""
    lanes: dict[str, list[dict[str, Any]]] = {}
    if not runs_root.is_dir():
        return lanes

    for repo_dir in sorted(runs_root.iterdir()):
        if not repo_dir.is_dir() or repo_dir.is_symlink() or repo_dir.name.startswith("."):
            continue
        for lane_dir in sorted(repo_dir.iterdir()):
            if not lane_dir.is_dir() or lane_dir.is_symlink() or lane_dir.name.startswith("."):
                continue
            lane_key = f"{repo_dir.name}/{lane_dir.name}"
            items: list[dict[str, Any]] = []
            for entry in lane_dir.iterdir():
                if entry.is_symlink() or entry.name.startswith("."):
                    continue
                real = os.path.realpath(entry)
                items.append(
                    {
                        "path": real,
                        "name": entry.name,
                        "lane": lane_key,
                        "mtime": newest_mtime(real),
                        "kb": dir_kb(real),
                        "is_xcresult": entry.name.endswith(".xcresult"),
                    }
                )
            items.sort(key=lambda r: r["mtime"], reverse=True)
            if items:
                lanes[lane_key] = items
    return lanes


def prune_captures(
    runs_root: str | Path,
    keep_last: int = 3,
    max_age_days: int = 14,
    max_gb: float = 10.0,
    min_age_mins: int = 30,
    archive_to: str | Path | None = None,
    dry_run: bool = False,
    live_state: tuple[set[str], list[str]] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    root = Path(runs_root)
    if not root.is_dir():
        if not quiet:
            print(f"prune-captures: runs directory not found ({root}); nothing to prune.")
        return {"pruned": 0, "archived": 0, "held": 0, "reclaimed_kb": 0, "kept": 0}

    open_paths, active_build_cmds = live_state if live_state is not None else collect_live_state()
    lanes = _discover_lane_runs(root)
    now = time.time()
    age_cutoff = now - (max_age_days * 86400)
    recent_cutoff = now - (min_age_mins * 60)

    to_prune: list[tuple[dict[str, Any], str]] = []
    surviving: list[dict[str, Any]] = []

    # Pass 1: per-lane keep-last & max-age-days policy
    for lane_key, items in lanes.items():
        for idx, item in enumerate(items):
            if idx < keep_last:
                surviving.append(item)
            elif item["mtime"] < age_cutoff:
                to_prune.append((item, f"older than {max_age_days}d (rank #{idx + 1})"))
            else:
                # Beyond keep_last even if within max_age_days
                to_prune.append((item, f"exceeds keep-last={keep_last} (rank #{idx + 1})"))

    # Pass 2: global max_gb budget across surviving runs (never drop below 1 newest per lane)
    max_kb = int(max_gb * 1024 * 1024)
    lane_remaining: dict[str, int] = {}
    for item in surviving:
        lane_remaining[item["lane"]] = lane_remaining.get(item["lane"], 0) + 1

    total_kb = sum(item["kb"] for item in surviving)
    if max_gb > 0 and total_kb > max_kb:
        # Prune oldest surviving items first while keeping >= 1 per lane
        for item in sorted(surviving, key=lambda r: r["mtime"]):
            if total_kb <= max_kb:
                break
            if lane_remaining[item["lane"]] <= 1:
                continue
            lane_remaining[item["lane"]] -= 1
            total_kb -= item["kb"]
            to_prune.append((item, f"exceeds {max_gb:.1f} GiB capture budget"))

    pruned_paths = {item["path"] for item, _ in to_prune}
    kept_count = sum(1 for item in surviving if item["path"] not in pruned_paths)

    pruned = 0
    archived = 0
    held = 0
    reclaimed_kb = 0

    for item, why in to_prune:
        p = item["path"]
        if item["mtime"] >= recent_cutoff:
            held += 1
            if not quiet:
                print(f"  [HOLD: recent] {p}")
            continue
        in_use, reason = is_in_use(p, open_paths, active_build_cmds)
        if in_use:
            held += 1
            if not quiet:
                print(f"  [HOLD: {reason}] {p}")
            continue

        gb = item["kb"] / 1048576
        if dry_run:
            action = "WOULD ARCHIVE+PRUNE" if archive_to else "WOULD PRUNE"
            if not quiet:
                print(f"  [{action} {gb:6.2f} GiB] ({why}) {p}")
            pruned += 1
            reclaimed_kb += item["kb"]
            continue

        try:
            if archive_to:
                dest = Path(archive_to) / item["lane"] / item["name"]
                _archive_tree_verified(Path(p), dest)
                archived += 1
            if os.path.isdir(p):
                shutil.rmtree(p)
            else:
                os.unlink(p)
            pruned += 1
            reclaimed_kb += item["kb"]
            if not quiet:
                verb = "ARCHIVED+PRUNED" if archive_to else "PRUNED"
                print(f"  [{verb} {gb:6.2f} GiB] ({why}) {p}")
        except OSError as e:
            if not quiet:
                print(f"  [ERROR] {p}: {e}")

    if not quiet:
        print(
            f"prune-captures summary: {pruned} {'matched' if dry_run else 'pruned'} "
            f"({reclaimed_kb/1048576:.2f} GiB), {archived} archived, {kept_count} kept, {held} held."
        )
    return {
        "pruned": pruned,
        "archived": archived,
        "held": held,
        "reclaimed_kb": reclaimed_kb,
        "kept": kept_count,
    }
