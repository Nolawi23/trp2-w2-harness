#!/usr/bin/env python3
"""Deterministic report generator for Final 3: builds RELEASES.md and RESULTS.md strictly from repo files.

Re-runnable after Run 4/5:
    .venv/bin/python scripts/build_reports.py
"""

from __future__ import annotations

import json
import math
import pathlib
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
LEDGER_DIR = REPO_ROOT / "ledger"
DELIVERIES_DIR = REPO_ROOT / "deliveries"
CONVERSATIONS_DIR = REPO_ROOT / "conversations"
EVIDENCE_DIR = REPO_ROOT / "evidence"

FRIDAY_CUTOFF_UTC = datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)

# Confirmed Sim Hours debrief scores (NOT stored inside the harness repo — sourced from Sim Hours debrief pages
# as recorded in private notes/log.md and notes/larkspur-facts-run3.md; disclosed in CLAIMS.md).
SIM_HOURS_SCORES: dict[str, str] = {
    "01a27e49-7da5-7642-b720-122ed68da570": "50/100 (source: Sim Hours debrief page, 2026-12-16)",
    "01a27ecf-4c2f-76c7-bef2-8c22d18a7e3a": "98/100 (source: Sim Hours debrief page, 2026-12-16)",
    "01a27f2d-87b0-778f-a6ce-99d7cae74dea": "100/100 [Interim submitted] (source: Sim Hours debrief page, 2026-12-16)",
    "01a28995-e3f2-7299-a60e-345215cfe6e8": "100/100 [safe fallback, dev] (source: Sim Hours debrief page, 2026-12-18)",
    "01a289fe-22a4-775a-b99c-b9550b068e5a": "50/100 [discovery 2/7, safe fallback] (source: Sim Hours debrief page, 2026-12-18)",
    "01a28a96-46fe-7738-ae96-62db44a46882": "lost to Sim Hours world outage (source: Sim Hours debrief page, 2026-12-18)",
    "01a28d2b-1872-71ca-9ca2-8160c4edf3e2": "61/100 [discovery 7/7, --discovery-only safe fallback] (source: Sim Hours debrief page, 2026-12-19)",
    "01a28df9-7cbf-74ac-bc55-64a47770b55d": "100/100 on 3 cases [B9 dev, safe fallback] (source: Sim Hours debrief page, 2026-12-19)",
}

