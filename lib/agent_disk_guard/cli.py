"""Main CLI dispatcher for agent-disk-guard."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .archives import run_archive_logs
from .audit import run_audit
from .cache_path import MountGuardError, resolve_path
from .captures import prune_captures
from .config import load_config
from .janitor import run_janitor
from .reclaim import run_reclaim
from .setup_cmd import run_check, run_doctor, run_setup
from .simlock_helper import configure_simlock, run_simlock_cutover


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-disk-guard",
        description="Live-safe macOS storage guardrails for parallel AI coding agents.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # audit
    p_audit = sub.add_parser("audit", help="Read-only forensic scan of agent-era disk multipliers")
    p_audit.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    # reclaim
    p_rec = sub.add_parser("reclaim", help="Live-safe allowlisted cache reclamation (lsof + mtime guarded)")
    p_rec.add_argument("paths", nargs="*", help="Explicit allowlisted paths to reclaim")
    p_rec.add_argument("--all", action="store_true", help="Discover and reclaim all allowlisted rebuildable caches")
    p_rec.add_argument("--janitor", action="store_true", help="Conservative 48h+ mode (keeps 5 newest global DerivedData)")
    p_rec.add_argument("--dry-run", action="store_true", help="Preview deletions without removing anything")
    p_rec.add_argument("--min-age-mins", type=int, default=None, help="Skip targets modified within N minutes")

    # cache-path
    p_cp = sub.add_parser("cache-path", help="Resolve centralized BuildCache, shared SPM, or Runs paths")
    p_cp.add_argument("--no-mkdir", action="store_true", help="Print path without creating directories")
    p_cp.add_argument("kind", choices=["derived", "spm", "runs"], help="Path type")
    p_cp.add_argument("repo", help="Repository name")
    p_cp.add_argument("target", nargs="?", default="", help="Checkout dir (for derived) or subdir (for runs)")
    p_cp.add_argument("variant", nargs="?", default="DerivedData", help="Variant subdir (for derived)")

    # prune-captures
    p_cap = sub.add_parser("prune-captures", help="Enforce keep-last / max-age / max-GB bounds on captures and .xcresult runs")
    p_cap.add_argument("runs_root", nargs="?", default=None, help="Runs root directory (defaults to configured runs_root)")
    p_cap.add_argument("--keep-last", type=int, default=None, help="Minimum newest runs to keep per repo/lane (default from config: 3)")
    p_cap.add_argument("--max-age-days", type=int, default=None, help="Prune runs older than N days (default: 14)")
    p_cap.add_argument("--max-gb", type=float, default=None, help="Global capture budget in GiB (default: 10.0)")
    p_cap.add_argument("--min-age-mins", type=int, default=30, help="Hold runs modified within N minutes (default: 30)")
    p_cap.add_argument("--archive-to", default=None, help="Optional directory to SHA-256 archive pruned runs into")
    p_cap.add_argument("--dry-run", action="store_true", help="Preview without deleting")

    # archive-logs
    p_arch = sub.add_parser("archive-logs", help="Archive >30d agent logs to external SSD or gzip in place (Single-Drive)")
    p_arch.add_argument("--min-age-days", type=int, default=None, help="Archive/compress files older than N days (default: 30)")
    p_arch.add_argument("--compress", action="store_true", help="Single-Drive opt-in: losslessly gzip closed >30d .jsonl logs in place")
    p_arch.add_argument("--dry-run", action="store_true", help="Preview without modifying files")

    # check
    p_chk = sub.add_parser("check", help="Preflight disk headroom and external-drive mount check")
    p_chk.add_argument("--require-external", action="store_true", help="Exit 2 if configured external drive is unmounted")
    p_chk.add_argument("--warn-gb", type=float, default=None, help="Warn threshold in GiB")
    p_chk.add_argument("--block-gb", type=float, default=None, help="Block threshold in GiB (exit 2)")
    p_chk.add_argument("--quiet", action="store_true", help="Suppress ok/warning stdout")

    # simlock-cutover
    p_sim = sub.add_parser("simlock-cutover", help="Owner-initiated cutover of Simlock deviceRoot to external SSD when leases == 0")
    p_sim.add_argument("--configure", action="store_true", help="Write recommended Simlock TTL + deviceRoot config first")
    p_sim.add_argument("--wait", action="store_true", help="Poll until active Simlock leases reach 0")
    p_sim.add_argument("--poll-secs", type=int, default=30, help="Poll interval when --wait is set")
    p_sim.add_argument("--delete-old-root", action="store_true", help="Delete the staged old internal device root after verifying the new external root (default: preserve staged backup)")
    p_sim.add_argument("--dry-run", action="store_true", help="Preview --configure and cutover checks without stopping or deleting anything")

    # janitor
    p_jan = sub.add_parser("janitor", help="Run scheduled maintenance (reclaim, prune-captures, archive-logs, worktree prune)")
    p_jan.add_argument("--dry-run", action="store_true", help="Preview maintenance without deleting")

    # setup
    p_set = sub.add_parser("setup", help="Detect Single-Drive vs Dual-Drive profile and configure agent-disk-guard")
    p_set.add_argument("--external-drive", default=None, help="External APFS SSD mount path (e.g. /Volumes/MySSD)")
    p_set.add_argument("--single-drive", action="store_true", help="Force Single-Drive Mode (internal SSD only)")
    p_set.add_argument("--workspace-root", action="append", dest="workspace_roots", help="Workspace root directory (repeatable)")
    p_set.add_argument("--install-janitor", action="store_true", help="Install daily 04:15 macOS LaunchAgent")
    p_set.add_argument("--configure-simlock", action="store_true", help="Apply recommended Simlock idle TTL & deviceRoot settings")

    # doctor
    sub.add_parser("doctor", help="Show active mode, drive headroom, companion tools, and LaunchAgent status")

    return p


def main(argv: list[str] | None = None, bin_path: Path | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()

    if args.cmd == "audit":
        run_audit(cfg, as_json=args.json)
        return 0

    if args.cmd == "reclaim":
        if not args.all and not args.janitor and not args.paths:
            parser.error("reclaim requires --all, --janitor, or explicit allowlisted paths")
        res = run_reclaim(
            cfg,
            paths=args.paths,
            discover_all=args.all,
            janitor=args.janitor,
            dry_run=args.dry_run,
            min_age_mins=args.min_age_mins,
        )
        return 2 if (res["refused_count"] > 0 and args.paths) else 0

    if args.cmd == "cache-path":
        try:
            out = resolve_path(
                cfg,
                kind=args.kind,
                repo=args.repo,
                target=args.target,
                variant=args.variant,
                make_dirs=not args.no_mkdir,
            )
            print(out)
            return 0
        except (MountGuardError, ValueError) as e:
            print(f"agent-disk-guard cache-path: {e}", file=sys.stderr)
            return 2

    if args.cmd == "prune-captures":
        cap_cfg = cfg.get("captures", {})
        runs_root = args.runs_root or cfg["runs_root"]
        prune_captures(
            runs_root,
            keep_last=args.keep_last if args.keep_last is not None else int(cap_cfg.get("keep_last", 3)),
            max_age_days=args.max_age_days if args.max_age_days is not None else int(cap_cfg.get("max_age_days", 14)),
            max_gb=args.max_gb if args.max_gb is not None else float(cap_cfg.get("max_gb", 10.0)),
            min_age_mins=args.min_age_mins,
            archive_to=args.archive_to,
            dry_run=args.dry_run,
        )
        return 0

    if args.cmd == "archive-logs":
        run_archive_logs(
            cfg,
            min_age_days=args.min_age_days,
            compress_single_drive=args.compress,
            dry_run=args.dry_run,
        )
        return 0

    if args.cmd == "check":
        return run_check(
            cfg,
            require_external=args.require_external,
            warn_gb=args.warn_gb,
            block_gb=args.block_gb,
            quiet=args.quiet,
        )

    if args.cmd == "simlock-cutover":
        if args.configure:
            rc = configure_simlock(cfg, dry_run=args.dry_run)
            if rc != 0 or args.dry_run:
                return rc
        return run_simlock_cutover(
            cfg,
            wait=args.wait,
            poll_secs=args.poll_secs,
            dry_run=args.dry_run,
            delete_old_root=args.delete_old_root,
        )

    if args.cmd == "janitor":
        return run_janitor(cfg, dry_run=args.dry_run)

    if args.cmd == "setup":
        return run_setup(
            external_drive=args.external_drive,
            single_drive=args.single_drive,
            install_janitor=args.install_janitor,
            configure_simlock_flag=args.configure_simlock,
            workspace_roots=args.workspace_roots,
            bin_path=bin_path,
        )

    if args.cmd == "doctor":
        return run_doctor(cfg)

    return 2
