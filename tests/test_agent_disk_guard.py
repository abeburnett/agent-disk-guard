"""Comprehensive test suite for agent-disk-guard (stdlib unittest only)."""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_DIR = REPO_ROOT / "lib"
CLI_BIN = REPO_ROOT / "bin" / "agent-disk-guard"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from agent_disk_guard.archives import run_archive_logs  # noqa: E402
from agent_disk_guard.cache_path import MountGuardError, resolve_path  # noqa: E402
from agent_disk_guard.captures import prune_captures  # noqa: E402
from agent_disk_guard.config import default_config  # noqa: E402
from agent_disk_guard import platform_os  # noqa: E402
from agent_disk_guard.reclaim import is_allowed_target, run_reclaim  # noqa: E402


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

    def test_dual_drive_resolves_when_mounted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            checkout = Path(tmp) / "ws" / "MyApp"
            checkout.mkdir(parents=True)
            cfg = default_config(external_drive=str(ext), home=home)
            prev = os.environ.get("AGENT_DISK_GUARD_SIMULATED_MOUNT")
            os.environ["AGENT_DISK_GUARD_SIMULATED_MOUNT"] = str(ext)
            try:
                dd = resolve_path(cfg, "derived", "MyApp", str(checkout))
                self.assertTrue(dd.startswith(str(ext / "BuildCache/MyApp/")))
                self.assertTrue(os.path.isdir(dd))
            finally:
                if prev is None:
                    os.environ.pop("AGENT_DISK_GUARD_SIMULATED_MOUNT", None)
                else:
                    os.environ["AGENT_DISK_GUARD_SIMULATED_MOUNT"] = prev


class ReclaimSafetyTests(unittest.TestCase):
    def test_allowlist_refuses_source_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ws = home / "workspace"
            src = ws / "MyApp" / "Sources"
            dd = ws / "MyApp" / "build" / "DerivedData"
            link_dd = ws / "MyApp" / "build" / "DerivedData-link"
            src.mkdir(parents=True)
            dd.mkdir(parents=True)
            os.symlink(src, link_dd)

            cfg = default_config(external_drive=None, home=home)
            cfg["workspace_roots"] = [str(ws)]

            ok_src, _ = is_allowed_target(str(src), cfg, home=str(home))
            ok_link, why_link = is_allowed_target(str(link_dd), cfg, home=str(home))
            ok_dd, why_dd = is_allowed_target(str(dd), cfg, home=str(home))

            self.assertFalse(ok_src)
            self.assertFalse(ok_link)
            self.assertIn("symlink", why_link)
            self.assertTrue(ok_dd)
            self.assertEqual(why_dd, "project DerivedData")

    def test_reclaim_holds_open_recent_and_deletes_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ws = home / "workspace"
            stale_dd = ws / "MyApp" / ".claude" / "worktrees" / "wt1" / "build" / "DerivedData"
            recent_dd = ws / "MyApp" / ".claude" / "worktrees" / "wt2" / "build" / "DerivedData"
            open_dd = ws / "MyApp" / ".claude" / "worktrees" / "wt3" / "build" / "DerivedData"
            headless = home / "Library" / "Application Support" / "Google" / "Chrome-headless" / "scoped_dirABC123"
            for d in (stale_dd, recent_dd, open_dd, headless):
                d.mkdir(parents=True)
                (d / "dummy.bin").write_bytes(b"x" * 2048)

            _set_old_mtime(stale_dd, 7200)
            _set_old_mtime(open_dd, 7200)
            _set_old_mtime(headless, 7200)
            # recent_dd keeps current mtime

            cfg = default_config(external_drive=None, home=home)
            cfg["workspace_roots"] = [str(ws)]

            open_paths = {os.path.realpath(open_dd / "dummy.bin")}
            res = run_reclaim(
                cfg,
                paths=[str(stale_dd), str(recent_dd), str(open_dd), str(headless)],
                min_age_mins=30,
                home=str(home),
                live_state=(open_paths, []),
                quiet=True,
            )

            self.assertEqual(res["deleted_count"], 2)
            self.assertEqual(res["chrome_headless_count"], 1)
            self.assertEqual(res["held_count"], 2)
            self.assertFalse(stale_dd.exists())
            self.assertFalse(headless.exists())
            self.assertTrue(recent_dd.exists())
            self.assertTrue(open_dd.exists())


class CaptureRetentionTests(unittest.TestCase):
    def test_keep_last_and_verified_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "Runs"
            arch = Path(tmp) / "Archive"
            lane = runs / "MyApp" / "ui-lane"
            for i in range(5):
                rdir = lane / f"run-{i}"
                rdir.mkdir(parents=True)
                (rdir / "frame.png").write_bytes(f"frame-{i}".encode() * 512)
                # run-0 oldest (50d), run-4 newest (2h)
                _set_old_mtime(rdir, (5 - i) * 86400 * 5 if i < 4 else 7200)

            res = prune_captures(
                runs,
                keep_last=2,
                max_age_days=14,
                max_gb=10.0,
                min_age_mins=30,
                archive_to=arch,
                live_state=(set(), []),
                quiet=True,
            )

            self.assertEqual(res["kept"], 2)
            self.assertEqual(res["pruned"], 3)
            self.assertEqual(res["archived"], 3)
            self.assertTrue((lane / "run-4").is_dir())
            self.assertTrue((lane / "run-3").is_dir())
            self.assertFalse((lane / "run-0").exists())
            self.assertTrue((arch / "MyApp/ui-lane/run-0/SHA256SUMS").is_file())


