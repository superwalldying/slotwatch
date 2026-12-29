"""Checkout links, the page behind them, and what the alerts say about drops and lifetimes.

An alert's link opens the booking site itself with the rows in the fragment; the userscript
that docs/go.html hands out does the ordering. What is pinned here is what the *bot* puts in
the links, and that the page stays generic. The orders the bot places are in test_autobuy.py.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import responses

from slotwatch.config import load_config
from slotwatch.format import (
    CHECKOUT_MAX_ROWS,
    build_day_end,
    build_order_payload,
    build_payload,
    checkout_groups,
    checkout_link,
    checkout_setup_link,
    describe_duration,
    link_key,
    pay_link,
)
from slotwatch.main import day_tick, poll_once, run_test_ping
from slotwatch.models import Availability, Event, EventType, Order, OrderStatus
from slotwatch.state import State, open_day

from .conftest import FIXTURES, SITE, TARGET_GAME_ID, parse

GO = "https://example.github.io/slotwatch/go.html"
BOOK = "https://booking.invalid/openplay/VB"
WEBHOOK = "https://discord.com/api/webhooks/x/y"
KEY = link_key(WEBHOOK)
NOW = dt.datetime(2026, 7, 26, 17, 0, tzinfo=dt.UTC)
GO_PAGE = Path(__file__).resolve().parents[1] / "docs" / "go.html"


@pytest.fixture
def live(load):
    return parse(load("primary_live.json"), tab="primary")


@pytest.fixture
def reopened(load):
    return parse(load("primary_reopened.json"), tab="primary")


def ids_in(link: str) -> list[str]:
    return parse_qs(urlsplit(link).fragment)["slotwatch"][0].split(",")


def ids_of(slots) -> list[str]:
    return [s.game_id for s in slots]


# --------------------------------------------------------------------------
# checkout_link
# --------------------------------------------------------------------------


def test_no_page_or_no_key_means_no_link(live):
    assert checkout_link("", live.slots[:1], KEY) is None
    assert checkout_link(BOOK, live.slots[:1], None) is None


def test_a_link_opens_the_booking_site_with_the_rows_and_the_key(live):
    link = checkout_link(BOOK, live.slots[:2], KEY)

    assert link.startswith(BOOK + "#")
    assert ids_in(link) == ids_of(live.slots[:2])
    assert parse_qs(urlsplit(link).fragment)["k"] == [KEY]


def test_a_link_never_carries_more_rows_than_one_order_takes(live):
    assert len(ids_in(checkout_link(BOOK, live.slots[:7], KEY))) == CHECKOUT_MAX_ROWS


def test_unusable_ids_are_left_out(live):
    broken = dataclasses.replace(live.slots[0], game_id="16193&k=x")

    assert checkout_link(BOOK, [broken], KEY) is None
    assert ids_in(checkout_link(BOOK, [broken, live.slots[1]], KEY)) == [live.slots[1].game_id]


def test_the_key_is_stable_and_does_not_reveal_the_webhook():
    assert link_key(WEBHOOK) == KEY
    assert re.fullmatch(r"[0-9a-f]{16}", KEY)
    assert link_key(WEBHOOK + "z") != KEY
    assert link_key("") is None and link_key(None) is None


def test_the_setup_link_carries_the_address_and_the_key():
    fragment = parse_qs(urlsplit(checkout_setup_link(GO, SITE.api_url, KEY)).fragment)

    assert fragment == {"setup": [SITE.api_url], "k": [KEY]}
    assert checkout_setup_link(GO, "", KEY) is None
    assert checkout_setup_link(None, SITE.api_url, KEY) is None
    assert checkout_setup_link(GO, SITE.api_url, None) is None


def test_a_payment_link_carries_the_token_untouched():
    assert pay_link(GO, "aB+/9_-.=") == f"{GO}#pay=aB+/9_-.="


@pytest.mark.parametrize("token", ["", "a b", "a)b", "a&b", "x" * 3001])
def test_a_token_that_would_break_the_link_makes_none(token):
    assert pay_link(GO, token) is None


@pytest.mark.parametrize("base, token", [(None, "tok"), (GO, "bad token")])
def test_a_held_spot_without_a_payment_link_still_says_what_to_do(live, base, token):
    payload = build_order_payload(
        Order(OrderStatus.HELD, live.slots[:1], token),
        origin="https://booking.invalid", checkout_base=base,
    )

    assert "https://booking.invalid) and check out there" in payload["embeds"][0]["description"]


def test_an_unconfirmed_order_says_to_look_before_buying_again(live):
    payload = build_order_payload(
        Order(OrderStatus.UNSURE, live.slots[:1]), origin="https://booking.invalid"
    )

    assert "never confirmed" in payload["content"]
    assert "/profile/reservations) before you buy it by hand" in payload["embeds"][0]["description"]


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------


def slot_of(result, game_id):
    return next(s for s in result.slots if s.game_id == game_id)


def test_an_opening_alert_carries_a_checkout_link(reopened):
    event = Event(type=EventType.REOPENED, slot=slot_of(reopened, TARGET_GAME_ID),
                  previous=Availability.SOLD_OUT)

    description = build_payload([event], book_url=BOOK, checkout_key=KEY)["embeds"][0]["description"]

    assert f"[⚡ Checkout]({BOOK}#slotwatch={TARGET_GAME_ID}&k={KEY})" in description


def test_no_key_no_link(reopened):
    event = Event(type=EventType.REOPENED, slot=slot_of(reopened, TARGET_GAME_ID),
                  previous=Availability.SOLD_OUT)

    assert "Checkout" not in build_payload([event], book_url=BOOK)["embeds"][0]["description"]


def test_several_openings_get_one_combined_link(reopened):
    open_rows = [s for s in reopened.slots if s.availability.is_bookable][:3]
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in open_rows]

    description = build_payload(events, book_url=BOOK, checkout_key=KEY)["embeds"][0]["description"]

    assert "Check out all 3 in one tap" in description


def test_a_listing_alert_says_not_open_yet_and_offers_no_checkout(live):
    full = [s for s in live.slots if s.availability is Availability.SOLD_OUT][:2]
    events = [Event(type=EventType.LISTED, slot=s) for s in full]

    payload = build_payload(events, book_url=BOOK, checkout_key=KEY, mention="<@12345>")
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
        f"  checkout_link_base: {GO}\n"
        "rules:\n"
        "  - name: target\n    level: Intermediate - Court 1\n"
        "    time: 4:00 pm - 7:30 pm\n    triggers: [reopened]\n",
        encoding="utf-8",
    )
    config = load_config(path)
    live = (FIXTURES / "primary_live.json").read_text(encoding="utf-8")
    reopened = (FIXTURES / "primary_reopened.json").read_text(encoding="utf-8")
    state, _ = poll_once(config, State(), SITE, now=NOW, fixture=live, dry_run=True)

    with responses.RequestsMock() as mock:
        mock.add(responses.POST, WEBHOOK, status=204)
        _, sent = poll_once(config, state, SITE, now=NOW, fixture=reopened,
                            webhook_url=WEBHOOK)
        body = mock.calls[0].request.body.decode()

    assert [e.slot.game_id for e in sent] == [TARGET_GAME_ID]
    assert f"{BOOK}#slotwatch={TARGET_GAME_ID}&k={KEY}" in body


def test_a_dry_run_keeps_the_key_out_of_the_log(tmp_path, caplog):
    """Dry runs log what they would post, and Actions logs are public."""
    path = tmp_path / "rules.yaml"
    path.write_text(
        f"notify:\n  checkout_link_base: {GO}\nrules:\n  - name: any\n", encoding="utf-8"
    )
    caplog.set_level("INFO")
    config = load_config(path)
    reopened = (FIXTURES / "primary_reopened.json").read_text(encoding="utf-8")

    poll_once(config, State(seeded=True, slots={TARGET_GAME_ID: "sold_out"}), SITE, now=NOW,
              fixture=reopened, dry_run=True, webhook_url=WEBHOOK)
    run_test_ping(config, SITE, webhook_url=WEBHOOK, mention=None, dry_run=True,
                  fixture=reopened)

    assert "would post" in caplog.text
    assert KEY not in caplog.text


# --------------------------------------------------------------------------
# The deploy check hands over the setup link
# --------------------------------------------------------------------------


def test_the_deploy_check_offers_setup_and_reports_auto_checkout(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(f"notify:\n  checkout_link_base: {GO}\nrules: []\n", encoding="utf-8")

    with responses.RequestsMock() as mock:
        mock.add(responses.POST, WEBHOOK, status=204)
        run_test_ping(load_config(path), SITE, webhook_url=WEBHOOK, mention=None, dry_run=False,
                      fixture=(FIXTURES / "primary_live.json").read_text(encoding="utf-8"))
        body = mock.calls[0].request.body.decode()

    assert f"[set up this browser]({checkout_setup_link(GO, SITE.api_url, KEY)})" in body
    assert "Auto-checkout: off." in body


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
# docs/go.html stays generic, and agrees with the bot
# --------------------------------------------------------------------------

# How the page and its userscript behave was checked in a real browser against a stand-in
# site on 2026-12-28. These pin the parts a later edit could quietly undo.


def test_the_checkout_page_names_no_site():
    """The repo is public precisely so it never names the target. The one address here is
    the card processor's, which half the web uses."""
    text = GO_PAGE.read_text(encoding="utf-8")

    assert set(re.findall(r"https?://[A-Za-z0-9.-]+", text)) == {"https://accept.authorize.net"}


