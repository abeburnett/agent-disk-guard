"""Bounded capture, screenshot, and .xcresult retention engine.

Prevents visual-proof captures, survey outputs, and Xcode .xcresult bundles from
growing unboundedly on either a single-drive laptop or an external SSD.

Expected layout under <runs_root>:
  <runs_root>/<repo>/<lane>/<run-dir-or-xcresult>
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from .safety import (
    dir_kb,
    is_in_use,
    newest_mtime_checked,
    unpack_live_state,
    verified_copy_file,
)


class ArchiveConflictError(RuntimeError):
    """Raised when archiving would overwrite an existing archive or drop unarchivable entries."""


def _tree_has_symlinks(src: Path) -> bool:
    if src.is_symlink():
        return True
    if src.is_file():
        return False
    walk_errors: list[OSError] = []

    def _on_err(err: OSError) -> None:
        walk_errors.append(err)

    for root, dirs, files in os.walk(src, followlinks=False, onerror=_on_err):
        for d in dirs:
            if os.path.islink(os.path.join(root, d)):
                return True
        for fn in files:
            if os.path.islink(os.path.join(root, fn)):
                return True
    if walk_errors:
        raise walk_errors[0]
    return False


def _archive_tree_verified(src: Path, dst: Path) -> None:
    """Copy `src` into a fresh staged archive under `dst.parent`, verify every file's
    SHA-256, store generated SHA256SUMS outside the copied `payload/` tree so source
    files named `SHA256SUMS` are never clobbered, and publish atomically only if `dst`
    does not already exist."""
    if _tree_has_symlinks(src):
        raise ArchiveConflictError(f"Refusing to archive run containing symlinks: {src}")
    if dst.is_symlink() or os.path.lexists(dst):
        raise ArchiveConflictError(f"Archive destination already exists (refusing overwrite): {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.parent.is_symlink():
        raise ArchiveConflictError(f"Refusing symlink archive parent: {dst.parent}")

    stage = Path(tempfile.mkdtemp(prefix=f".stage-{dst.name}-", dir=str(dst.parent)))
    payload_dir = stage / "payload"
    payload_dir.mkdir(parents=True, exist_ok=True)
    sums: list[str] = []
    walk_errors: list[OSError] = []

    def _on_err(err: OSError) -> None:
        walk_errors.append(err)

    try:
        if src.is_file():
            digest = verified_copy_file(src, payload_dir / src.name, allow_existing_identical=False)
            sums.append(f"{digest}  payload/{src.name}\n")
        else:
            for root, dirs, files in os.walk(src, followlinks=False, onerror=_on_err):
                if walk_errors:
                    raise walk_errors[0]
                rel_root = os.path.relpath(root, src)
                dst_root = payload_dir if rel_root == "." else payload_dir / rel_root
                dst_root.mkdir(parents=True, exist_ok=True)
                for d in dirs:
                    if os.path.islink(os.path.join(root, d)):
                        raise ArchiveConflictError(f"Symlink encountered during archive: {os.path.join(root, d)}")
                for fn in sorted(files):
                    sp = Path(root) / fn
                    if sp.is_symlink():
                        raise ArchiveConflictError(f"Symlink encountered during archive: {sp}")
                    dp = dst_root / fn
                    rel = os.path.relpath(sp, src)
                    digest = verified_copy_file(sp, dp, allow_existing_identical=False)
                    sums.append(f"{digest}  payload/{rel}\n")
            if walk_errors:
                raise walk_errors[0]

        (stage / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")
        if os.path.lexists(dst):
            raise ArchiveConflictError(f"Archive destination appeared before publish: {dst}")
        os.rename(stage, dst)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _discover_lane_runs(runs_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Return { 'repo/lane': [ {path, mtime, mtime_ok, kb, is_xcresult}, ... ] } sorted newest-first."""
    lanes: dict[str, list[dict[str, Any]]] = {}
    if not runs_root.is_dir() or runs_root.is_symlink():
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
                mtime, mtime_ok = newest_mtime_checked(real)
                items.append(
                    {
                        "path": real,
                        "name": entry.name,
                        "lane": lane_key,
                        "mtime": mtime,
                        "mtime_ok": mtime_ok,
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
    live_state: tuple[set[str], list[str]] | tuple[set[str], list[str], bool] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    root = Path(runs_root)
    if not root.is_dir() or root.is_symlink():
        if not quiet:
            print(f"prune-captures: runs directory not found ({root}); nothing to prune.")
        return {"pruned": 0, "archived": 0, "held": 0, "reclaimed_kb": 0, "kept": 0, "errors": 0}

    open_paths, active_build_cmds, scan_ok = unpack_live_state(live_state)
    lanes = _discover_lane_runs(root)
    now = time.time()
    age_cutoff = now - (max_age_days * 86400)
    recent_cutoff = now - (min_age_mins * 60)

    # Pre-classify which runs are held (recent, open handle, incomplete scan) BEFORE budget math
    # so held runs remain counted in total_kb and never block eligible runs from eviction.
    hold_reason_by_path: dict[str, str] = {}
    for items in lanes.values():
        for item in items:
            p = item["path"]
            if not scan_ok:
                hold_reason_by_path[p] = "incomplete process scan"
                continue
            if not item["mtime_ok"] or item["mtime"] >= recent_cutoff:
                hold_reason_by_path[p] = "recent" if item["mtime_ok"] else "incomplete age scan"
                continue
            in_use, reason = is_in_use(p, open_paths, active_build_cmds)
            if in_use:
                hold_reason_by_path[p] = reason

    to_prune: list[tuple[dict[str, Any], str]] = []
    surviving: list[dict[str, Any]] = []
    held_skipped: list[tuple[dict[str, Any], str]] = []

    # Pass 1: per-lane keep-last floor + genuine max-age-days expiration
    for _, items in lanes.items():
        for idx, item in enumerate(items):
            if idx < keep_last:
                surviving.append(item)
            elif max_age_days <= 0 or item["mtime"] < age_cutoff:
                p = item["path"]
                if p in hold_reason_by_path:
                    held_skipped.append((item, hold_reason_by_path[p]))
                    surviving.append(item)
                else:
                    to_prune.append((item, f"older than {max_age_days}d (rank #{idx + 1})"))
            else:
                surviving.append(item)

    # Pass 2: global max_gb budget across surviving runs (never evict held runs; never drop below 1 newest per lane)
    max_kb = int(max_gb * 1024 * 1024)
    lane_remaining: dict[str, int] = {}
    for item in surviving:
        lane_remaining[item["lane"]] = lane_remaining.get(item["lane"], 0) + 1

    total_kb = sum(item["kb"] for item in surviving)
    if max_gb > 0 and total_kb > max_kb:
        # Evict oldest ELIGIBLE surviving runs first while keeping >= 1 per lane
        for item in sorted(surviving, key=lambda r: r["mtime"]):
            if total_kb <= max_kb:
                break
            p = item["path"]
            if p in hold_reason_by_path:
                held_skipped.append((item, hold_reason_by_path[p]))
                continue
            if lane_remaining[item["lane"]] <= 1:
                continue
            lane_remaining[item["lane"]] -= 1
            total_kb -= item["kb"]
            to_prune.append((item, f"exceeds {max_gb:.1f} GiB capture budget"))

    # Deduplicate held report entries
    seen_held: set[str] = set()
    held = 0
    for item, reason in held_skipped:
        if item["path"] not in seen_held:
            seen_held.add(item["path"])
            held += 1
            if not quiet:
                print(f"  [HOLD: {reason}] {item['path']}")

    pruned_paths = {item["path"] for item, _ in to_prune}
    kept_count = sum(1 for item in surviving if item["path"] not in pruned_paths)

    pruned = 0
    archived = 0
    reclaimed_kb = 0
    errors = 0

    for item, why in to_prune:
        p = item["path"]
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
        except (OSError, ArchiveConflictError, RuntimeError) as e:
            errors += 1
            kept_count += 1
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
        "errors": errors,
    }
