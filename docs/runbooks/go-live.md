# Runbook: go-live (production cutover)

Bring up production for the first time. Do the steps in order; each one assumes
the one before it is done. Anything the repo cannot prove is marked
**Owner to confirm**.

Pairs with [`rollback.md`](rollback.md) and [`backup-restore.md`](backup-restore.md).
The data cutover itself (freeze, export, load) is ADR 0003 and the migration
package, not this page.

## 1. Create the production environments

| What | Where | State today |
|---|---|---|
| Railway production service | Railway console | Not in the repo. There is no `railway.json`, so start command and healthcheck live in the console |
| Supabase production project | Supabase dashboard | Not in the repo (ADR 0005) |
| GitHub `production` environment | Repo settings → Environments | Exists, deployment branches limited to `main` (GitHub API, 2026-10-12) |

1. Create the Railway service from this repo. Start command, the same as the
   `development` service runs (read from its settings, 2026-10-14, #452):
   `uvicorn src.app.main:app --host 0.0.0.0 --port 8080`. Railpack installs with
   `uv sync --locked --no-dev`, so nothing in the dev group reaches the image.
2. Point the Railway deploy healthcheck at **`/ready`**, not `/health`.
   `/ready` runs `SELECT 1` with a 2-second timeout and answers `503` when the
   database does not, so a release that cannot reach its database gets no
   traffic; `/health` checks nothing (decision 243,
   `src/app/api/routes/health.py`). Railway config as code is not in the repo
   yet, so this is a console step.
3. In the Supabase production project, configure Auth SMTP through Emailit in
   the console; the service does not send the sign-in code itself
   (`loops_api_key` comment, `src/app/core/config.py`).
   Then check the auth limits (Authentication → Sign In / Providers → Email, and
   Authentication → Rate Limits). They are the only guard on code guessing and
   email flooding at launch, since #475 (our own lock and cap) is paused (owner,
   2026-11-17):
   - **Email code expiry: 600 seconds (10 minutes)**, not the 1-hour default
     (ADR 0009 point 5). Set on production; check it again before opening.
   - **Minimum gap between code emails to one address: 60 seconds.**
   - **Project-wide auth emails per hour: enough for the launch-morning peak**
     (a few hundred an hour as migrated users sign in). A low cap blocks real
     people from getting their code. Raise it before Monday if it is lower.
   - **Token verifications per IP:** leave the Supabase default unless the
     Auth logs show guessing.
4. Create the private intake bucket named by `SUPABASE_INTAKE_BUCKET`.
   **Owner to confirm:** bucket name and that it is private.

## 2. Set the Railway production variables

Set `EDUFURTHER_ENVIRONMENT=production`. The web app then **refuses to start**
and names every gap at once until all of these are set (decision 238,
`production_gaps` in `src/app/core/config.py`, called from `create_app` in
`src/app/main.py`):

