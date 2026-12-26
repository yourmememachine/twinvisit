"""safeword routes, moved out of main.py."""
import secrets
import time
from datetime import datetime, timedelta, timezone
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field, field_validator
from . import asr, auth, billing, brain, db, facebank, voice, languages, mailer, otp, passwords, phrases, ratelimit, segments, watermark, prefetch, consent, audio_mark
from fastapi import APIRouter


def build(core) -> APIRouter:
    router = APIRouter()

    class SafeWordSetBody(BaseModel):
        # New safe-words are at least 8 characters: the word is the
        # only check between a circle member and the clone, and a
        # short word is a guessable one. The minimum applies at SET
        # time only — a word stored under the old 4-character minimum
        # keeps working until its owner chooses a new one.
        safe_word: str = Field(min_length=8, max_length=80)
        current_password: str = Field(max_length=128)

        @field_validator("safe_word")
        @classmethod
        def _clean_word(cls, v):
            return core._require_non_blank(core._clean_text(v, strip=True))

        @field_validator("current_password")
        @classmethod
        def _clean_pw(cls, v):
            return core._clean_text(v)


    class SafeWordRemoveBody(BaseModel):
        current_password: str = Field(max_length=128)

        @field_validator("current_password")
        @classmethod
        def _clean_pw(cls, v):
            return core._clean_text(v)


    class SafeWordVerifyBody(BaseModel):
        safe_word: str = Field(max_length=80)

        @field_validator("safe_word")
        @classmethod
        def _clean_word(cls, v):
            return core._clean_text(v, strip=True)


    @core.app.put("/api/clones/{clone_id}/safe-word")
    def set_safe_word(clone_id: int, body: SafeWordSetBody, request: Request, user: dict = Depends(auth.current_user)):
        core._rate("safeword_set_user", str(user["id"]), 10, 3600)
        core._own_clone(clone_id, user)
        core._require_current_password(user, body.current_password)
        conn = db.connect()
        try:
            # BEGIN IMMEDIATE: the rotation is one serial step. The
            # steps below already share this connection and commit
            # together, but on the deferred opening the module
            # defaults to, the write lock arrived only with the
            # first write — the guarantee should be the
            # transaction's shape, not the accident of the hash
            # update happening to be its first statement (the same
            # opening the other multi-step writes use).
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE clones SET safe_word_hash = ? WHERE id = ?",
                (auth.hash_password(body.safe_word.strip()), clone_id),
            )
            # Changing the word retires every pass it already earned,
            # and ends every open room (see the helper): a guest
            # inside a live room is evicted at rotation, not at the
            # next join.
            conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
            core._end_open_rooms_for_clone(conn, clone_id, user["id"])
            conn.commit()
            row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        finally:
            conn.close()
        # The owner hears that the word changed: the safe-word is
        # the family's key to this clone, and a silent change by
        # anyone holding the account would otherwise be invisible.
        # Best-effort — the change already happened either way.
        mailer.send_notice(
            user["email"],
            f"Safe-word set for {row['name']}",
            f"The family safe-word for your TwinVisit clone "
            f"{row['name']} was just set or changed. Passes earned "
            "under the old word were retired and any open rooms "
            "were ended.\n\n"
            "If this was not you, sign in and change the word "
            "again — and reset your password if you do not "
            "recognise this at all.\n",
        )
        return core._clone_dict(row)


    @core.app.post("/api/clones/{clone_id}/safe-word/remove")
    def remove_safe_word(clone_id: int, body: SafeWordRemoveBody, user: dict = Depends(auth.current_user)):
        core._own_clone(clone_id, user)
        core._require_current_password(user, body.current_password)
        conn = db.connect()
        try:
            # BEGIN IMMEDIATE: removing the word is the same
            # rotation as setting it (see set_safe_word) — the hash
            # clear, the pass retirement and the room endings are
            # one serial step under the write lock.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE clones SET safe_word_hash = NULL WHERE id = ?", (clone_id,))
            conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
            # Removing the word is a gate change too: rooms that were
            # opened under it end, so nobody keeps a session the new
            # (absent) word never vetted.
            core._end_open_rooms_for_clone(conn, clone_id, user["id"])
            conn.commit()
            row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        finally:
            conn.close()
        # The owner hears that the word was removed, for the same
        # reason as a change: the clone's family gate just changed
        # shape, and silently. Best-effort.
        mailer.send_notice(
            user["email"],
            f"Safe-word removed for {row['name']}",
            f"The family safe-word for your TwinVisit clone "
            f"{row['name']} was just removed. Passes earned under "
            "it were retired and any open rooms were ended; your "
            "circle can now talk to this clone without the word "
            "until you set a new one.\n\n"
            "If this was not you, sign in and set a new word — "
            "and reset your password if you do not recognise "
            "this at all.\n",
        )
        return core._clone_dict(row)


    @core.app.post("/api/clones/{clone_id}/safe-word/verify")
    def verify_safe_word(clone_id: int, body: SafeWordVerifyBody, request: Request, user: dict = Depends(auth.current_user)):
        """A circle member proves they know the family's word for this
        clone. Success returns a conversation pass (see the pass
        policy at the end of this docstring). Every failure — wrong
        word, no word set is not a failure (see below) — gets the
        same generic message.

        Failed tries are counted per (clone, member) in the database
        — 5 per 15 minutes — not in process memory: a counter that
        resets when the server restarts would hand a fresh set of
        guesses to whoever was mid-guess at every restart. When the
        fifth failure lands, the clone's owner is emailed a notice
        (once per trip of the cap; further tries are refused until
        the window passes, so the count cannot climb past it). Each
        try reserves its failure slot before the word is checked, so
        a parallel burst cannot slip extra guesses past the cap in
        the gap between counting and recording.

        The word is judged against the hash as it stands when the
        try is reserved — re-read under the write lock, not taken
        from the snapshot the guards read — and judged once more at
        the mint if the hash moved while the check itself ran: an
        owner's rotation takes effect for a try already in flight,
        not just for the next one.

        Pass policy: the pass authorises JOINING a room. It does not
        time-box the conversation itself — once a guest is in, the
        call is bounded by the room, which either side can end at any
        time. A pass that expires while its holder is already inside
        a room does not cut the call off; it only means the NEXT join
        needs a fresh proof of the word. A member holds at most ONE
        live pass per clone: minting a new pass retires that member's
        earlier passes for the clone, so passes cannot pile up — a
        leaked or forgotten token stops working the moment the member
        proves the word again."""
        core._rate("safeword_verify_ip", core._client_key(request), 20, 900)
        conn = db.connect()
        try:
            clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        finally:
            conn.close()
        if clone is None:
            raise HTTPException(status_code=404, detail="Clone not found")
        if clone["user_id"] != user["id"]:
            core._require_connection(clone["user_id"], user)
            core._require_active(dict(clone))
        judged_hash = clone["safe_word_hash"]
        required = bool(judged_hash)
        failures = 0
        owner = None
        if required:
            now = time.time()
            cap = ratelimit.limit_for("safeword_verify", 5)
            # The failure slot is RESERVED before the word is
            # checked, in one conditional insert that lands only
            # while the counted failures are below the cap. The
            # earlier shape — count on one connection, check the
            # word, then record the failure on another — let a
            # parallel burst all read the same pre-insert count and
            # every guess be checked before any failure landed, so
            # the cap bounded nothing under concurrency (the same
            # hole the password-confirm throttle closed the same
            # way). The reservation row IS the failure record if the
            # word is wrong; a correct word deletes it again with
            # the rest of the episode, which is what keeps a success
            # from ever counting.
            conn = db.connect()
            try:
                # BEGIN IMMEDIATE: the write lock is held from the
                # prune onward, so the prune, the conditional insert
                # and the count below are one serial step — the
                # guarantee is the transaction's shape, not the
                # accident of the prune being its first write.
                conn.execute("BEGIN IMMEDIATE")
                # The clone is re-read inside the reservation, and
                # the word is judged against THIS row's hash, not
                # the snapshot the guards read above: a rotation
                # that landed in between must not leave the request
                # proving itself against a word the owner has
                # already replaced. A clone deleted in the gap gets
                # the same 404 its snapshot guard gives — not a
                # foreign-key crash on the reservation insert below.
                fresh = conn.execute(
                    "SELECT * FROM clones WHERE id = ?", (clone_id,)
                ).fetchone()
                if fresh is None:
                    raise HTTPException(status_code=404, detail="Clone not found")
                if fresh["user_id"] != user["id"]:
                    core._require_active(dict(fresh))
                if fresh["safe_word_hash"]:
                    judged_hash = fresh["safe_word_hash"]
                    clone = fresh
                    conn.execute(
                        "DELETE FROM safeword_failures WHERE clone_id = ? AND user_id = ? "
                        "AND failed_at <= ?",
                        (clone_id, user["id"], now - 900),
                    )
                    cur = conn.execute(
                        "INSERT INTO safeword_failures (clone_id, user_id, failed_at) "
                        "SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM safeword_failures "
                        "WHERE clone_id = ? AND user_id = ? AND failed_at > ?) < ?",
                        (clone_id, user["id"], now, clone_id, user["id"], now - 900, cap),
                    )
                    if cur.rowcount == 0:
                        conn.commit()
                        raise HTTPException(
                            status_code=429,
                            detail="Too many safe-word attempts. Please wait and try again.",
                        )
                    failures = core._safeword_failure_count(conn, clone_id, user["id"], now)
                    owner = conn.execute(
                        "SELECT email FROM users WHERE id = ?", (clone["user_id"],)
                    ).fetchone()
                else:
                    # The word was REMOVED in the gap: there is no
                    # word to judge and nothing to reserve against.
                    # No reservation is made, and the request
                    # continues as the no-word case below — the same
                    # answer a fresh request gets now that no word
                    # is set.
                    required = False
                conn.commit()
            except BaseException:
                # Explicit rollback: HTTPExceptions raised under
                # BEGIN IMMEDIATE must not rely on close-time rollback
                # to release the write lock.
                conn.rollback()
                raise
            finally:
                conn.close()
            if required and not auth.verify_password(body.safe_word.strip(), judged_hash):
                if failures == cap and owner is not None:
                    core._notify_safeword_cap(owner["email"], clone["name"], cap)
                raise HTTPException(status_code=403, detail=core._SAFE_WORD_FAILED)
        token = secrets.token_urlsafe(32)
        expires = core.datetime.now(timezone.utc) + timedelta(minutes=core._PASS_TTL_MINUTES)
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if required:
                # The mint re-reads the clone under the write lock
                # before the episode is cleared and the pass written:
                # the word check above runs outside any transaction,
                # and a rotation that landed while it ran must not
                # let the pass mint under the word it replaced. If
                # the hash moved, the presented word is judged once
                # more, against the current hash, here — a word that
                # fails that judgement takes the ordinary failure
                # exit, its reservation standing as the failure
                # record; a word that passes it was proved against
                # the word now in force, and mints.
                fresh = conn.execute(
                    "SELECT * FROM clones WHERE id = ?", (clone_id,)
                ).fetchone()
                if fresh is None:
                    raise HTTPException(status_code=404, detail="Clone not found")
                if fresh["user_id"] != user["id"]:
                    core._require_active(dict(fresh))
                if fresh["safe_word_hash"] != judged_hash and (
                    not fresh["safe_word_hash"]
                    or not auth.verify_password(body.safe_word.strip(), fresh["safe_word_hash"])
                ):
                    if failures == cap and owner is not None:
                        core._notify_safeword_cap(owner["email"], fresh["name"], cap)
                    raise HTTPException(status_code=403, detail=core._SAFE_WORD_FAILED)
                # A correct word ends the guessing episode: the
                # member's failure count for this clone starts over
                # — the reservation this try made goes with the
                # rest. The clear and the mint are one write, so a
                # pass never stands alongside the failures it was
                # supposed to erase.
                conn.execute(
                    "DELETE FROM safeword_failures WHERE clone_id = ? AND user_id = ?",
                    (clone_id, user["id"]),
                )
            # One live pass per member per clone: the new pass
            # replaces any earlier ones this member holds for this
            # clone, in the same write as the mint.
            conn.execute(
                "DELETE FROM conversation_passes WHERE clone_id = ? AND user_id = ?",
                (clone_id, user["id"]),
            )
            conn.execute(
                "INSERT INTO conversation_passes (token_hash, user_id, clone_id, expires_at) VALUES (?, ?, ?, ?)",
                (core._hash_pass_token(token), user["id"], clone_id, expires.strftime("%Y-%m-%d %H:%M:%S")),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        return {"pass_token": token, "required": required, "expires_in_minutes": core._PASS_TTL_MINUTES}

    return router
