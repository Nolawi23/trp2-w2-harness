"""Unified async LLM Gateway (Gemini REST + OpenRouter OpenAI-compatible) with stage-boundary routing & ledger accounting."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from harness.redaction import redact_string
from harness.storage import StateStore, utc_now_iso

logger = logging.getLogger(__name__)

# Live-verified OpenRouter models (measured 19 Dec 10:37 EAT from GET /api/v1/models):
# - Coder/Repairs (strong-but-cheap): openrouter/openai/gpt-4.1-mini ($0.40/M in, $1.60/M out)
#   fallback -> openrouter/qwen/qwen3-coder ($0.30/M in, $1.00/M out) -> groq/openai/gpt-oss-120b -> gemini-3.1-flash-lite
# - Cross-family Examiner: openrouter/google/gemini-2.5-flash-lite ($0.10/M in, $0.40/M out)
#   fallback -> groq/openai/gpt-oss-120b -> openrouter/openai/gpt-4.1-mini -> gemini-3.1-flash-lite
# - Classifier (fast-cheap, 10s timeout): openrouter/openai/gpt-4.1-nano ($0.10/M in, $0.40/M out)
#   fallback -> openrouter/google/gemini-2.5-flash-lite
DEFAULT_RUN_BUDGET_USD: float = 1.00

MODEL_PRICING_PER_M: dict[str, tuple[float, float]] = {
    "openai/gpt-4.1-mini": (0.40, 1.60),
    "openai/gpt-4.1-nano": (0.10, 0.40),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "google/gemini-2.5-flash-lite": (0.10, 0.40),
    "google/gemini-2.5-flash": (0.30, 2.50),
    "qwen/qwen3-coder": (0.30, 1.00),
    "deepseek/deepseek-chat-v3-0324": (0.25, 1.00),
    "anthropic/claude-haiku-4.5": (1.00, 5.00),
}

DEFAULT_BUILDER_SPECS: tuple[tuple[str, str], ...] = (
    ("openrouter", "openai/gpt-4.1-mini"),
    ("openrouter", "qwen/qwen3-coder"),
    ("groq", "openai/gpt-oss-120b"),
    ("gemini", "gemini-3.1-flash-lite"),
    ("gemini", "gemini-3.5-flash-lite"),
)

DEFAULT_EXAMINER_SPECS: tuple[tuple[str, str], ...] = (
    ("openrouter", "google/gemini-2.5-flash-lite"),
    ("groq", "openai/gpt-oss-120b"),
    ("openrouter", "openai/gpt-4.1-mini"),
    ("gemini", "gemini-3.1-flash-lite"),
    ("gemini", "gemini-3.5-flash-lite"),
)

DEFAULT_PLANNER_SPECS: tuple[tuple[str, str], ...] = (
    ("openrouter", "openai/gpt-4.1-mini"),
    ("openrouter", "google/gemini-2.5-flash-lite"),
    ("groq", "openai/gpt-oss-120b"),
    ("gemini", "gemini-3.1-flash-lite"),
    ("gemini", "gemini-3.5-flash-lite"),
)

DEFAULT_CLASSIFIER_SPECS: tuple[tuple[str, str], ...] = (
    ("openrouter", "openai/gpt-4.1-nano"),
    ("openrouter", "google/gemini-2.5-flash-lite"),
    ("groq", "openai/gpt-oss-120b"),
)

_OPENROUTER_REASONING_TOKENS: tuple[str, ...] = (
    "nemotron",
    "deepseek-r1",
    "qwq",
    "/o1",
    "/o3",
    "/o4",
    "glm-5",
    "thinking",
)

DEFAULT_KEYS_PATH = pathlib.Path.home() / ".config" / "trp2" / "keys.env"


class LLMGatewayError(RuntimeError):
    """Raised when an LLM request fails after bounded retries."""

    def __init__(
        self,
        provider: str,
        model: str,
        message: str,
        status_code: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        super().__init__(f"[{provider}/{model}] {redact_string(message)}")


class BudgetExceededError(LLMGatewayError):
    """Raised when a run reaches its hard USD cost cap (B8: $1.00/run)."""


def estimate_cost_usd(provider: str, model: str, prompt_tokens: int, completion_tokens: int, reported_cost: float = 0.0) -> float:
    """Return provider-reported cost_usd if positive, else compute from published per-1M token pricing."""
    if reported_cost and reported_cost > 0.0:
        return float(reported_cost)
    if provider in ("gemini", "groq") or model.endswith(":free"):
        return 0.0
    rates = MODEL_PRICING_PER_M.get(model)
    if rates is None:
        return 0.0
    pin, pout = rates
    return (max(0, prompt_tokens) * pin + max(0, completion_tokens) * pout) / 1_000_000.0


@dataclass(slots=True)
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class LLMResponse:
    provider: str
    model: str
    text: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    raw_assistant_message: dict[str, Any] = field(default_factory=dict)


def load_keys_env(path: pathlib.Path | None = None) -> dict[str, str]:
    """Load key=value pairs from keys.env without mutating global env or logging values."""
    target = path or DEFAULT_KEYS_PATH
    result: dict[str, str] = {}
    try:
        if not target.exists():
            return result
        for raw in target.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v:
                result[k] = v
    except OSError:
        return result
    return result


def parse_json_payload(text: str) -> Any:
    """Extract JSON object or array from model output (handling markdown code fences)."""
    if not isinstance(text, str):
        raise ValueError("Expected string output for JSON parsing")
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        # Try finding outermost {...} or [...]
        for open_ch, close_ch in (("{", "}"), ("[", "]")):
            start = stripped.find(open_ch)
            end = stripped.rfind(close_ch)
            if start != -1 and end > start:
                return json.loads(stripped[start : end + 1])
        raise


def _sanitize_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Strip JSON Schema keys unsupported by Gemini functionDeclarations."""
    allowed = {"type", "description", "properties", "required", "items", "enum"}
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k not in allowed:
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: _sanitize_gemini_schema(pv) if isinstance(pv, dict) else pv for pk, pv in v.items()}
        elif k == "items" and isinstance(v, dict):
            out[k] = _sanitize_gemini_schema(v)
        elif k == "type" and isinstance(v, str):
            out[k] = v.upper()
        else:
            out[k] = v
    return out


