"""Allowlisted, live-safe cache reclamation (lsof + active-build + mtime guarded).

Safety guarantees:
  - Strictly limited to verified rebuildable cache patterns; refuses arbitrary paths.
  - Never follows symlinks.
  - Skips any target with an open handle, live process cwd, or active build reference.
  - Enforces minimum mtime age before deleting so running tools are never raced.
  - Reports actual physical GiB delta on the internal volume via statvfs.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import time
from typing import Any

from .platform_os import agent_tmp_roots, chrome_headless_roots, is_macos
from .safety import (
    collect_live_state,
    dir_kb,
    free_gib,
    internal_volume_mount,
    is_in_use,
    is_under,
    newest_mtime,
)

GLOBAL_DD_PROTECTED = {
    "ModuleCache.noindex",
    "SDKStatCaches.noindex",
    "SDKExplicitPrecompiledModules",
    "SymbolCache.noindex",
    "CompilationCache.noindex",
}

DERIVED_DIR_RE = re.compile(
    r"^(DerivedData($|-)|DeviceDerivedData$|\.codex-hold-.*DerivedData|\.derived-)"
)


def _chrome_clone_roots() -> list[str]:
    if not is_macos():
        return []
    return [
        os.path.realpath(p)
        for p in glob.glob("/private/var/folders/*/*/X/com.google.Chrome.code_sign_clone")
    ]


def _claude_tmp_roots() -> list[str]:
    return [os.path.realpath(p) for p in agent_tmp_roots() if os.path.exists(p)]


def _global_dd_root(home: str) -> str:
    return os.path.realpath(os.path.join(home, "Library", "Developer", "Xcode", "DerivedData"))


def _chrome_headless_dirs(home: str) -> list[str]:
    return [os.path.realpath(p) for p in chrome_headless_roots(home) if os.path.isdir(p)]


def _claude_sim_builds_root(home: str) -> str:
    return os.path.realpath(os.path.join(home, "Library", "Application Support", "Claude", "simulator-builds"))


def is_allowed_target(raw_path: str, cfg: dict[str, Any], home: str | None = None) -> tuple[bool, str]:
    """Return (allowed, category_or_refusal_reason) for raw_path."""
    if os.path.islink(raw_path):
        return False, "refused: symlink"
    if not os.path.exists(raw_path):
        return False, "missing"

    real_home = os.path.realpath(home or os.path.expanduser("~"))
    real = os.path.realpath(raw_path)
    base = os.path.basename(real)
    parent = os.path.dirname(real)

    # 1. Per-project / per-worktree rebuildable Xcode DerivedData & trial dirs
    for root in cfg.get("workspace_roots", []):
        r_real = os.path.realpath(root)
        if is_under(real, r_real):
            if DERIVED_DIR_RE.match(base):
                return True, "project DerivedData"
            if base == "mstrial" and os.path.basename(parent) == "build":
                return True, "merge-slice trial dir"

    # 2. Global ~/Library/Developer/Xcode/DerivedData/<project-hash>
    global_dd = _global_dd_root(real_home)
    if parent == global_dd and base not in GLOBAL_DD_PROTECTED and not base.endswith(".noindex"):
        return True, "global Xcode DerivedData"

    # 3. Claude Code / agent temp scratchpad caches & stale sessions
    for claude_tmp in _claude_tmp_roots():
        if is_under(real, claude_tmp):
            if os.path.basename(parent) == "scratchpad" and (
                base.startswith("dd") or base in ("mstrial", "cfrt", "wt-perf")
            ):
                return True, "agent scratchpad cache"
            rel = os.path.relpath(real, claude_tmp)
            parts = rel.split(os.sep)
            if len(parts) == 2 and re.match(r"^[0-9a-f-]{36}$", parts[1]):
                return True, "stale agent temp session"

    # 4. Obsolete Chrome code_sign_clone.<rand> directories (macOS)
    for croot in _chrome_clone_roots():
        if parent == croot and base.startswith("code_sign_clone."):
            return True, "obsolete Chrome code_sign_clone"

    # 5. Orphaned Chrome-headless / Playwright scoped_dir* profiles (macOS, Linux, Windows)
    for chrome_headless in _chrome_headless_dirs(real_home):
        if parent == chrome_headless and base.startswith("scoped_dir"):
            return True, "orphaned Chrome-headless profile"

    # 6. Centralized BuildCache/<repo>/<slot> (never SourcePackages)
    bc_root = cfg.get("build_cache_root")
    if bc_root and os.path.isdir(bc_root):
        bc_real = os.path.realpath(bc_root)
        if is_under(real, bc_real):
            rel = os.path.relpath(real, bc_real)
            parts = rel.split(os.sep)
            if len(parts) >= 2 and parts[0] != "SourcePackages":
                return True, "centralized BuildCache slot"

    # 7. Claude Desktop simulator-builds/<hash>/DerivedData
    sim_builds = _claude_sim_builds_root(real_home)
    if os.path.isdir(sim_builds) and is_under(real, sim_builds) and base == "DerivedData":
        return True, "Claude simulator-builds DerivedData"

    return False, f"refused: outside allowlist ({real})"


def discover_targets(cfg: dict[str, Any], janitor: bool = False, home: str | None = None) -> list[str]:
    real_home = os.path.realpath(home or os.path.expanduser("~"))
    found: list[str] = []
    reclaim_cfg = cfg.get("reclaim", {})

    # 1. Per-workspace DerivedData across worktrees (and main checkouts in janitor mode)
    for root in cfg.get("workspace_roots", []):
        if not os.path.isdir(root):
            continue
        patterns = [
            os.path.join(root, "*", ".claude", "worktrees", "*", "build", "DerivedData*"),
            os.path.join(root, "*", ".claude", "worktrees", "*", "build", "mstrial"),
            os.path.join(root, "*", "build", ".codex-hold-*DerivedData*"),
            os.path.join(root, "*", "build", "DeviceDerivedData"),
            os.path.join(root, "*", ".derived-*"),
        ]
        if janitor:
            patterns.append(os.path.join(root, "*", "build", "DerivedData*"))
        for pat in patterns:
            found.extend(sorted(glob.glob(pat)))

    # 2. Centralized BuildCache slots (janitor prunes stale slots >48h)
    bc_root = cfg.get("build_cache_root")
    if janitor and bc_root and os.path.isdir(bc_root):
        for entry in sorted(glob.glob(os.path.join(bc_root, "*", "*"))):
            if os.path.basename(os.path.dirname(entry)) != "SourcePackages":
                found.append(entry)

    # 3. Claude / agent temp scratchpads
    for claude_tmp in _claude_tmp_roots():
        for pat in (
            os.path.join(claude_tmp, "*", "*", "scratchpad", "dd*"),
            os.path.join(claude_tmp, "*", "*", "scratchpad", "mstrial"),
            os.path.join(claude_tmp, "*", "*", "scratchpad", "cfrt"),
            os.path.join(claude_tmp, "*", "*", "scratchpad", "wt-perf"),
        ):
            found.extend(sorted(glob.glob(pat)))
        if janitor:
            found.extend(sorted(glob.glob(os.path.join(claude_tmp, "*", "*"))))

    # 4. Global Xcode DerivedData (macOS)
    global_dd = _global_dd_root(real_home)
    if os.path.isdir(global_dd):
        entries = []
        try:
            for e in os.scandir(global_dd):
                if e.is_dir(follow_symlinks=False) and e.name not in GLOBAL_DD_PROTECTED and not e.name.endswith(".noindex"):
                    entries.append((newest_mtime(e.path), e.path))
        except OSError:
            pass
        entries.sort(reverse=True)
        keep_n = int(reclaim_cfg.get("keep_newest_global_derived_data", 5)) if janitor else 0
        for _, p in entries[keep_n:]:
            found.append(p)

    # 5. Chrome code_sign_clone (macOS)
    for croot in _chrome_clone_roots():
        try:
            for e in os.scandir(croot):
                if e.name.startswith("code_sign_clone."):
                    found.append(e.path)
        except OSError:
            pass

    # 6. Chrome-headless orphaned scoped_dir* profiles (macOS, Linux, Windows)
    for chrome_headless in _chrome_headless_dirs(real_home):
        try:
            for e in os.scandir(chrome_headless):
                if e.name.startswith("scoped_dir") and e.is_dir(follow_symlinks=False):
                    found.append(e.path)
        except OSError:
            pass

    # Deduplicate preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for p in found:
        rp = os.path.realpath(p) if not os.path.islink(p) else p
        if rp not in seen:
            seen.add(rp)
            uniq.append(p)
    return uniq


def run_reclaim(
    cfg: dict[str, Any],
    paths: list[str] | None = None,
    discover_all: bool = False,
    janitor: bool = False,
    dry_run: bool = False,
    min_age_mins: int | None = None,
    home: str | None = None,
    live_state: tuple[set[str], list[str]] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    reclaim_cfg = cfg.get("reclaim", {})
    if min_age_mins is None:
        min_age_mins = (
            int(reclaim_cfg.get("janitor_min_age_hours", 48)) * 60
            if janitor
            else int(reclaim_cfg.get("interactive_min_age_mins", 15))
        )

    targets = discover_targets(cfg, janitor=janitor, home=home) if (discover_all or janitor) else list(paths or [])
    open_paths, active_build_cmds = live_state if live_state is not None else collect_live_state()

    mount = internal_volume_mount()
    before_free = free_gib(mount)
    if not quiet:
        print(
            f"Before: {mount} free = {before_free:.2f} GiB "
            f"(mode={'DRY-RUN' if dry_run else 'DELETE'}, min_age={min_age_mins}m)"
        )

    now = time.time()
    deleted_kb = 0
    deleted_count = 0
    chrome_clone_count = 0
    chrome_headless_count = 0
    held_count = 0
    refused_count = 0
    errors = 0

    chrome_clone_secs = int(reclaim_cfg.get("chrome_clone_min_age_hours", 24)) * 3600
    chrome_headless_secs = int(reclaim_cfg.get("chrome_headless_min_age_mins", 60)) * 60
    tmp_session_secs = int(reclaim_cfg.get("claude_tmp_session_min_age_hours", 72)) * 3600

    for raw in targets:
        ok, why = is_allowed_target(raw, cfg, home=home)
        if not ok:
            if paths:
                if not quiet:
                    print(f"  [REFUSED] {raw} ({why})", flush=True)
                refused_count += 1
            continue

        real = os.path.realpath(raw)
        is_clone = why == "obsolete Chrome code_sign_clone"
        is_headless = why == "orphaned Chrome-headless profile"
        is_bulk = is_clone or is_headless

        age_secs = now - newest_mtime(real)
        if is_clone:
            req_secs = chrome_clone_secs
        elif is_headless:
            req_secs = max(min_age_mins * 60, chrome_headless_secs)
        elif why == "stale agent temp session":
            req_secs = max(min_age_mins * 60, tmp_session_secs)
        else:
            req_secs = min_age_mins * 60

        if age_secs < req_secs:
            if not is_bulk and not quiet:
                print(f"  [HOLD: recent {age_secs/60:.0f}m < {req_secs/60:.0f}m] {real}", flush=True)
            held_count += 1
            continue

        in_use, reason = is_in_use(real, open_paths, active_build_cmds)
        if in_use:
            if (not is_bulk or "open handle" in reason) and not quiet:
                print(f"  [HOLD: {reason}] {real}", flush=True)
            held_count += 1
            continue

        kb = 0 if is_bulk else dir_kb(real)
        if dry_run:
            if is_clone:
                chrome_clone_count += 1
            elif is_headless:
                chrome_headless_count += 1
            elif kb >= 10240 and not quiet:
                print(f"  [WOULD DELETE {kb/1048576:6.2f} GiB] ({why}) {real}", flush=True)
            deleted_kb += kb
            deleted_count += 1
        else:
            try:
                if os.path.isdir(real):
                    shutil.rmtree(real)
                else:
                    os.unlink(real)
                if is_clone:
                    chrome_clone_count += 1
                elif is_headless:
                    chrome_headless_count += 1
                elif kb >= 10240 and not quiet:
                    print(f"  [DELETED {kb/1048576:6.2f} GiB] ({why}) {real}", flush=True)
                deleted_kb += kb
                deleted_count += 1
            except OSError as e:
                errors += 1
                if not quiet:
                    print(f"  [ERROR] {real}: {e}", flush=True)

    after_free = free_gib(mount)
    if not quiet:
        verb = "WOULD DELETE" if dry_run else "DELETED"
        if chrome_clone_count:
            print(f"  [{verb} {chrome_clone_count} obsolete Chrome code_sign_clone dirs]", flush=True)
        if chrome_headless_count:
            print(f"  [{verb} {chrome_headless_count} orphaned Chrome-headless scoped_dir profiles]", flush=True)
        print(
            f"\nSummary: {deleted_count} target(s) {'matched' if dry_run else 'deleted'} "
            f"(apparent non-Chrome {deleted_kb/1048576:.2f} GiB), {held_count} held, {refused_count} refused.",
            flush=True,
        )
        print(
            f"After:  {mount} free = {after_free:.2f} GiB (delta = {after_free - before_free:+.2f} GiB)",
            flush=True,
        )

    return {
        "deleted_count": deleted_count,
        "deleted_kb": deleted_kb,
        "chrome_clone_count": chrome_clone_count,
        "chrome_headless_count": chrome_headless_count,
        "held_count": held_count,
        "refused_count": refused_count,
        "errors": errors,
        "before_free_gib": before_free,
        "after_free_gib": after_free,
    }
