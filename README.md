# CloneMe Live

A web app for everyone: each user creates their own body and voice
clone and uses it like a mirror. The clone mirrors you live on camera,
and it can say anything you type using your saved voice settings.

Home on the web (not yet purchased): clonemelive.com — see DEPLOY.md.

## What it does

- **Accounts** — local sign-up / sign-in. Passwords are salted hashes,
  sessions are hashed bearer tokens, and every clone belongs to one
  account only. Users cannot see, open, or delete each other's clones.
- **Create My Clone** — a four-step flow: name and look; a consent
  phrase the server issues for that clone; a voice sample and sound
  settings; review and save. A clone starts as a draft and can only be
  activated when its exact consent phrase is confirmed, so a person
  can only clone themselves.
- **Mirror Mode** — live split screen, You | Your Clone, using the
  device camera. The clone side is a flipped, styled mirror of your
  feed. When the pose-tracking library loads from its CDN, a skeleton
  of dots follows you on the clone side; if it does not load, the
  styled mirror still works. Sessions can be recorded, played back,
  and downloaded. Recordings never leave the device.
- **Talk Mode** — type a line and the clone stage speaks it with the
  device voice at the clone's saved pitch and speed. Lines are saved
  to the clone's history, can be replayed, deleted, and exported as a
  text file.
- **My Clones** — list your clones, see which are active, and delete a
  clone together with its saved voice sample files.

## Honest scope

- In this version the clone's voice is the **device voice** shaped by
  the per-clone pitch and speed settings. The saved voice sample is
  stored so the next step can use it: **server-side voice cloning from
  the sample is a planned next step and is not in this version.** No
  page in the app claims otherwise.
- **Storage is minimal by design.** Mirror and Talk recordings are
  made in the browser and stay on the user's device — the server has
  no video upload endpoint at all. The only server-stored files are
  voice samples, capped at 5 MB of audio per clone, plus small profile
  and talk-line rows in a SQLite database. Going live does not mean
  paying for bulk video storage; see the cost model in DEPLOY.md.
- Pose tracking loads from a public CDN at runtime. Offline, Mirror
  Mode falls back to the styled mirror feed.
- This is a local-first build: one server process, one SQLite file,
  one uploads folder. It is ready to run and to demo, and DEPLOY.md
  describes the path to a public host.

## Run it

```bash
cd clonemelive
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 in a browser (phone or computer on the
same network: use the machine's local address instead of localhost).
Camera and microphone features need a secure context: localhost is
fine, and a public deployment must use https.

Data lives in `./data` by default (database + uploads). Set
`CLONEMELIVE_DATA_DIR` to point it somewhere else.

## Test it

```bash
.venv/bin/python -m pytest -q
```

The suite covers accounts, sign-in failures, clone create / patch /
delete, consent activation (wrong phrase rejected, exact phrase
activates), per-user isolation, voice sample upload rules, talk line
create / list / export / delete, and a frontend smoke check that the
pages and scripts load.

## Layout

```
app/        FastAPI server: main.py (routes), auth.py, db.py, phrases.py
static/     Frontend served by the backend: index.html, app.js, style.css (no build step)
tests/      Backend API and frontend smoke tests
DEPLOY.md   How clonemelive.com would be pointed at this app, and what going live costs
```

Built by Teneti.
