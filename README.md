# TwinVisit

A web app for everyone: each user creates their own body and voice
clone and uses it like a mirror. The clone mirrors you live on camera,
and it can say anything you type using your saved voice settings.

Home on the web (not yet purchased): twinvisit.com — see DEPLOY.md.

## What it does

- **Accounts** — local sign-up / sign-in for adults (registration
  requires an 18+ confirmation). Sign-up is two steps: the form
  creates a pending registration and emails a 6-digit code, and the
  account — and its first session — only exists once that code is
  typed back in. A forgotten password is reset the same way: an
  emailed code plus a new password, and a successful reset signs
  the account out on every device. Codes are stored only as hashes,
  live 10 minutes, allow 5 tries, and are delivered only by email
  (see "Email delivery" in DEPLOY.md — a test deployment without a
  configured mailbox writes them to the server log instead).
  Passwords are salted PBKDF2-SHA256
  hashes at 600,000 iterations. Sessions are hashed bearer tokens
  that expire after 7 days; the token is kept in the tab's session
  storage in the browser, never in local storage, so a page reload
  — common on phones while the camera is recording — restores the
  session instead of signing you out, and it is cleared when the
  tab closes. The trade-off is stated plainly: while it is stored,
  what protects it is the app's XSS defence — a strict Content
  Security Policy and user text rendered only as text, never as
  markup. Every clone belongs to one account
  only; users cannot see, open, or delete each other's clones.
  Register, sign-in and sample-saving endpoints are rate limited,
  and each account is capped at 5 clones and 25 MB of stored voice
  samples.
- **Create My Clone** — a four-step flow: name and look; a consent
  phrase the server issues for that clone, recorded on camera (the
  recording stays on your device, and — like a mirror session — the
  consent camera recording is also made from a painted canvas, so
  the consent video carries the watermark burned into every frame;
  a browser that
  cannot record the painted canvas is refused rather than handed an
  unmarked consent file); the voice sample — recorded in
  the browser, reading that same consent phrase out loud, because
  there is no file-upload path — plus sound settings; review and
  save. A clone starts as a draft and activates when a sample is
  submitted in the browser together with its exact consent phrase.
  That consent step is a **recorded attestation, not a voice
  verification**: the user records themselves speaking the phrase
  and confirms the recording is them, and the server checks the
  submitted phrase text and the sample's actual audio bytes (never
  the client's claimed file type) — but the server cannot listen to
  the recording and does not verify that the voice in it is the
  user's, or that the words spoken match the phrase. The server
  enforces the 5 MB cap while the upload streams in, and stores the
  sample under a server-generated filename.
- **Mirror Mode** — live split screen, You | Your Clone, using the
  device camera. The clone side is a flipped, styled mirror of your
  feed. The pose-tracking library is bundled with the app under
  `static/vendor/` (pinned version, integrity-checked, loaded
  from this server only), and when it loads, a skeleton of dots
  follows you on the clone side; if it does not load, the styled
  mirror still works.
  Session recordings are drawn frame by frame from the clone view —
  clone feed, pose dots and the "TwinVisit" watermark are painted
  onto a canvas and the canvas is recorded — so the downloaded file
  is the watermarked clone view you saw, in the format your browser
  actually supports (mp4 on iPhones, webm on most desktop browsers).
  The watermark is burned into the picture itself, painted by one
  unconditional painter into every frame in three places — a solid mark in a bottom corner, a mark
  across the centre over the clone figure, and the name tiled
  faintly at an angle across the whole frame — so no single crop
  can strip every mark. It is always on, with no off switch: no
  setting, toggle, query parameter, storage flag or API field can
  disable or weaken it, and the recorder only ever records the
  painted canvas. If a browser cannot record a canvas, recording
  is refused with the reason shown — the app never falls back to
  recording the raw camera feed, because that file would carry no
  watermark. (Honest limit: this stops removal through the app and
  casual cropping, not a determined external video editor.)
  Recordings never leave the device.