class ArchiveLogsTests(unittest.TestCase):
    def test_dual_drive_preserves_claude_memory_and_open_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            ext = Path(tmp) / "MockSSD"
            ext.mkdir()
            old_log = home / ".claude" / "projects" / "p1" / "old.jsonl"
            mem_file = home / ".claude" / "projects" / "p1" / "memory" / "MEMORY.md"
            open_log = home / ".claude" / "projects" / "p1" / "open.jsonl"
            for f in (old_log, mem_file, open_log):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text('{"event":"test"}\n' * 400, encoding="utf-8")
                _set_old_mtime(f, 45 * 86400)

            cfg = default_config(external_drive=str(ext), home=home)
            prev = os.environ.get("AGENT_DISK_GUARD_SIMULATED_MOUNT")
            os.environ["AGENT_DISK_GUARD_SIMULATED_MOUNT"] = str(ext)
            try:
                res = run_archive_logs(
                    cfg,
                    min_age_days=30,
                    home=str(home),
                    live_state=({os.path.realpath(open_log)}, []),
                    quiet=True,
                )
            finally:
                if prev is None:
                    os.environ.pop("AGENT_DISK_GUARD_SIMULATED_MOUNT", None)
                else:
                    os.environ["AGENT_DISK_GUARD_SIMULATED_MOUNT"] = prev

            self.assertEqual(res["mode"], "dual-drive")
            self.assertEqual(res["files"], 1)
            self.assertFalse(old_log.exists())
            self.assertTrue((ext / "AgentArchives/claude-projects/p1/old.jsonl").is_file())
            self.assertTrue(mem_file.is_file())
            self.assertTrue(open_log.is_file())

    def test_single_drive_lossless_gzip_compression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            old_log = home / ".codex" / "sessions" / "2026" / "session.jsonl"
            old_log.parent.mkdir(parents=True, exist_ok=True)
            payload = ('{"role":"assistant","text":"hello world"}\n' * 500).encode("utf-8")
            old_log.write_bytes(payload)
            _set_old_mtime(old_log, 45 * 86400)

            cfg = default_config(external_drive=None, home=home)
            # Default Single-Drive is safe no-op
            noop = run_archive_logs(cfg, home=str(home), live_state=(set(), []), quiet=True)
            self.assertEqual(noop["mode"], "single-drive-noop")
            self.assertTrue(old_log.is_file())

            # Opt-in --compress losslessly gzips and verifies SHA-256
            comp = run_archive_logs(
                cfg, compress_single_drive=True, home=str(home), live_state=(set(), []), quiet=True
            )
            self.assertEqual(comp["mode"], "single-drive-compress")
            self.assertEqual(comp["files"], 1)
            self.assertFalse(old_log.exists())
            gz_path = Path(str(old_log) + ".gz")
            self.assertTrue(gz_path.is_file())
            self.assertEqual(gzip.decompress(gz_path.read_bytes()), payload)


class HookAndCliTests(unittest.TestCase):
    def test_twig_hook_blocks_raw_worktree_add_and_allows_twig_new(self) -> None:
        hooks = [REPO_ROOT / "hooks" / "twig-worktree-guard.sh", REPO_ROOT / "hooks" / "twig-worktree-guard.py"]
        with tempfile.TemporaryDirectory() as fakebin:
            # Ensure git-twig appears installed inside PATH for deterministic test
            fake_twig = Path(fakebin) / "git-twig"
            fake_twig.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_twig.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = f"{fakebin}:{env.get('PATH', '')}"

            for hook in hooks:
                cmd = [sys.executable, str(hook)] if hook.suffix == ".py" else [str(hook)]
                with self.subTest(hook=hook.name):
                    # 1. Raw git worktree add -> denied
                    p_bad = subprocess.run(
                        cmd,
                        input=json.dumps({"tool_input": {"command": "git worktree add -b feat/x ../x main"}}),
                        text=True,
                        capture_output=True,
                        env=env,
                    )
                    self.assertEqual(p_bad.returncode, 0)
                    data = json.loads(p_bad.stdout)
                    self.assertEqual(data["hookSpecificOutput"]["permissionDecision"], "deny")

                    # 2. git twig new -> allowed (empty stdout)
                    p_ok = subprocess.run(
                        cmd,
                        input=json.dumps({"tool_input": {"command": "git twig new -b feat/x ../x main"}}),
                        text=True,
                        capture_output=True,
                        env=env,
                    )
                    self.assertEqual(p_ok.returncode, 0)
                    self.assertEqual(p_ok.stdout.strip(), "")

                    # 3. Sparse --no-checkout -> allowed
                    p_sparse = subprocess.run(
                        cmd,
                        input=json.dumps({"tool_input": {"command": "git worktree add --detach --no-checkout /tmp/wt main"}}),
                        text=True,
                        capture_output=True,
                        env=env,
                    )
                    self.assertEqual(p_sparse.returncode, 0)
                    self.assertEqual(p_sparse.stdout.strip(), "")

    def test_cross_platform_paths(self) -> None:
        from unittest import mock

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
