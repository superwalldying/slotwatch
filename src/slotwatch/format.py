"""Render events into a single Discord webhook payload.

Batching is the point: a new date lands ~6 rows simultaneously, and six separate pings
would train you to ignore the bot.

The booking URL and tab label are injected from the runtime site profile, so no target
details live in this file.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from decimal import Decimal
from statistics import median
from urllib.parse import quote

from .models import Availability, Event, EventType, Order, OrderStatus

# Placeholders only. Real values arrive from the site profile at call time. The page
# cannot deep-link a tab (tab switching is JS-driven), so every message names the tab to
# click rather than pretending the link lands there.
BOOK_URL = ""
TAB_LABEL = "sessions"

# A valid Discord mention: user <@123>, nickname <@!123>, or role <@&123>.
_MENTION_RE = re.compile(r"<@[!&]?\d{5,}>")
# Discord snowflakes are 17-20 digits in practice; require enough to avoid false hits.
_BARE_ID_RE = re.compile(r"\d{5,}")

# Discord caps the webhook display-name override at 80 characters.
USERNAME_LIMIT = 80

COLOR_OPENING = 0x2ECC71  # green
COLOR_HEALTH = 0xE67E22  # orange
COLOR_TEST = 0x3498DB  # blue - visually distinct so a deploy check is never mistaken
COLOR_TEST_FAIL = 0xE74C3C  # red
COLOR_DAY = 0x95A5A6  # grey - routine liveness, deliberately duller than any alert

# Discord's documented hard limits.
CONTENT_LIMIT = 2000
DESCRIPTION_LIMIT = 4096
TITLE_LIMIT = 256
FOOTER_LIMIT = 2048
TOTAL_LIMIT = 6000
MAX_EMBEDS = 10

# Leave room for the truncation notice and the tab hint.
_DESCRIPTION_BUDGET = 3500
# Discord's cap on all embeds together, less room for the message text that payload_size
# also counts (CONTENT_LIMIT bounds it, but a real summary line is far shorter).
_TOTAL_BUDGET = TOTAL_LIMIT - 300
# Never squeeze a tab below a few rows, whatever else is in the message.
_MIN_DESCRIPTION_BUDGET = 600

# "Can only purchase up to 4 sessions per order", in the site's words, so a combined
# checkout link never carries more.
CHECKOUT_MAX_ROWS = 4

# A payment token has to fit in an embed with room to spare for the text around it.
_PAY_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_.-]{1,3000}")


def link_key(webhook_url: str | None) -> str | None:
    """The shared secret that makes the userscript trust an alert's link.

    With the script installed, opening a checkout link buys, and any web page could send
    your browser to one. So links carry this key and the script ignores links without it.
    Derived from the webhook URL, which is already secret, so there is nothing new to store.
    """
    if not webhook_url:
        return None
    return hashlib.sha256(f"slotwatch-link:{webhook_url}".encode()).hexdigest()[:16]


def checkout_link(book_url: str | None, slots, key: str | None) -> str | None:
    """Link that checks out these rows in one tap, or None.

    It opens the booking site's own page with the rows in the fragment. In a browser with
    the userscript from docs/go.html, the script takes over and orders them. In any other,
    the fragment means nothing and you land on the ordinary listing.
    """
    ids = [s.game_id for s in slots if s.game_id.isdigit()][:CHECKOUT_MAX_ROWS]
    if not book_url or not key or not ids:
        return None
    return f"{book_url.split('#', 1)[0]}#slotwatch={','.join(ids)}&k={key}"


# A drop can open more rows than one checkout takes. Past CHECKOUT_MAX_ROWS the rows go
# into groups of that many, each with its own link, so every one is still a tap away -
# though each tap is its own checkout and its own payment. Bounded so a freak batch
# cannot crowd the rows themselves out of the message.
_MAX_CHECKOUT_GROUPS = 6


def checkout_groups(
    book_url: str | None, slots, key: str | None
) -> list[tuple[list, str]]:
    """Split rows, in order, into checkout-sized groups, each with its own link.

    Unusable rows are dropped *before* grouping, so one bad row cannot push a good one
    out into a group of its own.
    """
    usable = [slot for slot in slots if slot.game_id.isdigit()]
    groups = []
    for start in range(0, len(usable), CHECKOUT_MAX_ROWS):
        rows = usable[start:start + CHECKOUT_MAX_ROWS]
        link = checkout_link(book_url, rows, key)
        if link:
            groups.append((rows, link))
    return groups


def checkout_setup_link(base: str | None, api_url: str | None, key: str | None) -> str | None:
    """Link to go.html that builds the userscript for this site and this key."""
    if not base or not api_url or not key:
        return None
    return f"{base.split('#', 1)[0]}#setup={quote(api_url, safe='')}&k={key}"


def pay_link(base: str | None, token: str) -> str | None:
    """Link to go.html that opens the card processor's page for a checkout already begun.

    That page only accepts a form POST, which a link cannot make, so go.html makes it.
    """
    if not base or not _PAY_TOKEN_RE.fullmatch(token):
        return None
    return f"{base.split('#', 1)[0]}#pay={token}"


def classify_mention(value: str | None) -> str:
    """Describe the *shape* of a configured mention, for logging.

    Deliberately never returns the value: Actions logs are public on a public repo, and
    there is no reason to publish a Discord user ID there. Derived from
    normalize_mention so the two can never disagree about what will happen.
    """
    if value is None or not value.strip():
        return "none"
    text = value.strip()
    if _MENTION_RE.fullmatch(text):
        return "already-formatted"
    if normalize_mention(text) != text:
        return "bare-id (wrapped)"
    return "unrecognised (sent as-is; will NOT ping)"


def normalize_mention(value: str | None) -> str | None:
    """Coerce a configured mention into the only form Discord actually pings on.

    Discord renders a ping only for `<@ID>`. Anything else - a bare `123`, an `@123`
    copied from the UI, a `username#1234` - arrives as plain text, so the alert looks
    like it worked while never buzzing a phone. That is the exact silent-failure shape
    this project exists to avoid, so accept the near-misses instead of punishing them.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None

    # Already a valid user/role/nickname mention - leave untouched.
    if _MENTION_RE.fullmatch(text):
        return text

    # Tolerate stray wrapping and a leading @, e.g. "@123", "<123>", "<@123", "@<123>".
    stripped = text.strip("<>").lstrip("@").strip("<>").strip()
    if _BARE_ID_RE.fullmatch(stripped):
        return f"<@{stripped}>"

    # Not something we can turn into a ping (e.g. "name#1234"). Pass through so it is
    # visible in the message rather than silently dropped.
    return text


