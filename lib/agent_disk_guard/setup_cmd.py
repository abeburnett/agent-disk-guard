"""Setup wizard, disk headroom preflight (`check`), and diagnostics (`doctor`)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import (
    config_path,
    default_config,
    detect_external_drives,
    save_config,
)
from .safety import internal_volume_mount, is_mounted_writable, volume_stats
from .simlock_helper import active_leases, configure_simlock, simlock_installed

LAUNCHAGENT_LABEL = "com.agent-disk-guard.janitor"


def run_check(
    cfg: dict[str, Any],
    require_external: bool = False,
    warn_gb: float | None = None,
    block_gb: float | None = None,
    quiet: bool = False,
) -> int:
    thresholds = cfg.get("thresholds", {})
    warn_limit = warn_gb if warn_gb is not None else float(thresholds.get("warn_free_gib", 40))
    block_limit = block_gb if block_gb is not None else float(thresholds.get("block_free_gib", 20))
    ext_warn = float(thresholds.get("external_warn_free_gib", 50))

    mount = internal_volume_mount()
    internal = volume_stats(mount)
    ext = cfg.get("external_drive")

    if ext:
        if is_mounted_writable(ext):
            ext_stats = volume_stats(ext)
            ext_note = f", external ({ext}): {ext_stats['free_gib']:.0f} GiB free"
            if ext_stats["free_gib"] < ext_warn and not quiet:
                print(
                    f"agent-disk-guard: WARN external drive {ext} has only {ext_stats['free_gib']:.1f} GiB free",
                    file=sys.stderr,
                )
        else:
            ext_note = f", external ({ext}): UNMOUNTED"
            if require_external:
                print(
                    f"agent-disk-guard: BLOCKED — {ext} is not mounted/writable. "
                    "Connect your external drive or set AGENT_BUILD_CACHE_ROOT to override.",
                    file=sys.stderr,
                )
                return 2
            elif not quiet:
                print(f"agent-disk-guard: WARN configured external drive {ext} is not mounted.", file=sys.stderr)
    else:
        ext_note = " (single-drive mode)"

    if internal["free_gib"] < block_limit:
        print(
            f"agent-disk-guard: BLOCKED — internal SSD has only {internal['free_gib']:.1f} GiB free "
            f"(floor {block_limit:.0f} GiB). Run `agent-disk-guard reclaim --all`.",
            file=sys.stderr,
        )
        return 2
    if internal["free_gib"] < warn_limit:
        if not quiet:
            print(
                f"agent-disk-guard: WARN internal SSD has {internal['free_gib']:.1f} GiB free "
                f"(warning below {warn_limit:.0f} GiB){ext_note}. Consider `agent-disk-guard reclaim --all`.",
                file=sys.stderr,
            )
        return 0
    if not quiet:
        print(f"agent-disk-guard: ok (internal: {internal['free_gib']:.1f} GiB free{ext_note})")
    return 0


def run_doctor(cfg: dict[str, Any]) -> int:
    mount = internal_volume_mount()
    internal = volume_stats(mount)
    ext = cfg.get("external_drive")
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHAGENT_LABEL}.plist"

    print("=== agent-disk-guard doctor ===")
    print(f"Config file:      {config_path()} ({'exists' if config_path().is_file() else 'default/not saved yet'})")
    print(f"Operating mode:   {cfg.get('mode')}")
    print(f"Internal SSD:     {internal['free_gib']:.1f} GiB free / {internal['total_gib']:.1f} GiB ({internal['used_pct']:.0f}% used)")
    if ext:
        if is_mounted_writable(ext):
            es = volume_stats(ext)
            print(f"External SSD:     {ext} — MOUNTED ({es['free_gib']:.1f} GiB free / {es['total_gib']:.1f} GiB)")
        else:
            print(f"External SSD:     {ext} — UNMOUNTED (builds targeting external will fail fast)")
    else:
        print("External SSD:     none (Single-Drive Mode)")
    print(f"BuildCache root:  {cfg.get('build_cache_root')}")
    print(f"Runs root:        {cfg.get('runs_root')}")
    print(f"Archive root:     {cfg.get('archive_root') or 'disabled (single-drive)'}")
    print(f"Workspace roots:  {', '.join(cfg.get('workspace_roots', [])) or '(none detected)'}")
    print(f"git-twig:         {shutil.which('git-twig') or 'not installed (recommended: brew install leostera/git-twig/git-twig)'}")
    if simlock_installed():
        leases = active_leases()
        print(f"simlock:          {shutil.which('simlock')} ({len(leases)} active lease(s))")
    else:
        print("simlock:          not installed (optional, recommended for iOS simulator isolation)")
    print(f"Daily janitor:    {'installed at ' + str(plist) if plist.is_file() else 'not installed (run `agent-disk-guard setup --install-janitor`)'}")
    return 0


def _install_launchagent(bin_path: Path) -> Path:
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    logs_dir = Path.home() / "Library" / "Logs"
    agents_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    plist_path = agents_dir / f"{LAUNCHAGENT_LABEL}.plist"
    log_path = logs_dir / "agent-disk-guard-janitor.log"
    plist_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{LAUNCHAGENT_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{bin_path}</string>
    <string>janitor</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>4</integer>
    <key>Minute</key>
    <integer>15</integer>
  </dict>
  <key>LowPriorityIO</key>
  <true/>
  <key>Nice</key>
  <integer>10</integer>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>{log_path}</string>
  <key>StandardErrorPath</key>
  <string>{log_path}</string>
</dict>
</plist>
"""
    plist_path.write_text(plist_xml, encoding="utf-8")
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHAGENT_LABEL}"], stderr=subprocess.DEVNULL, check=False)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], check=False)
    return plist_path