- **Talk Mode** — type a line and the clone stage speaks it with a
  device voice adjusted to the clone's saved pitch and speed
  settings. Speech starts only from a tap, as browsers require, and
  uses the browser's asynchronously loaded voice list. Lines are
  saved to the clone's history, can be replayed, deleted, and
  exported as a text file.
- **Talk in any language** — the Talk screen has a language picker
  (25 languages, BCP-47 codes) with an Auto default: Auto detects
  the line's language on the device — by script for Devanagari,
  Telugu, Tamil, Bengali, Gurmukhi, Gujarati, Kannada, Malayalam,
  Arabic, Han, Kana, Hangul and Cyrillic text, and by common words
  for Spanish, French, German, Italian and Portuguese — with no
  external service involved. Speech is spoken with the utterance
  language set to the chosen language and a matching device voice
  preferred where the device has one (which voices exist depends
  on the device). Each saved line stores its language (validated
  server-side against the allowlist in `app/languages.py`), shows
  it in the history, includes it in the export, and replays in its
  own language. Honestly stated, as on the Talk screen itself: this
  is the device's voice for that language at the clone's settings —
  speaking in the person's own cloned voice, in any language,
  arrives with the voice-cloning step.
- **My Clones** — list your clones, see which are active, delete a
  clone together with its saved voice sample files, or delete your
  whole account: every row and every file is removed.
- **Privacy** — the in-app Privacy view and PRIVACY.md state what is
  stored, why, how long (until you delete it), and how to delete it.
- **My Circle (connections)** — you invite one person at a time by
  their exact account email (there is no search or browse surface);
  they accept or decline; either side can remove the connection at
  any time. Only an *accepted* connection can ever interact with
  your clone — every circle-gated feature checks the same
  server-side `are_connected` helper.
- **Memory (per clone)** — save what makes the clone talk like you:
  stories, Q&A pairs, phrases and inside jokes, milestones, voice
  notes (which only *point at* an existing voice sample — there is
  no new upload path) and photo notes (a caption). Memories are
  private to you. A per-clone switch, **off by default**, lets your
  accepted connections read that clone's Q&A and story entries —
  nothing else, and nobody outside your circle.
- **Ask my clone** — ask a question and a matching saved Q&A entry
  is the answer, spoken in the language saved with that entry.
  Matching is simple keyword overlap, done in-house; when nothing
  matches, the clone says "I haven't saved an answer for that yet."
- **Time Capsule** — schedule a message or call reminder from a
  clone to one accepted connection, or to your whole circle, for a
  future moment (stored in UTC; your timezone offset is accepted
  with it). It appears in the recipient's in-app "For you" inbox
  when its time arrives — never before — and fetching marks it
  delivered for that recipient. Editable until delivered.
- **Family Vault** — a privacy-lock panel recording your
  timestamped attestation that your samples and memories are never
  used to train anything, plus a one-click JSON export of everything
  that is yours (clones, memories, capsules, talk lines), available
  only to you.
- **Family safe-word** — one safe-word per clone, stored only as a
  PBKDF2 hash (the same treatment as a password), changeable or
  removable only with your account password. An accepted connection
  must type the word before talking with that clone; a correct word
  earns a conversation pass that expires in 15 minutes.
- **Live Talk rooms** — a call room for a clone's owner and ONE
  accepted connection. Every gate is enforced server-side: both
  signed in, an accepted connection, an active clone, both lobby
  confirmations (below), and — when the clone has a safe-word — a
  live conversation pass held by the guest, re-checked at join.
  The channel is a polling event stream (join / heartbeat /
  message endpoints, per-room sequence numbers): it carries text
  events — lines, moods, reactions, captions — and each side's
  device speaks the clone's lines with its own device speech.
  Camera pictures stay on each device; the room is not a streamed
  video call, and the app says so. The clone panel reuses the
  Mirror view (the same painted-canvas watermark path serves
  anything recordable) and carries a permanent "AI Twin" badge.
