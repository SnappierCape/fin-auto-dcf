#!/usr/bin/env python3
"""Confront an LLM's 10-K statement mapping against the hand-built golden set.

Drives the real pipeline for every company in ``data/golden/`` (the whole set,
every run), restricted to the company's LAST fiscal year:

    ingest (always) -> convert -> map (LLM) -> confront
        -> print a per-case report and write tests/test_golden_map_results.json

Every stage reuses the existing modules, so the test exercises what production
does, not a reimplementation (no ``src.*`` imports -- all three run as CLIs):

  * golden truth     : ``data/golden/{cik}_{stmt}.json`` (hand-built target map)
  * ingest / convert : ``src/ingest/ingest_edgar_10k.py`` + ``src/llm/convert.py``
  * LLM mapping      : ``src/llm/map.py`` CLI (Ollama)
  * the diff         : ``confront()`` below -- pure Python, no network, no LLM

WHY THIS EXISTS
    The golden set is the single source of truth for what each financial
    statement line maps to.  This harness scores the CURRENT model + prompt by
    the share of golden rows it maps correctly and lists every row it gets
    wrong, so you can A/B them against each other.  There are intentionally NO
    CLI flags: swap the model or the system prompt by editing the pipeline
    source directly (e.g. the DEFAULT_MODEL / prompt path in ``src/llm/map.py``),
    then re-run and diff the results file to see which one wins:

        uv run tests/test_golden_map.py
            # scores every golden case, writes tests/test_golden_map_results.json
            # -> compare two runs' files to see the model / prompt delta

    The map stage needs a local Ollama running.

    NOTE: the golden ``id`` (``cik_stmt_NN``) and the model ``id``
    (``cik_stmt_YYYY-MM-DD_NN``) differ by a fiscal-year token, so rows are
    joined on ``order`` (the stable row key), not on ``id``.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple
import re

TOKEN_RE = re.compile(r"tokens=(\d+)/(\d+).*?prompt=(\d+)\s*\+\s*out=(\d+)")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_DIR = PROJECT_ROOT / "data" / "golden"
CONVERTED_DIR = PROJECT_ROOT / "data" / "converted"
RESULTS_PATH = PROJECT_ROOT / "tests" / "test_golden_map_results.json"

# Run inside the repo venv (ingest/convert need bs4; map.py pulls venv-free deps).
UV = ["uv", "run"]
MAPPED_DIR = PROJECT_ROOT / "data" / "mapped"


class Discrepancy(NamedTuple):
    """One row where the model's mapping diverges from the golden truth.

    golden/model hold the golden-vs-model ``target`` (for ``wrong_target`` and
    ``missing_in_model``) or ``transform`` values; one side is None for the
    row-presence mismatches (``missing_in_model`` / ``extra_in_model``).
    """

    order: int
    kind: str          # wrong_target | wrong_transform | missing_in_model | extra_in_model
    golden: object
    model: object
    label: str


# ---- discovery & last-fiscal-year data prep ---------------------------------
def discover_golden() -> list[tuple[str, str]]:
    """Every ``(cik10, stmt)`` the hand-built golden set covers, sorted."""
    cases = []
    for p in sorted(GOLDEN_DIR.glob("*.json")):
        cik, sep, stmt = p.stem.rpartition("_")
        if sep:
            cases.append((cik, stmt))
    return cases


def latest_converted(cik: str, stmt: str) -> tuple[Path, str] | None:
    """Most-recent converted sheet for ``(cik, stmt)`` as ``(path, YYYY-MM-DD)``.

    ``data/converted`` holds one file per fiscal year per statement, so the
    max-date file IS the last fiscal year -- exactly what ``map_statement``
    will read and what the golden (latest-FY) truth sheet was built against.
    """
    dates = sorted(
        p.stem.removesuffix("_" + stmt).removeprefix(cik + "_")
        for p in CONVERTED_DIR.glob(f"{cik}_*_{stmt}.json")
    )
    if not dates:
        return None
    latest = max(dates)  # YYYY-MM-DD sorts chronologically as plain text
    return CONVERTED_DIR / f"{cik}_{latest}_{stmt}.json", latest


def ensure_converted(cik: str, stmt: str) -> tuple[Path, str]:
    """Always (re)ingest the newest FY for ``stmt`` from EDGAR, then convert it.

    Both stages run as separate CLI processes (no in-process imports), so the
    harness exercises the same entry points production does.  Ingest is never
    skipped: local cache may pre-date the golden truth, and the user wants a
    fresh, reproducible run.  Returns ``(path, YYYY-MM-DD)`` for the last-FY
    sheet, resolved by taking the max date in data/converted/.
    """
    # Stage 1: download the newest FY's statement R-file from EDGAR.
    t0 = time.perf_counter()
    ingest = subprocess.run(
        UV + ["src/ingest/ingest_edgar_10k.py", cik, "--stmt", stmt, "--single"],
        cwd=PROJECT_ROOT, capture_output=True, text=True,
    )
    ingest_time = time.perf_counter() - t0
    if ingest.returncode != 0:
        raise RuntimeError(f"ingest {cik}/{stmt} failed:\n{ingest.stderr[-3000:]}")

    # Stage 2: convert the R-file to LLM-ready JSON in data/converted/.
    t1 = time.perf_counter()
    conv = subprocess.run(
        UV + ["src/llm/convert.py", cik, stmt],
        cwd=PROJECT_ROOT, capture_output=True, text=True,
    )
    convert_time = time.perf_counter() - t1
    if conv.returncode != 0:
        raise RuntimeError(f"convert {cik}/{stmt} failed:\n{conv.stderr[-3000:]}")

    hit = latest_converted(cik, stmt)
    if hit is None:
        raise RuntimeError(f"convert ok but no sheet found in {CONVERTED_DIR} for {cik}/{stmt}")
    return hit[0], hit[1], {"ingest_time": round(ingest_time, 2), "convert_time": round(convert_time, 2)}


# ---- the confrontation (pure: no file I/O, no LLM call, not Ollama-sensitive)
def _norm(v):
    """None-safe canonicalizer for a target/transform value (str, case-insensitive)."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    return str(v).strip().casefold()


