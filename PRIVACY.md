# Privacy notice — TwinVisit

This is the same notice shown in the app (Privacy view). It describes
exactly what this build stores, in plain language.

## What is stored, and why

On the server, in your account only:

- Your email and display name — to sign you in and label your account.
- A salted PBKDF2-SHA256 hash of your password (600,000 iterations) —
  never the password itself.
- Your clone profiles: name, look, pitch and speed settings.
- The consent phrase issued for each clone, and whether and when it
  was confirmed. The phrase exists so that making a clone starts
  with its owner's recorded attestation (see "Consent and age").
- One voice sample per clone (5 MB maximum): the short recording you
  make in the browser, attesting that it is you reading that clone's
  consent phrase. It is stored — unused — for a future voice step,
  and only under the gate described under "Consent and age".
- The talk lines you type in Talk Mode, together with the language
  of each line (the one you picked, or the one Auto detected in what
  you typed — detection happens on your device, in the browser, and
  nothing is sent anywhere for it), so your history can be shown,
  replayed in its own language, and exported.
- Your connections, memories, capsules and safe-word hashes (Round
  1 — see their sections below).
- Live Talk room records (Round 2): the two participants, the
  clone, the lobby confirmations with their timestamps, the room's
  text channel (lines, moods, reactions and captions, in order),
  and — after a room ends — the owner's short summary of it. Also
  your check-in plans (a person, a weekday, a local time, a
  message). See "Live Talk rooms, check-ins and summaries".

Never stored on the server: mirror session recordings. Those are
made in your browser and stay on your device unless you download
them yourself. Your guided 30-second clone recording (face and
voice, watermark burned in) IS stored, in your account only, so
your twin can answer with your own voice and video; deleting your
clone or account deletes it and any cloned-voice replies made
from it, and it never trains public models. Live Talk adds no
upload either: camera pictures in a room are shown on each
person's own device only.

## How long it is kept

Until you delete it. Deleting a clone removes that clone, its talk
lines and its voice sample file. Deleting your account (My Clones →
Delete my account) removes everything: the account, all clones, all
talk lines, your session, and every stored file. The app keeps no
separate backup copy. Deletion is also thorough inside the database
file itself: the database runs with secure deletion on (deleted
content is zeroed rather than left in free pages) and a checkpoint
truncates the write-ahead log after a deletion, so deleted account
data does not linger in the database file or its log as far as the
database engine allows.

## The watermark

Every recording — mirror sessions and the consent camera recording
alike — carries the TwinVisit watermark
burned into the picture itself: a solid, clearly legible mark in a
bottom corner, a semi-transparent mark across the centre over the
clone figure, and the name tiled faintly at an angle across the
whole frame. The marks are painted into every frame as the
recording is made, so no single crop can strip all of them. The
watermark is **always on, with no off switch**: there is no
setting, toggle, account option or any other control in the app
that can turn it off, hide it, weaken it, or produce a recording
without it. The app records only the painted clone view; if a
browser cannot record that view, recording is refused with the
reason shown, rather than falling back to an unmarked recording of
the raw camera feed.

Stated honestly: this stops removal through the app and casual
cropping. It cannot stop a determined person editing the video in
outside software, and this notice does not claim otherwise.

## Who can see it

Only you, signed in. Every request for a clone, sample or talk line
is checked against your account; another account is refused. Nothing
is sold or shared, and a voice sample is used only for its owner's
own clone.

## Your circle, memories and capsules

**Connections.** You can invite one person at a time, by their
exact account email; there is no way to search or browse accounts.
A request shares nothing by itself. Only a person you accepted —
or who accepted you — is in a circle, and only circle members can
ever interact with a clone. Either side can remove a connection at
any time, and access stops immediately.

**Memories.** The stories, answers, phrases, milestones and notes
you save to a clone are private to your account. The single
exception is a switch you control per clone — "share memory with
my circle", off unless you turn it on — and even then your accepted
connections can only read that clone's Q&A and story entries.
Nothing else is shared, and turning the switch off ends the access
from that moment on: every read checks the switch, so no new read
goes through. Stated plainly, the switch cannot recall what a
guest already saw while it was on — words once read on someone's
screen are theirs to remember.

**Time capsules.** A capsule is a message you schedule for a
circle member (or your whole circle). It is stored on this server
and appears in that person's in-app inbox only when its delivery
time arrives — never before. In this version delivery is inside
the app only: nothing is emailed or pushed. You can edit a
capsule any time before its delivery time arrives. You can
delete one any time before it has actually been delivered —
even after its time, if nobody has received it yet; once a
delivery has happened, it cannot be called back.

## Live Talk rooms, check-ins and summaries

**Rooms.** A Live Talk room is only ever between a clone's owner
and one person in their circle. Before the first room between a
guest and a clone, both sides record a one-time lobby
confirmation — the owner confirming the clone is theirs, the
guest confirming they understand they are talking with an AI
twin — each with its timestamp. The clone's panel always carries
an "AI Twin" badge while a room runs. What the server stores for
a room is its text channel: the lines, moods, reactions and
captions the two participants send, in order, so both sides see
the same conversation — plus who opened and ended it. Camera
pictures are never part of it: each person's camera view is shown
on their own device and never uploaded, and the room is not a
streamed video call. Each device speaks the clone's lines with
its own device speech. If a clone has a family safe-word, the
guest must hold a live conversation pass (see below) to join.
Ending a room keeps a short summary for the owner — duration,
number of lines, number of reactions, who ended it — and the
room's text stays with the two accounts until the clone or an
account is deleted.