def _apply_identity(
    payload: dict, username: str | None, avatar_url: str | None
) -> dict:
    """Override the webhook's own display name/avatar for this message.

    Without this, Discord shows whatever the webhook was created as - which is often a
    leftover name from some unrelated integration, and is confusing if the webhook is
    shared. Setting it per-message means the alert is always self-identifying.
    """
    if username:
        payload["username"] = username[:USERNAME_LIMIT]
    if avatar_url:
        payload["avatar_url"] = avatar_url
    return payload


def payload_size(payload: dict) -> int:
    """Approximate Discord's combined-character accounting across embeds."""
    total = len(payload.get("content", "") or "")
    for embed in payload.get("embeds", []):
        total += len(embed.get("title", "") or "")
        total += len(embed.get("description", "") or "")
        total += len(((embed.get("footer") or {}).get("text", "")) or "")
    return total


def describe_availability(slot) -> str:
    if slot.availability is Availability.LIMITED and slot.spaces_left is not None:
        unit = "Space" if slot.spaces_left == 1 else "Spaces"
        return f"{slot.spaces_left} {unit}"
    if slot.availability is Availability.OPEN:
        return "open"
    if slot.availability is Availability.SOLD_OUT:
        return "Sold Out"
    return "unknown"


def _fee(slot) -> str:
    return f"${slot.fee}" if slot.fee is not None else "$?"


