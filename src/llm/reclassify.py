# Copyright 2026 Ulrico Luigi Nava
# SPDX-License-Identifier: Apache-2.0

"""Assigns the numerical values to each item of the mapped files.

The mapped files under /data/mapped do not contain the numerical values for
the financial items, they only link the original name that the company used
for each financial item to the canonical name.

This module works in the following way:

    1. Iterates through the 10y of mapped statements
    2. For each year, extracts a dictionary of {"order": value} from the .htm
       R-files.
    3. Assigns a new "value" key to each block of the mapped file
    4. Lands a reclassified file for each mapped file in /data/reclassified
       which has the same exact structure of the mapped file plus one "value"
       key for each block that contains the numerical value

Key insight:

    I decided to index by "order" and not by "tag". Reason: the tag is repeated
    in some statements, meanwhile, "order", both here and in convert.py, is
    the exact enumeration of the .htm rows that contain a tag. This way,
    the match is perfect.

Usage:

    uv run reclassify.py
"""

from pathlib import Path

import re
import json

from bs4 import BeautifulSoup

# =============================================================================
# Paths and constants
# =============================================================================

ROOT = Path(__file__).resolve().parents[2]

MAPPED_DIR = ROOT / "data" / "mapped"
RECLASSIFIED_DIR = ROOT / "data" / "reclassified"
Path(RECLASSIFIED_DIR).mkdir(parents=True, exist_ok=True)
HTM_DIR = ROOT / "data" / "10k"

STATEMENTS = {"is", "bs", "cf"}


# -----------------------------------------------------------------------------
# Regex bundle to extract values from .htm files
# -----------------------------------------------------------------------------

# Needed to see which rows have a tag.
_TAG_RE = re.compile(r"Show\.showAR\(\s*this\s*,\s*'([^']+)'")

# Matches the actual value in the row.
_VALUE_RE = re.compile(
    r"""\s*[-+]?\s*[$£€]?\s*[-+]?\s*(?:\(\s*[$£€]?\s*\d[\d,.\s]*%?\s*\)|\d[\d,.\s]*%?)\s*""",
    re.VERBOSE
)
                       
# A whitespace character lxml decodes from entities such as &#160; .
_WS_RE = re.compile(r"[\s\xa0]+")

def _clean(text: str) -> str:
    """Collapses all whitespaces to single spaces, trim ends."""
    return _WS_RE.sub(" ", text).strip()


# -----------------------------------------------------------------------------
# Parser settings
# -----------------------------------------------------------------------------

# Same as convert.py.
PARSER = "lxml"
ENCODING = "utf-8"


# =============================================================================
# Input check logic
# =============================================================================

def check_mapped(path: Path = MAPPED_DIR) -> bool:
    # ── Check that we have 30 files ──────────────────────────────────────────
    files = [f for f in path.iterdir() if f.is_file()]
    if len(files) != 30:
        raise ValueError(f"Expected 30 mapped files, found {len(files)}.")
    
    # ── Check naming convention ──────────────────────────────────────────────
    # Initialize empty dict to divide the file names per year.
    by_year = {}
    
    for f in files:
        parts = f.stem.split("_")
        if len(parts) != 3:
            raise ValueError(f"Invalid file name: {f.name}.")
        
        cik, date, stmt = parts

        # The keys of the dict will be tuples containing cik and date.
        key = (cik, date)

        # Add the key to the dict.
        if key not in by_year:
            by_year[key] = set()
        by_year[key].add(stmt)
        
    # ── Check that the dict contains 3 stmts per year ────────────────────────
    year_count = 0
    for (cik, date), stmts in by_year.items():
        if stmts != STATEMENTS:
            raise ValueError(f"Invalid statements for {cik} ({date}): got {stmts}")
        
        year_count += 1
    
    if year_count != 10:
        raise ValueError(f"Expected 10 years got {year_count}")
    
    return True


def find_htm(cik: str, report_date: str, stmt: str) -> Path:
    """Locates the statement's .htm file under HTM_DIR."""
    path = HTM_DIR / f"{cik.zfill(10)}_{report_date}_10k_{stmt}.htm"
    
    if not path.is_file():
        raise FileNotFoundError(path)
    
    return path


# =============================================================================
# Htm extraction helpers
# =============================================================================

def soup(path: Path) -> BeautifulSoup:
    """Parses the .htm file into a BeautifulSoup tree."""
    return BeautifulSoup(path.read_text(encoding=ENCODING), PARSER)


def main_table(soup: BeautifulSoup):  # NOTE: Brittle.
    """The statement's table.

    Looks at the .htm file and finds the first <table class="report"> table.
    This table contains the whole statement in the .htm file, everything past this
    table is just boilerplate or footnotes.
    """
    table = soup.find("table", class_=["report"])  # finds 1° table with class "report"
        
    if table is None:
        raise ValueError("no <table> found in file")
    
    return table


def rows(table) -> list:
    """Returns every row of the table."""
    return table.find_all("tr", recursive=False)


def cells(row) -> list:
    """Returns a row's cells as a list of BeautifulSoup elements."""
    return row.find_all(["td", "th"], recursive=False)


def tag_of(cells) -> str:  # NOTE: Brittle.
    """Returns the tag of the row if present."""
    for cell in cells:
        m = _TAG_RE.search(str(cell))  # search raw htm
        if m:
            return m.group(1)  # return first captured group
        
    return ""


# =============================================================================
# Value extraction logic
# =============================================================================

def rows_with_tag(row_list: list) -> list:
    """Extracts the rows with a tag from a list of rows."""
    rows_with_tag = []
    
    for row in row_list:
        
        # Skip the rows without a tag.
        if not tag_of(cells(row)):
            continue

        rows_with_tag.append(row)
    
    return rows_with_tag

    
def row_value(cells: list) -> float | None:
    """In a given row, finds the right cell and extracts the value."""
    for cell in cells[1:]:  # start from the second cell because cell 0 is always the tag
        text = _clean(cell.get_text(" "))
        match = _VALUE_RE.fullmatch(text)
        
        if not match: continue

        value = float(re.sub(r"[^0-9.]", "", text))  # strip $ , ( ) -> bare number

        # Parentheses (or a leading dash) mean negative on these filings.
        return -abs(value) if ("(" in text or "-" in text) else value
    
    return None


def extract_values(table) -> dict:
    """returns a dict of {"order": value} for each tagged row in the table."""
    values = {
        order: row_value(cells(row))
        for order, row
        in enumerate(rows_with_tag(rows(table)), start=1)
    }

    return values


# =============================================================================
# Main reclassification logic
# =============================================================================

def reclassify_one(mapped_file: Path) -> Path:
    """Reclassifies one mapped file (same blocks + "value")"""
    cik, date, stmt = mapped_file.stem.split("_", 2)
    blocks = json.loads(mapped_file.read_text())
    values = extract_values(main_table(soup(find_htm(cik, date, stmt))))
    
    # Add the "value" key to each block of the mapped file, indexing by the order.
    for block in blocks:
        block["value"] = values.get(block["order"])
        
    # Land the file in data/reclassified.
    RECLASSIFIED_DIR.mkdir(parents=True, exist_ok=True)
    out = RECLASSIFIED_DIR / mapped_file.name
    out.write_text(json.dumps(blocks, indent=2) + "\n")
    
    return out
    
    
def main() -> None:
    """Iterates through the 30 files in data/mapped and reclassifies all of them."""
    check_mapped(MAPPED_DIR)
    for mapped_file in sorted(MAPPED_DIR.glob("*.json")):
        print(mapped_file.name, "--->", reclassify_one(mapped_file).name)


if __name__ == "__main__":
    main()