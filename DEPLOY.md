# Deploying TwinVisit at twinvisit.com

Status: **the domain twinvisit.com has not been purchased.** It was
checked as available at a standard .com price (about $11–12 for one
year at an at-cost registrar such as Cloudflare or Porkbun, same price
at renewal). Nothing in this document claims the domain is owned or
live. Buying it is a separate, owner-only step; this file describes
everything that happens after that purchase, and none of it has been
done yet.

## What going live costs — the storage answer first

Going live does **not** mean paying for data storage for user videos,
because the app is storage-minimal by design:

- **Recordings stay on the user's device.** Mirror sessions and
  consent recordings are captured in the browser. One watermarked
  video per clone (up to 40 MB) is uploaded when a clone is created;
  Mirror sessions are not uploaded.
- **The server only stores small things:** clone profiles and talk
  lines (rows in a database) and one voice sample per clone, capped
  at 5 MB of audio, plus that video and its face frames. A thousand
  users with one clone each can need about 45 GB.
- **Free-tier path (the launch plan, $0/month):**
  - Static frontend on **Cloudflare Pages** (free tier).
  - The API as a **Cloudflare Worker** (free tier), or the FastAPI
    server on any free-tier host while traffic is small.
  - Voice samples and profile data in **Cloudflare R2 free tier:
    10 GB of storage, with free egress** (no per-download bandwidth
    charge). At the 5 MB sample cap, 10 GB covers roughly 2,000 saved
    voice samples before any storage bill exists.
- **If the free tier is ever outgrown:** R2 storage beyond the free
  tier is **$0.015 per GB-month** — 100 GB of voice samples would be
  about $1.35/month above the free allowance. There is no scenario in
  this design where storage becomes a large bill, because video is
  never stored server-side.
- **No paid service is required, added, or used by this codebase.**
  No bulk video server storage exists in the design, on purpose.

## Steps after the domain is purchased

1. **Registrar settings.** Keep the domain at the registrar it was
   bought from. If it was bought elsewhere, point its nameservers to
   Cloudflare (free plan) so DNS, Pages, Workers, and R2 sit in one
   place.
2. **DNS.** In Cloudflare DNS, create the records the host gives you:
   - `twinvisit.com` (apex) → the Pages project (Cloudflare creates
     this link itself when you add the custom domain).
   - `www.twinvisit.com` → the same Pages project, so both spellings
     open the site.
   - The API hostname (for example `api.twinvisit.com`) → the Worker
     or server host, once the API is split from the static frontend.
   Until the split is needed, the simplest live shape is the FastAPI
   server on one small host serving both the frontend and the API,
   with DNS `A`/`AAAA` records pointing the apex and `www` at it.
3. **HTTPS (required, not optional).** Enable "Always Use HTTPS" in
   Cloudflare. The browser APIs the app is built on — `getUserMedia`
   for camera and microphone, and `MediaRecorder` for recordings —
   **only run in a secure context: https, or localhost for local
   testing.** On plain http they are simply unavailable, so Mirror
   Mode, consent recording and voice samples cannot work at all
   until https is on. Cloudflare issues the certificate at no cost.
   Recording formats follow the visitor's browser: the app asks the
   browser which recording format it supports, so iPhones record
   mp4 and most desktop browsers record webm.
