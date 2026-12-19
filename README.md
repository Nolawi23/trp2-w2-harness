# trp2-w2-harness — Verified Autonomous Delivery Harness

A `factory@1.0.0` harness that accepts client build and change orders over the Sim Hours Relay, interviews client personas via the World MCP to synthesize a versioned typed **Mold**, scaffolds and builds an isolated product application, gates every release with an independent **Examiner** (`k=3` repeats + mutation checks + SDK SHA-256 verification), deploys versions side-by-side with per-entity pinning, and serves live `deliver` traffic and durable webhooks.

## Lifecycle Stages

1. **Order intake (`front_door.py::FrontDoor.submit_order`)**: Accepts `new_product` or `change` orders idempotently on `(run_id, order_id)` within `<= 10 s` and dispatches background work.
2. **World discovery & Mold synthesis (`discovery_mold.py`)**: Inspects `tools/list`, `view`, `policy_list`/`policy_read`, and interviews personas (`ask_person`) within the 60-question budget; records verbatim Q&A in `conversations/<run_id>.jsonl` and synthesizes a typed, validated Mold (`mold/v<ver>.json`, `mold/v<ver>.md`) with explicit defaults (`reason`, `risk_if_wrong`).
3. **Practice probe (`practice_probe.py`)**: Runs strictly read-only probes on the practice copy to inspect real wire shapes before `practice_reset`.
4. **Scaffold & build (`builder_sandbox.py`, `git_publisher.py`)**: `deterministic-scaffolder` copies pristine generic SDK files (`src/harness/product_sdk/`) into `products/<product_id>/app/`; `builtin-coder` generates only `app/rules.py` (reading all values from the Mold) inside `BuilderToolSandbox`, committing under bot identity (`trp2-delivery-bot`) with tracked issue references.
5. **Examiner gate (`examiner_gate.py`)**: Generates independent holdout scenarios in `holdouts/<product_id>/v<version>/` (inaccessible to the builder), verifies SDK SHA-256 hashes (`sdk_manifest.py`), runs money/approval checks `k=3` times, runs up to 5 targeted mutants (`MUT-01..MUT-05`), and falls back cleanly to a zero-money human-escalation release (`safe_fallback.py`) if the gate fails after bounded repair rounds.
6. **Side-by-side deploy & live traffic (`process_manager.py`, `relay.py`)**: Boots each version as an isolated `python -I` subprocess (`sandbox_launcher.py`), verifies `/healthz`, switches `products.active_version` atomically while keeping `v1` alive for pinned entities and in-flight webhooks, and enforces a 50 s delivery guard from `sent_wall_ms` with background completion (`deferred_finish`).

## Quick Start

### 1. Install
```bash
python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

### 2. Environment Variables (names only — load from an untracked file outside the repo)
- **Relay keys:** `SIMHOURS_RELAY_KEY_DEV` (for `--env dev`), `SIMHOURS_RELAY_KEY_GRADED` (for `--env graded`)
- **Model provider keys:** `OPENROUTER_API_KEY` (primary), `GROQ_API_KEY` (fallback), `GEMINI_API_KEY` (fallback)
- **GitHub bot publish (optional, `--publish-mode github`):** `HARNESS_BOT_GH_TOKEN`, `HARNESS_BOT_LOGIN`, `HARNESS_BOT_EMAIL` (never personal account credentials; `git_publisher.py` refuses personal login `nolawi23`)

### 3. Run the Worker
```bash
# Development endpoint (contract checks / dry runs)
.venv/bin/python -m harness.cli --env dev --mode runtime --worker autonomous --poll-concurrency 4

# Graded endpoint (with compact question bank & GitHub bot publishing)
.venv/bin/python -m harness.cli --env graded --mode runtime --worker autonomous --poll-concurrency 4 \
  --question-bank src/harness/larkspur_questions_run4.yaml --publish-mode github
```

### 4. Tests & Report Generation
```bash
# Full automated test suite (124 passed on partb)
.venv/bin/python -m pytest -q

