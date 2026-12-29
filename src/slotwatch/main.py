"""Entrypoint: wire the pure core to the two network edges.

Target details (domain, endpoint, gym ids, venue labels) come from the runtime site
profile - see site.py and site.example.yaml. Nothing identifying is committed.

Two modes matter:

  --once   one poll, then exit. Cheap, good for private-repo Actions and debugging.
  --loop   poll on `interval` until the window closes or --max-runtime expires.

--loop exists because GitHub Actions cron cannot deliver 3-minute resolution: schedules
are throttled, drift 5-15 minutes routinely, and get dropped under load. Letting cron
merely *start* a job that then paces itself converts unreliable scheduling into a
reliable cadence.

Outside the configured windows, a loop with a drop watch set keeps polling at
that slower cadence instead of sleeping until the next window: batch drops are published
at whatever hour the venue chooses. Those polls are not counted against the day's
schedule, so the daily coverage figure still measures the windows alone.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import random
import sys
import time
from pathlib import Path

from .checkout import Account, AccountError, Buyer, SessionExpired, Unanswered, parse_cookie
from .config import (
    DEFAULT_INTERVAL,
    Config,
    day_is_over,
    describe_schedule,
    expected_polls,
    interval_at,
    load_config,
    local_now,
    next_open,
)
from .diff import diff, has_ended, suppress_recent
from .fetch import FetchError, build_session, fetch_games
from .format import (
    build_day_end,
    build_day_start,
    build_order_payload,
    build_payload,
    build_test_ping,
    checkout_setup_link,
    classify_mention,
    describe_duration,
    link_key,
)
from .models import Event, EventType, ParseResult
from .notify import NotifyError, send
from .parse import parse_games
from .rules import filter_events
from .site import Site, SiteConfigError, load_site
from .state import (
    State,
    _parse_ts,
    clear_day,
    close_day,
    count_poll,
    load,
    mark_notified,
    merge,
    open_day,
    record,
    record_failure,
    save,
)

log = logging.getLogger("slotwatch")

DEFAULT_CONFIG = Path("rules.yaml")
DEFAULT_STATE = Path("state/seen.json")

# No sleep between polls is ever shorter than this, whatever the config says. A zero or
# negative interval loads without error (a typo must not stop the poller), so this is
# what keeps one from becoming a request storm against the site.
MIN_SLEEP = 5.0


def _utcnow() -> dt.datetime:
    """The loop's clock. A function rather than inline calls so tests can drive it."""
    return dt.datetime.now(dt.UTC)


def collect(config: Config, site: Site, *, session=None, fixture: str | None = None) -> ParseResult:
    """One observation of every configured tab. A fixture is a saved API response."""
    payload = (
        json.loads(fixture) if fixture is not None else fetch_games(site, session=session)
    )
    return parse_games(payload, [site.tab(key) for key in config.poll.tabs])


