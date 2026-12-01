"""Concurrency-safety primitives: NUL-safe user-wide lsof, deep mtime guards, atomic no-clobber SHA-256 verification."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable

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

from .platform_os import (  # noqa: E402
    internal_volume_mount,
    is_linux,
    is_volume_mounted_writable as is_mounted_writable,
    is_windows,
    volume_stats,
)


def free_gib(mount: str | None = None) -> float:
    return volume_stats(mount or internal_volume_mount())["free_gib"]


def is_under(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([path, parent]) == parent and path != parent
    except ValueError:
        return False


def has_symlink_component(path: str, root: str | None = None) -> bool:
    """Return True if `path`, `root`, or any component between `root` and `path` is a symlink."""
    if root is not None:
        p_root = Path(root)
        if p_root.is_symlink():
            return True
    cur = Path(os.path.abspath(path))
    stop = Path(os.path.abspath(root)) if root is not None else None
    stop_real = os.path.realpath(str(stop)) if stop is not None else None
    while True:
        if cur.is_symlink():
            return True
        if stop is not None and (cur == stop or os.path.realpath(str(cur)) == stop_real):
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verified_copy_file(
    src: str | Path,
    dst: str | Path,
    *,
    allow_existing_identical: bool = True,
) -> str:
    """Copy src -> dst via a unique temp file, verify identical SHA-256, and publish
    without clobbering any differing existing destination or following symlinks."""
    src_p = Path(src)
    dst_p = Path(dst)
    if dst_p.is_symlink():
        raise FileExistsError(f"Refusing to write through symlink destination: {dst_p}")
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    if dst_p.parent.is_symlink():
        raise FileExistsError(f"Refusing to write into symlink directory: {dst_p.parent}")

    src_hash = sha256_file(src_p)
    fd, tmp_name = tempfile.mkstemp(prefix=".adg-copy-", dir=str(dst_p.parent))
    tmp_p = Path(tmp_name)
    try:
        with open(src_p, "rb") as fin, os.fdopen(fd, "wb") as fout:
            while True:
                chunk = fin.read(1024 * 1024)
                if not chunk:
                    break
                fout.write(chunk)
        shutil.copystat(src_p, tmp_p)
        dst_hash = sha256_file(tmp_p)
        if dst_hash != src_hash:
            raise RuntimeError(f"SHA-256 verification failed copying {src_p} -> {dst_p}")

        if os.path.lexists(dst_p):
            if dst_p.is_symlink():
                raise FileExistsError(f"Refusing to overwrite symlink destination: {dst_p}")
            if allow_existing_identical and dst_p.is_file() and sha256_file(dst_p) == src_hash:
                tmp_p.unlink(missing_ok=True)
                return src_hash
            raise FileExistsError(f"Archive collision with differing content at {dst_p}")

        # Atomic no-clobber publish via hard link + unlink where supported
        try:
            os.link(tmp_p, dst_p)
            tmp_p.unlink(missing_ok=True)
        except FileExistsError:
            if allow_existing_identical and dst_p.is_file() and sha256_file(dst_p) == src_hash:
                tmp_p.unlink(missing_ok=True)
                return src_hash
            raise FileExistsError(f"Archive collision with differing content at {dst_p}")
        except OSError:
            # Filesystems without hardlinks (e.g. exFAT): check non-existence and rename
            if os.path.lexists(dst_p):
                raise FileExistsError(f"Archive collision at {dst_p}")
            os.replace(tmp_p, dst_p)
        return src_hash
    except BaseException:
        tmp_p.unlink(missing_ok=True)
        raise


def _parse_lsof_nul(raw: bytes) -> set[str]:
    """Parse `lsof -F0n` output cleanly even when filenames contain spaces or newlines."""
    paths: set[str] = set()
    for token in raw.split(b"\x00"):
        if not token:
            continue
        if token.startswith(b"\n"):
            token = token[1:]
        if token.startswith(b"n/"):
            paths.add(os.fsdecode(token[1:]))
    return paths


def _collect_linux_proc_open_paths() -> tuple[set[str], bool]:
    """Scan /proc/<pid>/{cwd,fd/*} across all readable PIDs owned by this user."""
    open_paths: set[str] = set()
    if not os.path.isdir("/proc"):
        return open_paths, False
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    self_pid = str(os.getpid())
    try:
        entries = os.listdir("/proc")
    except OSError:
        return open_paths, False

    scan_ok = True
    for name in entries:
        if not name.isdigit() or name == self_pid:
            continue
        pdir = f"/proc/{name}"
        try:
            st = os.stat(pdir)
        except OSError:
            continue
        if my_uid is not None and st.st_uid != my_uid:
            continue
        try:
            open_paths.add(os.readlink(f"{pdir}/cwd"))
        except FileNotFoundError:
            continue
        except OSError:
            scan_ok = False
        fd_dir = f"{pdir}/fd"
        try:
            fds = os.listdir(fd_dir)
        except FileNotFoundError:
            continue
        except OSError:
            scan_ok = False
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
                if target.startswith("/"):
                    open_paths.add(target)
            except OSError:
                pass
    return open_paths, scan_ok


def collect_live_state() -> tuple[set[str], list[str], bool]:
    """Collect open file paths, active build cmdlines, and whether process inspection completed.

    Returns (open_paths, active_build_cmds, scan_complete).
    If scan_complete is False, callers MUST hold deletion targets fail-closed.
    """
    open_paths: set[str] = set()
    active_build_cmds: list[str] = []
    self_pid = str(os.getpid())

    if is_windows():
        shell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not shell:
            return open_paths, active_build_cmds, False
        try:
            res = subprocess.run(
                [
                    shell, "-NoProfile", "-NonInteractive", "-Command",
                    "Get-CimInstance Win32_Process | Select-Object -ExpandProperty CommandLine",
                ],
                capture_output=True, text=True, timeout=15,
            )
            if res.returncode != 0:
                return open_paths, active_build_cmds, False
            for line in res.stdout.splitlines():
                low = line.lower()
                if any(k in low for k in ACTIVE_BUILD_KEYWORDS) and "agent-disk-guard" not in low:
                    active_build_cmds.append(line.strip())
            return open_paths, active_build_cmds, True
        except Exception:
            return open_paths, active_build_cmds, False

    ps_ok = False
    try:
        res_ps = subprocess.run(
            ["ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res_ps.returncode == 0:
            ps_ok = True
            for line in res_ps.stdout.splitlines()[1:]:
                parts = line.strip().split(None, 1)
                if len(parts) < 2 or not parts[0].isdigit() or parts[0] == self_pid:
                    continue
                _, cmd = parts
                low = cmd.lower()
                if "agent-disk-guard" in low or "reclaim-cache" in low:
                    continue
                if any(k in low for k in ACTIVE_BUILD_KEYWORDS):
                    active_build_cmds.append(cmd)
    except Exception:
        ps_ok = False

    lsof_ok = False
    lsof_bin = shutil.which("lsof")
    if lsof_bin:
        uid = str(os.getuid()) if hasattr(os, "getuid") else None
        # 1. All live process working directories
        try:
            res_cwd = subprocess.run(
                [lsof_bin, "-n", "-P", "-a", "-d", "cwd", "-F0n"],
                capture_output=True,
                timeout=15,
            )
            open_paths.update(_parse_lsof_nul(res_cwd.stdout))
            cwd_ok = res_cwd.returncode == 0 or (res_cwd.returncode == 1 and bool(res_cwd.stdout))
        except Exception:
            cwd_ok = False

        # 2. All open descriptors for every process owned by the current user (NUL-delimited)
        try:
            cmd = [lsof_bin, "-n", "-P", "-F0n"]
            if uid is not None:
                cmd = [lsof_bin, "-n", "-P", "-u", uid, "-F0n"]
            res_all = subprocess.run(cmd, capture_output=True, timeout=20)
            open_paths.update(_parse_lsof_nul(res_all.stdout))
            # lsof exits 1 when a short-lived PID vanishes mid-scan while still emitting valid stdout
            fd_ok = res_all.returncode == 0 or (res_all.returncode == 1 and bool(res_all.stdout))
        except Exception:
            fd_ok = False

        lsof_ok = cwd_ok and fd_ok

    if not lsof_ok and is_linux():
        proc_paths, proc_ok = _collect_linux_proc_open_paths()
        open_paths.update(proc_paths)
        lsof_ok = proc_ok

    return open_paths, active_build_cmds, (ps_ok and lsof_ok)


def unpack_live_state(
    live_state: tuple[set[str], list[str]] | tuple[set[str], list[str], bool] | None,
) -> tuple[set[str], list[str], bool]:
    """Accept either (open_paths, cmds) (tests) or (open_paths, cmds, scan_ok)."""
    if live_state is None:
        return collect_live_state()
    if len(live_state) == 2:
        return live_state[0], live_state[1], True
    return live_state[0], live_state[1], bool(live_state[2])


def path_has_open_handles(path: str) -> tuple[bool, bool]:
    """Targeted open-handle recheck immediately before deletion/unlink.
    For regular files, checks the exact file directly; for directories, scans
    user-wide open handles so open descendant files/cwds are never missed.
    Returns (is_open, check_ok). On failure, returns (True, False) fail-closed."""
    if is_windows():
        return False, True
    real = os.path.realpath(path)
    is_dir = os.path.isdir(real)
    lsof_bin = shutil.which("lsof")
    if lsof_bin:
        try:
            if not is_dir:
                res = subprocess.run(
                    [lsof_bin, "-n", "-P", "-F0n", "--", real],
                    capture_output=True,
                    timeout=10,
                )
                if res.returncode == 0 and res.stdout:
                    return True, True
                if res.returncode == 1 and not res.stdout:
                    return False, True
                # Non-empty stdout with exit 1 means at least one handle matched
                if res.stdout:
                    return True, True
                return True, False
            uid = str(os.getuid()) if hasattr(os, "getuid") else None
            cmd = (
                [lsof_bin, "-n", "-P", "-u", uid, "-F0n"]
                if uid is not None
                else [lsof_bin, "-n", "-P", "-F0n"]
            )
            res = subprocess.run(cmd, capture_output=True, timeout=20)
            ok = res.returncode == 0 or (res.returncode == 1 and bool(res.stdout))
            if not ok:
                return True, False
            open_paths = _parse_lsof_nul(res.stdout)
            prefix = real.rstrip("/") + "/"
            is_open = any(op == real or op.startswith(prefix) for op in open_paths)
            return is_open, True
        except Exception:
            return True, False
    if is_linux():
        open_paths, ok = _collect_linux_proc_open_paths()
        if not ok:
            return True, False
        prefix = real.rstrip("/") + "/"
        is_open = any(op == real or op.startswith(prefix) for op in open_paths)
        return is_open, True
    return True, False


def is_in_use(
    real_path: str,
    open_paths: Iterable[str],
    active_build_cmds: Iterable[str],
) -> tuple[bool, str]:
    """Return (True, reason) if any live process holds a handle, cwd, or build ref."""
    sep = os.sep
    prefix = real_path.rstrip("/\\") + sep
    for op in open_paths:
        if op == real_path or op.startswith(prefix):
            return True, f"open handle: {op[:120]}"

    owner_dir = None
    norm = real_path.replace("\\", "/")
    idx = norm.find("/build/")
    if idx != -1:
        owner_dir = real_path[:idx]

    for cmd in active_build_cmds:
        if real_path in cmd or (owner_dir and owner_dir in cmd):
            return True, f"active build: {cmd[:120]}"

    return False, ""


def newest_mtime_checked(path: str, stop_if_newer_than: float | None = None) -> tuple[float, bool]:
    """Walk `path` without following symlinks and return (newest_mtime, scan_complete).
    Checks nested subdirectories completely so deep writes (e.g. Chrome `Default/History`
    or Xcode `DerivedData`) are never missed, while short-circuiting immediately when any
    entry is newer than `stop_if_newer_than`."""
    newest = 0.0
    try:
        st = os.lstat(path)
        newest = max(newest, st.st_mtime)
        if stop_if_newer_than is not None and newest >= stop_if_newer_than:
            return newest, True
        if not stat.S_ISDIR(st.st_mode):
            return newest, True
        stack = [path]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            est = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if est.st_mtime > newest:
                            newest = est.st_mtime
                            if stop_if_newer_than is not None and newest >= stop_if_newer_than:
                                return newest, True
                        if stat.S_ISDIR(est.st_mode):
                            stack.append(entry.path)
            except OSError:
                return newest, False
    except OSError:
        return newest, False
    return newest, True


def newest_mtime(path: str) -> float:
    newest, _ = newest_mtime_checked(path)
    return newest


def dir_kb(path: str, timeout: int = 45) -> int:
    if not is_windows() and shutil.which("du"):
        try:
            out = subprocess.check_output(
                ["du", "-sk", path],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout,
            )
            return int(out.split()[0])
        except Exception:
            pass
    total = 0
    if os.path.isfile(path):
        try:
            return (os.lstat(path).st_size + 1023) // 1024
        except OSError:
            return 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for fn in files:
            p = os.path.join(root, fn)
            if os.path.islink(p):
                continue
            try:
                total += os.lstat(p).st_size
            except OSError:
                pass
    return (total + 1023) // 1024
