"""Watch-rule tests. Rules are data, which is what lets Phase 2 add slash commands
without touching the poller."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest

from slotwatch.config import load_config
from slotwatch.models import Availability, Event, EventType, Slot, WatchRule
from slotwatch.rules import filter_events, matches, rules_from_config


def slot(**overrides) -> Slot:
    base = dict(
        game_id="16212",
        date_raw="Sun 08/02",
        date=dt.date(2026, 8, 2),
        gym="Central Gym",
        level="Intermediate - Court 1",
        time_raw="4:00 pm - 7:30 pm",
        fee=Decimal("16.00"),
        availability=Availability.LIMITED,
        spaces_left=2,
        radio_disabled=False,
        tab="primary",
    )
    return Slot(**{**base, **overrides})


TARGET_RULE = WatchRule(
    name="Sunday Intermediate Court 1 late block",
    gym="Central Gym",
    level="Intermediate - Court 1",
    time="4:00 pm - 7:30 pm",
)


# --------------------------------------------------------------------------
# Field matching
# --------------------------------------------------------------------------


def test_exact_rule_matches_the_target_slot():
    assert matches(TARGET_RULE, slot()) is True


@pytest.mark.parametrize(
    "slot_field,value",
    [
        ("level", "Intermediate - Court 2"),
        ("time_raw", "12:00 pm - 3:30 pm"),
        ("gym", "East Gym"),
    ],
)
def test_exact_rule_rejects_a_differing_field(slot_field, value):
    assert matches(TARGET_RULE, slot(**{slot_field: value})) is False


def test_matching_is_case_and_whitespace_insensitive():
    rule = WatchRule(name="r", level="  intermediate - COURT 1 ")

    assert matches(rule, slot()) is True


def test_unset_fields_are_wildcards():
    assert matches(WatchRule(name="everything"), slot()) is True
    assert matches(WatchRule(name="everything"), slot(level="Beginner - Court 2")) is True


def test_any_is_an_explicit_wildcard():
    assert matches(WatchRule(name="r", date="any", level="any"), slot()) is True


def test_disabled_rule_never_matches():
    assert matches(WatchRule(name="off", enabled=False), slot()) is False


# --------------------------------------------------------------------------
# Regex matching - the broader companion rule
# --------------------------------------------------------------------------


def test_regex_rule_spans_both_courts():
    rule = WatchRule(name="either court", level=r"Intermediate - Court [12]", match="regex")

    assert matches(rule, slot(level="Intermediate - Court 1")) is True
    assert matches(rule, slot(level="Intermediate - Court 2")) is True
    assert matches(rule, slot(level="Beginner - Court 1")) is False


def test_regex_is_a_search_not_a_full_match():
    rule = WatchRule(name="any intermediate", level="Intermediate", match="regex")

    assert matches(rule, slot()) is True


def test_invalid_regex_does_not_explode():
    rule = WatchRule(name="bad", level="Court [", match="regex")

    assert matches(rule, slot()) is False


# --------------------------------------------------------------------------
# Date and weekday
# --------------------------------------------------------------------------


def test_iso_date_matches_exactly():
    assert matches(WatchRule(name="r", date="2026-08-02"), slot()) is True
    assert matches(WatchRule(name="r", date="2026-08-09"), slot()) is False


def test_weekday_rule():
    assert matches(WatchRule(name="r", weekday="sunday"), slot()) is True
    assert matches(WatchRule(name="r", weekday="friday"), slot()) is False


def test_date_rule_against_unparseable_slot_date_fails_closed():
    """A slot whose date we couldn't read must not satisfy a date-specific rule."""
    assert matches(WatchRule(name="r", date="2026-08-02"), slot(date=None)) is False
    assert matches(WatchRule(name="r", weekday="sunday"), slot(date=None)) is False


# --------------------------------------------------------------------------
# Event filtering
# --------------------------------------------------------------------------


def test_matching_event_is_kept_and_tagged_with_the_rule_name():
    event = Event(type=EventType.REOPENED, slot=slot())

    kept = filter_events([event], [TARGET_RULE])

    assert len(kept) == 1
    assert kept[0].rule_name == TARGET_RULE.name


def test_non_matching_event_is_dropped():
    event = Event(type=EventType.NEW_SLOT, slot=slot(level="Beginner - Court 1"))

    assert filter_events([event], [TARGET_RULE]) == []


def test_rule_can_opt_out_of_a_trigger():
    reopen_only = WatchRule(
        name="reopen only",
        level="Intermediate - Court 1",
        triggers=frozenset({EventType.REOPENED}),
    )
    new_slot = Event(type=EventType.NEW_SLOT, slot=slot())
    reopened = Event(type=EventType.REOPENED, slot=slot())

    kept = filter_events([new_slot, reopened], [reopen_only])

    assert [e.type for e in kept] == [EventType.REOPENED]


def test_health_events_bypass_rules_entirely():
    """A broken scraper must reach you even if no watch rule matches anything."""
    health = Event(type=EventType.HEALTH, message="layout changed")

    assert filter_events([health], []) == [health]
    assert filter_events([health], [TARGET_RULE]) == [health]


def test_event_matched_by_two_rules_is_emitted_once():
    broad = WatchRule(name="broad", level="Intermediate", match="regex")
    event = Event(type=EventType.REOPENED, slot=slot())

    kept = filter_events([event], [TARGET_RULE, broad])

    assert len(kept) == 1
    assert kept[0].rule_name == TARGET_RULE.name  # first match wins


def test_no_rules_means_no_slot_pings():
    event = Event(type=EventType.REOPENED, slot=slot())

    assert filter_events([event], []) == []


