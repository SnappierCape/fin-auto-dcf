#!/usr/bin/env python3
# Copyright 2026 Ulrico Luigi Nava
# SPDX-License-Identifier: Apache-2.0
"""Download 10-K filings and financial statement R-files from SEC EDGAR.

What this script does
---------------------
Downloads annual reports (10-K) of a US public company, plus the three
core statements: income statement, balance sheet, cash-flow statement.

Modes of operation:
1. Multi-Year Historical Ingestion (Default):
   Ingests a static 10-year historical dataset (10 distinct non-stub
   fiscal years, preferring 10-K/A restatements per D22 with fallback to
   the underlying 10-K when an amendment lacks financial statements).
   If fewer than 10 usable fiscal years exist, or if any year fails,
   the script hard-rejects cleanly before writing anything to disk.
2. Single-Statement / Single-Year Debugging Mode:
   Supports ingesting a single fiscal year or single statement via CLI
   flags (--single, --year, --stmt) without requiring 10 years.

Outputs per fiscal year under data/10k/ :
    <cik>_<report_date>_10k.htm           full 10-K filing
    <cik>_<report_date>_10k_is.htm        income statement only
    <cik>_<report_date>_10k_bs.htm        balance sheet only
    <cik>_<report_date>_10k_cf.htm        cash-flow statement only
    <cik>_<report_date>_10k.json          source manifest (provenance)

Usage
-----
    # Ingest full 10-year historical set (default)
    uv run src/ingest/ingest_edgar_10k.py 0000789019

    # Ingest single most recent fiscal year (legacy mode)
    uv run src/ingest/ingest_edgar_10k.py 0000789019 --single

    # Ingest a specific statement for a specific fiscal year
    uv run src/ingest/ingest_edgar_10k.py 0000789019 --year 2024 --stmt is
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path

# =============================================================================
# Configuration
# =============================================================================

# SEC fair-access rule: requests must carry a User-Agent identifying the
# caller. Override contact via EDGAR_CONTACT before heavy use.
CONTACT = os.environ.get("EDGAR_CONTACT", "Snapp <snapp@fin-auto-dcf.local>")
USER_AGENT = f"fin-auto-dcf (10-K fetcher; contact: {CONTACT})"

# SEC data endpoints (see https://www.sec.gov/search-faqs).
# SUBMISSIONS_URL: JSON feed of a company's recent filings.
#   {cik10} = 10-digit zero-padded CIK (e.g. 789019 -> 0000789019).
# ARCHIVE_BASE: static file layout of one filing's directory.
#   {cik_dir} = CIK WITHOUT leading zeros (789019, not 0000789019).
#   {acc}     = accession number WITHOUT dashes.
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
PAGINATED_SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik_dir}/{acc}/"

# Repo root configuration.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OUT_DIR = REPO_ROOT / "data" / "10k"
Path(OUT_DIR).mkdir(parents=True, exist_ok=True)

# Static v1 historical depth requirement (years) and stub-period threshold.
HISTORY_YEARS = 10
STUB_MIN_GAP_DAYS = 300

# Retry and rate-limiting controls (SEC allows max 10 requests/second).
MAX_ATTEMPTS = 3
REQUEST_DELAY_SECONDS = 0.12
_LAST_REQUEST_TIME: float = 0.0

ALL_STATEMENTS: tuple[str, ...] = ("is", "bs", "cf")


# =============================================================================
# Fetch helpers
# =============================================================================

def _pace_request() -> None:
    """Sleep if needed so outgoing SEC requests stay below 10 req/s."""
    global _LAST_REQUEST_TIME
    if _LAST_REQUEST_TIME > 0.0:
        elapsed = time.monotonic() - _LAST_REQUEST_TIME
        remaining = REQUEST_DELAY_SECONDS - elapsed
        if remaining > 0.0:
            time.sleep(remaining)


def _download(url: str) -> bytes:
    """GET a URL with a compliant User-Agent, retrying on 429/5xx.

    A 403 exits with a hint about the contact identity; non-retryable HTTP
    errors (e.g., 404 on a non-financial 10-K/A) propagate cleanly so
    callers can implement candidate fallback.
    """
    last_err: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _pace_request()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < MAX_ATTEMPTS:
                last_err = e
                time.sleep(2 * attempt)
                continue
            if e.code == 403:
                raise SystemExit(
                    "403 Forbidden - EDGAR usually rejects missing/"
                    "misleading User-Agent. Check EDGAR_CONTACT / UA."
                ) from e
            raise
        except urllib.error.URLError as e:
            if attempt < MAX_ATTEMPTS:
                last_err = e
                time.sleep(2 * attempt)
                continue
            raise
        finally:
            _LAST_REQUEST_TIME = time.monotonic()
    raise SystemExit(f"gave up after {MAX_ATTEMPTS} attempts: {last_err}")


def get_json(url: str) -> dict:
    """GET a JSON document (dict) with User-Agent + retries.

    Wraps _download and parses the response. Aborts if the body is not
    valid JSON or is not a dict (some SEC endpoints return lists).
    """
    raw = _download(url)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SystemExit(f"response from {url} was not valid JSON: {e}") from e
    if not isinstance(obj, dict):
        name = type(obj).__name__
        raise SystemExit(f"expected a JSON object from {url}, got {name}")
    return obj


# =============================================================================
# Submission processing
# =============================================================================

def _has_enough_history(
    filings: dict[str, list],
    min_periods: int | None,
    target_year: str | None,
) -> bool:
    """Return True when collected submissions satisfy selection needs."""
    if min_periods is None and target_year is None:
        return False

    by_period = group_10k_filings(filings)
    if target_year is not None:
        return any(p.startswith(f"{target_year}-") for p in by_period)

    assert min_periods is not None
    non_stub, _ = filter_non_stub_periods(sorted(by_period.keys(), reverse=True))
    return len(non_stub) >= min_periods


def fetch_all_submissions(
    cik10: str,
    min_periods: int | None = None,
    target_year: str | None = None,
) -> tuple[dict, dict[str, list]]:
    """Retrieve filing records across recent and paginated submission files.

    SEC data feeds store the most recent ~1000 filings in CIK{cik10}.json.
    Mature companies push older 10-Ks into secondary files listed under
    sub['filings']['files']. Stops early once `min_periods` non-stub
    fiscal periods or `target_year` have been discovered.
    """
    sub = get_json(SUBMISSIONS_URL.format(cik10=cik10))
    recent = sub.get("filings", {}).get("recent", {})
    if not recent:
        raise SystemExit(
            f"No filing data found in submissions feed for CIK {cik10}"
        )

    combined: dict[str, list] = {k: list(v) for k, v in recent.items()}
    if _has_enough_history(combined, min_periods, target_year):
        return sub, combined

    for file_info in sub.get("filings", {}).get("files", []):
        f_name = file_info.get("name")
        if not f_name:
            continue
        p_data = get_json(PAGINATED_SUBMISSIONS_URL.format(name=f_name))
        for key in combined:
            if key in p_data and isinstance(p_data[key], list):
                combined[key].extend(p_data[key])
        if _has_enough_history(combined, min_periods, target_year):
            break

    return sub, combined


def group_10k_filings(filings: dict[str, list]) -> dict[str, list[dict]]:
    """Group 10-K and 10-K/A filings by accounting period (reportDate).

    Returns a dict mapping reportDate -> list of candidate filing dicts,
    ordered newest filing_date first with 10-K/A breaking same-day ties.
    """
    forms = filings.get("form", [])
    accs = filings.get("accessionNumber", [])
    r_dates = filings.get("reportDate", [])
    f_dates = filings.get("filingDate", [])
    primaries = filings.get("primaryDocument", [])

    n_rows = min(len(forms), len(accs), len(r_dates), len(f_dates))
    by_period: dict[str, list[dict]] = {}
    for i in range(n_rows):
        form = forms[i]
        if form not in ("10-K", "10-K/A"):
            continue
        r_date = r_dates[i]
        acc = accs[i]
        if not r_date or not acc:
            continue
        item = {
            "form": form,
            "accession": acc,
            "report_date": r_date,
            "filing_date": f_dates[i] or "",
            "primary_document": (
                primaries[i] if i < len(primaries) else None
            ),
        }
        by_period.setdefault(r_date, []).append(item)

    # Sort each period's candidates newest-first; 10-K/A breaks same-day ties.
    for period in by_period:
        by_period[period].sort(
            key=lambda x: (
                x["filing_date"],
                1 if x["form"] == "10-K/A" else 0,
            ),
            reverse=True,
        )

    return by_period


def filter_non_stub_periods(
    sorted_periods: list[str],
) -> tuple[list[str], list[str]]:
    """Exclude short transition/stub reportDates per D28.

    Expects `sorted_periods` ordered newest-first (YYYY-MM-DD). Walks
    oldest-to-newest and excludes periods separated by fewer than
    STUB_MIN_GAP_DAYS from the preceding kept fiscal year-end.
    Returns (non_stub_periods, stub_periods), both newest-first.
    """
    kept_chron: list[str] = []
    kept_dates: list[date] = []
    stubs_chron: list[str] = []

    for period in reversed(sorted_periods):
        try:
            curr = datetime.strptime(period, "%Y-%m-%d").date()
        except ValueError:
            stubs_chron.append(period)
            continue

        if kept_dates and (curr - kept_dates[-1]).days < STUB_MIN_GAP_DAYS:
            stubs_chron.append(period)
            continue

        kept_chron.append(period)
        kept_dates.append(curr)

    return list(reversed(kept_chron)), list(reversed(stubs_chron))


def select_filings(
    by_period: dict[str, list[dict]],
    history_years: int = HISTORY_YEARS,
    single: bool = False,
    target_year: str | None = None,
    issuer: str = "",
    cik10: str = "",
) -> list[dict]:
    """Select target annual filings, enforcing the 10-year hard-reject gate.

    Each returned dict represents one fiscal period (`report_date`) and
    retains its ordered fallback list in `candidates`.
    - Bulk mode: excludes stub periods (D28) and requires >= `history_years`
      distinct annual periods, failing explicitly otherwise (D21).
    - Single mode (--single or --year): selects 1 period without enforcing
      the 10-year threshold.
    """
    sorted_periods = sorted(by_period.keys(), reverse=True)

    if target_year is not None:
        if not re.fullmatch(r"\d{4}", target_year):
            raise SystemExit(
                f"Invalid fiscal year {target_year!r}: expected 4-digit YYYY."
            )
        matching = [
            p for p in sorted_periods if p.startswith(f"{target_year}-")
        ]
        if not matching:
            raise SystemExit(
                f"No 10-K filing found for fiscal year {target_year!r} "
                f"(available: {sorted_periods[:5]})"
            )
        period = matching[0]
        return [{**by_period[period][0], "candidates": by_period[period]}]

    if single:
        if not sorted_periods:
            raise SystemExit(f"No 10-K filings found for CIK {cik10}")
        period = sorted_periods[0]
        return [{**by_period[period][0], "candidates": by_period[period]}]

    if history_years <= 0:
        raise SystemExit(
            f"Invalid history_years={history_years}: must be >= 1."
        )

    non_stub_periods, stub_periods = filter_non_stub_periods(sorted_periods)
    if len(non_stub_periods) < history_years:
        stub_note = (
            f" (excluded {len(stub_periods)} stub period(s): {stub_periods})"
            if stub_periods
            else ""
        )
        raise SystemExit(
            f"Hard reject: Issuer {issuer!r} (CIK {cik10}) has only "
            f"{len(non_stub_periods)} historical 10-K fiscal years on EDGAR"
            f"{stub_note} (< {history_years} required for v1 DCF). "
            f"Company has been listed for less than {history_years} years "
            "(D21)."
        )

    selected_periods = non_stub_periods[:history_years]
    return [
        {**by_period[period][0], "candidates": by_period[period]}
        for period in selected_periods
    ]


# =============================================================================
# Statement identification (FilingSummary.xml)
# =============================================================================

# Shared regex building blocks covering historical EDGAR phrasing variants.
_PREFIX = (
    r"^(?:audited\s+)?"
    r"(?:(?:condensed|combined)\s+)*"
    r"(?:consolidated\s+(?:and\s+combined\s+)?|"
    r"combined\s+(?:and\s+consolidated\s+)?)?"
    r"(?:condensed\s+)?"
)
_MID_CONSOL = r"(?:(?:condensed|consolidated|combined)\s+)*"
_LOSS_TAG = r"(?:\s*\(\s*loss(?:es)?\s*\))?"
_PAREN_TAG = (
    r"(?:\s*\(\s*(?:unaudited|loss(?:es)?|restated|as\s+restated|"
    r"usd\s*\$?|in\s+[^)]+|except\s+[^)]+|continued)\s*\))*"
)
_SUFFIX = (
    rf"{_PAREN_TAG}"
    r"(?:\s*[-–—]\s*.*)?"
    r"(?:\s+(?:for|at|as\s+of|as\s+at)\s+.*)?"
    rf"{_PAREN_TAG}$"
)

STATEMENT_PATTERNS: dict[str, list[re.Pattern]] = {
    # ── Income statement patterns ────────────────────────────────────────────
    "is": [
        # Canonical order: "[Consolidated] Statements/Results of
        # [Consolidated] Operations/Income/Earnings/Loss [and Comprehensive...]"
        re.compile(
            rf"{_PREFIX}"
            r"(?:statements?\s+of\s+|results\s+of\s+)"
            rf"{_MID_CONSOL}"
            r"(?:income|operations|earnings|loss(?:es)?|profit\s+and\s+loss)"
            rf"{_LOSS_TAG}"
            r"(?:\s*,?\s*(?:and\s+)?comprehensive\s+(?:income|loss(?:es)?))?"
            rf"{_SUFFIX}",
            re.I,
        ),
        # Reverse phrasing: "[Consolidated] Income/Earnings Statements".
        re.compile(
            rf"{_PREFIX}"
            r"(?:income|operations|earnings|loss(?:es)?|"
            r"profit\s+and\s+loss)"
            rf"{_LOSS_TAG}\s+statements?"
            rf"{_SUFFIX}",
            re.I,
        ),
    ],
    # ── Balance sheet patterns ───────────────────────────────────────────────
    "bs": [
        # Standard "[Consolidated] Balance Sheet(s)".
        re.compile(
            rf"{_PREFIX}"
            r"(?:statements?\s+of\s+)?"
            rf"{_MID_CONSOL}"
            r"balance\s+sheets?"
            rf"{_SUFFIX}",
            re.I,
        ),
        # Alternative GAAP/IFRS: "Statements of Financial Position /
        # Financial Condition / Assets, Liabilities and Stockholders' Equity".
        re.compile(
            rf"{_PREFIX}"
            r"(?:statements?\s+of\s+)?"
            rf"{_MID_CONSOL}"
            r"(?:financial\s+(?:position|condition)|"
            r"assets,\s+liabilities\s+and\s+"
            r"(?:stockholders|shareholders|shareowners)['’]?s?\s+equity)"
            rf"{_SUFFIX}",
            re.I,
        ),
    ],
    # ── Cash flow statement patterns ─────────────────────────────────────────
    "cf": [
        # Standard "[Consolidated] Statements of [Consolidated] Cash Flow(s)".
        re.compile(
            rf"{_PREFIX}"
            r"statements?\s+of\s+"
            rf"{_MID_CONSOL}"
            r"cash\s+flows?"
            rf"{_SUFFIX}",
            re.I,
        ),
        # Reverse phrasing: "[Consolidated] Cash Flow(s) Statements".
        re.compile(
            rf"{_PREFIX}"
            r"cash\s+flows?\s+statements?"
            rf"{_SUFFIX}",
            re.I,
        ),
    ],
}

# -----------------------------------------------------------------------------
# Disqualification filters
# -----------------------------------------------------------------------------
# Structural disqualifiers are checked across the full ShortName; statement-
# title disqualifiers (equity/capital/standalone OCI) are anchored or checked
# carefully so entity-name suffixes (e.g. "- Equity Residential") do not drop
# valid primary statements.
EXCLUSION_PATTERNS: list[re.Pattern] = [
    re.compile(r"\bparentheticals?\b", re.I),
    re.compile(r"\bnotes?\s+\d+\b", re.I),
    re.compile(r"\bschedules?\b", re.I),
    re.compile(r"\bsegments?\b", re.I),
    re.compile(r"\bsupplemental\b", re.I),
    re.compile(r"\bdiscontinued\b", re.I),
    re.compile(r"\bdetails?\b", re.I),
    re.compile(r"\bchanges\s+in\b", re.I),
    re.compile(
        rf"{_PREFIX}(?:statements?\s+of\s+)?{_MID_CONSOL}"
        r"comprehensive\s+(?:income|loss)",
        re.I,
    ),
    re.compile(
        rf"{_PREFIX}statements?\s+of\s+{_MID_CONSOL}"
        r"(?:(?:stockholders|shareholders|shareowners|owners|members|"
        r"partners)['’]?s?\s+)?(?:equity|capital|deficit)\b",
        re.I,
    ),
    re.compile(
        rf"{_PREFIX}(?:stockholders|shareholders|shareowners)['’]?s?\s+"
        r"equity(?:\s+statements?)?(?:\s|$)",
        re.I,
    ),
]

# Non-statement categories in SEC EDGAR's FilingSummary.xml report bundle.
EXCLUDED_MENU_CATEGORIES: set[str] = {
    "notes",
    "policies",
    "tables",
    "details",
    "cover",
}

# -----------------------------------------------------------------------------
# Content verification baseline lexicons
# -----------------------------------------------------------------------------
CONTENT_ANCHORS: dict[str, list[str]] = {
    "is": [
        "revenue",
        "sales",
        "gross profit",
        "gross margin",
        "operating income",
        "operating profit",
        "operating loss",
        "net income",
        "net earnings",
        "net loss",
    ],
    "bs": [
        "total assets",
        "total liabilities",
        "current assets",
        "current liabilities",
        "stockholders' equity",
        "shareholders' equity",
        "shareowners' equity",
        "total equity",
        "retained earnings",
        "accumulated deficit",
    ],
    "cf": [
        "operating activities",
        "investing activities",
        "financing activities",
        "cash flows from operations",
        "cash provided by operations",
        "cash and cash equivalents",
    ],
}


def pick_statements(
    summary_xml: bytes, required_kinds: list[str] | None = None
) -> dict[str, dict[str, str]]:
    """Map statement kind -> {short_name, html_file} from FilingSummary.xml.

    Parses FilingSummary.xml, evaluates all reports across the requested
    statement categories, applies exclusion filters, scores candidate matches
    by XML metadata and position, and returns the top match per kind.
    """
    if required_kinds is None:
        required_kinds = list(ALL_STATEMENTS)

    try:
        root = ET.fromstring(summary_xml)
    except ET.ParseError as e:
        raise ValueError(f"FilingSummary.xml is not valid XML: {e}") from e

    candidates: dict[str, list[dict]] = {k: [] for k in required_kinds}

    for report in root.iter("Report"):
        short = (report.findtext("ShortName") or "").strip()
        html_file = (report.findtext("HtmlFileName") or "").strip()
        category = (report.findtext("MenuCategory") or "").strip()
        raw_pos = (report.findtext("Position") or "").strip()
        position = int(raw_pos) if raw_pos.isdigit() else 999

        if not short or not html_file:
            continue

        if category.lower() in EXCLUDED_MENU_CATEGORIES:
            continue

        if any(p.search(short) for p in EXCLUSION_PATTERNS):
            continue

        for kind in required_kinds:
            patterns = STATEMENT_PATTERNS.get(kind, [])
            for pattern in patterns:
                if pattern.match(short):
                    score = 100
                    if category.lower() == "statements":
                        score += 50
                    score -= min(position, 40)
                    candidates[kind].append(
                        {
                            "short_name": short,
                            "html_file": html_file,
                            "score": score,
                            "category": category,
                        }
                    )
                    break

    matched: dict[str, dict[str, str]] = {}
    for kind in required_kinds:
        kind_candidates = sorted(
            candidates[kind], key=lambda x: x["score"], reverse=True
        )
        if kind_candidates:
            best = kind_candidates[0]
            matched[kind] = {
                "short_name": best["short_name"],
                "html_file": best["html_file"],
            }

    missing = [k for k in required_kinds if k not in matched]
    if missing:
        named = {k: v["short_name"] for k, v in matched.items()}
        candidates_all = sorted(
            (r.findtext("ShortName") or "").strip()
            for r in root.iter("Report")
            if (r.findtext("ShortName") or "").strip()
        )
        raise ValueError(
            f"could not identify statements {missing} in FilingSummary.xml "
            f"(matched so far: {named}). "
            f"Available ShortNames: {candidates_all}"
        )
    return matched


# -----------------------------------------------------------------------------
# Content verification & stub-table helpers
# -----------------------------------------------------------------------------

_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_MONTHS_ENDED_RE = re.compile(r"\b(\d+)\s+months?\s+ended\b", re.I)


def verify_statement_content(
    html_bytes: bytes, kind: str
) -> tuple[bool, float, list[str]]:
    """Verify downloaded R-file HTML contains canonical financial items.

    Decodes HTML entities, normalizes smart apostrophes, searches for
    canonical financial line-item anchors, and requires >= 2 anchors.
    """
    try:
        raw = html_bytes.decode("utf-8", errors="ignore")
        text = html.unescape(raw).replace("\u2019", "'").lower()
    except Exception:
        return False, 0.0, []

    expected = CONTENT_ANCHORS.get(kind, [])
    if not expected:
        return True, 1.0, []

    found = [anchor for anchor in expected if anchor in text]
    confidence = len(found) / len(expected)
    passed = len(found) >= 2
    return passed, round(confidence, 2), found


def is_stub_statement_html(html_bytes: bytes) -> tuple[bool, str | None]:
    """Detect stub/partial-year period headers (e.g. '6 Months Ended').

    Checks IS/CF R-file header text for '<N> Months Ended' declarations.
    Returns (True, description) only when month counts appear and none is
    >= 11 months (i.e. full annual period absent).
    """
    raw = html_bytes.decode("utf-8", errors="ignore")
    plain = html.unescape(_TAG_STRIP_RE.sub(" ", raw[:8192]))
    matches = [int(m) for m in _MONTHS_ENDED_RE.findall(plain)]
    if matches and max(matches) < 11:
        return True, f"{max(matches)} Months Ended"
    return False, None


# =============================================================================
# Staging and atomic commit helpers
# =============================================================================

def _resolve_primary_doc(
    cik_dir: str, acc_dir: str, primary: str | None, accession: str
) -> str:
    """Resolve primary HTML filename from index.json when omitted in feed."""
    if primary:
        return primary
    index_url = ARCHIVE_BASE.format(cik_dir=cik_dir, acc=acc_dir)
    index = get_json(index_url + "index.json")
    for item in index.get("directory", {}).get("item", []):
        if item.get("type") != "text/html":
            continue
        name = item.get("name", "")
        if name.endswith((".htm", ".html")):
            return name
    raise ValueError(
        f"could not determine primary 10-K document for {accession}"
    )


def prepare_filing_bundle(
    cik10: str,
    cik_dir: str,
    filing: dict,
    issuer: str,
    tickers: list[str],
    statement_kinds: list[str] | None = None,
    reject_stubs: bool = True,
) -> dict:
    """Download and verify one annual filing bundle completely in memory.

    Tries `filing['candidates']` in priority order so non-financial or
    incomplete 10-K/A amendments fall back to the underlying 10-K. Performs
    all downloads and safety checks in memory without writing to disk.
    """
    if statement_kinds is None:
        statement_kinds = list(ALL_STATEMENTS)

    candidates = filing.get("candidates") or [filing]
    report_date = filing["report_date"]
    last_err: Exception | None = None

    for c_idx, candidate in enumerate(candidates):
        accession = candidate["accession"]
        acc_dir = accession.replace("-", "")
        filing_date = candidate["filing_date"]
        form_label = candidate["form"]
        summary_url = (
            ARCHIVE_BASE.format(cik_dir=cik_dir, acc=acc_dir)
            + "FilingSummary.xml"
        )

        try:
            statements = pick_statements(
                _download(summary_url), statement_kinds
            )
            primary = _resolve_primary_doc(
                cik_dir, acc_dir, candidate.get("primary_document"), accession
            )
            primary_url = (
                ARCHIVE_BASE.format(cik_dir=cik_dir, acc=acc_dir) + primary
            )
            body = _download(primary_url)

            stem = f"{cik10}_{report_date}"
            htm_files: dict[str, bytes] = {f"{stem}_10k.htm": body}
            statements_meta: dict[str, dict] = {}

            for kind in statement_kinds:
                src = statements[kind]["html_file"]
                out_name = f"{stem}_10k_{kind}.htm"
                target_url = (
                    ARCHIVE_BASE.format(cik_dir=cik_dir, acc=acc_dir) + src
                )
                data = _download(target_url)

                if reject_stubs and kind in ("is", "cf"):
                    is_stub, stub_desc = is_stub_statement_html(data)
                    if is_stub:
                        raise ValueError(
                            f"Stub period detected ({stub_desc}) in "
                            f"{kind} ({src}) for {report_date} (D28)."
                        )

                passed, confidence, found_anchors = verify_statement_content(
                    data, kind
                )
                if not passed:
                    raise ValueError(
                        f"Safety check failed for {kind} ({src}) in "
                        f"FY {report_date}: insufficient financial anchors "
                        f"found (matched: {found_anchors})."
                    )

                htm_files[out_name] = data
                statements_meta[kind] = {
                    "source_html_file": src,
                    "short_name": statements[kind]["short_name"],
                    "local_file": out_name,
                    "source_url": target_url,
                    "sha256": sha256(data).hexdigest(),
                    "bytes": len(data),
                    "confidence": confidence,
                    "matched_anchors": found_anchors,
                }

            meta = {
                "cik": cik10,
                "issuer": issuer,
                "tickers": tickers,
                "form": form_label,
                "filing_date": filing_date,
                "report_date": report_date,
                "accession": accession,
                "primary_document": primary,
                "source_url": primary_url,
                "sha256": sha256(body).hexdigest(),
                "bytes": len(body),
                "statements": statements_meta,
                "downloaded_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
            return {
                "stem": stem,
                "filing": candidate,
                "files": htm_files,
                "meta": meta,
            }
        except urllib.error.HTTPError as e:
            if e.code == 404 and c_idx + 1 < len(candidates):
                last_err = e
                print(
                    f"    notice   : {form_label} ({accession}) returned 404;"
                    " falling back to prior filing..."
                )
                continue
            if e.code == 404:
                raise SystemExit(
                    f"HTTP 404 retrieving bundle for FY {report_date} "
                    f"({form_label} {accession}): {e}"
                ) from e
            raise
        except ValueError as e:
            last_err = e
            if c_idx + 1 < len(candidates):
                print(
                    f"    notice   : {form_label} ({accession}) unusable "
                    f"({e}); falling back to prior filing..."
                )
                continue
            raise SystemExit(
                f"Failed FY {report_date} ({form_label} {accession}): {e}"
            ) from e

    raise SystemExit(
        f"Could not ingest FY {report_date} from any candidate filing: "
        f"{last_err}"
    )


def commit_prepared_bundles(
    bundles: list[dict], out_dir: Path = OUT_DIR
) -> list[Path]:
    """Write all verified filing bundles atomically into `out_dir`.

    Stages all files in a temporary directory inside `out_dir` first, then
    renames them into place via `os.replace`. If an existing manifest on
    disk matches the same accession (e.g. single-statement `--stmt` refresh),
    existing sibling statement metadata entries are preserved.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_paths: list[Path] = []

    with tempfile.TemporaryDirectory(dir=out_dir) as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        staged: list[tuple[Path, Path]] = []

        for bundle in bundles:
            stem = bundle["stem"]
            meta = dict(bundle["meta"])
            meta_dest = out_dir / f"{stem}_10k.json"

            # Preserve sibling statements when refreshing one --stmt on the
            # same accession number.
            if meta_dest.is_file():
                try:
                    existing = json.loads(meta_dest.read_text(encoding="utf-8"))
                    if existing.get("accession") == meta["accession"]:
                        merged_stmts = dict(existing.get("statements", {}))
                        merged_stmts.update(meta["statements"])
                        meta["statements"] = merged_stmts
                except (OSError, json.JSONDecodeError):
                    pass

            for filename, raw_bytes in bundle["files"].items():
                tmp_file = tmp_dir / filename
                tmp_file.write_bytes(raw_bytes)
                staged.append((tmp_file, out_dir / filename))

            meta_name = f"{stem}_10k.json"
            tmp_meta = tmp_dir / meta_name
            meta_text = json.dumps(meta, indent=4, sort_keys=False) + "\n"
            tmp_meta.write_text(meta_text, encoding="utf-8")
            staged.append((tmp_meta, meta_dest))
            meta_paths.append(meta_dest)

        for src_path, dest_path in staged:
            os.replace(src_path, dest_path)

    return meta_paths


# =============================================================================
# Main execution pipeline
# =============================================================================

def main(argv: list[str] | None = None) -> None:
    """Ingest 10-K bundles and statements from SEC EDGAR.

    Supports bulk 10-year historical set ingestion (default, all-or-nothing)
    as well as single-statement / single-year debug modes.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Download 10-K filings and financial statement R-files from EDGAR."
        )
    )
    parser.add_argument("cik", help="Company CIK (e.g. 0000789019 or 789019)")
    parser.add_argument(
        "--single",
        action="store_true",
        help="Preserve legacy mode: ingest only the single newest fiscal year",
    )
    parser.add_argument(
        "--year",
        type=str,
        default=None,
        help="Ingest only a specific fiscal year (YYYY) for testing/debugging",
    )
    parser.add_argument(
        "--stmt",
        choices=list(ALL_STATEMENTS),
        default=None,
        help=(
            "Ingest only a single financial statement (is | bs | cf) "
            "for testing/debugging"
        ),
    )

    args = parser.parse_args(argv)

    if args.single and args.year is not None:
        parser.error("--single and --year cannot be combined")
    if args.year is not None and not re.fullmatch(r"\d{4}", args.year):
        parser.error(
            f"--year must be a 4-digit year (YYYY), got {args.year!r}"
        )

    cik_arg = args.cik.strip().removeprefix("CIK").removesuffix(".json")
    if not cik_arg.isdigit():
        raise SystemExit(f"CIK must be digits, got: {args.cik!r}")
    cik_int = int(cik_arg)
    cik10 = f"{cik_int:010d}"
    cik_dir = str(cik_int)

    # ── 1) Fetch submissions (paginating only as far as needed) ──────────────
    # Fetch up to HISTORY_YEARS + 2 periods so stub-gap detection has a prior
    # period to validate the 10th year when available.
    min_periods = (
        1 if args.single else (None if args.year else HISTORY_YEARS + 2)
    )
    sub, filings = fetch_all_submissions(
        cik10, min_periods=min_periods, target_year=args.year
    )
    issuer = sub.get("name", "<unknown>")
    tickers = sub.get("tickers", [])

    print(f"issuer       : {issuer}")
    print(f"tickers      : {', '.join(tickers) or '(none)'}")
    print(f"CIK          : {cik10}")

    # ── 2) Group filings by period and select target 10-Ks ───────────────────
    by_period = group_10k_filings(filings)
    selected = select_filings(
        by_period=by_period,
        history_years=HISTORY_YEARS,
        single=args.single,
        target_year=args.year,
        issuer=issuer,
        cik10=cik10,
    )

    is_single_mode = bool(args.single or args.year)
    mode_label = (
        f"single fiscal year ({selected[0]['report_date']})"
        if is_single_mode
        else f"{len(selected)}-year historical set"
    )
    stmt_label = args.stmt if args.stmt else "is, bs, cf"
    print(f"mode         : {mode_label} [statements: {stmt_label}]")
    print("-" * 60)

    statement_kinds = [args.stmt] if args.stmt else list(ALL_STATEMENTS)

    # ── 3) Download and verify all filings in memory first (no partial disk) ─
    prepared_bundles: list[dict] = []
    for idx, filing in enumerate(selected, start=1):
        r_date = filing["report_date"]
        f_date = filing["filing_date"]
        form_name = filing["form"]
        acc = filing["accession"]
        print(
            f"[{idx}/{len(selected)}] Fetching FY {r_date} "
            f"({form_name} filed {f_date}, {acc})..."
        )
        bundle = prepare_filing_bundle(
            cik10=cik10,
            cik_dir=cik_dir,
            filing=filing,
            issuer=issuer,
            tickers=tickers,
            statement_kinds=statement_kinds,
            reject_stubs=not is_single_mode,
        )
        prepared_bundles.append(bundle)

    # ── 4) Commit all verified bundles atomically to disk ────────────────────
    meta_paths = commit_prepared_bundles(prepared_bundles, OUT_DIR)
    for bundle, meta_path in zip(prepared_bundles, meta_paths):
        for kind, s_meta in bundle["meta"]["statements"].items():
            out_path = OUT_DIR / s_meta["local_file"]
            print(
                f"    saved {kind:<3s}: {out_path}  "
                f"({s_meta['bytes']:,} bytes) "
                f"[confidence: {s_meta['confidence']:.2f}]"
            )
        print(f"    manifest : {meta_path}")

    print("-" * 60)
    print(
        f"Successfully ingested {len(prepared_bundles)} annual report "
        f"bundle(s) into {OUT_DIR}"
    )


if __name__ == "__main__":
    main()
