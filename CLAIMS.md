# CLAIMS — Part B (offline rehearsal only; no Sim Hours run yet)

Only numbers written by a finished `scripts/run_partb_rehearsal.py` report or by pytest are quoted.

## What is generic vs generated

- Generic scaffold (no client values): see DESIGN.md — deliver/webhook handlers, idempotency, approval
  flow, money guard, world-call retries, 50 s guard with background finish, side-by-side versions.
- Generated in-run: the Mold, `app/rules.py`, `tests/test_product_unit.py`, the Examiner scenarios.
- Run 4's discovery question list (`src/harness/larkspur_questions_run4.yaml`) was selected from Run 3's
  discovery transcript; it holds questions only, and every value still comes from the in-run Mold.

## Measured (OBSERVED, logs/partb-rehearsal-*-report.json)

| Trial | Cases | Build s | Swap s | p50 ms | p99 ms | Deliver errors | Trial cost |
|---|---|---|---|---|---|---|---|
| 1 (G2, 13:04) | 26/33 | 170.25 | 5.457 | 1074.3 | 2528.0 | 0 | $0.0441 |
| 2 (CC, 13:56) | 25/33 | 368.0 | 6.203 | 1010.4 | 2654.7 | 0 | $0.0893 |

- Trial 2's 8 misses (all approval cases): the generated rules.py raised a TypeError on every approval
  path, and the gate passed it because every Examiner approval scenario had been dropped. Fixed after
  the trial by the Mold-derived approval invariant; this fix has NOT been verified by a rehearsal trial.
- B7 target (33/33 three times in a row) is NOT met.
- Tests: 106 passed (`.venv/bin/python -m pytest -q`).
- Part B LLM spend (sum of `cost_usd` in logs/partb-rehearsal-*-debug/*.jsonl): $0.9045.

## Not claimed

No Sim Hours score, no B9 factory-contract-check result, no live change-swap time.