class LLMGateway:
    """Async multi-provider LLM client enforcing stage-boundary provider isolation and ledger logging."""

    def __init__(
        self,
        *,
        store: StateStore | None = None,
        keys_path: pathlib.Path | None = None,
        environ: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 120.0,
        max_retries: int = 2,
        run_budget_usd: float = DEFAULT_RUN_BUDGET_USD,
    ) -> None:
        self.store = store
        env_merged = dict(os.environ if environ is None else environ)
        if keys_path is not None or environ is None:
            for k, v in load_keys_env(keys_path).items():
                env_merged.setdefault(k, v)
        self._env = env_merged
        self._transport = transport
        self._timeout = httpx.Timeout(connect=10.0, read=timeout_s, write=15.0, pool=10.0)
        self._call_wall_timeout_s = max(timeout_s, 125.0)
        self._max_retries = max_retries
        self.run_budget_usd = float(run_budget_usd)
        self._run_spend_usd: dict[str, float] = {}
        self._provider_locks: dict[str, asyncio.Lock] = {}
        self._last_call_ts: dict[str, float] = {}
        self._min_interval_s: dict[str, float] = {
            "gemini": 3.5,
            "groq": 3.0,
            "openrouter": 0.25,
            "openai": 0.2,
        }
        self._quota_exhausted: set[tuple[str, str]] = set()
        self._degraded_503: dict[tuple[str, str], int] = {}
        self._client: httpx.AsyncClient | None = None

    def get_run_spend_usd(self, run_id: str) -> float:
        return round(self._run_spend_usd.get(run_id, 0.0), 6)

    def _check_run_budget(self, run_id: str, provider: str, model: str) -> None:
        if self.run_budget_usd <= 0:
            return
        spent = self._run_spend_usd.get(run_id, 0.0)
        if spent >= self.run_budget_usd:
            raise BudgetExceededError(
                provider,
                model,
                f"Run {run_id} reached hard USD cap (${spent:.4f} >= ${self.run_budget_usd:.2f})",
            )

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def has_provider(self, provider: str) -> bool:
        if provider == "gemini":
            return bool(self._env.get("GEMINI_API_KEY") or self._env.get("GOOGLE_API_KEY"))
        if provider == "groq":
            return bool(self._env.get("GROQ_API_KEY"))
        if provider == "openrouter":
            return bool(self._env.get("OPENROUTER_API_KEY"))
        if provider == "openai":
            return bool(self._env.get("SIMHOURS_MODEL_OPENAI_BASE_URL") and self._env.get("SIMHOURS_MODEL_API_KEY"))
        return False

    def resolve_stage_specs(
        self,
        role: str,
        *,
        override: tuple[tuple[str, str], ...] | None = None,
    ) -> list[tuple[str, str]]:
        """Return available (provider, model) candidates for a stage role."""
        if override:
            specs = list(override)
        elif role == "builder":
            specs = list(DEFAULT_BUILDER_SPECS)
        elif role == "examiner":
            specs = list(DEFAULT_EXAMINER_SPECS)
        elif role == "classifier":
            specs = list(DEFAULT_CLASSIFIER_SPECS)
        else:
            specs = list(DEFAULT_PLANNER_SPECS)
        available = [(p, m) for p, m in specs if self.has_provider(p)]
        if not available:
            return specs
        healthy = [pair for pair in available if pair not in self._quota_exhausted]
        pool = healthy or available
        # Demote models that repeatedly returned 503 behind healthier candidates
        return sorted(pool, key=lambda pair: 1 if self._degraded_503.get(pair, 0) >= 2 else 0)

    async def _rate_limit(self, provider: str) -> None:
        lock = self._provider_locks.setdefault(provider, asyncio.Lock())
        async with lock:
            min_gap = self._min_interval_s.get(provider, 0.5)
            now = time.monotonic()
            last = self._last_call_ts.get(provider, 0.0)
            wait = min_gap - (now - last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call_ts[provider] = time.monotonic()

    async def complete_json(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        run_id: str,
        order_id: str | None = None,
        stage: str = "llm_json",
        harness: str = "builtin-coder",
        max_tokens: int = 16384,
        temperature: float = 0.0,
        specs_override: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[Any, LLMResponse]:
        """Single-turn JSON completion with 1 fresh-context JSON retry + stage-boundary fallback across providers."""
        candidates = self.resolve_stage_specs(role, override=specs_override)
        last_err: Exception | None = None
        for idx, (provider, model) in enumerate(candidates):
            if idx > 0 and self.store is not None:
                prev_p, prev_m = candidates[idx - 1]
                self.store.append_routing_log(
                    {
                        "run_id": run_id,
                        "order_id": order_id,
                        "stage": stage,
                        "reason": f"Stage-boundary fallback after failure: {redact_string(str(last_err))[:200]}",
                        "before": f"{prev_p}/{prev_m}",
                        "after": f"{provider}/{model}",
                        "measured_effect": "pending_attempt",
                    }
                )
            for json_try in range(2):
                prompt_text = (
                    user_prompt
                    if json_try == 0
                    else user_prompt + "\n\nIMPORTANT: Keep strings short, properly escape all quotes, and return ONE complete valid JSON object."
                )
                try:
                    resp = await self.chat_turn(
                        provider=provider,
                        model=model,
                        system_prompt=system_prompt,
                        messages=[{"role": "user", "content": prompt_text}],
                        tools=None,
                        json_mode=True,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        run_id=run_id,
                        order_id=order_id,
                        stage=stage,
                        harness=harness,
                    )
                    parsed = parse_json_payload(resp.text)
                    if idx > 0 and self.store is not None:
                        self.store.append_routing_log(
                            {
                                "run_id": run_id,
                                "order_id": order_id,
                                "stage": stage,
                                "reason": "Stage-boundary fallback succeeded",
                                "before": f"{candidates[idx - 1][0]}/{candidates[idx - 1][1]}",
                                "after": f"{provider}/{model}",
                                "measured_effect": f"ok duration_ms={resp.duration_ms} tokens={resp.total_tokens}",
                            }
                        )
                    return parsed, resp
                except BudgetExceededError:
                    raise
                except json.JSONDecodeError as exc:
                    last_err = exc
                    logger.warning("Stage %s %s/%s malformed JSON (try %d): %s", stage, provider, model, json_try + 1, exc)
                    continue
                except Exception as exc:
                    last_err = exc
                    logger.warning("Stage %s candidate %s/%s failed: %s", stage, provider, model, redact_string(str(exc)))
                    break
        raise LLMGatewayError(
            candidates[-1][0] if candidates else "none",
            candidates[-1][1] if candidates else "none",
            f"All stage candidates failed for {stage}: {last_err}",
        )

    async def classify_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        run_id: str,
        order_id: str | None = None,
        stage: str = "intent_classify",
        timeout_s: float = 10.0,
        max_tokens: int = 512,
    ) -> tuple[Any, LLMResponse]:
        """Fast-cheap runtime intent classification (B1: temperature=0, 10s timeout, 1 retry, strict JSON)."""
        candidates = self.resolve_stage_specs("classifier")
        last_err: Exception | None = None
        for provider, model in candidates:
            try:
                resp = await self.chat_turn(
                    provider=provider,
                    model=model,
                    system_prompt=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                    tools=None,
                    json_mode=True,
                    max_tokens=max_tokens,
                    temperature=0.0,
                    run_id=run_id,
                    order_id=order_id,
                    stage=stage,
                    harness="intent-classifier",
                    wall_timeout_s=timeout_s,
                    max_retries_override=2,  # initial attempt + 1 retry
                )
                return parse_json_payload(resp.text), resp
            except BudgetExceededError:
                raise
            except Exception as exc:
                last_err = exc
                continue
        raise LLMGatewayError(
            candidates[-1][0] if candidates else "none",
            candidates[-1][1] if candidates else "none",
            f"All classifier candidates failed: {last_err}",
        )

    async def chat_turn(
        self,
        *,
        provider: str,
        model: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        json_mode: bool = False,
        max_tokens: int = 8192,
        temperature: float = 0.0,
        run_id: str = "local",
        order_id: str | None = None,
        stage: str = "llm_turn",
        harness: str = "builtin-coder",
        wall_timeout_s: float | None = None,
        max_retries_override: int | None = None,
    ) -> LLMResponse:
        """Execute ONE turn against a pinned provider/model (never switches provider mid-thread)."""
        self._check_run_budget(run_id, provider, model)
        started_at = utc_now_iso()
        t0 = time.monotonic()
        last_exc: Exception | None = None
        retries = self._max_retries if max_retries_override is None else max(1, int(max_retries_override))
        call_timeout = self._call_wall_timeout_s if wall_timeout_s is None else float(wall_timeout_s)

        for attempt in range(1, retries + 1):
            self._check_run_budget(run_id, provider, model)
            await self._rate_limit(provider)
            try:
                if provider == "gemini":
                    coro = self._call_gemini(
                        model=model,
                        system_prompt=system_prompt,
                        messages=messages,
                        tools=tools,
                        json_mode=json_mode,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                elif provider in ("groq", "openrouter", "openai"):
                    coro = self._call_openai_compat(
                        provider=provider,
                        model=model,
                        system_prompt=system_prompt,
                        messages=messages,
                        tools=tools,
                        json_mode=json_mode,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                else:
                    raise LLMGatewayError(provider, model, f"Unsupported provider {provider!r}")

                resp = await asyncio.wait_for(coro, timeout=call_timeout)
                self._degraded_503.pop((provider, model), None)

                resp.cost_usd = estimate_cost_usd(
                    provider, model, resp.prompt_tokens, resp.completion_tokens, resp.cost_usd
                )
                self._run_spend_usd[run_id] = self._run_spend_usd.get(run_id, 0.0) + resp.cost_usd
                resp.duration_ms = int((time.monotonic() - t0) * 1000)
                if self.store is not None:
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage=stage,
                        status="ok",
                        started_at=started_at,
                        ended_at=utc_now_iso(),
                        duration_ms=resp.duration_ms,
                        details={
                            "harness": harness,
                            "provider": provider,
                            "model": model,
                            "prompt_tokens": resp.prompt_tokens,
                            "completion_tokens": resp.completion_tokens,
                            "total_tokens": resp.total_tokens,
                            "cost_usd": round(resp.cost_usd, 6),
                            "run_spend_usd": self.get_run_spend_usd(run_id),
                            "run_budget_usd": self.run_budget_usd,
                            "tool_call_count": len(resp.tool_calls),
                            "attempt": attempt,
                        },
                    )
                return resp
            except BudgetExceededError:
                raise
            except LLMGatewayError as exc:
                last_exc = exc
                msg_low = str(exc).lower()
                # Fast-fail daily quota exhaustion or 413 payload-too-large to the next provider immediately
                if "exceeded your current quota" in msg_low:
                    self._quota_exhausted.add((provider, model))
                    break
                if exc.status_code == 413:
                    break
                if exc.status_code == 503:
                    self._degraded_503[(provider, model)] = self._degraded_503.get((provider, model), 0) + 1
                retryable = exc.status_code in (429, 500, 502, 503, 504)
                if retryable and attempt < retries:
                    delay = (
                        min(12.0, max(1.0, exc.retry_after_s))
                        if exc.retry_after_s is not None
                        else min(6.0, (1.5 ** attempt) + random.uniform(0.2, 0.6))
                    )
                    await asyncio.sleep(delay)
                    continue
                break
            except (httpx.TimeoutException, asyncio.TimeoutError) as exc:
                last_exc = LLMGatewayError(provider, model, f"Wall/read timeout after {call_timeout}s: {exc}")
                if attempt < retries and wall_timeout_s is not None:
                    continue
                # Fail over quickly to the next candidate at stage boundary rather than stalling on a slow model
                break
            except httpx.TransportError as exc:
                last_exc = LLMGatewayError(provider, model, f"Network/transport error: {exc}")
                if attempt < retries:
                    await asyncio.sleep(min(8.0, 1.5 ** attempt))
                    continue
                break

        duration_ms = int((time.monotonic() - t0) * 1000)
        if self.store is not None:
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage=stage,
                status="failed",
                started_at=started_at,
                ended_at=utc_now_iso(),
                duration_ms=duration_ms,
                details={
                    "harness": harness,
                    "provider": provider,
                    "model": model,
                    "attempts": self._max_retries,
                },
                error=redact_string(str(last_exc)),
            )
        assert last_exc is not None
        raise last_exc

    async def _call_gemini(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        json_mode: bool,
        max_tokens: int,
        temperature: float,
    ) -> LLMResponse:
        api_key = (self._env.get("GEMINI_API_KEY") or self._env.get("GOOGLE_API_KEY") or "").strip()
        if not api_key:
            raise LLMGatewayError("gemini", model, "Missing GEMINI_API_KEY")

        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            if role == "user":
                contents.append({"role": "user", "parts": [{"text": str(msg.get("content") or "")}]})
            elif role == "assistant":
                # Preserve exact raw Gemini parts (including thoughtSignature if present!)
                raw_parts = msg.get("_gemini_parts")
                if isinstance(raw_parts, list) and raw_parts:
                    contents.append({"role": "model", "parts": raw_parts})
                else:
                    parts: list[dict[str, Any]] = []
                    if msg.get("content"):
                        parts.append({"text": str(msg["content"])})
                    for tc in msg.get("tool_calls", []):
                        parts.append({"functionCall": {"name": tc["name"], "args": tc.get("arguments", {})}})
                    contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            elif role == "tool":
                # Batch contiguous tool responses under one user turn
                fr_part = {
                    "functionResponse": {
                        "name": str(msg.get("name") or "tool"),
                        "response": msg.get("response") if isinstance(msg.get("response"), dict) else {"result": msg.get("content")},
                    }
                }
                if contents and contents[-1]["role"] == "user" and any("functionResponse" in p for p in contents[-1]["parts"]):
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({"role": "user", "parts": [fr_part]})

        out_tokens = max(max_tokens, 16384) if "gemini-3" in model else max_tokens
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": out_tokens,
        }
        if "gemini-3" in model:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 1024}
        if json_mode and not tools:
            gen_cfg["responseMimeType"] = "application/json"

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if tools:
            decls = []
            for t in tools:
                decls.append(
                    {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": _sanitize_gemini_schema(t.get("parameters", {"type": "object", "properties": {}})),
                    }
                )
            body["tools"] = [{"functionDeclarations": decls}]

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        resp = await self._get_client().post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=body,
        )
        if resp.status_code != 200:
            raise LLMGatewayError("gemini", model, f"HTTP {resp.status_code}: {resp.text[:300]}", status_code=resp.status_code)

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMGatewayError("gemini", model, f"No candidates returned: {str(data)[:250]}")
        parts = candidates[0].get("content", {}).get("parts") or []
        text_chunks: list[str] = []
        tool_calls: list[ToolCallRequest] = []
        for idx, p in enumerate(parts):
            if p.get("thought"):
                continue
            if "text" in p and isinstance(p["text"], str):
                text_chunks.append(p["text"])
            if "functionCall" in p and isinstance(p["functionCall"], dict):
                fc = p["functionCall"]
                args = fc.get("args")
                tool_calls.append(
                    ToolCallRequest(
                        id=f"gem_tc_{idx}_{fc.get('name', 'tool')}",
                        name=str(fc.get("name") or ""),
                        arguments=args if isinstance(args, dict) else {},
                    )
                )

        usage = data.get("usageMetadata") or {}
        pt = int(usage.get("promptTokenCount") or 0)
        ct = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
        tt = int(usage.get("totalTokenCount") or (pt + ct))
        return LLMResponse(
            provider="gemini",
            model=model,
            text="".join(text_chunks).strip(),
            tool_calls=tool_calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            cost_usd=0.0,
            raw_assistant_message={
                "role": "assistant",
                "content": "".join(text_chunks).strip(),
                "_gemini_parts": parts,
                "tool_calls": [{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in tool_calls],
            },
        )

    async def _call_openai_compat(
        self,
        *,
        provider: str,
        model: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        json_mode: bool,
        max_tokens: int,
        temperature: float,
    ) -> LLMResponse:
        if provider == "groq":
            base_url = "https://api.groq.com/openai/v1"
            api_key = (self._env.get("GROQ_API_KEY") or "").strip()
        elif provider == "openrouter":
            base_url = "https://openrouter.ai/api/v1"
            api_key = (self._env.get("OPENROUTER_API_KEY") or "").strip()
        else:
            base_url = (self._env.get("SIMHOURS_MODEL_OPENAI_BASE_URL") or "").rstrip("/")
            api_key = (self._env.get("SIMHOURS_MODEL_API_KEY") or "").strip()

        if not base_url or not api_key:
            raise LLMGatewayError(provider, model, f"Missing base_url or API key for {provider}")

        oa_msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            role = msg.get("role", "user")
            if role == "user":
                oa_msgs.append({"role": "user", "content": str(msg.get("content") or "")})
            elif role == "assistant":
                raw_oa = msg.get("_openai_message")
                if isinstance(raw_oa, dict):
                    oa_msgs.append(raw_oa)
                else:
                    item: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
                    if msg.get("tool_calls"):
                        item["tool_calls"] = [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc.get("arguments", {}), ensure_ascii=False),
                                },
                            }
                            for tc in msg["tool_calls"]
                        ]
                    oa_msgs.append(item)
            elif role == "tool":
                oa_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(msg.get("tool_call_id") or "call_0"),
                        "name": str(msg.get("name") or "tool"),
                        "content": json.dumps(msg.get("response"), ensure_ascii=False)
                        if isinstance(msg.get("response"), (dict, list))
                        else str(msg.get("content") or ""),
                    }
                )

        max_tok = min(max_tokens, 6000) if provider == "groq" else min(max_tokens, 16384)
        body: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tok,
            "messages": oa_msgs,
        }
        if provider == "openrouter" and any(tok in model.lower() for tok in _OPENROUTER_REASONING_TOKENS):
            # Prevent reasoning models from burning all tokens in multi-minute hidden monologues
            body["reasoning"] = {"effort": "minimal", "exclude": True}
        elif provider == "groq" and "gpt-oss" in model:
            body["reasoning_effort"] = "low"
        if json_mode and not tools:
            body["response_format"] = {"type": "json_object"}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
                for t in tools
            ]

        resp = await self._get_client().post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
        )
        if resp.status_code != 200:
            ra_hdr = resp.headers.get("retry-after") or ""
            ra_s = float(ra_hdr) if ra_hdr.replace(".", "", 1).isdigit() else None
            raise LLMGatewayError(
                provider, model, f"HTTP {resp.status_code}: {resp.text[:300]}", status_code=resp.status_code, retry_after_s=ra_s
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMGatewayError(provider, model, f"No choices returned: {str(data)[:250]}")
        msg_obj = choices[0].get("message") or {}
        text = str(msg_obj.get("content") or "").strip()
        tool_calls: list[ToolCallRequest] = []
        for idx, tc in enumerate(msg_obj.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                parsed_args = {}
            tool_calls.append(
                ToolCallRequest(
                    id=str(tc.get("id") or f"oa_tc_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=parsed_args if isinstance(parsed_args, dict) else {},
                )
            )

        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        tt = int(usage.get("total_tokens") or (pt + ct))
        cost = float(usage.get("cost") or 0.0)
        return LLMResponse(
            provider=provider,
            model=model,
            text=text,
            tool_calls=tool_calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            cost_usd=cost,
            raw_assistant_message={
                "role": "assistant",
                "content": text,
                "_openai_message": msg_obj,
                "tool_calls": [{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in tool_calls],
            },
        )