- **Lobby confirmations (dual-party confirmation)** — before the
  first room between a guest and a clone, the owner records "this
  is my clone" and the guest records "I understand I am talking
  with an AI twin", each timestamped, once per (clone, guest)
  pair, enforced by the room create and join endpoints.
- **Whisper Mode & Co-Pilot** — in a room, the owner types lines
  the clone speaks at once (Whisper), or switches Co-Pilot on and
  the clone answers the guest itself from the clone's saved Q&A
  memories, with the same honest fallback as Ask My Clone.
- **Take Over Call** — the owner can switch the room to "live me":
  their own camera panel becomes the main panel, the guest's side
  shows a clear LIVE PERSON state instead of the clone, and the
  switch is written into the room transcript. Switching back
  restores the clone.
- **Translator Mode** — in Talk and in the room's whisper box,
  "say it in another language": when the browser offers its
  built-in on-device translator, the line is translated on the
  device and spoken with the target language set; otherwise the
  line is spoken exactly as typed and a plain note says on-device
  translation is not available in this browser. No translation
  service is ever contacted.
- **Code-switching** — clone speech (Talk translator, room lines)
  is split into per-language segments in-house (server helper at
  `/api/talk/segments`, mirrored client-side): an English line
  with a Punjabi phrase in Gurmukhi script is spoken as two
  segments, each with its own language set.
- **Emotion & reaction mirroring** — the guest taps a mood (Calm /
  Happy / Tired / Sad); the clone's delivery adapts (speech rate
  and pitch presets per mood) and it answers out loud — with one
  of the owner's saved phrases when the clone has any, else a
  plain built-in line. While the guest holds their talk button,
  the clone panel shows listening behaviour (nodding); reaction
  buttons (😂 ❤️ 👏) travel the room channel and the clone panel
  animates. All animation is CSS/JS on the existing figure — no
  external assets, and no claim of reading anyone's face or voice:
  the mood is the one the guest tapped.
- **Show & Tell** — a room member can share their rear camera or a
  photo into their own side of the room view and send a caption
  ("showing: …") through the channel. The clone replies honestly
  that it can tell something is being shown but cannot make out
  the picture. It is shared viewing plus captions — there is no
  machine vision in the room.
- **Proactive check-ins** — the owner plans a standing check-in
  for a circle member (weekday + local time + timezone offset,
  message template, clone). The "due today" list is computed in
  the timezone stored with each check-in; tapping a due check-in
  opens the capsule composer prefilled. After a room ends, the
  owner gets a post-call summary (duration, lines spoken,
  reactions, who ended it) in a Summaries list. Nothing is pushed
  or emailed — the in-app lists are the delivery.
- **Low-bandwidth fallback** — Talk and the room carry a
  connection mode: Full (mirror/stage picture), Light (still
  animated figure, no camera picture), Voice only (no picture,
  speech only). A slow reported connection
  (`navigator.connection.effectiveType`, when the browser offers
  it) suggests Light. The last choice is kept per device in local
  storage under one key holding only that word — the single
  local-storage entry in the app; the sign-in token is never in
  local storage.

## Honest scope

- In this version the clone speaks with a **device voice adjusted to
  the per-clone pitch and speed settings — not the user's own cloned
  voice.** The saved voice sample is stored, unused, for a future
  step: **server-side voice cloning from the sample is a planned next
  step and is not in this version.** No page in the app claims
  otherwise; the Talk screens say it in plain words.
- **Carried-forward hard gate:** server-side voice verification —
  checking that a stored sample really is its owner's voice speaking
  the consent phrase — must be built and passing **before** any
  future voice-cloning step is allowed to use stored samples. The
  current consent step is a recorded attestation only (see Create My
  Clone above and PRIVACY.md); it is not that verification.
- **Storage is minimal by design.** Mirror and Talk recordings are
  made in the browser and stay on the user's device — the server has
  no video upload endpoint at all. The only server-stored files are
  voice samples, capped at 5 MB of audio per clone, plus small profile
  and talk-line rows in a SQLite database. Going live does not mean
  paying for bulk video storage; see the cost model in DEPLOY.md.