**Translation.** "Say it in another language" runs on your own
device, using the browser's built-in on-device translator when
it offers one. Your line is never sent to a translation service.
When the browser has no on-device translator, the line is spoken
exactly as typed, and the app says so instead of pretending it
translated.

**Check-ins.** A check-in is a plan you save — a person in your
circle, a weekday, a local time, a message. Nothing is sent
automatically: no push, no email. Your in-app "due today" list
is the whole delivery, and what happens next (a capsule, a room)
is your tap.

**What your browser stores.** Your browser keeps the sign-in token in session storage. Local storage keeps your connection mode, guide language, per-clone talk session, speech-recognition preference and a random Maya demo id; session storage also holds a one-time reload flag. The sign-in token is never in local storage.

## Family vault and safe-words

**Never used for training.** Your voice samples and memories are
never used to train any model or system. The vault page lets you
record a timestamped attestation of that lock, and export
everything that is yours — clones, memories, capsules and talk
lines — as one JSON file, available only to you. Stated honestly:
your data is protected by your account and the app's access
checks; the app does not add a separate encryption layer, and this
notice does not claim one.

**Safe-words.** A clone can carry one family safe-word, a shared
family secret you pass to your family outside the app. It is
stored only as a strong salted hash — the same treatment as your
password; the word itself is never stored. A new safe-word must
be at least 8 characters. A circle member must
type the word before talking with that clone, and a correct word
earns a pass that expires in about 15 minutes. The pass
authorises JOINING a room; a call already under way is bounded
by the room itself, which either side can end at any time, so a
pass expiring mid-call does not cut the call off — the next
join needs a fresh proof of the word. Failed tries are counted
per person in the app's database, and when someone trips the
limit the clone's owner is emailed a notice. Changing or
removing a safe-word requires your account password. A safe-word
is a family check, not proof of identity — anyone who knows the
word passes it, so share it the way you would a house key.

## Consent and age

Consent here is a **recorded attestation, not a voice
verification.** You record yourself reading that clone's consent phrase and confirm the recording is you. The server checks that the phrase text and real audio arrived. On-server speech recognition may check whether the words of your phrase are heard and records the result. It cannot tell who is speaking, so this is a recorded attestation, not a voice verification. Real voice verification is a hard gate we would need before treating it as proof of identity.

Your sample is used only to build your own clone's voice on our
server. It is never sold, never used to train public models, and
is deleted with your clone or account.

Accounts are for adults: you must confirm you are 18 or older to
register, and registration is refused without that confirmation.

One registration trade-off, stated plainly: registering with an
email that already has an account returns a "already exists"
response (HTTP 409), so the registration form can be used to check
whether an email is registered. That enumeration trade-off is
accepted for this version — it keeps sign-up errors understandable
— while the sign-in path gives nothing away: it returns one generic
"email or password is wrong" message and spends the same password-
checking time whether or not the account exists.

## Sessions

Sign-in tokens expire after 7 days by default. The token is kept
in your tab's session storage — never in local storage — so a page
reload (common on phones while the camera is recording) restores
your session instead of signing you out, and it is cleared when
you close the tab. The trade-off, stated plainly: while the token
is stored, what protects it is the app's defence against
cross-site scripting — a strict Content Security Policy, and all
user text shown only as plain text, never as markup the browser
would run.

## Account codes (sign-up and password reset)

Creating an account is a two-step process: after the sign-up form,
the app emails a 5-digit code, and the account only exists once
that code is typed back in. A forgotten password is reset the same
way: ask for a code, then type the code together with a new
password.

- Only a hash of each code is stored (SHA-256, tied to its request)
  — never the code itself, and a code never appears inside the app
  or in any response from the server. It only ever travels by
  email. Until a real mailbox is configured for the live site (see
  DEPLOY.md), a test deployment writes codes to the server's own
  log instead — readable only by whoever runs that server.
- Each code expires after 10 minutes and allows at most 5 tries;
  asking for a new code cancels the previous one, and unfinished
  sign-ups are discarded after 24 hours.
- While a sign-up is unfinished, the details you entered (email,
  display name, and a salted hash of the password — never the
  password itself) are held in that pending record and nowhere
  else; verifying the code turns them into your account, and
  letting the pending record expire deletes them.
- Asking for a password-reset code always gets the same answer —
  "if that email has an account, a code is on its way" — whether
  or not the email is registered, so that form cannot be used to
  check who has an account. (Sign-up's "already exists" answer is
  the one accepted exception, described under "Consent and age".)
- A successful password reset replaces the password and signs the
  account out everywhere: every existing session is invalidated.


## World answers (only if a free AI key is connected)

By default the clone answers only from memories saved in the
account, and nothing asked leaves the server. If the owner
connects a free AI key (Google Gemini or Groq) so the clone can
answer world questions and today's news, each question — together
with the clone's saved memories, so personal answers stay
grounded — is sent to that provider to form the reply, and
headlines are read from public BBC/CBC RSS feeds. No key means
none of that happens. Voice samples are never sent.

## Maya demo

The demo stores the name, language and facts you share, against your
account or a random device id, until you tap Forget me (guest entries
are removed after 90 idle days). Your question, recent turns and those
details may be sent to an AI provider to write the reply.

## Audio watermark

Speech this server synthesizes carries an inaudible-by-design keyed
mark. It can be removed by determined editing, and speech produced by
your own device's voice does not carry it.