def _row(slot) -> str:
    return f"**{slot.date_raw}** · {slot.level} · {slot.time_raw} · {_fee(slot)}"


def _slot_line(event: Event, link: str | None = None, note: str | None = None) -> str:
    slot = event.slot
    head = _row(slot)
    if slot.status:
        head += f" · ⚠️ {slot.status}"
    now = describe_availability(slot)
    if event.type is EventType.LISTED:
        tail = "↳ listed, **not open yet**"
    elif event.type is EventType.REOPENED and event.previous is not None:
        tail = f"↳ was {_previous_text(event.previous)} → now **{now}**"
    elif event.type is EventType.NEW_SLOT and event.previous is not None:
        tail = f"↳ just released → **{now}**"
    else:
        tail = f"↳ newly listed → **{now}**"
    if link:
        tail += f" · [⚡ Checkout]({link})"
    if note:
        tail += f"\n↳ not bought for you: {note}"
    return f"{head}\n{tail}"


def _previous_text(previous: Availability) -> str:
    return "Sold Out" if previous is Availability.SOLD_OUT else str(previous)


def _join_within_budget(lines: list[str], budget: int = _DESCRIPTION_BUDGET) -> str:
    """Fit as many whole entries as possible, then say what was left out."""
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        addition = len(line) + 2
        remaining = len(lines) - index
        if used + addition > budget:
            kept.append(f"_…and {remaining} more_")
            break
        kept.append(line)
        used += addition
    return "\n\n".join(kept)


def _span(rows) -> str:
    """What a group covers, in the rows' own date text: "Sun 01/03 – Sun 01/24"."""
    first, last = rows[0].date_raw, rows[-1].date_raw
    if not first or not last:
        return "these rows"
    return first if first == last else f"{first} – {last}"


def _checkout_block(opening: list[Event], book_url: str, key: str | None) -> str:
    """The combined checkout link(s) for a message with several open rows, or ""."""
    if len(opening) < 2:
        return ""
    groups = checkout_groups(book_url, [e.slot for e in opening], key)
    if not groups:
        return ""
    covered = sum(len(rows) for rows, _ in groups)
    what = f"all {covered}" if covered == len(opening) else f"{covered} of {len(opening)}"
    if len(groups) == 1:
        return f"**[⚡ Check out {what} in one tap]({groups[0][1]})**"

    lines = [
        f"**⚡ Check out {what} in {len(groups)} taps** — the site takes "
        f"{CHECKOUT_MAX_ROWS} per checkout, so each tap is its own payment:"
    ]
    for rows, link in groups[:_MAX_CHECKOUT_GROUPS]:
        count = f"{len(rows)} row" if len(rows) == 1 else f"{len(rows)} rows"
        lines.append(f"⚡ [{_span(rows)} · {count}]({link})")
    hidden = sum(len(rows) for rows, _ in groups[_MAX_CHECKOUT_GROUPS:])
    if hidden:
        lines.append(f"_…and {hidden} more past these: open the site for those_")
    return "\n".join(lines)