4. **Environment.** On the server host set:
   - `TWINVISIT_DATA_DIR` to a persistent folder (database + uploads
     live there; back this folder up — it is the whole dataset).
   - The SMTP variables for account-code email (see "Email delivery
     for account codes" below): `SMTP_HOST`, `SMTP_PORT`,
     `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`. These are the one
     setting a live launch cannot skip — without them the server
     runs in log mode and nobody can finish signing up. There are
     no other third-party keys.
   - Run the server with **one worker** (`uvicorn app.main:app
     --workers 1 --no-proxy-headers`): the SQLite database runs in
     WAL mode with a 5-second busy timeout, and the rate-limit
     counters live in the server process, so they are only correct
     in a one-worker deployment. The server logs this requirement
     loudly at startup and refuses to start if `WEB_CONCURRENCY` or
     `UVICORN_WORKERS` is set above 1 — do not work around that
     refusal by multi-worker scaling; the rate limits would silently
     multiply per worker. Keep proxy headers off
     unless the only thing in front of the server is a proxy you
     control (then set `--forwarded-allow-ips` to it): rate limits
     are keyed by the real peer address, and trusting forwarding
     headers from anyone lets callers forge that address. Global
     rate caps on sign-up, sign-in and uploads backstop the
     per-address ones either way. Authenticated API responses are
     served with `Cache-Control: no-store`, request bodies are
     capped (small for JSON calls, about 6 MB on the sample route),
     and the interactive API schema pages are disabled. Optional tuning variables are documented in the
     code: `TWINVISIT_SESSION_TTL_DAYS` (default 90),
     `TWINVISIT_MAX_CLONES_PER_USER` (default 5),
     `TWINVISIT_MAX_SAMPLE_BYTES_PER_USER` (default 25 MB), and
     `TWINVISIT_RL_<SCOPE>_MAX` for rate limits.

## Clone brain (optional, free tier)

By default the clone answers only from saved memories. To let it
answer any question — general knowledge plus today's headlines
(fetched server-side from free BBC/CBC RSS) — set ONE free-tier
key in the environment (never in code):

- `GEMINI_API_KEY` — free key from Google AI Studio
  (aistudio.google.com, "Get API key"). Free tier is rate-limited
  per minute/day; no card required to start.
- or `GROQ_API_KEY` — free key from console.groq.com.

Optional: `TWINVISIT_LLM_PROVIDER=gemini|groq`,
`TWINVISIT_GEMINI_MODEL` (default `gemini-2.5-flash`),
`TWINVISIT_GROQ_MODEL` (default `llama-3.3-70b-versatile`).
With a key set, each Talk question and the clone's saved memories
are sent to that provider to form the answer (see PRIVACY.md).
Without a key, nothing leaves the server.
   - Security headers are set by the app itself: a Content Security
     Policy that only allows scripts from the app and the one pinned,
     integrity-checked pose-tracking library, plus `nosniff` and
     frame denial on every response. Sign-in tokens are kept in the
     local storage in the browser (persistent sign-in, 90-day sliding session):
     a page reload (common on phones under camera-recording memory
     pressure) restores the session instead of signing the user out,
     signing out clears the token, and the strict CSP
     plus text-only rendering of user text are the XSS defences
     that protect the stored token.
5. **Data migration to R2 (only when outgrowing one host).** Move the
   `uploads/` voice samples into an R2 bucket and the SQLite rows into
   the hosted database, keeping the same per-user folder layout
   (`user_<id>/clone_<id>/`). The 5 MB audio cap keeps this move small.
6. **Verify after pointing DNS.** Open https://twinvisit.com and
   https://www.twinvisit.com, create a test account (including
   typing in the emailed sign-up code — if no code arrives, email
   is not configured; see below), create and
   activate a clone with its consent phrase, run Mirror Mode with the
   camera allowed, record and download a session, and say a line in
   Talk Mode. Only call it live once all of that passes on the real
   domain.

## Plans and payments

Headline: "Start free. Continue for $5/month billed annually."

- **Free:** 10 talk minutes total (one-time), 1 Twin, 1 family
  member, 10 memories, all languages. Remaining minutes are
  shown in the app, with a warning at 2 minutes left.
