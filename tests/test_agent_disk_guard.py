"""Comprehensive test suite for agent-disk-guard (stdlib unittest only)."""
from __future__ import annotations

import errno
import gzip
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_DIR = REPO_ROOT / "lib"
CLI_BIN = REPO_ROOT / "bin" / "agent-disk-guard"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from agent_disk_guard import cli, janitor, platform_os, safety, simlock_helper  # noqa: E402
from agent_disk_guard.archives import run_archive_logs  # noqa: E402
from agent_disk_guard.cache_path import MountGuardError, resolve_path  # noqa: E402
from agent_disk_guard.captures import prune_captures  # noqa: E402
from agent_disk_guard.config import default_config, normalize_mount_root  # noqa: E402
from agent_disk_guard.reclaim import is_allowed_target, run_reclaim  # noqa: E402
from agent_disk_guard.setup_cmd import run_setup  # noqa: E402


def _set_old_mtime(path: Path, age_secs: int) -> None:
    ts = time.time() - age_secs
    os.utime(path, (ts, ts))
    if path.is_dir():
        for root, dirs, files in os.walk(path):
            for name in files:
                os.utime(os.path.join(root, name), (ts, ts))
            for name in dirs:
                os.utime(os.path.join(root, name), (ts, ts))
        os.utime(path, (ts, ts))


class CachePathTests(unittest.TestCase):
    def test_single_drive_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            checkout = Path(tmp) / "ws" / "MyApp"
            checkout.mkdir(parents=True)
            cfg = default_config(external_drive=None, home=home)
            dd = resolve_path(cfg, "derived", "MyApp", str(checkout), make_dirs=True)
            spm = resolve_path(cfg, "spm", "MyApp", make_dirs=True)
            runs = resolve_path(cfg, "runs", "MyApp", "ui-lane", make_dirs=False)

            self.assertTrue(dd.startswith(str(home / "Library/Caches/agent-disk-guard/BuildCache/MyApp/")))
            self.assertTrue(os.path.isdir(dd))
            self.assertEqual(spm, str(home / "Library/Caches/agent-disk-guard/BuildCache/SourcePackages/MyApp"))
            self.assertTrue(os.path.isdir(spm))
            self.assertFalse(os.path.exists(runs))

    def test_dual_drive_fail_fast_when_unmounted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            unmounted = os.path.join(tmp, "UnmountedExternal")
            cfg = default_config(external_drive=unmounted, home=home)
            with self.assertRaises(MountGuardError):
                resolve_path(cfg, "derived", "MyApp", tmp)

    def test_dual_drive_resolves_when_mounted_via_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            checkout = Path(tmp) / "ws" / "MyApp"
            checkout.mkdir(parents=True)
            cfg = default_config(external_drive=str(ext), home=home)
            with mock.patch("agent_disk_guard.cache_path.is_mounted_writable", return_value=True):
                dd = resolve_path(cfg, "derived", "MyApp", str(checkout))
                self.assertTrue(dd.startswith(str(ext / "BuildCache/MyApp/")))
                self.assertTrue(os.path.isdir(dd))

    def test_rejects_dot_components_and_backslash_traversal(self) -> None:
        # F-09: dot-only repo/variant and backslash traversal must be rejected
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cfg = default_config(external_drive=None, home=home)
            for bad_repo in (".", "..", "..."):
                with self.assertRaises(ValueError):
                    resolve_path(cfg, "spm", bad_repo, make_dirs=False)
            with self.assertRaises(ValueError):
                resolve_path(cfg, "derived", "MyApp", tmp, variant="..", make_dirs=False)
            with self.assertRaises(ValueError):
                resolve_path(cfg, "runs", "MyApp", r"lane\..\..\escape", make_dirs=False)

    def test_windows_drive_root_preserved(self) -> None:
        # F-09: D:\ must stay D:\ (never D: which makes D:BuildCache drive-relative)
        self.assertEqual(normalize_mount_root("D:\\"), "D:\\")
        self.assertEqual(normalize_mount_root("D:"), "D:\\")
        self.assertEqual(normalize_mount_root("/Volumes/DevDrive/"), "/Volumes/DevDrive")

    def test_setup_refuses_unmounted_writable_directory(self) -> None:
        # F-09: setup --external-drive must refuse a regular non-mount directory before saving config
        with tempfile.TemporaryDirectory() as tmp:
            fake_mount = Path(tmp) / "NotMounted"
            fake_mount.mkdir()
            cfg_file = Path(tmp) / "cfg" / "config.json"
            with mock.patch.dict(os.environ, {"AGENT_DISK_GUARD_CONFIG": str(cfg_file)}):
                rc = run_setup(external_drive=str(fake_mount))
            self.assertEqual(rc, 2)
            self.assertFalse(cfg_file.exists())
            self.assertFalse((fake_mount / "BuildCache").exists())


