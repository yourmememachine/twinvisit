"""capsules routes, moved out of main.py."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field, field_validator
from . import asr, auth, billing, brain, db, facebank, voice, languages, mailer, otp, passwords, phrases, ratelimit, segments, watermark, prefetch, consent, audio_mark
from fastapi import APIRouter


def build(core) -> APIRouter:
    router = APIRouter()

    class CapsulePatch(BaseModel):
        recipient_id: int | None = Field(default=None)
        kind: str | None = Field(default=None, max_length=20)
        text: str | None = Field(default=None, min_length=1, max_length=1000)
        language: str | None = Field(default=None, max_length=20)
        deliver_at: str | None = Field(default=None, max_length=40)
        tz_offset_minutes: int | None = Field(default=None, ge=-840, le=840)
        tz_name: str | None = Field(default=None, max_length=64)

        @field_validator("tz_name")
        @classmethod
        def _clean_tz(cls, v):
            return core._clean_tz_name(v)

        @field_validator("text")
        @classmethod
        def _clean_long(cls, v):
            return core._require_non_blank(core._clean_text(v, strip=True, multiline=True)) if v is not None else v

        @field_validator("deliver_at")
        @classmethod
        def _clean(cls, v):
            return core._require_non_blank(core._clean_text(v, strip=True)) if v is not None else v

        @field_validator("language")
        @classmethod
        def _clean_language(cls, v):
            if v is None:
                return v
            v = core._clean_text(v, strip=True)
            if not languages.is_allowed(v):
                raise ValueError("Unsupported language")
            return v


    @core.app.patch("/api/capsules/{capsule_id}")
    def patch_capsule(capsule_id: int, body: CapsulePatch, user: dict = Depends(auth.current_user)):
        core._own_capsule(capsule_id, user)
        # The delivered and due checks run HERE, on the connection
        # that writes the update — not on short-lived connections
        # that close before the write opens. A delivery landing (or
        # the delivery moment passing) between a check on one
        # connection and an update on another would let a letter
        # that is already out the door be edited; what the write
        # acts on is what the write just saw (the same discipline
        # the room writes follow). The update computation below
        # reads this same fresh row, so a timezone-only change is
        # derived from the stored instant as it stands now, not as
        # it stood when the request began.
        conn = db.connect()
        try:
            # BEGIN IMMEDIATE: the write lock is taken before the
            # checks read, not upgraded to at the update. Under the
            # deferred opening the module defaults to, the delivered
            # and due reads above ran outside any transaction, and a
            # delivery landing between them and the update was edited
            # after it had already gone out. Holding the lock from
            # the first read makes check and update one serial step:
            # a delivery now either lands first (and the checks see
            # it) or waits for this patch to finish.
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
            if fresh is None:
                # Gone since the ownership check above — the capsule
                # was deleted in between. The same 404 a missing
                # capsule gets (see patch_clone's identical guard).
                raise HTTPException(status_code=404, detail="Capsule not found")
            capsule = dict(fresh)
            delivered = conn.execute(
                "SELECT 1 FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,)
            ).fetchone()
            if delivered is not None:
                raise HTTPException(status_code=409, detail="That capsule has already been delivered and can no longer be changed")
            if capsule["deliver_at_utc"] <= core._fmt_utc(core.datetime.now(timezone.utc)):
                # Its moment has arrived, opened or not: the letter is
                # effectively sent, and editing a sent letter would
                # rewrite what the recipient is about to read.
                raise HTTPException(status_code=409, detail="That capsule's delivery time has passed and it can no longer be changed")
            updates = {k: v for k, v in body.model_dump().items() if v is not None}
            if "recipient_id" in body.model_fields_set:
                core._capsule_recipient_check(user, body.recipient_id)
                updates["recipient_id"] = body.recipient_id
            if "tz_name" in body.model_fields_set:
                # An explicit null CLEARS the zone: the capsule falls
                # back to its fixed offset for any later re-parse. An
                # absent field leaves the stored zone alone.
                # model_fields_set is what tells the two apart —
                # model_dump() shows null for both.
                updates["tz_name"] = body.tz_name
            if not updates:
                raise HTTPException(status_code=422, detail="Nothing to update")
            if "kind" in updates and updates["kind"] not in core.CAPSULE_KINDS:
                raise HTTPException(status_code=422, detail="Unknown capsule kind")
            if "deliver_at" in updates or "tz_offset_minutes" in updates or "tz_name" in updates:
                offset = updates.get("tz_offset_minutes", capsule["tz_offset_minutes"])
                zone = updates.get("tz_name", capsule.get("tz_name"))
                raw = updates.get("deliver_at")
                fold = 0
                if raw is None:
                    # A timezone-only change: the moment the owner picked
                    # is a wall-clock time ("9:00 on her birthday"), so the
                    # stored UTC instant must move with the zone instead of
                    # staying pinned to the old zone's reading of it. Read
                    # the wall time back out of the stored instant in the
                    # OLD zone (or the old fixed offset), then let the
                    # parse below read it in the new one — the same code
                    # path a fresh deliver_at takes, gap rule included.
                    stored = datetime.strptime(
                        capsule["deliver_at_utc"], "%Y-%m-%d %H:%M:%S"
                    ).replace(tzinfo=timezone.utc)
                    old_zone = capsule.get("tz_name")
                    if old_zone:
                        wall = stored.astimezone(ZoneInfo(old_zone))
                    else:
                        wall = stored.astimezone(
                            timezone(timedelta(minutes=capsule["tz_offset_minutes"]))
                        )
                    raw = wall.strftime("%Y-%m-%dT%H:%M:%S")
                    # The wall time alone does not say WHICH
                    # occurrence of a repeated hour the stored
                    # instant sat in; the fold does. Carry it into
                    # the re-parse, or a second-occurrence capsule
                    # slides an hour earlier on a zone-only change.
                    fold = wall.fold
                when = core._parse_deliver_at(raw, offset, zone, fold=fold)
                if when <= core.datetime.now(timezone.utc):
                    raise HTTPException(status_code=422, detail="Delivery time must be in the future")
                updates["deliver_at_utc"] = core._fmt_utc(when)
                updates.pop("deliver_at", None)
            if "text" in updates:
                updates["text"] = updates["text"].strip()
            cols = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE capsules SET {cols} WHERE id = ?", (*updates.values(), capsule_id))
            conn.commit()
            row = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
            if row is None:
                # Deleted between the commit and this re-read: there
                # is nothing to answer with but the same 404 a
                # missing capsule gets (see patch_clone).
                raise HTTPException(status_code=404, detail="Capsule not found")
        finally:
            conn.close()
        return core._capsule_dict(row)


    @core.app.delete("/api/capsules/{capsule_id}")
    def delete_capsule(capsule_id: int, user: dict = Depends(auth.current_user)):
        capsule = core._own_capsule(capsule_id, user)
        conn = db.connect()
        try:
            # BEGIN IMMEDIATE: the delivered check and the delete
            # are one serial step. On the deferred opening the
            # module defaults to, the check read held no lock, and
            # an inbox fetch recording the first delivery in the
            # gap between the check and the delete was removed
            # along with the capsule — a letter already out the
            # door, called back. Holding the lock from the check
            # makes the delivery either land first (and the check
            # sees it) or wait for the delete to finish.
            conn.execute("BEGIN IMMEDIATE")
            delivered = conn.execute(
                "SELECT 1 FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,)
            ).fetchone()
            if delivered is not None:
                # Once even one recipient has received it, the letter
                # is out in the world and cannot be called back.
                raise HTTPException(status_code=409, detail="That capsule has already been delivered and can no longer be deleted")
            # Before any delivery the owner can always retract —
            # even after the delivery time has passed, as long as
            # nobody has actually received it (delivery is recorded
            # per recipient when the inbox is fetched). An unopened
            # due capsule is still the owner's to take back.
            conn.execute("DELETE FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,))
            conn.execute("DELETE FROM capsules WHERE id = ?", (capsule_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}


    @core.app.get("/api/capsules/inbox")
    def capsule_inbox(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        user: dict = Depends(auth.current_user),
    ):
        """The recipient's view: capsules whose time has arrived,
        addressed to them directly or to a circle they belong to.
        Fetching marks them delivered — for this recipient only.
        A capsule is never visible here before its time.

        Delivery re-checks the circle at the moment of delivery, for
        BOTH addressing shapes: a capsule written while two people
        were connected is not delivered after either of them removes
        the connection. Removal is immediate, and a future-dated
        letter does not outlive the relationship it was written in."""
        now = core._fmt_utc(core.datetime.now(timezone.utc))
        conn = db.connect()
        try:
            # BEGIN IMMEDIATE: the read and the delivery recording
            # are one serial step. On the deferred opening the
            # read held no lock, so a capsule deleted in the gap
            # reached the delivery insert as a foreign-key failure
            # (INSERT OR IGNORE does not suppress those) and the
            # whole fetch answered as a conflict. Under the write
            # lock the deletion either committed before the read —
            # and the capsule simply is not listed — or waits
            # until the delivery is recorded, which is exactly the
            # order delete_capsule's own lock assumes. A capsule
            # is therefore only ever reported delivered with its
            # delivery row standing.
            conn.execute("BEGIN IMMEDIATE")
            # The two addressing shapes are gated separately, so the
            # circle-wide branch never scans platform-wide: directly
            # addressed capsules still prove the accepted connection
            # with an EXISTS, while circle-wide capsules are first
            # restricted to owners inside the CALLER's accepted
            # circle (owner_id IN ...) — the same delivery rule, but
            # the query only ever touches capsules from people the
            # caller is actually connected to.
            rows = conn.execute(
                "SELECT c.*, u.email AS owner_email, u.display_name AS owner_name, "
                "cl.name AS clone_name FROM capsules c "
                "JOIN users u ON u.id = c.owner_id JOIN clones cl ON cl.id = c.clone_id "
                "WHERE c.deliver_at_utc <= ? AND cl.status = 'active' AND ("
                "  (c.recipient_id = ? AND EXISTS("
                "    SELECT 1 FROM connections cn WHERE cn.status = 'accepted' AND "
                "    ((cn.requester_id = c.owner_id AND cn.addressee_id = ?) OR "
                "     (cn.requester_id = ? AND cn.addressee_id = c.owner_id))))"
                "  OR (c.recipient_id IS NULL AND c.owner_id IN ("
                "    SELECT requester_id FROM connections "
                "    WHERE addressee_id = ? AND status = 'accepted' "
                "    UNION SELECT addressee_id FROM connections "
                "    WHERE requester_id = ? AND status = 'accepted')))"
                " ORDER BY c.deliver_at_utc ASC LIMIT ? OFFSET ?",
                (now, user["id"], user["id"], user["id"], user["id"], user["id"], limit, offset),
            ).fetchall()
            out = []
            for row in rows:
                conn.execute(
                    "INSERT OR IGNORE INTO capsule_deliveries (capsule_id, user_id) VALUES (?, ?)",
                    (row["id"], user["id"]),
                )
                item = core._capsule_dict(row, delivered=True)
                item["from"] = {"id": row["owner_id"], "email": row["owner_email"], "display_name": row["owner_name"]}
                item["clone_name"] = row["clone_name"]
                out.append(item)
            conn.commit()
        finally:
            conn.close()
        return {"capsules": out}

    return router
