"""Durable memory across runs, plus the pure transforms over it.

State is what makes the bot correct rather than merely functional: without it every
restart would either re-ping everything or miss the one opening you cared about.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from .models import Availability, Event, ParseResult

STATE_VERSION = 1

# Keep the file bounded without losing anything that still matters.
NOTIFIED_RETENTION = dt.timedelta(days=30)

# A row first seen full that opens within this long is a *release* - the venue
# publishing a batch as sold out and opening it later - rather than a cancellation.
# Both drops on record did this: 2026-10-13 listed at 15:30 and opened ~16:00, and the
# 10-14 Sunday batch was listed overnight with two rows opening at 10:57. 48 hours
# allows for a batch listed one day and opened the next; a cancellation inside that
# span is rare, and announcing one as a release costs nothing.
RELEASE_WINDOW = dt.timedelta(hours=48)

# How long finished openings are kept, and a hard cap so a busy season cannot grow
# the committed file without bound.
LIFETIME_RETENTION = dt.timedelta(days=60)
LIFETIME_CAP = 500

# Longer than any date stays listed, so a slot is never auto-checked-out twice.
CHECKOUT_RETENTION = dt.timedelta(days=180)


@dataclass(frozen=True)
class DayState:
    """Per-day polling tally behind the start/end-of-day heartbeat.

    Kept in the same file as the rest of state so one commit persists everything and
    one merge resolves everything. `polls` is what the end-of-day report is measured
    against - see config.expected_polls for the other half of that comparison.
    """

    date: str | None = None  # local ISO date being tracked; None when no day is open
    polls: int = 0  # polling attempts made, whether or not the fetch succeeded
    failures: int = 0  # of those, attempts whose fetch failed
    alerts: int = 0  # notifications actually delivered
    started: bool = False  # start-of-day heartbeat delivered
    ended: bool = False  # end-of-day heartbeat delivered

    @property
    def is_open(self) -> bool:
        return self.date is not None and self.started and not self.ended


@dataclass(frozen=True)
class State:
    version: int = STATE_VERSION
    seeded: bool = False  # False only before the very first successful poll
    slots: dict[str, str] = field(default_factory=dict)  # game_id -> availability
    notified: dict[str, str] = field(default_factory=dict)  # dedup_key -> ISO ts
    failure_streak: int = 0
    day: DayState = field(default_factory=DayState)
    # game_id -> ISO ts of first sighting, for rows first seen full and not yet open.
    # What tells a release apart from a cancellation; see RELEASE_WINDOW.
    listed: dict[str, str] = field(default_factory=dict)
    # game_id -> {tab, opened, last_open, listed}: rows currently open, from the poll
    # that first saw them open. Only openings actually watched begin here, so a row
    # that was already open when tracking started has no entry - its start is unknown.
    openings: dict[str, dict] = field(default_factory=dict)
    # Finished openings: the same fields plus gone_by, the first poll that saw the row
    # full again. The answer to "how fast do spots go" - which decides whether polling
    # faster or booking automatically is worth anything.
    lifetimes: list[dict] = field(default_factory=list)
    # game_id -> ISO ts of the auto-checkout that ordered it. The time and nothing more:
    # this file is committed to a public repo, so what was paid and how it went stay out.
    checkouts: dict[str, str] = field(default_factory=dict)

    @property
    def is_cold(self) -> bool:
        return not self.seeded


def is_release(state: State, game_id: str, *, now: dt.datetime) -> bool:
    """Whether a row opening now is a batch being released rather than a cancellation."""
    first_seen = _parse_ts(state.listed.get(game_id, ""))
    return first_seen is not None and now - first_seen <= RELEASE_WINDOW


def _bookable(value: str | None) -> bool:
    try:
        return value is not None and Availability(value).is_bookable
    except ValueError:
        return False


def record(state: State, result: ParseResult, *, now: dt.datetime) -> State:
    """Fold an observation into state. Marks the bot seeded, so run #1 stays silent.

    A degraded or empty read never erases memory - only a clean, populated page is
    trusted to define the full current set. That asymmetry is deliberate: forgetting
    a slot would turn its reappearance into a false "new slot" ping.
    """
    if not result.slots:
        return replace(state, seeded=True, failure_streak=0)

    observed = {slot.game_id: str(slot.availability) for slot in result.slots}
    # With anomalies present, some rows were skipped - merge so they aren't forgotten.
    slots = {**state.slots, **observed} if result.anomalies else observed
    listed, openings, lifetimes = _track_openings(state, result, now=now)
    return replace(
        state, seeded=True, slots=slots, failure_streak=0,
        listed=listed, openings=openings, lifetimes=lifetimes,
    )


def _track_openings(
    state: State, result: ParseResult, *, now: dt.datetime
) -> tuple[dict[str, str], dict[str, dict], list[dict]]:
    """Advance listed/openings/lifetimes by one observation. Pure.

    Only transitions actually seen start an opening. A cold start knows nothing about
    when the current rows were listed or opened, so it records nothing here.
    """
    listed = dict(state.listed)
    openings = {key: dict(value) for key, value in state.openings.items()}
    lifetimes = list(state.lifetimes)
    stamp = now.isoformat()

    if not state.is_cold:
        for slot in result.slots:
            key = slot.game_id
            previous = state.slots.get(key)
            bookable = slot.availability.is_bookable

            if bookable:
                if key in openings:
                    openings[key]["last_open"] = stamp
                elif previous is None or not _bookable(previous):
                    release = previous is not None and is_release(state, key, now=now)
                    openings[key] = {
                        "tab": slot.tab,
                        "opened": stamp,
                        "last_open": stamp,
                        "listed": listed.get(key) if release else None,
                    }
                listed.pop(key, None)
            elif previous is None:
                listed[key] = stamp
            elif key in openings and slot.availability is Availability.SOLD_OUT:
                lifetimes.append({**openings.pop(key), "game_id": key, "gone_by": stamp})

        if not result.anomalies:
            # A clean page is the full listing: an opening that is no longer on it aged
            # off the window or was withdrawn, which is not the same as being taken.
            present = {slot.game_id for slot in result.slots}
            openings = {k: v for k, v in openings.items() if k in present}

    listed = {
        key: ts for key, ts in listed.items()
        if (first := _parse_ts(ts)) is not None and now - first <= RELEASE_WINDOW
    }
    return listed, openings, _prune_lifetimes(lifetimes, now=now)


def _prune_lifetimes(lifetimes: list[dict], *, now: dt.datetime) -> list[dict]:
    cutoff = now - LIFETIME_RETENTION
    kept = [
        entry for entry in lifetimes
        if (gone := _parse_ts(str(entry.get("gone_by", "")))) is None or gone >= cutoff
    ]
    return kept[-LIFETIME_CAP:]


def record_failure(state: State) -> State:
    return replace(state, failure_streak=state.failure_streak + 1)


def mark_notified(state: State, events: list[Event], *, now: dt.datetime) -> State:
    notified = dict(state.notified)
    for event in events:
        notified[event.dedup_key] = now.isoformat()

    cutoff = now - NOTIFIED_RETENTION
    pruned = {
        key: ts
        for key, ts in notified.items()
        if _parse_ts(ts) is None or _parse_ts(ts) >= cutoff
    }
    return replace(state, notified=pruned)


def mark_checkout(state: State, game_ids: list[str], *, now: dt.datetime) -> State:
    cutoff = now - CHECKOUT_RETENTION
    kept = {
        key: ts for key, ts in state.checkouts.items()
        if (at := _parse_ts(ts)) is None or at >= cutoff
    }
    return replace(state, checkouts={**kept, **{g: now.isoformat() for g in game_ids}})


def recent_checkouts(
    state: State, *, now: dt.datetime, within: dt.timedelta = dt.timedelta(hours=24)
) -> int:
    """How many rows were ordered lately. An unreadable time counts as recent."""
    return sum(
        1 for ts in state.checkouts.values()
        if (at := _parse_ts(ts)) is None or now - at < within
    )


def open_day(state: State, date: str) -> State:
    """Begin tracking a local day. Called once the start-of-day ping is delivered."""
    return replace(state, day=DayState(date=date, started=True))


def count_poll(state: State, *, failed: bool = False, alerts: int = 0) -> State:
    """Tally one polling attempt against the open day.

    A no-op when no day is open, so `--ignore-window` runs and ad-hoc local polls do
    not inflate a real day's count.
    """
    if not state.day.is_open:
        return state
    day = state.day
    return replace(
        state,
        day=replace(
            day,
            polls=day.polls + 1,
            failures=day.failures + int(failed),
            alerts=day.alerts + alerts,
        ),
    )


def close_day(state: State) -> State:
    """Mark the open day reported. Kept (not cleared) so it cannot be reported twice."""
    return replace(state, day=replace(state.day, ended=True))


def clear_day(state: State) -> State:
    return replace(state, day=DayState())


def merge(mine: State, theirs: State) -> State:
    """Fold a concurrently-written state into this one, `mine` winning ties.

    seen.json is a set of observations, not prose: two runs that each create it produce
    an add/add conflict git cannot resolve, and a line-wise merge of JSON is meaningless.
    Taking one side wholesale is worse still - it would drop either a sighting or a
    notified-marker, and a lost marker re-pings a slot you were already told about. The
    union is well-defined, so compute it here and let CI commit the result as an
    ordinary fast-forward.

    `mine` is the run that has just polled, so it holds the newer view of `slots`.
    Everything else resolves toward the safer answer: `notified` is unioned and keeps
    the later timestamp (cooldown errs long rather than short), and `failure_streak`
    keeps the higher count (a health warning is raised rather than swallowed).
    """
    notified = dict(theirs.notified)
    for key, ts in mine.notified.items():
        notified[key] = _later(notified.get(key), ts)

    # First sighting is the earliest either side saw, so the release window is never
    # stretched by a run that merely noticed the row later.
    listed = dict(theirs.listed)
    for key, ts in mine.listed.items():
        listed[key] = _earlier(listed.get(key), ts)

    # Unioned, because a lost marker could order the same slot a second time.
    checkouts = dict(theirs.checkouts)
    for key, ts in mine.checkouts.items():
        checkouts[key] = _later(checkouts.get(key), ts)

    lifetimes = _merge_lifetimes(mine.lifetimes, theirs.lifetimes)
    # `mine` has the newer view of what is open, but an opening only the other run saw
    # is kept - unless a finished lifetime from either side has already closed it.
    closed = {(entry.get("game_id"), entry.get("opened")) for entry in lifetimes}
    openings = {
        key: value
        for key, value in {**theirs.openings, **mine.openings}.items()
        if (key, value.get("opened")) not in closed
    }

    return State(
        version=max(mine.version, theirs.version),
        seeded=mine.seeded or theirs.seeded,
        slots={**theirs.slots, **mine.slots},
        notified=notified,
        failure_streak=max(mine.failure_streak, theirs.failure_streak),
        day=_merge_day(mine.day, theirs.day),
        listed=listed,
        openings=openings,
        lifetimes=lifetimes,
        checkouts=checkouts,
    )


def _merge_lifetimes(mine: list[dict], theirs: list[dict]) -> list[dict]:
    """Union keyed on (game_id, opened): the same opening seen by both runs is one."""
    merged: dict[tuple, dict] = {}
    for entry in [*theirs, *mine]:
        merged[(entry.get("game_id"), entry.get("opened"))] = entry
    return sorted(merged.values(), key=lambda entry: str(entry.get("gone_by", "")))


def _merge_day(mine: DayState, theirs: DayState) -> DayState:
    if mine.date != theirs.date:
        # Different days: the later date is the one still in progress. An unreported
        # earlier day is dropped rather than resurrected - two runs disagreeing about
        # which day is open means the clock has already moved past the older one.
        return mine if (mine.date or "") >= (theirs.date or "") else theirs
    return DayState(
        date=mine.date,
        # Counts are cumulative per day, and neither side saw the other's polls. Max,
        # not sum: the two runs overlapped, so their tallies share a prefix.
        polls=max(mine.polls, theirs.polls),
        failures=max(mine.failures, theirs.failures),
        alerts=max(mine.alerts, theirs.alerts),
        # A ping either side already delivered must not be sent again.
        started=mine.started or theirs.started,
        ended=mine.ended or theirs.ended,
    )


def _earlier(existing: str | None, candidate: str) -> str:
    if existing is None:
        return candidate
    a, b = _parse_ts(existing), _parse_ts(candidate)
    if a is None:
        return candidate
    if b is None:
        return existing
    return existing if a <= b else candidate


def _later(existing: str | None, candidate: str) -> str:
    if existing is None:
        return candidate
    a, b = _parse_ts(existing), _parse_ts(candidate)
    if a is None:
        return candidate
    if b is None:
        return existing
    return existing if a >= b else candidate


def _parse_ts(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def load(path: str | Path) -> State:
    """Missing or unreadable file yields cold state, which seeds silently."""
    path = Path(path)
    if not path.exists():
        return State()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return State()
    if not isinstance(raw, dict):
        return State()
    return State(
        version=int(raw.get("version", STATE_VERSION)),
        seeded=bool(raw.get("seeded", False)),
        slots=dict(raw.get("slots") or {}),
        notified=dict(raw.get("notified") or {}),
        failure_streak=int(raw.get("failure_streak", 0)),
        day=_day(raw.get("day")),
        # Absent from every state file written before 2026-12; empty is the truth for
        # those - nothing was being tracked.
        listed=dict(raw.get("listed") or {}),
        openings={
            str(key): dict(value)
            for key, value in (raw.get("openings") or {}).items()
            if isinstance(value, dict)
        },
        lifetimes=[entry for entry in (raw.get("lifetimes") or []) if isinstance(entry, dict)],
        checkouts={str(k): str(v) for k, v in (raw.get("checkouts") or {}).items()},
    )


def _day(raw: object) -> DayState:
    """A state file written before day tracking existed simply has no open day."""
    if not isinstance(raw, dict):
        return DayState()
    date = raw.get("date")
    return DayState(
        date=str(date) if date else None,
        polls=int(raw.get("polls", 0)),
        failures=int(raw.get("failures", 0)),
        alerts=int(raw.get("alerts", 0)),
        started=bool(raw.get("started", False)),
        ended=bool(raw.get("ended", False)),
    )


def save(path: str | Path, state: State) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dataclasses.asdict(state)
    # Sorted keys keep the committed diff readable and churn-free.
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
