"""Deterministic BuildCache, shared SourcePackages, and Runs path resolver.

Works in both Single-Drive mode (~/Library/Caches/agent-disk-guard) and
Dual-Drive mode (<external-ssd>/{BuildCache,Runs}) with a fail-fast mount guard.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from .safety import is_mounted_writable, is_under


class MountGuardError(RuntimeError):
    """Raised when a configured external SSD is unmounted or not writable."""


def checkout_slot(checkout_dir: str) -> str:
    real = os.path.realpath(checkout_dir)
    base = os.path.basename(real)
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:8]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-") or "checkout"
    return f"{safe}-{digest}"


def _ensure_root(root: str, external_drive: str | None, make_dirs: bool = True) -> None:
    if external_drive and (root == external_drive or is_under(root, external_drive)):
        if not is_mounted_writable(external_drive):
            raise MountGuardError(
                f"REFUSED: external drive {external_drive} is not mounted or writable. "
                "Connect the drive or explicitly override AGENT_BUILD_CACHE_ROOT / AGENT_RUNS_ROOT."
            )
    if make_dirs:
        os.makedirs(root, exist_ok=True)


def resolve_path(
    cfg: dict[str, Any],
    kind: str,
    repo: str,
    target: str = "",
    variant: str = "DerivedData",
    make_dirs: bool = True,
) -> str:
    clean_repo = re.sub(r"[^A-Za-z0-9._-]+", "-", repo).strip("-")
    if not clean_repo:
        raise ValueError("repo name cannot be empty")
    ext = cfg.get("external_drive")

    if kind == "derived":
        if not target:
            raise ValueError("checkout-dir is required for kind='derived'")
        root = cfg["build_cache_root"]
        _ensure_root(root, ext, make_dirs=make_dirs)
        slot = checkout_slot(target)
        clean_variant = re.sub(r"[^A-Za-z0-9._-]+", "-", variant or "DerivedData").strip("-") or "DerivedData"
        path = os.path.join(root, clean_repo, slot, clean_variant)
        if make_dirs:
            os.makedirs(path, exist_ok=True)
        return path

    if kind == "spm":
        root = cfg["build_cache_root"]
        _ensure_root(root, ext, make_dirs=make_dirs)
        path = os.path.join(root, "SourcePackages", clean_repo)
        if make_dirs:
            os.makedirs(path, exist_ok=True)
        return path

    if kind == "runs":
        root = cfg["runs_root"]
        _ensure_root(root, ext, make_dirs=make_dirs)
        clean_sub = target.strip("/") if target else ""
        if ".." in clean_sub.split("/"):
            raise ValueError("runs subdir must not contain '..'")
        path = os.path.join(root, clean_repo, clean_sub) if clean_sub else os.path.join(root, clean_repo)
        if make_dirs:
            os.makedirs(path, exist_ok=True)
        return path

    raise ValueError(f"unknown cache-path kind: {kind!r} (expected derived, spm, or runs)")
