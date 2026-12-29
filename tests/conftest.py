from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from slotwatch.models import ParseResult
from slotwatch.parse import parse_games
from slotwatch.site import Site, Tab

FIXTURES = Path(__file__).parent / "fixtures"

# The day the base fixture was captured.
CAPTURE_DAY = dt.date(2026, 7, 26)

# Sun 08/02, Intermediate - Court 1, 4:00 pm - 7:30 pm
TARGET_GAME_ID = "16212"

# A throwaway site profile. Uses the reserved .invalid TLD so a bug that escapes the
# HTTP mocks fails to resolve instead of reaching a real host.
SITE = Site(
    api_url="https://booking.invalid/API/portal",
    book_url="https://booking.invalid/openplay/VB",
    tabs={
        "primary": Tab("primary", "Sunday sessions", gym_id=50, day="sunday"),
        "secondary": Tab("secondary", "Friday sessions", gym_id=51, day="friday"),
    },
    user_agent="slotwatch-test/0.1",
)


def parse(text: str, tab: str = "") -> ParseResult:
    """A fixture's rows, every one of them claimed by a single tab."""
    return parse_games(json.loads(text), [Tab(tab, tab)])


@pytest.fixture
def site() -> Site:
    return SITE


@pytest.fixture
def load():
    def _load(name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    return _load
