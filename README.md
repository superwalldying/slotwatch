# slotwatch

Discord alerts when a watched booking slot becomes available on a recreational-session
booking site and, if you switch it on, buys the slot for you the moment it opens.

> **Which site?** Deliberately not recorded here. Every target detail — domain, endpoint,
> tab identifiers, venue labels — lives in a runtime **site profile** that is never
> committed. See [Configuration](#configuration).
>
> That holds on the error path too, which is the part that is easy to miss: `requests`
> writes the host and path into the text of its own exceptions, and fetch failures are
> logged by this public repo's Actions runs and posted to Discord as health warnings. So
> `fetch.py` scrubs every error it raises, the same way `notify.py` scrubs the webhook
> URL — by pattern and by the profile's literal values, with a contract test for each.

## What it actually watches for

Written for a case where the wanted sessions were *nearly always already full* — at the
time of writing, 15 of 16 matching slots were sold out — so "new slots dropped" was the
wrong thing to wait for. The signal that actually fires is a **cancellation freeing a
spot**.

| Trigger | Meaning |
|---|---|
| `reopened` | A known slot went from full → available. **The primary signal.** |
| `new_slot` | An unseen slot appeared already bookable — usually a new date entering the rolling window — or a slot that was *listed* full opened within 48 hours: a batch being released. |
| `listed` | An unseen slot appeared already full. The heads-up that a batch is being published and will open soon. |
| `health` | The scraper stopped making sense of the page. Exists so silence is never mistaken for "nothing available yet". |

**Batch drops are published full first.** Both on record did it. On 2026-10-13, twelve
Beacon rows appeared at 15:30 ET, every one marked sold out; at ~16:00 they opened, and all
four Advanced dates were gone by 17:00. The 2026-10-14 Sunday batch was listed overnight,
while the watcher was off, and by its first poll at 10:02 every Court 1 4pm date was
already full. So a listing is worth a ping of its own — `listed`, which mentions you — and
the opening that follows is announced as `new_slot` rather than `reopened`, so the wide
drop-watch rule, which listens for `new_slot` alone, hears it even when a new season's
strings no longer match the narrow rules.

Every alert row that is open carries a **⚡ Checkout** link, and the bot can place the
order itself — see [Buying a slot](#buying-a-slot).

Separately, a **deploy check** runs on every code or config change and posts a Discord
summary of what the bot can currently see. Same reasoning as `health`: a broken secret, an
invalid site profile and drifted markup all look exactly like "nothing has opened up yet",
so each push proves the whole path — tests, real fetch, parse, and Discord delivery.

```
🧪 Deploy check passed
Read 24 slot(s) from <tab> — 7 bookable, 17 full.
Matching your rules right now: 1 bookable slot(s).
Parser anomalies: none.
Active rules: Court 1, late block · Any Intermediate opening
Polling: Mon-Sun 08:00-22:00 every 10s · all other hours every 10s — America/New_York
Auto-checkout: on for Beacon Advanced reopening — wallet $48.00, at most 2 a day.
One-tap checkout: set up this browser
```

Run it yourself with `--test-ping`. It never reads or writes state, and exits non-zero on
a fetch failure or parser anomaly so drift turns the build red too.

Deliberately *not* alerts: a slot selling out, a slot ageing off the rolling window, the
spaces-left count ticking down, or **a session that has already finished**.

That last one needs saying, because the page keeps same-day rows listed — the live
capture carries six rows dated its own capture day. A cancellation can therefore free a
spot in a block that is already over, and a ping you cannot act on is how you learn to
ignore the ones you can. Suppression is measured against the session's **end**, not its
start: a spot freed thirty minutes into a three-hour block is still worth taking.

It fails open in every direction. No local clock, an unreadable date, an unreadable time
— each of those alerts anyway, because staying quiet is the failure this project exists
to prevent. The bot goes silent only when it is certain the session is done. An
unreadable time is also flagged as a parser anomaly, so drift that disables expiry
surfaces through `health` rather than quietly widening what gets announced.

## The daily heartbeat

Two more messages a day, at the edges of the polling window. Neither mentions you — a
phone buzzing twice daily for routine news gets the channel muted, and a muted channel is
how the real alert gets missed.

```
🟢 Polling opened — Mon 27 Jul
Watching for the rest of the day — 5040 polls scheduled.
Schedule: Mon-Sun 08:00-22:00 every 10s · all other hours every 10s — America/New_York
```

The closing one is the one that earns its place. It reports polls **made** against polls
**scheduled**:

```
🌙 Polling closed — Tue 28 Jul
5031 of 5040 scheduled polls (100%) — 9 short.
Fetch failures: 2 of those attempts could not read the page.
Alerts sent today: 1.
Openings that filled today: 3 — fastest <1 min, median 12 min.
```

That last line is how long each opening on the watched tabs lasted before it was taken,
measured poll to poll. It says what you are racing: spots that go in under a minute are
being taken by something faster than a person, and only auto-checkout competes with that.

Without that ratio, a silent day is ambiguous — "nothing opened up" and "the watcher was
barely running" look identical, and the second is the failure this whole project is built
around. So a day that lands under `coverage_floor_percent` (default 75) is the one daily
message that *does* mention you:

```
⚠️ Polling closed short — Mon 27 Jul
1714 of 5040 scheduled polls (34%) — 3326 short.
⚠️ Most of the day went unwatched. Scheduled jobs were dropped or started late, so an
opening could have come and gone unseen. A day this short is not a quiet day.
```

Both edges are detected from the clock during an ordinary poll rather than scheduled
separately, since a separate schedule is one more thing that can silently stop. If a job
hits `--max-runtime` before the window shuts, the closing report goes out late — on the
next day's first poll — rather than not at all. Set `daily_summary: false` to switch the
pair off.

## Configuration

Two files, with a firm split:

| File | Committed? | Contains |
|---|---|---|
| `rules.yaml` | yes | What to get pinged about, and when to poll |
| `site.yaml` | **no** (gitignored) | Which site, and how to address it |

```bash
cp site.example.yaml site.yaml   # then fill in the real values
```

In CI, the same YAML is supplied through the `SITE_PROFILE` secret instead of a file, so
no workflow step ever writes target details into the tree.

`rules.yaml` intentionally omits venue names: rules scope by `tab:` instead, and naming
venues in a committed file would defeat the point of keeping the target out of the repo.

## Setup

1. **Discord webhook**: channel → Edit Channel → Integrations → Webhooks → New Webhook →
   Copy URL.
2. **Repo secrets** (Settings → Secrets and variables → Actions):
   - `SITE_PROFILE` — the full contents of your `site.yaml`.
   - `DISCORD_WEBHOOK_URL` — the webhook URL.
   - `DISCORD_MENTION` — your Discord user ID as `<@123456789>`, so alerts buzz your
     phone instead of sitting unread. (Developer Mode → right-click yourself → Copy User ID.)
3. **Make the repo public.** Actions minutes are unlimited on public repos, which is what
   pays for the self-pacing poller. Secrets stay secret on public repos, and nothing
   identifying lives in the tree. To stay private instead, see the note in
   [poll.yml](.github/workflows/poll.yml) — drop `--loop` for a `*/5` cron and accept
   the latency, which on the evidence below is hours rather than minutes.
4. **Edit [rules.yaml](rules.yaml)** to change what pings you. GitHub's web/mobile editor
   is fine for this.
5. **Buying** (optional): see [Buying a slot](#buying-a-slot) for auto-checkout and for
   the one-tap links. The links need GitHub Pages: Settings → Pages → Deploy from a branch
   → `main`, folder `/docs`.

## Local use

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"   # Windows
pytest -q        # 488 tests, fully offline, no site profile needed
pytest -m live   # opt-in canary; hits the real site once, skips without a profile
```

```bash
# See what it would say, without touching Discord
python -m slotwatch.main --once --dry-run --ignore-window

# Replay a fixture instead of fetching
python -m slotwatch.main --once --dry-run --ignore-window \
  --fixture tests/fixtures/primary_reopened.json

# Deploy check: what can the bot see right now?
python -m slotwatch.main --test-ping --dry-run

# What CI runs
python -m slotwatch.main --loop --max-runtime 330

# Reconcile two runs that both wrote state (what CI's persist step calls on a
# rejected push). Needs neither a site profile nor a webhook.
python -m slotwatch.main --state state/seen.json --merge-state other.json
```

`--dry-run` still writes state (so seeding works) but never posts and never marks events
as notified, so you can re-run it freely.

Exit codes: `0` success · `2` no webhook configured · `3` no site profile found.

## Polling schedule

**Every 10 seconds, at every hour, every day**, since the site moved to a new system in
2026-12. The average detection lag is about 5 seconds. Two things changed at once:

- **It got cheap.** The new site serves every venue in one response of about 0.6 KB, where
  the old one sent 42 KB per tab. This is 6 requests a minute; the site's own response
  headers allow 100.
- **The refund rule changed.** The old one wanted weekend cancellations in by Friday 3pm,
  so freed spots clustered on weekday afternoons and a 10:00–17:00 window made sense. The
  new one gives wallet credit up to 12 hours before the start. For a 7:30pm session the
  last moment is 7:30 that morning; for a 4pm one it is 4am.

The 08:00–22:00 window in `rules.yaml` therefore no longer decides how often the bot looks.
It only sets the hours the daily coverage report measures, and when that report is sent.
The *drop watch* (`drop_watch_seconds`) covers every other hour at the same speed.

Two scheduling facts worth knowing:

- **The window is enforced in Python, not cron.** Cron is UTC-only; a fixed UTC window
  would slide an hour every November. `config.interval_at` uses real `zoneinfo` rules and
  is unit-tested across a DST boundary, as is `config.expected_polls` — the day's target
  is 14 local hours in both DST states, not a fixed number of UTC hours.
- **Cron sets neither the cadence nor the start time.** This turned out to matter far more
  than expected, and is worth its own section.

### Cron is later than you think

*The numbers in this section are from the 7-hour weekday window used until 2026-12.*

Measured over ten consecutive real starts on this repo, GitHub's scheduled-event
dispatcher ran **3h14m to 5h06m behind cron, never once under three hours**. The weekly
heartbeat came in 6h05m late. The commonly quoted "5–15 minutes of drift" is off by an
order of magnitude here.

None of it is queueing. Every run had `run_started_at == created_at` and picked up a
runner in under ten seconds — identical to push-triggered workflows in the same repo,
which start in about three seconds. The entire delay is GitHub declining to emit the
event; the run does not exist yet, so there is nothing to inspect. `schedule` is
documented as best-effort, is the lowest-priority event type, and runs may be dropped
outright.

The original schedule pinned five crons near the window and consequently covered **37–50%
of it**: the first job of the day never arrived before early afternoon, and the last two
landed after the window shut and no-oped. The morning was structurally unreachable no
matter how well the poller behaved.

The fix is to stop guessing when a job will arrive:

- **Offer a job every hour** across the whole band in which a 3–6 hour delay can still
  land usefully (`7 5-19 * * 1-5`). Whichever arrives first starts the chain,
  `concurrency: poll` serialises the rest into a back-to-back handover, and arrivals
  outside the window cost about twenty seconds each.
- **A 330-minute `--max-runtime`**, so a job arriving before the window can wait it out
  instead of exiting, and two chained jobs span the 7-hour window with slack.

Simulated against the measured delay this holds 100% coverage in both DST states, and
still returns 85%+ if the delay were to double. Worth knowing which half did the work:
raising `--max-runtime` alone moves coverage 44% → 49%, because a longer job still cannot
start before GitHub offers it one. **Spreading the crons is the fix; the longer budget
only closes the worst case.**

The narrower 10:00 window is part of the same trade — seven hours is cheaper to cover
completely than eight covered partially.

None of this is trusted blindly: the end-of-day report counts polls actually made against
`expected_polls`, so if the delay changes character again you will be told rather than
left guessing.

And it did change character. Deliveries later fell from 6–11 per weekday to 1–2, landing
at 12:27 and 13:24 ET — straight into the middle of the window rather than early enough to
sleep into it. Coverage went 99% → 63% → 49% with nothing in this repo having changed.
Spreading the crons cannot fix a dispatcher that emits almost nothing.

So the cadence now comes from outside GitHub: a Cloudflare Worker in [trigger/](trigger/)
fires `poll.yml` via `workflow_dispatch` hourly — around the clock since the drop watch
(2026-12-19), so that one job is always running. A dispatch creates its run in
the same second the API call is made. The cron in `poll.yml` stays as a backstop and
`concurrency: poll` de-duplicates whatever GitHub does deliver, so the Worker is strictly
additive — it can never leave the bot worse off than the cron alone.

Which buys two more silent failures to close, both found on 2026-11-29 and both
instructive about what "working" looks like from the outside.

**The token expires.** The Worker's PAT died around 2026-11-27 — a 90-day default on a
token created 2026-08-29. Every dispatch from then on was rejected, which the Worker
*does* report: nine invocations on 2026-11-29 made two subrequests each, the GitHub call
plus a Discord alert, against one subrequest per invocation on 2026-11-26. That half of
the design worked. Set a real expiry and put it in a calendar.

**The Friday that never ran.** The cron said `55 13-21 * * 1-5`, meaning Mon–Fri.
Cloudflare indexes day-of-week from 1 = Sunday, so it scheduled Sun–Thu. Measured over 400
dispatches from 2026-09-24 to 2026-11-26: Mon 81, Tue 76, Wed 79, Thu 83, Sun 81, Fri **0**.
Friday — the refund-cutoff day, the one `rules.yaml` then polled at 1-minute cadence — had never
once been dispatched since the Worker was deployed, and three months of Fridays ran on
GitHub's cron alone at whatever coverage luck supplied (82% on 2026-11-27). Nothing looked
wrong, because a Friday GitHub happens to cover is indistinguishable from a Friday the
Worker covered. The cron is now `* * *`; see the note in
[trigger/wrangler.toml](trigger/wrangler.toml) for why day-of-week is not worth naming.

[trigger-watchdog.yml](.github/workflows/trigger-watchdog.yml) exists because both faults
present identically from this repo: no dispatches. It counts them once a weekday evening
and pings you, mention included, when the newest is over 18 hours old — a healthy run sees
about an hour, a day that dispatched nothing sees 25+. It does not care *why*, which is the
point: a rejected token and a day the cron never scheduled both get caught, and so does
whatever the third cause turns out to be. It is silent when the trigger is alive — the run
log is the record — because the project's stated ceiling is two routine messages a day
before a channel gets muted.

It is a backstop with the same weakness as everything else here: a watchdog that GitHub
never schedules says nothing either. The weekly [heartbeat](.github/workflows/heartbeat.yml)
commit remains the canary for Actions as a whole.

### Why CI merges state in Python

Both scheduled workflows commit `state/seen.json` back to the branch, and two runs can
end up writing it at once. Git cannot reconcile that file: runs that each create it
conflict `add/add`, a line-wise merge of a JSON object means nothing, and taking one side
wholesale drops either a sighting (inventing a "new slot" later) or a notified-marker
(re-pinging a slot you were already told about). `state.merge` computes the union
instead — newer sightings win, notified-markers are unioned with the later timestamp —
and CI calls it through `--merge-state`, then commits the result as an ordinary
fast-forward.

The overlap that made this necessary is worth naming: `actions/checkout` defaults to
`github.sha`, which a *scheduled* run pins when the run is **created**. A run queued
behind the `concurrency: poll` lock starts with a SHA that is minutes or hours stale, so
the default checkout silently misses state a previous run already pushed. Both workflows
check out `github.ref_name` instead.

## How the data is read

The site is a single-page app over a JSON API, and [fetch.py](src/slotwatch/fetch.py)
makes the same public request its listing page makes. The answer covers every venue. A
*tab* in the site profile is a filter over it, by gym id, weekday or both, so watching
another venue costs nothing.

Each row carries a stable numeric id, used as the dedup key and as what checkout orders.
The ids survived the migration, so the bot's memory did too. Spaces left are `Max` minus
`Reserved`, which is how the site's own page works them out.

The API reports its own errors with HTTP 200, so only a body that says `Success` counts as
an answer. Anything else is retried, and then reported as a failed poll.

## Buying a slot

The site now needs a login to check out, and login is behind a CAPTCHA. Once you are
logged in, though, ordering is a single call, and it ends in one of two ways:

- **Your wallet on the site covers the price:** the order completes there and then.
- **It doesn't:** the site hands back a card-payment page. The spot does
  not seem to be reserved until you pay.

A funded wallet is what makes this fast, since nothing is left to type. Top it up on the
site under Profile → Wallet. Wallet credit is non-refundable, so add what you expect to
play.

| Route | From a spot opening to it being yours |
|---|---|
| Auto-checkout, wallet funded | ~5 seconds, asleep or not |
| Auto-checkout, wallet short | Not until you pay by card from the link; anyone can take it first |
| One-tap link, wallet funded | ~5 seconds, plus however long you take to tap |
| By hand | Find it, add to cart, open cart, tick waiver, continue, pay |

### Auto-checkout

The bot orders the slot before it messages you. To switch it on:

1. Read the site's Waiver and Release. Every order accepts it on your behalf.
2. Log in to the site in a desktop browser. Open the developer tools (F12) → Network,
   reload, click any request to `API/portal/`, and copy the whole value of its **Cookie**
   request header.
3. Save it as the `SITE_SESSION` Actions secret, using GitHub's web page (Settings →
   Secrets and variables → Actions).
4. Set `enabled: true` under `auto_checkout` in [rules.yaml](rules.yaml), and check the
   limits there. Only rules with `auto_buy: true` buy.
5. On the Actions tab, cancel the poll run in progress *and* any queued one, since both keep
   the old secrets, then start a new one with **Run workflow**.
6. Run the **Deploy check** workflow the same way. Its message says whether the login worked,
   with your wallet balance.

**That cookie is your login.** Anyone holding it can act as you on the site, and spend the
wallet. It lives only in the Actions secret. Logging out on the site may end it.

What limits it:

- It can spend only what is in the wallet. It never sees a card, and a payment page still
  needs you.
- `max_per_day`, `max_fee`, `skip_dates`, and never two sessions on one day.
- `min_notice_hours`: by default nothing starting within 12 hours, the site's cut-off for
  getting credit back, so anything it buys can still be undone.
- It orders a given session once, ever. An unpaid checkout is not started again.
- If the site doesn't answer an order, it looks at your sessions instead of ordering again.
- If it can't read what you already have, it buys nothing.

When the login expires you get a 🔑 message, and alerts carry on without buying. The log
and the state file are public, so they never carry a receipt, a balance or a token.

### One-tap checkout

Works without giving the bot your login. The API refuses calls from other websites, so the
order has to come from the booking site's own page. A small userscript does that:

- Open the deploy check's *set up this browser* link on the device you book from, and
  follow the steps. [docs/go.html](docs/go.html) builds the script for you.
- From then on a ⚡ Checkout link opens the site, orders those rows straight away, and lands
  on the receipt or the card page. **With a funded wallet, a tap is a purchase.**
- Without the script the same link simply opens the listing.

One order takes at most four rows, so a drop of eight gets two links of four. Links carry a
key derived from the webhook URL, and the script ignores any link without it. Otherwise any
web page could send your browser to one and spend your wallet. If you change the webhook,
set the browser up again.

### Not yet known

This was read from the site's public page script on 2026-12-28. A logged-in test that day
started checkouts without paying: the site accepted them, and its count of taken spots did
not change. Nothing has been paid for yet, so the first real order is also the first full
test. Still open:

- how long a login lasts, and whether it works from a different address than yours
- how the site feels about it. Nothing on it forbids automation, but it did just put a
  CAPTCHA on login, and it could suspend an account it dislikes

## Architecture

Pure core, I/O only at the edges.

| Module | Role |
|---|---|
| [site.py](src/slotwatch/site.py) | Runtime site profile. The only place target details exist |
| [fetch.py](src/slotwatch/fetch.py) | Reads the public listing |
| [checkout.py](src/slotwatch/checkout.py) | Orders slots with your login. The only module that spends money |
| [notify.py](src/slotwatch/notify.py) | Only module touching Discord; scrubs the webhook URL from every error |
| [parse.py](src/slotwatch/parse.py) | Listing JSON → `ParseResult`. Pure |
| [diff.py](src/slotwatch/diff.py) | `(state, observation)` → events. Pure |
| [rules.py](src/slotwatch/rules.py) | Slot ↔ `WatchRule` matching. Pure |
| [format.py](src/slotwatch/format.py) | Events → one batched Discord embed. Pure |
| [config.py](src/slotwatch/config.py) | `rules.yaml` + DST-safe window gating. Pure |
| [state.py](src/slotwatch/state.py) | Durable memory across runs, the daily tally, and the concurrent-write merge |
| [main.py](src/slotwatch/main.py) | Wiring, CLI, self-pacing loop |
| [docs/go.html](docs/go.html) | Hands out the one-tap userscript, and opens the payment page for an unpaid order. Static; names no site |

Rules are *data*, not code, which is what lets a later phase add slash commands (Discord
HTTP Interactions on a serverless worker, rewriting `rules.yaml` via the GitHub API)
without the poller changing.

## Why this is tested the way it is

The behaviour that matters is a **transition between two page states over time**. You
cannot summon that against the live site — you would wait days for a real cancellation.
Fixture pairs are not a convenience here, they are the only way to exercise the feature at
all.

One fixture is a real API response with the venue names anonymised. Two more are captures
from the old site converted to the new shape. The transition variants are derived by
[make_variants.py](tests/fixtures/make_variants.py), and CI verifies they still regenerate
identically.

Behaviours worth knowing are locked in by tests:

- **Cold start seeds silently** — otherwise run #1 pings every currently-listed row.
- **Empty state is zero slots, not an error** — conflating them is the one bug that would
  make the bot fail silently forever.
- **A degraded listing never reads as an empty one** — it returns the good rows plus
  anomalies, and an incomplete row is skipped rather than guessed at.
- **Buying fails closed**, the opposite of alerting: anything unreadable is a reason not to.
- **A failed Discord post does not advance state**, so the alert is retried instead of
  forgotten.
- **Batching** — six simultaneous openings are one message, not six buzzes.
- **Cooldown** — a slot flapping full ↔ open cannot ping on every poll.
- **A merge never drops a notified-marker**, since a lost marker re-pings a slot you
  were already told about — the property that rules out "just take one side".
- **Expiry fails open** — no clock, no date or no readable time each still alert. The
  fail-open cases are the load-bearing half of that feature, not the happy path.
- **A finished session is still recorded in state.** Dropping it from the observation
  would look like ageing off the rolling window, and its return would then read as a
  brand-new slot.
- **An undelivered daily report stays pending**, and is never overwritten by the next
  day opening on top of it.

## Known limits

- Fixtures freeze the API as captured; only the `health` trigger and `pytest -m live`
  cover future site changes.
- Messages cannot deep-link the site's venue tabs, so each alert names the one to click.
  The ⚡ Checkout link skips them, but needs one-time setup per browser.
- The rolling window means dates silently disappear off the back; expected, never alerted.
- Obscuring the target reduces casual discoverability — it is not anonymity. Anyone who
  runs the bot, reads the secret, or inspects outbound traffic learns the target.
- The daily report can only be sent by a job that runs. A day on which Actions dropped
  *every* scheduled start produces no report at all until the next run picks it up —
  the weekly [heartbeat](.github/workflows/heartbeat.yml) commit is the backstop for
  that, not the daily ping.
