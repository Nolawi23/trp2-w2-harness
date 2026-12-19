"""Canonical SHA-256 manifest for pristine product_sdk files (C1 Q1.5 tamper check)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

SDK_TEMPLATE_DIR = Path(__file__).resolve().parent / "product_sdk"

SDK_FILES: tuple[str, ...] = (
    "__init__.py",
    "classifier.py",
    "policy_helpers.py",
    "prompt_guard.py",
    "runtime_engine.py",
    "server.py",
    "state_client.py",
    "world_rpc.py",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def expected_sdk_hashes() -> dict[str, str]:
    """Return canonical filename -> SHA-256 hex digest for every pristine SDK template."""
    return {name: sha256_file(SDK_TEMPLATE_DIR / name) for name in SDK_FILES}


def copy_sdk_to_product(product_root: Path) -> dict[str, str]:
    """Copy pristine SDK files into `product_root/app/` and return their SHA-256 digests."""
    app_dir = product_root / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for name in SDK_FILES:
        src = SDK_TEMPLATE_DIR / name
        dst = app_dir / name
        shutil.copyfile(src, dst)
        hashes[name] = sha256_file(dst)
    return hashes


def verify_sdk_integrity(product_root: Path) -> tuple[bool, list[str]]:
    """Verify every SDK file inside `product_root/app/` matches the harness template byte-for-byte."""
    expected = expected_sdk_hashes()
    mismatches: list[str] = []
    app_dir = product_root / "app"
    for name, want_hash in expected.items():
        dst = app_dir / name
        if not dst.exists():
            mismatches.append(f"missing SDK file: app/{name}")
            continue
        got_hash = sha256_file(dst)
        if got_hash != want_hash:
            mismatches.append(f"tampered SDK file: app/{name} (expected {want_hash[:12]}, got {got_hash[:12]})")
    return len(mismatches) == 0, mismatches