RUN_LABELS: dict[str, str] = {
    "01a27e49-7da5-7642-b720-122ed68da570": "Halden Trail Run 1 (graded)",
    "01a27ecf-4c2f-76c7-bef2-8c22d18a7e3a": "Halden Trail Run 2 (graded)",
    "01a27f2d-87b0-778f-a6ce-99d7cae74dea": "Halden Trail Run 3 (graded, submitted)",
    "01a28992-a0f6-76f5-9a76-f9ca294ecf96": "Contract check shop (dev, aborted/early)",
    "01a28995-e3f2-7299-a60e-345215cfe6e8": "Contract check shop (dev)",
    "01a289fe-22a4-775a-b99c-b9550b068e5a": "Larkspur Pantry Run 1 (graded)",
    "01a28a96-46fe-7738-ae96-62db44a46882": "Larkspur Pantry Run 2 (graded, world outage)",
    "01a28d21-7450-70d7-9332-7a4de1086907": "Contract check shop (dev, --discovery-only)",
    "01a28d2b-1872-71ca-9ca2-8160c4edf3e2": "Larkspur Pantry Run 3 (graded, --discovery-only)",
    "01a28df9-7cbf-74ac-bc55-64a47770b55d": "Contract check shop (B9 dev)",
}


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _fmt_utc(ts: str | None) -> str:
    dt = _parse_iso(ts)
    if dt is None:
        return "N/A"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_jsonl(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s:
            continue
        rows.append(json.loads(s))
    return rows


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    sv = sorted(values)
    if len(sv) == 1:
        return sv[0]
    idx = (len(sv) - 1) * (p / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sv[lo]
    return sv[lo] + (sv[hi] - sv[lo]) * (idx - lo)


def _is_llm_call_row(row: dict[str, Any]) -> bool:
    d = row.get("details")
    if not isinstance(d, dict):
        return False
    model = str(d.get("model") or "").strip()
    if model == "none":
        return False
    return ("attempt" in d) or ("attempts" in d) or ("total_tokens" in d)


def _iter_run_ledger_paths() -> list[pathlib.Path]:
    out: list[pathlib.Path] = []
    if not LEDGER_DIR.exists():
        return out
    for p in sorted(LEDGER_DIR.glob("*.jsonl")):
        bn = p.name
        if bn.startswith("builder-access-") or bn.startswith("routing-"):
            continue
        out.append(p)
    return out


def _parse_git_log(path: pathlib.Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    commits: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 3)
        if len(parts) == 4:
            commits.append(
                {
                    "sha": parts[0].strip(),
                    "author": parts[1].strip(),
                    "date_raw": parts[2].strip(),
                    "date_utc": _fmt_utc(parts[2].strip()),
                    "subject": parts[3].strip(),
                }
            )
    return commits


def _parse_git_tags(path: pathlib.Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        tag = parts[0].strip()
        sha = parts[1].strip() if len(parts) > 1 else ""
        dt_raw = parts[2].strip() if len(parts) > 2 else ""
        if tag:
            out[tag] = {"sha": sha, "date_raw": dt_raw, "date_utc": _fmt_utc(dt_raw)}
    return out


def build_releases_md() -> str:
    lines: list[str] = [
        "# RELEASES",
        "",
        "Generated deterministically by `scripts/build_reports.py` from tracked `ledger/*.jsonl` and `evidence/runs/*/repo/` exports. Re-run `.venv/bin/python scripts/build_reports.py` after any new run.",
        "",
        "## Product Releases",
        "",
        "| Product ID | Version | Run ID | Release Time (UTC) | Commit SHA | Issue # | Gate Verdict | Author Identity | Publish Mode / Repo | Sources |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]

    friday_commits_checked: list[dict[str, str]] = []
    friday_violations: list[dict[str, str]] = []

    for lp in _iter_run_ledger_paths():
        run_id = lp.stem
        rows = _read_jsonl(lp)
        rel_ledger = f"ledger/{lp.name}"

        product_id = "UNMAPPED"
        client_name = "UNMAPPED"
        for r in rows:
            d = r.get("details") if isinstance(r.get("details"), dict) else {}
            if r.get("stage") == "submit_order":
                if d.get("product_id"):
                    product_id = str(d["product_id"])
                if d.get("client_name"):
                    client_name = str(d["client_name"])
                break

        ev_repo = EVIDENCE_DIR / "runs" / run_id / "repo"
        git_log_path = ev_repo / "git-log.txt"
        git_tags_path = ev_repo / "git-tags.txt"
        commits = _parse_git_log(git_log_path)
        tags = _parse_git_tags(git_tags_path)
        by_sha = {c["sha"]: c for c in commits}

        # Check all Friday-product (Larkspur) commits against Fri 18 Dec 06:00 UTC
        is_friday_product = "larkspur" in product_id.lower() or "larkspur" in client_name.lower()
        if is_friday_product:
            for c in commits:
                dt = _parse_iso(c["date_raw"])
                rec = {
                    "run_id": run_id,
                    "product_id": product_id,
                    "sha": c["sha"][:12],
                    "date_utc": c["date_utc"],
                    "subject": c["subject"],
                    "source": f"evidence/runs/{run_id}/repo/git-log.txt",
                }
                friday_commits_checked.append(rec)
                if dt is not None and dt < FRIDAY_CUTOFF_UTC:
                    friday_violations.append(rec)

        # Collect versions released in ledger or git tags
        versions: list[str] = []
        gate_by_ver: dict[str, dict[str, Any]] = {}
        fallback_by_ver: dict[str, dict[str, Any]] = {}
        published_by_ver: dict[str, dict[str, Any]] = {}
        issue_by_ver: dict[str, int] = {}
        release_ts_by_ver: dict[str, str] = {}
        switch_by_ver: dict[str, dict[str, Any]] = {}

        for r in rows:
            st = str(r.get("stage") or "")
            d = r.get("details") if isinstance(r.get("details"), dict) else {}
            ts = str(r.get("ended_at") or r.get("timestamp") or "")

            m_gate = re.match(r"^release_gate_v(.+)$", st)
            if m_gate:
                v = m_gate.group(1)
                gate_by_ver[v] = d
                if v not in versions:
                    versions.append(v)

            m_fb = re.match(r"^safe_fallback_v(.+)$", st)
            if m_fb:
                v = m_fb.group(1)
                fallback_by_ver[v] = {"row": r, "details": d}
                release_ts_by_ver.setdefault(v, ts)
                if v not in versions:
                    versions.append(v)

            m_sw = re.match(r"^side_by_side_switch_v(.+)$", st)
            if m_sw:
                v = m_sw.group(1)
                switch_by_ver[v] = d
                release_ts_by_ver[v] = ts
                if v not in versions:
                    versions.append(v)

            m_iss = re.match(r"^issue_opened_v(.+)$", st)
            if m_iss:
                v = m_iss.group(1)
                if d.get("issue_number") is not None:
                    issue_by_ver[v] = int(d["issue_number"])

            m_pub = re.match(r"^published_v(.+)$", st)
            if m_pub:
                v = m_pub.group(1)
                published_by_ver[v] = d
                release_ts_by_ver[v] = ts
                if v not in versions:
                    versions.append(v)

            if st == "mark_build_complete":
                v = str(d.get("version") or "1.0.0")
                release_ts_by_ver[v] = ts
                if v not in versions:
                    versions.append(v)
            elif st == "report_change_live":
                v = str(d.get("version") or "2.0.0")
                release_ts_by_ver[v] = ts
                if v not in versions:
                    versions.append(v)

        for tag_name in sorted(tags.keys()):
            v = tag_name.lstrip("v")
            if v not in versions:
                versions.append(v)

        # Skip runs with zero releases (e.g. Run 2 world outage or aborted 2-line run) — list them in Notes below
        if not versions:
            continue

        for v in versions:
            # Skip non-released versions (e.g. B9 v3.0.0 failed gate and was never tagged or released)
            tag_info = tags.get(f"v{v}")
            was_released = (
                (tag_info is not None)
                or (v in fallback_by_ver)
                or (v in switch_by_ver)
                or (v in published_by_ver)
                or (v in release_ts_by_ver)
            )
            if not was_released:
                continue

            sha = ""
            author = "N/A (legacy in-harness halden worker)"
            rel_time = _fmt_utc(release_ts_by_ver.get(v))
            issue_str = "N/A"
            sources = [f"`{rel_ledger}`"]

            if tag_info and tag_info.get("sha"):
                sha = tag_info["sha"]
                sources.append(f"`evidence/runs/{run_id}/repo/git-tags.txt`")
                c_obj = by_sha.get(sha)
                if c_obj:
                    author = c_obj["author"]
                    if rel_time == "N/A":
                        rel_time = c_obj["date_utc"]
                    m_ref = re.search(r"Refs\s+#(\d+)", c_obj["subject"])
                    if m_ref:
                        issue_str = f"#{m_ref.group(1)}"
                    sources.append(f"`evidence/runs/{run_id}/repo/git-log.txt`")
            elif v in switch_by_ver and switch_by_ver[v].get("commit_sha"):
                sha = str(switch_by_ver[v]["commit_sha"])
            elif v in published_by_ver and published_by_ver[v].get("commit_sha"):
                sha = str(published_by_ver[v]["commit_sha"])

            if v in issue_by_ver:
                issue_str = f"#{issue_by_ver[v]}"

            if v in published_by_ver:
                pub_mode = f"github (`{published_by_ver[v].get('repo_url', '')}`)"
            elif tag_info is not None:
                pub_mode = "local bare remote (`--publish-mode local`)"
            else:
                pub_mode = "none (legacy `HaldenOrderWorker`)"

            # Gate verdict
            if v in fallback_by_ver:
                if v in gate_by_ver:
                    g = gate_by_ver[v]
                    verdict = f"safe fallback (last gate {g.get('checks_passed', 0)}/{g.get('checks_total', 0)}, k3={g.get('k3_passed', 0)}/{g.get('k3_total', 0)})"
                else:
                    verdict = "safe fallback (builder skipped by design: `--discovery-only`)"
            elif v in gate_by_ver:
                g = gate_by_ver[v]
                verdict = f"{'PASS' if g.get('passed') else 'FAIL'} ({g.get('checks_passed', 0)}/{g.get('checks_total', 0)}, k3={g.get('k3_passed', 0)}/{g.get('k3_total', 0)})"
            else:
                verdict = "legacy `halden_app` (no Examiner gate)"

            sha_disp = f"`{sha[:12]}`" if sha else "N/A"
            lines.append(
                f"| `{product_id}` | `v{v}` | `{run_id[:8]}` | `{rel_time}` | {sha_disp} | {issue_str} | {verdict} | `{author}` | {pub_mode} | {', '.join(sources)} |"
            )

    lines.extend(
        [
            "",
            "## Unreleased / Failed Runs (No Release Tagged)",
            "",
            "- `01a28992` (`contract-check-shop-01a28992-796617`): 2 ledger rows (`submit_order`, `autonomous_order` failed); no release (`ledger/01a28992-a0f6-76f5-9a76-f9ca294ecf96.jsonl`).",
            "- `01a28a96` (`larkspur-pantry-01a28a96-6c12dc`, Larkspur Run 2): 2 ledger rows; world `initialize` timed out during Sim Hours outage; no release (`ledger/01a28a96-46fe-7738-ae96-62db44a46882.jsonl`).",
            "- `01a28df9` `v3.0.0` (`contract-check-shop-01a28df9-8de1f2`): post-run resume check failed gate `1/11` and was not tagged/released (`ledger/01a28df9-7cbf-74ac-bc55-64a47770b55d.jsonl`).",
            "",
            "## Friday-Product Timestamp Audit (`2026-12-18T06:00:00Z` Cutoff)",
            "",
        ]
    )

    if friday_commits_checked:
        earliest = min(friday_commits_checked, key=lambda c: c["date_utc"])
        lines.append(
            f"- Checked **{len(friday_commits_checked)}** Friday-product (`Larkspur Pantry`) product-repo commits across `evidence/runs/*/repo/git-log.txt`."
        )
        lines.append(
            f"- Earliest Larkspur commit: `{earliest['date_utc']}` (`{earliest['sha']}` in `{earliest['source']}`)."
        )
        if friday_violations:
            lines.append(f"- **FLAG — {len(friday_violations)} COMMIT(S) DATED BEFORE `2026-12-18T06:00:00Z`:**")
            for v in friday_violations:
                lines.append(f"  - `{v['run_id'][:8]}` `{v['sha']}` `{v['date_utc']}` — {v['subject']} (`{v['source']}`)")
        else:
            lines.append("- **PASS — 0 Friday-product commits dated before `2026-12-18T06:00:00Z`.**")
    else:
        lines.append("- No Friday-product commits found in `evidence/runs/*/repo/git-log.txt`.")

    lines.append("")
    return "\n".join(lines)


def build_results_md() -> tuple[str, dict[str, Any]]:
    run_ledgers = _iter_run_ledger_paths()

    total_ledger_lines = 0
    total_llm_calls = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_tokens = 0
    total_cost_usd = 0.0

    per_run_rows: list[str] = []
    stage_model_agg: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "ok": 0, "failed": 0, "prompt": 0, "completion": 0, "total": 0, "cost": 0.0}
    )

    for lp in run_ledgers:
        run_id = lp.stem
        lrows = _read_jsonl(lp)
        total_ledger_lines += len(lrows)

        dp = DELIVERIES_DIR / f"{run_id}.jsonl"
        drows = _read_jsonl(dp)
        cp = CONVERSATIONS_DIR / f"{run_id}.jsonl"
        crows = _read_jsonl(cp)
        qa_count = sum(1 for c in crows if c.get("kind") == "ask_person" or "question" in c)

        # Delivery outcomes & latency (completed_at - received_at)
        statuses = Counter(str(d.get("status") or "unknown") for d in drows)
        lat_ms_list: list[float] = []
        for d in drows:
            t0 = _parse_iso(d.get("received_at"))
            t1 = _parse_iso(d.get("completed_at"))
            if t0 is not None and t1 is not None:
                diff = (t1 - t0).total_seconds() * 1000.0
                if diff >= 0:
                    lat_ms_list.append(diff)
        p50 = _percentile(lat_ms_list, 50)
        p99 = _percentile(lat_ms_list, 99)

        # LLM calls in this run's ledger
        r_calls = 0
        r_prompt = 0
        r_comp = 0
        r_tok = 0
        r_cost = 0.0
        for r in lrows:
            if not _is_llm_call_row(r):
                continue
            d = r.get("details") or {}
            prov = str(d.get("provider") or "unknown")
            mod = str(d.get("model") or "unknown")
            st = str(r.get("stage") or "unknown")
            pt = int(d.get("prompt_tokens") or 0)
            ct = int(d.get("completion_tokens") or 0)
            tt = int(d.get("total_tokens") or (pt + ct))
            cu = float(d.get("cost_usd") or 0.0)

            r_calls += 1
            r_prompt += pt
            r_comp += ct
            r_tok += tt
            r_cost += cu

            agg = stage_model_agg[(run_id[:8], st, f"{prov}/{mod}")]
            agg["calls"] += 1
            if r.get("status") == "ok":
                agg["ok"] += 1
            else:
                agg["failed"] += 1
            agg["prompt"] += pt
            agg["completion"] += ct
            agg["total"] += tt
            agg["cost"] += cu

        total_llm_calls += r_calls
        total_prompt_tokens += r_prompt
        total_completion_tokens += r_comp
        total_tokens += r_tok
        total_cost_usd += r_cost

        label = RUN_LABELS.get(run_id, "UNMAPPED")
        score = SIM_HOURS_SCORES.get(run_id, "UNMAPPED / N/A")
        st_str = ", ".join(f"{k}:{v}" for k, v in sorted(statuses.items())) if drows else "0"
        p50_s = f"{p50:.1f}" if p50 is not None else "N/A"
        p99_s = f"{p99:.1f}" if p99 is not None else "N/A"

        src_parts = [f"`ledger/{lp.name}`"]
        if dp.exists():
            src_parts.append(f"`deliveries/{dp.name}`")
        if cp.exists():
            src_parts.append(f"`conversations/{cp.name}`")

        per_run_rows.append(
            f"| `{run_id[:8]}` | {label} | {qa_count} | {len(drows)} ({st_str}) | {p50_s} / {p99_s} | {len(lrows)} | {r_calls} | {r_tok:,} | ${r_cost:.4f} | {score} | {', '.join(src_parts)} |"
        )

    # Routing decisions from ledger/routing-*.jsonl
    routing_rows: list[dict[str, Any]] = []
    routing_files = sorted(LEDGER_DIR.glob("routing-*.jsonl"))
    for rf in routing_files:
        for r in _read_jsonl(rf):
            r["_source"] = f"ledger/{rf.name}"
            routing_rows.append(r)

    # Offline Part B rehearsal reports from evidence/rehearsals/
    rehearsal_lines: list[str] = []
    for rep_path in sorted((EVIDENCE_DIR / "rehearsals").glob("partb-rehearsal-*-report.json")):
        rep = json.loads(rep_path.read_text(encoding="utf-8"))
        rel_rep = f"evidence/rehearsals/{rep_path.name}"
        rehearsal_lines.append(
            f"| Trial {rep.get('trial')} (`{rep.get('run_id')}`) | {rep.get('cases_passed')}/{rep.get('cases_total')} ({rep.get('pass_rate_pct')}%) | "
            f"{rep.get('build_elapsed_s')} s | {rep.get('swap_elapsed_s')} s | "
            f"{rep.get('latency_p50_ms')} / {rep.get('latency_p99_ms')} ms | {rep.get('deliver_errors')} | "
            f"${float(rep.get('cost_usd') or 0.0):.4f} | `{rel_rep}` |"
        )

    lines: list[str] = [
        "# RESULTS",
        "",
        "Generated deterministically by `scripts/build_reports.py` from tracked `ledger/*.jsonl`, `deliveries/*.jsonl`, `conversations/*.jsonl`, and `evidence/rehearsals/*.json`. Re-run `.venv/bin/python scripts/build_reports.py` after any new run.",
        "",
        "## Per-Run Summary",
        "",
        "| Run ID | Scenario / Mode | Q&A | Deliveries (Status Breakdown) | Latency p50 / p99 (ms) | Ledger Lines | LLM Calls | Total Tokens | Cost (USD) | Sim Hours Score | Sources |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---|---|",
        *per_run_rows,
        "",
        "### Aggregate Ledger Totals (Direct Sum Across All Run Ledgers)",
        "",
        f"- **Run ledger files summed:** `{len(run_ledgers)}` files (`ledger/<run_id>.jsonl`, excluding `builder-access-*.jsonl` and `routing-*.jsonl`).",
        f"- **Total ledger lines:** `{total_ledger_lines}`",
        f"- **Total LLM call rows:** `{total_llm_calls}`",
        f"- **Total tokens:** `{total_tokens:,}` (prompt: `{total_prompt_tokens:,}`, completion: `{total_completion_tokens:,}`)",
        f"- **Total recorded LLM cost (USD):** `${total_cost_usd:.6f}` (note: free-tier Gemini/Groq runs record `$0.0000`; OpenRouter runs compute cost from published per-1M rates in `src/harness/llm_gateway.py`).",
        "",
        "## LLM Calls, Tokens & Cost by Run / Stage / Model",
        "",
        "| Run | Stage | Provider / Model | Calls (ok/fail) | Prompt Tok | Completion Tok | Total Tok | Cost (USD) | Source |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]

    for (rid8, st, pmod), agg in sorted(stage_model_agg.items()):
        full_lp = next((p.name for p in run_ledgers if p.stem.startswith(rid8)), f"{rid8}.jsonl")
        lines.append(
            f"| `{rid8}` | `{st}` | `{pmod}` | {agg['calls']} ({agg['ok']}/{agg['failed']}) | {agg['prompt']:,} | {agg['completion']:,} | {agg['total']:,} | ${agg['cost']:.6f} | `ledger/{full_lp}` |"
        )

    lines.extend(
        [
            "",
            "## Routing Decisions & Measured Effects (`ledger/routing-*.jsonl`)",
            "",
            f"Total routing change events recorded: **{len(routing_rows)}**.",
            "",
            "| Timestamp (UTC) | Run | Stage | Before -> After | Reason | Measured Effect | Source |",
            "|---|---|---|---|---|---|---|",
        ]
    )

    for r in routing_rows:
        ts = _fmt_utc(r.get("timestamp"))
        rid = str(r.get("run_id") or "")[:8]
        st = str(r.get("stage") or "")
        bef = str(r.get("before") or "")
        aft = str(r.get("after") or "")
        reason = str(r.get("reason") or "").replace("\n", " ").replace("|", "/")[:110]
        eff = str(r.get("measured_effect") or "").replace("\n", " ").replace("|", "/")[:80]
        lines.append(f"| `{ts}` | `{rid}` | `{st}` | `{bef}` -> `{aft}` | {reason} | `{eff}` | `{r['_source']}` |")

    lines.extend(
        [
            "",
            "## Offline Part B Rehearsals (Local Mock World — NOT Sim Hours)",
            "",
            "| Trial / Run ID | End-State Cases Passed | Build Time | Swap Time | p50 / p99 Latency | Deliver Errors | Cost (USD) | Source |",
            "|---|---|---:|---:|---:|---:|---:|---|",
            *rehearsal_lines,
            "",
            "Note: Sim Hours debrief scores above are external to this repo (`source: Sim Hours debrief page, <date>`); see `CLAIMS.md` for disclosure.",
            "",
        ]
    )

    totals = {
        "run_ledger_files": len(run_ledgers),
        "total_ledger_lines": total_ledger_lines,
        "total_llm_calls": total_llm_calls,
        "total_prompt_tokens": total_prompt_tokens,
        "total_completion_tokens": total_completion_tokens,
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "routing_events": len(routing_rows),
    }
    return "\n".join(lines), totals


def main() -> int:
    releases_md = build_releases_md()
    results_md, totals = build_results_md()
    (REPO_ROOT / "RELEASES.md").write_text(releases_md, encoding="utf-8")
    (REPO_ROOT / "RESULTS.md").write_text(results_md, encoding="utf-8")
    print("Wrote RELEASES.md and RESULTS.md")
    print(json.dumps(totals, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
