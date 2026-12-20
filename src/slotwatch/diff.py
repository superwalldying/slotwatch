"""The heart of the bot: what changed, and is any of it worth a ping?

Keyed on the site's own stable game_id, so reformatting the page can't fake a change.
Pure functions over (state, observation) - which is what lets us test a Sold Out ->
available transition without waiting days for a real cancellation.
"""

from __future__ import annotations

import datetime as dt

from .models import Availability, Event, EventType, ParseResult
from .state import State, _parse_ts, is_release

DEFAULT_COOLDOWN = dt.timedelta(hours=6)
DEFAULT_HEALTH_COOLDOWN = dt.timedelta(hours=12)
DEFAULT_FAILURE_THRESHOLD = 3

# Keep a health message readable rather than dumping 24 row-level complaints.
_MAX_REPORTED_ANOMALIES = 5


def has_ended(slot, now_local: dt.datetime | None) -> bool:
    """Whether this session is already over, in the venue's own wall-clock time.

    Fails open in three ways - no local clock supplied, an unparseable date, an
    unparseable time - because suppression here means silence, and silence that hides a
    real opening is the one failure this bot exists to prevent. We stay quiet only when
    certain the session is done.

    Measured against the session's *end*, not its start: a spot freed thirty minutes
    into a three-hour block is still worth taking.
    """
    if now_local is None:
        return False
    ends = slot.ends_at
    return ends is not None and ends <= now_local


def diff(
    state: State,
    result: ParseResult,
    *,
    now: dt.datetime,
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
    now_local: dt.datetime | None = None,
) -> list[Event]:
    """Events worth acting on. `now_local` is naive wall-clock time at the venue, and
    is what lets a finished session be told apart from an upcoming one."""
    events: list[Event] = []

    reasons: list[str] = []
    if result.anomalies:
        shown = list(result.anomalies[:_MAX_REPORTED_ANOMALIES])
        if len(result.anomalies) > _MAX_REPORTED_ANOMALIES:
            shown.append(f"(+{len(result.anomalies) - _MAX_REPORTED_ANOMALIES} more)")
        reasons.append("; ".join(shown))
    if result.is_empty_state and state.slots:
        reasons.append(
            f"tab dropped from {len(state.slots)} known slots to the empty-state notice"
        )
    if state.failure_streak >= failure_threshold:
        reasons.append(f"{state.failure_streak} consecutive fetch failures")
    if reasons:
        events.append(Event(type=EventType.HEALTH, message=" | ".join(reasons)))

    # The first successful poll only seeds memory. Pinging here would fire on all 24
    # currently-listed rows, most of which are old news.
    if state.is_cold:
        return events

    for slot in result.slots:
        # The site keeps same-day sessions listed, so a cancellation can free a spot in
        # a block that has already finished. Nothing about that is actionable, and a
        # ping you cannot act on is how you learn to ignore the ones you can.
        # Deliberately not filtered out of the observation itself: state.record still
        # sees the row, so it is not mistaken for having aged off the rolling window.
        if has_ended(slot, now_local):
            continue

        previous = state.slots.get(slot.game_id)

        if previous is None:
            if slot.availability.is_bookable:
                events.append(Event(type=EventType.NEW_SLOT, slot=slot))
            elif slot.availability is Availability.SOLD_OUT:
                # Unseen and already full. Once that was "not news"; it is how both
                # drops on record were published, so it is the warning that a release
                # is coming. Rules opt in with the `listed` trigger.
                events.append(Event(type=EventType.LISTED, slot=slot))
            continue

        if not slot.availability.is_bookable:
            continue
        before = _availability(previous)
        if before is None or before.is_bookable:
            continue

        if is_release(state, slot.game_id, now=now):
            # Listed full, now open, inside RELEASE_WINDOW: the batch is being released.
            # Announced as a new slot, because that is what it is to anyone watching for
            # a drop - and the wide drop-watch rule listens for `new_slot` alone, so as
            # `reopened` the release would reach only the narrow rules, whose exact
            # strings are the thing most likely to have changed across a new season.
            events.append(Event(type=EventType.NEW_SLOT, slot=slot, previous=before))
        else:
            # The signal you actually want: a cancellation freed a spot. Counted from
            # any unbookable state, not just Sold Out, so a release published under a
            # string the parser has not met (UNKNOWN, already flagged as an anomaly)
            # still announces the moment it opens.
            events.append(Event(type=EventType.REOPENED, slot=slot, previous=before))

    return events


def _availability(value: str) -> Availability | None:
    try:
        return Availability(value)
    except ValueError:
        return None


def suppress_recent(
    events: list[Event],
    state: State,
    *,
    now: dt.datetime,
    cooldown: dt.timedelta = DEFAULT_COOLDOWN,
    health_cooldown: dt.timedelta | None = None,
) -> list[Event]:
    """Drop events already announced inside their cooldown.

    Without this, a slot flapping Sold Out <-> Yes would ping on every single poll,
    and a persistent scraper break would ping all day.
    """
    health_window = health_cooldown if health_cooldown is not None else cooldown
    kept: list[Event] = []

    for event in events:
        window = health_window if event.type is EventType.HEALTH else cooldown
        last = state.notified.get(event.dedup_key)
        if last is None:
            kept.append(event)
            continue
        previous = _parse_ts(last)
        if previous is None or now - previous >= window:
            kept.append(event)

    return kept
