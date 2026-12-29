"""Configuration and polling-window logic.

The window gate lives here, in pure Python with a real timezone, rather than in the
cron expression. GitHub Actions cron is UTC-only, so encoding "9am-5pm Eastern" as a
UTC schedule would quietly drift by an hour every time DST flips.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from .models import WatchRule
from .rules import rules_from_config

DEFAULT_INTERVAL = dt.timedelta(minutes=10)
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_COOLDOWN = dt.timedelta(hours=6)
DEFAULT_HEALTH_COOLDOWN = dt.timedelta(hours=12)

_DAY_NAMES = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


@dataclass(frozen=True)
class Window:
    days: frozenset[int]
    start: dt.time
    end: dt.time
    interval: dt.timedelta
    dense_start: dt.time | None = None
    dense_end: dt.time | None = None
    dense_interval: dt.timedelta | None = None

    def contains(self, moment: dt.datetime) -> bool:
        return moment.weekday() in self.days and self.start <= moment.time() < self.end

    def interval_for(self, moment: dt.datetime) -> dt.timedelta:
        if (
            self.dense_interval is not None
            and self.dense_start is not None
            and self.dense_end is not None
            and self.dense_start <= moment.time() < self.dense_end
        ):
            return self.dense_interval
        return self.interval


@dataclass(frozen=True)
class PollConfig:
    tabs: tuple[str, ...] = ("primary",)
    timezone: str = DEFAULT_TIMEZONE
    cooldown: dt.timedelta = DEFAULT_COOLDOWN
    health_cooldown: dt.timedelta = DEFAULT_HEALTH_COOLDOWN
    windows: tuple[Window, ...] = ()
    jitter_seconds: int = 20
    failure_threshold: int = 3
    # Cadence for every hour outside the windows, any day. None means "don't poll
    # outside the windows", which was the only behaviour before 2026-12. Exists because
    # a batch drop is published whenever the venue gets round to it: the 2026-10-14
    # Sunday batch was listed overnight, and by the first in-window poll every wanted
    # date was already full. Polls made here are deliberately not counted against the
    # day's schedule - see main.run.
    drop_watch: dt.timedelta | None = None


@dataclass(frozen=True)
class NotifyConfig:
    webhook_url_env: str = "DISCORD_WEBHOOK_URL"
    mention: str | None = None
    mention_env: str | None = None
    # Overrides the webhook's own display name/avatar, which otherwise shows whatever
    # the webhook happened to be created as.
    username: str | None = None
    avatar_url: str | None = None
    # One ping as the polling day opens, one as it closes. The closing ping carries the
    # poll count against what the schedule called for, which is the only way a
    # half-delivered day is distinguishable from a quiet one.
    daily_summary: bool = True
    # Coverage below this share of the expected polls escalates the closing ping to a
    # mention. Routine days stay silent; a day the scheduler mostly dropped does not.
    coverage_floor_percent: int = 75
    # Where docs/go.html is served (GitHub Pages). When set, every bookable alert row
    # carries a one-tap checkout link, and an unpaid order carries its payment link.
    checkout_link_base: str | None = None


@dataclass(frozen=True)
class CheckoutConfig:
    """What the bot may buy by itself. See checkout.py."""

    enabled: bool = False
    # Environment variable holding the login cookie. Never the value itself.
    session_env: str = "SITE_SESSION"
    max_per_day: int = 1
    max_fee: Decimal = Decimal("25")
    # A session starting sooner than this is left alone. The site credits a cancellation
    # only up to 12 hours before the start, so anything later could not be undone.
    min_notice: dt.timedelta = dt.timedelta(hours=12)
    # When the wallet is short: start the checkout anyway and send the payment link. The spot
    # is not reserved until you pay.
    hold_unfunded: bool = True
    skip_dates: frozenset[dt.date] = frozenset()


@dataclass(frozen=True)
class Config:
    poll: PollConfig = field(default_factory=PollConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    checkout: CheckoutConfig = field(default_factory=CheckoutConfig)
    rules: list[WatchRule] = field(default_factory=list)


def _time(value: Any, label: str) -> dt.time:
    text = str(value).strip()
    try:
        hour, minute = (int(part) for part in text.split(":", 1))
        return dt.time(hour, minute)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{label} must look like HH:MM, got {value!r}") from exc


def _interval(entry: dict[str, Any], default_minutes: float | None = 10):
    """`interval_seconds` or `interval_minutes`, whichever the entry gives.

    Seconds exist because the cadence went below a minute in 2026-12 and
    `interval_minutes: 0.5` reads like a typo. A zero or negative value is loaded as
    given rather than refused: a rules.yaml edited from a phone must not take the
    poller down. expected_polls reports it as a visibly wrong number, and main.run
    floors every sleep at MIN_SLEEP so it cannot turn into a request storm either.
    """
    if entry.get("interval_seconds") is not None:
        return dt.timedelta(seconds=float(entry["interval_seconds"]))
    if entry.get("interval_minutes") is not None:
        return dt.timedelta(minutes=float(entry["interval_minutes"]))
    if default_minutes is None:
        return None
    return dt.timedelta(minutes=default_minutes)


def _window(entry: dict[str, Any]) -> Window:
    days = set()
    for name in entry.get("days") or list(_DAY_NAMES):
        index = _DAY_NAMES.get(str(name).strip().casefold())
        if index is None:
            raise ValueError(f"unknown day name {name!r} in polling window")
        days.add(index)

    dense = entry.get("dense") or {}
    return Window(
        days=frozenset(days),
        start=_time(entry.get("start", "00:00"), "window start"),
        end=_time(entry.get("end", "23:59"), "window end"),
        interval=_interval(entry),
        dense_start=_time(dense["start"], "dense start") if dense.get("start") else None,
        dense_end=_time(dense["end"], "dense end") if dense.get("end") else None,
        dense_interval=_interval(dense, default_minutes=None) if dense else None,
    )


def load_config(path: str | Path, *, known_tabs: set[str] | None = None) -> Config:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"config not found: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    poll_raw = raw.get("poll") or {}
    notify_raw = raw.get("notify") or {}

    tabs = tuple(str(t).strip() for t in (poll_raw.get("tabs") or ["primary"]))
    if known_tabs is not None:
        for tab in tabs:
            if tab not in known_tabs:
                raise ValueError(
                    f"unknown tab {tab!r}; site profile defines {sorted(known_tabs)}"
                )

    poll = PollConfig(
        tabs=tabs,
        timezone=str(poll_raw.get("timezone", DEFAULT_TIMEZONE)),
        cooldown=dt.timedelta(hours=float(poll_raw.get("cooldown_hours", 6))),
        health_cooldown=dt.timedelta(hours=float(poll_raw.get("health_cooldown_hours", 12))),
        windows=tuple(_window(w) for w in (poll_raw.get("windows") or [])),
        jitter_seconds=int(poll_raw.get("jitter_seconds", 20)),
        failure_threshold=int(poll_raw.get("failure_threshold", 3)),
        drop_watch=_drop_watch(poll_raw),
    )

    notify = NotifyConfig(
        webhook_url_env=str(notify_raw.get("webhook_url_env", "DISCORD_WEBHOOK_URL")),
        mention=(str(notify_raw["mention"]) if notify_raw.get("mention") else None),
        mention_env=(str(notify_raw["mention_env"]) if notify_raw.get("mention_env") else None),
        username=(str(notify_raw["username"]) if notify_raw.get("username") else None),
        avatar_url=(str(notify_raw["avatar_url"]) if notify_raw.get("avatar_url") else None),
        daily_summary=bool(notify_raw.get("daily_summary", True)),
        coverage_floor_percent=int(notify_raw.get("coverage_floor_percent", 75)),
        checkout_link_base=(
            str(notify_raw["checkout_link_base"]).strip()
            if notify_raw.get("checkout_link_base")
            else None
        ),
    )

    return Config(
        poll=poll, notify=notify, checkout=_checkout(raw.get("auto_checkout") or {}),
        rules=rules_from_config(raw.get("rules")),
    )


def _drop_watch(poll_raw: dict[str, Any]) -> dt.timedelta | None:
    """Off when absent, false or non-positive - never an error, for the same reason
    as _interval: a config typo must not stop the in-window polling too."""
    seconds = poll_raw.get("drop_watch_seconds")
    if not seconds:
        seconds = float(poll_raw.get("drop_watch_minutes") or 0) * 60
    interval = dt.timedelta(seconds=float(seconds))
    return interval if interval > dt.timedelta(0) else None


def _checkout(raw: dict[str, Any]) -> CheckoutConfig:
    """Unlike the polling settings, a mistake here is an error, never a default: these
    decide what gets bought. `enabled` must be a literal true for the same reason."""
    default = CheckoutConfig()
    unknown = set(raw) - {
        "enabled", "session_env", "max_per_day", "max_fee", "min_notice_hours",
        "hold_unfunded", "skip_dates",
    }
    if unknown:
        raise ValueError(f"unknown auto_checkout setting(s): {sorted(unknown)}")
    try:
        skip = frozenset(
            d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d).strip())
            for d in raw.get("skip_dates") or []
        )
        max_fee = Decimal(str(raw.get("max_fee", default.max_fee)))
    except (ValueError, InvalidOperation) as exc:
        raise ValueError(
            "auto_checkout: skip_dates must be YYYY-MM-DD and max_fee a number"
        ) from exc
    return CheckoutConfig(
        enabled=raw.get("enabled") is True,
        session_env=str(raw.get("session_env", default.session_env)),
        max_per_day=int(raw.get("max_per_day", default.max_per_day)),
        max_fee=max_fee,
        min_notice=dt.timedelta(hours=float(raw.get("min_notice_hours", 12))),
        hold_unfunded=raw.get("hold_unfunded", True) is True,
        skip_dates=skip,
    )


def local_now(config: Config, now: dt.datetime) -> dt.datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    return now.astimezone(ZoneInfo(config.poll.timezone))


def interval_at(config: Config, now: dt.datetime) -> dt.timedelta | None:
    """Polling interval for this instant, or None when outside every window."""
    if not config.poll.windows:
        return DEFAULT_INTERVAL

    moment = local_now(config, now)
    for window in config.poll.windows:
        if window.contains(moment):
            return window.interval_for(moment)
    return None


def next_open(
    config: Config, now: dt.datetime, *, horizon: dt.timedelta = dt.timedelta(hours=24)
) -> dt.datetime | None:
    """When the next polling window opens, or None if none does within `horizon`.

    Lets a looping job sleep exactly until work resumes - or exit immediately when the
    answer is "not today" - instead of waking every minute to re-check. Scanning in
    5-minute steps keeps it trivial and correct across DST boundaries, since each probe
    is converted through the real timezone.
    """
    if not config.poll.windows:
        return now

    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)

    step = dt.timedelta(minutes=5)
    probe = now
    limit = now + horizon
    while probe <= limit:
        if interval_at(config, probe) is not None:
            return probe
        probe += step
    return None


def windows_on(config: Config, day: dt.date) -> tuple[Window, ...]:
    return tuple(w for w in config.poll.windows if day.weekday() in w.days)


def expected_polls(config: Config, day: dt.date) -> int:
    """How many polls a perfectly-paced loop would make on `day`.

    The yardstick the end-of-day report is measured against. Without it "41 polls" is
    an unreadable number - the whole point is whether 41 was the plan.

    Stepped in local wall-clock time, so a DST day counts what actually happens: adding
    a timedelta to a zoned datetime advances the naive part, which is exactly the
    "9am to 5pm local, whatever that costs in UTC" the windows describe.
    """
    if not config.poll.windows:
        return 0

    tz = ZoneInfo(config.poll.timezone)
    total = 0
    for window in windows_on(config, day):
        moment = dt.datetime.combine(day, window.start, tzinfo=tz)
        end = dt.datetime.combine(day, window.end, tzinfo=tz)
        while moment < end:
            total += 1
            step = window.interval_for(moment)
            if step <= dt.timedelta(0):
                # A zero interval would spin forever. Config this broken deserves a
                # visibly wrong number rather than a hung job.
                break
            moment += step
    return total


def day_is_over(config: Config, now: dt.datetime) -> bool:
    """True once no further polling window opens on `now`'s local date.

    Distinct from "outside a window": mid-morning on a Friday is outside no window,
    but 17:01 is the end of the day and the moment the closing report is due.
    """
    if not config.poll.windows:
        return False
    moment = local_now(config, now)
    return all(moment.time() >= w.end for w in windows_on(config, moment.date()))


_DAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _format_days(days: frozenset[int]) -> str:
    ordered = sorted(days)
    if not ordered:
        return "never"
    # Collapse a contiguous run into a range: {0,1,2,3} -> "Mon-Thu".
    if len(ordered) > 2 and ordered == list(range(ordered[0], ordered[-1] + 1)):
        return f"{_DAY_ABBR[ordered[0]]}-{_DAY_ABBR[ordered[-1]]}"
    return ", ".join(_DAY_ABBR[d] for d in ordered)


def format_interval(interval: dt.timedelta) -> str:
    """"30s", "90s", "3 min". Whole minutes read as minutes; anything else as seconds.

    The old rendering floored to whole minutes, which would have announced a 30-second
    cadence as "every 0 min" in the very deploy check meant to confirm it.
    """
    seconds = interval.total_seconds()
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)} min"
    return f"{seconds:g}s"


def describe_schedule(config: Config) -> str:
    """Human-readable schedule, for the deploy-check message."""
    if not config.poll.windows:
        return f"always, every {format_interval(DEFAULT_INTERVAL)}"

    parts = []
    for window in config.poll.windows:
        text = (
            f"{_format_days(window.days)} "
            f"{window.start.strftime('%H:%M')}-{window.end.strftime('%H:%M')} "
            f"every {format_interval(window.interval)}"
        )
        if window.dense_interval and window.dense_start and window.dense_end:
            text += (
                f" ({format_interval(window.dense_interval)} "
                f"{window.dense_start.strftime('%H:%M')}"
                f"-{window.dense_end.strftime('%H:%M')})"
            )
        parts.append(text)
    if config.poll.drop_watch:
        parts.append(f"all other hours every {format_interval(config.poll.drop_watch)}")
    return " · ".join(parts) + f" — {config.poll.timezone}"