- **Plus:** $7.99/month or $59.99/year ("$5/month billed
  annually"), 300 talk minutes/month, 1 Twin, family 2.
- **Legacy Family:** $14.99/month or $119.99/year ("$10/month
  billed annually"), 900 shared talk minutes/month, up to
  3 Twins, family 6.
- **Extra minutes:** $4.99 per 100, added to the balance.
- Cancel anytime (plan stays until the period ends); memories
  export from the Family Vault on every plan. The owner's own
  accounts are exempt and unlimited: set `billing_exempt = 1`
  on the user row, or list addresses in
  `TWINVISIT_OWNER_EMAILS` (server environment only).

Real payments stay off — the app honestly shows "Payments
opening soon" — until the owner connects a payment account:

1. Create the account and recurring prices (Plus $7.99/mo +
   $59.99/yr, Legacy $14.99/mo + $119.99/yr, extra minutes
   $4.99 one-time) in the provider dashboard; complete
   identity/bank setup there.
2. Put `STRIPE_SECRET_KEY`, `STRIPE_PRICE_PLUS_MONTHLY`,
   `STRIPE_PRICE_PLUS_YEARLY`, `STRIPE_PRICE_LEGACY_MONTHLY`,
   `STRIPE_PRICE_LEGACY_YEARLY` and
   `STRIPE_PRICE_EXTRA_MINUTES` in the server environment
   (secure entry only — never chat, never the repo).
3. Add a webhook endpoint pointing at
   `https://twinvisit.com/api/billing/webhook` for
   `checkout.session.completed`,
   `customer.subscription.created/updated/deleted` and
   `invoice.paid`; put its signing secret in
   `STRIPE_WEBHOOK_SECRET`.
4. Restart the server. Checkout, cancellation at period end,
   and plan flips then run from verified webhooks only.

Provider fees are typically around 2.9% + 30¢ per successful
card charge (estimate — confirm in the dashboard), so a
$59.99 yearly Plus nets roughly $58.55 before tax handling.

## Email delivery for account codes

Sign-up verification and password reset both work by emailing a
5-digit code. The mailer (`app/mailer.py`) has three modes, chosen
by environment — no paid email service and no third-party account
is involved either way:

- **SMTP mode (the production path).** When `SMTP_HOST` is set, the
  server sends codes itself over TLS using `SMTP_HOST`,
  `SMTP_PORT` (default 587), `SMTP_USER`, `SMTP_PASSWORD` and
  `SMTP_FROM`. At launch the owner plugs in any mailbox they
  control — a mailbox on the domain itself, or any existing email
  account that allows SMTP sign-in. **Real email delivery at
  launch needs this configured: until it is, nobody off the server
  can receive a code.**
- **Log mode (explicit opt-in, for test deployments).** Only when
  `TWINVISIT_MAIL_MODE=log` is set: each code is written to the
  server log on a line marked `[EMAIL-OTP LOG MODE]`, readable
  only by whoever runs the server. That is how a private test
  copy is exercised end to end before launch — launch the test
  copy with the variable set, e.g.
  `TWINVISIT_MAIL_MODE=log .venv/bin/uvicorn app.main:app --workers 1 --no-proxy-headers`.
  Log mode is not a delivery channel and must not be the live
  configuration. A log-mode test copy must never bind the live
  port (8000): on 2026-12-28 one did, and account codes silently
  went to a log instead of email until the supervisor corrected
  it. The supervisor/watchdog therefore checks the process
  actually listening on the live port and the `mail` field of
  `/health`; anything other than the real delivery mode on that
  port is restarted with the live environment. Two traps, both hit
  2026-12-28: (1) `ss -tlnp` under systemd cannot see the PID of a
  non-dumpable server started outside systemd (agent shell), so a
  PID-based "is it running" check reads a live log-mode server as dead
  and spawns API duplicates that cannot bind — the supervisor therefore
  treats "listening on :8000" as alive and finds the PID by exact
  `/proc/<pid>/cmdline` argv match; (2) a health check of only
  `ok:true` passes in log mode — every watcher/revival check must
  require `"mail":"api"` (or the configured real mode) too. Canonical
  scripts: `deploy/supervisor.sh`, `deploy/revive-now.sh`,
  `deploy/twinvisit-supervisor.{service,timer}` (live copies under
  `hidden_files/`).
- **Unconfigured (the default when neither is set).** There is no
  silent fallback: the server logs an error at startup, and any
  request that needs to send a code fails loudly until one of the
  two modes above is chosen. A forgotten SMTP setting must be
  obvious, never a quiet pile of live codes in a log.

In every mode a code is never returned by the API or shown in the
app; it only ever travels by email (or into the server's own log
in log mode). `TWINVISIT_MAIL_MODE=smtp|log|capture` can force a
mode (`capture` exists only for the automated tests, which never
touch the network — and capture is honoured only when
`TWINVISIT_ALLOW_CAPTURE=1` is also set, so the mode name alone
can never switch a real deployment into parking live codes in
memory).

**Code-hash secret.** Stored code hashes are HMAC-SHA256 keyed by
a server secret. Set `TWINVISIT_OTP_SECRET` to a long random value
in production so the secret lives outside the database entirely.
When it is not set, the server generates a random secret once and
keeps it in `otp-secret.key` inside the data directory (readable
only by the server's account) — keep that file with the database
in backups, or every outstanding code (10-minute life) is
invalidated by a restore. Codes stored by an older build under a
bare hash simply stop matching on upgrade; anyone mid-sign-up
asks for a fresh code.

## Backups and restore

`scripts/backup.py` makes a backup of the whole data directory:

```bash
.venv/bin/python scripts/backup.py /path/to/backups
```

It writes a timestamped folder (`twinvisit-backup-<date>-<time>`)
holding a consistent copy of the database — made with SQLite's
backup API, so it is safe to run while the server is up — plus a
copy of the `uploads` tree (the voice samples). It prints every
file it wrote. Nothing is scheduled and nothing leaves the
machine: run it by hand or from your own scheduler, as often as
the data matters, and keep the target somewhere you control.
Back up `otp-secret.key` from the data directory alongside (see
above), or a restore invalidates every outstanding code.

To restore:

1. Stop the server.
2. Replace the data directory's `clonemelive.db` with the
   backup's copy (remove any `clonemelive.db-wal` /
   `clonemelive.db-shm` files next to it — they belong to the
   database being replaced), and replace the `uploads` tree
   with the backup's copy.
3. Put `otp-secret.key` back if it was lost.
4. Start the server and check `/health`.

## Security notes for the live deployment

- **Registration enumeration (accepted for v1).** Registering with
  an already-registered email returns HTTP 409, so the sign-up form
  can reveal whether an email has an account. Accepted for this
  version; the login path is generic ("email or password is wrong")
  and timing-equalised, so sign-in reveals nothing. The
  forgot-password path does NOT share this leak: it answers "if
  that email has an account, a code is on its way" identically for
  every email, and its rate limits are applied before any account
  lookup.
- **Login CPU bound.** Each login attempt costs one PBKDF2
  verification at 600,000 rounds (~0.25 s CPU), paid for unknown
  emails too. Login is limited per source address (20 / 15 min),
  by a failure counter per (account, source) pair (10 failed
  attempts / 15 min, fed only by failures, so an attacker cannot
  lock the account's owner out), and by a generous global
  backstop of 3,000 attempts per 15 minutes across all sources —
  a last-resort CPU bound, not a normal-path limit. See
  "Security notes" in README.md.
- **Deleted data on disk.** SQLite runs with `secure_delete` on and
  deletions are followed by a WAL checkpoint (truncate), so deleted
  accounts/clones are zeroed in the database file and do not linger
  in its write-ahead log, as far as SQLite allows. This covers the
  app's own files only — host-level backups/snapshots of the data
  folder are the operator's retention responsibility.
- **Consent gate carried forward.** Stored voice samples are attested
  by their owners, not voice-verified by the server. Server-side
  voice verification must be built and passing before any future
  voice-cloning step uses stored samples (see PRIVACY.md).

## What is not done

- The domain is not bought, DNS is not set, and nothing is hosted
  publicly yet. This document is the plan, not a claim of a live site.
- Server-side voice cloning from the saved sample is a future step;
  the live site would launch with the honest v1 scope in README.md.



## Voice + clone video (free-only stack)

The guided 30-second recording stores face+voice per clone
(owner-only, watermark burned in); the call screen loops that
video, mouth pulse synced to speech. Replies speak
sentence-by-sentence so the first sentence starts while the rest
generate. Routes, in priority order, all env-configured:

1. Instant cloned voice (paid, optional, owner's decision):
   Cartesia CARTESIA_API_KEY + TWINVISIT_CARTESIA_VOICE_ID
   (cloning from $5/mo Pro, ~133 spoken min) or ElevenLabs
   ELEVENLABS_API_KEY + TWINVISIT_ELEVENLABS_VOICE_ID (cloning
   from $6/mo Starter, ~30 min). Neither free tier includes
   voice cloning (checked Dec 2026).
2. Local cloned voice, free and private: TWINVISIT_F5_TTS=1
   (F5-TTS from the stored sample; minutes per reply on CPU, so
   it arrives as a voice note after the instant voice).
3. Free natural voice (not the owner's clone):
   TWINVISIT_GEMINI_TTS=1 with the free Gemini key (prebuilt
   voice, ~10 requests/day free) or TWINVISIT_GROQ_TTS=1 with
   the free Groq key (Orpheus, 200 chars/request, ~100/day).
4. Device voice: instant, unlimited, always available.

Optional GPU worker (dormant, nothing rented by default):
set TWINVISIT_GPU_URL (https, or http loopback for a local GPU
box) + TWINVISIT_GPU_KEY in the hidden server environment only.
The worker must accept POST /voice {text, language, emotion}
with Bearer auth and return WAV; POST /video {audio_b64,
face_ref} returning MP4 is hooked but unused. Any failure or
timeout falls back to the CPU voice. A clone's voice sample is
sent only if TWINVISIT_GPU_SEND_SAMPLE=1 is also set; without
it only the Maya demo voice may use the GPU. Returned audio is
watermarked on this server before it can be served.

Face worker server (dormant, GPU box only): scripts/gpu_face_worker.py
implements POST /video for the hook above. On the GPU host set
TWINVISIT_FACE_WORKER_KEY, TWINVISIT_FACE_DIR (allowlisted demo
portrait only), and TWINVISIT_FACE_CMD (engine command template
with {face} {audio} {out}); it refuses to start without a key,
burns the watermark into every frame before returning MP4, and
returns nothing on any failure. Point TWINVISIT_GPU_URL/KEY at it
only after a real-phone proof; until then the still-face renderer
stays primary and no face or voice sample leaves this server.

Brain: GEMINI_API_KEY or GROQ_API_KEY (free tiers) + free news
RSS. No key anywhere = memory-only answers + device voice,
stated honestly in the app.

## Pre-deploy checks (v69)

1. Voice venv: `python scripts/check_models.py $TWINVISIT_VOICE_MODELS data/voice-cache`
2. `TWINVISIT_CONSENT_CHECK` is `record` (default), `enforce` or `off`; anything else stops startup.
3. Before `enforce`: `python scripts/consent_eval.py sheet.csv` on real recordings.
4. With the server running: `python scripts/probe_languages.py http://127.0.0.1:8000`