def poll_once(
    config: Config,
    state: State,
    site: Site,
    *,
    now: dt.datetime,
    session=None,
    fixture: str | None = None,
    dry_run: bool = False,
    webhook_url: str | None = None,
    mention: str | None = None,
    buyer: Buyer | None = None,
) -> tuple[State, list[Event]]:
    # Naive, because a session's advertised time is wall-clock at the venue.
    now_local = local_now(config, now).replace(tzinfo=None)

    try:
        result = collect(config, site, session=session, fixture=fixture)
    except FetchError as exc:
        state = record_failure(state)
        log.warning("fetch failed (streak %d): %s", state.failure_streak, exc)
        if state.failure_streak < config.poll.failure_threshold:
            return state, []
        events = [
            Event(
                type=EventType.HEALTH,
                message=f"{state.failure_streak} consecutive fetch failures: {exc}",
            )
        ]
        state, sent, _ = _deliver(config, state, events, site, now=now, dry_run=dry_run,
                                  webhook_url=webhook_url, mention=mention)
        return state, sent

    log.info(
        "parsed %d slots (empty_state=%s, anomalies=%d)",
        len(result.slots), result.is_empty_state, len(result.anomalies),
    )

    events = diff(
        state, result,
        now=now,
        failure_threshold=config.poll.failure_threshold,
        now_local=now_local,
    )
    matched = filter_events(events, config.rules)
    notes: dict[str, str] = {}

    if buyer is not None and not dry_run:
        # Before any alert goes out: the order is the race, the message is not.
        state, notes = buyer.handle(events, config.rules, state, now=now, now_local=now_local)
        # An ordered slot gets its own message below, and one you already have is not news.
        mine = {s.game_id for order in buyer.outbox for s in order.slots}
        if buyer.standing:
            mine |= buyer.standing.owned_ids
        matched = [e for e in matched if e.slot is None or e.slot.game_id not in mine]
        matched += buyer.notice()
        _tell_orders(config, site, buyer, webhook_url=webhook_url, mention=mention)

    state, sent, delivery_failed = _deliver(
        config, state, matched, site, now=now, dry_run=dry_run,
        webhook_url=webhook_url, mention=mention, notes=notes,
    )

    if delivery_failed:
        # Deliberately skip record(). Advancing state here would forget the very
        # transition we failed to announce, losing the alert permanently instead of
        # retrying it on the next poll.
        log.warning("not recording this observation so the alert is retried next poll")
        return state, sent

    # Record last, so the diff above compared against the previous world.
    recorded = record(state, result, now=now)
    _log_filled(state, recorded)
    return recorded, sent


def _tell_orders(
    config: Config, site: Site, buyer: Buyer, *, webhook_url: str | None, mention: str | None
) -> None:
    """Report each order placed. One that cannot be delivered stays for the next poll."""
    undelivered = []
    for order in buyer.outbox:
        payload = build_order_payload(
            order, origin=site.origin, checkout_base=config.notify.checkout_link_base,
            mention=mention, username=config.notify.username,
            avatar_url=config.notify.avatar_url,
        )
        try:
            send(payload, webhook_url or "")
        except NotifyError as exc:
            log.error("could not report an order: %s", exc)
            undelivered.append(order)
    buyer.outbox = undelivered


def _log_filled(before: State, after: State) -> None:
    """One log line per opening that has just filled: the raw material for deciding
    whether faster polling or automatic booking is worth anything."""
    seen = {(e.get("game_id"), e.get("opened")) for e in before.lifetimes}
    for entry in after.lifetimes:
        if (entry.get("game_id"), entry.get("opened")) in seen:
            continue
        opened, gone = _parse_ts(str(entry.get("opened"))), _parse_ts(str(entry.get("gone_by")))
        span = describe_duration(gone - opened) if opened and gone else "?"
        kind = "release" if entry.get("listed") else "opening"
        log.info("FILLED %s %s [%s] - gone within %s", kind, entry.get("game_id"),
                 entry.get("tab") or "?", span)


def _deliver(
    config: Config,
    state: State,
    events: list[Event],
    site: Site,
    *,
    now: dt.datetime,
    dry_run: bool,
    webhook_url: str | None,
    mention: str | None,
    notes: dict[str, str] | None = None,
) -> tuple[State, list[Event], bool]:
    """Returns (state, actually-sent events, delivery_failed)."""
    to_send = suppress_recent(
        events,
        state,
        now=now,
        cooldown=config.poll.cooldown,
        health_cooldown=config.poll.health_cooldown,
    )
    if not to_send:
        return state, [], False

    label = (
        site.tab(config.poll.tabs[0]).label
        if len(config.poll.tabs) == 1
        else "watched sessions"
    )
    payload = build_payload(
        to_send, mention=mention, tab_label=label, book_url=site.book_url,
        tab_display=site.tab_display(),
        username=config.notify.username, avatar_url=config.notify.avatar_url,
        # A dry run logs its payload, and Actions logs are public, so the key stays out.
        checkout_key=(
            link_key(webhook_url)
            if config.notify.checkout_link_base and not dry_run else None
        ),
        notes=notes, login_url=f"{site.origin}/login",
    )

    for event in to_send:
        target = event.slot.label if event.slot else (event.message or "")
        log.info("EVENT %s: %s", event.type.value, target)

    if dry_run:
        log.info("dry-run: would post %s", payload)
        # Not marked as notified, so repeated dry runs stay informative.
        return state, to_send, False

    try:
        send(payload, webhook_url or "")
    except NotifyError as exc:
        log.error("could not notify: %s", exc)
        return state, [], True

    return mark_notified(state, to_send, now=now), to_send, False