# Regenerate RELEASES.md and RESULTS.md directly from ledger/, deliveries/, conversations/, evidence/
.venv/bin/python scripts/build_reports.py
```

## Registered Harnesses & Models

Defined in `src/harness/config.py` and `src/harness/llm_gateway.py` (and mirrored in `evidence/examiner-config.json`):

- **Registered harnesses (`REGISTERED_HARNESSES`):**
  1. `deterministic-scaffolder` (`$0`, zero LLM calls — writes Mold, pristine SDK, and smoke tests)
  2. `builtin-coder` (sandboxed LLM code generator/repair loop writing `app/rules.py`)
- **Stage-routed models (`DEFAULT_*_SPECS`):**
  - **Builder / Repairs:** `openrouter/openai/gpt-4.1-mini` (`$0.40/$1.60` per 1M) → `openrouter/qwen/qwen3-coder` → `groq/openai/gpt-oss-120b` → `gemini/gemini-3.1-flash-lite`
  - **Examiner (cross-family):** `openrouter/google/gemini-2.5-flash-lite` (`$0.10/$0.40` per 1M) → `groq/openai/gpt-oss-120b` → `openrouter/openai/gpt-4.1-mini` → `gemini/gemini-3.1-flash-lite`
  - **Planner / Mold synthesis / Change diff:** `openrouter/openai/gpt-4.1-mini` → `openrouter/google/gemini-2.5-flash-lite` → `groq/openai/gpt-oss-120b`
  - **Runtime intent classifier:** `openrouter/openai/gpt-4.1-nano` (`$0.10/$0.40` per 1M, 10 s timeout, deterministic keyword fallback) → `openrouter/google/gemini-2.5-flash-lite`
- **Earlier runs in `ledger/`** (`01a28995`, `01a289fe`) also used free-tier `gemini/gemini-3.5-flash-lite`, `gemini/gemini-3.1-flash-lite`, `gemini/gemini-flash-lite-latest`, `gemini/gemini-3-flash-preview`, and `groq/openai/gpt-oss-120b` (see `RESULTS.md`).

## Where Checks Live

- **Runtime holdout directory (gitignored, outside builder sandbox):** `holdouts/<product_id>/v<version>/{scenarios.json,coverage_matrix.json,mutation_report.json}`. Builders cannot read or traverse into `holdouts/` (enforced by `BuilderToolSandbox._resolve_allowed` and `sandbox_launcher.py`, tested in `tests/test_isolation_security.py`).
- **Tracked audit archive:** `evidence/runs/<run_id>/gate/` (scenarios, coverage matrices, fallback records), `evidence/examiner-config.json`, and `evidence/rehearsals/halden-v2-mutation_report.json`.

## Repository Map

| Path | Purpose |
|---|---|
| `src/harness/` | Harness core: `cli.py`, `front_door.py`, `relay.py`, `autonomous_worker.py`, `discovery_mold.py`, `builder_sandbox.py`, `examiner_gate.py`, `process_manager.py`, `git_publisher.py`, `llm_gateway.py`, `storage.py`, `sandbox_launcher.py`, `sdk_manifest.py`, `safe_fallback.py`, `practice_probe.py`, `backoff.py` |
| `src/harness/product_sdk/` | Pristine generic SDK copied into every product (`server.py`, `runtime_engine.py`, `world_rpc.py`, `state_client.py`, `policy_helpers.py`, `classifier.py`, `prompt_guard.py`) |
| `scripts/build_reports.py` | Deterministically generates `RELEASES.md` and `RESULTS.md` from tracked repo files |
| `scripts/run_partb_rehearsal.py` | Offline end-to-end rehearsal harness against a local mock world |
| `tests/` | Unit, security/isolation, Examiner/mutation, publisher, outage-resume, and contract tests |
| `conversations/` | Verbatim discovery transcripts per run (`<run_id>.jsonl`) |
| `deliveries/` | Per-run runtime delivery logs (`<run_id>.jsonl`) |
| `ledger/` | Append-only stage, LLM-call, builder-access, and routing-change ledgers (`*.jsonl`) |
| `evidence/` | Exported per-run Molds, holdout gate suites, fallback notices, bare product repo git logs/tags/issues, Examiner config, and rehearsal mutation/summary records |
| `DESIGN.md` | Architecture, isolation, gate, deployment, change-over, and ledger design |
| `RELEASES.md` | Release table, commit SHAs, issues, verdicts, and Friday-cutoff audit |
| `RESULTS.md` | Per-run outcomes, latencies, token/cost breakdown, and routing decisions |
| `CLAIMS.md` | File-backed claims, client trust guarantees, and explicit gap disclosures |

## Reused-Code Credits & Authorship

- **Third-party libraries (`pyproject.toml`):** `httpx`, `pyyaml`, `pytest`, `pytest-asyncio`, and Python 3.11 standard library (`asyncio`, `sqlite3`, `zoneinfo`, `http.server`). No external agent framework or copied reference harness was used.
- **Authorship: see `CLAIMS.md`.** Git history (`git shortlog -sn --all` at `8eb2063`) shows `42` commits under `Nolawi23`; most source code, tests, scripts, and documentation were drafted by AI coding agents (Gemini/G2 in Antigravity and Claude Code) under Nolawi's direction, architecture decisions, review, and live run execution.
