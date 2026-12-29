"""Buys slots with your own login. The only module that spends money.

Starting a checkout on the site is one authenticated call, and it ends one of three ways:

* the site's prepaid wallet covers it: the order completes there and then (a receipt id);
* it does not: the site returns a token for the card processor's payment page. That
  does not seem to reserve anything: see below;
* it is refused, with a reason, and nothing was ordered.

So with money in the wallet a freed spot can be bought within a second of being seen, with
no card anywhere near this bot. The wallet balance is also the hard ceiling on what it can
ever spend: it never holds a card number, and a payment page still needs you.

Login is behind a CAPTCHA, and this does not go near it. You log in yourself and hand over
the resulting session cookie ($SITE_SESSION). When it expires, auto-checkout says so and
stops until you replace it.

Read from the site's public page script on 2026-12-28. The same day, a logged-in test
started two unpaid checkouts for one session: both were accepted, and the session's public
Reserved count did not move, so an unpaid checkout must be treated as holding nothing. A cart
naming one session twice was refused. No order has been paid for yet, and how long a login
lasts is not known.

Everything here fails closed, the opposite of the rest of the project. Missing an alert is
the failure the watcher exists to prevent; buying the wrong thing is worse than either.

These logs are public. Never log a receipt, a token, a balance or the site's own message.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import requests

from .config import CheckoutConfig
from .fetch import build_session
from .models import Event, EventType, Order, OrderStatus, Slot, WatchRule
from .rules import filter_events
from .site import Site
from .state import State, mark_checkout, recent_checkouts

log = logging.getLogger("slotwatch")

# "Can only purchase up to 4 sessions per order", in the site's words.
MAX_ROWS_PER_ORDER = 4

# (connect, read). The read side is generous because giving up on an order that is still
# going through is the one outcome that needs a human to untangle.
TIMEOUT = (4, 20)

REFRESH_EVERY = dt.timedelta(minutes=10)
RETRY_REFRESH_EVERY = dt.timedelta(minutes=1)


class SessionExpired(RuntimeError):
    """The site no longer accepts the login."""


class AccountError(RuntimeError):
    """The account could not be read. Never carries anything the site said."""


class Unanswered(RuntimeError):
    """A call may or may not have reached the site, so its effect is unknown."""


@dataclass(frozen=True)
class Standing:
    """What the account already has, read ahead of time so buying needs no extra calls."""

    balance: Decimal
    owned_ids: frozenset[str]
    owned_dates: frozenset[dt.date]


class Account:
    """The site's account API, as its own pages call it."""

    def __init__(self, site: Site, cookie: str) -> None:
        self._site = site
        self._session = build_session(site)
        # What the site's pages send with the same calls.
        self._session.headers.update({"Origin": site.origin, "Referer": site.book_url})
        host = urlsplit(site.api_url).hostname or ""
        for name, value in parse_cookie(cookie).items():
            # Scoped to the host, so a refreshed cookie from the site replaces this one.
            self._session.cookies.set(name, value, domain=host, path="/")

    def close(self) -> None:
        self._session.close()

    def _call(self, path: str, body: dict | None = None) -> dict:
        url = f"{self._site.api_url}/{path}"
        try:
            if body is None:
                response = self._session.get(url, timeout=TIMEOUT)
            else:
                response = self._session.post(url, json=body, timeout=TIMEOUT)
            answer = response.json()
        except requests.ConnectTimeout as exc:
            raise AccountError("could not connect") from exc
        except (requests.RequestException, ValueError) as exc:
            raise Unanswered(type(exc).__name__) from exc
        if not isinstance(answer, dict):
            raise Unanswered("unexpected answer")
        if answer.get("badAuth"):
            raise SessionExpired("the site no longer accepts this login")
        return answer

    def standing(self) -> Standing:
        wallet = self._call("getWalletBalance")
        games = self._call("getUserPurchasedGames")
        if wallet.get("status") != "Success" or games.get("status") != "Success":
            raise AccountError("the site would not show the account")
        try:
            balance = Decimal(str(wallet["result"]))
            owned = [
                (str(g["gameID"]), dt.datetime.strptime(g["date"], "%m/%d/%Y").date())
                for g in games["result"] or []
            ]
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            # Without knowing what you already have, nothing can be bought safely.
            raise AccountError("the account is not in the expected shape") from exc
        return Standing(
            balance=balance,
            owned_ids=frozenset(game_id for game_id, _ in owned),
            owned_dates=frozenset(date for _, date in owned),
        )

    def order(self, slots: list[Slot], *, use_wallet: bool) -> list[Order]:
        """Start one checkout. Never repeated unless the site clearly refused it."""
        remaining, orders = list(slots), []
        while remaining:
            try:
                answer = self._call(
                    "openPlayStartCheckout",
                    {"cartGameIDs": [s.game_id for s in remaining],
                     "shouldUseWallet": use_wallet},
                )
            except Unanswered:
                return [*orders, self._settle(remaining)]
            except AccountError as exc:
                return [*orders, Order(OrderStatus.FAILED, tuple(remaining), str(exc))]

            rows = tuple(remaining)
            if answer.get("status") == "Success":
                if answer.get("completionReceipt"):
                    status, ref = OrderStatus.BOUGHT, str(answer["completionReceipt"])
                elif answer.get("token"):
                    status, ref = OrderStatus.HELD, str(answer["token"])
                else:
                    status, ref = OrderStatus.UNSURE, ""
                return [*orders, Order(status, rows, ref)]

            # One full session sinks the whole cart, so drop the ones named and go again.
            # Safe to repeat: the site said no order was made.
            refused = _refusals(answer)
            failed = [s for s in remaining if s.game_id in refused]
            if not failed:
                reason = str(answer.get("message") or "the site refused the order")
                return [*orders, Order(OrderStatus.FAILED, rows, reason)]
            orders += [Order(OrderStatus.FAILED, (s,), refused[s.game_id]) for s in failed]
            remaining = [s for s in remaining if s.game_id not in refused]
        return orders

    def _settle(self, slots: list[Slot]) -> Order:
        """No answer to an order. Look at the account rather than guess or order again."""
        rows = tuple(slots)
        try:
            owned = self.standing().owned_ids
        except (AccountError, SessionExpired, Unanswered):
            return Order(OrderStatus.UNSURE, rows)
        bought = all(s.game_id in owned for s in slots)
        return Order(OrderStatus.BOUGHT if bought else OrderStatus.UNSURE, rows)


