# RESULTS

Generated deterministically by `scripts/build_reports.py` strictly from tracked `ledger/*.jsonl`, `deliveries/*.jsonl`, `conversations/*.jsonl`, and `evidence/rehearsals/`. Sim Hours debrief scores are not stored in this repository and are omitted here (see `CLAIMS.md`). Re-run `.venv/bin/python scripts/build_reports.py` after any new run.

## Per-Run Summary

| Run ID | Scenario / Mode | Q&A | Deliveries (Status Breakdown) | Latency p50 / p99 (ms) | Ledger Lines | LLM Calls | Total Tokens | Cost (USD) | Ledger Outcome | Sources |
|---|---|---:|---|---:|---:|---:|---:|---:|---|---|
| `01a27e49` | Halden Trail Run 1 (legacy halden worker) | 0 | 47 (handled:47) | 2463.0 / 17466.0 | 62 | 0 | 0 | $0.0000 | legacy `halden_app` (no Examiner gate) | `ledger/01a27e49-7da5-7642-b720-122ed68da570.jsonl`, `deliveries/01a27e49-7da5-7642-b720-122ed68da570.jsonl` |
| `01a27ecf` | Halden Trail Run 2 (legacy halden worker) | 35 | 47 (deferred:5, handled:42) | 20953.0 / 97338.7 | 166 | 0 | 0 | $0.0000 | legacy `halden_app` (no Examiner gate) | `ledger/01a27ecf-4c2f-76c7-bef2-8c22d18a7e3a.jsonl`, `deliveries/01a27ecf-4c2f-76c7-bef2-8c22d18a7e3a.jsonl`, `conversations/01a27ecf-4c2f-76c7-bef2-8c22d18a7e3a.jsonl` |
| `01a27f2d` | Halden Trail Run 3 (legacy halden worker) | 22 | 47 (deferred:5, handled:42) | 7351.0 / 26301.3 | 154 | 0 | 0 | $0.0000 | legacy `halden_app` (no Examiner gate) | `ledger/01a27f2d-87b0-778f-a6ce-99d7cae74dea.jsonl`, `deliveries/01a27f2d-87b0-778f-a6ce-99d7cae74dea.jsonl`, `conversations/01a27f2d-87b0-778f-a6ce-99d7cae74dea.jsonl` |
| `01a28992` | Contract check shop (dev, aborted/early) | 0 | 0 (0) | N/A / N/A | 2 | 0 | 0 | $0.0000 | order failed (failed) | `ledger/01a28992-a0f6-76f5-9a76-f9ca294ecf96.jsonl` |
| `01a28995` | Contract check shop (dev) | 6 | 3 (handled:3) | 278.0 / 697.4 | 55 | 22 | 236,387 | $0.0000 | gate v1.0.0:0/7, v2.0.0:0/7; safe fallback (v1.0.0, v2.0.0) | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl`, `deliveries/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl`, `conversations/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a289fe` | Larkspur Pantry Run 1 (graded) | 10 | 306 (handled:306) | 420.0 / 20844.7 | 372 | 36 | 181,776 | $0.0000 | gate v1.0.0:0/7, v2.0.0:2/11; safe fallback (v1.0.0, v2.0.0) | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl`, `deliveries/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl`, `conversations/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a28a96` | Larkspur Pantry Run 2 (graded, world outage) | 0 | 0 (0) | N/A / N/A | 2 | 0 | 0 | $0.0000 | order failed (ReadTimeout: ) | `ledger/01a28a96-46fe-7738-ae96-62db44a46882.jsonl` |
| `01a28d21` | Contract check shop (dev, --discovery-only) | 5 | 3 (handled:3) | 286.0 / 669.2 | 21 | 3 | 7,368 | $0.0050 | safe fallback (v1.0.0, v2.0.0; `--discovery-only`) | `ledger/01a28d21-7450-70d7-9332-7a4de1086907.jsonl`, `deliveries/01a28d21-7450-70d7-9332-7a4de1086907.jsonl`, `conversations/01a28d21-7450-70d7-9332-7a4de1086907.jsonl` |
| `01a28d2b` | Larkspur Pantry Run 3 (graded, --discovery-only) | 49 | 311 (deferred:5, handled:306) | 370.0 / 49735.3 | 332 | 1 | 10,575 | $0.0074 | safe fallback (v1.0.0, v2.0.0; `--discovery-only`) | `ledger/01a28d2b-1872-71ca-9ca2-8160c4edf3e2.jsonl`, `deliveries/01a28d2b-1872-71ca-9ca2-8160c4edf3e2.jsonl`, `conversations/01a28d2b-1872-71ca-9ca2-8160c4edf3e2.jsonl` |
| `01a28df9` | Contract check shop (B9 dev) | 16 | 3 (handled:3) | 37026.0 / 37183.8 | 63 | 19 | 144,564 | $0.0871 | gate v1.0.0:2/10, v2.0.0:0/9, v3.0.0:1/11; safe fallback (v1.0.0, v2.0.0) | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl`, `deliveries/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl`, `conversations/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |

### Aggregate Ledger Totals (Direct Sum Across All Run Ledgers)

- **Run ledger files summed:** `10` files (`ledger/<run_id>.jsonl`, excluding `builder-access-*.jsonl` and `routing-*.jsonl`).
- **Total ledger lines:** `1229`
- **Total LLM call rows:** `81`
- **Total tokens:** `580,670` (prompt: `346,472`, completion: `234,198`)
- **Total recorded LLM cost (USD):** `$0.099561` (free-tier Gemini/Groq runs record `$0.0000`; OpenRouter runs compute cost from published per-1M rates in `src/harness/llm_gateway.py`).

## Deliberate routing change: free-tier Gemini -> OpenRouter (19 Dec)

**Reason (recorded in `DESIGN.md` §3 and commit `8457ca9`):** Free-tier `gemini/gemini-3.5-flash-lite` experienced repeated HTTP 503 overload and fenced-codegen failures in `01a28995` (4 fallbacks) and `01a289fe` (17 fallbacks). On 19 Dec (`8457ca9`), primary routing switched to paid OpenRouter (`openai/gpt-4.1-mini` builder/planner, `google/gemini-2.5-flash-lite` cross-family examiner, `openai/gpt-4.1-nano` classifier) with a `$1.00`/run budget cap.

| Period | Run ID | LLM Calls | Failed Calls (%) | Routing Fallbacks | Total Tokens | Cost (USD) | Gate / Run Outcome | Sources |
|---|---|---:|---:|---:|---:|---:|---|---|
| Before (free-tier Gemini/Groq) | `01a28995` | 22 | 1 (4.5%) | 4 | 236,387 | $0.0000 | gate v1.0.0:0/7, v2.0.0:0/7; safe fallback (v1.0.0, v2.0.0) | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl`, `ledger/routing-changes.jsonl` |
| Before (free-tier Gemini/Groq) | `01a289fe` | 36 | 16 (44.4%) | 17 | 181,776 | $0.0000 | gate v1.0.0:0/7, v2.0.0:2/11; safe fallback (v1.0.0, v2.0.0) | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl`, `ledger/routing-changes.jsonl` |
| After (OpenRouter, 1-call `--discovery-only`) | `01a28d2b` | 1 | 0 (0.0%) | 0 | 10,575 | $0.0074 | safe fallback (v1.0.0, v2.0.0; `--discovery-only`) | `ledger/01a28d2b-1872-71ca-9ca2-8160c4edf3e2.jsonl`, `ledger/routing-changes.jsonl` |
| After (OpenRouter, full autonomous build) | `01a28df9` | 19 | 0 (0.0%) | 0 | 144,564 | $0.0871 | gate v1.0.0:2/10, v2.0.0:0/9, v3.0.0:1/11; safe fallback (v1.0.0, v2.0.0) | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl`, `ledger/routing-changes.jsonl` |

**Measured effect:** Failed LLM calls dropped from `4.5%` (`1/22` in `01a28995`) and `44.4%` (`16/36` in `01a289fe`) with `21` routing fallbacks down to **`0.0%`** (`0/1` in `01a28d2b`) and **`0.0%`** (`0/19` in `01a28df9`) with **`0` routing fallbacks** at `$0.0871` for `01a28df9`. However, the Examiner gate **still failed** in `01a28df9` (`v1.0.0`: `2/10`, `v2.0.0`: `0/9`, `v3.0.0` resume: `1/11`; served by Safe Fallback), showing that switching models eliminated provider/transport failures without yet solving unseen-data-shape codegen.

## LLM Calls, Tokens & Cost by Run / Stage / Model

| Run | Stage | Provider / Model | Calls (ok/fail) | Prompt Tok | Completion Tok | Total Tok | Cost (USD) | Source |
|---|---|---|---:|---:|---:|---:|---:|---|
| `01a28995` | `build_v1.0.0_core` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 4,053 | 1,063 | 5,116 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `build_v1.0.0_core` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 4,053 | 5,763 | 9,816 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `build_v1.0.0_handler` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 4,217 | 11,148 | 15,365 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `build_v2.0.0_core` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 5,262 | 3,963 | 9,225 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `build_v2.0.0_handler` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,043 | 7,754 | 13,797 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `discovery_gap_plan` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 318 | 961 | 1,279 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `examiner_gen_v1.0.0` | `groq/openai/gpt-oss-120b` | 1 (1/0) | 2,585 | 3,200 | 5,785 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `examiner_gen_v2.0.0` | `groq/openai/gpt-oss-120b` | 1 (1/0) | 2,739 | 3,200 | 5,939 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `mold_synthesis_1.0.0` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 2,790 | 3,017 | 5,807 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `mold_synthesis_2.0.0` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 4,261 | 2,493 | 6,754 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r1_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 7,575 | 9,658 | 17,233 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r1_v2.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 8,238 | 3,805 | 12,043 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r1_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 8,238 | 8,353 | 16,591 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r1_v2.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,100 | 4,225 | 10,325 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r2_v1.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 7,822 | 3,682 | 11,504 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r2_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r2_v2.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 8,227 | 4,137 | 12,364 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r2_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 8,227 | 9,628 | 17,855 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,058 | 7,764 | 13,822 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r3_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 7,883 | 10,169 | 18,052 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r3_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 8,097 | 8,861 | 16,958 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a28995` | `repair_r3_v2.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,058 | 4,699 | 10,757 | $0.000000 | `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `01a289fe` | `build_v1.0.0_core` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 4,736 | 1,547 | 6,283 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v1.0.0_core` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v1.0.0_handler` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 5,296 | 2,308 | 7,604 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v1.0.0_handler` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v1.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 5,817 | 2,685 | 8,502 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v1.0.0_unitfix2` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 5,904 | 2,472 | 8,376 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v1.0.0_unitfix2` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v2.0.0_core` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 5,869 | 1,524 | 7,393 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v2.0.0_core` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `build_v2.0.0_handler` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,764 | 11,096 | 17,860 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `discovery_gap_plan` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 644 | 1,933 | 2,577 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `examiner_gen_v1.0.0` | `groq/openai/gpt-oss-120b` | 1 (1/0) | 2,875 | 3,200 | 6,075 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `examiner_gen_v2.0.0` | `groq/openai/gpt-oss-120b` | 1 (1/0) | 2,968 | 3,200 | 6,168 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `mold_synthesis_1.0.0` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 4,679 | 2,007 | 6,686 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `mold_synthesis_1.0.0` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `mold_synthesis_2.0.0` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,039 | 2,202 | 8,241 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r1_v1.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 7,603 | 2,858 | 10,461 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r1_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r1_v2.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 8,979 | 2,895 | 11,874 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r1_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r1_v2.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (1/0) | 6,261 | 6,322 | 12,583 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v1.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 7,844 | 3,053 | 10,897 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 8,908 | 3,963 | 12,871 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3-flash-preview` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3.1-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-flash-lite-latest` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `groq/openai/gpt-oss-120b` | 1 (1/0) | 4,945 | 762 | 5,707 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r3_v1.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 8,046 | 3,054 | 11,100 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r3_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r3_v1.0.0_unitfix1` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 6,027 | 1,945 | 7,972 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r3_v1.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r3_v2.0.0_patch` | `gemini/gemini-3.1-flash-lite` | 1 (1/0) | 8,929 | 3,617 | 12,546 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a289fe` | `repair_r3_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` | 1 (0/1) | 0 | 0 | 0 | $0.000000 | `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `01a28d21` | `discovery_gap_plan_r1` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 1,285 | 150 | 1,435 | $0.000754 | `ledger/01a28d21-7450-70d7-9332-7a4de1086907.jsonl` |
| `01a28d21` | `discovery_gap_plan_r2` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 1,505 | 6 | 1,511 | $0.000612 | `ledger/01a28d21-7450-70d7-9332-7a4de1086907.jsonl` |
| `01a28d21` | `mold_synthesis_1.0.0` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 2,851 | 1,571 | 4,422 | $0.003654 | `ledger/01a28d21-7450-70d7-9332-7a4de1086907.jsonl` |
| `01a28d2b` | `mold_synthesis_1.0.0` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 7,915 | 2,660 | 10,575 | $0.007422 | `ledger/01a28d2b-1872-71ca-9ca2-8160c4edf3e2.jsonl` |
| `01a28df9` | `build_v1.0.0_rules` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 3,504 | 2,522 | 6,026 | $0.004861 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `build_v2.0.0_rules` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 5,999 | 2,514 | 8,513 | $0.005846 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `build_v3.0.0_rules` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,088 | 2,513 | 8,601 | $0.006456 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `discovery_gap_plan_r1` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 1,285 | 141 | 1,426 | $0.000740 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `discovery_gap_plan_r2` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 1,497 | 219 | 1,716 | $0.000949 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `discovery_gap_plan_r3` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 1,771 | 191 | 1,962 | $0.001014 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `examiner_gen_v1.0.0` | `openrouter/google/gemini-2.5-flash-lite` | 1 (1/0) | 5,213 | 6,455 | 11,668 | $0.003103 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `examiner_gen_v2.0.0` | `openrouter/google/gemini-2.5-flash-lite` | 1 (1/0) | 5,304 | 5,791 | 11,095 | $0.002847 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `examiner_gen_v3.0.0` | `openrouter/google/gemini-2.5-flash-lite` | 1 (1/0) | 4,670 | 7,251 | 11,921 | $0.003367 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `mold_synthesis_1.0.0` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 4,137 | 1,446 | 5,583 | $0.003968 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `mold_synthesis_2.0.0` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 5,576 | 1,553 | 7,129 | $0.004715 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `mold_synthesis_3.0.0` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 4,466 | 1,553 | 6,019 | $0.004271 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r1_v1.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,444 | 2,424 | 8,868 | $0.005880 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r1_v2.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,562 | 2,513 | 9,075 | $0.006646 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r1_v3.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,605 | 2,661 | 9,266 | $0.006900 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r2_v1.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,347 | 2,425 | 8,772 | $0.006419 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r2_v2.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,562 | 2,514 | 9,076 | $0.006647 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r3_v1.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,347 | 2,425 | 8,772 | $0.006419 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |
| `01a28df9` | `repair_r3_v2.0.0_patch` | `openrouter/openai/gpt-4.1-mini` | 1 (1/0) | 6,562 | 2,514 | 9,076 | $0.006071 | `ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl` |

## Routing Failure Fallbacks & Measured Effects (`ledger/routing-changes.jsonl`)

All **21** rows in `ledger/routing-changes.jsonl` are failure fallbacks from free-tier runs `01a28995` (4) and `01a289fe` (17). Each row below pairs the fallback event with the **next LLM call row** for the same `run_id` and `stage` in `ledger/<run_id>.jsonl`.

| Timestamp (UTC) | Run | Stage | Before -> After | Reason | Measured Effect (Next Ledger Call) | Sources |
|---|---|---|---|---|---|---|
| `2026-12-18T14:42:42Z` | `01a28995` | `build_v1.0.0_core` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: No === FILE: ... === blocks found in output (16544 chars) | next call `ok` (duration_ms=3295, tokens=5,116) | `ledger/routing-changes.jsonl`, `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `2026-12-18T14:44:01Z` | `01a28995` | `repair_r2_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=12263, tokens=11,504) | `ledger/routing-changes.jsonl`, `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `2026-12-18T14:47:58Z` | `01a28995` | `repair_r1_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: No === FILE: ... === blocks found in output (20253 chars) | next call `ok` (duration_ms=8057, tokens=12,043) | `ledger/routing-changes.jsonl`, `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `2026-12-18T14:48:55Z` | `01a28995` | `repair_r2_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: No === FILE: ... === blocks found in output (18519 chars) | next call `ok` (duration_ms=8746, tokens=12,364) | `ledger/routing-changes.jsonl`, `ledger/01a28995-e3f2-7299-a60e-345215cfe6e8.jsonl` |
| `2026-12-18T16:32:45Z` | `01a289fe` | `mold_synthesis_1.0.0` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Stage-boundary fallback after failure: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=4946, tokens=6,686) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:32:50Z` | `01a289fe` | `mold_synthesis_1.0.0` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Stage-boundary fallback succeeded | confirmation row: `ok duration_ms=4946 tokens=6686` | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:33:17Z` | `01a289fe` | `build_v1.0.0_core` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=5192, tokens=6,283) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:33:55Z` | `01a289fe` | `build_v1.0.0_handler` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=7788, tokens=7,604) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:34:45Z` | `01a289fe` | `build_v1.0.0_unitfix2` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=5879, tokens=8,376) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:35:20Z` | `01a289fe` | `repair_r1_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=6990, tokens=10,461) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:35:47Z` | `01a289fe` | `repair_r2_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=8692, tokens=10,897) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:36:22Z` | `01a289fe` | `repair_r3_v1.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=7543, tokens=11,100) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:36:51Z` | `01a289fe` | `repair_r3_v1.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=4584, tokens=7,972) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:56:40Z` | `01a289fe` | `build_v2.0.0_core` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=4797, tokens=7,393) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:57:29Z` | `01a289fe` | `repair_r1_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=6980, tokens=11,874) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:58:36Z` | `01a289fe` | `repair_r2_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=8572, tokens=12,871) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T16:59:20Z` | `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `failed` (duration_ms=60005, tokens=0) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T17:00:20Z` | `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3.1-flash-lite` -> `gemini/gemini-flash-lite-latest` | Builder fenced-codegen fallback after: [gemini/gemini-3.1-flash-lite] Wall/read timeout after 65.0s: | next call `failed` (duration_ms=39042, tokens=0) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T17:00:59Z` | `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-flash-lite-latest` -> `gemini/gemini-3-flash-preview` | Builder fenced-codegen fallback after: [gemini/gemini-flash-lite-latest] HTTP 503: {   "error": {    | next call `failed` (duration_ms=37965, tokens=0) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T17:01:37Z` | `01a289fe` | `repair_r2_v2.0.0_unitfix1` | `gemini/gemini-3-flash-preview` -> `groq/openai/gpt-oss-120b` | Builder fenced-codegen fallback after: [gemini/gemini-3-flash-preview] HTTP 429: {   "error": {      | next call `ok` (duration_ms=7139, tokens=5,707) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |
| `2026-12-18T17:02:15Z` | `01a289fe` | `repair_r3_v2.0.0_patch` | `gemini/gemini-3.5-flash-lite` -> `gemini/gemini-3.1-flash-lite` | Builder fenced-codegen fallback after: [gemini/gemini-3.5-flash-lite] HTTP 503: {   "error": {     " | next call `ok` (duration_ms=9178, tokens=12,546) | `ledger/routing-changes.jsonl`, `ledger/01a289fe-22a4-775a-b99c-b9550b068e5a.jsonl` |

## Offline Part B Rehearsals (Local Mock World — NOT Sim Hours)

| Trial / Run ID | End-State Cases Passed | Build Time | Swap Time | p50 / p99 Latency | Deliver Errors | Cost (USD) | Source |
|---|---|---:|---:|---:|---:|---:|---|
| Trial 1 (`partb-rehearsal-1-1797674423`) | 26/33 (78.8%) | 170.25 s | 5.457 s | 1074.3 / 2528.0 ms | 0 | $0.0440 | `evidence/rehearsals/partb-rehearsal-1-report.json` |
| Trial 2 (`partb-rehearsal-2-1797677358`) | 25/33 (75.8%) | 368.0 s | 6.203 s | 1010.4 / 2654.7 ms | 0 | $0.0893 | `evidence/rehearsals/partb-rehearsal-2-report.json` |

- **Cumulative Part B offline rehearsal debug spend:** `$0.9045` (`$0.904532`) across `243` LLM calls in `9` tracked rehearsal ledgers (`evidence/rehearsals/debug/*.jsonl`).