class ReclaimSafetyTests(unittest.TestCase):
    def test_allowlist_refuses_source_files_git_repos_symlinks_and_source_packages(self) -> None:
        # F-01: strict directory/location/git/symlink/SourcePackages checks
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ws = home / "workspace"
            src = ws / "MyApp" / "Sources"
            src_dd = ws / "MyApp" / "Sources" / "DerivedData"
            note_file = ws / "MyApp" / "build" / "DerivedData-Notes.swift"
            git_dd = ws / "MyApp" / "build" / "DerivedData-git"
            dd = ws / "MyApp" / "build" / "DerivedData"
            link_dd = ws / "MyApp" / "build" / "DerivedData-link"
            for d in (src, src_dd, git_dd, dd):
                d.mkdir(parents=True)
            (git_dd / ".git").mkdir()
            note_file.write_text("// notes\n", encoding="utf-8")
            os.symlink(src, link_dd)

            cfg = default_config(external_drive=None, home=home)
            cfg["workspace_roots"] = [str(ws)]
            spm = Path(cfg["build_cache_root"]) / "SourcePackages" / "MyApp"
            spm.mkdir(parents=True)

            self.assertFalse(is_allowed_target(str(src), cfg, home=str(home))[0])
            self.assertFalse(is_allowed_target(str(src_dd), cfg, home=str(home))[0])
            self.assertFalse(is_allowed_target(str(note_file), cfg, home=str(home))[0])
            self.assertFalse(is_allowed_target(str(git_dd), cfg, home=str(home))[0])
            self.assertFalse(is_allowed_target(str(spm), cfg, home=str(home))[0])
            ok_link, why_link = is_allowed_target(str(link_dd), cfg, home=str(home))
            self.assertFalse(ok_link)
            self.assertIn("symlink", why_link)
            ok_dd, why_dd = is_allowed_target(str(dd), cfg, home=str(home))
            self.assertTrue(ok_dd)
            self.assertEqual(why_dd, "project DerivedData")

    def test_reclaim_holds_open_recent_incomplete_scan_and_deep_mtime(self) -> None:
        # F-02: incomplete process scan holds everything; deep nested mtime holds stale parent
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ws = home / "workspace"
            stale_dd = ws / "MyApp" / ".claude" / "worktrees" / "wt1" / "build" / "DerivedData"
            recent_dd = ws / "MyApp" / ".claude" / "worktrees" / "wt2" / "build" / "DerivedData"
            open_dd = ws / "MyApp" / ".claude" / "worktrees" / "wt3" / "build" / "DerivedData"
            headless = home / "Library" / "Application Support" / "Google" / "Chrome-headless" / "scoped_dirABC123"
            headless_deep = home / "Library" / "Application Support" / "Google" / "Chrome-headless" / "scoped_dirDEEP"
            for d in (stale_dd, recent_dd, open_dd, headless, headless_deep):
                d.mkdir(parents=True)
                (d / "dummy.bin").write_bytes(b"x" * 2048)

            (headless_deep / "Default").mkdir()
            (headless_deep / "Default" / "History").write_bytes(b"recent-write")
            _set_old_mtime(stale_dd, 7200)
            _set_old_mtime(open_dd, 7200)
            _set_old_mtime(headless, 7200)
            _set_old_mtime(headless_deep, 7200)
            # Touch deeply nested file AFTER ageing parent
            now = time.time()
            os.utime(headless_deep / "Default" / "History", (now, now))

            cfg = default_config(external_drive=None, home=home)
            cfg["workspace_roots"] = [str(ws)]

            # 1. Incomplete scan holds EVERY target fail-closed
            inc_res = run_reclaim(
                cfg,
                paths=[str(stale_dd)],
                min_age_mins=30,
                home=str(home),
                live_state=(set(), [], False),
                quiet=True,
            )
            self.assertEqual(inc_res["deleted_count"], 0)
            self.assertEqual(inc_res["held_count"], 1)
            self.assertTrue(stale_dd.exists())

            # 2. Complete scan deletes only genuinely stale & closed targets
            open_paths = {os.path.realpath(open_dd / "dummy.bin")}
            res = run_reclaim(
                cfg,
                paths=[str(stale_dd), str(recent_dd), str(open_dd), str(headless), str(headless_deep)],
                min_age_mins=30,
                home=str(home),
                live_state=(open_paths, [], True),
                quiet=True,
            )

            self.assertEqual(res["deleted_count"], 2)
            self.assertEqual(res["chrome_headless_count"], 1)
            self.assertEqual(res["held_count"], 3)
            self.assertFalse(stale_dd.exists())
            self.assertFalse(headless.exists())
            self.assertTrue(recent_dd.exists())
            self.assertTrue(open_dd.exists())
            self.assertTrue(headless_deep.exists())

    def test_lsof_nul_parser_handles_spaces_and_newlines(self) -> None:
        raw = b"p123\x00\nfcwd\x00n/tmp/dir with spaces\x00\nf3\x00n/tmp/line1\nline2/file.txt\x00\n"
        parsed = safety._parse_lsof_nul(raw)
        self.assertIn("/tmp/dir with spaces", parsed)
        self.assertIn("/tmp/line1\nline2/file.txt", parsed)

    def test_refuses_whole_agent_temp_session_dir_but_allows_scratchpad_dd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            tmp_root = Path(tmp) / "claude-501"
            sess = tmp_root / "proj-a" / "11111111-2222-3333-4444-555555555555"
            sp_dd = sess / "scratchpad" / "dd-build"
            sp_other = sess / "scratchpad" / "notes"
            for d in (sp_dd, sp_other):
                d.mkdir(parents=True)
            cfg = default_config(external_drive=None, home=home)
            with mock.patch("agent_disk_guard.reclaim._claude_tmp_roots", return_value=[os.path.realpath(tmp_root)]):
                self.assertFalse(is_allowed_target(str(sess), cfg, home=str(home))[0])
                self.assertFalse(is_allowed_target(str(sp_other), cfg, home=str(home))[0])
                ok, why = is_allowed_target(str(sp_dd), cfg, home=str(home))
                self.assertTrue(ok)
                self.assertEqual(why, "agent scratchpad cache")

    def test_path_has_open_handles_checks_descendants_for_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp) / "DerivedData"
            nested = root_dir / "Build" / "Products"
            nested.mkdir(parents=True)
            open_file = nested / "app.dylib"
            open_file.write_bytes(b"bin")
            real_open = os.path.realpath(open_file).encode("utf-8")
            fake_lsof = mock.Mock(returncode=0, stdout=b"p999\x00\nf4\x00n" + real_open + b"\x00\n")
            with mock.patch("agent_disk_guard.safety.is_windows", return_value=False), \
                    mock.patch("agent_disk_guard.safety.shutil.which", return_value="/usr/sbin/lsof"), \
                    mock.patch("agent_disk_guard.safety.subprocess.run", return_value=fake_lsof) as mock_run:
                is_open, ok = safety.path_has_open_handles(str(root_dir))
            self.assertTrue(ok)
            self.assertTrue(is_open)
            # Must use user-wide lsof (-u) for directories, not `lsof -- <dir>` which only checks the dir inode
            cmd = mock_run.call_args.args[0]
            self.assertIn("-u", cmd)
            self.assertNotIn("--", cmd)


