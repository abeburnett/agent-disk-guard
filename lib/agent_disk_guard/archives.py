"""Age-gated archiving (Dual-Drive) or lossless gzip compression (Single-Drive) for agent logs.

Safety guarantees:
  - Fails closed if live process inspection is incomplete.
  - Preserves excluded trees (e.g. Claude `memory/`) during both archiving and empty-dir cleanup.
  - Never overwrites an existing differing archive on filename collision.
  - Re-verifies (st_dev, st_ino, st_size, st_mtime_ns) and targeted open-handle status after
    SHA-256 verification and immediately before unlinking any original.
"""
from __future__ import annotations

import errno
import gzip
import hashlib
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from .safety import (
    is_mounted_writable,
    path_has_open_handles,
    sha256_file,
    unpack_live_state,
    verified_copy_file,
)


def default_log_sources(home: str | None = None) -> list[tuple[str, str, tuple[str, ...]]]:
    base = Path(home or os.path.expanduser("~"))
    return [
        (str(base / ".codex" / "visualizations"), "codex-visualizations", ()),
        (str(base / ".codex" / "sessions"), "codex-sessions", ()),
        (str(base / ".claude" / "projects"), "claude-projects", ("memory",)),
    ]


def _stat_sig(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _path_has_excluded_component(rel: str, exclude_names: tuple[str, ...]) -> bool:
    if not exclude_names:
        return False
    parts = Path(rel).parts
    return any(p in exclude_names for p in parts)


def _archive_dir_to_external(
    src_root: str,
    dest_base: str,
    min_age_days: int,
    exclude_names: tuple[str, ...],
    open_paths: set[str],
    dry_run: bool,
    live_recheck: bool = True,
    archive_root: str | None = None,
    quiet: bool = True,
) -> tuple[int, int, int, str | None]:
    if not os.path.isdir(src_root) or os.path.islink(src_root):
        return 0, 0, 0, None
    cutoff = time.time() - min_age_days * 86400
    moved_files = 0
    moved_bytes = 0
    errors = 0
    root_guard = archive_root or dest_base

    for root, dirs, files in os.walk(src_root):
        dirs[:] = [
            d for d in dirs if d not in exclude_names and not os.path.islink(os.path.join(root, d))
        ]
        for fn in files:
            if fn in exclude_names or fn == ".DS_Store":
                continue
            src = os.path.join(root, fn)
            if os.path.islink(src):
                continue
            try:
                st = os.lstat(src)
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                continue
            if os.path.realpath(src) in open_paths or src in open_paths:
                continue
            rel = os.path.relpath(src, src_root)
            dst = os.path.join(dest_base, rel)
            if dry_run:
                moved_files += 1
                moved_bytes += st.st_size
                continue
            try:
                before_sig = _stat_sig(st)
                verified_copy_file(src, dst, allow_existing_identical=True)
                # Re-verify source did not change or reopen during copy before unlinking
                after_st = os.lstat(src)
                if _stat_sig(after_st) != before_sig:
                    errors += 1
                    continue
                if live_recheck:
                    is_open, ok = path_has_open_handles(src)
                    if not ok or is_open:
                        continue
                os.unlink(src)
                moved_files += 1
                moved_bytes += st.st_size
            except OSError as e:
                errors += 1
                fn_targets = (e.filename, getattr(e, "filename2", None))
                is_dest_eperm = e.errno == errno.EPERM and (
                    any(
                        fn and (fn == root_guard or str(fn).startswith(root_guard + os.sep))
                        for fn in fn_targets
                    )
                    or not os.access(dest_base, os.W_OK)
                )
                if is_dest_eperm:
                    msg = (
                        f"destination {dest_base} returned EPERM ({e}); "
                        "skipping remaining files for this archive root (all sources preserved). "
                        "Background macOS LaunchAgents lack external-volume write permission — "
                        "run `agent-disk-guard archive-logs` in a foreground terminal to archive."
                    )
                    if not quiet:
                        print(f"  [WARN] {msg}", flush=True)
                    return moved_files, moved_bytes, errors, msg
            except (FileExistsError, RuntimeError):
                errors += 1

    if not dry_run:
        for root, _, _ in os.walk(src_root, topdown=False):
            if root == src_root:
                continue
            rel = os.path.relpath(root, src_root)
            if _path_has_excluded_component(rel, exclude_names):
                continue
            try:
                if not os.listdir(root):
                    os.rmdir(root)
            except OSError:
                pass
    return moved_files, moved_bytes, errors, None


def _compress_jsonl_in_place(
    src_root: str,
    min_age_days: int,
    exclude_names: tuple[str, ...],
    open_paths: set[str],
    dry_run: bool,
    live_recheck: bool = True,
) -> tuple[int, int, int]:
    """Losslessly gzip closed >min_age_days .jsonl transcripts in place (Single-Drive mode)."""
    if not os.path.isdir(src_root) or os.path.islink(src_root):
        return 0, 0, 0
    cutoff = time.time() - min_age_days * 86400
    compressed_files = 0
    saved_bytes = 0
    errors = 0

    for root, dirs, files in os.walk(src_root):
        dirs[:] = [
            d for d in dirs if d not in exclude_names and not os.path.islink(os.path.join(root, d))
        ]
        for fn in files:
            if not fn.endswith(".jsonl") or fn in exclude_names:
                continue
            src = os.path.join(root, fn)
            if os.path.islink(src):
                continue
            try:
                st = os.lstat(src)
            except OSError:
                continue
            if st.st_mtime >= cutoff or st.st_size < 4096:
                continue
            if os.path.realpath(src) in open_paths or src in open_paths:
                continue
            dst = src + ".gz"
            if os.path.lexists(dst):
                continue
            if dry_run:
                compressed_files += 1
                saved_bytes += int(st.st_size * 0.75)
                continue

            before_sig = _stat_sig(st)
            fd, tmp_name = tempfile.mkstemp(prefix=".adg-gz-", suffix=".gz.tmp", dir=root)
            try:
                os.close(fd)
                orig_hash = sha256_file(src)
                with open(src, "rb") as fin, gzip.open(tmp_name, "wb", compresslevel=6) as fout:
                    while True:
                        chunk = fin.read(1024 * 1024)
                        if not chunk:
                            break
                        fout.write(chunk)
                # Verify round-trip decompressed hash
                h = hashlib.sha256()
                with gzip.open(tmp_name, "rb") as fcheck:
                    while True:
                        chunk = fcheck.read(1024 * 1024)
                        if not chunk:
                            break
                        h.update(chunk)
                if h.hexdigest() != orig_hash:
                    raise RuntimeError(f"gzip integrity verification failed for {src}")
                # Confirm source was not appended/reopened during compression
                after_st = os.lstat(src)
                if _stat_sig(after_st) != before_sig:
                    os.unlink(tmp_name)
                    errors += 1
                    continue
                if live_recheck:
                    is_open, ok = path_has_open_handles(src)
                    if not ok or is_open:
                        os.unlink(tmp_name)
                        continue
                os.utime(tmp_name, (st.st_atime, st.st_mtime))
                if os.path.lexists(dst):
                    os.unlink(tmp_name)
                    errors += 1
                    continue
                try:
                    os.link(tmp_name, dst)
                    os.unlink(tmp_name)
                except OSError:
                    os.replace(tmp_name, dst)
                dst_size = os.path.getsize(dst)
                os.unlink(src)
                compressed_files += 1
                saved_bytes += max(0, st.st_size - dst_size)
            except (OSError, RuntimeError):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                errors += 1

    return compressed_files, saved_bytes, errors


def run_archive_logs(
    cfg: dict[str, Any],
    min_age_days: int | None = None,
    compress_single_drive: bool = False,
    dry_run: bool = False,
    home: str | None = None,
    live_state: tuple[set[str], list[str]] | tuple[set[str], list[str], bool] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    age_days = min_age_days if min_age_days is not None else int(cfg.get("archives", {}).get("min_age_days", 30))
    open_paths, _, scan_ok = unpack_live_state(live_state)
    live_recheck = live_state is None
    if not scan_ok:
        if not quiet:
            print("archive-logs: live process inspection incomplete; holding all logs fail-closed.")
        return {"mode": "held-incomplete-scan", "files": 0, "bytes": 0, "errors": 1}

    sources = default_log_sources(home)
    ext = cfg.get("external_drive")
    archive_root = cfg.get("archive_root")

    if ext and archive_root:
        if not is_mounted_writable(ext):
            if not quiet:
                print(f"archive-logs: external drive {ext} is not mounted/writable; skipping.")
            return {"mode": "dual-drive-skipped", "files": 0, "bytes": 0, "errors": 0}
        total_files = 0
        total_bytes = 0
        total_errors = 0
        eperm_warnings: list[str] = []
        for src, sub, excl in sources:
            n, b, err, eperm_msg = _archive_dir_to_external(
                src, os.path.join(archive_root, sub), age_days, excl, open_paths, dry_run,
                live_recheck=live_recheck,
                archive_root=archive_root,
                quiet=quiet,
            )
            total_files += n
            total_bytes += b
            total_errors += err
            if eperm_msg:
                eperm_warnings.append(eperm_msg)
            if n and not quiet:
                verb = "WOULD ARCHIVE" if dry_run else "ARCHIVED"
                print(f"  [{verb}] {n} file(s) ({b/1048576:.1f} MiB) {src} -> {archive_root}/{sub}")
        if not quiet:
            print(f"archive-logs summary: {total_files} file(s), {total_bytes/(1024**3):.2f} GiB")
        return {
            "mode": "dual-drive",
            "files": total_files,
            "bytes": total_bytes,
            "errors": total_errors,
            "eperm_warnings": eperm_warnings,
        }

    # Single-Drive mode: never delete transcripts silently; only gzip when opted in
    if compress_single_drive or cfg.get("archives", {}).get("single_drive_compress_jsonl", False):
        total_files = 0
        total_saved = 0
        total_errors = 0
        for src, _, excl in sources:
            n, saved, err = _compress_jsonl_in_place(
                src, age_days, excl, open_paths, dry_run, live_recheck=live_recheck
            )
            total_files += n
            total_saved += saved
            total_errors += err
            if n and not quiet:
                verb = "WOULD COMPRESS" if dry_run else "COMPRESSED"
                print(f"  [{verb}] {n} .jsonl file(s) (~{saved/1048576:.1f} MiB saved) in {src}")
        return {"mode": "single-drive-compress", "files": total_files, "bytes": total_saved, "errors": total_errors}

    if not quiet:
        print(
            "archive-logs: Single-Drive mode never deletes transcripts automatically. "
            "Pass --compress to losslessly gzip closed >30d .jsonl logs in place, "
            "or attach an external SSD and run `agent-disk-guard setup`."
        )
    return {"mode": "single-drive-noop", "files": 0, "bytes": 0, "errors": 0}