def _slot_embed(
    events: list[Event],
    tab_label: str = TAB_LABEL,
    book_url: str = BOOK_URL,
    *,
    checkout_key: str | None = None,
    notes: dict[str, str] | None = None,
    budget: int = _DESCRIPTION_BUDGET,
) -> dict:
    opening = [e for e in events if e.type is not EventType.LISTED]
    reopened = sum(1 for e in opening if e.type is EventType.REOPENED)
    if not opening:
        title = "🗓️ New dates listed, not open yet — " + tab_label
    elif reopened:
        title = "🔔 Slot opened — " + tab_label
    else:
        title = "🔔 New slots — " + tab_label

    lines = [
        _slot_line(
            e,
            None if e.type is EventType.LISTED
            else checkout_link(book_url, [e.slot], checkout_key),
            (notes or {}).get(e.slot.game_id),
        )
        for e in events
    ]
    # The combined links cover every open row, including any the budget leaves out of the
    # list below, so they are charged first and the rows get what is left.
    block = _checkout_block(opening, book_url, checkout_key)
    rows_budget = budget - (len(block) + 2 if block else 0)
    description = _join_within_budget(lines, max(rows_budget, 0))
    if block:
        description += "\n\n" + block

    if not opening:
        description += (
            "\n\nA batch is being published. You'll be pinged again the moment any of "
            "these open."
        )
    if book_url:
        description += f"\n\n[Book now]({book_url}) — then click the **{tab_label}** tab."
    else:
        description += f"\n\nOpen the booking page, then click the **{tab_label}** tab."

    rules = sorted({e.rule_name for e in events if e.rule_name})
    footer = "matched: " + ", ".join(rules) if rules else "no rule recorded"

    embed = {
        "title": title[:TITLE_LIMIT],
        "color": COLOR_OPENING,
        "description": description[:DESCRIPTION_LIMIT],
        "footer": {"text": footer[:FOOTER_LIMIT]},
    }
    if book_url:
        embed["url"] = book_url
    return embed


def _health_embed(events: list[Event]) -> dict:
    lines = [e.message or "unspecified problem" for e in events]
    description = (
        _join_within_budget(lines)
        + "\n\nThe scraper may need attention — silence might not mean "
        "\"no slots\" until this is resolved."
    )
    return {
        "title": "⚠️ Slot watcher health",
        "color": COLOR_HEALTH,
        "description": description[:DESCRIPTION_LIMIT],
    }


def _account_embed(events: list[Event], login_url: str) -> dict:
    where = f"[Log in]({login_url})" if login_url else "Log in"
    return {
        "title": "🔑 Auto-checkout is off — log in again",
        "color": COLOR_HEALTH,
        "description": (
            f"{events[0].message}\n\n{where} in a browser, then update the "
            "`SITE_SESSION` secret with the new cookie. Alerts still work meanwhile; "
            "nothing will be bought for you."
        ),
    }


def build_order_payload(
    order: Order,
    *,
    origin: str,
    checkout_base: str | None = None,
    mention: str | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
) -> dict:
    """One message per order the bot placed. Always mentions you: money moved, or is
    waiting on you."""
    count = f"{len(order.slots)} session{'s' if len(order.slots) != 1 else ''}"
    total = sum((s.fee for s in order.slots if s.fee is not None), Decimal(0))
    mine = f"{origin}/profile/reservations"
    lines = [_row(slot) for slot in order.slots]

    if order.status is OrderStatus.BOUGHT:
        title, color = f"✅ Bought — {count}", COLOR_OPENING
        summary = f"bought {count} with your wallet (${total})"
        receipt = (
            f"[Receipt]({origin}/checkout/receipt/{quote(order.ref, safe='')}) · "
            if order.ref else ""
        )
        lines.append(
            f"\n{receipt}[My sessions]({mine})\n"
            "Can't make it? Cancel at least 12 hours before the start to get wallet credit."
        )
    elif order.status is OrderStatus.HELD:
        title, color = f"⏳ Not yours yet, pay now — {count}", COLOR_HEALTH
        summary = f"{count} waiting on you: pay ${total} now to get it"
        link = pay_link(checkout_base, order.ref)
        lines.append(
            f"\n**[⚡ Pay ${total} now]({link})**" if link
            else f"\nNo payment link could be made. Open [the site]({origin}) and check out there."
        )
        lines.append(
            "The spot isn't reserved until you pay, so someone else can still take it."
        )
    else:
        title, color = f"❓ Order not confirmed — {count}", COLOR_TEST_FAIL
        summary = f"tried to buy {count}, but the site never confirmed it"
        lines.append(f"\nCheck [My sessions]({mine}) before you buy it by hand.")

    mention = normalize_mention(mention)
    payload: dict = {
        "content": (f"{mention} {summary}" if mention else summary)[:CONTENT_LIMIT],
        "embeds": [{
            "title": title[:TITLE_LIMIT],
            "color": color,
            "description": "\n".join(lines)[:DESCRIPTION_LIMIT],
        }],
    }
    if mention:
        payload["allowed_mentions"] = {"parse": ["users"]}
    return _apply_identity(payload, username, avatar_url)


