"""Domain types. Deliberately free of I/O so everything here stays trivially testable."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum


class Availability(StrEnum):
    SOLD_OUT = "sold_out"
    LIMITED = "limited"  # open, with a known number of spaces left
    # Open, count not disclosed. The site stopped doing this in the 2026-12 migration;
    # kept because state files written before then still say it.
    OPEN = "open"
    UNKNOWN = "unknown"  # unreadable - flagged, never acted on

    @property
    def is_bookable(self) -> bool:
        """UNKNOWN is deliberately not bookable: never ping on what we don't grasp."""
        return self in (Availability.OPEN, Availability.LIMITED)


@dataclass(frozen=True, slots=True)
class Slot:
    game_id: str  # the site's own id - the stable dedup key, and what checkout buys
    date_raw: str  # "Sun 08/02"
    date: dt.date | None  # None if unparseable
    gym: str  # venue name as shown
    level: str  # "Intermediate - Court 1"
    time_raw: str  # "4:00 pm - 7:30 pm"
    fee: Decimal | None
    availability: Availability
    spaces_left: int | None  # set for LIMITED and SOLD_OUT(0); None for OPEN
    # Which configured tab this row came from. Lets alerts be grouped and attributed
    # per venue, and lets rules target a tab instead of matching venue text - the venue
    # strings are formatted inconsistently between tabs, so matching them is a trap.
    tab: str = ""
    # time_raw split into its two ends, when it could be read. Only `ends_at` consumes
    # these; time_raw stays the single source of truth for anything shown to a human.
    start_time: dt.time | None = None
    end_time: dt.time | None = None
    # Whatever the site says about the session itself ("Cancelled"?). Empty on every row
    # seen so far, so the vocabulary is unknown: shown in alerts, never auto-bought.
    status: str = ""

    @property
    def label(self) -> str:
        return f"{self.date_raw} · {self.level} · {self.time_raw}"

    @property
    def starts_at(self) -> dt.datetime | None:
        """Naive local wall-clock start, if it can be known."""
        if self.date is None or self.start_time is None:
            return None
        return dt.datetime.combine(self.date, self.start_time)

    @property
    def ends_at(self) -> dt.datetime | None:
        """Naive local wall-clock moment this session finishes, if it can be known.

        None whenever the date or the time could not be parsed, which callers must read
        as "assume it is still live" rather than "assume it is over" - see diff.has_ended.
        """
        if self.date is None or self.end_time is None:
            return None
        day = self.date
        if self.start_time is not None and self.end_time <= self.start_time:
            # An overnight block - "10:00 pm - 1:00 am" finishes the following day.
            day += dt.timedelta(days=1)
        return dt.datetime.combine(day, self.end_time)


@dataclass(frozen=True, slots=True)
class ParseResult:
    slots: tuple[Slot, ...] = ()
    is_empty_state: bool = False
    anomalies: tuple[str, ...] = ()

    @property
    def healthy(self) -> bool:
        return not self.anomalies


class EventType(StrEnum):
    NEW_SLOT = "new_slot"
    REOPENED = "reopened"
    # An unseen row whose first sighting is already full. Both batch drops on record
    # (2026-10-13 and 10-14) were published this way - every row listed as sold out,
    # opened later - so this is the heads-up that a release is coming.
    LISTED = "listed"
    HEALTH = "health"
    # The booking account's login has expired, so auto-checkout is off until it is renewed.
    ACCOUNT = "account"


@dataclass(frozen=True, slots=True)
class Event:
    type: EventType
    slot: Slot | None = None
    previous: Availability | None = None
    message: str | None = None  # populated for HEALTH and ACCOUNT
    rule_name: str | None = None  # set once a WatchRule claims it

    @property
    def dedup_key(self) -> str:
        """Identity for cooldown suppression."""
        if self.type in (EventType.HEALTH, EventType.ACCOUNT):
            return self.type.value
        assert self.slot is not None
        return f"{self.slot.game_id}:{self.type.value}"


@dataclass(frozen=True, slots=True)
class WatchRule:
    """A slot filter. Data, not code - which is what lets Phase 2 add slash commands
    without touching the poller."""

    name: str
    enabled: bool = True
    tab: str | None = None  # restrict to one configured tab; None matches any
    gym: str | None = None
    level: str | None = None
    time: str | None = None
    date: str | None = None  # None/"any" wildcard, or an ISO date
    weekday: str | None = None  # e.g. "sunday"
    match: str = "exact"  # "exact" | "regex"
    triggers: frozenset[EventType] = field(
        default_factory=lambda: frozenset({EventType.NEW_SLOT, EventType.REOPENED})
    )
    # Let the bot buy what this rule matches, when auto_checkout is switched on.
    auto_buy: bool = False


class OrderStatus(StrEnum):
    """How an auto-checkout ended. See checkout.py."""

    BOUGHT = "bought"  # paid from the wallet; ref is the receipt id
    HELD = "held"  # awaiting card payment; ref is the payment page's token
    FAILED = "failed"  # refused; nothing was ordered; ref is the reason
    UNSURE = "unsure"  # no clear answer; may or may not exist


@dataclass(frozen=True)
class Order:
    status: OrderStatus
    slots: tuple[Slot, ...]
    ref: str = ""
