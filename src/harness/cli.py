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
    return parser


def parse_config(argv: Sequence[str] | None = None) -> tuple[HarnessConfig, str]:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = HarnessConfig(
        env=args.env,
        mode=args.mode,
        relay_url=args.relay_url,
        data_dir=args.data_dir,
        poll_wait_s=args.poll_wait_s,
        poll_concurrency=args.poll_concurrency,
    )
    return config, args.log_level


async def _run_worker(config: HarnessConfig, relay_key: str) -> None:
    store = StateStore(
        db_path=config.db_path,  # type: ignore[arg-type]
        deliveries_dir=config.deliveries_dir,  # type: ignore[arg-type]
        ledger_dir=config.ledger_dir,  # type: ignore[arg-type]
        logs_dir=config.logs_dir,  # type: ignore[arg-type]
    )
    front_door = FrontDoor(config, store)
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
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config, log_level = parse_config(argv)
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
        "Starting trp2-w2-harness (env=%s mode=%s poll_wait_s=%d poll_concurrency=%d)",
        config.env,
        config.mode,
        config.poll_wait_s,
        config.poll_concurrency,
    )

    try:
        asyncio.run(_run_worker(config, relay_key))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