def parse_cookie(text: str) -> dict[str, str]:
    """The `name=value; name2=value2` a browser shows for a request's Cookie header."""
    text = text.strip()
    if text.casefold().startswith("cookie:"):
        text = text[len("cookie:"):].strip()
    # Split by hand: http.cookies stops at the first value it dislikes, without saying so.
    pairs = (part.partition("=") for part in text.split(";"))
    return {name.strip(): value.strip() for name, eq, value in pairs if eq and name.strip()}


def _refusals(answer: dict[str, Any]) -> dict[str, str]:
    failed = answer.get("failedGames")
    if not isinstance(failed, list):
        return {}
    return {
        str(g["gameID"]): str(g.get("error") or "refused")
        for g in failed
        if isinstance(g, dict) and g.get("gameID") is not None
    }


def why_not(
    slot: Slot,
    policy: CheckoutConfig,
    standing: Standing,
    state: State,
    *,
    now_local: dt.datetime,
) -> str | None:
    """The reason not to buy this slot, or None. Anything unreadable is a reason."""
    if slot.game_id in standing.owned_ids:
        return "you already have it"
    if slot.game_id in state.checkouts:
        # Also what stops an unpaid checkout being started again on every poll.
        return "already checked out once"
    if slot.status:
        return f"the site marks it “{slot.status}”"
    if slot.date is None or slot.starts_at is None or slot.fee is None:
        return "its date, time or price could not be read"
    if slot.date in policy.skip_dates:
        return "date is in skip_dates"
    if slot.date in standing.owned_dates:
        return "you already have a session that day"
    if slot.starts_at - now_local < policy.min_notice:
        hours = policy.min_notice.total_seconds() / 3600
        return f"starts in under {hours:g} hours"
    if slot.fee > policy.max_fee:
        return f"${slot.fee} is over max_fee"
    return None


