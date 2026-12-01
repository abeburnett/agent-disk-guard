"""Configuration discovery and Single-Drive vs Dual-Drive profile management."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .platform_os import (
    default_config_path,
    default_local_cache_base,
    detect_external_drives,
    os_name,
)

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
    return default_config_path()


def discover_workspace_roots(home: Path | None = None) -> list[str]:
    base = home or Path.home()
    roots: list[str] = []
    seen: set[str] = set()
    for rel in DEFAULT_WORKSPACE_CANDIDATES:
        candidate = base / rel
        if candidate.is_dir():
            real = os.path.realpath(candidate)
            key = real.casefold()
            if key not in seen:
                seen.add(key)
                roots.append(real)
    return roots


def normalize_mount_root(path: str | None) -> str | None:
    """Normalize an external drive/volume path while preserving Windows drive roots like `D:\\`."""
    if not path:
        return None
    stripped = path.rstrip("/\\")
    if not stripped:
        return "/"
    # Preserve Windows drive root (`D:` -> `D:\`) so os.path.join(ext, "BuildCache") is absolute, never `D:BuildCache`
    if len(stripped) == 2 and stripped[0].isalpha() and stripped[1] == ":":
        return stripped + "\\"
    return stripped


def default_config(external_drive: str | None = None, home: Path | None = None) -> dict[str, Any]:
    base = home or Path.home()
    ext = normalize_mount_root(external_drive)
    mode = "dual-drive" if ext else "single-drive"
    local_cache_base = str(default_local_cache_base(base))
    return {
        "schema_version": 1,
        "platform": os_name(),
        "mode": mode,
        "external_drive": ext,
        "workspace_roots": discover_workspace_roots(base),
        "build_cache_root": os.path.join(ext, "BuildCache") if ext else os.path.join(local_cache_base, "BuildCache"),
        "runs_root": os.path.join(ext, "Runs") if ext else os.path.join(local_cache_base, "Runs"),
        "archive_root": os.path.join(ext, "AgentArchives") if ext else None,
        "simlock_device_root": os.path.join(ext, "Simlock", "devices", "ios") if ext else None,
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
        ext = normalize_mount_root(os.environ["AGENT_EXTERNAL_DRIVE"])
        base["external_drive"] = ext
        base["mode"] = "dual-drive"
        if not os.environ.get("AGENT_BUILD_CACHE_ROOT"):
            base["build_cache_root"] = os.path.join(ext, "BuildCache")
        if not os.environ.get("AGENT_RUNS_ROOT"):
            base["runs_root"] = os.path.join(ext, "Runs")
        base["archive_root"] = os.path.join(ext, "AgentArchives")
        base["simlock_device_root"] = os.path.join(ext, "Simlock", "devices", "ios")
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