def build_buyer(config: Config, site: Site) -> Buyer | None:
    """The auto-checkout, if it is switched on and has a login. Needs both on purpose."""
    if not config.checkout.enabled:
        return None
    cookie = os.environ.get(config.checkout.session_env) or ""
    if not parse_cookie(cookie):
        log.warning(
            "auto_checkout is enabled but %s holds no login cookie; nothing will be bought",
            config.checkout.session_env,
        )
        return None
    return Buyer(Account(site, cookie), config.checkout)


def describe_checkout(config: Config, site: Site) -> str:
    """For the deploy check: is auto-checkout ready?

    Reads the account but orders nothing. Goes to Discord, never to the public log.
    """
    if not config.checkout.enabled:
        return "off."
    buyer = build_buyer(config, site)
    if buyer is None:
        return f"**not working** — `{config.checkout.session_env}` holds no login cookie."
    try:
        standing = buyer.account.standing()
    except SessionExpired:
        return "**not working** — the login has expired."
    except (AccountError, Unanswered):
        return "**not working** — could not read your account."
    finally:
        buyer.account.close()
    rules = [r.name for r in config.rules if r.enabled and r.auto_buy]
    if not rules:
        return "**on, but no rule has `auto_buy: true`**, so nothing will be bought."
    return (
        f"**on** for {', '.join(rules)} — wallet ${standing.balance:.2f}, "
        f"at most {config.checkout.max_per_day} a day."
    )


def run_test_ping(
    config: Config,
    site: Site,
    *,
    webhook_url: str | None,
    mention: str | None,
    dry_run: bool,
    fixture: str | None = None,
    revision: str | None = None,
) -> int:
    """Fetch once and report what the bot can see. Never touches state.

    Runs on every code update so a broken secret, an invalid site profile or drifted
    listing surfaces immediately - rather than as weeks of silence that looks exactly
    like "nothing has opened up".
    """
    now_local = local_now(config, _utcnow()).replace(tzinfo=None)
    label = (
        site.tab(config.poll.tabs[0]).label
        if len(config.poll.tabs) == 1
        else "watched sessions"
    )

    checkout_status = describe_checkout(config, site)
    session = None if fixture else build_session(site)
    error: str | None = None
    result = ParseResult()
    try:
        result = collect(config, site, session=session, fixture=fixture)
    except FetchError as exc:
        error = str(exc)
    finally:
        if session:
            session.close()

    bookable = [s for s in result.slots if s.availability.is_bookable]
    # Synthesise events for currently-bookable slots to show what the rules would catch.
    # Finished sessions are dropped here for the same reason the poller ignores them, so
    # the deploy check reports what would actually ping rather than what merely matches.
    watched = filter_events(
        [
            Event(type=EventType.NEW_SLOT, slot=s)
            for s in bookable
            if not has_ended(s, now_local)
        ],
        config.rules,
    )

    payload = build_test_ping(
        tab_label=label,
        slots=len(result.slots),
        bookable=len(bookable),
        watched=len(watched),
        anomalies=result.anomalies,
        rules=[r.name for r in config.rules if r.enabled],
        schedule=describe_schedule(config),
        revision=revision,
        error=error,
        mention=mention,
        username=config.notify.username,
        avatar_url=config.notify.avatar_url,
        checkout_setup=checkout_setup_link(
            config.notify.checkout_link_base, site.api_url,
            None if dry_run else link_key(webhook_url),
        ),
        auto_checkout=checkout_status,
    )

    log.info("mention form: %s", classify_mention(mention))
    log.info(
        "deploy check: %d slots, %d bookable, %d watched, %d anomalies%s",
        len(result.slots), len(bookable), len(watched), len(result.anomalies),
        f", error={error}" if error else "",
    )

    if dry_run:
        log.info("dry-run: would post %s", payload)
    else:
        try:
            send(payload, webhook_url or "")
        except NotifyError as exc:
            log.error("deploy check could not notify: %s", exc)
            return 1

    # Red build on a real problem, so a failed check is impossible to miss.
    return 0 if error is None and not result.anomalies else 1


