"""Cross-platform OS abstraction (macOS tested; Linux & Windows implemented, untested)."""
from __future__ import annotations

import glob
import os
import plistlib
import shutil
import string
import subprocess
import sys
from pathlib import Path
from typing import Any


def os_name() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_windows() -> bool:
    return sys.platform == "win32"


def internal_volume_mount() -> str:
    if is_macos():
        return "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"
    if is_windows():
        return os.environ.get("SystemDrive", "C:").rstrip("\\/") + "\\"
    return "/"


def volume_stats(mount: str) -> dict[str, float]:
    """Return volume capacity & free GiB across macOS, Linux, and Windows."""
    if hasattr(os, "statvfs"):
        st = os.statvfs(mount)
        total = (st.f_blocks * st.f_frsize) / (1024 ** 3)
        free = (st.f_bavail * st.f_frsize) / (1024 ** 3)
    else:
        usage = shutil.disk_usage(mount)
        total = usage.total / (1024 ** 3)
        free = usage.free / (1024 ** 3)
    used_pct = ((total - free) / total * 100.0) if total > 0 else 0.0
    return {"total_gib": total, "free_gib": free, "used_pct": used_pct}


def default_config_path(home: Path | None = None) -> Path:
    base = home or Path.home()
    if is_windows():
        appdata = os.environ.get("APPDATA")
        root = Path(appdata) if appdata else base / "AppData" / "Roaming"
        return root / "agent-disk-guard" / "config.json"
    if is_linux():
        xdg = os.environ.get("XDG_CONFIG_HOME")
        root = Path(xdg) if xdg else base / ".config"
        return root / "agent-disk-guard" / "config.json"
    return base / ".config" / "agent-disk-guard" / "config.json"


def default_local_cache_base(home: Path | None = None) -> Path:
    base = home or Path.home()
    if is_macos():
        return base / "Library" / "Caches" / "agent-disk-guard"
    if is_windows():
        local_app = os.environ.get("LOCALAPPDATA")
        root = Path(local_app) if local_app else base / "AppData" / "Local"
        return root / "agent-disk-guard"
    xdg = os.environ.get("XDG_CACHE_HOME")
    root = Path(xdg) if xdg else base / ".cache"
    return root / "agent-disk-guard"


def chrome_headless_roots(home: str) -> list[str]:
    if is_macos():
        return [os.path.realpath(os.path.join(home, "Library", "Application Support", "Google", "Chrome-headless"))]
    if is_windows():
        local_app = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return [os.path.join(local_app, "Google", "Chrome-headless")]
    return [
        os.path.join(home, ".config", "google-chrome-headless"),
        os.path.join(home, ".cache", "google-chrome-headless"),
    ]


def playwright_cache_roots(home: str) -> list[str]:
    if is_macos():
        return [
            os.path.join(home, "Library", "Caches", "ms-playwright"),
            os.path.join(home, "Library", "Caches", "ms-playwright-mcp"),
        ]
    if is_windows():
        local_app = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return [
            os.path.join(local_app, "ms-playwright"),
            os.path.join(local_app, "ms-playwright-mcp"),
        ]
    xdg = os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")
    return [
        os.path.join(xdg, "ms-playwright"),
        os.path.join(xdg, "ms-playwright-mcp"),
    ]


def agent_tmp_roots() -> list[str]:
    if is_macos():
        return [f"/private/tmp/claude-{os.getuid()}"]
    if is_windows():
        temp = os.environ.get("TEMP") or os.environ.get("TMP") or ""
        return sorted(glob.glob(os.path.join(temp, "claude-*"))) if temp else []
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return [f"/tmp/claude-{uid}"]


def detect_external_drives() -> list[dict[str, Any]]:
    """Detect mounted writable secondary/external volumes across macOS, Linux, and Windows."""
    if is_macos():
        return _detect_macos_volumes()
    if is_windows():
        return _detect_windows_drives()
    return _detect_linux_mounts()


MACOS_SYSTEM_VOLUMES = {
    "Macintosh HD", "Macintosh HD - Data", "Data", "Preboot", "Recovery",
    "VM", "Update", "xART", "iSCPreboot", "Hardware",
}


