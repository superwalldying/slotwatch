"""Parser tests - the encoded contract for the site's listing API."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pytest

from slotwatch.models import Availability
from slotwatch.parse import parse_games
from slotwatch.site import Tab

from .conftest import SITE, TARGET_GAME_ID, parse

EVERYTHING = [Tab("all", "all")]


def row(**changes) -> dict:
    base = {
        "lngGameID": 16854, "Fee": 16, "Gym": "Central Gym", "GymID": 50,
        "Date": "01/08/2027", "Time": "7:30 pm - 10:00 pm", "Level": "Advanced",
        "Status": None, "GameStatusAbbr": None, "Reserved": 21, "Max": 21,
    }
    return {**base, **changes}


def one(**changes):
    return parse_games({"result": [row(**changes)]}, EVERYTHING)


# --------------------------------------------------------------------------
# A real response from the site
# --------------------------------------------------------------------------


def test_the_real_capture_parses_clean(load):
    result = parse(load("api_capture.json"))

    assert len(result.slots) == 16
    assert result.anomalies == ()
    assert result.is_empty_state is False


def test_a_real_row_is_read_exactly(load):
    slots = {s.game_id: s for s in parse(load("api_capture.json"), tab="beacon").slots}
    slot = slots["16855"]

    assert slot.date_raw == "Fri 01/08"
    assert slot.date == dt.date(2027, 1, 8)
    assert slot.gym == "Central Gym"
    assert slot.level == "Advanced Intermediate"
    assert slot.time_raw == "7:30 pm - 10:00 pm"
    assert slot.starts_at == dt.datetime(2027, 1, 8, 19, 30)
    assert slot.ends_at == dt.datetime(2027, 1, 8, 22, 0)
    assert slot.fee == Decimal("16.00")
    assert slot.availability is Availability.LIMITED
    assert slot.spaces_left == 7  # 21 places, 14 reserved
    assert slot.status == ""
    assert slots["16854"].availability is Availability.SOLD_OUT


def test_the_converted_capture_keeps_its_shape(load):
    result = parse(load("primary_live.json"))
    counts = {a: sum(s.availability is a for s in result.slots) for a in Availability}
    target = next(s for s in result.slots if s.game_id == TARGET_GAME_ID)

    assert counts[Availability.SOLD_OUT] == 17
    assert counts[Availability.LIMITED] == 7
    assert target.date_raw == "Sun 08/02"
    assert target.level == "Intermediate - Court 1"
    assert target.time_raw == "4:00 pm - 7:30 pm"


# --------------------------------------------------------------------------
# Tabs: one response, sorted into venues here
# --------------------------------------------------------------------------


def test_tabs_pick_rows_by_gym_and_day():
    listing = {"result": [
        row(lngGameID=1),
        row(lngGameID=2, GymID=51),
        row(lngGameID=3, Date="01/10/2027"),  # a Sunday
    ]}
    tabs = [Tab("fri", "Fri", gym_id=50, day="friday"), Tab("sun", "Sun", day="sunday")]

    result = parse_games(listing, tabs)

    assert [(s.game_id, s.tab) for s in result.slots] == [("1", "fri"), ("3", "sun")]
    assert result.anomalies == ()


def test_a_listing_with_nothing_for_our_tabs_is_the_empty_state(load):
    listing = json.loads(load("api_capture.json"))

    result = parse_games(listing, [SITE.tabs["primary"]])  # Sundays; it lists only Fridays

    assert result.is_empty_state is True
    assert result.anomalies == ()


def test_an_unreadable_date_is_reported_not_dropped():
    """The tab filters on weekday, so the row could otherwise vanish without a word."""
    result = parse_games(
        {"result": [row(Date="soon")]}, [Tab("fri", "Fri", gym_id=50, day="friday")]
    )

    assert [s.date for s in result.slots] == [None]
    assert "unparseable date" in result.anomalies[0]


# --------------------------------------------------------------------------
# Availability
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reserved, expected, left",
    [
        (21, Availability.SOLD_OUT, 0),
        (20, Availability.LIMITED, 1),
        (0, Availability.LIMITED, 21),
        (23, Availability.SOLD_OUT, 0),  # overbooked by the office
        ("lots", Availability.UNKNOWN, None),
    ],
)
def test_availability_is_places_minus_reservations(reserved, expected, left):
    slot = one(Reserved=reserved).slots[0]

    assert (slot.availability, slot.spaces_left) == (expected, left)


def test_unreadable_availability_is_reported_and_never_bookable():
    result = one(Reserved="lots")

    assert result.slots[0].availability.is_bookable is False
    assert "unreadable availability" in result.anomalies[0]


@pytest.mark.parametrize("field", ["Status", "GameStatusAbbr"])
def test_a_status_from_the_site_is_kept(field):
    assert one(**{field: "Cancelled"}).slots[0].status == "Cancelled"


# --------------------------------------------------------------------------
# Breakage must be loud, never silently empty
# --------------------------------------------------------------------------


def test_an_empty_listing_is_zero_slots_not_an_error(load):
    result = parse(load("primary_empty.json"))

    assert result.is_empty_state is True
    assert result.slots == ()
    assert result.anomalies == ()


def test_drift_reports_anomalies_and_still_returns_the_good_rows(load):
    result = parse(load("layout_changed.json"))

    assert any("missing ['Level']" in a for a in result.anomalies)
    assert any("unparseable fee 'TBD'" in a for a in result.anomalies)
    assert len(result.slots) == 23  # the incomplete row is skipped, not guessed at
    assert result.is_empty_state is False


@pytest.mark.parametrize("payload", [None, [], {}, {"result": None}, {"result": {"1": {}}}])
def test_an_unexpected_shape_is_an_anomaly_not_an_empty_listing(payload):
    result = parse_games(payload, EVERYTHING)

    assert result.is_empty_state is False
    assert result.anomalies


@pytest.mark.parametrize("bad", ["a string", None, row(lngGameID="x1"), row(Max=None)])
def test_a_row_that_cannot_be_trusted_is_skipped_and_reported(bad):
    result = parse_games({"result": [bad, row(lngGameID=7)]}, EVERYTHING)

    assert [s.game_id for s in result.slots] == ["7"]
    assert len(result.anomalies) == 1


def test_the_large_capture_parses(load):
    result = parse(load("archived_110_rows.json"))

    assert len(result.slots) == 110
    assert len({s.game_id for s in result.slots}) == 110
