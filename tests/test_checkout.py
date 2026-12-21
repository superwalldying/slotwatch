"""One-tap checkout links, and what the alerts say about drops and lifetimes.

The links point at docs/go.html, which posts the booking site's own form from your
browser. What is pinned here is what the *bot* puts in them - the rows' checkbox values
and nothing else - and that the page itself stays generic.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import responses

from slotwatch.config import load_config
from slotwatch.format import (
    CHECKOUT_MAX_ROWS,
    build_day_end,
    build_payload,
    checkout_groups,
    checkout_link,
    checkout_setup_link,
    describe_duration,
)
from slotwatch.main import day_tick, poll_once, run_test_ping
from slotwatch.models import Availability, Event, EventType
from slotwatch.parse import parse_table
from slotwatch.state import State, open_day

from .conftest import CAPTURE_DAY, FIXTURES, SITE, TARGET_GAME_ID

BASE = "https://example.github.io/slotwatch/go.html"
WEBHOOK = "https://discord.com/api/webhooks/x/y"
NOW = dt.datetime(2026, 7, 26, 17, 0, tzinfo=dt.UTC)
GO_PAGE = Path(__file__).resolve().parents[1] / "docs" / "go.html"


@pytest.fixture
def live(load):
    return parse_table(load("primary_live.html"), today=CAPTURE_DAY, tab="primary")


@pytest.fixture
def reopened(load):
    return parse_table(load("primary_reopened.html"), today=CAPTURE_DAY, tab="primary")


def values_in(link: str) -> list[str]:
    fragment = parse_qs(urlsplit(link).fragment)
    return fragment["g"][0].split(",")


# --------------------------------------------------------------------------
# The parser keeps what the form posts
# --------------------------------------------------------------------------


def test_every_row_keeps_its_full_checkbox_value(live):
    assert all(re.fullmatch(r"\d+#\d+#\d+\.\d+", s.form_value) for s in live.slots)
    assert all(s.form_value.split("#")[0] == s.game_id for s in live.slots)


def test_a_sold_out_row_still_has_its_value(live):
    """The checkbox is disabled on the site, but its value is in the page - which is
    what lets the preview link be tested while everything is sold out."""
    full = [s for s in live.slots if s.availability is Availability.SOLD_OUT]

    assert full and all(s.radio_disabled and s.form_value for s in full)


# --------------------------------------------------------------------------
# checkout_link
# --------------------------------------------------------------------------


def test_no_base_means_no_link(live):
    assert checkout_link(None, live.slots[:1]) is None
    assert checkout_link("", live.slots[:1]) is None


def test_a_link_carries_the_rows_values_and_game_type(live):
    link = checkout_link(BASE, live.slots[:2], game_type=1)

    assert link.startswith(BASE + "#")
    assert values_in(link) == [s.form_value for s in live.slots[:2]]
    assert parse_qs(urlsplit(link).fragment)["t"] == ["1"]
    assert "review" not in link


def test_a_link_never_carries_more_rows_than_the_form_accepts(live):
    link = checkout_link(BASE, live.slots[:7])

    assert len(values_in(link)) == CHECKOUT_MAX_ROWS


def test_malformed_values_are_left_out(live):
    broken = dataclasses.replace(live.slots[0], form_value="16193")

    assert checkout_link(BASE, [broken]) is None
    assert values_in(checkout_link(BASE, [broken, live.slots[1]])) == [live.slots[1].form_value]


def test_the_hash_in_each_value_is_encoded(live):
    """A raw '#' inside a fragment is not valid in a URL and Discord may cut the link."""
    link = checkout_link(BASE, live.slots[:1])

    assert urlsplit(link).fragment.count("#") == 0
    assert "%23" in link


def test_review_links_say_so(live):
    assert checkout_link(BASE, live.slots[:1], review=True).endswith("&review=1")


def test_the_setup_link_carries_the_address_and_nothing_else():
    link = checkout_setup_link(BASE, "https://booking.invalid/registration-payment/")

    fragment = parse_qs(urlsplit(link).fragment)
    assert list(fragment) == ["setup"]
    assert unquote(fragment["setup"][0]) == "https://booking.invalid/registration-payment/"
    assert checkout_setup_link(BASE, "") is None
    assert checkout_setup_link(None, "https://x.invalid/") is None


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------


def slot_of(result, game_id):
    return next(s for s in result.slots if s.game_id == game_id)


def test_an_opening_alert_carries_a_checkout_link(reopened):
    event = Event(type=EventType.REOPENED, slot=slot_of(reopened, TARGET_GAME_ID),
                  previous=Availability.SOLD_OUT)

    description = build_payload([event], checkout_base=BASE)["embeds"][0]["description"]

    assert "[⚡ Checkout](" in description
    assert "%23" in description


def test_no_base_no_link(reopened):
    event = Event(type=EventType.REOPENED, slot=slot_of(reopened, TARGET_GAME_ID),
                  previous=Availability.SOLD_OUT)

    assert "Checkout" not in build_payload([event])["embeds"][0]["description"]


def test_several_openings_get_one_combined_link(reopened):
    open_rows = [s for s in reopened.slots if s.availability.is_bookable][:3]
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in open_rows]

    description = build_payload(events, checkout_base=BASE)["embeds"][0]["description"]

    assert "Check out all 3 in one tap" in description


def test_a_listing_alert_says_not_open_yet_and_offers_no_checkout(live):
    full = [s for s in live.slots if s.availability is Availability.SOLD_OUT][:2]
    events = [Event(type=EventType.LISTED, slot=s) for s in full]

    payload = build_payload(events, checkout_base=BASE, mention="<@12345>")
    embed = payload["embeds"][0]

    assert embed["title"].startswith("🗓️ New dates listed, not open yet")
    assert "not open yet" in embed["description"]
    assert "Checkout" not in embed["description"]
    assert "2 new dates listed, not open yet" in payload["content"]
    assert payload["content"].startswith("<@12345>")


def test_a_release_reads_as_just_released(reopened):
    event = Event(type=EventType.NEW_SLOT, slot=slot_of(reopened, TARGET_GAME_ID),
                  previous=Availability.SOLD_OUT)

    assert "just released" in build_payload([event])["embeds"][0]["description"]


def test_poll_once_puts_the_link_on_a_real_reopening(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(
        "poll:\n  tabs: [primary]\n"
        "notify:\n  webhook_url_env: TEST_WEBHOOK\n"
        f"  checkout_link_base: {BASE}\n"
        "rules:\n"
        "  - name: target\n    level: Intermediate - Court 1\n"
        "    time: 4:00 pm - 7:30 pm\n    triggers: [reopened]\n",
        encoding="utf-8",
    )
    config = load_config(path)
    live_html = (FIXTURES / "primary_live.html").read_text(encoding="utf-8", errors="replace")
    reopened_html = (FIXTURES / "primary_reopened.html").read_text(
        encoding="utf-8", errors="replace"
    )
    state, _ = poll_once(config, State(), SITE, now=NOW, fixture=live_html, dry_run=True)

    with responses.RequestsMock() as mock:
        mock.add(responses.POST, WEBHOOK, status=204)
        _, sent = poll_once(config, state, SITE, now=NOW, fixture=reopened_html,
                            webhook_url=WEBHOOK)
        body = mock.calls[0].request.body.decode()

    assert [e.slot.game_id for e in sent] == [TARGET_GAME_ID]
    assert BASE in body
    assert f"{TARGET_GAME_ID}%2324" in body


# --------------------------------------------------------------------------
# The deploy check hands over setup and a preview
# --------------------------------------------------------------------------


def test_the_deploy_check_offers_setup_and_a_preview_while_everything_is_full(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(
        "poll:\n  tabs: [primary]\n"
        "notify:\n  webhook_url_env: TEST_WEBHOOK\n"
        f"  checkout_link_base: {BASE}\n"
        "rules:\n"
        "  - name: target\n    level: Intermediate - Court 1\n"
        "    time: 4:00 pm - 7:30 pm\n",
        encoding="utf-8",
    )
    site = dataclasses.replace(SITE, checkout_url="https://booking.invalid/registration-payment/")
    live_html = (FIXTURES / "primary_live.html").read_text(encoding="utf-8", errors="replace")

    with responses.RequestsMock() as mock:
        mock.add(responses.POST, WEBHOOK, status=204)
        run_test_ping(load_config(path), site, webhook_url=WEBHOOK, mention=None,
                      dry_run=False, fixture=live_html)
        body = mock.calls[0].request.body.decode()

    assert "set up this browser" in body
    assert "preview a filled form" in body
    assert "review=1" in body
    # The first watched row in the capture, Sun 07/26, is sold out - and is still the
    # one previewed, because its value is in the page even though its box is disabled.
    assert "g=16196%2324%2316.0&t=1&review=1" in body


# --------------------------------------------------------------------------
# The closing report says how fast spots went
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "seconds, text",
    [(20, "<1 min"), (60, "1 min"), (4 * 60 + 59, "4 min"), (3600, "1 h"), (7500, "2 h 5 min")],
)
def test_describe_duration(seconds, text):
    assert describe_duration(dt.timedelta(seconds=seconds)) == text


def test_the_closing_report_has_no_openings_line_on_a_quiet_day():
    payload = build_day_end(date_label="Mon 27 Jul", polls=840, expected=840)

    assert "filled" not in payload["embeds"][0]["description"]


def test_the_closing_report_summarises_how_fast_openings_filled():
    payload = build_day_end(
        date_label="Mon 27 Jul", polls=840, expected=840,
        filled=[dt.timedelta(seconds=20), dt.timedelta(minutes=12), dt.timedelta(minutes=4)],
        releases=1,
    )
    description = payload["embeds"][0]["description"]

    assert "Openings that filled today: **3** — fastest <1 min, median 4 min." in description
    assert "1 of them was a new release." in description


def test_day_tick_reports_only_the_openings_that_filled_that_day(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(
        "poll:\n  tabs: [primary]\n  timezone: America/New_York\n"
        "  windows:\n    - days: [mon]\n      start: '10:00'\n      end: '17:00'\n"
        "      interval_seconds: 30\n"
        "notify:\n  webhook_url_env: TEST_WEBHOOK\nrules: []\n",
        encoding="utf-8",
    )
    config = load_config(path)

    def lifetime(opened: dt.datetime, minutes: int, listed=None) -> dict:
        return {"game_id": "1", "tab": "primary", "listed": listed,
                "opened": opened.isoformat(), "last_open": opened.isoformat(),
                "gone_by": (opened + dt.timedelta(minutes=minutes)).isoformat()}

    monday = dt.datetime(2026, 7, 27, 15, 0, tzinfo=dt.UTC)  # 11:00 EDT
    state = dataclasses.replace(
        open_day(State(seeded=True), "2026-07-27"),
        lifetimes=[
            lifetime(monday - dt.timedelta(days=3), 2),  # an earlier day: not counted
            lifetime(monday, 3),
            lifetime(monday + dt.timedelta(hours=2), 30, listed=monday.isoformat()),
        ],
    )

    with responses.RequestsMock() as mock:
        mock.add(responses.POST, WEBHOOK, status=204)
        day_tick(config, state, now=dt.datetime(2026, 7, 27, 21, 1, tzinfo=dt.UTC),
                 webhook_url=WEBHOOK)
        body = mock.calls[0].request.body.decode()

    assert "Openings that filled today: **2**" in body
    assert "fastest 3 min" in body
    assert "1 of them was a new release" in body


# --------------------------------------------------------------------------
# docs/go.html stays generic and agrees with the bot
# --------------------------------------------------------------------------


def test_the_checkout_page_names_no_site():
    """The repo is public precisely so it never names the target. The page learns where
    to post from setup in your own browser, never from this file."""
    text = GO_PAGE.read_text(encoding="utf-8")

    assert re.findall(r"https?://[A-Za-z0-9-]+\.[A-Za-z0-9.-]+", text) == []


def test_the_checkout_page_posts_the_sites_own_field_names():
    text = GO_PAGE.read_text(encoding="utf-8")

    for name in ("f_GameTypeID", "All_GameID", "f_GameID", "f_first_name",
                 "f_last_name", "f_email", "f_cemail", "I_agree"):
        assert f'"{name}"' in text, name


def test_the_checkout_page_and_the_bot_agree_on_limits_and_shapes():
    text = GO_PAGE.read_text(encoding="utf-8")

    assert f"const MAX_ROWS = {CHECKOUT_MAX_ROWS};" in text
    assert r"const VALUE_RE = /^\d+#\d+#\d+(\.\d+)?$/;" in text


def test_the_checkout_page_never_takes_its_target_from_a_checkout_link():
    """Only setup sets the address. A link that could also say where to post would make
    the page a relay for submitting forms to any site."""
    text = GO_PAGE.read_text(encoding="utf-8")

    assert "form.action = setup.target;" in text
    assert re.search(r"form\.action\s*=", text.replace("form.action = setup.target;", "")) is None


# --------------------------------------------------------------------------
# A drop on both tabs must still be one deliverable message
# --------------------------------------------------------------------------


def test_a_drop_on_two_tabs_at_once_stays_inside_discords_total_limit(load):
    """Each embed fit its own limit, but two full ones together came to ~7,500
    characters. Discord rejects the whole message past 6,000, a rejected alert is not
    recorded, and so it would have been retried and rejected on every poll for as long
    as the batch stayed listed."""
    from slotwatch.format import TOTAL_LIMIT, payload_size

    rows = parse_table(load("archived_110_rows.html"), today=CAPTURE_DAY, tab="primary").slots
    events = [Event(type=EventType.LISTED, slot=s) for s in rows[:60]] + [
        Event(type=EventType.NEW_SLOT, slot=dataclasses.replace(s, tab="beacon"))
        for s in rows[60:]
    ]

    payload = build_payload(
        events, mention="<@12345>", checkout_base=BASE,
        tab_display={"primary": ("Sunday sessions", "https://booking.invalid/a"),
                     "beacon": ("Beacon", "https://booking.invalid/b")},
    )

    assert payload_size(payload) <= TOTAL_LIMIT
    for embed in payload["embeds"]:
        assert "more_" in embed["description"]
        assert "Book now" in embed["description"]
    beacon = payload["embeds"][1]["description"]
    assert "Check out all 50 in 13 taps" in beacon
    assert "more past these" in beacon


# --------------------------------------------------------------------------
# More than one checkout's worth
# --------------------------------------------------------------------------


@pytest.fixture
def many(load):
    """110 real rows with real values, opened, to stand in for a big drop."""
    rows = parse_table(load("archived_110_rows.html"), today=CAPTURE_DAY, tab="primary").slots
    return [dataclasses.replace(s, availability=Availability.OPEN) for s in rows]


def links_in(description: str) -> list[str]:
    return re.findall(r"\]\((https://example\.github\.io/[^)]+)\)", description)


def test_rows_split_into_groups_of_four_in_order(many):
    groups = checkout_groups(BASE, many[:9])

    assert [len(rows) for rows, _ in groups] == [4, 4, 1]
    assert [v for _, link in groups for v in values_in(link)] == [
        s.form_value for s in many[:9]
    ]


def test_a_malformed_row_is_dropped_before_grouping(many):
    """Otherwise it would hold a place in a group and push a good row into a fifth."""
    rows = [dataclasses.replace(many[0], form_value="16193")] + many[1:5]

    groups = checkout_groups(BASE, rows)

    assert [len(r) for r, _ in groups] == [4]
    assert values_in(groups[0][1]) == [s.form_value for s in many[1:5]]


def test_no_base_no_groups(many):
    assert checkout_groups(None, many[:5]) == []


def test_an_eight_row_drop_gets_two_links_covering_every_row(many):
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:8]]

    description = build_payload(events, checkout_base=BASE)["embeds"][0]["description"]

    assert "Check out all 8 in 2 taps" in description
    assert "each tap is its own payment" in description
    group_links = [link for link in links_in(description) if len(values_in(link)) > 1]
    assert [values_in(link) for link in group_links] == [
        [s.form_value for s in many[0:4]],
        [s.form_value for s in many[4:8]],
    ]
    first, last = many[0].date_raw, many[3].date_raw
    span = first if first == last else f"{first} – {last}"
    assert f"⚡ [{span} · 4 rows](" in description


def test_a_lone_row_left_over_says_so(many):
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:5]]

    description = build_payload(events, checkout_base=BASE)["embeds"][0]["description"]

    assert "Check out all 5 in 2 taps" in description
    assert "· 1 row]" in description


def test_up_to_four_rows_keep_a_single_link(many):
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:4]]

    description = build_payload(events, checkout_base=BASE)["embeds"][0]["description"]

    assert "Check out all 4 in one tap" in description
    assert "taps" not in description


def test_the_group_links_survive_when_the_row_list_is_cut(many):
    """The list of rows is trimmed to fit Discord; the links are what still cover the
    rows that were trimmed, so they are charged first and always shown."""
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:20]]

    description = build_payload(events, checkout_base=BASE)["embeds"][0]["description"]

    assert "more_" in description  # the row list really was cut
    assert "Check out all 20 in 5 taps" in description
    covered = [v for link in links_in(description) if len(values_in(link)) > 1
               for v in values_in(link)]
    assert covered == [s.form_value for s in many[:20]]