def test_forms_only_ever_post_to_the_card_processor():
    """A link supplies a token, never an address, so neither page can be made a relay."""
    text = GO_PAGE.read_text(encoding="utf-8")

    assert set(re.findall(r"form\.action = (.+);", text)) == {"PAY_URL"}
    assert set(re.findall(r"PAY_URL = (.+);", text)) == {
        '"https://accept.authorize.net/payment/payment"'
    }


def test_the_userscript_agrees_with_the_bot():
    text = GO_PAGE.read_text(encoding="utf-8")

    assert f"ids.length > {CHECKOUT_MAX_ROWS}" in text
    assert 'link.get("slotwatch")' in text and 'link.get("k") !== KEY' in text
    assert "cartGameIDs: rows, shouldUseWallet: true" in text


# --------------------------------------------------------------------------
# A drop on both tabs must still be one deliverable message
# --------------------------------------------------------------------------


def test_a_drop_on_two_tabs_at_once_stays_inside_discords_total_limit(load):
    """Each embed fit its own limit, but two full ones together came to ~7,500
    characters. Discord rejects the whole message past 6,000, a rejected alert is not
    recorded, and so it would have been retried and rejected on every poll for as long
    as the batch stayed listed."""
    from slotwatch.format import TOTAL_LIMIT, payload_size

    rows = parse(load("archived_110_rows.json"), tab="primary").slots
    events = [Event(type=EventType.LISTED, slot=s) for s in rows[:60]] + [
        Event(type=EventType.NEW_SLOT, slot=dataclasses.replace(s, tab="beacon"))
        for s in rows[60:]
    ]

    payload = build_payload(
        events, mention="<@12345>", checkout_key=KEY,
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
    rows = parse(load("archived_110_rows.json"), tab="primary").slots
    return [dataclasses.replace(s, availability=Availability.OPEN) for s in rows]


def links_in(description: str) -> list[str]:
    return re.findall(r"\]\((https://booking\.invalid/[^)]+#slotwatch=[^)]+)\)", description)


def test_rows_split_into_groups_of_four_in_order(many):
    groups = checkout_groups(BOOK, many[:9], KEY)

    assert [len(rows) for rows, _ in groups] == [4, 4, 1]
    assert [v for _, link in groups for v in ids_in(link)] == ids_of(many[:9])


def test_a_malformed_row_is_dropped_before_grouping(many):
    """Otherwise it would hold a place in a group and push a good row into a fifth."""
    rows = [dataclasses.replace(many[0], game_id="?")] + many[1:5]

    groups = checkout_groups(BOOK, rows, KEY)

    assert [len(r) for r, _ in groups] == [4]
    assert ids_in(groups[0][1]) == ids_of(many[1:5])


def test_no_key_no_groups(many):
    assert checkout_groups(BOOK, many[:5], None) == []


def test_an_eight_row_drop_gets_two_links_covering_every_row(many):
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:8]]

    description = build_payload(events, book_url=BOOK, checkout_key=KEY)["embeds"][0]["description"]

    assert "Check out all 8 in 2 taps" in description
    assert "each tap is its own payment" in description
    group_links = [link for link in links_in(description) if len(ids_in(link)) > 1]
    assert [ids_in(link) for link in group_links] == [
        ids_of(many[0:4]),
        ids_of(many[4:8]),
    ]
    first, last = many[0].date_raw, many[3].date_raw
    span = first if first == last else f"{first} – {last}"
    assert f"⚡ [{span} · 4 rows](" in description


def test_a_lone_row_left_over_says_so(many):
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:5]]

    description = build_payload(events, book_url=BOOK, checkout_key=KEY)["embeds"][0]["description"]

    assert "Check out all 5 in 2 taps" in description
    assert "· 1 row]" in description


def test_up_to_four_rows_keep_a_single_link(many):
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:4]]

    description = build_payload(events, book_url=BOOK, checkout_key=KEY)["embeds"][0]["description"]

    assert "Check out all 4 in one tap" in description
    assert "taps" not in description


def test_the_group_links_survive_when_the_row_list_is_cut(many):
    """The list of rows is trimmed to fit Discord; the links are what still cover the
    rows that were trimmed, so they are charged first and always shown."""
    events = [Event(type=EventType.NEW_SLOT, slot=s) for s in many[:20]]

    description = build_payload(events, book_url=BOOK, checkout_key=KEY)["embeds"][0]["description"]

    assert "more_" in description  # the row list really was cut
    assert "Check out all 20 in 5 taps" in description
    covered = [v for link in links_in(description) if len(ids_in(link)) > 1
               for v in ids_in(link)]
    assert covered == ids_of(many[:20])