- **Time capsules are delivered in-app only.** Nothing is emailed,
  pushed or sent anywhere else in this round; the recipient sees a
  capsule when they open their inbox after its time arrives.
- **Live Talk is a text channel, not a video call.** The room
  carries text events between the two browsers by polling; each
  device speaks the clone's lines with device speech. Camera
  pictures (the owner's mirror view, the guest's own preview,
  show & tell) are displayed on each person's own device and are
  never uploaded or streamed to the other side — the other side
  sees captions and states, not your camera feed. No page claims
  streamed video, a cloned voice, machine vision, face- or
  emotion-reading, or a translation service: moods are tapped, not
  sensed; show & tell is captions, not vision; translation is the
  browser's on-device translator or an honest "spoken as typed".
- **Check-ins send nothing by themselves.** A check-in is a plan;
  its "delivery" is the owner's due-today list inside the app.
  Post-call summaries likewise stay in the app.
- **The vault is a privacy lock, not an encryption product.** Your
  data is stored as the rest of the app stores it — behind your
  account and its access checks — and is never used to train
  anything. The app does not add its own encryption layer, and no
  page claims it does. A safe-word is a shared family secret check:
  anyone who knows the word passes it, so it is a family check, not
  proof of identity.
- **Connection requests reveal one thing:** asking for an exact
  email that has no account answers "no account with that email",
  the same documented trade-off as sign-up's 409. There is no way
  to list, search or browse accounts.
- Pose tracking is bundled with the app (see `static/vendor/`);
  if its files fail to load, Mirror Mode falls back to the styled
  mirror feed.
- This is a local-first build: one server process, one SQLite file,
  one uploads folder. It is ready to run and to demo, and DEPLOY.md
  describes the path to a public host.

## Security notes

- **One worker only.** Most rate-limit counters live in the server
  process, so they are only correct when the server runs with
  exactly one worker. (The guards that must survive a restart —
  sign-in challenge caps, password-confirm failures, safe-word
  failures — are counted in the database instead.) The server
  states this loudly in its startup
  log and refuses to start if `WEB_CONCURRENCY` or
  `UVICORN_WORKERS` is set above 1.
- **Registration enumeration — accepted trade-off for v1.**
  Registering with an email that already has an account returns
  HTTP 409 ("an account with that email already exists"), so the
  registration form can be used to check whether an email is
  registered. That is accepted for this version, in exchange for
  understandable sign-up errors. The login path gives nothing away:
  one generic "email or password is wrong" response, and the same
  password-hash work is spent whether or not the account exists, so
  login timing does not reveal registered emails either.
- **Login CPU cost — bounded without locking owners out.** Every
  login attempt costs one PBKDF2 verification at 600,000 rounds,
  roughly 0.25 s of CPU — including attempts on unknown emails,
  which is what keeps timing equal. Uncapped, that would make the
  login route a CPU-exhaustion lever, so three limits apply: 20
  attempts per source address per 15 minutes; a failure counter of
  10 failed attempts per (account, source address) pair per
  15 minutes, fed only by failures — so guessing at an account
  from one address can never lock its owner out of signing in
  from another, and a successful sign-in costs no allowance; and
  a generous global backstop of **3,000 login attempts per
  15 minutes across all sources**, a last resort set far above
  any plausible load for one host rather than a normal-path
  limit. (Registration is bounded the same way: a global cap of
  200 accounts per hour.) The per-source limits count failures
  only — successful sign-ins are free.