# --------------------------------------------------------------------------
# Building rules from config
# --------------------------------------------------------------------------


def test_rules_from_config_reads_the_seeded_rule():
    rules = rules_from_config(
        [
            {
                "name": "Sunday Intermediate Court 1 late block",
                "gym": "Central Gym",
                "level": "Intermediate - Court 1",
                "time": "4:00 pm - 7:30 pm",
                "date": "any",
                "triggers": ["new_slot", "reopened"],
            }
        ]
    )

    assert len(rules) == 1
    rule = rules[0]
    assert rule.name == "Sunday Intermediate Court 1 late block"
    assert rule.level == "Intermediate - Court 1"
    assert rule.triggers == frozenset({EventType.NEW_SLOT, EventType.REOPENED})
    assert rule.enabled is True


def test_rules_from_config_defaults_triggers():
    rules = rules_from_config([{"name": "bare"}])

    assert rules[0].triggers == frozenset({EventType.NEW_SLOT, EventType.REOPENED})


def test_rules_from_config_rejects_unknown_trigger():
    with pytest.raises(ValueError, match="unknown trigger"):
        rules_from_config([{"name": "bad", "triggers": ["sold_out"]}])


def test_rules_from_config_requires_a_name():
    with pytest.raises(ValueError, match="name"):
        rules_from_config([{"level": "Beginner"}])


# --------------------------------------------------------------------------
# Tab scoping - more robust than matching venue text
# --------------------------------------------------------------------------


def test_rule_restricted_to_a_tab_ignores_other_tabs():
    rule = WatchRule(name="beacon only", tab="beacon")

    assert matches(rule, slot(tab="beacon")) is True
    assert matches(rule, slot(tab="primary")) is False


def test_rule_without_a_tab_matches_any_tab():
    rule = WatchRule(name="anywhere")

    assert matches(rule, slot(tab="beacon")) is True
    assert matches(rule, slot(tab="primary")) is True


def test_tab_is_matched_exactly_even_in_regex_mode():
    """tab is our own key, not site text, so it must never be treated as a pattern."""
    rule = WatchRule(name="r", tab="prim", level="Intermediate", match="regex")

    assert matches(rule, slot(tab="primary")) is False


def test_tab_scoping_survives_inconsistent_venue_formatting():
    """The real venues are 'Brandeis H.S.' and 'Beacon HS' - matching those exactly is a
    trap, which is why rules target the tab instead."""
    rule = WatchRule(name="beacon", tab="beacon", triggers=frozenset({EventType.NEW_SLOT}))
    event = Event(type=EventType.NEW_SLOT, slot=slot(tab="beacon", gym="Beacon HS"))

    assert filter_events([event], [rule])[0].rule_name == "beacon"


def test_rules_from_config_reads_the_tab_key():
    rules = rules_from_config([{"name": "b", "tab": "beacon", "triggers": ["new_slot"]}])

    assert rules[0].tab == "beacon"
    assert rules[0].triggers == frozenset({EventType.NEW_SLOT})


# --------------------------------------------------------------------------
# The shipped rules, against a batch drop
# --------------------------------------------------------------------------
#
# TEMPORARY, paired with the DROP WATCH rule in rules.yaml - delete both together once
# the 2026-12 batch has landed and the narrow rules name the new series' real strings.
#
# Every other rule in that file matches `level` and `time` as exact full strings, which
# is right for a known series and wrong across a season boundary: a batch at a new time,
# on a different court, or under a renamed level matches nothing and is dropped before
# the notifier sees it. A quiet channel then means "nothing dropped" and "the strings
# moved" at once. These pin the guarantee that it cannot.


def shipped_rules():
    return load_config(Path(__file__).resolve().parents[1] / "rules.yaml").rules


@pytest.mark.parametrize(
    "description, changes",
    [
        ("today's series, unchanged", {}),
        ("the block moved half an hour", {"time_raw": "4:30 pm - 8:00 pm"}),
        ("court 2 only", {"level": "Intermediate - Court 2"}),
        ("the level was renamed", {"level": "Intermediate/Advanced - Court 1"}),
        ("a new Beacon date", {"tab": "beacon", "level": "Advanced", "gym": "Beacon HS"}),
    ],
)
def test_shipped_rules_claim_any_new_slot_during_the_drop_window(description, changes):
    events = filter_events(
        [Event(type=EventType.NEW_SLOT, slot=slot(**changes))], shipped_rules()
    )

    assert len(events) == 1, description


@pytest.mark.parametrize(
    "event_type", [EventType.NEW_SLOT, EventType.LISTED, EventType.REOPENED]
)
def test_beacon_advanced_intermediate_is_not_watched(event_type):
    """The Beacon batch of 2026-12-21 landed as "Advanced" and "Advanced Intermediate"
    rows. Only Advanced is wanted, and the catch-all was the only rule claiming the
    other, so it is scoped to the Sunday tab, whose batch is still to come."""
    events = filter_events(
        [
            Event(
                type=event_type,
                slot=slot(tab="beacon", level="Advanced Intermediate", gym="Beacon HS"),
            )
        ],
        shipped_rules(),
    )

    assert events == []


def test_the_drop_watch_rule_does_not_also_claim_every_cancellation():
    """`reopened` is left off it deliberately. The narrow rules already cover the
    cancellations worth hearing about, and a catch-all on `reopened` would put every
    court in the channel - which is how a channel gets muted."""
    events = filter_events(
        [
            Event(
                type=EventType.REOPENED,
                slot=slot(level="Intermediate - Court 2", tab="primary"),
            )
        ],
        shipped_rules(),
    )

    assert events == []