def build_payload(
    events: list[Event],
    *,
    mention: str | None = None,
    tab_label: str = TAB_LABEL,
    book_url: str = BOOK_URL,
    tab_display: dict[str, tuple[str, str]] | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
    checkout_key: str | None = None,
    notes: dict[str, str] | None = None,
    login_url: str = "",
) -> dict | None:
    """One payload for the whole batch, or None when there is nothing to say.

    When slots come from several tabs, they are grouped into one embed per tab so each
    carries the right venue name and booking link. Without that, a multi-venue alert is
    ambiguous - the venue is not in the slot line, and two tabs can share a weekday.
    """
    if not events:
        return None

    mention = normalize_mention(mention)
    slot_events = [e for e in events if e.slot]
    account_events = [e for e in events if e.type is EventType.ACCOUNT]
    health_events = [e for e in events if e.type is EventType.HEALTH]

    # Preserve first-seen tab order so the output is deterministic.
    groups: dict[str, list[Event]] = {}
    for event in slot_events:
        groups.setdefault(event.slot.tab, []).append(event)

    def render(budget: int) -> list[dict]:
        embeds: list[dict] = []
        for tab_key, group in groups.items():
            label, url = tab_label, book_url
            if tab_display and tab_key in tab_display:
                label, url = tab_display[tab_key]
            embeds.append(
                _slot_embed(
                    group, label, url,
                    checkout_key=checkout_key,
                    notes=notes,
                    budget=budget,
                )
            )
        if health_events:
            embeds.append(_health_embed(health_events))
        if account_events:
            embeds.append(_account_embed(account_events, login_url))
        return embeds[:MAX_EMBEDS]

    # Each embed fits its own limit, but Discord also caps the *sum* across embeds, and
    # rejects the whole message past it. A rejected alert is not recorded, so it would be
    # retried - and rejected - on every poll for as long as the batch stayed listed. That
    # is most likely on exactly the day that matters: a drop on two tabs at once, where
    # every row of both is news. So shrink each tab's share until the whole message fits;
    # every embed still ends with "...and N more" and its booking links.
    budget = _DESCRIPTION_BUDGET
    payload: dict = {"embeds": render(budget)}
    while payload_size(payload) > _TOTAL_BUDGET and budget > _MIN_DESCRIPTION_BUDGET:
        budget = max(int(budget * 0.8), _MIN_DESCRIPTION_BUDGET)
        payload = {"embeds": render(budget)}

    summary = _summary(slot_events, health_events, account_events)
    if len(groups) > 1 and tab_display:
        venues = [tab_display[k][0] for k in groups if k in tab_display]
        if venues:
            summary += " (" + ", ".join(venues) + ")"
    content = f"{mention} {summary}".strip() if mention else summary
    payload["content"] = content[:CONTENT_LIMIT]
    if mention:
        payload["allowed_mentions"] = {"parse": ["users"]}

    return _apply_identity(payload, username, avatar_url)


def _summary(
    slot_events: list[Event], health_events: list[Event], account_events: list[Event]
) -> str:
    parts = []
    reopened = sum(1 for e in slot_events if e.type is EventType.REOPENED)
    new = sum(1 for e in slot_events if e.type is EventType.NEW_SLOT)
    listed = sum(1 for e in slot_events if e.type is EventType.LISTED)
    if reopened:
        parts.append(f"{reopened} slot{'s' if reopened != 1 else ''} reopened")
    if new:
        parts.append(f"{new} new slot{'s' if new != 1 else ''}")
    if listed:
        parts.append(f"{listed} new date{'s' if listed != 1 else ''} listed, not open yet")
    if health_events:
        parts.append("scraper health warning")
    if account_events:
        parts.append("auto-checkout needs you to log in again")
    return " · ".join(parts)


