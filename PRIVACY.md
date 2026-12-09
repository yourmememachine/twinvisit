# Privacy notice — CloneMe Live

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
- The talk lines you type in Talk Mode, so your history can be shown,
  replayed and exported.

Never stored on the server: mirror session recordings and consent
camera recordings. Those are made in your browser and stay on your
device unless you download them yourself. The server has no video
upload endpoint at all.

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

## Who can see it

Only you, signed in. Every request for a clone, sample or talk line
is checked against your account; another account is refused. Nothing
is sold or shared, and a voice sample is used only for its owner's
own clone.

## Consent and age

Consent here is a **recorded attestation, not a voice
verification.** Making a clone works like this: you record yourself
in the browser speaking that clone's consent phrase, and you
confirm that the recording is you speaking it. The server checks
that an in-browser recording was submitted together with the exact
phrase text, and that the recording's bytes are real audio. The
server **cannot listen to the recording**: it does not verify that
the voice in it is yours, or that the words spoken match the
phrase. A clone activates on that attestation, and this notice does
not claim more for it than that.

**Carried-forward hard gate:** server-side voice verification —
checking that a stored sample really is its owner's voice speaking
the consent phrase — must be built and passing **before** any
future voice-cloning step is allowed to use stored samples. Until
that gate lands, samples are only stored, never used to build a
voice.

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
only in the page's memory while you use the app — it is not written
to browser storage — so a page reload means signing in again.
