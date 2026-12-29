"""Cadence: sub-minute intervals, honest pacing, and the drop watch.

The loop tests drive `main.run` on a fake clock - `_utcnow` and `time.sleep` both read
and advance one shared instant - so a day's worth of polling runs in milliseconds and
the assertions are about which polls happened, not about wall time.
"""

from __future__ import annotations

import datetime as dt
import random
import statistics

import pytest
import responses

from slotwatch import main as main_module
from slotwatch.config import describe_schedule, expected_polls, format_interval, load_config
from slotwatch.main import MIN_SLEEP, _sleep_for, main
from slotwatch.state import load

from .conftest import FIXTURES

WEBHOOK = "https://discord.com/api/webhooks/x/y"

SITE_YAML = """
base_url: "https://booking.invalid/"
tabs:
  primary:
    label: "Sunday sessions"
    day: sunday
"""


def config_file(tmp_path, poll_extra: str = "", windows: str | None = None) -> str:
    windows = windows if windows is not None else """
    - days: [mon, tue, wed, thu, fri]
      start: "10:00"
      end: "17:00"
      interval_seconds: 30
"""
    path = tmp_path / "rules.yaml"
    path.write_text(
        "poll:\n"
        "  tabs: [primary]\n"
        "  timezone: America/New_York\n"
        "  jitter_seconds: 0\n"
        f"{poll_extra}"
        f"  windows:{windows}"
        "notify:\n"
        "  webhook_url_env: TEST_WEBHOOK\n"
        "rules: []\n",
        encoding="utf-8",
    )
    return str(path)


# --------------------------------------------------------------------------
# Sub-minute intervals
# --------------------------------------------------------------------------


def test_interval_seconds_is_read(tmp_path):
    config = load_config(config_file(tmp_path))

    assert config.poll.windows[0].interval == dt.timedelta(seconds=30)


def test_a_dense_block_can_be_given_in_seconds(tmp_path):
    windows = """
    - days: [fri]
      start: "10:00"
      end: "17:00"
      interval_minutes: 3
      dense:
        start: "12:00"
        end: "15:00"
        interval_seconds: 20
"""
    config = load_config(config_file(tmp_path, windows=windows))

    assert config.poll.windows[0].dense_interval == dt.timedelta(seconds=20)


@pytest.mark.parametrize(
    "seconds, text",
    [(30, "30s"), (90, "90s"), (60, "1 min"), (180, "3 min"), (7.5, "7.5s")],
)
def test_format_interval(seconds, text):
    assert format_interval(dt.timedelta(seconds=seconds)) == text


def test_the_deploy_check_does_not_call_thirty_seconds_zero_minutes(tmp_path):
    """The old rendering floored to whole minutes: "every 0 min"."""
    text = describe_schedule(load_config(config_file(tmp_path)))

    assert "every 30s" in text
    assert "0 min" not in text


@pytest.mark.parametrize(
    "day", [dt.date(2026, 7, 29), dt.date(2027, 1, 13)], ids=["EDT", "EST"]
)
def test_a_seven_hour_window_at_thirty_seconds_is_840_polls(tmp_path, day):
    assert expected_polls(load_config(config_file(tmp_path)), day) == 840


# --------------------------------------------------------------------------
# Drop watch config
# --------------------------------------------------------------------------


def test_drop_watch_is_off_unless_configured(tmp_path):
    assert load_config(config_file(tmp_path)).poll.drop_watch is None


def test_drop_watch_is_read_in_minutes(tmp_path):
    config = load_config(config_file(tmp_path, "  drop_watch_minutes: 5\n"))

    assert config.poll.drop_watch == dt.timedelta(minutes=5)
    assert "all other hours every 5 min" in describe_schedule(config)


def test_drop_watch_is_read_in_seconds(tmp_path):
    config = load_config(config_file(tmp_path, "  drop_watch_seconds: 10\n"))

    assert config.poll.drop_watch == dt.timedelta(seconds=10)


def test_a_nonsense_drop_watch_switches_it_off_rather_than_failing(tmp_path):
    """A typo must not stop the in-window polling too."""
    config = load_config(config_file(tmp_path, "  drop_watch_minutes: 0\n"))

    assert config.poll.drop_watch is None


# --------------------------------------------------------------------------
# Pacing
# --------------------------------------------------------------------------


def _with_jitter(tmp_path, seconds: int) -> str:
    path = tmp_path / "rules.yaml"
    config_file(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "jitter_seconds: 0", f"jitter_seconds: {seconds}"
        ),
        encoding="utf-8",
    )
    return str(path)


def test_the_next_poll_is_timed_from_the_start_of_this_one(tmp_path):
    """Sleeping a full interval after a 2-second poll would make every period 32s."""
    config = load_config(config_file(tmp_path))

    assert _sleep_for(config, dt.timedelta(seconds=30), elapsed=2.0) == 28.0


