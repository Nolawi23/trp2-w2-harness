"""A v1 safe-fallback handler must not leak into the v2 scaffold (root cause of v2 gate 1/15-1/16 in Runs 5-6)."""
from __future__ import annotations

from pathlib import Path

from harness.builder_sandbox import DeterministicScaffolder
from harness.config import HarnessConfig
from harness.storage import StateStore


def _mold(version: str) -> dict:
    return {
        "product_id": "demo", "version": version, "client_name": "Demo",
        "virtual_now": "2026-12-18T12:00:00Z",
        "approval": {"channel": "approvals", "threshold_cents": 10000},
        "event_kinds": {"deliver": ["ticket.created"]},
        "world_tools": {"app_tool_names": ["payments_get_order"], "app_tools": []},
        "practice_samples": {"samples": {}},
    }


def test_v2_scaffold_restores_pristine_handler_after_v1_fallback(tmp_path: Path) -> None:
    cfg = HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path)
    store = StateStore(db_path=cfg.db_path, deliveries_dir=cfg.deliveries_dir,  # type: ignore[arg-type]
                       ledger_dir=cfg.ledger_dir, logs_dir=cfg.logs_dir)  # type: ignore[arg-type]
    try:
        sc = DeterministicScaffolder(store=store)
        root = tmp_path / "products" / "demo"
        sc.scaffold(product_root=root, mold=_mold("1.0.0"), mold_md="# v1\n", run_id="r1", order_id="o1")
        handler = root / "app" / "handler.py"
        assert "Pristine scaffold handler" in handler.read_text()
        handler.write_text('"""Deterministic Safe Fallback Handler (simulated v1 fallback)."""\n')
        sc.scaffold(product_root=root, mold=_mold("2.0.0"), mold_md="# v2\n", run_id="r1", order_id="o2", issue_number=2)
        assert "Pristine scaffold handler" in handler.read_text()
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
