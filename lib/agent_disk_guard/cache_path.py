"""Deterministic BuildCache, shared SourcePackages, and Runs path resolver.

Works in both Single-Drive mode and Dual-Drive mode with a fail-fast mount guard
and strict component confinement.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from .safety import has_symlink_component, is_mounted_writable, is_under


class MountGuardError(RuntimeError):
    """Raised when a configured external SSD is unmounted or not writable."""


def _safe_component(raw: str, label: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
    if not clean or clean in (".", "..") or set(clean) == {"."}:
        raise ValueError(f"invalid {label} component: {raw!r}")
    return clean


def checkout_slot(checkout_dir: str) -> str:
    real = os.path.realpath(checkout_dir)
    base = os.path.basename(real)
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:8]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
    if not safe or safe in (".", "..") or set(safe) == {"."}:
        safe = "checkout"
    return f"{safe}-{digest}"


def _ensure_root(root: str, external_drive: str | None, make_dirs: bool = True) -> None:
    if external_drive and (
        os.path.normpath(root) == os.path.normpath(external_drive)
        or is_under(os.path.normpath(root), os.path.normpath(external_drive))
    ):
        if not is_mounted_writable(external_drive):
            raise MountGuardError(
                f"REFUSED: external drive {external_drive} is not mounted or writable. "
                "Connect the drive or explicitly override AGENT_BUILD_CACHE_ROOT / AGENT_RUNS_ROOT."
            )
    if os.path.islink(root):
        raise ValueError(f"refusing symlinked cache root: {root}")
    if make_dirs:
        os.makedirs(root, exist_ok=True)


def _verify_confined(root: str, dest: str) -> str:
    norm_root = os.path.normpath(os.path.abspath(root))
    norm_dest = os.path.normpath(os.path.abspath(dest))
    if not is_under(norm_dest, norm_root):
        raise ValueError(f"resolved path escapes root {norm_root}: {norm_dest}")
    if os.path.exists(norm_dest) and has_symlink_component(norm_dest, norm_root):
        raise ValueError(f"resolved path traverses symlink under {norm_root}: {norm_dest}")
    return norm_dest


def resolve_path(
    cfg: dict[str, Any],
    kind: str,
    repo: str,
    target: str = "",
    variant: str = "DerivedData",
    make_dirs: bool = True,
) -> str:
    clean_repo = _safe_component(repo, "repo")
    ext = cfg.get("external_drive")

    if kind == "derived":
        if not target:
            raise ValueError("checkout-dir is required for kind='derived'")
        root = cfg["build_cache_root"]
        _ensure_root(root, ext, make_dirs=make_dirs)
        slot = checkout_slot(target)
        clean_variant = _safe_component(variant or "DerivedData", "variant")
        path = _verify_confined(root, os.path.join(root, clean_repo, slot, clean_variant))
        if make_dirs:
            os.makedirs(path, exist_ok=True)
        return path

    if kind == "spm":
        root = cfg["build_cache_root"]
        _ensure_root(root, ext, make_dirs=make_dirs)
        path = _verify_confined(root, os.path.join(root, "SourcePackages", clean_repo))
        if make_dirs:
            os.makedirs(path, exist_ok=True)
        return path

    if kind == "runs":
        root = cfg["runs_root"]
        _ensure_root(root, ext, make_dirs=make_dirs)
        parts: list[str] = []
        if target:
            raw_parts = [p for p in re.split(r"[/\\]+", target) if p != ""]
            for seg in raw_parts:
                if seg in (".", "..") or ":" in seg:
                    raise ValueError(f"invalid runs subdir segment: {seg!r}")
                parts.append(seg)
        path = _verify_confined(root, os.path.join(root, clean_repo, *parts))
        if make_dirs:
            os.makedirs(path, exist_ok=True)
        return path

    raise ValueError(f"unknown cache-path kind: {kind!r} (expected derived, spm, or runs)")
