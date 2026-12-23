# slotwatch

Discord alerts when a watched booking slot becomes available on a WordPress-backed
recreational-session booking site.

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

Every alert row that is open carries a **⚡ Checkout** link — see
[One-tap checkout](#one-tap-checkout).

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
Polling: Mon-Fri 10:00-17:00 every 30s · all other hours every 5 min — America/New_York
One-tap checkout: set up this browser · preview a filled form (never submits)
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
Watching for the rest of the day — 840 polls scheduled.
Schedule: Mon-Fri 10:00-17:00 every 30s · all other hours every 5 min — America/New_York
```

The closing one is the one that earns its place. It reports polls **made** against polls
**scheduled**:

```
🌙 Polling closed — Tue 28 Jul
838 of 840 scheduled polls (100%) — 2 short.
Fetch failures: 2 of those attempts could not read the page.
Alerts sent today: 1.
Openings that filled today: 3 — fastest <1 min, median 12 min.
```

That last line is how long each opening on the watched tabs lasted before it was taken,
measured poll to poll. It is the evidence for what to build next: spots that go in under
a minute are being taken by something faster than a person, and only automatic booking
competes with that; spots that last minutes are a race the one-tap link already wins.

Without that ratio, a silent day is ambiguous — "nothing opened up" and "the watcher was
barely running" look identical, and the second is the failure this whole project is built
around. So a day that lands under `coverage_floor_percent` (default 75) is the one daily
message that *does* mention you:

```
⚠️ Polling closed short — Mon 27 Jul
288 of 840 scheduled polls (34%) — 552 short.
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
5. **One-tap checkout** (optional): Settings → Pages → Deploy from a branch → `main`,
   folder `/docs`. Then open the deploy check's *set up this browser* link on the phone
   you book from, enter your name and email, and Save. In Discord, turn off opening links
   in the in-app browser, so the alert's link lands in the browser you set up. See
   [One-tap checkout](#one-tap-checkout).

## Local use

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"   # Windows
pytest -q        # 428 tests, fully offline, no site profile needed
pytest -m live   # opt-in canary; hits the real site once, skips without a profile
```

```bash
# See what it would say, without touching Discord
python -m slotwatch.main --once --dry-run --ignore-window

# Replay a fixture instead of fetching
python -m slotwatch.main --once --dry-run --ignore-window \
  --fixture tests/fixtures/primary_reopened.html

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

**Temporarily hourly, since 2026-12-23.** The site is offline while it moves to a new
system, so `rules.yaml` polls once an hour at all times. The cadences described below are
the normal ones, to be restored once the site is back and the bot can read it.

**Every 30 seconds, weekdays 10:00–17:00 America/New_York.** The target's refund rules
require weekend cancellations by mid-afternoon Friday, so freed spots cluster on weekdays,
which is what makes the window defensible. It was a 3-minute cadence with a 1-minute
Friday 12:00–15:00 block until 2026-12-19. Across 61 reopenings on record, about half
were caught 11:00–12:00 or 14:30–15:30, and ten at 15:02–15:08, just past that block's
edge. A flat 30 seconds removes the edge and puts the average detection lag at about 15
seconds.

That is 840 polls a day. The window opens at 10:00 rather than 09:00 because the first
hour bought little, and a narrower window covered completely beats a wider one covered
half the time — see below for why that was the choice on offer.

**Every 5 minutes at all other hours, any day** — the drop watch (`drop_watch_minutes`).
A batch drop is published whenever the venue gets round to it, and the 2026-10-14 batch
was listed and filled overnight, while a window-only watcher was asleep. Drop-watch polls
alert like any other, and they catch weekend cancellations too, at the slower cadence.
They are **not** counted in the daily coverage report, which still measures the windows
alone, so polling outside them cannot hide a shortfall inside them.

**Temporarily wider.** Mon 2026-12-21 and Tue 2026-12-22 run the 30-second cadence
08:00–21:00, because a new batch of dates is expected on those days. The drop watch
already sees every hour at 5 minutes; these two days buy the full cadence across the
likeliest publishing hours, since the 2026-10-13 batch showed a released date can be gone
within the hour. `rules.yaml` and `tests/test_config.py` both carry the matching revert
note.

Each poll fetches every configured tab, so with the two tabs in `rules.yaml` that is
**~1,700 requests in a 7-hour window, plus ~400–580 from the drop watch** — at ~42 KB a
response, roughly 90 MB a day. That is no longer "slower than a person browsing": it is
one request per tab every 30 seconds, from an honestly named `User-Agent`, and so easy to
identify. That was a deliberate trade, made because spots were going to faster bots.

Two scheduling facts worth knowing:

- **The window is enforced in Python, not cron.** Cron is UTC-only; a fixed UTC window
  would slide an hour every November. `config.interval_at` uses real `zoneinfo` rules and
  is unit-tested across a DST boundary, as is `config.expected_polls` — the day's target
  is 7 local hours in both DST states, not a fixed number of UTC hours.
- **Cron sets neither the cadence nor the start time.** This turned out to matter far more
  than expected, and is worth its own section.

### Cron is later than you think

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

The obvious page URL cannot see the wanted tab. It only ever server-renders **tab 1** of
a program group, which in this case is a different, permanently empty venue — scraping it
would have looked like "nothing available, ever". Probing the page's filter parameter
across its whole range found no value that renders the wanted tab directly.

Every other tab loads only through the same `POST` the site's own front-end fires on each
tab click, which is what [fetch.py](src/slotwatch/fetch.py) reproduces.

Each row yields a stable numeric id from its radio value (`16194#24#16.0` → `16194`),
used as the dedup key — page text is never hashed. The middle `#` field is ignored: it
was constant on one capture and varied unrelatedly on another.

**On `robots.txt`:** the target disallows its whole WordPress admin directory, where this
endpoint lives. It omits the `Allow: /wp-admin/admin-ajax.php` line WordPress core has
emitted since 4.0, and its other rules match a pre-4.0 template — it reads as legacy
boilerplate rather than a decision about this endpoint, which is designed to be publicly
callable and is hit by every ordinary visitor. No compliant alternative reaches the
wanted tab. The bot is honest rather than gentle: an honest `User-Agent` (verified served
fine — no browser impersonation), jittered intervals and backoff on failure, but since
2026-12-19 one request per tab every 30 seconds inside the window and every 5 minutes
outside it. Judge that trade for yourself before running it.

## One-tap checkout

The booking form is in the public page as plain HTML. It posts to a registration-payment
page with:

- one `f_GameID` per ticked row, carrying the checkbox's full value (`16194#24#16.0`)
- `All_GameID`, the same values joined with `|`
- first name, last name, email, and the email again
- the waiver checkbox

There is no nonce and no login, and the page's `Validate()` runs only in the browser.
Read from the page source and its `openplay.js`; nothing was submitted to learn it.

So each alert row that is open carries a link to [docs/go.html](docs/go.html), served by
GitHub Pages. That page builds the same form and submits it **from your own browser**.
You land on the card payment page with a fresh order number, just as if you had pressed
Checkout yourself. That replaces opening the site, clicking the tab, finding the row,
ticking it, typing four fields and ticking the waiver. Paying is the only step left, and
it is also where the race is decided (see below), so have card autofill set up in the
browser you book from.

When several rows open at once, the alert also carries combined links. The form takes at
most four rows, so a drop of eight gets two links of four, each labelled with the dates it
covers. Each link is its own checkout and its own payment, so tap the one with the dates
you want most first.

**Submitting does not hold the spot, as far as can be told.** A manual checkout on
2026-11-29 landed on a hosted card-payment gateway: reached by POST, nothing in the
address bar, and an order number made at submit time. In that kind of flow the site
records the registration only once payment completes, so whoever *pays* first wins. This
was inferred from the page; nobody watched the listing while a payment was pending. It is
also why the bot stops at the payment page: going further would mean it holding a card
number and CVV, which it never should.

What keeps it safe to publish:

- **No personal details anywhere shared.** Your name and email are stored only in your
  browser's `localStorage`, entered once on the page's setup screen. They are not in the
  repo, the link, the Discord message or any secret, and the bot never sees them.
- **No target in the repo or the link.** The page learns where to post from that same
  setup. The deploy check's *set up this browser* link fills the address in, and you
  still press Save.
- **Not a relay.** A checkout link carries only row values. It cannot say where to post,
  and a value that does not look like `digits#digits#number` sends nothing at all.
- **No Referer.** The page sends no Referer, so the site's logs do not lead back to this
  repository.

**Testing it while everything is sold out.** A sold-out row's checkbox is disabled on the
site, but its value is still in the page, so the bot can read it. The deploy check carries
a *preview a filled form* link for the first watched row, full or not. It shows exactly
what would be sent, and submits only if you press a separate button. Don't press it for a
full session: the site may not check availability, and you'd be left with a registration
that can never be filled.

**Not yet known: whether the site accepts a POST arriving from another site.** A Referer
or Origin check would reject it. That's unlikely for a form with no token at all, but only
the first real use will tell, and the ordinary *Book now* link stays in every alert.

## Architecture

Pure core, I/O only at the edges.

| Module | Role |
|---|---|
| [site.py](src/slotwatch/site.py) | Runtime site profile. The only place target details exist |
| [fetch.py](src/slotwatch/fetch.py) | Only module touching the target site |
| [notify.py](src/slotwatch/notify.py) | Only module touching Discord; scrubs the webhook URL from every error |
| [parse.py](src/slotwatch/parse.py) | HTML → `ParseResult`. Pure |
| [diff.py](src/slotwatch/diff.py) | `(state, observation)` → events. Pure |
| [rules.py](src/slotwatch/rules.py) | Slot ↔ `WatchRule` matching. Pure |
| [format.py](src/slotwatch/format.py) | Events → one batched Discord embed. Pure |
| [config.py](src/slotwatch/config.py) | `rules.yaml` + DST-safe window gating. Pure |
| [state.py](src/slotwatch/state.py) | Durable memory across runs, the daily tally, and the concurrent-write merge |
| [main.py](src/slotwatch/main.py) | Wiring, CLI, self-pacing loop |
| [docs/go.html](docs/go.html) | One-tap checkout page (GitHub Pages). Static; names no site; your details stay in your browser |

Rules are *data*, not code, which is what lets a later phase add slash commands (Discord
HTTP Interactions on a serverless worker, rewriting `rules.yaml` via the GitHub API)
without the poller changing.

## Why this is tested the way it is

The behaviour that matters is a **transition between two page states over time**. You
cannot summon that against the live site — you would wait days for a real cancellation.
Fixture pairs are not a convenience here, they are the only way to exercise the feature at
all.

Three fixtures are real captures with proper nouns and contact details anonymised; their
structure is byte-faithful to the live page. The transition variants are derived by
[make_variants.py](tests/fixtures/make_variants.py), and CI verifies they still regenerate
identically.

Behaviours worth knowing are locked in by tests:

- **Cold start seeds silently** — otherwise run #1 pings every currently-listed row.
- **Empty state is zero slots, not an error** — conflating them is the one bug that would
  make the bot fail silently forever.
- **Degraded markup never returns a silently-empty list** — it returns the good rows plus
  anomalies, and a malformed row is skipped rather than mis-assigned.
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

- Fixtures freeze the markup as captured; only the `health` trigger and `pytest -m live`
  cover future site changes.
- Messages cannot deep-link the tab (tab switching is JS-driven), so each alert names the
  tab to click. The ⚡ Checkout link skips the tab entirely, but needs one-time setup per
  browser, and the first real use is also its first test against the live site.
- The rolling window means dates silently disappear off the back; expected, never alerted.
- Obscuring the target reduces casual discoverability — it is not anonymity. Anyone who
  runs the bot, reads the secret, or inspects outbound traffic learns the target.
- The daily report can only be sent by a job that runs. A day on which Actions dropped
  *every* scheduled start produces no report at all until the next run picks it up —
  the weekly [heartbeat](.github/workflows/heartbeat.yml) commit is the backstop for
  that, not the daily ping.