| Required | Variables |
|---|---|
| Database, auth | `DATABASE_URL`, `SUPABASE_URL`, and `SUPABASE_JWKS_URL` **or** `SUPABASE_JWT_SECRET` |
| Email | `LOOPS_API_KEY` and `EMAILIT_API_KEY` (plus `EMAIL_TEMPLATES` and `EMAIL_BCC`, see step 8; decision 375) |
| Video | `DAILY_API_KEY`, `DAILY_WEBHOOK_SECRET` (step 6) |
| Scheduler | `QSTASH_TOKEN`, `QSTASH_CURRENT_SIGNING_KEY` |
| URLs | `PUBLIC_BASE_URL` (this API's origin), `APP_BASE_URL` (the front end) |
| Platform calendar | `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_CALENDAR_REFRESH_TOKEN` |
| Mentor calendar | `GOOGLE_CALENDAR_CLIENT_ID`, `GOOGLE_CALENDAR_CLIENT_SECRET`, `CALENDAR_TOKEN_KEY` |
| Storage | `SUPABASE_INTAKE_BUCKET` |
| Errors | `SENTRY_DSN` (ADR 0030) |
| Origin lock | `EDGE_PROXY_SECRET` (step 7) |
| Also checked | `CORS_ORIGINS` non-empty; `EDUFURTHER_DEBUG` off |

`DAILY_WEBHOOK_SECRET` is in the list, so the app will not start in production
until it is set. Set it first and register the webhook straight after (step 6):
Daily tests the endpoint as it registers, so the app must already be up.

`DATABASE_URL`: statement and lock timeouts are applied as a plain `SET`, which
works on a direct connection or a session-mode pooler, **not** the transaction
pooler (ADR 0005, open question "Pooling mode"). **Use the session pooler,
port 5432.** On the transaction pooler (port 6543) every query fails with
`prepared statement "__asyncpg_stmt_1__" already exists` and each deploy fails
its `/ready` check; the app does not refuse that port (seen 2026-11-07).

`GOOGLE_CALENDAR_ID` is not in the list because it defaults to `primary`, and
that default does not work: the refresh token's `calendar.app.created` scope
reaches only calendars this client created. Set the id of a calendar the
platform client created, on Railway and as the GitHub `production` variable.
The refresh token works only with the client that issued it, so a new
`GOOGLE_OAUTH_CLIENT_ID` needs a new token.

## 3. Set the GitHub `production` environment

| Workflow | Reads |
|---|---|
| `migrate.yml` | secret `DATABASE_URL` |
| `reconcile-qstash-schedules.yml` | secret `QSTASH_TOKEN`; vars `PUBLIC_BASE_URL`, `QSTASH_URL`, `QSTASH_SCHEDULE_OVERRIDES` |
| `settle-sessions.yml` | secrets `DATABASE_URL`, `LOOPS_API_KEY`, `EMAILIT_API_KEY`, `DAILY_API_KEY`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_CALENDAR_REFRESH_TOKEN`; vars `EMAIL_TEMPLATES`, `EMAIL_BCC`, `APP_BASE_URL`, `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_CALENDAR_ID` |
| `credit-reminders`, `expire-credits`, `monthly-credits`, `sync-institutions` | secret `DATABASE_URL` |

Every recovery workflow takes an `environment` input (`staging` or
`production`), and a production job raises `ConfigurationError` rather than run
on a null notifier, calendar or rooms adapter (`_live_in_production` in
`src/app/infra/jobs/runner.py`). Without the providers above, a production
`settle-sessions` dispatch refuses to start; that is the safe failure.

GitHub runners and the Supabase DSN: **Owner to confirm** that the production
`DATABASE_URL` secret is reachable from a GitHub-hosted runner (the repo does
not record which DSN form works there).

## 4. Migrate

1. From `main`, dispatch **Migrate** (`.github/workflows/migrate.yml`) with
   `target=production`. The workflow refuses production from any other ref, and
   the environment's branch policy allows only `main`.
2. Read the run log: it prints `alembic current` before and after. The "after"
   revision must be the head on `main`.
3. Never migrate on app startup (ADR 0017 Decision 4, ADR 0028 Decision 2). Migrate **before**
   deploying code that needs the new schema (`project-conventions`, migration
   ordering).

A migration that waits on a lock fails after 10 seconds (`migrations/env.py`,
decision 238). Re-dispatch it; do not raise the timeout.

### 4a. Clear the dress run before the real load (decision 349)

Production holds rehearsal data until the final export is loaded. Before the
loaders run, clear it with `scripts/reset_app_data.py`, through the production
Railway token (`project-conventions`, Railway access):

1. Dry run: `railway run --service edufurtherbe-prod -- uv run python
   scripts/reset_app_data.py --confirm-database <project ref>`. It prints the
   target, every kept table and every table it would clear, with row counts.
2. Read it. Exit 1 means it refused and says why (a sign-up on the new app,
   or activity at or after 2026-11-19 00:00 UTC; `--real-data-from` may only
   move that earlier); nothing was written. Nothing overrides either check.
3. Apply: the same command with `--apply`. One transaction; it commits only
   if every cleared table is empty and every kept table hashes as before. Then
   it removes the dress run's private files (intake and message uploads) from
   the intake bucket; exit 2 lists any it could not remove, by key.
4. Run the loaders in the cutover page's order, then `provision_auth.py`: each
   reloaded account relinks to its existing Supabase sign-in by address.

Kept: Alembic's version, countries, languages, degree levels, service
offerings, legal documents, and the institution and scholarship catalogues
(their user-typed rows are cleared). Supabase sign-ins and stored images are
never touched. Admin grants and admins' reworded email lines are cleared with
their accounts: grants return with the legacy load or `provision_auth.py
--grant-admin`, and reworded lines are entered again.

## 5. Enable the schedules

Production schedules ship **disabled** (ADR 0028 Decision 6;
`config/runtime-schedules.json`, every job `"production": false`). Merging code
never changes QStash.

1. Set the GitHub `production` variable `QSTASH_SCHEDULE_OVERRIDES` to a JSON
   object keyed by job name. Only `enabled` (boolean) and `cron` (string) are
   accepted; anything else fails the run (`_validated_overrides`,
   `src/app/infra/jobs/manifest.py`; ADR 0028 Decision 5). To enable all eleven:

   ```json
   {"settle-sessions":{"enabled":true},"credit-reminders":{"enabled":true},"monthly-credits":{"enabled":true},"expire-credits":{"enabled":true},"sync-institutions":{"enabled":true},"refresh-next-available":{"enabled":true},"sweep-intake-files":{"enabled":true},"purge-deleted-users":{"enabled":true},"sync-posthog-dashboards":{"enabled":true},"reconcile-emailit-members":{"enabled":true},"sync-emailit-members":{"enabled":true}}
   ```

   **Owner to confirm:** that all eleven go live at cutover. **Production is already live, so the two Emailit member jobs (decision 377) need adding to production's `QSTASH_SCHEDULE_OVERRIDES` now**, then steps 2-3 below: `sync-emailit-members` (hourly) sends what is queued and `reconcile-emailit-members` (nightly) catches any change no writer queued. Both do nothing while `EMAILIT_MEMBER_SYNC_ENABLED` is off, so they are safe on before the sync is, and should be on before it is. Enable `sync-posthog-dashboards` (decision 344) only once `ANALYTICS_API_HOST`, `ANALYTICS_PROJECT_ID` and `ANALYTICS_API_KEY` are set on production: without them a production run fails, by design.
2. Dispatch **Reconcile QStash runtime schedules** with
   `environment=production`, `apply=false`. Read the printed diff: schedule ids
   are `edufurther-production-<job>` and destinations start with
   `PUBLIC_BASE_URL`.
3. Dispatch again with `apply=true`.

## 6. Register the Daily webhook (#405)

Production and staging are **separate Daily domains**, each with its own
`DAILY_API_KEY`, webhook and secret.

1. Make the secret ourselves: `openssl rand -base64 32` (base64, at least 16
   bytes; validator in `src/app/core/config.py`). Set it on Railway as
   `DAILY_WEBHOOK_SECRET` and wait for the deploy.
2. Register the webhook with that environment's `DAILY_API_KEY`, passing **our**
   secret as `hmac`: `POST https://api.daily.co/v1/webhooks` with
   `{"url": "{PUBLIC_BASE_URL}/api/v1/callbacks/daily", "eventTypes":
   ["participant.joined", "participant.left"], "hmac": "<the secret>"}`.
   As it registers, Daily sends a signed test delivery and needs a `200`: without
   our `hmac` it signs with a secret we do not hold, we answer `401`, and no
   webhook is created (seen on staging, 2026-12-23).
3. Check `GET https://api.daily.co/v1/webhooks` lists it `ACTIVE` with
   `failedCount` 0.
4. Verify live presence: two accounts join one EduFurther video session. Within
   about 15 seconds each sees the other as "Here now" on `/sessions/{id}`, a
   `session_room_stays` row appears, and its `left_at` fills in when one leaves.
   Production's webhook has been live since 2026-11-07, staging's since
   2026-12-23.

## 7. Lock the origin to the front end (#426)

The backend half is built (decision 304); this step switches it on. **Order
matters**: the backend refuses `/api/` without the secret the moment it is set,
so the front end must already be sending it.

1. Generate a secret: `openssl rand -hex 32` (at least 32 characters).
2. On Vercel, set the same secret for the front end and deploy. The front end
   sends it as `X-EduFurther-Proxy-Secret` on **every** call to the backend: the
   `/api/v1/*` rewrite in `src/proxy.ts`, and every server-side fetch (`GET /me`,
   the invite link preview), which go straight to `BACKEND_URL`. **No browser
   call may go straight to the Railway origin** (an upload included): a browser
   cannot hold the secret, so a direct call is refused. Search the front end for
   every use of `BACKEND_URL` and the API origin before this step.
3. Set `EDGE_PROXY_SECRET` on Railway. Check: `curl {PUBLIC_BASE_URL}/api/v1/catalog/countries`
   answers `403`; the app through the front end still works; `/health` is `200`.
4. In Vercel Firewall, add one rate-limit rule on `/api/v1/*`, keyed by IP
   (available on Hobby and Pro). Start it with the **Log** action, then switch
   to the default `429` once the numbers look right.

   **As set on 19 Nov 2026** (frontend, verified through the Vercel API):
   - The old rule stays on all hosts, `/api/v1/` and `/api/monitoring`, **log
     only** at 600 per 60 s, so the end-to-end agent on staging is not
     throttled.
   - "Production API per-IP limit (429)": host `app.edufurther.org` only, the
     same paths, 300 per 60 s per IP, then `429`. It takes effect when `app`'s
     DNS moves. **After the DNS move**, confirm it answers `429` past 300
     requests a minute on `app.edufurther.org` and that staging is unaffected.
   - Bot Protection and AI bots stay on **Log** through cutover; AI crawlers
     stay allowed, for discovery in AI search (owner, 19 Nov). About three days
     after go-live the frontend reads the bot log and decides on Challenge,
     which must not challenge WhatsApp link previews or the end-to-end agent.
   - Vercel Pro with Skew Protection (12 h) and a **$10 team spend limit**
     (owner, 19 Nov), on usage beyond Pro's included $20: alerts at 50/75/100%,
     pause off for launch week and on from about 30 Nov (Settings → Billing →
     Spend Management; the API cannot read it).
5. Rotation: new value in `EDGE_PROXY_NEXT_SECRET` on Railway, switch Vercel to
   it, then move it to `EDGE_PROXY_SECRET` and clear the next one.

## 8. Loops

1. Set `EMAIL_TEMPLATES` (Railway and the GitHub `production` variable) to the
   production map. The variable reference and the current ids are in
   `docs/loops-template-variables.md`; the owner's live registry is linked from
   `docs/handoff-email-templates.md`.
2. Session Reminder copy says "5 minutes"; the backend cutoff is 10 (#400).
   Change it when the legacy app stops sending. **Owner to confirm:** whether
   production maps `session_reminder` to the legacy template
   (`clyao8wx60024h2stw3o2ejh8`) or a new one, which decides if #400 still applies.

## 9. Smoke checks after deploy

| Check | Expect |
|---|---|
| `GET /health` | `200 {"status":"ok"}` |
| `GET /ready` | `200 {"status":"ready","checks":{"database":"ok"}}` |
| `GET /api/v1/me` with a real signed-in token | `200` |
| `GET /api/v1/me` straight to Railway, no proxy secret | `403` (step 7) |
| Any response | carries `X-Request-ID` (`src/app/api/request_id.py`, decision 241) |
| Railway logs | JSON lines with `request_id` (ADR 0030) |
| Sentry (optional) | a test event arrives. **Owner to confirm:** how to raise one; the repo has no test route |

## 10. Cutover record, Sunday 22 Nov 2026

Owner gave **go** on 22 Nov 2026. Times are UTC.

| Time | Step | Result |
|---|---|---|
| 21:16 | Final export of bookings and session trackers | 1,235 bookings, 1,059 trackers (same counts as the 15:24 export) |
| ~22:10 | `load_sessions.py --as-of 2026-11-22T21:16:04+00:00` | Reconciled: sessions 1,235, types 31, booking configs 31, participants 2,394, events 2,255, 0 missing, 0 quarantined. Exit 2 = the usual human-review lists. Decision 365's two trusted sessions load `completed` |
| ~22:20 | Owner moved `app` DNS (Namecheap) to Vercel, switched the Supabase Site URL | CNAME to Vercel at 1.1.1.1 and 8.8.8.8 by 22:25 |
| 22:26 | Step 5: reconcile run 45077672105, `apply=true` | 9 changes applied, all nine jobs enabled |
| 22:30 | PostHog history: `backfill_analytics.py --until 2026-11-22T22:25:00+00:00 --send` | 4,834 events. The cutoff was safe because `outbox_events` was still empty |
| 22:35 | `sync_person_properties.py --send` | 924 of 1,292 accounts. The other 368 have no PostHog events yet, and the daily job covers them |
| 22:50 | Frontend PostHog key fixed (below) | Live bundle carries project 726629's key |
| 23:07 | First live `$pageview` on production | Arrived |

**Lessons, so the next cutover does not relearn them:**

- **A Bubble export link expires about 5 minutes after it is made.** Download it
  the moment it is shared. A 403 means it has expired: ask for a fresh link to
  the same export, so `--as-of` does not move.
- **The old DNS answer lingers for its TTL** (1,800 s for `app`). A browser that
  cached it shows Bubble's "OwnerError: no application associated with this
  domain". An incognito window, or clearing Chrome's host cache
  (`chrome://net-internals/#dns`), shows the new app.
- **Check that the frontend's PostHog key is the production project's.**
  Vercel Production's `NEXT_PUBLIC_POSTHOG_KEY` held the staging project's key
  (`phc_pxAjgy…`, project 726650). Compare the key in the live bundle with
  `api_token` from `GET /api/projects/726629/`.
- **The frontend's analytics flags must be on in the production build.**
  `NEXT_PUBLIC_ANALYTICS_ENABLED` was false, so the SDK never loaded. The
  frontend turned on analytics, the consent banner, PostHog errors, Sentry,
  admin emails and "What's new" (owner), and rebuilt production from `main`.
  These are build-time values: a redeploy of an old build does not pick up a
  change.
- **PostHog's cookieless server hash mode must be on.** Visitors who have not
  answered the banner, or who declined, are sent cookieless (posthog-js
  `on_reject` with opt-out by default). With the project setting Disabled,
  PostHog drops every one of them. Production is set to **Stateful**, the same
  as staging (build principles: the same privacy, more accurate daily uniques,
  and one setting across environments).
- PostHog's "Complete the installation" banner for `$pageview` needs no
  snippet: the app already loads `posthog-js` through `/ingest`. The banner
  clears once the first page view arrives.

**After go, 22–23 Nov (UTC):**

| Time | What | Result |
|---|---|---|
| 22:30–23:30 | Every QStash callback answered `401` | Production's `QSTASH_CURRENT_SIGNING_KEY` had one extra character on the end; the owner re-pasted it from Upstash (US-East region). `settle-sessions` answered `200` at 23:32 |
| 00:40 | `scripts/confirm_migrated_sessions.py --apply` (#727, decision 366) | The 3 upcoming migrated sessions got their own EduFurther video room, an invite to both parties and 4 reminders; the mentors' reused personal Meet links were removed |
| 00:33 | #728 in production | Leaving a Daily call sends the mentor to `/dashboard`, the mentee to the session page `?from=call`; screen sharing on |
| 02:05 | #730 in production, `CALL_GRACE_AFTER_END_MINUTES=45` | Rejoin allowed until 45 min after the scheduled end. The 3 production and 2 staging rooms made earlier were extended to end + 60 **before** the setting went on |
| 02:30 | Smoke checks | Pass (cutover page). Owner: no test booking or message on production, which is real data; both are proven on staging. 429 checked by reading the firewall rule |
| 03:10 | Legacy outgoing messages | The owner **paused** the legacy app's Live scheduler (Logs → Scheduler → Pause tasks). Pause, not cancel, so the legacy app stays a rollback |

**More lessons:**

- **Compare every copied secret with its source, not by eye.** The QStash key
  looked right in both dashboards. A length and equality check against
  `GET /v2/keys` (printing only "matches") found the extra character.
- **A loaded upcoming session gets no room, invite or reminders.** Run
  `confirm_migrated_sessions.py` (dry run first) after the final load. It drops the
  legacy venue, which was a mentor's personal room reused across sessions.
- **Change a room's lifetime before the setting that relies on it.** A room
  made before #730 closed at the end, so the grace would have handed out
  tokens for a closed room. Extend the rooms through Daily's room update, then
  set the grace.

**Confidence period: ends Tue 22 Dec 2026** (owner). Until then the legacy
app stays frozen, paid for and paused (never resume except as a real
rollback: stale items would run). After it: cancel the legacy scheduler
queue, remove `BUBBLE_API_TOKEN` and `BUBBLE_API_URL` from Railway dev and the
operator's `.env`, and delete the local `data/bubble-prod-*` exports.

**Still open:** the live presence check (step 6.3), on the staging test call
Mon 23 Nov 14:00 UTC; the announcement, Mon 23 Nov 11:59 PM New York; the
first-impressions survey, two PostHog drafts, launch ~1 Dec after the
frontend's survey PR.

## 11. Open launch items

| Issue | One line |
|---|---|
| #426 | Backend lock built (decision 304); front end header, secrets and the Vercel rule are step 7 |
| #403 | Meet guests whose account email is not their Google sign-in wait with nobody to admit them |
| #363 | Monthly credits top up to 3 minus bonus held; bonus never expires, caps at 3 |
| #9 | Branch protection on `main`. **Owner to confirm:** the repo is now public (GitHub API, 2026-10-12), which #9 named as one way to unlock it |
