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
  was confirmed. The phrase exists so a clone can only be made of the
  person who owns the account.
- One voice sample per clone (5 MB maximum): the short recording you
  make in the browser of yourself reading that clone's consent
  phrase. It is kept so the next version can build your voice from it.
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
separate backup copy.

## Who can see it

Only you, signed in. Every request for a clone, sample or talk line
is checked against your account; another account is refused. Nothing
is sold or shared, and a voice sample is used only for its owner's
own clone.

## Consent and age

A clone can only be of yourself: it activates only when the voice
sample recorded in the browser is you reading that clone's exact
consent phrase. Accounts are for adults: you must confirm you are
18 or older to register, and registration is refused without that
confirmation.

## Sessions

Sign-in tokens expire after 7 days by default. The token is kept
only in the page's memory while you use the app — it is not written
to browser storage — so a page reload means signing in again.
