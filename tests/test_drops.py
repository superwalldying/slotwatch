"""Batch drops and opening lifetimes.

Both drops on record were published the same way: every new row listed as full, then
opened later - 2026-10-13 listed at 15:30 and opened ~16:00; the 10-14 Sunday batch was
listed overnight. These tests pin the three things built around that:

* a row first seen full is a LISTED event, the heads-up that a release is coming;
* such a row opening within RELEASE_WINDOW is announced as NEW_SLOT (a release), so the
  wide drop-watch rule - which listens for `new_slot` alone - still hears it;
* every opening's lifetime is recorded, which is the evidence for whether spots go in
  seconds (another bot) or minutes (other people).
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from slotwatch.diff import diff
from slotwatch.models import Availability, EventType, ParseResult, WatchRule
from slotwatch.parse import parse_table
from slotwatch.rules import filter_events
from slotwatch.state import (
    RELEASE_WINDOW,
    State,
    is_release,
    load,
    merge,
    record,
    save,
)

from .conftest import CAPTURE_DAY, TARGET_GAME_ID

T0 = dt.datetime(2026, 7, 26, 19, 30, tzinfo=dt.UTC)  # 15:30 EDT - the batch is listed
T1 = T0 + dt.timedelta(minutes=30)  # 16:00 - it opens
T2 = T1 + dt.timedelta(minutes=4)  # 16:04 - it is gone

DROP_WATCH = WatchRule(
    name="DROP WATCH",
    triggers=frozenset({EventType.NEW_SLOT, EventType.LISTED}),
)
NARROW = WatchRule(
    name="narrow",
    level="Intermediate - Court 1",
    triggers=frozenset({EventType.NEW_SLOT, EventType.REOPENED}),
)


@pytest.fixture
def live(load):
    return parse_table(load("primary_live.html"), today=CAPTURE_DAY, tab="primary")


@pytest.fixture
def reopened(load):
    return parse_table(load("primary_reopened.html"), today=CAPTURE_DAY, tab="primary")


@pytest.fixture
def warm(live):
    return record(State(), live, now=T0 - dt.timedelta(hours=1))


def with_new_row(result: ParseResult, availability: Availability, *, game_id="99999"):
    """The observation plus one never-seen row in the given state."""
    template = result.slots[0]
    row = dataclasses.replace(
        template,
        game_id=game_id,
        form_value=f"{game_id}#24#16.0",
        date_raw="Sun 08/30",
        date=dt.date(2026, 8, 30),
        level="Intermediate - Court 1",
        availability=availability,
        spaces_left=0 if availability is Availability.SOLD_OUT else None,
        radio_disabled=not availability.is_bookable,
    )
    return ParseResult(slots=result.slots + (row,))


# --------------------------------------------------------------------------
# Listing: the heads-up
# --------------------------------------------------------------------------


def test_a_row_listed_full_is_a_listed_event(warm, live):
    events = diff(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)

    assert [(e.type, e.slot.game_id) for e in events] == [(EventType.LISTED, "99999")]


def test_listed_reaches_only_rules_that_ask_for_it(warm, live):
    events = diff(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)

    assert filter_events(events, [NARROW]) == []
    assert [e.rule_name for e in filter_events(events, [DROP_WATCH])] == ["DROP WATCH"]


def test_a_cold_start_lists_nothing(live):
    """The first poll ever cannot tell a fresh listing from one that has sat there for
    weeks, so it stays as silent about listings as about everything else."""
    assert diff(State(), with_new_row(live, Availability.SOLD_OUT), now=T0) == []


def test_a_listing_is_remembered_for_the_release_window(warm, live):
    state = record(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)

    assert "99999" in state.listed
    assert is_release(state, "99999", now=T1)
    assert not is_release(state, "99999", now=T0 + RELEASE_WINDOW + dt.timedelta(minutes=1))


# --------------------------------------------------------------------------
# Release: listed full, then opened (the 2026-10-13 sequence)
# --------------------------------------------------------------------------


def test_the_opening_of_a_listed_row_is_a_release(warm, live):
    listed = record(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)

    events = diff(listed, with_new_row(live, Availability.OPEN), now=T1)

    assert [(e.type, e.previous) for e in events] == [
        (EventType.NEW_SLOT, Availability.SOLD_OUT)
    ]


def test_the_drop_watch_rule_hears_a_release(warm, live):
    """The point of announcing a release as NEW_SLOT: the wide rule listens for nothing
    else, and the narrow rules' exact strings are what a new season is likeliest to
    change."""
    listed = record(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)
    events = diff(listed, with_new_row(live, Availability.OPEN), now=T1)

    assert [e.rule_name for e in filter_events(events, [DROP_WATCH])] == ["DROP WATCH"]


def test_after_the_release_window_an_opening_is_a_cancellation(warm, live):
    listed = record(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)
    later = T0 + RELEASE_WINDOW + dt.timedelta(hours=1)

    events = diff(listed, with_new_row(live, Availability.OPEN), now=later)

    assert [e.type for e in events] == [EventType.REOPENED]


def test_a_known_row_reopening_is_still_a_cancellation(warm, reopened):
    """Rows that were never listed under watch are untouched by any of this."""
    events = diff(warm, reopened, now=T1)

    assert [(e.type, e.slot.game_id) for e in events] == [
        (EventType.REOPENED, TARGET_GAME_ID)
    ]


def test_a_row_opening_from_an_unreadable_state_is_announced(warm, live):
    """A release published under a string the parser has not met reads as UNKNOWN (and
    is flagged as an anomaly). The moment it opens must still be announced - "never ping
    on a string we don't grasp" is about the row's state now, not what it was."""
    seen = record(warm, with_new_row(live, Availability.UNKNOWN), now=T0)
    later = T0 + RELEASE_WINDOW + dt.timedelta(hours=1)

    release = diff(seen, with_new_row(live, Availability.OPEN), now=T1)
    cancellation = diff(seen, with_new_row(live, Availability.OPEN), now=later)

    assert [(e.type, e.previous) for e in release] == [
        (EventType.NEW_SLOT, Availability.UNKNOWN)
    ]
    assert [(e.type, e.previous) for e in cancellation] == [
        (EventType.REOPENED, Availability.UNKNOWN)
    ]


# --------------------------------------------------------------------------
# Lifetimes: how fast do spots go?
# --------------------------------------------------------------------------


def test_an_opening_that_fills_leaves_one_lifetime(warm, live, reopened):
    """sold out -> open -> sold out, through the real fixture pair."""
    opened = record(warm, reopened, now=T1)
    assert TARGET_GAME_ID in opened.openings

    filled = record(opened, live, now=T2)

    assert TARGET_GAME_ID not in filled.openings
    assert filled.lifetimes == [
        {
            "tab": "primary",
            "opened": T1.isoformat(),
            "last_open": T1.isoformat(),
            "listed": None,
            "game_id": TARGET_GAME_ID,
            "gone_by": T2.isoformat(),
        }
    ]


def test_last_open_tracks_every_poll_that_still_saw_it(warm, live, reopened):
    later = T1 + dt.timedelta(seconds=30)
    state = record(record(warm, reopened, now=T1), reopened, now=later)

    assert state.openings[TARGET_GAME_ID]["last_open"] == later.isoformat()
    assert state.openings[TARGET_GAME_ID]["opened"] == T1.isoformat()


def test_a_release_lifetime_carries_when_it_was_listed(warm, live):
    state = record(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)
    state = record(state, with_new_row(live, Availability.OPEN), now=T1)
    state = record(state, with_new_row(live, Availability.SOLD_OUT), now=T2)

    (lifetime,) = state.lifetimes
    assert lifetime["listed"] == T0.isoformat()
    assert lifetime["opened"] == T1.isoformat()
    assert lifetime["gone_by"] == T2.isoformat()
    assert "99999" not in state.listed


def test_a_cold_start_tracks_no_openings(reopened):
    """Rows already open on the first poll have no known start; timing them from there
    would understate how long they really lasted."""
    state = record(State(), reopened, now=T1)

    assert state.openings == {}
    assert state.listed == {}


def test_an_opening_that_leaves_the_listing_is_not_counted_as_taken(warm, live, reopened):
    """Ageing off the rolling window is not someone booking it."""
    state = record(warm, reopened, now=T1)
    without = ParseResult(slots=tuple(s for s in live.slots if s.game_id != TARGET_GAME_ID))

    state = record(state, without, now=T2)

    assert state.openings == {}
    assert state.lifetimes == []


def test_an_empty_read_leaves_openings_alone(warm, reopened):
    state = record(warm, reopened, now=T1)

    assert record(state, ParseResult(is_empty_state=True), now=T2).openings == state.openings


def test_lifetimes_are_pruned_after_sixty_days(warm, live, reopened):
    state = record(record(warm, reopened, now=T1), live, now=T2)
    much_later = T2 + dt.timedelta(days=61)

    state = record(state, live, now=much_later)

    assert state.lifetimes == []


# --------------------------------------------------------------------------
# Persistence and the concurrent-write merge
# --------------------------------------------------------------------------


def test_the_new_fields_survive_a_save_load_cycle(tmp_path, warm, live, reopened):
    state = record(warm, with_new_row(live, Availability.SOLD_OUT), now=T0)
    state = record(state, reopened, now=T1)
    path = tmp_path / "seen.json"

    save(path, state)
    loaded = load(path)

    assert loaded.listed == state.listed
    assert loaded.openings == state.openings
    assert loaded.lifetimes == state.lifetimes


def test_a_state_file_from_before_tracking_loads_empty(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text('{"seeded": true, "slots": {"1": "open"}}', encoding="utf-8")

    loaded = load(path)

    assert (loaded.listed, loaded.openings, loaded.lifetimes) == ({}, {}, [])


def lifetime(game_id: str, opened: dt.datetime) -> dict:
    return {"game_id": game_id, "tab": "primary", "listed": None,
            "opened": opened.isoformat(), "last_open": opened.isoformat(),
            "gone_by": (opened + dt.timedelta(minutes=1)).isoformat()}


def test_merge_unions_lifetimes_without_duplicating_shared_ones():
    shared = lifetime("1", T0)
    mine = State(lifetimes=[shared, lifetime("2", T1)])
    theirs = State(lifetimes=[shared, lifetime("3", T2)])

    merged = merge(mine, theirs)

    assert sorted(e["game_id"] for e in merged.lifetimes) == ["1", "2", "3"]


def test_merge_keeps_the_earliest_listing():
    """The release window runs from first sighting, which a run that merely noticed the
    row later must not push back."""
    merged = merge(State(listed={"1": T1.isoformat()}), State(listed={"1": T0.isoformat()}))

    assert merged.listed == {"1": T0.isoformat()}


def test_merge_does_not_resurrect_an_opening_the_other_run_saw_fill():
    still_open = {"tab": "primary", "opened": T1.isoformat(),
                  "last_open": T1.isoformat(), "listed": None}
    filled = {**still_open, "game_id": "1", "gone_by": T2.isoformat()}

    merged = merge(State(openings={"1": still_open}), State(lifetimes=[filled]))

    assert merged.openings == {}
    assert merged.lifetimes == [filled]
