"""Configuration discovery and Single-Drive vs Dual-Drive profile management."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agent-disk-guard" / "config.json"

SYSTEM_VOLUME_NAMES = {
    "Macintosh HD",
    "Macintosh HD - Data",
    "Data",
    "Preboot",
    "Recovery",
    "VM",
    "Update",
    "xART",
    "iSCPreboot",
    "Hardware",
}

DEFAULT_WORKSPACE_CANDIDATES = (
    "workspace",
    "Workspace",
    "Projects",
    "projects",
    "Developer",
    "dev",
    "src",
    "code",
    ".zcode/workspace/default",
)


def config_path() -> Path:
    override = os.environ.get("AGENT_DISK_GUARD_CONFIG")
    if override:
        return Path(override).expanduser()
    return DEFAULT_CONFIG_PATH


def detect_external_drives() -> list[dict[str, Any]]:
    """Return mounted, writable non-system volumes under /Volumes."""
    volumes_dir = Path("/Volumes")
    if not volumes_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    try:
        entries = sorted(volumes_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    for entry in entries:
        if entry.name in SYSTEM_VOLUME_NAMES or entry.name.startswith("."):
            continue
        if entry.is_symlink():
            # Root volume symlink under /Volumes
            continue
        if not entry.is_dir():
            continue
        try:
            if not os.path.ismount(entry):
                continue
        except OSError:
            continue
        if not os.access(entry, os.W_OK):
            continue
        try:
            st = os.statvfs(entry)
            total_gib = (st.f_blocks * st.f_frsize) / (1024 ** 3)
            free_gib = (st.f_bavail * st.f_frsize) / (1024 ** 3)
        except OSError:
            continue
        # Ignore tiny disk images (< 16 GiB) such as app installers
        if total_gib < 16.0:
            continue
        fs_type = _volume_fs_type(entry)
        found.append(
            {
                "path": str(entry),
                "name": entry.name,
                "total_gib": round(total_gib, 1),
                "free_gib": round(free_gib, 1),
                "filesystem": fs_type,
            }
        )
    return found


def _volume_fs_type(path: Path) -> str:
    try:
        out = subprocess.check_output(
            ["diskutil", "info", str(path)],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        for line in out.splitlines():
            if "File System Personality:" in line or "Type (Bundle):" in line:
                return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return "unknown"


def discover_workspace_roots(home: Path | None = None) -> list[str]:
    base = home or Path.home()
    roots: list[str] = []
    seen: set[str] = set()
    for rel in DEFAULT_WORKSPACE_CANDIDATES:
        candidate = base / rel
        if candidate.is_dir():
            real = os.path.realpath(candidate)
            if real not in seen:
                seen.add(real)
                roots.append(real)
    return roots


def default_config(external_drive: str | None = None, home: Path | None = None) -> dict[str, Any]:
    base = home or Path.home()
    ext = external_drive.rstrip("/") if external_drive else None
    mode = "dual-drive" if ext else "single-drive"
    local_cache_base = str(base / "Library" / "Caches" / "agent-disk-guard")
    return {
        "schema_version": 1,
        "mode": mode,
        "external_drive": ext,
        "workspace_roots": discover_workspace_roots(base),
        "build_cache_root": f"{ext}/BuildCache" if ext else f"{local_cache_base}/BuildCache",
        "runs_root": f"{ext}/Runs" if ext else f"{local_cache_base}/Runs",
        "archive_root": f"{ext}/AgentArchives" if ext else None,
        "simlock_device_root": f"{ext}/Simlock/devices/ios" if ext else None,
        "thresholds": {
            "warn_free_gib": 40,
            "block_free_gib": 20,
            "external_warn_free_gib": 50,
        },
        "reclaim": {
            "interactive_min_age_mins": 15,
            "janitor_min_age_hours": 48,
            "keep_newest_global_derived_data": 5,
            "chrome_clone_min_age_hours": 24,
            "chrome_headless_min_age_mins": 60,
            "claude_tmp_session_min_age_hours": 72,
        },
        "captures": {
            "keep_last": 3,
            "max_age_days": 14,
            "max_gb": 10.0,
            "prune_passed_xcresults": True,
        },
        "archives": {
            "min_age_days": 30,
            "single_drive_compress_jsonl": False,
        },
        "simlock": {
            "idle_shutdown_ms": 600000,
            "idle_delete_ms": 172800000,
            "warm_pool_ios": 2,
        },
    }


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg_file = path or config_path()
    base = default_config()
    if cfg_file.is_file():
        try:
            user_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                base = _deep_merge(base, user_cfg)
        except (OSError, json.JSONDecodeError):
            pass
    # Environment overrides for CI, testing, and temporary overrides
    if os.environ.get("AGENT_EXTERNAL_DRIVE"):
        ext = os.environ["AGENT_EXTERNAL_DRIVE"].rstrip("/")
        base["external_drive"] = ext
        base["mode"] = "dual-drive"
        if not os.environ.get("AGENT_BUILD_CACHE_ROOT"):
            base["build_cache_root"] = f"{ext}/BuildCache"
        if not os.environ.get("AGENT_RUNS_ROOT"):
            base["runs_root"] = f"{ext}/Runs"
        base["archive_root"] = f"{ext}/AgentArchives"
        base["simlock_device_root"] = f"{ext}/Simlock/devices/ios"
    if os.environ.get("AGENT_BUILD_CACHE_ROOT"):
        base["build_cache_root"] = os.environ["AGENT_BUILD_CACHE_ROOT"]
    if os.environ.get("AGENT_RUNS_ROOT"):
        base["runs_root"] = os.environ["AGENT_RUNS_ROOT"]
    return base


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    cfg_file = path or config_path()
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return cfg_file


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged
