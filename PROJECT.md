# PROJECT — Decision Log

Decisions only. **D#** = closed and frozen. **O#** = open. The one line under each item is the *motivation*. Pipeline mechanics, schema details and contribution rules live in **README.md** and **CONTRIBUTING.md** and are deliberately not repeated here.

## Closed decisions

- **D1 -- Terminal value: alpha-blended Gordon growth + exit multiple.**
  Motivation: a pure Gordon or pure exit value lets one assumption dominate the valuation; blending keeps neither block decisive on its own.

- **D2 -- EDGAR filings: R-files over companyfacts.**
  Motivation: R-files are more difficult to fetch and impose the use of regexes, but they preserve the original financial items names attributed from the company.

- **D3 -- Monte Carlo with correlated draws (Cholesky), exactly 10,000 iterations per scenario.**
  Motivation: correlation reflects real economic co-movement (margin, capex, growth). 10,000 draws looks like a reasonable number.

- **D4 -- Correlations between DCF inputs: hardcoded named constants (Cholesky) in v1 -- not fitted, not user-tunable.**
  Motivation: learning a covariance matrix from a 10-ticker universe is not statistically defensible; constants are honest, documented and changeable in one place.

- **D5 -- Scenario DCF (pessimistic / base / optimistic)** produces an explicit point estimate per named scenario; **the MC run** produces the full distribution.
  Motivation: named scenarios stay individually auditable ("what does pessimistic mean?"); the MC covers the space between them.

- **D6 -- History depth: 10 fiscal years where available, below 10 usable years -> hard reject** with the reason surfaced.
  Motivation: the DCF is trained on the issuer's own trajectory -- 10 years is the floor for a stable margin/capex/growth pattern.

- **D7 -- Full provenance on every assumption:** `source` in {estimated, user, llm, heuristic}, `seed`, `range`, `confidence`, `model`, `field`.
  Motivation: without provenance a number cannot be audited; every assumption must be traceable back to where it came from.

- **D8 -- LLM reclassification is the core of the project and is mandatory in every run.**
  Motivation: mapping iXBRL onto the canonical schema is where the project creates value and where it can fail; a fallback would be a permanent low-quality path hiding that failure.

- **D9 -- Hard-reject rules, non-negotiable:** g >= WACC; shares <= 0; negative revenue or COGS (non-financial); any key not in the frozen schema (anti-hallucination gate).
  Motivation: a DCF run on impossible inputs yields a plausible-looking wrong number; a reject with a reason beats a silent pass.

- **D10 -- Non-canonical items map into a first-class `Other` bucket; never a failure, never silently dropped.**
  Motivation: the schema is intentionally narrower than a full filing; the only honest place for the rest is a visible `Other` line, and reconciliation still forces the total to balance.

- **D11 -- History depth: 10 fiscal years where available and 5 projected in the future, below 10 usable years -> hard reject.**
  Motivation: the DCF is trained on the issuer's own trajectory -- 10 years is the floor for a stable margin/capex/growth pattern.

- **D12 -- Scenario realism filter (core feature):** contradictory draws are discarded *before* any DCF evaluation (not merely penalized) -- e.g. a decreasing profit margin co-occurring with a capex spike in the same year; a set of named, hardcoded rules with visible rejection counts on every run.
  Motivation: an MC that evaluates impossible scenarios wastes draws and flattens the tails; rejecting them up front keeps every evaluated draw economically coherent.

- **D13 -- Share count: diluted shares outstanding, as reported.**
  Motivation: DCF value is per-share value; diluted is the conservative, comparable choice and what the market prices.

- **D14 -- v1 LLM runtime: local Ollama only, behind a thin model-agnostic client (OpenAI-compatible protocol); default model class qwen3.8:27b; no cloud APIs.**
  Motivation: local inference is the point -- reproducible, offline, cheap; 30b-class is enough for constrained classification against a fixed schema; the thin client keeps the model swappable.

- **D15 -- CLI only for v1:** single entry point with `parse` / `run` / `report` subcommands.
  Motivation: a CLI is testable, scriptable and needs no server process; a web UI would add attack surface and maintenance for no v1 value.

- **D16 -- Flat JSON files, no database in v1** (`data/{ticker}/fiscal-{YYYY}.json`).
  Motivation: at 10 tickers x 10 years a file layout is the simplest store that supports diff and audit; a DB earns its complexity only after that.

- **D17 -- Deterministic by default:** `--seed` honored; all stochastic behavior seeded.
  Motivation: a research tool must produce identical output for identical input + seed or results cannot be compared across versions.

- **D18 -- License: Apache 2.0; model weights are not redistributed; only prompts + pipeline code are licensed.**
  Motivation: Apache is permissive-but-attributed, matches the research-tool spirit and keeps the file-header convention auditable; redistributing weights would collide with model licenses.

- **D19 -- Fiscal-year policy: stub periods are ignored; the valued period is the last completed fiscal year; partial years are excluded, v1.**
  Motivation: a stub period is not a real year -- valuing on it skews every annualized assumption; trailing-12-month as-of the last completed FY is the only clean basis (also closes non-standard calendar ends).

- **D20 -- US issuers only, v1.** Ticker must be a US issuer with statements on SEC EDGAR (XBRL); non-US listings are hard-rejected.
  Motivation: XBRL tagging quality, GAAP vocabulary and filing format are the reclassification stage's whole assumption; non-US issuers would force a second schema.

## Open decisions (default in force until settled)

- **O1 -- Beta source: ticker-computed (10y beta) vs industry prior.**
- **O2 -- Cost of debt: calculate or fetch from Damodoran.**