class CaptureRetentionTests(unittest.TestCase):
    def test_keep_last_max_age_and_payload_isolated_sha256_archive(self) -> None:
        # F-03, F-04, F-10
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "Runs"
            arch = Path(tmp) / "Archive"
            lane = runs / "MyApp" / "ui-lane"
            for i in range(5):
                rdir = lane / f"run-{i}"
                rdir.mkdir(parents=True)
                (rdir / "frame.png").write_bytes(f"frame-{i}".encode() * 512)
                # Source itself contains a file named SHA256SUMS!
                (rdir / "SHA256SUMS").write_text(f"orig-manifest-{i}\n", encoding="utf-8")
                # run-0 (25d), run-1 (20d), run-2 (15d), run-3 (10d), run-4 (2h)
                _set_old_mtime(rdir, (5 - i) * 86400 * 5 if i < 4 else 7200)

            res = prune_captures(
                runs,
                keep_last=2,
                max_age_days=14,
                max_gb=10.0,
                min_age_mins=30,
                archive_to=arch,
                live_state=(set(), [], True),
                quiet=True,
            )

            self.assertEqual(res["kept"], 2)
            self.assertEqual(res["pruned"], 3)
            self.assertEqual(res["archived"], 3)
            self.assertTrue((lane / "run-4").is_dir())
            self.assertTrue((lane / "run-3").is_dir())
            self.assertFalse((lane / "run-0").exists())
            # Source's own SHA256SUMS is preserved intact under payload/SHA256SUMS
            self.assertEqual((arch / "MyApp/ui-lane/run-0/payload/SHA256SUMS").read_text(), "orig-manifest-0\n")
            self.assertTrue((arch / "MyApp/ui-lane/run-0/SHA256SUMS").is_file())

            # F-04: Re-creating run-0 and pruning again must NOT overwrite existing archive
            r0_new = lane / "run-0"
            r0_new.mkdir(parents=True)
            (r0_new / "frame.png").write_bytes(b"different-content")
            _set_old_mtime(r0_new, 30 * 86400)
            res2 = prune_captures(
                runs,
                keep_last=2,
                max_age_days=14,
                max_gb=10.0,
                min_age_mins=30,
                archive_to=arch,
                live_state=(set(), [], True),
                quiet=True,
            )
            self.assertEqual(res2["errors"], 1)
            self.assertTrue(r0_new.exists())
            self.assertEqual((arch / "MyApp/ui-lane/run-0/payload/SHA256SUMS").read_text(), "orig-manifest-0\n")

    def test_max_age_days_actually_governs_and_held_runs_do_not_consume_budget_savings(self) -> None:
        # F-10: 3 recent-enough runs (2d, 3d, 4d) with keep_last=2 and max_age_days=90 must NOT prune under budget;
        # and when over budget with oldest held open, middle run MUST be evicted instead of 0 pruned!
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "Runs"
            lane = runs / "MyApp" / "ui-lane"
            for i, age_d in enumerate((4, 3, 2)):
                rdir = lane / f"run-{i}"
                rdir.mkdir(parents=True)
                (rdir / "blob.bin").write_bytes(b"a" * (1024 * 1024))  # 1 MiB each
                _set_old_mtime(rdir, age_d * 86400)

            res_90 = prune_captures(
                runs, keep_last=2, max_age_days=90, max_gb=10.0, min_age_mins=30,
                dry_run=True, live_state=(set(), [], True), quiet=True,
            )
            self.assertEqual(res_90["pruned"], 0)

            res_1 = prune_captures(
                runs, keep_last=2, max_age_days=1, max_gb=10.0, min_age_mins=30,
                dry_run=True, live_state=(set(), [], True), quiet=True,
            )
            self.assertEqual(res_1["pruned"], 1)

            # Budget of 2 MiB (~0.002 GiB) with oldest run-0 held open -> must evict middle run-1!
            open_oldest = {os.path.realpath(lane / "run-0" / "blob.bin")}
            res_budget = prune_captures(
                runs, keep_last=3, max_age_days=90, max_gb=0.002, min_age_mins=30,
                dry_run=True, live_state=(open_oldest, [], True), quiet=True,
            )
            self.assertEqual(res_budget["held"], 1)
            self.assertEqual(res_budget["pruned"], 1)


