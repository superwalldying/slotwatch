# slotwatch-trigger

A Cloudflare Worker that fires `poll.yml` via `workflow_dispatch`, because GitHub's own
scheduled-event dispatcher stopped delivering. See the header comment in `worker.js` for
the measurements behind that.

This is **additive**. The cron in `poll.yml` stays exactly as it is, and `concurrency: poll`
de-duplicates whatever GitHub does deliver, so a broken Worker leaves the bot no worse off
than it is today.

## Setup

### 1. A GitHub token

Create a **fine-grained** PAT at <https://github.com/settings/personal-access-tokens/new>:

| Field | Value |
|---|---|
| Repository access | Only select repositories → `slotwatch` |
| Repository permissions | **Actions: Read and write** |
| Expiration | 366 days, or no expiration |

`Metadata: Read` is added automatically and is required. Nothing else is needed — notably
*not* `Contents: write`, so this token cannot modify the workflow it triggers.

> A `repository_dispatch` integration would have needed `Contents: write` instead. That is
> strictly more privilege for no benefit, which is why this uses `workflow_dispatch`.

### 2. Deploy

Requires Node.js ≥ 22 for Wrangler.

```sh
cd trigger
npx wrangler@latest secret put GH_TOKEN            # paste the PAT
npx wrangler@latest secret put DISCORD_WEBHOOK_URL # same webhook the bot uses
npx wrangler@latest deploy
```

Secrets are encrypted at rest and cannot be read back out — only overwritten.

Without Node 22, the same thing can be done at
<https://dash.cloudflare.com> → Workers & Pages → Create → paste `worker.js`, then add the
two secrets under Settings → Variables, and the cron under Settings → Triggers.

### 3. Verify

Dashboard → the Worker → **Trigger scheduled event**, or wait for the next `:55`. Then:

```sh
gh run list --workflow=poll.yml --event=workflow_dispatch --limit 5
```

A dispatch outside the polling window is expected to succeed in ~20 seconds having done
nothing — that is the `no polling window opens before this job ends` path, not a fault.

## Watching for the trigger dying

`worker.js` posts to Discord if GitHub rejects a dispatch, which covers the likely
failures (an expired token, a revoked permission). It cannot report the Worker never
running at all — for that, the signal is the bot's own daily closing report going quiet,
or its coverage figure dropping.

**The token expiring is the predictable one.** If you set an expiry, put it in a calendar.

## Two things that will bite on a fresh account

**Cloudflare refuses to register *any* trigger until the account has a workers.dev
subdomain** — cron triggers included, even though this Worker never serves HTTP. The error
is `code: 10063`, and its own text is misleading: it says opening the Workers page creates
the subdomain automatically, but the dashboard actually makes you pick a name and save it
at `dash.cloudflare.com/<account>/workers/subdomain`. Wrangler v4 has no `subdomain`
command, so this cannot be done from the CLI.

**A fine-grained PAT missing Actions:write fails as 403, not 401.** The token
authenticates fine and is rejected only at the permission check:

```
{"message":"Resource not accessible by personal access token"}
x-accepted-github-permissions: actions=write
```

That header names exactly what is missing, and 403-vs-401 is the tell that the token
itself is valid. Note that GitHub's *edit* form for an existing fine-grained token fails
silently if you select "Only select repositories" without then picking a repository in the
dropdown below it — creating a fresh token is usually faster than fighting it.
