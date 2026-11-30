"""Concurrency-safety primitives: fast PID-filtered lsof, mtime guards, SHA-256 verification."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterable

RELEVANT_PROCESS_KEYWORDS = (
    "claude",
    "codex",
    "cursor",
    "xcode",
    "swift",
    "chrome",
    "chromium",
    "playwright",
    "puppeteer",
    "headless",
    "idb_companion",
    "simlock",
    "testmanagerd",
    "node",
    "pnpm",
    "turbo",
    "cargo",
    "zsh",
    "bash",
)

ACTIVE_BUILD_KEYWORDS = (
    "xcodebuild",
    "swift-frontend",
    "swiftc",
    "cargo build",
    "cargo test",
    "scripts/gate",
    "scripts/capture",
    "merge-slice",
)


def internal_volume_mount() -> str:
    return "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"


def volume_stats(mount: str) -> dict[str, float]:
    st = os.statvfs(mount)
    total = (st.f_blocks * st.f_frsize) / (1024 ** 3)
    free = (st.f_bavail * st.f_frsize) / (1024 ** 3)
    used_pct = ((total - free) / total * 100.0) if total > 0 else 0.0
    return {"total_gib": total, "free_gib": free, "used_pct": used_pct}


def free_gib(mount: str | None = None) -> float:
    return volume_stats(mount or internal_volume_mount())["free_gib"]


def is_mounted_writable(path: str) -> bool:
    """Check that an external volume path is actually mounted and writable."""
    # Allow test suites to simulate a mounted directory without requiring root mount privileges
    simulated = os.environ.get("AGENT_DISK_GUARD_SIMULATED_MOUNT")
    if simulated and os.path.realpath(path) == os.path.realpath(simulated):
        return os.path.isdir(path) and os.access(path, os.W_OK)
    return os.path.ismount(path) and os.access(path, os.W_OK)


def is_under(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([path, parent]) == parent and path != parent
    except ValueError:
        return False


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verified_copy_file(src: str | Path, dst: str | Path) -> str:
    """Copy src -> dst and verify identical SHA-256 before returning the digest."""
    src_p = Path(src)
    dst_p = Path(dst)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    src_hash = sha256_file(src_p)
    shutil.copy2(src_p, dst_p)
    dst_hash = sha256_file(dst_p)
    if dst_hash != src_hash:
        try:
            dst_p.unlink()
        except OSError:
            pass
        raise RuntimeError(f"SHA-256 verification failed copying {src_p} -> {dst_p}")
    return src_hash


def collect_live_state() -> tuple[set[str], list[str]]:
    """Collect open file paths (fast PID-filtered lsof -n -P) and active build cmdlines.

    Avoids full-OS `lsof -Fn`, which frequently stalls on macOS resolving sockets/DNS.
    """
    open_paths: set[str] = set()
    active_build_cmds: list[str] = []
    relevant_pids: list[str] = []
    self_pid = str(os.getpid())

    try:
        ps_out = subprocess.check_output(
            ["ps", "-eo", "pid,args"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
        for line in ps_out.splitlines()[1:]:
            parts = line.strip().split(None, 1)
            if len(parts) < 2 or not parts[0].isdigit() or parts[0] == self_pid:
                continue
            pid, cmd = parts
            low = cmd.lower()
            if "agent-disk-guard" in low or "reclaim-cache" in low:
                continue
            if any(k in low for k in ACTIVE_BUILD_KEYWORDS):
                active_build_cmds.append(cmd)
            if any(k in low for k in RELEVANT_PROCESS_KEYWORDS):
                relevant_pids.append(pid)
    except Exception:
        pass

    # 1. All live process working directories
    try:
        out = subprocess.check_output(
            ["lsof", "-n", "-P", "-a", "-d", "cwd", "-Fn"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        for line in out.splitlines():
            if line.startswith("n/"):
                open_paths.add(line[1:])
    except Exception:
        pass

    # 2. Open files of agent, build, simulator, and browser processes (50 PIDs/batch)
    for i in range(0, len(relevant_pids), 50):
        chunk = ",".join(relevant_pids[i : i + 50])
        try:
            out = subprocess.check_output(
                ["lsof", "-n", "-P", "-a", "-p", chunk, "-Fn"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            )
            for line in out.splitlines():
                if line.startswith("n/"):
                    open_paths.add(line[1:])
        except Exception:
            pass

    return open_paths, active_build_cmds


def is_in_use(
    real_path: str,
    open_paths: Iterable[str],
    active_build_cmds: Iterable[str],
) -> tuple[bool, str]:
    """Return (True, reason) if any live process holds a handle, cwd, or build ref."""
    prefix = real_path.rstrip("/") + "/"
    for op in open_paths:
        if op == real_path or op.startswith(prefix):
            return True, f"open handle: {op[:120]}"

    owner_dir = None
    idx = real_path.find("/build/")
    if idx != -1:
        owner_dir = real_path[:idx]

    for cmd in active_build_cmds:
        if real_path in cmd or (owner_dir and owner_dir in cmd):
            return True, f"active build: {cmd[:120]}"

    return False, ""


def newest_mtime(path: str, max_children: int = 200) -> float:
    """Fast staleness probe across path and its immediate children."""
    newest = 0.0
    try:
        newest = max(newest, os.lstat(path).st_mtime)
        if os.path.isdir(path):
            with os.scandir(path) as it:
                for i, entry in enumerate(it):
                    if i >= max_children:
                        break
                    try:
                        newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                    except OSError:
                        pass
    except OSError:
        pass
    return newest


def dir_kb(path: str, timeout: int = 45) -> int:
    try:
        out = subprocess.check_output(
            ["du", "-sk", path],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
        return int(out.split()[0])
    except Exception:
        return 0
