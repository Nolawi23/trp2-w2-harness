"""CLI entrypoint for the Week 2 Verified Delivery Harness Relay worker."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Sequence

from harness.config import (
    DEFAULT_POLL_WAIT_S,
    DEFAULT_RELAY_URL,
    MAX_CONCURRENT_POLLS,
    ConfigError,
    ConfigSafetyError,
    HarnessConfig,
)
from harness.front_door import FrontDoor
from harness.halden_app import HaldenOrderWorker
from harness.relay import RelayWorker
from harness.storage import StateStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trp2-harness",
        description="Week 2 Verified Delivery Harness — Relay Worker (factory@1.0.0)",
    )
    parser.add_argument(
        "--env",
        choices=("dev", "graded"),
        default="dev",
        help="Target Sim Hours endpoint environment (reads SIMHOURS_RELAY_KEY_DEV or _GRADED).",
    )
    parser.add_argument(
        "--mode",
        choices=("contract_check", "runtime"),
        default="runtime",
        help="Worker mode. 'contract_check' is strictly refused with --env graded.",
    )
    parser.add_argument(
        "--relay-url",
        default=DEFAULT_RELAY_URL,
        help=f"Relay MCP Streamable HTTP URL (default: {DEFAULT_RELAY_URL}).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path.cwd(),
        help="Base directory for state/, deliveries/, ledger/, and logs/ (default: cwd).",
    )
    parser.add_argument(
        "--poll-wait-s",
        type=int,
        default=DEFAULT_POLL_WAIT_S,
        help=f"endpoint_inbox_next wait_s value (0-25, default: {DEFAULT_POLL_WAIT_S}).",
    )
    parser.add_argument(
        "--poll-concurrency",
        type=int,
        default=1,
        help=f"Number of concurrent Relay poll loops (1-{MAX_CONCURRENT_POLLS}, default: 1).",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="Logging verbosity (default: INFO).",
    )
    parser.add_argument(
        "--enable-llm-extractor",
        action="store_true",
        help="Enable optional LLM JSON-only text extraction alongside deterministic safety rules.",
    )
    parser.add_argument(
        "--hold-before-complete",
        action="store_true",
        help="Pause after discovery & mold table and wait for state/go-<order_id>.flag before mark_build_complete.",
    )
    return parser


def parse_config(argv: Sequence[str] | None = None) -> tuple[HarnessConfig, str, bool]:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = HarnessConfig(
        env=args.env,
        mode=args.mode,
        relay_url=args.relay_url,
        data_dir=args.data_dir,
        poll_wait_s=args.poll_wait_s,
        poll_concurrency=args.poll_concurrency,
        hold_before_complete=bool(args.hold_before_complete),
    )
    return config, args.log_level, bool(args.enable_llm_extractor)


async def _run_worker(
    config: HarnessConfig, relay_key: str, *, enable_llm_extractor: bool = False
) -> None:
    store = StateStore(
        db_path=config.db_path,  # type: ignore[arg-type]
        deliveries_dir=config.deliveries_dir,  # type: ignore[arg-type]
        ledger_dir=config.ledger_dir,  # type: ignore[arg-type]
        logs_dir=config.logs_dir,  # type: ignore[arg-type]
        conversations_dir=config.conversations_dir,
    )
    front_door = FrontDoor(config, store)
    halden_worker: HaldenOrderWorker | None = None
    if config.mode == "runtime":
        halden_worker = HaldenOrderWorker(
            config,
            store,
            front_door,
            enable_llm_extractor=enable_llm_extractor,
        )
        front_door.order_runner = halden_worker
        await halden_worker.resume_pending_orders()

    worker = RelayWorker(config, store, front_door, relay_key=relay_key)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass

    try:
        await worker.run_forever()
    finally:
        if halden_worker is not None:
            await halden_worker.aclose()
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config, log_level, enable_llm_extractor = parse_config(argv)
        relay_key = config.resolve_relay_key()
    except ConfigSafetyError as exc:
        print(f"SAFETY REFUSAL: {exc}", file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # Prevent httpx from logging raw Authorization headers at DEBUG/INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    logging.getLogger(__name__).info(
        "Starting trp2-w2-harness (env=%s mode=%s poll_wait_s=%d poll_concurrency=%d llm_extractor=%s)",
        config.env,
        config.mode,
        config.poll_wait_s,
        config.poll_concurrency,
        enable_llm_extractor,
    )

    try:
        asyncio.run(_run_worker(config, relay_key, enable_llm_extractor=enable_llm_extractor))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
