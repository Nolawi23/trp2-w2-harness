"""Configuration and safety guards for the Week 2 Verified Delivery Harness."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Mapping

CONTRACT_VERSION = "1"
HARNESS_NAME = "trp2-w2-harness"
HARNESS_VERSION = "0.1.0"
REGISTERED_HARNESSES: tuple[str, ...] = ("deterministic-scaffolder", "builtin-coder")
DEFAULT_MODELS: tuple[str, ...] = (
    "openai/gpt-4.1-mini",
    "openai/gpt-4.1-nano",
    "google/gemini-2.5-flash-lite",
    "qwen/qwen3-coder",
    "openai/gpt-oss-120b",
    "gemini-3.1-flash-lite",
)
DEFAULT_RELAY_URL = "https://simhours.10academy.org/api/mcp/relay"

MAX_CONCURRENT_POLLS = 4
MIN_POLL_WAIT_S = 0
MAX_POLL_WAIT_S = 25
DEFAULT_POLL_WAIT_S = 20

MAX_REPLY_BYTES = 65_536  # 64 KiB
MAX_SUMMARY_CHARS = 2_000

VALID_ORDER_STATES: frozenset[str] = frozenset(
    {
        "queued",
        "discovering",
        "building",
        "testing",
        "deploying",
        "live",
        "failed",
    }
)

VALID_DELIVER_STATUSES: frozenset[str] = frozenset(
    {
        "handled",
        "deferred",
        "rejected",
    }
)

VALID_ORDER_KINDS: frozenset[str] = frozenset({"new_product", "change"})

ENV_KEY_MAP: dict[str, str] = {
    "dev": "SIMHOURS_RELAY_KEY_DEV",
    "graded": "SIMHOURS_RELAY_KEY_GRADED",
}


class ConfigError(ValueError):
    """Raised when harness configuration is invalid."""


class ConfigSafetyError(ConfigError):
    """Raised when a dangerous environment/mode combination is requested."""


@dataclass(slots=True)
class HarnessConfig:
    """Runtime configuration shared by Relay and future HTTP transports."""

    env: Literal["dev", "graded"] = "dev"
    mode: Literal["contract_check", "runtime"] = "runtime"
    relay_url: str = DEFAULT_RELAY_URL
    data_dir: Path = field(default_factory=lambda: Path.cwd())
    db_path: Path | None = None
    deliveries_dir: Path | None = None
    ledger_dir: Path | None = None
    conversations_dir: Path | None = None
    logs_dir: Path | None = None
    poll_wait_s: int = DEFAULT_POLL_WAIT_S
    poll_concurrency: int = 1
    hold_before_complete: bool = False
    discovery_only: bool = False
    question_bank_path: Path | None = None
    name: str = HARNESS_NAME
    version: str = HARNESS_VERSION
    repo_url: str | None = None
    harnesses: list[str] = field(default_factory=lambda: list(REGISTERED_HARNESSES))
    models: list[str] = field(default_factory=lambda: list(DEFAULT_MODELS))

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        if self.db_path is None:
            self.db_path = self.data_dir / "state" / "state.db"
        else:
            self.db_path = Path(self.db_path)
        if self.deliveries_dir is None:
            self.deliveries_dir = self.data_dir / "deliveries"
        else:
            self.deliveries_dir = Path(self.deliveries_dir)
        if self.ledger_dir is None:
            self.ledger_dir = self.data_dir / "ledger"
        else:
            self.ledger_dir = Path(self.ledger_dir)
        if self.conversations_dir is None:
            self.conversations_dir = self.data_dir / "conversations"
        else:
            self.conversations_dir = Path(self.conversations_dir)
        if self.logs_dir is None:
            self.logs_dir = self.data_dir / "logs"
        else:
            self.logs_dir = Path(self.logs_dir)
        if self.question_bank_path is not None:
            self.question_bank_path = Path(self.question_bank_path)
        self.validate()

    def validate(self) -> None:
        if self.env not in ("dev", "graded"):
            raise ConfigError(f"Unsupported env {self.env!r}; expected 'dev' or 'graded'.")
        if self.mode not in ("contract_check", "runtime"):
            raise ConfigError(
                f"Unsupported mode {self.mode!r}; expected 'contract_check' or 'runtime'."
            )
        if self.env == "graded" and self.mode == "contract_check":
            raise ConfigSafetyError(
                "Refusing to run --mode contract_check against --env graded. "
                "Use --env dev for contract checks."
            )
        if not (MIN_POLL_WAIT_S <= self.poll_wait_s <= MAX_POLL_WAIT_S):
            raise ConfigError(
                f"poll_wait_s must be between {MIN_POLL_WAIT_S} and {MAX_POLL_WAIT_S}, "
                f"got {self.poll_wait_s}."
            )
        if not (1 <= self.poll_concurrency <= MAX_CONCURRENT_POLLS):
            raise ConfigError(
                f"poll_concurrency must be between 1 and {MAX_CONCURRENT_POLLS}, "
                f"got {self.poll_concurrency}."
            )

    @property
    def relay_key_env_var(self) -> str:
        return ENV_KEY_MAP[self.env]

    def resolve_relay_key(self, environ: Mapping[str, str] | None = None) -> str:
        """Load the relay bearer key from the configured environment variable without logging it."""
        self.validate()
        source = os.environ if environ is None else environ
        var_name = self.relay_key_env_var
        key = source.get(var_name, "").strip()
        if not key:
            raise ConfigError(
                f"Missing required relay key environment variable {var_name}. "
                "Load ~/.config/trp2/keys.env first."
            )
        return key