def confront(golden: list[dict], model: list[dict]) -> tuple[Counter, list[Discrepancy]]:
    """Score a model's statement mapping against the golden truth, joined by ``order``.

    Every row is classified as exactly one of:

      exact_match        -- target AND transform agree     (the win)
      wrong_target       -- target differs                 (the real mapping error)
      wrong_transform    -- target agrees, transform differs (cosmetic, still diffed)
      missing_in_model   -- a golden row with no model counterpart
      extra_in_model     -- a model row with no golden counterpart

    Returns ``(counts, discrepancies)`` where ``discrepancies`` is the ordered
    list of every non-exact row (for printing).  Pure function: no I/O, no LLM.
    """
    g_by = {r["order"]: r for r in golden}
    m_by = {r["order"]: r for r in model}
    counts: Counter = Counter()
    disc: list[Discrepancy] = []

    for order in sorted(set(g_by) | set(m_by)):
        g = g_by.get(order)
        m = m_by.get(order)
        if m is None:
            counts["missing_in_model"] += 1
            disc.append(Discrepancy(order, "missing_in_model", g["target"], None, g["label"]))
        elif g is None:
            counts["extra_in_model"] += 1
            disc.append(Discrepancy(order, "extra_in_model", None, m["target"], m["label"]))
        elif _norm(g.get("target")) != _norm(m.get("target")):
            counts["wrong_target"] += 1
            disc.append(Discrepancy(order, "wrong_target", g.get("target"), m.get("target"), g["label"]))
        elif _norm(g.get("transform")) != _norm(m.get("transform")):
            counts["wrong_transform"] += 1
            disc.append(Discrepancy(order, "wrong_transform",
                                    g.get("transform"), m.get("transform"), g["label"]))
        else:
            counts["exact_match"] += 1
    return counts, disc


# ---- per-case runner + reporting --------------------------------------------
def run_case(cik: str, stmt: str) -> tuple[bool, dict]:
    """Ingest -> convert -> map -> confront for one ``(cik, stmt)``.

    All three stage launches are subprocess calls (no src.* imports).  The map
    CLI is pinned to the same fiscal year the golden truth sheet was built from
    (``--date <last FY>``).  Returns ``(clean, row)`` where ``row`` is the
    per-case score + discrepancy dict destined for the results file, and
    ``clean`` is True when every row matched the golden truth.
    """
    t_case = time.perf_counter()
    golden = json.loads((GOLDEN_DIR / f"{cik}_{stmt}.json").read_text())
    _, date, timings = ensure_converted(cik, stmt)

    t_map = time.perf_counter()
    mp = subprocess.run(
        UV + ["src/llm/map.py", cik, stmt, "--date", date],
        cwd=PROJECT_ROOT, capture_output=True, text=True,
    )
    map_s = time.perf_counter() - t_map
    if mp.returncode != 0:
        raise RuntimeError(f"map {cik}/{stmt} failed:\n{mp.stderr[-3000:]}")
    
    m = TOKEN_RE.search(mp.stdout)
    tokens = (
        {
            "total": int(m.group(1)),
            "num_ctx": int(m.group(2)),
            "prompt": int(m.group(3)),
            "output": int(m.group(4)),
        }
        if m
        else None
    )
    
    mapped = json.loads((MAPPED_DIR / f"{cik}_{date}_{stmt}.json").read_text())

    timings["map_s"] = round(map_s, 2)
    timings["total_s"] = round(time.perf_counter() - t_case, 2)
    
    counts, disc = confront(golden, mapped)
    rows = len(golden)
    tgt_ok = counts["exact_match"] + counts["wrong_transform"]  # target matches either way
    tgt_pct = 100.0 * tgt_ok / rows if rows else 0.0
    exact_pct = 100.0 * counts["exact_match"] / rows if rows else 0.0
    clean = not (counts["wrong_target"] or counts["missing_in_model"]
                 or counts["extra_in_model"] or counts["wrong_transform"])

    print(f"\n=== {cik} {stmt}  (FY {date})  {'PASS' if clean else 'DIFF'}")
    print(f"    rows={rows}  target_ok={tgt_ok}  exact={counts['exact_match']}  "
          f"wrong_target={counts['wrong_target']}  wrong_transform={counts['wrong_transform']}  "
          f"missing={counts['missing_in_model']}  extra={counts['extra_in_model']}")
    print(f"    target_acc={tgt_pct:.1f}%  exact_acc={exact_pct:.1f}%")

    if disc:
        for d in disc:
            if d.kind in ("wrong_target", "wrong_transform"):
                field = "target" if d.kind == "wrong_target" else "transform"
                print(f"      #{d.order:>3} {d.kind:16} {field:9} "
                      f"golden={d.golden!r}  model={d.model!r}  ({d.label})")
            else:
                print(f"      #{d.order:>3} {d.kind:16} value={d.golden!r}  ({d.label})")
    else:
        print("      all rows match the golden truth")

    print(f"    time={timings['total_s']:.2f}s  "
          f"(ingest={timings['ingest_time']:.2f}s  convert={timings['convert_time']:.2f}s  map={timings['map_s']:.2f}s)")
    
    return clean, {
        "cik": cik,
        "stmt": stmt,
        "report_date": date,
        "rows": rows,
        "target_ok": tgt_ok,
        "exact": counts["exact_match"],
        "wrong_target": counts["wrong_target"],
        "wrong_transform": counts["wrong_transform"],
        "missing_in_model": counts["missing_in_model"],
        "extra_in_model": counts["extra_in_model"],
        "target_acc_pct": round(tgt_pct, 2),
        "exact_acc_pct": round(exact_pct, 2),
        "clean": clean,
        "timings": timings,
        "tokens": tokens,
        "discrepancies": [
            {"order": d.order, "kind": d.kind, "golden": d.golden, "model": d.model,
             "label": d.label}
            for d in disc
        ]
    }


def main() -> int:
    """Run the whole golden set (ingest->convert->map->confront) and write the
    results JSON.  No CLI flags: it always ingests, always maps every case, and
    writes to ``tests/test_golden_map_results.json`` for before/after diffing.
    """
    from datetime import datetime, timezone

    t_total = time.perf_counter()
    cases = discover_golden()
    
    if not cases:
        print(f"ERROR: no golden sheets found in {GOLDEN_DIR}")
        return 1
    print(f"confronting {len(cases)} golden sheet(s)")
    print(f"  cases: {', '.join(f'{c}/{s}' for c, s in cases)}")

    results: list[dict] = []
    ok = 0
    for cik, stmt in cases:
        try:
            clean, row = run_case(cik, stmt)
        except (Exception, SystemExit) as e:
            # one case failing must not kill the run (covers map.py's sys.exit too)
            print(f"\n=== {cik} {stmt}  ERROR\n    {type(e).__name__}: {e}")
            clean = False
            row = {"cik": cik, "stmt": stmt, "clean": False,
                   "error": f"{type(e).__name__}: {e}"}
        ok += 1 if clean else 0
        results.append(row)
        
    total_rows = sum(r.get("rows", 0) for r in results)
    total_exact = sum(r.get("exact", 0) for r in results)
    total_s = time.perf_counter() - t_total
    stage_totals = {
        key: round(sum(r.get("timings", {}).get(key, 0.0) for r in results), 2)
        for key in ("ingest_time", "convert_time", "map_s")
    }

    token_rows = [r["tokens"] for r in results if r.get("tokens")]
    peak = max(
        (r for r in results if r.get("tokens")),
        key=lambda r: r["tokens"]["total"],
        default=None,
    )
    token_summary = {
        "num_ctx": token_rows[0]["num_ctx"] if token_rows else None,
        "max_prompt": max((t["prompt"] for t in token_rows), default=0),
        "max_output": max((t["output"] for t in token_rows), default=0),
        "max_total": max((t["total"] for t in token_rows), default=0),
        "peak_case": f"{peak['cik']}/{peak['stmt']}" if peak else None,
        "total_tokens": sum(t["total"] for t in token_rows),
    }
    
    summary = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cases_total": len(cases),
        "cases_clean": ok,
        "cases_with_errors": sum(1 for r in results if "error" in r),
        "rows_total": total_rows,
        "rows_exact": total_exact,
        "overall_exact_acc_pct": round(100.0 * total_exact / total_rows, 2) if total_rows else 0.0,
        "total_duration_s": round(total_s, 2),
        "stage_totals_s": stage_totals,
        "tokens": token_summary
    }

    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps({"summary": summary, "cases": results}, indent=2) + "\n")

    print(f"\ndone: {ok}/{len(cases)} golden sheets matched exactly")
    print(f"  overall exact accuracy: {summary['overall_exact_acc_pct']:.2f}%  "
          f"({total_exact}/{total_rows} rows)")
    print(f"  total time: {total_s:.2f}s  "
          f"(ingest={stage_totals['ingest_time']:.2f}s  convert={stage_totals['convert_time']:.2f}s  "
          f"map={stage_totals['map_s']:.2f}s)")
    print(f"  results written to {RESULTS_PATH}")
    if peak:
        print(
            f"  peak context: {token_summary['max_total']}/{token_summary['num_ctx']} "
            f"({token_summary['peak_case']})"
        )
        
    return 0 if ok == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
