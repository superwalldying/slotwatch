"""Config + polling-window tests.

The DST cases are the reason this logic lives in Python rather than in a cron
expression: GitHub Actions cron is UTC-only, so a fixed UTC window silently slides an
hour every November.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest

from slotwatch.config import (
    DEFAULT_INTERVAL,
    day_is_over,
    describe_schedule,
    expected_polls,
    interval_at,
    load_config,
    local_now,
    next_open,
)
from slotwatch.models import EventType

YAML = """
poll:
  tabs: [primary]
  timezone: America/New_York
  cooldown_hours: 6
  health_cooldown_hours: 12
  windows:
    - days: [mon, tue, wed, thu, sat, sun]
      start: "09:00"
      end: "17:00"
      interval_minutes: 3
    - days: [fri]
      start: "09:00"
      end: "17:00"
      interval_minutes: 3
      dense:
        start: "12:00"
        end: "15:00"
        interval_minutes: 2
notify:
  webhook_url_env: DISCORD_WEBHOOK_URL
  mention: "<@42>"
rules:
  - name: "Sunday Intermediate Court 1 late block"
    gym: "Central Gym"
    level: "Intermediate - Court 1"
    time: "4:00 pm - 7:30 pm"
    date: any
    triggers: [new_slot, reopened]
"""


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(YAML, encoding="utf-8")
    return load_config(path)


def utc(year, month, day, hour, minute=0):
    return dt.datetime(year, month, day, hour, minute, tzinfo=dt.UTC)


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def test_config_loads_poll_settings(config):
    assert config.poll.tabs == ("primary",)
    assert config.poll.timezone == "America/New_York"
    assert config.poll.cooldown == dt.timedelta(hours=6)
    assert config.poll.health_cooldown == dt.timedelta(hours=12)
    assert len(config.poll.windows) == 2


def test_config_loads_notify_settings(config):
    assert config.notify.webhook_url_env == "DISCORD_WEBHOOK_URL"
    assert config.notify.mention == "<@42>"


def test_config_loads_the_seeded_rule(config):
    assert len(config.rules) == 1
    rule = config.rules[0]
    assert rule.level == "Intermediate - Court 1"
    assert rule.triggers == frozenset({EventType.NEW_SLOT, EventType.REOPENED})


def test_missing_config_file_is_a_clear_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")


# --------------------------------------------------------------------------
# Window gating
# --------------------------------------------------------------------------


def test_inside_the_weekday_window(config):
    # Tue 2026-07-28, 14:00 UTC = 10:00 EDT
    assert interval_at(config, utc(2026, 7, 28, 14)) == dt.timedelta(minutes=3)


def test_before_the_window_opens(config):
    # 12:00 UTC = 08:00 EDT
    assert interval_at(config, utc(2026, 7, 28, 12)) is None


def test_after_the_window_closes(config):
    # 22:00 UTC = 18:00 EDT
    assert interval_at(config, utc(2026, 7, 28, 22)) is None


def test_window_end_is_exclusive(config):
    # 21:00 UTC = 17:00 EDT exactly
    assert interval_at(config, utc(2026, 7, 28, 21)) is None
    # one minute earlier is still inside
    assert interval_at(config, utc(2026, 7, 28, 20, 59)) == dt.timedelta(minutes=3)


def test_friday_dense_window_polls_faster(config):
    """Sunday-session refunds close at 3pm Friday, so cancellations cluster before it."""
    # Fri 2026-07-31, 17:00 UTC = 13:00 EDT
    assert interval_at(config, utc(2026, 7, 31, 17)) == dt.timedelta(minutes=2)


def test_friday_outside_the_dense_hours_uses_the_normal_interval(config):
    # Fri 2026-07-31, 14:00 UTC = 10:00 EDT
    assert interval_at(config, utc(2026, 7, 31, 14)) == dt.timedelta(minutes=3)


def test_friday_after_the_deadline_is_still_watched(config):
    # Fri 2026-07-31, 20:00 UTC = 16:00 EDT - past 3pm, inside 9-5
    assert interval_at(config, utc(2026, 7, 31, 20)) == dt.timedelta(minutes=3)


def test_sunday_is_watched(config):
    # Sun 2026-08-02, 15:00 UTC = 11:00 EDT
    assert interval_at(config, utc(2026, 8, 2, 15)) == dt.timedelta(minutes=3)


# --------------------------------------------------------------------------
# DST - the same UTC hour is inside the window in July and outside in January
# --------------------------------------------------------------------------


def test_same_utc_hour_differs_across_dst(config):
    summer = utc(2026, 7, 28, 13)  # 09:00 EDT (UTC-4) -> inside
    winter = utc(2026, 1, 27, 13)  # 08:00 EST (UTC-5) -> outside

    assert interval_at(config, summer) == dt.timedelta(minutes=3)
    assert interval_at(config, winter) is None


def test_winter_window_shifts_an_hour_later_in_utc(config):
    # 14:00 UTC = 09:00 EST, back inside the window
    assert interval_at(config, utc(2026, 1, 27, 14)) == dt.timedelta(minutes=3)


def test_local_now_converts_to_eastern(config):
    assert local_now(config, utc(2026, 7, 28, 14)).hour == 10
    assert local_now(config, utc(2026, 1, 27, 14)).hour == 9


def test_naive_datetime_is_treated_as_utc(config):
    naive = dt.datetime(2026, 7, 28, 14)

    assert interval_at(config, naive) == dt.timedelta(minutes=3)


# --------------------------------------------------------------------------
# Degenerate configs
# --------------------------------------------------------------------------


def test_no_windows_means_always_poll(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text(
        "poll:\n  tabs: [primary]\n  timezone: America/New_York\n"
        "notify:\n  webhook_url_env: X\nrules: []\n",
        encoding="utf-8",
    )
    config = load_config(path)

    assert interval_at(config, utc(2026, 7, 28, 3)) == DEFAULT_INTERVAL


def test_unknown_day_name_is_rejected(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text(
        "poll:\n  timezone: America/New_York\n  windows:\n"
        '    - days: [funday]\n      start: "09:00"\n      end: "17:00"\n'
        "      interval_minutes: 3\nnotify:\n  webhook_url_env: X\nrules: []\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="funday"):
        load_config(path)


def test_unknown_tab_is_rejected_when_the_site_profile_is_known(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text(
        "poll:\n  tabs: [atlantis_tuesday]\n  timezone: America/New_York\n"
        "notify:\n  webhook_url_env: X\nrules: []\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="atlantis_tuesday"):
        load_config(path, known_tabs={"primary"})


# --------------------------------------------------------------------------
# next_open - lets a looping job sleep until work resumes, or exit
# --------------------------------------------------------------------------


def test_next_open_returns_now_when_already_inside(config):
    inside = utc(2026, 7, 28, 14)

    assert interval_at(config, inside) is not None
    assert next_open(config, inside) == inside


def test_next_open_finds_this_morning_from_before_the_window(config):
    # Tue 08:00 EDT -> should be 09:00 EDT the same day
    upcoming = next_open(config, utc(2026, 7, 28, 12))

    assert local_now(config, upcoming).hour == 9
    assert local_now(config, upcoming).date() == dt.date(2026, 7, 28)


def test_next_open_skips_to_the_next_day_after_hours(config):
    # Tue 18:00 EDT -> Wed 09:00 EDT
    upcoming = next_open(config, utc(2026, 7, 28, 22))

    assert local_now(config, upcoming).date() == dt.date(2026, 7, 29)
    assert local_now(config, upcoming).hour == 9


def test_next_open_returns_none_when_nothing_opens_in_the_horizon(tmp_path):
    """A weekday-only schedule must report 'nothing today' on a Saturday, so a looping
    job exits instead of burning runner time on no-op waits."""
    path = tmp_path / "r.yaml"
    path.write_text(
        "poll:\n  timezone: America/New_York\n  windows:\n"
        '    - days: [mon, tue, wed, thu, fri]\n      start: "09:00"\n      end: "17:00"\n'
        "      interval_minutes: 3\nnotify:\n  webhook_url_env: X\nrules: []\n",
        encoding="utf-8",
    )
    cfg = load_config(path)

    # Sat 2026-08-01 12:00 EDT; Monday is more than 24h away.
    assert next_open(cfg, utc(2026, 8, 1, 16), horizon=dt.timedelta(hours=24)) is None
    # With a longer horizon it finds Monday morning.
    found = next_open(cfg, utc(2026, 8, 1, 16), horizon=dt.timedelta(days=3))
    assert local_now(cfg, found).strftime("%a") == "Mon"


# --------------------------------------------------------------------------
# describe_schedule - shown in the deploy-check ping
# --------------------------------------------------------------------------


def test_describe_schedule_collapses_contiguous_days(tmp_path):
    """Four contiguous days render as a range, not a list.

    Built here rather than read from the shipped rules.yaml. This test is about the
    rendering; which days are grouped together is a scheduling decision that changes -
    the shipped file is split Mon-Tue / Wed-Thu while the 2026-12 drop window is open -
    and a test of `describe_schedule` should not fail because the schedule moved.
    """
    path = tmp_path / "rules.yaml"
    path.write_text(
        YAML.replace("[mon, tue, wed, thu, sat, sun]", "[mon, tue, wed, thu]"),
        encoding="utf-8",
    )

    assert "Mon-Thu" in describe_schedule(load_config(path))


def test_describe_schedule_lists_non_contiguous_days_individually(config):
    text = describe_schedule(config)

    assert "Mon, Tue, Wed, Thu, Sat, Sun" in text
    assert "09:00-17:00" in text
    assert "every 3 min" in text
    assert "America/New_York" in text


def test_describe_schedule_mentions_the_dense_window(config):
    assert "2 min 12:00-15:00" in describe_schedule(config)


# --------------------------------------------------------------------------
# The shipped config, not a test fixture
# --------------------------------------------------------------------------


def shipped():
    return load_config(Path(__file__).resolve().parents[1] / "rules.yaml")


def test_the_shipped_schedule_is_one_cadence_at_every_hour():
    """Spots now open up to 12 hours before a session, so there is no hour, and no day,
    at which it is safe to look less often."""
    config = shipped()
    cadence = dt.timedelta(seconds=10)

    assert {w.interval for w in config.poll.windows} == {cadence}
    assert all(w.dense_interval is None for w in config.poll.windows)
    assert config.poll.drop_watch == cadence


def test_the_shipped_schedule_stays_well_inside_the_sites_own_limit():
    """The site allows 100 requests a minute. Retries included, stay under a third."""
    from slotwatch.fetch import DEFAULT_RETRIES

    fastest = min(w.interval for w in shipped().poll.windows).total_seconds()

    assert 60 / fastest * DEFAULT_RETRIES < 100 / 3


def test_the_shipped_day_report_covers_every_day_of_the_week():
    config = shipped()

    assert {d for w in config.poll.windows for d in w.days} == set(range(7))
    assert expected_polls(config, dt.date(2026, 7, 29)) == 14 * 60 * 6
    assert expected_polls(config, dt.date(2026, 8, 1)) == 14 * 60 * 6  # Saturday


def test_the_shipped_limits_are_the_ones_agreed_for_the_trial():
    """It spends money, so a change to any of these should be a deliberate one."""
    checkout = shipped().checkout

    assert checkout.enabled is True  # switched on at the user's request, 2026-12-30
    assert (checkout.max_per_day, checkout.max_fee) == (2, 25)
    assert checkout.min_notice == dt.timedelta(hours=12)
    # No February Sunday, so the trial stays within January.
    first = dt.date(2027, 2, 1)
    february = {first + dt.timedelta(days=n) for n in range(28)}
    assert checkout.skip_dates == {d for d in february if d.weekday() == 6}


# --------------------------------------------------------------------------
# Expected poll count — the yardstick the end-of-day report is measured against
# --------------------------------------------------------------------------


def test_expected_polls_counts_a_plain_window(config):
    """Mon 09:00-17:00 every 3 min = 8h / 3 min."""
    assert expected_polls(config, dt.date(2026, 7, 27)) == 160


def test_expected_polls_accounts_for_the_dense_friday_stretch(config):
    """Fri is 3 min outside 12:00-15:00 and 2 min inside, so it beats a plain day."""
    friday = expected_polls(config, dt.date(2026, 7, 31))

    # 09:00-12:00 at 3 min = 60, 12:00-15:00 at 2 min = 90, 15:00-17:00 at 3 min = 40.
    assert friday == 190
    assert friday > expected_polls(config, dt.date(2026, 7, 27))


def test_expected_polls_is_zero_on_an_unwatched_day(tmp_path):
    """A day with no window has nothing to fall short of."""
    path = tmp_path / "rules.yaml"
    path.write_text(
        "poll:\n  windows:\n    - days: [mon]\n      interval_minutes: 3\n", encoding="utf-8"
    )

    assert expected_polls(load_config(path), dt.date(2026, 8, 1)) == 0  # Saturday


def test_expected_polls_counts_local_hours_not_utc_hours(config):
    """The window is 8 local hours in both DST states, so the count must not move.

    A UTC-based count would silently gain or lose an hour's polls every November.
    """
    summer = expected_polls(config, dt.date(2026, 7, 27))  # EDT
    winter = expected_polls(config, dt.date(2026, 12, 7))  # EST, also a Monday

    assert summer == winter == 160


def test_expected_polls_without_windows_is_zero(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text("poll:\n  tabs: [primary]\nrules: []\n", encoding="utf-8")

    assert expected_polls(load_config(path), dt.date(2026, 7, 27)) == 0


def test_a_zero_interval_cannot_hang_the_count(tmp_path):
    """Nonsense config must produce a visibly wrong number, never an infinite loop."""
    path = tmp_path / "rules.yaml"
    path.write_text(
        "poll:\n"
        "  tabs: [primary]\n"
        "  windows:\n"
        "    - days: [mon]\n"
        "      start: '09:00'\n"
        "      end: '17:00'\n"
        "      interval_minutes: 0\n"
        "rules: []\n",
        encoding="utf-8",
    )

    assert expected_polls(load_config(path), dt.date(2026, 7, 27)) == 1


# --------------------------------------------------------------------------
# End of the polling day
# --------------------------------------------------------------------------


def test_day_is_not_over_before_the_window_opens(config):
    assert day_is_over(config, utc(2026, 7, 27, 12)) is False  # Mon 08:00 EDT


def test_day_is_not_over_mid_window(config):
    assert day_is_over(config, utc(2026, 7, 27, 18)) is False  # Mon 14:00 EDT


def test_day_is_over_once_the_window_shuts(config):
    assert day_is_over(config, utc(2026, 7, 27, 21, 1)) is True  # Mon 17:01 EDT


def test_day_is_over_is_distinct_from_being_outside_a_window(config):
    """08:00 is outside the window but the day has not happened yet."""
    morning = utc(2026, 7, 27, 12)  # Mon 08:00 EDT

    assert interval_at(config, morning) is None
    assert day_is_over(config, morning) is False


# --------------------------------------------------------------------------
# auto_checkout: a mistake here is an error, never a default
# --------------------------------------------------------------------------


def checkout_config(tmp_path, body: str):
    path = tmp_path / "rules.yaml"
    path.write_text("auto_checkout:\n" + body, encoding="utf-8")
    return load_config(path).checkout


def test_auto_checkout_is_off_when_absent(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text("rules: []\n", encoding="utf-8")

    assert load_config(path).checkout.enabled is False


def test_auto_checkout_settings_are_read(tmp_path):
    checkout = checkout_config(
        tmp_path,
        "  enabled: true\n  max_per_day: 3\n  max_fee: 18.50\n  min_notice_hours: 2\n"
        "  hold_unfunded: false\n  skip_dates: [2027-01-15, '2027-01-22']\n",
    )

    assert checkout.enabled is True
    assert checkout.max_per_day == 3
    assert checkout.max_fee == Decimal("18.50")
    assert checkout.min_notice == dt.timedelta(hours=2)
    assert checkout.hold_unfunded is False
    assert checkout.skip_dates == {dt.date(2027, 1, 15), dt.date(2027, 1, 22)}


@pytest.mark.parametrize("value", ["'yes'", "1", "'true'"])
def test_only_a_literal_true_switches_it_on(tmp_path, value):
    assert checkout_config(tmp_path, f"  enabled: {value}\n").enabled is False


@pytest.mark.parametrize(
    "body", ["  skip_dates: [Jan 15]\n", "  max_fee: cheap\n", "  max_a_day: 1\n"]
)
def test_a_setting_that_cannot_be_read_is_refused(tmp_path, body):
    """A misspelt limit that was quietly ignored would be a limit you don't have."""
    with pytest.raises(ValueError, match="auto_checkout"):
        checkout_config(tmp_path, body)