@dataclass
class Buyer:
    """Decides what to buy, buys it, and keeps the news until it has been delivered."""

    account: Account
    policy: CheckoutConfig
    standing: Standing | None = None
    expired: bool = False
    # Orders you have not been told about yet. Held here rather than in state, because the
    # state file is public and these carry receipts and payment tokens.
    outbox: list[Order] = field(default_factory=list)
    _next_refresh: dt.datetime | None = None

    def refresh(self, now: dt.datetime) -> None:
        try:
            self.standing = self.account.standing()
        except SessionExpired:
            self.standing, self.expired = None, True
            self._next_refresh = now + REFRESH_EVERY
            log.warning("auto-checkout: the login has expired")
        except (AccountError, Unanswered) as exc:
            # A blip: what was read last time still stands, but look again soon.
            self._next_refresh = now + RETRY_REFRESH_EVERY
            log.warning("auto-checkout: could not read the account (%s)", exc)
        else:
            self.expired = False
            self._next_refresh = now + REFRESH_EVERY

    def tick(self, now: dt.datetime) -> None:
        """Between polls: keep the login warm and the account's standing current."""
        if self._next_refresh is None or now >= self._next_refresh:
            self.refresh(now)

    def notice(self) -> list[Event]:
        if not self.expired:
            return []
        return [Event(type=EventType.ACCOUNT, message="The site no longer accepts the saved login.")]

    def handle(
        self,
        events: list[Event],
        rules: list[WatchRule],
        state: State,
        *,
        now: dt.datetime,
        now_local: dt.datetime,
    ) -> tuple[State, dict[str, str]]:
        """Buy what the auto_buy rules match.

        Returns the state, and for each wanted slot that was not bought, the reason.
        """
        openings = [e for e in events if e.type in (EventType.NEW_SLOT, EventType.REOPENED)]
        wanted = [
            e.slot for e in filter_events(openings, [r for r in rules if r.auto_buy]) if e.slot
        ]
        if not wanted:
            return state, {}
        if self.standing is None and not self.expired:
            self.refresh(now)
        if self.standing is None:
            reason = "login expired" if self.expired else "could not read your account"
            return state, {s.game_id: reason for s in wanted}

        chosen, notes = self._choose(wanted, state, now=now, now_local=now_local)
        for batch, use_wallet in self._batches(chosen, notes):
            try:
                orders = self.account.order(batch, use_wallet=use_wallet)
            except SessionExpired:
                self.standing, self.expired = None, True
                notes.update({s.game_id: "login expired" for s in batch})
                break
            for order in orders:
                log.info("auto-checkout: %d row(s) %s", len(order.slots), order.status.value)
                if order.status is OrderStatus.FAILED:
                    notes.update({s.game_id: order.ref for s in order.slots})
                    continue
                self.outbox.append(order)
                state = mark_checkout(state, [s.game_id for s in order.slots], now=now)
                self._count(order, use_wallet=use_wallet)
        if chosen:
            # The balance and bookings just changed; reread them at the next tick.
            self._next_refresh = now
        return state, notes

    def _count(self, order: Order, *, use_wallet: bool) -> None:
        """Reflect an order in the standing now, in case the reread that follows fails."""
        assert self.standing is not None
        spent = sum((s.fee or Decimal(0) for s in order.slots), Decimal(0))
        self.standing = Standing(
            balance=max(self.standing.balance - (spent if use_wallet else 0), Decimal(0)),
            owned_ids=self.standing.owned_ids | {s.game_id for s in order.slots},
            owned_dates=self.standing.owned_dates | {s.date for s in order.slots if s.date},
        )

    def _choose(
        self, wanted: list[Slot], state: State, *, now: dt.datetime, now_local: dt.datetime
    ) -> tuple[list[Slot], dict[str, str]]:
        assert self.standing is not None
        standing, notes, chosen = self.standing, {}, []
        room = self.policy.max_per_day - recent_checkouts(state, now=now)
        for slot in sorted(wanted, key=lambda s: (s.date or dt.date.max, s.game_id)):
            reason = why_not(slot, self.policy, standing, state, now_local=now_local)
            if reason is None and len(chosen) >= room:
                reason = "max_per_day reached"
            if reason is not None:
                notes[slot.game_id] = reason
                continue
            chosen.append(slot)
            # One session a day, including against the rest of this batch.
            standing = replace(standing, owned_dates=standing.owned_dates | {slot.date})
        return chosen, notes

    def _batches(
        self, chosen: list[Slot], notes: dict[str, str]
    ) -> list[tuple[list[Slot], bool]]:
        """Orders the wallet covers outright first, then the rest, to be paid by card.

        Kept apart because an order the wallet only partly covers waits on the card for all
        of it, and the point is that as many as possible wait on nothing.
        """
        assert self.standing is not None
        left, funded, unfunded = self.standing.balance, [], []
        for slot in chosen:
            if slot.fee is not None and slot.fee <= left:
                left -= slot.fee
                funded.append(slot)
            elif self.policy.hold_unfunded:
                unfunded.append(slot)
            else:
                notes[slot.game_id] = "wallet balance too low"
        return [
            (rows[i:i + MAX_ROWS_PER_ORDER], use_wallet)
            for rows, use_wallet in ((funded, True), (unfunded, False))
            for i in range(0, len(rows), MAX_ROWS_PER_ORDER)
        ]