def _detect_macos_volumes() -> list[dict[str, Any]]:
    volumes_dir = Path("/Volumes")
    if not volumes_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    try:
        entries = sorted(volumes_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for entry in entries:
        if entry.name in MACOS_SYSTEM_VOLUMES or entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if not os.path.ismount(entry) or not os.access(entry, os.W_OK):
                continue
            stats = volume_stats(str(entry))
        except OSError:
            continue
        if stats["total_gib"] < 16.0:
            continue
        found.append({
            "path": str(entry),
            "name": entry.name,
            "total_gib": round(stats["total_gib"], 1),
            "free_gib": round(stats["free_gib"], 1),
            "filesystem": _macos_fs_type(entry),
        })
    return found


def _macos_fs_type(path: Path) -> str:
    try:
        out = subprocess.check_output(["diskutil", "info", str(path)], stderr=subprocess.DEVNULL, text=True, timeout=5)
        for line in out.splitlines():
            if "File System Personality:" in line or "Type (Bundle):" in line:
                return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return "unknown"


def _detect_linux_mounts() -> list[dict[str, Any]]:
    user = os.environ.get("USER") or ""
    roots = [Path("/mnt")]
    if user:
        roots.extend([Path("/media") / user, Path("/run/media") / user])
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for parent in roots:
        if not parent.is_dir():
            continue
        try:
            entries = sorted(parent.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or entry.is_symlink():
                continue
            real = os.path.realpath(entry)
            if real in seen:
                continue
            try:
                if not os.path.ismount(entry) or not os.access(entry, os.W_OK):
                    continue
                stats = volume_stats(str(entry))
            except OSError:
                continue
            if stats["total_gib"] < 16.0:
                continue
            seen.add(real)
            fs_type = _linux_fs_type(str(entry))
            found.append({
                "path": str(entry),
                "name": entry.name,
                "total_gib": round(stats["total_gib"], 1),
                "free_gib": round(stats["free_gib"], 1),
                "filesystem": fs_type,
            })
    return found


def _linux_fs_type(mount: str) -> str:
    try:
        out = subprocess.check_output(["df", "-T", mount], stderr=subprocess.DEVNULL, text=True, timeout=5)
        lines = out.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 2:
                return parts[1]
    except Exception:
        pass
    return "unknown"


def _detect_windows_drives() -> list[dict[str, Any]]:
    sys_drive = os.environ.get("SystemDrive", "C:").upper().rstrip("\\/")
    found: list[dict[str, Any]] = []
    for letter in string.ascii_uppercase:
        drive = f"{letter}:"
        if drive == sys_drive:
            continue
        root = f"{drive}\\"
        if not os.path.isdir(root) or not os.access(root, os.W_OK):
            continue
        try:
            stats = volume_stats(root)
        except OSError:
            continue
        if stats["total_gib"] < 16.0:
            continue
        found.append({
            "path": root,
            "name": drive,
            "total_gib": round(stats["total_gib"], 1),
            "free_gib": round(stats["free_gib"], 1),
            "filesystem": "ReFS/NTFS",
        })
    return found


def is_volume_mounted_writable(path: str) -> bool:
    if is_windows():
        check = path if path.endswith("\\") else path + "\\"
        return os.path.isdir(check) and os.access(check, os.W_OK)
    return os.path.ismount(path) and os.access(path, os.W_OK)


def _systemd_quote(arg: str) -> str:
    """Quote a single ExecStart argument per systemd.service(5) rules."""
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def render_launchagent_plist(bin_path: Path, log_path: Path, label: str = "com.agent-disk-guard.janitor") -> bytes:
    """Serialize macOS LaunchAgent plist via stdlib plistlib (XML-safe for all paths)."""
    data = {
        "Label": label,
        "ProgramArguments": [str(bin_path), "janitor"],
        "StartCalendarInterval": {"Hour": 4, "Minute": 15},
        "LowPriorityIO": True,
        "Nice": 10,
        "ProcessType": "Background",
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_XML)


def render_systemd_service(python_exe: str, bin_path: Path) -> str:
    exec_start = " ".join(
        _systemd_quote(a) for a in (python_exe, str(bin_path), "janitor")
    )
    return (
        "[Unit]\nDescription=agent-disk-guard daily live-safe storage janitor\n\n"
        "[Service]\nType=oneshot\nNice=10\nIOSchedulingClass=idle\n"
        f"ExecStart={exec_start}\n"
    )


def install_daily_scheduler(bin_path: Path, label: str = "com.agent-disk-guard.janitor") -> str:
    """Install a low-priority daily 04:15 janitor schedule for macOS, Linux, or Windows.
    Raises RuntimeError if OS scheduler registration fails."""
    if is_macos():
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        logs_dir = Path.home() / "Library" / "Logs"
        agents_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)
        plist_path = agents_dir / f"{label}.plist"
        log_path = logs_dir / "agent-disk-guard-janitor.log"
        plist_path.write_bytes(render_launchagent_plist(bin_path, log_path, label=label))
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], stderr=subprocess.DEVNULL, check=False)
        res = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
        return f"macOS LaunchAgent at {plist_path}"

    if is_linux():
        systemd_dir = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "systemd" / "user"
        systemd_dir.mkdir(parents=True, exist_ok=True)
        service = systemd_dir / "agent-disk-guard-janitor.service"
        timer = systemd_dir / "agent-disk-guard-janitor.timer"
        service.write_text(render_systemd_service(sys.executable, bin_path), encoding="utf-8")
        timer.write_text(
            "[Unit]\nDescription=Run agent-disk-guard janitor daily at 04:15\n\n"
            "[Timer]\nOnCalendar=*-*-* 04:15:00\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n",
            encoding="utf-8",
        )
        if shutil.which("systemctl"):
            r1 = subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, check=False)
            r2 = subprocess.run(
                ["systemctl", "--user", "enable", "--now", "agent-disk-guard-janitor.timer"],
                capture_output=True, text=True, check=False,
            )
            if r1.returncode != 0 or r2.returncode != 0:
                err = (r2.stderr or r1.stderr or r2.stdout or r1.stdout).strip()
                raise RuntimeError(f"systemctl enable failed: {err}")
        return f"Linux systemd user timer at {timer}"

    if is_windows():
        cmd = f'"{sys.executable}" "{bin_path}" janitor'
        res = subprocess.run(
            ["schtasks", "/Create", "/TN", "AgentDiskGuardJanitor", "/SC", "DAILY", "/ST", "04:15", "/TR", cmd, "/F"],
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"schtasks /Create failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
        return "Windows Task Scheduler job 'AgentDiskGuardJanitor' (daily 04:15)"

    raise RuntimeError("unsupported platform")


def scheduler_status(label: str = "com.agent-disk-guard.janitor") -> str:
    if is_macos():
        plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        return f"installed at {plist}" if plist.is_file() else "not installed (run `agent-disk-guard setup --install-janitor`)"
    if is_linux():
        timer = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "systemd" / "user" / "agent-disk-guard-janitor.timer"
        return f"installed at {timer}" if timer.is_file() else "not installed (run `agent-disk-guard setup --install-janitor`)"
    if is_windows():
        return "Windows Task Scheduler (run `schtasks /Query /TN AgentDiskGuardJanitor` to inspect)"
    return "not installed"