def _sleep_for(config: Config, interval: dt.timedelta, *, elapsed: float = 0.0) -> float:
    """Seconds to sleep so the next poll starts one interval after this one started.

    Two corrections, both of which mattered once the cadence went to 30 seconds:

    * Measured from the poll's *start*. Sleeping a full interval after the poll has
      finished stretches every period by the poll's own duration - two tab fetches,
      a couple of seconds, which is several percent of a 30-second cadence.
    * Jitter is symmetric. It used to be additive (0..N seconds on top), which kept
      requests aperiodic but also slowed the average period by N/2; `expected_polls`
      does not model that, so the shortfall showed up as missing coverage. Centred on
      zero, it keeps the aperiodicity and leaves the average at the interval.
    """
    jitter = max(config.poll.jitter_seconds, 0)
    offset = random.uniform(-jitter / 2, jitter / 2) if jitter else 0.0
    return max(interval.total_seconds() - elapsed + offset, MIN_SLEEP)


def _post(payload: dict, *, dry_run: bool, webhook_url: str | None, what: str) -> bool:
    """Send one standalone payload. Returns whether state may record it as delivered."""
    if dry_run:
        log.info("dry-run: would post %s: %s", what, payload)
        # Deliberately not treated as delivered, so repeated dry runs stay informative.
        return False
    try:
        send(payload, webhook_url or "")
    except NotifyError as exc:
        log.error("could not post %s: %s", what, exc)
        # Not recorded, so the next poll retries rather than losing the report.
        return False
    return True


