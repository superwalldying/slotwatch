// Fires slotwatch's poll workflow on a schedule GitHub can actually be relied on to keep.
//
// Why this exists: GitHub's scheduled-event dispatcher stopped delivering. Measured on
// this repo, deliveries fell from 6-11 per weekday (first job landing ~02:00-04:00 ET,
// early enough to sleep into the 10:00 window) to 1-2 per weekday landing at 12:27 and
// 13:24 ET - straight into the middle of the window. Coverage went 99% -> 63% -> 49%.
// Nothing in this repo changed; poll.yml has been untouched since 2026-07-29.
//
// A workflow_dispatch, by contrast, creates the run in the same second the API call is
// made - measured, not assumed: run 33278912176 had created_at == the POST's timestamp.
//
// This does NOT replace the cron in poll.yml. That stays as a backstop, and
// `concurrency: poll` de-duplicates anything GitHub does manage to deliver, so this
// trigger is strictly additive - it can never leave the bot worse off than the cron alone.

const WORKFLOW = "320922609"; // .github/workflows/poll.yml
const REPO = "superwalldying/slotwatch";

export default {
  async scheduled(event, env, ctx) {
    let res;
    try {
      res = await fetch(
        `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${env.GH_TOKEN}`,
            Accept: "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            // GitHub rejects API requests that don't identify themselves.
            "User-Agent": "slotwatch-trigger",
          },
          // No `inputs`: poll.yml's dry_run and ignore_window both default to false, so
          // a bare dispatch behaves exactly like a cron-delivered run.
          body: JSON.stringify({ ref: "main" }),
        },
      );
    } catch (err) {
      await alert(env, `dispatch threw: ${err}`);
      return;
    }

    // The whole point of this project is that silence must never be mistaken for "nothing
    // has opened up yet". A trigger that quietly stops firing recreates exactly that
    // failure, so a rejected dispatch has to make noise. The most likely cause by far is
    // the PAT expiring (401), followed by its Actions:write permission being dropped (403).
    if (res.status !== 204) {
      await alert(env, `dispatch rejected: HTTP ${res.status} ${await res.text()}`);
    }
  },
};

// Best-effort, and deliberately not awaited into the failure path above: if Discord is
// also down there is nothing further this Worker can do about it.
async function alert(env, message) {
  if (!env.DISCORD_WEBHOOK_URL) return;
  try {
    await fetch(env.DISCORD_WEBHOOK_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: `⚠️ slotwatch trigger failed — ${message}` }),
    });
  } catch {
    // Nothing left to escalate to.
  }
}
