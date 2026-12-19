# DESIGN — Part B: the harness builds the client app in-run

## Split: what is pre-written vs what is generated in the run

**Scaffold (generic, ships with the harness, no client values).** Copied into every product from
`src/harness/product_sdk/` and hash-checked (`sdk_manifest.py`):

- `server.py` / `runtime_engine.py`: deliver and webhook handlers; request_id replay returns the same
  reply; side-effect idempotency keys = subject + action (never request_id); per-subject locks;
  approval flow (request in the Mold's channel, reply "deferred", act once on `approval.decided`,
  dedupe on webhook id and approval id); money guard (`payments_get` first, never above remaining,
  minor units); scheduled-job hook (`schedule.*`); side-by-side versions with entity pinning.
- `world_rpc.py`: world calls with an 8 s per-call timeout, retries on 429/502/503/504 with growing,
  jittered waits that respect Retry-After (bounded inside the delivery guard), same idempotency key.
- `policy_helpers.py`: cutoff week shift in the Mold's time zone, item amount from order lines,
  allergen-conflict check, approval-rule matching (prefix rules, then `>=`/`>` thresholds), packing
  report summary. All values are read from the Mold passed in.
- `classifier.py`: intent classifier (LLM, strict JSON, temperature 0, keyword fallback); intents and
  slots come from the Mold.
- Harness side: `front_door.py` acks `submit_order` at once and builds in the background; a 50 s
  per-delivery guard replies "deferred" and the delivery is then finished in the background and
  ledgered (`deferred_finish`); `backoff.py` gives 1, 2, 4, 8 … s waits (cap 30 s, up to 25 % jitter,
  Retry-After as a floor) to the MCP client, relay reply, relay poll and connect loops; the world
  call client timeout is 30 s; a 401/403 on the relay stops polling; the world-outage wait (543e253)
  runs in the background after the ack, capped at 30 s per wait.

**Generated in-run (per client, from that run's discovery, policy pages and change order):**

- the **Mold** (`discovery_mold.py`): typed values, each with source and confidence, validated
  deterministically (minor units, time zone, channel names without "#", status enum from the world);
- `app/rules.py`: written by the builder model against the fixed `decide(...)` interface; it reads
  every value from the Mold;
- `tests/test_product_unit.py`: written by the builder model;
- the **Examiner** scenarios (`examiner_gate.py`), generated from the Mold, sanitized for format only
  (status enum, event kinds, dates, payload keys) and dropped-and-logged — never rewritten — when a
  scenario's expectation contradicts the Mold (e.g. expects no approval while its own refund matches
  a Mold approval rule, or the reverse). So that drops can never remove approval coverage, the gate
  adds one deterministic check per Mold approval rule (`INV-MOLD-APPROVAL-n`: exact threshold
  boundary or customer prefix taken from the Mold; expects deferred + approval, then one refund).

A change order becomes a validated JSON diff over Mold values (v2 = same rules module + new Mold),
switched live side by side.

Run 4's discovery question list (`src/harness/larkspur_questions_run4.yaml`) was selected from Run 3's
discovery transcript; it holds questions only, and every value still comes from the in-run Mold.

## Models (OBSERVED in rehearsal ledgers)

`openai/gpt-4.1-mini` (builder/repairs), `openai/gpt-4.1-nano` (Examiner, Mold extraction,
classification), `google/gemini-2.5-flash-lite` (fallback). Per-run hard cap $1.00 in the gateway;
the offline rehearsal takes `--budget-usd` to cap a trial lower.

## Measured (offline rehearsal, `scripts/run_partb_rehearsal.py`)

See CLAIMS.md — only numbers written by a finished trial report are quoted there.