def test_jitter_is_centred_so_the_average_period_is_the_interval(tmp_path):
    config = load_config(_with_jitter(tmp_path, 6))
    random.seed(1234)

    naps = [_sleep_for(config, dt.timedelta(seconds=30)) for _ in range(4000)]

    assert min(naps) >= 27.0 and max(naps) <= 33.0
    assert statistics.mean(naps) == pytest.approx(30.0, abs=0.15)


def test_no_interval_can_turn_into_a_request_storm(tmp_path):
    config = load_config(config_file(tmp_path))

    assert _sleep_for(config, dt.timedelta(0)) == MIN_SLEEP
    assert _sleep_for(config, dt.timedelta(seconds=30), elapsed=60.0) == MIN_SLEEP


# --------------------------------------------------------------------------
# The loop, on a fake clock
# --------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    """A shared fake instant. Returns a setter; polls are recorded as they happen."""
    state = {"now": None, "polls": []}

    def utcnow():
        return state["now"]

    def sleep(seconds):
        state["now"] += dt.timedelta(seconds=max(seconds, 0))

    real_poll = main_module.poll_once

    def counting_poll(config, st, site, *, now, **kwargs):
        state["polls"].append(now)
        return real_poll(config, st, site, now=now, **kwargs)

    monkeypatch.setattr(main_module, "_utcnow", utcnow)
    monkeypatch.setattr(main_module.time, "sleep", sleep)
    monkeypatch.setattr(main_module, "poll_once", counting_poll)
    monkeypatch.setenv("SITE_PROFILE", SITE_YAML)
    monkeypatch.setenv("TEST_WEBHOOK", WEBHOOK)

    def start(at: dt.datetime):
        state["now"] = at
        return state

    return start


def run_loop(tmp_path, config_path: str, minutes: float, *extra: str) -> int:
    return main([
        "--loop", "--max-runtime", str(minutes),
        "--config", config_path,
        "--state", str(tmp_path / "seen.json"),
        "--fixture", str(FIXTURES / "primary_live.json"),
        *extra,
    ])


SATURDAY_NOON = dt.datetime(2026, 8, 1, 16, 0, tzinfo=dt.UTC)  # 12:00 EDT, no window


def test_without_the_drop_watch_a_weekend_job_exits_without_polling(tmp_path, clock):
    state = clock(SATURDAY_NOON)

    assert run_loop(tmp_path, config_file(tmp_path), 16, "--dry-run") == 0
    assert state["polls"] == []


def test_the_drop_watch_polls_outside_every_window(tmp_path, clock):
    state = clock(SATURDAY_NOON)
    path = config_file(tmp_path, "  drop_watch_minutes: 5\n")

    assert run_loop(tmp_path, path, 15, "--dry-run") == 0

    offsets = [(t - SATURDAY_NOON).total_seconds() / 60 for t in state["polls"]]
    assert offsets == [0, 5, 10, 15]


def test_once_outside_the_window_polls_when_the_drop_watch_is_on(tmp_path, clock):
    state = clock(SATURDAY_NOON)
    path = config_file(tmp_path, "  drop_watch_minutes: 5\n")

    main(["--once", "--dry-run", "--config", path,
          "--state", str(tmp_path / "seen.json"),
          "--fixture", str(FIXTURES / "primary_live.json")])

    assert len(state["polls"]) == 1


MONDAY_TEN = dt.datetime(2026, 7, 27, 14, 0, tzinfo=dt.UTC)  # 10:00 EDT

SPLIT_WINDOWS = """
    - days: [mon]
      start: "10:00"
      end: "11:00"
      interval_minutes: 30
    - days: [mon]
      start: "12:00"
      end: "13:00"
      interval_minutes: 30
"""


def test_drop_watch_polls_do_not_count_against_the_days_schedule(tmp_path, clock):
    """Between two windows the day is open but no window is. Polls made there are the
    drop watch's, and counting them would let polling outside the windows hide a
    shortfall inside them."""
    state = clock(MONDAY_TEN)
    path = config_file(tmp_path, "  drop_watch_minutes: 10\n", windows=SPLIT_WINDOWS)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(responses.POST, WEBHOOK, status=204)
        assert run_loop(tmp_path, path, 150) == 0

    times = [t.astimezone(dt.timezone(dt.timedelta(hours=-4))).strftime("%H:%M")
             for t in state["polls"]]
    assert times == ["10:00", "10:30", "11:00", "11:10", "11:20", "11:30", "11:40",
                     "11:50", "12:00", "12:30"]
    day = load(tmp_path / "seen.json").day
    assert day.date == "2026-07-27"
    assert day.polls == 4  # 10:00, 10:30, 12:00, 12:30 - the windows alone