def run_setup(
    external_drive: str | None = None,
    single_drive: bool = False,
    install_janitor: bool = False,
    configure_simlock_flag: bool = False,
    workspace_roots: list[str] | None = None,
    bin_path: Path | None = None,
) -> int:
    chosen_ext: str | None = None
    if single_drive:
        chosen_ext = None
    elif external_drive:
        chosen_ext = external_drive.rstrip("/")
        if not os.path.isdir(chosen_ext):
            print(f"setup: external drive path does not exist: {chosen_ext}", file=sys.stderr)
            return 2
    else:
        drives = detect_external_drives()
        if len(drives) == 1:
            chosen_ext = drives[0]["path"]
            print(f"Auto-detected external drive: {chosen_ext} ({drives[0]['free_gib']:.0f} GiB free, {drives[0]['filesystem']})")
        elif len(drives) > 1:
            print("Multiple external drives detected:")
            for d in drives:
                print(f"  - {d['path']} ({d['free_gib']:.0f} GiB free, {d['filesystem']})")
            print("Re-run with `--external-drive /Volumes/<Name>` or `--single-drive`.")
            return 2
        else:
            print("No external drive detected — configuring Single-Drive Mode (internal SSD).")

    cfg = default_config(external_drive=chosen_ext)
    if workspace_roots:
        cfg["workspace_roots"] = [os.path.realpath(os.path.expanduser(r)) for r in workspace_roots]

    saved = save_config(cfg)
    print(f"Saved {cfg['mode']} config to {saved}")

    if chosen_ext and is_mounted_writable(chosen_ext):
        for sub in ("BuildCache", "Runs", "AgentArchives"):
            os.makedirs(os.path.join(chosen_ext, sub), exist_ok=True)
        print(f"Prepared external folders under {chosen_ext}/{{BuildCache,Runs,AgentArchives}}")
    else:
        os.makedirs(cfg["build_cache_root"], exist_ok=True)
        os.makedirs(cfg["runs_root"], exist_ok=True)

    if configure_simlock_flag and simlock_installed():
        configure_simlock(cfg)

    if install_janitor:
        cli_bin = bin_path or Path(sys.argv[0]).resolve()
        plist = _install_launchagent(cli_bin)
        print(f"Installed daily 04:15 background janitor LaunchAgent at {plist}")

    print()
    print("Recommended companion tools:")
    if not shutil.which("git-twig"):
        print("  - git-twig (APFS CoW worktrees):  brew tap leostera/git-twig https://github.com/leostera/git-twig && brew install leostera/git-twig/git-twig")
    else:
        print("  - git-twig: installed")
    if not simlock_installed():
        print("  - simlock (optional, iOS devs):   isolated simulator pools with automatic idle TTLs")
    else:
        print("  - simlock: installed")
    print()
    print("Run `agent-disk-guard doctor` to verify status, or `agent-disk-guard audit` for a read-only disk report.")
    return 0
