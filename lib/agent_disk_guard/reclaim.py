"""Allowlisted, live-safe cache reclamation (NUL-safe lsof + active-build + mtime guarded).

Safety guarantees:
  - Strictly limited to verified rebuildable cache directory layouts; refuses files,
    git checkouts, SourcePackages, and arbitrary paths.
  - Rejects symlinks at the trusted root, any intermediate component, or the leaf.
  - Holds all targets fail-closed if live process inspection is incomplete.
  - Verifies (st_dev, st_ino) identity and open handles immediately before deletion.
  - Enforces minimum modification age (with deep subdirectory walk) before deleting.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import stat
import time
from typing import Any

from .platform_os import agent_tmp_roots, chrome_headless_roots, is_macos
from .safety import (
    dir_kb,
    free_gib,
    has_symlink_component,
    internal_volume_mount,
    is_in_use,
    is_mounted_writable,
    is_under,
    newest_mtime_checked,
    path_has_open_handles,
    unpack_live_state,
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


def _valid_non_symlink_root(path: str) -> str | None:
    """Return canonical path ONLY if `path` exists as a real directory and is NOT a symlink."""
    if not path or os.path.islink(path) or not os.path.isdir(path):
        return None
    return os.path.realpath(path)


def _chrome_clone_roots() -> list[str]:
    if not is_macos():
        return []
    out = []
    for p in glob.glob("/private/var/folders/*/*/X/com.google.Chrome.code_sign_clone"):
        v = _valid_non_symlink_root(p)
        if v:
            out.append(v)
    return out


def _claude_tmp_roots() -> list[str]:
    out = []
    for p in agent_tmp_roots():
        v = _valid_non_symlink_root(p)
        if v:
            out.append(v)
    return out


def _global_dd_root(home: str) -> str | None:
    return _valid_non_symlink_root(os.path.join(home, "Library", "Developer", "Xcode", "DerivedData"))


def _chrome_headless_dirs(home: str) -> list[str]:
    out = []
    for p in chrome_headless_roots(home):
        v = _valid_non_symlink_root(p)
        if v:
            out.append(v)
    return out


def _claude_sim_builds_root(home: str) -> str | None:
    return _valid_non_symlink_root(os.path.join(home, "Library", "Application Support", "Claude", "simulator-builds"))


def _contains_git_repo(path: str) -> bool:
    """Refuse to delete any directory that is or immediately contains a git checkout."""
    return os.path.lexists(os.path.join(path, ".git"))


def _is_in_build_output_location(real: str, ws_root: str) -> bool:
    """Verify a workspace DerivedData target sits in an actual build-output location
    (not a source directory like `Sources/DerivedData`)."""
    rel = os.path.relpath(real, ws_root)
    parts = rel.split(os.sep)
    base = parts[-1]
    parent_name = parts[-2] if len(parts) >= 2 else ""
    # `<repo>/build/DerivedData*`, `<repo>/.claude/worktrees/<wt>/build/DerivedData*`
    if parent_name == "build" and DERIVED_DIR_RE.match(base):
        return True
    # `<repo>/.derived-*` or `<repo>/.claude/worktrees/<wt>/.derived-*`
    if base.startswith(".derived-") and (
        len(parts) == 2 or (len(parts) == 5 and parts[1] == ".claude" and parts[2] == "worktrees")
    ):
        return True
    return False


def _validate_target(
    raw_path: str, cfg: dict[str, Any], home: str | None = None
) -> tuple[bool, str, str | None, os.stat_result | None]:
    """Validate target strictly and return (allowed, reason, canonical_path, lstat_result)."""
    if not raw_path:
        return False, "refused: empty path", None, None
    try:
        st = os.lstat(raw_path)
    except OSError:
        return False, "missing", None, None
    if stat.S_ISLNK(st.st_mode):
        return False, "refused: symlink", None, None
    if not stat.S_ISDIR(st.st_mode):
        return False, "refused: not a directory", None, None

    abs_target = os.path.abspath(raw_path)
    real = os.path.realpath(abs_target)
    if _contains_git_repo(real):
        return False, "refused: contains .git checkout", None, None

    real_home = os.path.realpath(home or os.path.expanduser("~"))
    base = os.path.basename(real)
    parent = os.path.dirname(real)

    # 0. Explicitly exclude shared SourcePackages before any acceptance rule
    bc_root = cfg.get("build_cache_root")
    if bc_root and not os.path.islink(bc_root) and os.path.isdir(bc_root):
        bc_real = os.path.realpath(bc_root)
        if is_under(real, bc_real):
            rel = os.path.relpath(real, bc_real)
            parts = rel.split(os.sep)
            if parts and parts[0] == "SourcePackages":
                return False, "refused: protected SourcePackages cache", None, None

    # 1. Per-project / per-worktree rebuildable Xcode DerivedData in build-output locations
    for root in cfg.get("workspace_roots", []):
        r_real = _valid_non_symlink_root(root)
        if not r_real:
            continue
        if is_under(real, r_real):
            if has_symlink_component(abs_target, root):
                return False, "refused: symlink in ancestry", None, None
            if _is_in_build_output_location(real, r_real):
                return True, "project DerivedData", real, st

    # 2. Global ~/Library/Developer/Xcode/DerivedData/<project-hash>
    global_dd = _global_dd_root(real_home)
    if global_dd and parent == global_dd and base not in GLOBAL_DD_PROTECTED and not base.endswith(".noindex"):
        if has_symlink_component(abs_target, os.path.join(real_home, "Library", "Developer", "Xcode", "DerivedData")):
            return False, "refused: symlink in ancestry", None, None
        return True, "global Xcode DerivedData", real, st

    # 3. Claude Code / agent temp scratchpad build caches & stale sessions
    for claude_tmp in _claude_tmp_roots():
        if is_under(real, claude_tmp):
            if has_symlink_component(abs_target, claude_tmp):
                return False, "refused: symlink in ancestry", None, None
            if os.path.basename(parent) == "scratchpad" and (
                base.startswith("dd") or base.startswith("DerivedData")
            ):
                return True, "agent scratchpad cache", real, st
            rel = os.path.relpath(real, claude_tmp)
            parts = rel.split(os.sep)
            if len(parts) == 2 and re.match(r"^[0-9a-f-]{36}$", parts[1]):
                return True, "stale agent temp session", real, st

    # 4. Obsolete Chrome code_sign_clone.<rand> directories (macOS)
    for croot in _chrome_clone_roots():
        if parent == croot and base.startswith("code_sign_clone."):
            return True, "obsolete Chrome code_sign_clone", real, st

    # 5. Orphaned Chrome-headless / Playwright scoped_dir* profiles
    for chrome_headless in _chrome_headless_dirs(real_home):
        if parent == chrome_headless and base.startswith("scoped_dir"):
            return True, "orphaned Chrome-headless profile", real, st

    # 6. Centralized BuildCache/<repo>/<slot> (exact depth 2, or depth 3 DerivedData; never SourcePackages)
    if bc_root:
        ext = cfg.get("external_drive")
        if ext and (os.path.normpath(bc_root) == os.path.normpath(ext) or is_under(os.path.normpath(bc_root), os.path.normpath(ext))):
            if not is_mounted_writable(ext):
                return False, "refused: external drive not mounted/writable", None, None
        bc_real = _valid_non_symlink_root(bc_root)
        if bc_real and is_under(real, bc_real):
            if has_symlink_component(abs_target, bc_root):
                return False, "refused: symlink in ancestry", None, None
            rel = os.path.relpath(real, bc_real)
            parts = rel.split(os.sep)
            if (len(parts) == 2 or (len(parts) == 3 and DERIVED_DIR_RE.match(parts[2]))) and parts[0] != "SourcePackages":
                return True, "centralized BuildCache slot", real, st

    # 7. Claude Desktop simulator-builds/<hash>/DerivedData (exact depth 2)
    sim_builds = _claude_sim_builds_root(real_home)
    if sim_builds and is_under(real, sim_builds):
        rel = os.path.relpath(real, sim_builds)
        parts = rel.split(os.sep)
        if len(parts) == 2 and parts[1] == "DerivedData":
            return True, "Claude simulator-builds DerivedData", real, st

    return False, f"refused: outside allowlist ({real})", None, None


def is_allowed_target(raw_path: str, cfg: dict[str, Any], home: str | None = None) -> tuple[bool, str]:
    """Return (allowed, category_or_refusal_reason) for raw_path."""
    ok, why, _, _ = _validate_target(raw_path, cfg, home=home)
    return ok, why


def discover_targets(cfg: dict[str, Any], janitor: bool = False, home: str | None = None) -> list[str]:
    real_home = os.path.realpath(home or os.path.expanduser("~"))
    found: list[str] = []
    reclaim_cfg = cfg.get("reclaim", {})

    # 1. Per-workspace DerivedData across worktrees (and main checkouts in janitor mode)
    for root in cfg.get("workspace_roots", []):
        r_real = _valid_non_symlink_root(root)
        if not r_real:
            continue
        patterns = [
            os.path.join(r_real, "*", ".claude", "worktrees", "*", "build", "DerivedData*"),
            os.path.join(r_real, "*", "build", ".codex-hold-*DerivedData*"),
            os.path.join(r_real, "*", "build", "DeviceDerivedData"),
            os.path.join(r_real, "*", ".derived-*"),
        ]
        if janitor:
            patterns.append(os.path.join(r_real, "*", "build", "DerivedData*"))
        for pat in patterns:
            found.extend(sorted(glob.glob(pat)))

    # 2. Centralized BuildCache slots (janitor prunes stale slots >48h)
    bc_root = cfg.get("build_cache_root")
    ext = cfg.get("external_drive")
    bc_ok = bool(bc_root)
    if bc_ok and ext and (os.path.normpath(bc_root) == os.path.normpath(ext) or is_under(os.path.normpath(bc_root), os.path.normpath(ext))):
        bc_ok = is_mounted_writable(ext)
    bc_real = _valid_non_symlink_root(bc_root) if bc_ok and bc_root else None
    if janitor and bc_real:
        for entry in sorted(glob.glob(os.path.join(bc_real, "*", "*"))):
            if os.path.basename(os.path.dirname(entry)) != "SourcePackages":
                found.append(entry)

    # 3. Claude / agent temp scratchpads
    for claude_tmp in _claude_tmp_roots():
        for pat in (
            os.path.join(claude_tmp, "*", "*", "scratchpad", "dd*"),
            os.path.join(claude_tmp, "*", "*", "scratchpad", "DerivedData*"),
        ):
            found.extend(sorted(glob.glob(pat)))
        if janitor:
            found.extend(sorted(glob.glob(os.path.join(claude_tmp, "*", "*"))))

    # 4. Global Xcode DerivedData (macOS)
    global_dd = _global_dd_root(real_home)
    if global_dd:
        entries = []
        try:
            for e in os.scandir(global_dd):
                if e.is_dir(follow_symlinks=False) and e.name not in GLOBAL_DD_PROTECTED and not e.name.endswith(".noindex"):
                    mtime, _ = newest_mtime_checked(e.path)
                    entries.append((mtime, e.path))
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
                if e.name.startswith("code_sign_clone.") and e.is_dir(follow_symlinks=False):
                    found.append(e.path)
        except OSError:
            pass

    # 6. Chrome-headless orphaned scoped_dir* profiles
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
    live_state: tuple[set[str], list[str]] | tuple[set[str], list[str], bool] | None = None,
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
    open_paths, active_build_cmds, scan_ok = unpack_live_state(live_state)
    use_live_recheck = live_state is None

    mount = internal_volume_mount()
    before_free = free_gib(mount)
    if not quiet:
        print(
            f"Before: {mount} free = {before_free:.2f} GiB "
            f"(mode={'DRY-RUN' if dry_run else 'DELETE'}, min_age={min_age_mins}m)"
        )
        if not scan_ok:
            print("WARN: live process/open-file inspection incomplete; holding all targets fail-closed.", flush=True)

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
        ok, why, real, orig_stat = _validate_target(raw, cfg, home=home)
        if not ok or real is None or orig_stat is None:
            if paths:
                if not quiet:
                    print(f"  [REFUSED] {raw} ({why})", flush=True)
                refused_count += 1
            continue

        if not scan_ok:
            held_count += 1
            continue

        is_clone = why == "obsolete Chrome code_sign_clone"
        is_headless = why == "orphaned Chrome-headless profile"
        is_bulk = is_clone or is_headless

        in_use, reason = is_in_use(real, open_paths, active_build_cmds)
        if in_use:
            if (not is_bulk or "open handle" in reason) and not quiet:
                print(f"  [HOLD: {reason}] {real}", flush=True)
            held_count += 1
            continue

        # Age check with full deep subdirectory walk (short-circuits immediately on any recent entry)
        if is_clone:
            req_secs = chrome_clone_secs
        elif is_headless:
            req_secs = max(min_age_mins * 60, chrome_headless_secs)
        elif why == "stale agent temp session":
            req_secs = max(min_age_mins * 60, tmp_session_secs)
        else:
            req_secs = min_age_mins * 60

        cutoff = (now - req_secs) if req_secs > 0 else None
        newest, mtime_complete = newest_mtime_checked(real, stop_if_newer_than=cutoff)
        age_secs = now - newest

        if req_secs > 0 and (not mtime_complete or age_secs < req_secs):
            if not is_bulk and not quiet:
                reason_str = "incomplete age scan" if not mtime_complete else f"recent {age_secs/60:.0f}m < {req_secs/60:.0f}m"
                print(f"  [HOLD: {reason_str}] {real}", flush=True)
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
            # Final identity + targeted handle recheck right before deletion
            try:
                cur_st = os.lstat(real)
            except OSError:
                continue
            if stat.S_ISLNK(cur_st.st_mode) or not stat.S_ISDIR(cur_st.st_mode):
                held_count += 1
                continue
            if (cur_st.st_dev, cur_st.st_ino) != (orig_stat.st_dev, orig_stat.st_ino):
                if not quiet:
                    print(f"  [HOLD: target inode changed before delete] {real}", flush=True)
                held_count += 1
                continue
            if use_live_recheck:
                is_open_now, check_ok = path_has_open_handles(real)
                if not check_ok or is_open_now:
                    if not quiet:
                        print(f"  [HOLD: open handle on pre-delete recheck] {real}", flush=True)
                    held_count += 1
                    continue
            try:
                shutil.rmtree(real)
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
        "scan_complete": scan_ok,
        "before_free_gib": before_free,
        "after_free_gib": after_free,
    }