def build_test_ping(
    *,
    tab_label: str,
    slots: int,
    bookable: int,
    watched: int,
    anomalies: tuple[str, ...] = (),
    rules: list[str] | None = None,
    schedule: str = "",
    revision: str | None = None,
    error: str | None = None,
    mention: str | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
    checkout_setup: str | None = None,
    auto_checkout: str | None = None,
) -> dict:
    """Deploy-check message: proves secrets, site profile, parsing and Discord all work.

    Sent on every code update. Styled unmistakably differently from a real slot alert -
    a deploy check that looked like an opening would be worse than no check at all.
    """
    healthy = error is None and not anomalies
    mention = normalize_mention(mention)

    lines = []
    if error:
        lines.append(f"**Could not read the page:** {error}")
    else:
        lines.append(
            f"Read **{slots}** slot(s) from **{tab_label}** — "
            f"{bookable} bookable, {slots - bookable} full."
        )
        lines.append(
            f"Matching your rules right now: **{watched}** bookable slot(s)."
            + ("" if watched else " (expected — they're usually all full.)")
        )

    if anomalies:
        shown = "; ".join(anomalies[:3])
        extra = f" (+{len(anomalies) - 3} more)" if len(anomalies) > 3 else ""
        lines.append(f"**Parser anomalies:** {shown}{extra}")
    elif not error:
        lines.append("Parser anomalies: none.")

    if rules:
        lines.append("Active rules: " + " · ".join(rules))
    else:
        lines.append("**No active rules** — nothing would ever ping you.")

    if schedule:
        lines.append(f"Polling: {schedule}")

    if auto_checkout:
        lines.append(f"Auto-checkout: {auto_checkout}")
    if checkout_setup:
        lines.append(f"One-tap checkout: [set up this browser]({checkout_setup})")

    status = "passed" if healthy else "FAILED"
    embed = {
        "title": f"🧪 Deploy check {status}",
        "color": COLOR_TEST if healthy else COLOR_TEST_FAIL,
        "description": "\n".join(lines)[:DESCRIPTION_LIMIT],
    }
    if revision:
        embed["footer"] = {"text": f"revision {revision[:12]}"[:FOOTER_LIMIT]}

    payload: dict = {"embeds": [embed]}
    summary = (
        "slotwatch deploy check passed — alerts are working"
        if healthy
        else "slotwatch deploy check FAILED — alerts may not reach you"
    )
    content = f"{mention} {summary}".strip() if mention else summary
    payload["content"] = content[:CONTENT_LIMIT]
    if mention:
        payload["allowed_mentions"] = {"parse": ["users"]}
    return _apply_identity(payload, username, avatar_url)


def coverage_percent(polls: int, expected: int) -> int | None:
    """Share of the scheduled polls that actually happened, or None if unknowable."""
    if expected <= 0:
        return None
    return round(100 * polls / expected)


def build_day_start(
    *,
    date_label: str,
    expected: int,
    schedule: str = "",
    username: str | None = None,
    avatar_url: str | None = None,
) -> dict:
    """Opening heartbeat: the watcher is awake and this is what it intends to do.

    No mention. This fires every polling day; a ping that buzzes a phone twice daily
    would be muted within a week, and a muted channel is how the real alert gets missed.
    """
    lines = [f"Watching for the rest of the day — **{expected}** polls scheduled."]
    if schedule:
        lines.append(f"Schedule: {schedule}")

    payload: dict = {
        "content": f"🟢 slotwatch is up for {date_label}",
        "embeds": [
            {
                "title": f"🟢 Polling opened — {date_label}",
                "color": COLOR_DAY,
                "description": "\n".join(lines)[:DESCRIPTION_LIMIT],
            }
        ],
    }
    return _apply_identity(payload, username, avatar_url)


