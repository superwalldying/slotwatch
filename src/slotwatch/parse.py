"""Turn the site's listing into Slots. Pure: decoded JSON in, ParseResult out.

Design rules:

* Skip rows we can't fully trust, and say so, instead of emitting a Slot with guesses in it.
* An empty listing is zero slots, NOT a failure. Conflating those two is the one bug that
  would make the bot fail silently forever.
* A row no configured tab claims is another venue's business: dropped without comment.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

from .models import Availability, ParseResult, Slot
from .site import Tab

REQUIRED_FIELDS = ("lngGameID", "Date", "Time", "Level", "Gym", "Reserved", "Max")

# "4:00 pm - 7:30 pm", and the near-misses worth tolerating: en/em dashes, "to", a
# missing meridiem on the opening half ("9:00 - 12:00 pm"), and "a.m."-style periods.
_TIME_RANGE_RE = re.compile(
    r"(?P<sh>\d{1,2})(?::(?P<sm>\d{2}))?\s*(?:(?P<sap>[ap])\.?\s*m\.?)?"
    r"\s*(?:-|–|—|to)\s*"
    r"(?P<eh>\d{1,2})(?::(?P<em>\d{2}))?\s*(?P<eap>[ap])\.?\s*m\.?",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _clock(hour: str, minute: str | None, meridiem: str | None) -> dt.time | None:
    value, minutes = int(hour), int(minute or 0)
    if not 1 <= value <= 12 or minutes > 59:
        return None
    half = (meridiem or "").casefold()
    if half == "a":
        value = 0 if value == 12 else value
    elif half == "p":
        value = 12 if value == 12 else value + 12
    else:
        return None
    return dt.time(value, minutes)


def parse_time_range(text: str) -> tuple[dt.time | None, dt.time | None]:
    """Split "4:00 pm - 7:30 pm" into its two ends.

    Used only to tell whether a session is already over, so anything unreadable yields
    (None, None) and the slot is treated as still live. That direction is deliberate:
    suppressing an alert means silence, and silence hiding a real opening is the exact
    failure this bot exists to prevent. See models.Slot.ends_at.
    """
    match = _TIME_RANGE_RE.search(normalize(text))
    if not match:
        return None, None

    closing = match.group("eap")
    end = _clock(match.group("eh"), match.group("em"), closing)
    opening = match.group("sap")
    if opening:
        return _clock(match.group("sh"), match.group("sm"), opening), end

    # "9:00 - 12:00 pm": an unqualified opening half borrows the closing meridiem, but
    # only if that reads forwards. Borrowing blindly turns 9am-12pm into 9pm-12pm, an
    # inverted range that ends_at would then mistake for an overnight block.
    start = _clock(match.group("sh"), match.group("sm"), closing)
    if start is not None and end is not None and start >= end:
        flipped = _clock(match.group("sh"), match.group("sm"),
                         "a" if closing.casefold() == "p" else "p")
        if flipped is not None and flipped < end:
            start = flipped
    return start, end


def _availability(reserved: Any, capacity: Any) -> tuple[Availability, int | None]:
    """Spaces left, worked out the way the site's own page does: Max minus Reserved.

    Reserved does not seem to count a checkout that is still unpaid (tested 2026-12-28).
    """
    try:
        left = int(capacity) - int(reserved)
    except (TypeError, ValueError):
        # Never bookable: we refuse to ping on numbers we don't understand.
        return Availability.UNKNOWN, None
    return (Availability.LIMITED, left) if left > 0 else (Availability.SOLD_OUT, 0)


def _date(text: Any) -> dt.date | None:
    try:
        return dt.datetime.strptime(str(text).strip(), "%m/%d/%Y").date()
    except ValueError:
        return None


def _fee(value: Any) -> Decimal | None:
    try:
        fee = Decimal(str(value))
    except InvalidOperation:
        return None
    return fee.quantize(Decimal("0.01")) if fee.is_finite() else None


def _slot(row: dict, tab: str, date: dt.date | None, anomalies: list[str]) -> Slot:
    game_id = str(row["lngGameID"])

    if date is None:
        anomalies.append(f"row {game_id} has unparseable date {row['Date']!r}")

    time_raw = normalize(str(row["Time"]))
    start_time, end_time = parse_time_range(time_raw)
    if end_time is None:
        # Flagged like an unparseable date or fee: the bot can still alert on this row,
        # it just can no longer tell when the session is over.
        anomalies.append(f"row {game_id} has unparseable time {time_raw!r}")

    fee = _fee(row.get("Fee"))
    if fee is None:
        anomalies.append(f"row {game_id} has unparseable fee {row.get('Fee')!r}")

    availability, spaces_left = _availability(row["Reserved"], row["Max"])
    if availability is Availability.UNKNOWN:
        anomalies.append(
            f"row {game_id} has unreadable availability {row['Reserved']!r}/{row['Max']!r}"
        )

    return Slot(
        game_id=game_id,
        date_raw=date.strftime("%a %m/%d") if date else normalize(str(row["Date"])),
        date=date,
        gym=normalize(str(row["Gym"])),
        level=normalize(str(row["Level"])),
        time_raw=time_raw,
        fee=fee,
        availability=availability,
        spaces_left=spaces_left,
        tab=tab,
        start_time=start_time,
        end_time=end_time,
        status=normalize(str(row.get("Status") or row.get("GameStatusAbbr") or "")),
    )


def parse_games(payload: Any, tabs: Iterable[Tab]) -> ParseResult:
    """Slots for the rows `tabs` claim, first match winning, in the site's own order."""
    rows = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return ParseResult(anomalies=("the listing is not in the expected shape",))

    tabs = tuple(tabs)
    slots: list[Slot] = []
    anomalies: list[str] = []

    for row in rows:
        if not isinstance(row, dict) or any(row.get(k) is None for k in REQUIRED_FIELDS):
            ident = row.get("lngGameID") if isinstance(row, dict) else None
            missing = (
                [k for k in REQUIRED_FIELDS if row.get(k) is None]
                if isinstance(row, dict) else "everything"
            )
            anomalies.append(f"row {ident} is missing {missing}; skipped")
            continue
        if not str(row["lngGameID"]).isdigit():
            anomalies.append(f"row with unusable id {row['lngGameID']!r}; skipped")
            continue

        date = _date(row["Date"])
        tab = next((t for t in tabs if t.claims(row.get("GymID"), date)), None)
        if tab is not None:
            slots.append(_slot(row, tab.key, date, anomalies))

    return ParseResult(
        slots=tuple(slots),
        is_empty_state=not slots and not anomalies,
        anomalies=tuple(anomalies),
    )
