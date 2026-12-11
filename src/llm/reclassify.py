# Copyright 2026 Ulrico Luigi Nava
# SPDX-License-Identifier: Apache-2.0

"""Assigns the numerical values for each item of the mapped files.

The mapped files under /data/mapped do not contain the numerical values for
the financial items, they only link the original name that the company used
for each financial item to the canonical name.

This module works in the following way:

    1. Iterates through all the 10y of mapped files
    2. For each statement, looks into the relative R-file under /data/10k
    3. Recognizes the measurement unit (Millions, Thousands, etc.)
    4. Converts everything to USD units
    5. Extracts the real values for each financial item
    6. Recognizes the sign
    6. Performs the aggregations if multiple items were mapped to the same
       canonical name in the mapped file
    7. Lands a reclassified file for each mapped file in /data/reclassified
       which has the same exact structure of the mapped file plus one "number"
       key for each block that contains the numerical value
       
Usage:

    uv run reclassify.py
"""

from pathlib import Path


# =============================================================================
# Paths and constants
# =============================================================================

ROOT = Path(__file__).resolve().parents[2]

MAPPED_DIR = ROOT / "data" / "mapped"
RECLASSIFIED_DIR = ROOT / "data" / "reclassified"

STATEMENTS = ("is", "bs", "cf")
INPUT_KEYS = ("id", "stmt", "order", "level", "label", "tag", "has_value", "target", "transform", "reason")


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
        
    # ── Check that the dict contains 3 stmts per year ────────────────────
    year_count = 0
    for (cik, date), stmts in by_year.items():
        if stmts != STATEMENTS:
            raise ValueError(f"Invalid statements for {cik} ({date}): got {stmts}")
        
        year_count += 1
    
    if year_count != 10:
        raise ValueError(f"Expected 10 years got {year_count}")
    
    return True
