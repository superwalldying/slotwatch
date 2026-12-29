"""Derive test-fixture variants from the base listing.

Base fixtures, not to be hand-edited:

  api_capture.json        a real response from the site's API, 2026-12-28, 16 rows, with
                          the venue names and ids anonymised
  primary_live.json       24 rows, mixed availability, and
  archived_110_rows.json  110 rows: both captured from the old site in 2026-07 and
                          converted to the new API's shape, keeping every id, date, level,
                          time and price. "Yes" (open, no count given) became 12 spaces
  primary_empty.json      a listing with nothing in it

The state *transitions* we need to test cannot be captured from the live site - you would
wait days for a real cancellation - so they are derived here instead. Regenerate with:

    python tests/fixtures/make_variants.py
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

HERE = Path(__file__).parent
BASE = HERE / "primary_live.json"

# The originally requested slot: 08/02, Intermediate - Court 1, 4:00 pm - 7:30 pm.
TARGET_GAME_ID = 16212


def _listing() -> dict:
    return json.loads(BASE.read_text(encoding="utf-8"))


def _open(row: dict, spaces: int) -> None:
    row["Reserved"] = row["Max"] - spaces


def make_reopened() -> dict:
    """The core signal: a sold-out slot frees up from a cancellation."""
    listing = _listing()
    row = next(r for r in listing["result"] if r["lngGameID"] == TARGET_GAME_ID)
    _open(row, 2)
    return listing


def make_new_date() -> dict:
    """A new date enters the listing, bookable, with fresh game ids."""
    listing = _listing()
    rows = listing["result"]
    block = [copy.deepcopy(r) for r in rows if r["Date"] == rows[-1]["Date"]]
    for offset, row in enumerate(block):
        row["lngGameID"] = 16270 + offset
        row["Date"] = "08/23/2026"
        _open(row, 12)
    rows.extend(block)
    return listing


def make_layout_changed() -> dict:
    """The API drifts: one row loses a field, another gets a price that isn't one.

    Must surface as a HEALTH anomaly, never as a silently-empty slot list.
    """
    listing = _listing()
    del listing["result"][0]["Level"]
    listing["result"][1]["Fee"] = "TBD"
    return listing


VARIANTS = {
    "primary_reopened.json": make_reopened,
    "primary_new_date.json": make_new_date,
    "layout_changed.json": make_layout_changed,
}


def main() -> None:
    for name, build in VARIANTS.items():
        text = json.dumps(build(), indent=1, ensure_ascii=False) + "\n"
        (HERE / name).write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {name}")


if __name__ == "__main__":
    main()
