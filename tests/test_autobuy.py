"""Auto-checkout: the one part of the bot that spends money.

The account API here is a stand-in written from the site's own page script. No real order
has ever been placed by these tests or to write them.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
from decimal import Decimal

import pytest
import requests
import responses

from slotwatch.checkout import Account, Buyer, Standing, parse_cookie, why_not
from slotwatch.config import CheckoutConfig, load_config
from slotwatch.main import build_buyer, describe_checkout, main, poll_once
from slotwatch.models import Availability, Event, EventType, OrderStatus, Slot, WatchRule
from slotwatch.state import State, load, mark_checkout, merge, recent_checkouts, save

from .conftest import SITE

API = "https://booking.invalid/API/portal"
WALLET, GAMES, ORDER = (
    f"{API}/{p}" for p in ("getWalletBalance", "getUserPurchasedGames", "openPlayStartCheckout")
)
WEBHOOK = "https://discord.com/api/webhooks/x/y"
GO = "https://example.github.io/slotwatch/go.html"

NOW = dt.datetime(2027, 1, 4, 17, 0, tzinfo=dt.UTC)  # Mon 12:00 in New York
LOCAL = dt.datetime(2027, 1, 4, 12, 0)
FRIDAY = dt.date(2027, 1, 8)

RULE = WatchRule(name="Advanced", tab="beacon", level="Advanced", auto_buy=True)
POLICY = CheckoutConfig(enabled=True, max_per_day=4)


def slot(game_id="16854", **changes) -> Slot:
    base = dict(
        game_id=game_id, date_raw="Fri 01/08", date=FRIDAY, gym="Central Gym",
        level="Advanced", time_raw="7:30 pm - 10:00 pm", fee=Decimal("16.00"),
        availability=Availability.LIMITED, spaces_left=1, tab="beacon",
        start_time=dt.time(19, 30), end_time=dt.time(22, 0),
    )
    return Slot(**{**base, **changes})


def weekly(count: int) -> list[Slot]:
    """One slot on each of the next Fridays."""
    days = [FRIDAY + dt.timedelta(weeks=i) for i in range(count)]
    return [slot(str(100 + i), date=d, date_raw=f"{d:%a %m/%d}") for i, d in enumerate(days)]


def opened(*slots: Slot) -> list[Event]:
    return [Event(EventType.REOPENED, s, previous=Availability.SOLD_OUT) for s in slots]


def account(mock, balance=100, owned=()) -> None:
    mock.add(responses.GET, WALLET, json={"status": "Success", "result": balance})
    mock.add(responses.GET, GAMES, json={
        "status": "Success", "result": [{"gameID": g, "date": d} for g, d in owned],
    })


def bodies(mock) -> list[dict]:
    return [json.loads(c.request.body) for c in mock.calls if c.request.url == ORDER]


def run(events, *, policy=POLICY, rules=(RULE,), state=State(seeded=True)):
    buyer = Buyer(Account(SITE, "sid=abc"), policy)
    state, notes = buyer.handle(events, list(rules), state, now=NOW, now_local=LOCAL)
    return buyer, state, notes


@pytest.fixture
def api():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


# --------------------------------------------------------------------------
# The three ways an order ends
# --------------------------------------------------------------------------


def test_a_funded_wallet_buys_outright(api):
    account(api, balance=40)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 777})

    buyer, state, notes = run(opened(slot()))

    assert bodies(api) == [{"cartGameIDs": ["16854"], "shouldUseWallet": True}]
    order = next(c.request for c in api.calls if c.request.url == ORDER)
    assert order.headers["Cookie"] == "sid=abc"
    assert order.headers["Origin"] == "https://booking.invalid"
    assert [(o.status, o.ref) for o in buyer.outbox] == [(OrderStatus.BOUGHT, "777")]
    assert "16854" in state.checkouts
    assert notes == {}
    assert buyer.standing.balance == 24


def test_a_short_wallet_holds_the_spot_for_card_payment(api):
    account(api, balance=15.99)
    api.add(responses.POST, ORDER, json={"status": "Success", "token": "abc+/="})

    buyer, state, _ = run(opened(slot()))

    # The wallet is left alone: part-paying would tie it up in an order still waiting.
    assert bodies(api) == [{"cartGameIDs": ["16854"], "shouldUseWallet": False}]
    assert [(o.status, o.ref) for o in buyer.outbox] == [(OrderStatus.HELD, "abc+/=")]
    assert "16854" in state.checkouts


def test_a_refusal_is_reported_and_may_be_tried_again_later(api):
    account(api)
    api.add(responses.POST, ORDER, json={
        "status": "Error", "failedGames": [{"gameID": 16854, "error": "Session is full"}],
    })

    buyer, state, notes = run(opened(slot()))

    assert buyer.outbox == []
    assert notes == {"16854": "Session is full"}
    assert state.checkouts == {}


def test_no_hold_is_taken_when_holds_are_off(api):
    account(api, balance=0)

    buyer, _, notes = run(
        opened(slot()), policy=dataclasses.replace(POLICY, hold_unfunded=False)
    )

    assert bodies(api) == [] and buyer.outbox == []
    assert notes == {"16854": "wallet balance too low"}


# --------------------------------------------------------------------------
# Several at once
# --------------------------------------------------------------------------


def test_what_the_wallet_covers_is_ordered_apart_from_what_it_does_not(api):
    account(api, balance=33)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 1})
    api.add(responses.POST, ORDER, json={"status": "Success", "token": "tok"})

    buyer, _, _ = run(opened(*weekly(3)))

    assert bodies(api) == [
        {"cartGameIDs": ["100", "101"], "shouldUseWallet": True},
        {"cartGameIDs": ["102"], "shouldUseWallet": False},
    ]
    assert [o.status for o in buyer.outbox] == [OrderStatus.BOUGHT, OrderStatus.HELD]


def test_one_full_session_does_not_sink_the_rest(api):
    account(api)
    api.add(responses.POST, ORDER, json={
        "status": "Error", "failedGames": [{"gameID": 101, "error": "full"}],
    })
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 1})

    buyer, _, notes = run(opened(*weekly(3)))

    assert [b["cartGameIDs"] for b in bodies(api)] == [["100", "101", "102"], ["100", "102"]]
    assert [s.game_id for s in buyer.outbox[0].slots] == ["100", "102"]
    assert notes == {"101": "full"}


def test_an_order_never_exceeds_the_sites_four_rows(api):
    account(api, balance=500)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 1})

    run(opened(*weekly(6)), policy=dataclasses.replace(POLICY, max_per_day=10))

    assert [len(b["cartGameIDs"]) for b in bodies(api)] == [4, 2]


def test_the_daily_limit_takes_the_earliest_dates_and_counts_earlier_orders(api):
    account(api)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 1})
    state = mark_checkout(State(seeded=True), ["1"], now=NOW - dt.timedelta(hours=23))
    state = mark_checkout(state, ["2"], now=NOW - dt.timedelta(hours=1))

    _, _, notes = run(
        opened(*reversed(weekly(3))), state=state,
        policy=dataclasses.replace(POLICY, max_per_day=3),
    )

    assert bodies(api)[0]["cartGameIDs"] == ["100"]
    assert notes == {"101": "max_per_day reached", "102": "max_per_day reached"}


def test_two_sessions_on_one_day_are_never_both_bought(api):
    account(api)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 1})

    _, _, notes = run(opened(slot("1"), slot("2")))

    assert bodies(api) == [{"cartGameIDs": ["1"], "shouldUseWallet": True}]
    assert notes == {"2": "you already have a session that day"}


# --------------------------------------------------------------------------
# What it must not buy
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"status": "Cancelled"}, "marks it"),
        ({"date": None}, "could not be read"),
        ({"start_time": None}, "could not be read"),
        ({"fee": None}, "could not be read"),
        ({"fee": Decimal("25.01")}, "over max_fee"),
        ({"date": dt.date(2027, 1, 4)}, "starts in under 12 hours"),
        ({"date": dt.date(2027, 1, 3)}, "starts in under 12 hours"),  # already over
        ({"date": dt.date(2027, 1, 15)}, "skip_dates"),
        ({"date": dt.date(2027, 1, 22)}, "already have a session that day"),
        ({"game_id": "555"}, "already have it"),
        ({"game_id": "777"}, "already checked out once"),
    ],
)
def test_reasons_not_to_buy(changes, reason):
    policy = dataclasses.replace(POLICY, skip_dates=frozenset({dt.date(2027, 1, 15)}))
    standing = Standing(
        Decimal(100), owned_ids=frozenset({"555"}), owned_dates=frozenset({dt.date(2027, 1, 22)})
    )
    state = State(checkouts={"777": "2026-12-30T00:00:00+00:00"})

    assert why_not(slot(), policy, standing, state, now_local=LOCAL) is None
    why = why_not(slot(**changes), policy, standing, state, now_local=LOCAL)
    assert why is not None and reason in why


@pytest.mark.parametrize(
    "rule",
    [
        dataclasses.replace(RULE, auto_buy=False),
        dataclasses.replace(RULE, enabled=False),
        dataclasses.replace(RULE, level="Beginner"),
    ],
)
def test_only_a_matching_auto_buy_rule_buys(api, rule):
    buyer, _, notes = run(opened(slot()), rules=[rule])

    assert len(api.calls) == 0 and buyer.outbox == [] and notes == {}


def test_a_row_listed_full_is_not_bought(api):
    rule = dataclasses.replace(RULE, triggers=frozenset(EventType))

    run([Event(EventType.LISTED, slot())], rules=[rule])

    assert len(api.calls) == 0


# --------------------------------------------------------------------------
# No clear answer: never order twice
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        {"body": requests.ReadTimeout("slow")},
        {"body": requests.ConnectionError("reset")},
        {"body": "<html>502</html>", "status": 502},
    ],
)
@pytest.mark.parametrize(
    "owned, expected",
    [([], OrderStatus.UNSURE), ([(16854, "01/08/2027")], OrderStatus.BOUGHT)],
)
def test_a_lost_answer_is_settled_by_looking_not_by_ordering_again(api, failure, owned, expected):
    account(api)
    api.add(responses.POST, ORDER, **failure)
    buyer = Buyer(Account(SITE, "sid=abc"), POLICY)
    buyer.refresh(NOW)
    api.replace(responses.GET, GAMES, json={
        "status": "Success", "result": [{"gameID": g, "date": d} for g, d in owned],
    })

    state, _ = buyer.handle(opened(slot()), [RULE], State(seeded=True), now=NOW, now_local=LOCAL)

    assert len(bodies(api)) == 1
    assert [o.status for o in buyer.outbox] == [expected]
    assert "16854" in state.checkouts, "an order that may exist must not be repeated"


def test_an_order_that_never_connected_is_a_plain_failure(api):
    account(api)
    api.add(responses.POST, ORDER, body=requests.ConnectTimeout("no route"))

    buyer, state, notes = run(opened(slot()))

    assert buyer.outbox == [] and state.checkouts == {}
    assert notes == {"16854": "could not connect"}


# --------------------------------------------------------------------------
# The login
# --------------------------------------------------------------------------

BAD_AUTH = {"status": "Error", "badAuth": True, "message": "Try logging in again."}


def test_an_expired_login_buys_nothing_and_says_so(api):
    api.add(responses.GET, WALLET, json=BAD_AUTH)

    buyer, _, notes = run(opened(slot()))

    assert bodies(api) == []
    assert notes == {"16854": "login expired"}
    assert [e.type for e in buyer.notice()] == [EventType.ACCOUNT]


def test_a_login_that_expires_at_the_moment_of_ordering_is_caught(api):
    account(api)
    api.add(responses.POST, ORDER, json=BAD_AUTH)

    buyer, state, notes = run(opened(slot()))

    assert notes == {"16854": "login expired"}
    assert state.checkouts == {} and buyer.notice()


@pytest.mark.parametrize("games", [{"status": "Error"}, {"status": "Success", "result": [{}]}])
def test_nothing_is_bought_without_knowing_what_you_already_have(api, games):
    api.add(responses.GET, WALLET, json={"status": "Success", "result": 100})
    api.add(responses.GET, GAMES, json=games)

    _, _, notes = run(opened(slot()))

    assert bodies(api) == []
    assert notes == {"16854": "could not read your account"}


def test_a_blip_keeps_what_was_known_and_looks_again_soon(api):
    account(api)
    buyer = Buyer(Account(SITE, "sid=abc"), POLICY)
    buyer.tick(NOW)
    known = buyer.standing
    api.replace(responses.GET, WALLET, body=requests.ConnectionError("blip"))

    buyer.tick(NOW + dt.timedelta(minutes=5))  # not due yet
    calls = len(api.calls)
    buyer.tick(NOW + dt.timedelta(minutes=10))

    assert calls == 2 and len(api.calls) == 3
    assert buyer.standing is known and buyer.expired is False
    buyer.tick(NOW + dt.timedelta(minutes=11))
    assert len(api.calls) == 4


@pytest.mark.parametrize(
    "text, expected",
    [
        ("sid=abc", {"sid": "abc"}),
        ("Cookie: sid=s%3Aabc.def/+==; cf_x=1", {"sid": "s%3Aabc.def/+==", "cf_x": "1"}),
        ("  sid = abc ;", {"sid": "abc"}),
        ("eyJhbGciOi", {}),
        ("", {}),
    ],
)
def test_cookies_are_read_as_a_browser_shows_them(text, expected):
    assert parse_cookie(text) == expected


# --------------------------------------------------------------------------
# Through a whole poll
# --------------------------------------------------------------------------

LISTING = f"{API}/public/getOpenPlayGames/VB"
RULES = f"""
poll:
  tabs: [beacon]