- **Distributed guessing steps up, never locks out.** Pair
  counters cannot see an attacker who rotates source addresses,
  so failed attempts also feed a cross-source counter per
  account (25 failures per hour across all sources). Past it, a
  correct password no longer issues a session directly: the
  owner must type a 6-digit code emailed to the account address
  (the sign-in step-up, `POST /api/auth/login/verify`). It is a
  challenge the owner can always pass — not a lockout an
  attacker can aim at them — and completing it clears the
  counter. Reset codes carry the matching count: failed tries
  are counted per account across all codes (25 per 24 hours),
  not just per code — but the count never gates the answer,
  because a correct code completes the reset no matter how many
  failures came before it; those failures may all be an
  attacker's, and refusing the owner's code for them would be
  a lockout lever. The step-up itself is capped so it cannot
  become the attack surface: challenges are issued at most
  5 times per account per hour (with the usual 60-second resend
  cooldown) and failed code tries are capped per account across
  challenges at 25 per day, both counted in the database so
  they survive restarts — and a correct code ALWAYS completes
  the sign-in, whatever the failure count says, because the
  failures may all be an attacker's. One accepted leak in this
  design, stated plainly: the step-up response tells whoever
  presented the correct password that a code was sent. That
  person learns the account exists and its failure counter
  tripped — and nothing more; the code still travels only to
  the owner's mailbox. The owner is also emailed a separate
  notice whenever the step-up fires.
- **Password quality.** Sign-up, password reset and password
  change refuse any password on a bundled list of ~12,500 common
  passwords harvested from published breach corpora
  (`app/common_passwords.txt`). The server refuses to START if
  the list loads with fewer than 10,000 entries: a missing list
  file would otherwise make every password look uncommon, and
  the check would be off without anyone noticing.
- **Destructive actions step up.** Deleting the account,
  deleting a clone and downloading the vault export each require
  the account password in the request, on top of the session —
  a borrowed unlocked session cannot do irreversible damage
  alone. Signed-in owners can also list their sessions, revoke
  any one of them, or revoke all but the current one, and change
  their password (which invalidates every other session). Every
  password re-check in the app — those step-ups, a password
  change, setting or removing a safe-word — feeds ONE shared,
  database-counted failure throttle (10 failed tries per
  account per hour across all of them), so guesses cannot be
  spread one-per-door under separate limits; a successful
  confirmation never counts. The owner is emailed a notice when
  their password changes and when their account is deleted.
- **The share switch stops future reads, not past ones.**
  Turning "share memory with my circle" off stops every future
  read the moment it is off — shared memories, co-pilot answers
  and saved-phrase acknowledgements all check the switch on
  every request. What it cannot do is recall content a guest
  already saw while it was on: words once read on someone's
  screen are theirs to remember. The switch governs the app's
  reads, not human memory.
- **A conversation pass authorises joining, not staying.** A
  safe-word pass (15 minutes) is checked when a guest JOINS a
  room. If it expires while the guest is already inside, the
  call is not cut off: the conversation is bounded by the
  room, which either side can end at any time. The next join
  needs a fresh proof of the word.
- **Consent ledger.** Clone creation and activation append to an
  append-only `consent_events` table: the clone, the account, the
  event kind, the source address and a keyed hash of the consent
  phrase (never the phrase itself). No endpoint edits the ledger;
  an account deletion erases the owner's rows with the rest of
  their data. That erasure is deliberate, and it wins over the
  proof: once an account is deleted, the record that its consent
  was given is gone with everything else — the right to be
  forgotten outranks the app's ability to prove consent after
  the fact.
- **Deletion inside the database file.** The database runs with
  SQLite `secure_delete` on, so deleted rows are zeroed instead of
  left readable in free pages, and account/clone deletions are
  followed by a WAL checkpoint that truncates the write-ahead log —
  deleted data does not linger in the database file or its log, as
  far as SQLite allows.
