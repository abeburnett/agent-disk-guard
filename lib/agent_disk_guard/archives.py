"""Age-gated archiving (Dual-Drive) or lossless gzip compression (Single-Drive) for agent logs.

Never touches open files in lsof, never deletes Claude `memory/` directories, and
verifies SHA-256 checksums before unlinking any original file.
"""
from __future__ import annotations

import gzip
import os
import time
from pathlib import Path
from typing import Any

from .safety import collect_live_state, is_mounted_writable, sha256_file, verified_copy_file


def default_log_sources(home: str | None = None) -> list[tuple[str, str, tuple[str, ...]]]:
    base = Path(home or os.path.expanduser("~"))
    return [
        (str(base / ".codex" / "visualizations"), "codex-visualizations", ()),
        (str(base / ".codex" / "sessions"), "codex-sessions", ()),
        (str(base / ".claude" / "projects"), "claude-projects", ("memory",)),
    ]


def _archive_dir_to_external(
    src_root: str,
    dest_base: str,
    min_age_days: int,
    exclude_names: tuple[str, ...],
    open_paths: set[str],
    dry_run: bool,
) -> tuple[int, int]:
    if not os.path.isdir(src_root):
        return 0, 0
    cutoff = time.time() - min_age_days * 86400
    moved_files = 0
    moved_bytes = 0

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
            if not dry_run:
                verified_copy_file(src, dst)
                os.unlink(src)
            moved_files += 1
            moved_bytes += st.st_size

    if not dry_run:
        for root, _, _ in os.walk(src_root, topdown=False):
            if root == src_root:
                continue
            try:
                if not os.listdir(root):
                    os.rmdir(root)
            except OSError:
                pass
    return moved_files, moved_bytes


def _compress_jsonl_in_place(
    src_root: str,
    min_age_days: int,
    exclude_names: tuple[str, ...],
    open_paths: set[str],
    dry_run: bool,
) -> tuple[int, int]:
    """Losslessly gzip closed >min_age_days .jsonl transcripts in place (Single-Drive mode)."""
    if not os.path.isdir(src_root):
        return 0, 0
    cutoff = time.time() - min_age_days * 86400
    compressed_files = 0
    saved_bytes = 0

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
            if os.path.exists(dst):
                continue
            if dry_run:
                compressed_files += 1
                saved_bytes += int(st.st_size * 0.75)  # conservative estimate for dry-run
                continue
            orig_hash = sha256_file(src)
            with open(src, "rb") as fin, gzip.open(dst, "wb", compresslevel=6) as fout:
                while True:
                    chunk = fin.read(1024 * 1024)
                    if not chunk:
                        break
                    fout.write(chunk)
            # Verify round-trip decompressed hash before unlinking original
            import hashlib

            h = hashlib.sha256()
            with gzip.open(dst, "rb") as fcheck:
                while True:
                    chunk = fcheck.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
            if h.hexdigest() != orig_hash:
                os.unlink(dst)
                raise RuntimeError(f"gzip integrity verification failed for {src}")
            os.utime(dst, (st.st_atime, st.st_mtime))
            dst_size = os.path.getsize(dst)
            os.unlink(src)
            compressed_files += 1
            saved_bytes += max(0, st.st_size - dst_size)

    return compressed_files, saved_bytes


def run_archive_logs(
    cfg: dict[str, Any],
    min_age_days: int | None = None,
    compress_single_drive: bool = False,
    dry_run: bool = False,
    home: str | None = None,
    live_state: tuple[set[str], list[str]] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    age_days = min_age_days if min_age_days is not None else int(cfg.get("archives", {}).get("min_age_days", 30))
    open_paths, _ = live_state if live_state is not None else collect_live_state()
    sources = default_log_sources(home)

    ext = cfg.get("external_drive")
    archive_root = cfg.get("archive_root")

    if ext and archive_root:
        if not is_mounted_writable(ext):
            if not quiet:
                print(f"archive-logs: external drive {ext} is not mounted/writable; skipping.")
            return {"mode": "dual-drive-skipped", "files": 0, "bytes": 0}
        total_files = 0
        total_bytes = 0
        for src, sub, excl in sources:
            n, b = _archive_dir_to_external(
                src, os.path.join(archive_root, sub), age_days, excl, open_paths, dry_run
            )
            total_files += n
            total_bytes += b
            if n and not quiet:
                verb = "WOULD ARCHIVE" if dry_run else "ARCHIVED"
                print(f"  [{verb}] {n} file(s) ({b/1048576:.1f} MiB) {src} -> {archive_root}/{sub}")
        if not quiet:
            print(f"archive-logs summary: {total_files} file(s), {total_bytes/(1024**3):.2f} GiB")
        return {"mode": "dual-drive", "files": total_files, "bytes": total_bytes}

    # Single-Drive mode: never delete transcripts silently; only gzip when opted in
    if compress_single_drive or cfg.get("archives", {}).get("single_drive_compress_jsonl", False):
        total_files = 0
        total_saved = 0
        for src, _, excl in sources:
            n, saved = _compress_jsonl_in_place(src, age_days, excl, open_paths, dry_run)
            total_files += n
            total_saved += saved
            if n and not quiet:
                verb = "WOULD COMPRESS" if dry_run else "COMPRESSED"
                print(f"  [{verb}] {n} .jsonl file(s) (~{saved/1048576:.1f} MiB saved) in {src}")
        return {"mode": "single-drive-compress", "files": total_files, "bytes": total_saved}

    if not quiet:
        print(
            "archive-logs: Single-Drive mode never deletes transcripts automatically. "
            "Pass --compress to losslessly gzip closed >30d .jsonl logs in place, "
            "or attach an external SSD and run `agent-disk-guard setup`."
        )
    return {"mode": "single-drive-noop", "files": 0, "bytes": 0}