notify:
  webhook_url_env: TEST_WEBHOOK
  checkout_link_base: {GO}
auto_checkout:
  enabled: true
rules:
  - name: Advanced
    level: Advanced
    auto_buy: true
"""
BEACON = dataclasses.replace(
    SITE, tabs={"beacon": dataclasses.replace(SITE.tabs["primary"], key="beacon", day="friday")}
)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(RULES, encoding="utf-8")
    return load_config(path)


def listing(reserved: int) -> dict:
    return {"status": "Success", "result": [{
        "lngGameID": 16854, "Fee": 16, "Gym": "Central Gym", "GymID": 50, "Date": "01/08/2027",
        "Time": "7:30 pm - 10:00 pm", "Level": "Advanced", "Reserved": reserved, "Max": 21,
    }]}


def discord(mock) -> list[dict]:
    return [json.loads(c.request.body) for c in mock.calls if c.request.url == WEBHOOK]


def poll(config, state, mock, buyer, reserved=20, now=NOW, **kwargs):
    mock.upsert(responses.GET, LISTING, json=listing(reserved))
    return poll_once(
        config, state, BEACON, now=now, webhook_url=WEBHOOK, mention="<@12345>",
        buyer=buyer, **kwargs,
    )


FULL = State(seeded=True, slots={"16854": "sold_out"})


def test_a_reopening_is_bought_before_you_are_told_and_told_once(api, config):
    account(api, balance=40)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 777})
    api.add(responses.POST, WEBHOOK, status=204)
    buyer = Buyer(Account(BEACON, "sid=abc"), POLICY)

    state, _ = poll(config, FULL, api, buyer)

    urls = [c.request.url for c in api.calls]
    assert urls.index(ORDER) < urls.index(WEBHOOK)
    (message,) = discord(api)
    assert message["content"] == "<@12345> bought 1 session with your wallet ($16.00)"
    assert "https://booking.invalid/checkout/receipt/777" in message["embeds"][0]["description"]
    assert buyer.outbox == []

    # Still open to others on the next poll, and not news: it is yours.
    poll(config, state, api, buyer, now=NOW + dt.timedelta(seconds=10))
    assert len(bodies(api)) == 1 and len(discord(api)) == 1


def test_an_unpaid_order_comes_with_its_payment_link(api, config):
    account(api, balance=0)
    api.add(responses.POST, ORDER, json={"status": "Success", "token": "aB+/9="})
    api.add(responses.POST, WEBHOOK, status=204)

    poll(config, FULL, api, Buyer(Account(BEACON, "sid=abc"), POLICY))

    (message,) = discord(api)
    assert "pay $16.00 now" in message["content"]
    assert f"]({GO}#pay=aB+/9=)" in message["embeds"][0]["description"]


def test_a_lapsed_hold_is_alerted_but_not_taken_again(api, config):
    """Otherwise the bot would start another unpaid checkout on every poll."""
    account(api, balance=0)
    api.add(responses.POST, ORDER, json={"status": "Success", "token": "tok"})
    api.add(responses.POST, WEBHOOK, status=204)
    buyer = Buyer(Account(BEACON, "sid=abc"), POLICY)
    state, _ = poll(config, FULL, api, buyer)
    later = NOW + dt.timedelta(minutes=20)

    state, _ = poll(config, state, api, buyer, reserved=21, now=later)
    buyer.tick(later)  # the account no longer shows it
    state, sent = poll(config, state, api, buyer, now=later + dt.timedelta(minutes=1))

    assert len(bodies(api)) == 1
    assert [e.slot.game_id for e in sent] == ["16854"]
    assert "already checked out once" in discord(api)[-1]["embeds"][0]["description"]


def test_a_refused_order_still_alerts_with_a_link_and_the_reason(api, config):
    account(api)
    api.add(responses.POST, ORDER, json={"status": "Error", "message": "Checkout is closed"})
    api.add(responses.POST, WEBHOOK, status=204)

    poll(config, FULL, api, Buyer(Account(BEACON, "sid=abc"), POLICY))

    (message,) = discord(api)
    description = message["embeds"][0]["description"]
    assert "not bought for you: Checkout is closed" in description
    assert "#slotwatch=16854&k=" in description


def test_an_order_discord_would_not_take_is_reported_on_the_next_poll(api, config):
    account(api, balance=40)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": 777})
    api.add(responses.POST, WEBHOOK, status=500)
    buyer = Buyer(Account(BEACON, "sid=abc"), POLICY)

    state, _ = poll(config, FULL, api, buyer)
    assert len(buyer.outbox) == 1

    api.replace(responses.POST, WEBHOOK, status=204)
    poll(config, state, api, buyer, now=NOW + dt.timedelta(seconds=10))

    assert buyer.outbox == [] and len(bodies(api)) == 1
    assert "bought 1 session" in discord(api)[-1]["content"]


def test_an_expired_login_is_announced_once(api, config):
    api.add(responses.GET, WALLET, json=BAD_AUTH)
    api.add(responses.POST, WEBHOOK, status=204)
    buyer = Buyer(Account(BEACON, "sid=abc"), POLICY)
    buyer.tick(NOW)

    state, _ = poll(config, FULL, api, buyer, reserved=21)
    poll(config, state, api, buyer, reserved=21, now=NOW + dt.timedelta(seconds=10))

    (message,) = discord(api)
    assert "log in again" in message["content"]
    assert "https://booking.invalid/login" in message["embeds"][0]["description"]


def test_a_dry_run_never_orders(api, config):
    account(api)

    poll(config, FULL, api, Buyer(Account(BEACON, "sid=abc"), POLICY), dry_run=True)

    assert {c.request.url for c in api.calls} == {LISTING}


def test_nothing_private_reaches_the_public_log(api, config, caplog):
    caplog.set_level(logging.DEBUG)
    account(api, balance=41.37)
    api.add(responses.POST, ORDER, json={"status": "Success", "completionReceipt": "RCPT777"})
    api.add(responses.POST, WEBHOOK, status=204)

    poll(config, FULL, api, Buyer(Account(BEACON, "sid=s3cret"), POLICY))

    assert "auto-checkout: 1 row(s) bought" in caplog.text
    for private in ("RCPT777", "41.37", "25.37", "s3cret", "booking.invalid"):
        assert private not in caplog.text


# --------------------------------------------------------------------------
# Switching it on
# --------------------------------------------------------------------------


def test_it_needs_both_the_setting_and_a_login(config, monkeypatch):
    off = dataclasses.replace(config, checkout=CheckoutConfig())
    monkeypatch.setenv("SITE_SESSION", "sid=abc")
    assert build_buyer(off, SITE) is None
    assert build_buyer(config, SITE) is not None

    monkeypatch.setenv("SITE_SESSION", "")
    assert build_buyer(config, SITE) is None


def test_the_deploy_check_says_whether_it_would_work(api, config, monkeypatch):
    monkeypatch.delenv("SITE_SESSION", raising=False)
    assert "holds no login cookie" in describe_checkout(config, SITE)

    monkeypatch.setenv("SITE_SESSION", "sid=abc")
    account(api, balance=41.5)
    assert describe_checkout(config, SITE) == (
        "**on** for Advanced — wallet $41.50, at most 1 a day."
    )

    api.replace(responses.GET, WALLET, json=BAD_AUTH)
    assert "expired" in describe_checkout(config, SITE)
    assert bodies(api) == []


def test_replaying_a_fixture_never_orders(tmp_path, monkeypatch, api):
    rules = tmp_path / "rules.yaml"
    rules.write_text(RULES, encoding="utf-8")
    fixture = tmp_path / "listing.json"
    fixture.write_text(json.dumps(listing(20)), encoding="utf-8")
    state = tmp_path / "seen.json"
    save(state, FULL)
    monkeypatch.setenv("SITE_SESSION", "sid=abc")
    monkeypatch.setenv("TEST_WEBHOOK", WEBHOOK)
    monkeypatch.setenv(
        "SITE_PROFILE", "base_url: https://booking.invalid\ntabs: {beacon: {gym_id: 50}}"
    )
    api.add(responses.POST, WEBHOOK, status=204)

    assert main(["--once", "--config", str(rules), "--state", str(state),
                 "--fixture", str(fixture)]) == 0

    assert {c.request.url for c in api.calls} == {WEBHOOK}


# --------------------------------------------------------------------------
# Memory of orders
# --------------------------------------------------------------------------


def test_orders_survive_a_save_and_a_merge(tmp_path):
    mine = mark_checkout(State(seeded=True), ["1"], now=NOW)
    theirs = mark_checkout(State(seeded=True), ["2"], now=NOW - dt.timedelta(hours=2))
    path = tmp_path / "seen.json"
    save(path, merge(mine, theirs))

    assert set(load(path).checkouts) == {"1", "2"}
    assert recent_checkouts(load(path), now=NOW) == 2
    assert recent_checkouts(load(path), now=NOW + dt.timedelta(hours=23)) == 1


def test_the_state_file_records_only_when(tmp_path):
    """It is committed to a public repository."""
    path = tmp_path / "seen.json"
    save(path, mark_checkout(State(seeded=True), ["16854"], now=NOW))

    assert json.loads(path.read_text(encoding="utf-8"))["checkouts"] == {
        "16854": NOW.isoformat()
    }
