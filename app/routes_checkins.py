"""checkins routes, moved out of main.py."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field, field_validator
from . import asr, auth, billing, brain, db, facebank, voice, languages, mailer, otp, passwords, phrases, ratelimit, segments, watermark, prefetch, consent, audio_mark
from fastapi import APIRouter


def build(core) -> APIRouter:
    router = APIRouter()

    class CheckinBody(BaseModel):
        clone_id: int
        recipient_id: int
        weekday: int = Field(ge=0, le=6)
        local_time: str = Field(max_length=5)
        tz_offset_minutes: int = Field(default=0, ge=-840, le=840)
        # Optional IANA zone name; when present, "today" and the local
        # clock are read in that zone (DST-safe) instead of the offset.
        tz_name: str | None = Field(default=None, max_length=64)
        template_text: str = Field(min_length=1, max_length=1000)
        language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)

        @field_validator("tz_name")
        @classmethod
        def _clean_tz(cls, v):
            return core._clean_tz_name(v)

        @field_validator("local_time")
        @classmethod
        def _clean_time(cls, v):
            v = core._clean_text(v, strip=True)
            try:
                parsed = datetime.strptime(v, "%H:%M")
            except ValueError:
                raise ValueError("Time must be HH:MM")
            return parsed.strftime("%H:%M")

        @field_validator("template_text")
        @classmethod
        def _clean_text_field(cls, v):
            return core._require_non_blank(core._clean_text(v, strip=True, multiline=True))

        @field_validator("language")
        @classmethod
        def _clean_language(cls, v):
            v = core._clean_text(v, strip=True)
            if not languages.is_allowed(v):
                raise ValueError("Unsupported language")
            return v


    @core.app.post("/api/checkins", status_code=201)
    def create_checkin(body: CheckinBody, request: Request, user: dict = Depends(auth.current_user)):
        core._rate("checkin_user", str(user["id"]), 60, 3600)
        clone = core._own_clone(body.clone_id, user)
        # The same active gate capsules apply: a check-in is the
        # clone speaking on a schedule, and a draft clone has not
        # completed its consent recording.
        core._require_active(clone)
        conn = db.connect()
        try:
            target = conn.execute("SELECT id FROM users WHERE id = ?", (body.recipient_id,)).fetchone()
        finally:
            conn.close()
        if target is None or not core.are_connected(user["id"], body.recipient_id):
            # One answer for "no such account" and "not in your
            # circle" (see create_room).
            raise HTTPException(status_code=422, detail="That person cannot be added")
        conn = db.connect()
        try:
            # The circle gate is re-verified HERE, on the connection
            # that writes the check-in: the check above ran on a
            # connection that has since closed, and a connection
            # removed in between must not slip a plan through on a
            # stale read (the same re-verification create_room
            # does). The refusal is the same one the pre-check gives.
            # BEGIN IMMEDIATE makes the re-verification and the
            # insert one serial step: on the deferred opening the
            # module defaults to, the re-verification read held no
            # lock, and a removal landing between it and the insert
            # still slipped a plan through — the conditional
            # insert's WHERE guards the quota counts atomically,
            # but not the link it was gated on. Under the write
            # lock the removal either lands first (and the
            # re-verification sees it) or waits for the plan to
            # exist.
            conn.execute("BEGIN IMMEDIATE")
            # The clone is re-read HERE too, under the write lock,
            # for the same reason the link is: the pre-check read it
            # on a connection that has since closed, and a clone
            # deleted in between would reach the conditional insert
            # and surface as a foreign-key conflict, while one
            # switched off in between would not surface at all. The
            # answers are the pre-check's own: 404 for a clone that
            # is gone, the active gate's 409 for one that was
            # switched off.
            core._require_active(core._own_clone_on(conn, body.clone_id, user))
            link = core._connection_between(conn, user["id"], body.recipient_id)
            if link is None or link["status"] != "accepted":
                raise HTTPException(status_code=422, detail="That person cannot be added")
            # Stored-row quotas, enforced by the same conditional
            # insert as talks and memories: the rate limit above
            # slows creation, but without a stored cap a patient
            # account could accumulate plans without bound, and
            # every due-list read walks the whole table. Two caps:
            # per clone (as before) and per account, so the total
            # the due list can ever be asked to load is bounded too.
            cur = conn.execute(
                "INSERT INTO checkins (owner_id, clone_id, recipient_id, weekday, local_time, "
                "tz_offset_minutes, tz_name, template_text, language) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ? "
                "WHERE (SELECT COUNT(*) FROM checkins WHERE clone_id = ?) < ? "
                "AND (SELECT COUNT(*) FROM checkins WHERE owner_id = ?) < ?",
                (user["id"], body.clone_id, body.recipient_id, body.weekday, body.local_time,
                 body.tz_offset_minutes, body.tz_name, body.template_text.strip(), body.language,
                 body.clone_id, core.max_checkins_per_clone(),
                 user["id"], core.max_checkins_per_account()),
            )
            if cur.rowcount == 0:
                per_clone = conn.execute(
                    "SELECT COUNT(*) FROM checkins WHERE clone_id = ?", (body.clone_id,)
                ).fetchone()[0]
                if per_clone >= core.max_checkins_per_clone():
                    raise HTTPException(
                        status_code=409,
                        detail=f"Check-in limit reached ({core.max_checkins_per_clone()} per clone). Delete some check-ins first.",
                    )
                raise HTTPException(
                    status_code=409,
                    detail=f"Check-in limit reached ({core.max_checkins_per_account()} per account). Delete some check-ins first.",
                )
            conn.commit()
            row = conn.execute("SELECT * FROM checkins WHERE id = ?", (cur.lastrowid,)).fetchone()
        finally:
            conn.close()
        return core._checkin_dict(row)


    @core.app.get("/api/checkins")
    def list_checkins(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        user: dict = Depends(auth.current_user),
    ):
        conn = db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM checkins WHERE owner_id = ? ORDER BY weekday ASC, local_time ASC "
                "LIMIT ? OFFSET ?",
                (user["id"], limit, offset),
            ).fetchall()
        finally:
            conn.close()
        return {"checkins": [core._checkin_dict(r) for r in rows]}


    @core.app.get("/api/checkins/due")
    def due_checkins(
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        user: dict = Depends(auth.current_user),
    ):
        """Check-ins whose weekday is today in the timezone stored
        with each check-in. ``time_reached`` says whether today's
        planned clock time has arrived there yet."""
        now_utc = core.datetime.now(timezone.utc)
        conn = db.connect()
        try:
            # The hygiene filter runs in SQL now, not over the whole
            # table in Python: only plans whose recipient is still in
            # the owner's circle and whose clone is still active can
            # be due (checked the same way the capsule inbox checks
            # at delivery time — a departed person's plan is not due,
            # and listing it would keep it in front of the owner
            # forever). The account's stored cap bounds what this
            # loads. The weekday/clock test itself stays in Python
            # below: it is per-row timezone work SQL cannot do.
            rows = conn.execute(
                "SELECT c.* FROM checkins c "
                "JOIN clones cl ON cl.id = c.clone_id AND cl.user_id = c.owner_id "
                "AND cl.status = 'active' "
                "WHERE c.owner_id = ? AND EXISTS ("
                "SELECT 1 FROM connections WHERE status = 'accepted' AND "
                "((requester_id = c.owner_id AND addressee_id = c.recipient_id) "
                "OR (requester_id = c.recipient_id AND addressee_id = c.owner_id))"
                ") ORDER BY c.local_time ASC LIMIT ?",
                (user["id"], core.max_checkins_per_account()),
            ).fetchall()
        finally:
            conn.close()
        due = []
        for row in rows:
            # "Today" is read in the check-in's own timezone: the
            # stored IANA zone when one is set (so the weekday and the
            # clock follow daylight saving), the fixed offset
            # otherwise (rows written before zones existed).
            if row["tz_name"]:
                try:
                    local_now = now_utc.astimezone(ZoneInfo(row["tz_name"]))
                except Exception:
                    local_now = now_utc + timedelta(minutes=row["tz_offset_minutes"])
            else:
                local_now = now_utc + timedelta(minutes=row["tz_offset_minutes"])
            if local_now.weekday() != row["weekday"]:
                continue
            reached = local_now.strftime("%H:%M") >= row["local_time"]
            due.append(core._checkin_dict(row, due_today=True, time_reached=reached,
                                     local_date=local_now.date().isoformat()))
        return {"checkins": due[offset:offset + limit]}


    @core.app.delete("/api/checkins/{checkin_id}")
    def delete_checkin(checkin_id: int, user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            row = conn.execute("SELECT * FROM checkins WHERE id = ?", (checkin_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Check-in not found")
            if row["owner_id"] != user["id"]:
                # Same 404 as missing (see _own_clone).
                raise HTTPException(status_code=404, detail="Check-in not found")
            conn.execute("DELETE FROM checkins WHERE id = ?", (checkin_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    return router