class ArchiveLogsTests(unittest.TestCase):
    def test_dual_drive_preserves_claude_memory_open_files_and_prevents_collision_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            old_log = home / ".claude" / "projects" / "p1" / "old.jsonl"
            mem_dir = home / ".claude" / "projects" / "p1" / "memory"
            open_log = home / ".claude" / "projects" / "p1" / "open.jsonl"
            mem_dir.mkdir(parents=True)  # Even an EMPTY memory/ dir must be preserved!
            for f in (old_log, open_log):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text('{"event":"test"}\n' * 400, encoding="utf-8")
                _set_old_mtime(f, 45 * 86400)

            cfg = default_config(external_drive=str(ext), home=home)
            with mock.patch("agent_disk_guard.archives.is_mounted_writable", return_value=True):
                res = run_archive_logs(
                    cfg,
                    min_age_days=30,
                    home=str(home),
                    live_state=({os.path.realpath(open_log)}, [], True),
                    quiet=True,
                )

            self.assertEqual(res["mode"], "dual-drive")
            self.assertEqual(res["files"], 1)
            self.assertFalse(old_log.exists())
            archived = ext / "AgentArchives/claude-projects/p1/old.jsonl"
            self.assertTrue(archived.is_file())
            self.assertTrue(mem_dir.is_dir())
            self.assertTrue(open_log.is_file())

            # F-04: Re-using same path with different content must NOT overwrite existing archive
            old_log.write_text('{"event":"different"}\n' * 10, encoding="utf-8")
            _set_old_mtime(old_log, 45 * 86400)
            with mock.patch("agent_disk_guard.archives.is_mounted_writable", return_value=True):
                res2 = run_archive_logs(
                    cfg, min_age_days=30, home=str(home), live_state=(set(), [], True), quiet=True
                )
            self.assertEqual(res2["errors"], 1)
            self.assertTrue(old_log.is_file())
            self.assertIn('"test"', archived.read_text(encoding="utf-8"))

    def test_single_drive_lossless_gzip_compression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            old_log = home / ".codex" / "sessions" / "2026" / "session.jsonl"
            old_log.parent.mkdir(parents=True, exist_ok=True)
            payload = ('{"role":"assistant","text":"hello world"}\n' * 500).encode("utf-8")
            old_log.write_bytes(payload)
            _set_old_mtime(old_log, 45 * 86400)

            cfg = default_config(external_drive=None, home=home)
            noop = run_archive_logs(cfg, home=str(home), live_state=(set(), [], True), quiet=True)
            self.assertEqual(noop["mode"], "single-drive-noop")
            self.assertTrue(old_log.is_file())

            comp = run_archive_logs(
                cfg, compress_single_drive=True, home=str(home), live_state=(set(), [], True), quiet=True
            )
            self.assertEqual(comp["mode"], "single-drive-compress")
            self.assertEqual(comp["files"], 1)
            self.assertFalse(old_log.exists())
            gz_path = Path(str(old_log) + ".gz")
            self.assertTrue(gz_path.is_file())
            self.assertEqual(gzip.decompress(gz_path.read_bytes()), payload)

    def test_dual_drive_eperm_logs_once_per_root_and_preserves_all_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            pdir = home / ".claude" / "projects" / "p1"
            pdir.mkdir(parents=True)
            logs = []
            for i in range(5):
                f = pdir / f"old-{i}.jsonl"
                f.write_text('{"n":1}\n', encoding="utf-8")
                _set_old_mtime(f, 45 * 86400)
                logs.append(f)

            cfg = default_config(external_drive=str(ext), home=home)
            call_count = 0

            def fake_copy(src: str, dst: str, **kwargs: object) -> str:
                nonlocal call_count
                call_count += 1
                raise PermissionError(errno.EPERM, "Operation not permitted", dst)

            with mock.patch("agent_disk_guard.archives.is_mounted_writable", return_value=True), \
                    mock.patch("agent_disk_guard.archives.verified_copy_file", side_effect=fake_copy):
                res = run_archive_logs(
                    cfg, min_age_days=30, home=str(home), live_state=(set(), [], True), quiet=True
                )

            self.assertEqual(call_count, 1)
            self.assertEqual(res["files"], 0)
            self.assertEqual(res["errors"], 1)
            self.assertEqual(len(res["eperm_warnings"]), 1)
            for f in logs:
                self.assertTrue(f.is_file())


