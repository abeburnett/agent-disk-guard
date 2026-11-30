"""Read-only forensic Mac storage audit across the 6 agent-era disk multipliers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import glob
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import detect_external_drives
from .safety import dir_kb, internal_volume_mount, volume_stats


def _sum_paths_kb(paths: list[str]) -> int:
    uniq: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if os.path.islink(p) or not os.path.exists(p):
            continue
        real = os.path.realpath(p)
        if real in seen:
            continue
        seen.add(real)
        uniq.append(real)
    if not uniq:
        return 0
    if len(uniq) == 1:
        return dir_kb(uniq[0], timeout=30)
    with ThreadPoolExecutor(max_workers=min(6, len(uniq))) as pool:
        return sum(pool.map(lambda p: dir_kb(p, timeout=30), uniq))


def _count_worktrees(workspace_roots: list[str]) -> tuple[int, int]:
    repos = 0
    extra_worktrees = 0
    seen_git: set[str] = set()
    for root in workspace_roots:
        if not os.path.isdir(root):
            continue
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            git_dir = os.path.join(entry.path, ".git")
            if not os.path.exists(git_dir):
                continue
            real = os.path.realpath(entry.path)
            if real in seen_git:
                continue
            seen_git.add(real)
            repos += 1
            try:
                out = subprocess.check_output(
                    ["git", "-C", real, "worktree", "list", "--porcelain"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                )
                count = sum(1 for line in out.splitlines() if line.startswith("worktree "))
                extra_worktrees += max(0, count - 1)
            except Exception:
                pass
    return repos, extra_worktrees


def run_audit(cfg: dict[str, Any], as_json: bool = False, home: str | None = None) -> dict[str, Any]:
    real_home = os.path.realpath(home or os.path.expanduser("~"))
    mount = internal_volume_mount()
    internal = volume_stats(mount)

    # 1. Xcode DerivedData (global + per-workspace + Claude simulator-builds)
    dd_paths: list[str] = []
    global_dd = os.path.join(real_home, "Library", "Developer", "Xcode", "DerivedData")
    if os.path.isdir(global_dd):
        dd_paths.append(global_dd)
    for root in cfg.get("workspace_roots", []):
        for pat in (
            os.path.join(root, "*", "build", "DerivedData*"),
            os.path.join(root, "*", "build", "DeviceDerivedData"),
            os.path.join(root, "*", ".claude", "worktrees", "*", "build", "DerivedData*"),
            os.path.join(root, "*", ".derived-*"),
        ):
            dd_paths.extend(glob.glob(pat))
    claude_sim_builds = os.path.join(real_home, "Library", "Application Support", "Claude", "simulator-builds")
    if os.path.isdir(claude_sim_builds):
        dd_paths.append(claude_sim_builds)

    # 2. Agent /tmp scratchpad caches
    claude_tmp = f"/private/tmp/claude-{os.getuid()}"

    # 3. Orphaned headless browser profiles & Chrome code_sign_clone
    chrome_headless = os.path.join(real_home, "Library", "Application Support", "Google", "Chrome-headless")
    chrome_headless_count = 0
    if os.path.isdir(chrome_headless):
        try:
            chrome_headless_count = sum(
                1 for e in os.scandir(chrome_headless) if e.name.startswith("scoped_dir")
            )
        except OSError:
            pass
    clone_dirs = glob.glob("/private/var/folders/*/*/X/com.google.Chrome.code_sign_clone/code_sign_clone.*")
    browser_paths = [
        p
        for p in (
            chrome_headless,
            os.path.join(real_home, "Library", "Caches", "ms-playwright"),
            os.path.join(real_home, "Library", "Caches", "ms-playwright-mcp"),
        )
        if os.path.isdir(p)
    ]

    # 4. iOS Simulators & testmanagerd/Attachments
    sim_paths = [
        p
        for p in (
            os.path.join(real_home, ".simlock", "devices"),
            os.path.join(real_home, "Library", "Developer", "CoreSimulator", "Devices"),
        )
        if os.path.isdir(p)
    ]

    # 5. Agent logs, transcripts & visualizations
    log_paths = [
        p
        for p in (
            os.path.join(real_home, ".codex", "visualizations"),
            os.path.join(real_home, ".codex", "sessions"),
            os.path.join(real_home, ".claude", "projects"),
        )
        if os.path.isdir(p)
    ]

    # 6. Captures / proof / survey / Runs
    capture_paths: list[str] = []
    runs_root = cfg.get("runs_root")
    if runs_root and os.path.isdir(runs_root) and not str(runs_root).startswith("/Volumes/"):
        capture_paths.append(runs_root)
    for root in cfg.get("workspace_roots", []):
        for pat in (
            os.path.join(root, "*", "build", "proof"),
            os.path.join(root, "*", "build", "survey"),
            os.path.join(root, "*", "build", "gate"),
        ):
            capture_paths.extend(glob.glob(pat))

    # Measure all 6 categories + worktree counts concurrently for a fast audit
    with ThreadPoolExecutor(max_workers=7) as pool:
        f_dd = pool.submit(_sum_paths_kb, dd_paths)
        f_tmp = pool.submit(lambda: dir_kb(claude_tmp, timeout=20) if os.path.isdir(claude_tmp) else 0)
        f_browser = pool.submit(_sum_paths_kb, browser_paths)
        f_sim = pool.submit(_sum_paths_kb, sim_paths)
        f_logs = pool.submit(_sum_paths_kb, log_paths)
        f_caps = pool.submit(_sum_paths_kb, capture_paths)
        f_wt = pool.submit(_count_worktrees, cfg.get("workspace_roots", []))

        dd_kb = f_dd.result()
        tmp_kb = f_tmp.result()
        browser_kb = f_browser.result()
        sim_kb = f_sim.result()
        agent_logs_kb = f_logs.result()
        captures_kb = f_caps.result()
        repos_count, extra_wt_count = f_wt.result()

    external_drives = detect_external_drives()

    categories = [
        {
            "key": "derived_data",
            "label": "Xcode DerivedData (global + worktrees)",
            "gib": round(dd_kb / 1048576, 2),
            "reclaimable": True,
            "note": f"{len(dd_paths)} location(s) scanned",
        },
        {
            "key": "agent_tmp",
            "label": "Claude/Agent /tmp scratchpad caches",
            "gib": round(tmp_kb / 1048576, 2),
            "reclaimable": True,
            "note": claude_tmp,
        },
        {
            "key": "headless_chrome",
            "label": "Orphaned Chrome-headless & Playwright",
            "gib": round(browser_kb / 1048576, 2),
            "reclaimable": True,
            "note": f"{chrome_headless_count} scoped_dir*, {len(clone_dirs)} code_sign_clone",
        },
        {
            "key": "simulators",
            "label": "iOS Simulators (Simlock + CoreSimulator)",
            "gib": round(sim_kb / 1048576, 2),
            "reclaimable": False,
            "note": "Offload via Simlock external deviceRoot or tighten idle TTL",
        },
        {
            "key": "agent_logs",
            "label": "Agent transcripts & Codex visualizations",
            "gib": round(agent_logs_kb / 1048576, 2),
            "reclaimable": False,
            "note": "Archive >30d to external SSD or gzip in place",
        },
        {
            "key": "captures",
            "label": "Local build captures / proof / gate bundles",
            "gib": round(captures_kb / 1048576, 2),
            "reclaimable": False,
            "note": "Bound with `prune-captures --keep-last 3 --max-age-days 14`",
        },
    ]

    report = {
        "mode": cfg.get("mode", "single-drive"),
        "internal_volume": {
            "mount": mount,
            "total_gib": round(internal["total_gib"], 1),
            "free_gib": round(internal["free_gib"], 1),
            "used_pct": round(internal["used_pct"], 1),
        },
        "external_drives": external_drives,
        "tools": {
            "git_twig": bool(shutil.which("git-twig")),
            "simlock": bool(shutil.which("simlock")),
        },
        "worktrees": {
            "repos": repos_count,
            "linked_worktrees": extra_wt_count,
        },
        "categories": categories,
        "quick_reclaim_gib": round(sum(c["gib"] for c in categories if c["reclaimable"]), 2),
        "total_tracked_gib": round(sum(c["gib"] for c in categories), 2),
    }

    if as_json:
        print(json.dumps(report, indent=2))
        return report

    print("=== agent-disk-guard audit (read-only) ===")
    print(
        f"Internal SSD ({mount}): {report['internal_volume']['free_gib']:.1f} GiB free "
        f"/ {report['internal_volume']['total_gib']:.1f} GiB ({report['internal_volume']['used_pct']:.0f}% used)"
    )
    print(f"Configured mode: {report['mode']} | git-twig: {'installed' if report['tools']['git_twig'] else 'not installed'} | simlock: {'installed' if report['tools']['simlock'] else 'not installed'}")
    print(f"Git repos scanned: {repos_count} ({extra_wt_count} linked worktree(s))")
    if external_drives:
        ext_summary = ", ".join(f"{d['path']} ({d['free_gib']:.0f} GiB free, {d['filesystem']})" for d in external_drives)
        print(f"External drive(s) detected: {ext_summary}")
    else:
        print("External drive(s) detected: none (Single-Drive Mode supported)")
    print()
    print(f"{'Category':<44} {'Size':>9}  Notes")
    print("-" * 92)
    for c in categories:
        print(f"{c['label']:<44} {c['gib']:>6.2f} GiB  {c['note']}")
    print("-" * 92)
    print(f"{'Immediately reclaimable caches (lsof-safe)':<44} {report['quick_reclaim_gib']:>6.2f} GiB")
    print(f"{'Total agent-era footprint tracked':<44} {report['total_tracked_gib']:>6.2f} GiB")
    print()
    print("Note: macOS TCC blocks terminal scans of ~/.Trash, ~/Library/Mail, ~/Library/Messages,")
    print("and ~/Library/Application Support/MobileSync — check those in System Settings > Storage.")
    print()
    print("Next steps:")
    print("  1. Preview live-safe cleanup:   agent-disk-guard reclaim --dry-run --all")
    print("  2. Run live-safe cleanup:       agent-disk-guard reclaim --all")
    print("  3. Configure guardrails/cron:   agent-disk-guard setup")
    return report