- **One-time codes (sign-up verification and password reset).**
  Both flows use 6-digit codes with the same rules: only a keyed
  hash of the code is stored — HMAC-SHA256 under a server-side
  secret, tied to its request row, so a read of the database alone
  cannot be brute-forced back into a code — a code
  lives 10 minutes and allows at most 5 tries before its request
  is dead (wrong tries are counted with one atomic increment, so
  parallel guesses cannot slip past the cap), a fresh code cancels the previous one, and resends are
  cooled down for 60 seconds and rate limited per source address,
  per email and globally. Before verification, a pending sign-up
  holds the password only as its PBKDF2 hash and gives no account
  and no session. The forgot-password path never reveals whether
  an email is registered: the request always answers "if that
  email has an account, a code is on its way", byte for byte the
  same either way, and its rate limits are applied before any
  account lookup. A code never appears in an API response — it is
  only ever sent by email (or, in a test deployment where log
  mode was explicitly selected, written to the server's own log;
  see DEPLOY.md).

## Run it

```bash
cd clonemelive
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --no-proxy-headers
```

Run **one worker** — this is a hard requirement, not a preference:
rate-limit counters live in the server process, so they are only
correct in a one-worker deployment. The server logs the one-worker
requirement loudly at startup and refuses to start if a worker
count above 1 is configured. The SQLite database (WAL mode,
5-second busy timeout, secure_delete on) is written by that one
process.

Run with **`--no-proxy-headers`** (as above) unless the server sits
behind a proxy you control: rate limits are keyed by the real peer
address, and a server that trusts forwarding headers from anyone
lets callers forge that address and multiply their per-address
limits. As a backstop, sign-up, sign-in and sample uploads also
carry global rate caps that no header can multiply. If you do put a
proxy in front, keep `--forwarded-allow-ips` set to that proxy only.

Open http://localhost:8000 in a browser (phone or computer on the
same network: use the machine's local address instead of localhost).
Camera and microphone features need a secure context: the browser
APIs behind them (`getUserMedia` and `MediaRecorder`) only run on
https or on localhost, so a public deployment must use https before
Mirror Mode, consent recording, or voice samples will work at all.

Data lives in `./data` by default (database + uploads). Set
`TWINVISIT_DATA_DIR` to point it somewhere else.

## Test it

```bash
.venv/bin/python -m pytest -q
```

The suite covers accounts, sign-in failures, clone create / patch /
delete, consent activation (a clone activates only through its
recorded voice sample — there is no text-only activation path),
per-user isolation, voice sample rules, talk line
create / list / export / delete, and a frontend smoke check that the
pages and scripts load — plus a hardening suite: the 18+ age gate,
password hash strength, expired-session rejection, samples rejected
when not recorded in the browser or read with the wrong phrase,
spoofed file types rejected by byte sniffing, the streaming 5 MB
cap, rate limits, clone and sample-byte quotas, account deletion
removing rows and files, user text proven to render as plain text,
and the security headers — plus a security battery of attack tests
that must all fail: sign-in timing that cannot enumerate accounts,
token tampering and fixation, forwarding-header rotation against
the rate limits, SQL injection in every input, control characters
and export forgery, access-control probes on every clone surface,
mass assignment, method tampering, forced browsing and path
traversal, polyglot samples served as inert attachments, oversized
bodies refused before parsing, field length caps, the clone quota
held under parallel requests, cross-origin and form-post probes,
no-store caching on account data, hidden API schema pages, and
consent-phrase replay across clones — plus checks that the
one-worker startup guard fires when a multi-worker count is
configured, and that a deleted account's data is no longer present
in the raw database or write-ahead-log files after deletion — plus
the one-time-code suite: no account and no session exist before a
sign-up code is verified, wrong and expired codes and the 5-try
limit on both the sign-up and reset flows, resend cooldown with
old-code invalidation, the forgot-password answer byte-identical
for known and unknown emails, and a successful reset invalidating
every session and the old password while the new one works.

## Layout

```
app/        FastAPI server: main.py (routes), auth.py, db.py, phrases.py, ratelimit.py, otp.py (one-time codes), mailer.py (code email delivery)
static/     Frontend served by the backend: index.html, app.js, style.css (no build step)
tests/      Backend API, hardening, and frontend smoke tests
DEPLOY.md   How twinvisit.com would be pointed at this app, and what going live costs
PRIVACY.md  The privacy notice, same text as the in-app Privacy view
```

Built by Teneti.