class SimlockAndSchedulerTests(unittest.TestCase):
    def test_simlock_missing_db_raises_and_dry_run_is_readonly(self) -> None:
        # F-06
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shome = home / ".simlock"
            old_root = shome / "devices" / "ios"
            old_root.mkdir(parents=True)
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            (shome / "config.json").write_text(
                json.dumps({"drivers": {"ios": {"deviceRoot": str(ext / "Simlock/devices/ios")}}}),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                simlock_helper.active_leases(home=str(home))

            # Create valid state.db with real ttl_deadline schema and 0 active leases
            db = shome / "state.db"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE leases (id TEXT, requester_id TEXT, ttl_deadline INTEGER)")
            conn.commit()
            conn.close()

            cfg = default_config(external_drive=str(ext), home=home)
            with mock.patch("agent_disk_guard.simlock_helper.simlock_installed", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.is_mounted_writable", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.subprocess.run") as mock_run:
                rc = simlock_helper.run_simlock_cutover(cfg, dry_run=True, home=str(home))
            self.assertEqual(rc, 0)
            self.assertEqual(mock_run.call_count, 0)
            self.assertTrue(old_root.is_dir())

            # CLI dispatch with --dry-run alone must pass dry_run=True to run_simlock_cutover
            with mock.patch("agent_disk_guard.cli.load_config", return_value=cfg), \
                    mock.patch("agent_disk_guard.cli.run_simlock_cutover", return_value=0) as mock_cut:
                cli.main(["simlock-cutover", "--dry-run"])
            mock_cut.assert_called_once()
            self.assertTrue(mock_cut.call_args.kwargs.get("dry_run"))
            self.assertFalse(mock_cut.call_args.kwargs.get("delete_old_root"))

    def test_simlock_restarts_daemon_on_post_stop_lease_and_preserves_old_root_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shome = home / ".simlock"
            old_root = shome / "devices" / "ios"
            old_root.mkdir(parents=True)
            (old_root / "marker.txt").write_text("keep\n", encoding="utf-8")
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            new_root = ext / "Simlock" / "devices" / "ios"
            (shome / "config.json").write_text(
                json.dumps({"drivers": {"ios": {"deviceRoot": str(new_root)}}}),
                encoding="utf-8",
            )
            cfg = default_config(external_drive=str(ext), home=home)

            # 1. Lease acquired right after stop must restart simlockd and return 10 without touching old_root
            calls: list[list[str]] = []

            def fake_subproc(cmd: list[str], **kwargs: object) -> mock.Mock:
                calls.append(cmd)
                if cmd[:3] == ["simlock", "config", "get"]:
                    return mock.Mock(returncode=0, stdout=str(new_root) + "\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("agent_disk_guard.simlock_helper.simlock_installed", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.is_mounted_writable", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.time.sleep"), \
                    mock.patch("agent_disk_guard.simlock_helper.active_leases", side_effect=[[], [("L1", "req", "2026-12-01")]]), \
                    mock.patch("agent_disk_guard.simlock_helper.subprocess.run", side_effect=fake_subproc):
                rc = simlock_helper.run_simlock_cutover(cfg, home=str(home))
            self.assertEqual(rc, 10)
            self.assertEqual(calls, [["simlock", "daemon", "stop"], ["simlock", "daemon", "start"]])
            self.assertTrue(old_root.is_dir())

            # 2. Clean cutover without --delete-old-root preserves staged old root
            calls.clear()
            with mock.patch("agent_disk_guard.simlock_helper.simlock_installed", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.is_mounted_writable", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.time.sleep"), \
                    mock.patch("agent_disk_guard.simlock_helper.active_leases", side_effect=[[], []]), \
                    mock.patch("agent_disk_guard.simlock_helper.subprocess.run", side_effect=fake_subproc):
                rc2 = simlock_helper.run_simlock_cutover(cfg, delete_old_root=False, home=str(home))
            self.assertEqual(rc2, 0)
            self.assertFalse(old_root.exists())
            staged = list((shome / "devices").glob("ios.cutover-old-*"))
            self.assertEqual(len(staged), 1)
            self.assertEqual((staged[0] / "marker.txt").read_text(encoding="utf-8"), "keep\n")

            # 3. Clean cutover WITH --delete-old-root deletes the staged old root
            old_root.mkdir(parents=True)
            (old_root / "marker2.txt").write_text("del\n", encoding="utf-8")
            staged[0].rename(shome / "devices" / "prev-backup")
            with mock.patch("agent_disk_guard.simlock_helper.simlock_installed", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.is_mounted_writable", return_value=True), \
                    mock.patch("agent_disk_guard.simlock_helper.time.sleep"), \
                    mock.patch("agent_disk_guard.simlock_helper.active_leases", side_effect=[[], []]), \
                    mock.patch("agent_disk_guard.simlock_helper.subprocess.run", side_effect=fake_subproc):
                rc3 = simlock_helper.run_simlock_cutover(cfg, delete_old_root=True, home=str(home))
            self.assertEqual(rc3, 0)
            self.assertFalse(old_root.exists())
            self.assertEqual(list((shome / "devices").glob("ios.cutover-old-*")), [])

            # 4. Daily janitor must never invoke simlock cutover automatically
            self.assertFalse(hasattr(janitor, "run_simlock_cutover"))

    def test_scheduler_serialization_handles_special_chars_and_spaces(self) -> None:
        # F-07: '&' in macOS path must produce valid plist XML; spaces & '%' in Linux ExecStart must be quoted
        xml_bytes = platform_os.render_launchagent_plist(
            Path("/Volumes/R&D/bin/agent-disk-guard"),
            Path("/Users/test/Library/Logs/a&b.log"),
        )
        parsed = plistlib.loads(xml_bytes)
        self.assertEqual(parsed["ProgramArguments"][0], "/Volumes/R&D/bin/agent-disk-guard")

        unit = platform_os.render_systemd_service("/usr/bin/python3", Path("/opt/Build Tools/100%/agent-disk-guard"))
        self.assertIn('ExecStart="/usr/bin/python3" "/opt/Build Tools/100%%/agent-disk-guard" "janitor"', unit)


class HookAndCliTests(unittest.TestCase):
    def test_twig_hook_segment_parsing_edge_cases(self) -> None:
        # F-11: quoted prose, -c options, quoted -C paths, chained --no-checkout spoofing, subshells
        hooks = [REPO_ROOT / "hooks" / "twig-worktree-guard.sh", REPO_ROOT / "hooks" / "twig-worktree-guard.py"]
        with tempfile.TemporaryDirectory() as fakebin:
            fake_twig = Path(fakebin) / "git-twig"
            fake_twig.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_twig.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = f"{fakebin}:{env.get('PATH', '')}"

            cases = [
                ("git worktree add -b feat/x ../x main", True),
                ("git -c core.autocrlf=false worktree add ../x main", True),
                ('git -C "/path with spaces/repo" worktree add ../x main', True),
                ("git worktree add ../x main && echo --no-checkout", True),
                ("$(git worktree add ../x main)", True),
                ("git twig new -b feat/x ../x main", False),
                ("git worktree add --detach --no-checkout /tmp/wt main", False),
                ('echo "; git worktree add ../x main"', False),
            ]
            for hook in hooks:
                cmd = [sys.executable, str(hook)] if hook.suffix == ".py" else [str(hook)]
                for shell_cmd, should_deny in cases:
                    with self.subTest(hook=hook.name, cmd=shell_cmd):
                        p = subprocess.run(
                            cmd,
                            input=json.dumps({"tool_input": {"command": shell_cmd}}),
                            text=True,
                            capture_output=True,
                            env=env,
                        )
                        self.assertEqual(p.returncode, 0)
                        if should_deny:
                            data = json.loads(p.stdout)
                            self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "deny")
                        else:
                            self.assertEqual(p.stdout.strip(), "")

    def test_cross_platform_paths(self) -> None:
        with mock.patch.object(sys, "platform", "linux"):
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/linux/cache", "XDG_CONFIG_HOME": "/linux/cfg"}):
                self.assertEqual(platform_os.os_name(), "linux")
                self.assertEqual(str(platform_os.default_local_cache_base()), "/linux/cache/agent-disk-guard")
                self.assertEqual(str(platform_os.default_config_path()), "/linux/cfg/agent-disk-guard/config.json")
        with mock.patch.object(sys, "platform", "win32"):
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": "/win/local", "APPDATA": "/win/roam"}):
                self.assertEqual(platform_os.os_name(), "windows")
                self.assertEqual(str(platform_os.default_local_cache_base()), "/win/local/agent-disk-guard")
                self.assertEqual(str(platform_os.default_config_path()), "/win/roam/agent-disk-guard/config.json")

    def test_pre_commit_size_guard_blocks_xcresult_and_oversized(self) -> None:
        hook = REPO_ROOT / "templates" / "pre-commit-size-guard.sh"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            small = repo / "ok.txt"
            small.write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "ok.txt"], check=True)
            env = dict(os.environ, MAX_FILE_KB="10", MAX_TOTAL_STAGED_KB="20")
            ok_res = subprocess.run([str(hook)], cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(ok_res.returncode, 0)

            big = repo / "huge.bin"
            big.write_bytes(b"0" * 30000)
            subprocess.run(["git", "-C", str(repo), "add", "huge.bin"], check=True)
            bad_res = subprocess.run([str(hook)], cwd=repo, env=env, capture_output=True, text=True)
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertIn("REFUSED", bad_res.stderr)

    def test_cli_smoke_version_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_DISK_GUARD_CONFIG=str(Path(tmp) / "config.json"))
            v = subprocess.run([str(CLI_BIN), "--version"], capture_output=True, text=True, env=env)
            self.assertEqual(v.returncode, 0)
            self.assertIn("agent-disk-guard", v.stdout)

            doc = subprocess.run([str(CLI_BIN), "doctor"], capture_output=True, text=True, env=env)
            self.assertEqual(doc.returncode, 0)
            self.assertIn("Operating mode:", doc.stdout)


if __name__ == "__main__":
    unittest.main()
