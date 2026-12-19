"""CLI entrypoint for the Week 2 Verified Delivery Harness Relay worker."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Sequence

import httpx

from harness.config import (
    DEFAULT_POLL_WAIT_S,
    DEFAULT_RELAY_URL,
    MAX_CONCURRENT_POLLS,
    ConfigError,
    ConfigSafetyError,
    HarnessConfig,
)
from harness.autonomous_worker import AutonomousOrderWorker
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
    parser.add_argument(
        "--worker",
        choices=("autonomous", "halden"),
        default="autonomous",
        help="Runtime order worker implementation (default: autonomous).",
    )
    parser.add_argument(
        "--publish-mode",
        choices=("local", "github"),
        default="local",
        help="Product repo publish target (default: local bare remote; use github for Friday bot repos).",
    )
    parser.add_argument(
        "--allow-pre-friday-github",
        action="store_true",
        help="Allow non-Friday dev GitHub publish smoke test before Fri 09:00 EAT.",
    )
    parser.add_argument(
        "--discovery-only",
        action="store_true",
        help="Run discovery, practice probe, Mold, and zero-money safe fallback without LLM builder or Examiner.",
    )
    parser.add_argument(
        "--question-bank",
        type=Path,
        default=None,
        help="Optional path to prioritized YAML question bank for discovery (e.g. path/to/questions.yaml).",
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
        discovery_only=bool(args.discovery_only),
        question_bank_path=args.question_bank,
    )
    return config, args.log_level, bool(args.enable_llm_extractor)


async def _run_worker(
    config: HarnessConfig,
    relay_key: str,
    *,
    enable_llm_extractor: bool = False,
    worker_kind: str = "autonomous",
    publish_mode: str = "local",
    allow_pre_friday_github: bool = False,
) -> None:
    store = StateStore(
        db_path=config.db_path,  # type: ignore[arg-type]
        deliveries_dir=config.deliveries_dir,  # type: ignore[arg-type]
        ledger_dir=config.ledger_dir,  # type: ignore[arg-type]
        logs_dir=config.logs_dir,  # type: ignore[arg-type]
        conversations_dir=config.conversations_dir,
    )
    front_door = FrontDoor(config, store)
    active_worker: HaldenOrderWorker | AutonomousOrderWorker | None = None
    if config.mode == "runtime":
        if worker_kind == "halden":
            halden_worker = HaldenOrderWorker(
                config,
                store,
                front_door,
                enable_llm_extractor=enable_llm_extractor,
            )
            front_door.order_runner = halden_worker
            await halden_worker.resume_pending_orders()
            active_worker = halden_worker
        else:
            auto_worker = AutonomousOrderWorker(
                config,
                store,
                front_door,
                publish_mode=publish_mode,
                allow_pre_friday_github=allow_pre_friday_github,
            )
            front_door.order_runner = auto_worker
            if publish_mode == "github":
                # Hard failure at startup: missing bot token or a personal-account token (never fall back to one).
                try:
                    await auto_worker.publisher.verify_bot_identity()
                except httpx.HTTPError as exc:
                    # Network trouble only: orders still build and deploy; publishing falls back to the local mirror.
                    logging.getLogger(__name__).warning(
                        "GitHub bot identity check unreachable at startup (%s); will retry on first publish", type(exc).__name__
                    )
            await auto_worker.resume_pending_orders()
            active_worker = auto_worker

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
        if active_worker is not None:
            await active_worker.aclose()
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = build_parser()
        raw_args = parser.parse_args(argv)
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
        "Starting trp2-w2-harness (env=%s mode=%s worker=%s publish=%s poll_wait_s=%d poll_concurrency=%d)",
        config.env,
        config.mode,
        raw_args.worker,
        raw_args.publish_mode,
        config.poll_wait_s,
        config.poll_concurrency,
    )

    try:
        asyncio.run(
            _run_worker(
                config,
                relay_key,
                enable_llm_extractor=enable_llm_extractor,
                worker_kind=raw_args.worker,
                publish_mode=raw_args.publish_mode,
                allow_pre_friday_github=bool(raw_args.allow_pre_friday_github),
            )
        )
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