def build_day_end(
    *,
    date_label: str,
    polls: int,
    expected: int,
    failures: int = 0,
    alerts: int = 0,
    floor_percent: int = 75,
    mention: str | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
    filled: list[dt.timedelta] | None = None,
    releases: int = 0,
) -> dict:
    """Closing heartbeat: what the day actually cost, against what it was meant to.

    `filled` is how long each opening that sold out today stayed open, as the polls
    saw it. That is the number that says whether a spot is lost in seconds (another
    bot) or minutes (other people) - and so what is worth building next.

    Polls-versus-expected is the number that matters. A day of silence means "nothing
    opened up" only if the bot was actually looking; 41 polls out of 160 means most of
    the day went unwatched, and until this ping existed that was invisible.
    """
    percent = coverage_percent(polls, expected)
    short = max(expected - polls, 0)
    degraded = percent is not None and percent < floor_percent
    mention = normalize_mention(mention) if degraded else None

    if percent is None:
        coverage = f"**{polls}** polls (no schedule configured, so nothing to compare against)."
    elif short:
        coverage = (
            f"**{polls}** of **{expected}** scheduled polls ({percent}%) — "
            f"**{short} short**."
        )
    else:
        coverage = f"**{polls}** of **{expected}** scheduled polls ({percent}%) — on schedule."

    lines = [coverage]

    if failures:
        lines.append(
            f"Fetch failures: **{failures}** of those attempts could not read the page."
        )
    lines.append(
        f"Alerts sent today: **{alerts}**."
        + ("" if alerts else " (Expected on most days — matching slots are usually full.)")
    )
    if filled:
        lines.append(_filled_line(filled, releases))

    if degraded:
        lines.append(
            "\n⚠️ **Most of the day went unwatched.** Scheduled jobs were dropped or "
            "started late, so an opening could have come and gone unseen. Check the "
            "Actions run history — a day this short is not a quiet day."
        )

    status = "⚠️ Polling closed short" if degraded else "🌙 Polling closed"
    embed = {
        "title": f"{status} — {date_label}",
        "color": COLOR_HEALTH if degraded else COLOR_DAY,
        "description": "\n".join(lines)[:DESCRIPTION_LIMIT],
    }

    summary = (
        f"slotwatch only managed {percent}% of {date_label}'s polls"
        if degraded
        else f"slotwatch finished {date_label} — {polls}/{expected} polls, {alerts} alert(s)"
    )
    content = f"{mention} {summary}".strip() if mention else summary

    payload: dict = {"embeds": [embed], "content": content[:CONTENT_LIMIT]}
    if mention:
        payload["allowed_mentions"] = {"parse": ["users"]}
    return _apply_identity(payload, username, avatar_url)


def describe_duration(span: dt.timedelta) -> str:
    """"<1 min", "4 min", "2 h 5 min" - minutes are the resolution that matters here."""
    minutes = int(span.total_seconds() // 60)
    if minutes < 1:
        return "<1 min"
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _filled_line(filled: list[dt.timedelta], releases: int) -> str:
    """One line on how fast spots went. Measured poll to poll, so each figure is from
    the first poll that saw the row open to the first that saw it full again - an upper
    bound on how long it was really there, give or take one interval."""
    ordered = sorted(filled)
    count = len(ordered)
    text = f"Openings that filled today: **{count}**"
    if count == 1:
        text += f" — gone within {describe_duration(ordered[0])}."
    else:
        middle = dt.timedelta(seconds=median(s.total_seconds() for s in ordered))
        text += (
            f" — fastest {describe_duration(ordered[0])}, "
            f"median {describe_duration(middle)}."
        )
    if releases:
        text += f" {releases} of them {'was a' if releases == 1 else 'were'} new release{'s' if releases != 1 else ''}."
    return text


def to_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)