def _parse_day(day: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(day)
    except ValueError:
        return None


def _day_label(day: str) -> str:
    parsed = _parse_day(day)
    return parsed.strftime("%a %d %b") if parsed else day


def day_tick(
    config: Config,
    state: State,
    *,
    now: dt.datetime,
    dry_run: bool = False,
    webhook_url: str | None = None,
    mention: str | None = None,
) -> State:
    """Open and close the polling day, pinging Discord at each edge.

    Both edges are detected from the clock on an ordinary loop iteration rather than
    scheduled separately, because a separate schedule would be one more thing that can
    silently stop - the failure this project exists to make impossible.

    The closing report is what makes the daily ping worth having: it carries the polls
    actually made against `expected_polls`, so a day the scheduler mostly dropped reads
    differently from a day when nothing opened up.
    """
    if not config.notify.daily_summary:
        return state

    today = local_now(config, now).date().isoformat()
    day = state.day

    # A tracked day that never got its closing report: this job's --max-runtime expired
    # before the window shut, or Actions dropped every remaining run. Report it late
    # rather than never - a missing report looks exactly like a dead bot.
    if day.is_open and day.date != today:
        log.info("closing %s late; its own job ended before the window did", day.date)
        state = _close(config, state, dry_run=dry_run, webhook_url=webhook_url,
                       mention=mention, clear=True)
        if state.day.is_open:
            # Discord rejected it. Leave the day open and retry on the next tick rather
            # than opening today over the top of a report that was never delivered.
            return state
        day = state.day

    if day.is_open and day.date == today and day_is_over(config, now):
        state = _close(config, state, dry_run=dry_run, webhook_url=webhook_url,
                       mention=mention, clear=False)
        return state

    # Opening edge: the first poll of a local day, inside a real window. `--ignore-window`
    # deliberately does not open a day, so local testing never fakes a report.
    if day.date != today and interval_at(config, now) is not None:
        expected = expected_polls(config, local_now(config, now).date())
        payload = build_day_start(
            date_label=_day_label(today),
            expected=expected,
            schedule=describe_schedule(config),
            username=config.notify.username,
            avatar_url=config.notify.avatar_url,
        )
        log.info("polling day %s opened; %d polls scheduled", today, expected)
        if _post(payload, dry_run=dry_run, webhook_url=webhook_url, what="day-start"):
            state = open_day(state, today)

    return state


def _close(
    config: Config,
    state: State,
    *,
    dry_run: bool,
    webhook_url: str | None,
    mention: str | None,
    clear: bool,
) -> State:
    day = state.day
    # A hand-edited or truncated date must not take the poller down with it: report the
    # count without a target rather than crashing the run that was about to poll.
    parsed = _parse_day(day.date or "")
    expected = expected_polls(config, parsed) if parsed else 0
    filled, releases = _filled_on(config, state, parsed)
    payload = build_day_end(
        date_label=_day_label(day.date),
        polls=day.polls,
        expected=expected,
        failures=day.failures,
        alerts=day.alerts,
        floor_percent=config.notify.coverage_floor_percent,
        mention=mention,
        username=config.notify.username,
        avatar_url=config.notify.avatar_url,
        filled=filled,
        releases=releases,
    )
    log.info(
        "polling day %s closed: %d/%d polls, %d fetch failure(s), %d alert(s)",
        day.date, day.polls, expected, day.failures, day.alerts,
    )
    if not _post(payload, dry_run=dry_run, webhook_url=webhook_url, what="day-end"):
        return state
    return clear_day(state) if clear else close_day(state)


def _filled_on(
    config: Config, state: State, day: dt.date | None
) -> tuple[list[dt.timedelta], int]:
    """How long each opening that filled on `day` (local date) stayed open, and how
    many of those were releases rather than cancellations."""
    if day is None:
        return [], 0
    spans: list[dt.timedelta] = []
    releases = 0
    for entry in state.lifetimes:
        opened = _parse_ts(str(entry.get("opened", "")))
        gone = _parse_ts(str(entry.get("gone_by", "")))
        if opened is None or gone is None or local_now(config, gone).date() != day:
            continue
        spans.append(gone - opened)
        releases += int(bool(entry.get("listed")))
    return spans, releases


def run_merge_state(state_path: Path, other: Path) -> int:
    """Fold a concurrently-pushed state file into ours, in place.

    Exists for the CI persist step: two runs that both wrote state/seen.json cannot be
    reconciled by git (see state.merge), but they reconcile trivially here. Needs
    neither a site profile nor a webhook, so it stays usable on the failure paths.
    """
    if not other.exists():
        log.info("nothing to merge: %s does not exist", other)
        return 0
    merged = merge(load(state_path), load(other))
    save(state_path, merged)
    log.info(
        "merged %s into %s: %d slot(s), %d notified marker(s)",
        other, state_path, len(merged.slots), len(merged.notified),
    )
    return 0


def run(args: argparse.Namespace) -> int:
    if args.merge_state:
        return run_merge_state(args.state, Path(args.merge_state))

    try:
        site = load_site(args.site)
    except SiteConfigError as exc:
        log.error("%s", exc)
        return 3

    config = load_config(args.config, known_tabs=set(site.tabs))
    state = load(args.state)
    fixture = Path(args.fixture).read_text(encoding="utf-8", errors="replace") if args.fixture else None

    webhook_url = os.environ.get(config.notify.webhook_url_env)
    mention = config.notify.mention
    if not mention and config.notify.mention_env:
        mention = os.environ.get(config.notify.mention_env)

    if not args.dry_run and not webhook_url:
        log.error(
            "%s is not set; refusing to run. Use --dry-run to test without Discord.",
            config.notify.webhook_url_env,
        )
        return 2

    if args.test_ping:
        return run_test_ping(
            config, site, webhook_url=webhook_url, mention=mention,
            dry_run=args.dry_run, fixture=fixture,
            revision=os.environ.get("GITHUB_SHA"),
        )

    if state.is_cold:
        log.info("cold start: this poll seeds state and will not notify")

    session = None if fixture else build_session(site)
    # Off for anything but a real run: a dry run or a replayed fixture must never order.
    buyer = None if fixture or args.dry_run else build_buyer(config, site)
    deadline = _utcnow() + dt.timedelta(minutes=args.max_runtime)
    total = 0

    try:
        while True:
            now = _utcnow()
            in_window = interval_at(config, now)
            interval = in_window

            # Before the window check, so the closing report still goes out on the
            # iteration that discovers the day has ended - including the one that then
            # exits because nothing more opens before this job's budget runs out.
            before = state
            state = day_tick(
                config, state, now=now, dry_run=args.dry_run,
                webhook_url=webhook_url, mention=mention,
            )
            if state is not before:
                save(args.state, state)

            if interval is None and not args.ignore_window and config.poll.drop_watch:
                # Outside every window, but watching for a batch drop: poll anyway, at
                # the slower drop-watch cadence.
                interval = config.poll.drop_watch
            elif interval is None and not args.ignore_window:
                if args.once:
                    log.info("outside the polling window; nothing to do")
                    return 0
                if now >= deadline:
                    break
                upcoming = next_open(config, now)
                if upcoming is None or upcoming >= deadline:
                    # Nothing opens before this job's budget runs out (a weekend, or
                    # after hours). Exiting beats burning runner time on no-op waits.
                    log.info("no polling window opens before this job ends; exiting")
                    break
                wait = (upcoming - now).total_seconds()
                log.info(
                    "outside the polling window; sleeping %.0f min until %s",
                    wait / 60, local_now(config, upcoming).strftime("%a %H:%M %Z"),
                )
                time.sleep(min(wait, (deadline - now).total_seconds()))
                continue

            if buyer:
                buyer.tick(now)
            streak_before = state.failure_streak
            state, sent = poll_once(
                config, state, site, now=now, session=session, fixture=fixture,
                dry_run=args.dry_run, webhook_url=webhook_url, mention=mention, buyer=buyer,
            )
            total += len(sent)
            if in_window is not None or args.ignore_window:
                # Attempted, not succeeded: a poll that could not reach the site still
                # used up one of the day's slots, and the report should say so.
                # Drop-watch polls are not counted: they are not part of the schedule
                # `expected_polls` describes, and counting them would let polling
                # outside the window hide a shortfall inside it.
                state = count_poll(
                    state,
                    failed=state.failure_streak > streak_before,
                    alerts=len(sent),
                )
            save(args.state, state)

            if args.once:
                return 0

            finished = _utcnow()
            if finished >= deadline:
                break
            nap = min(
                _sleep_for(
                    config, interval or DEFAULT_INTERVAL,
                    elapsed=(finished - now).total_seconds(),
                ),
                (deadline - finished).total_seconds(),
            )
            time.sleep(max(nap, 0))
    except KeyboardInterrupt:
        log.info("interrupted")
    finally:
        if session:
            session.close()
        if buyer:
            buyer.account.close()

    log.info("finished; %d notification(s) sent", total)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="slotwatch", description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG, type=Path)
    parser.add_argument("--state", default=DEFAULT_STATE, type=Path)
    parser.add_argument(
        "--site", default=None, type=Path,
        help="site profile YAML (default: $SITE_PROFILE, else ./site.yaml)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="single poll, then exit")
    mode.add_argument("--loop", action="store_true", help="poll until the window closes")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="never post to Discord; state is still saved so seeding works",
    )
    parser.add_argument("--fixture", help="parse a saved API response instead of fetching")
    parser.add_argument(
        "--max-runtime", type=float, default=120,
        help="minutes before --loop exits (Actions jobs cap at 6h)",
    )
    parser.add_argument(
        "--test-ping", action="store_true",
        help="fetch once and post a deploy-check summary to Discord; ignores state",
    )
    parser.add_argument(
        "--ignore-window", action="store_true",
        help="poll regardless of the configured time windows",
    )
    parser.add_argument(
        "--merge-state", metavar="OTHER",
        help="fold another state file into --state and exit; used by CI to reconcile "
             "two runs that both wrote state, which git cannot merge",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.once and not args.loop:
        args.once = True
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
