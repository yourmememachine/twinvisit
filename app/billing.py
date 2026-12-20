"""Plans and payments for TwinVisit.

Pricing (owner's decision):
- Free: 10 talk minutes total (one-time), 1 Twin, 1 family
  member, 10 memories, all languages. Remaining minutes shown,
  warning at 2 minutes left.
- Plus: $7.99/month or $59.99/year (marketed "$5/month billed
  annually"), 300 talk minutes/month, 1 Twin, family 2.
- Legacy Family: $14.99/month or $119.99/year ("$10/month billed
  annually"), 900 shared talk minutes/month, up to 3 Twins,
  family 6.
- Extra minutes: $4.99 per 100, added to the balance.
Cancel anytime; memories can be exported (Family Vault) on
every plan. Owner accounts are exempt and unlimited.

Payments run through hosted checkout when the owner has
connected keys (STRIPE_SECRET_KEY + per-plan STRIPE_PRICE_*
in the server environment — never in code or the repo).
Without keys the app says "Payments opening soon" and never
fakes a charge. Webhooks (STRIPE_WEBHOOK_SECRET) are
signature-verified and idempotent; they are the only path that
changes a paid plan, apart from the owner exemption.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import db

PLANS = {
    "free": {"name": "Free", "monthly_usd": 0, "yearly_usd": 0,
             "talk_seconds": 10 * 60, "talk_period": "total",
             "max_clones": 1, "max_family": 1, "max_memories": 10},
    "plus": {"name": "Plus", "monthly_usd": 7.99, "yearly_usd": 59.99,
             "talk_seconds": 300 * 60, "talk_period": "month",
             "max_clones": 1, "max_family": 2, "max_memories": None},
    "legacy": {"name": "Legacy Family", "monthly_usd": 14.99,
               "yearly_usd": 119.99,
               "talk_seconds": 900 * 60, "talk_period": "month",
               "max_clones": 3, "max_family": 6, "max_memories": None},
}
EXTRA_MINUTES = 100
EXTRA_PRICE_USD = 4.99
WARNING_SECONDS = 2 * 60
# Back-compat names for the free tier defaults.
FREE_TALK_SECONDS_TOTAL = PLANS["free"]["talk_seconds"]
FREE_MAX_CLONES = PLANS["free"]["max_clones"]
FREE_MAX_FAMILY = PLANS["free"]["max_family"]
FREE_MAX_MEMORIES = PLANS["free"]["max_memories"]

_PRICE_ENV = {
    ("plus", "month"): "STRIPE_PRICE_PLUS_MONTHLY",
    ("plus", "year"): "STRIPE_PRICE_PLUS_YEARLY",
    ("legacy", "month"): "STRIPE_PRICE_LEGACY_MONTHLY",
    ("legacy", "year"): "STRIPE_PRICE_LEGACY_YEARLY",
    ("extra", "once"): "STRIPE_PRICE_EXTRA_MINUTES",
}


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def free_talk_seconds() -> int:
    return _env_int("TWINVISIT_FREE_TALK_SECONDS", FREE_TALK_SECONDS_TOTAL)


def plan_talk_seconds(plan: str) -> int:
    if plan == "free":
        return free_talk_seconds()
    return _env_int(f"TWINVISIT_{plan.upper()}_TALK_SECONDS",
                    PLANS[plan]["talk_seconds"])


def max_clones_for(plan: str) -> int:
    return _env_int(f"TWINVISIT_{plan.upper()}_MAX_CLONES",
                    PLANS[plan]["max_clones"])


def max_family_for(plan: str) -> int:
    return _env_int(f"TWINVISIT_{plan.upper()}_MAX_FAMILY",
                    PLANS[plan]["max_family"])


def free_max_clones() -> int:
    return max_clones_for("free")


def free_max_family() -> int:
    return max_family_for("free")


def free_max_memories() -> int:
    return _env_int("TWINVISIT_FREE_MAX_MEMORIES", FREE_MAX_MEMORIES)


def owner_emails() -> set:
    raw = os.environ.get("TWINVISIT_OWNER_EMAILS", "")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _row(user_id: int):
    conn = db.connect()
    try:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()


def _parse_stamp(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def is_exempt(user: dict, row=None) -> bool:
    if (user.get("email") or "").lower() in owner_emails():
        return True
    row = row if row is not None else _row(user["id"])
    return bool(row is not None and row["billing_exempt"])


def effective_plan(user: dict, row=None) -> str:
    """'free' | 'plus' | 'legacy'. Owner-exempt reads as legacy
    for limits but plan_view reports exempt/unlimited. An expired
    paid plan falls back to free (nothing is deleted)."""
    row = row if row is not None else _row(user["id"])
    if is_exempt(user, row):
        return "legacy"
    if row is None or row["plan"] not in ("plus", "legacy"):
        return "free"
    expires = _parse_stamp(row["plan_expires_at"])
    if expires is not None and expires <= datetime.now(timezone.utc):
        return "free"
    return row["plan"]


def is_plus(user: dict, row=None) -> bool:
    """Any paid (or exempt) entitlement."""
    return effective_plan(user, row) != "free"


def talk_seconds_used(user_id: int, plan: str) -> int:
    """Free counts lifetime; paid plans count this calendar
    month (UTC), shared across the account's Twins/family."""
    conn = db.connect()
    try:
        if plan == "free":
            row = conn.execute(
                "SELECT COALESCE(SUM(seconds), 0) AS s FROM talk_usage "
                "WHERE user_id = ?", (user_id,)).fetchone()
        else:
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            row = conn.execute(
                "SELECT COALESCE(SUM(seconds), 0) AS s FROM talk_usage "
                "WHERE user_id = ? AND day LIKE ?",
                (user_id, month + "-%")).fetchone()
        return int(row["s"])
    finally:
        conn.close()


def estimate_talk_seconds(text: str) -> int:
    """Spoken length of an answer: ~150 words/minute, at least
    5 seconds a turn, at most 2 minutes debited per turn."""
    words = len((text or "").split())
    return max(5, min(120, round(words * 0.4)))


def debit_talk(user_id: int, seconds: int) -> None:
    day = datetime.now(timezone.utc).date().isoformat()
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO talk_usage (user_id, day, seconds) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, day) DO UPDATE SET seconds = seconds + excluded.seconds",
            (user_id, day, int(seconds)),
        )
        conn.commit()
    finally:
        conn.close()


def plan_view(user: dict) -> dict:
    row = _row(user["id"])
    exempt = is_exempt(user, row)
    plan = effective_plan(user, row)
    used = talk_seconds_used(user["id"], plan)
    extra = int(row["extra_talk_seconds"] or 0) if row is not None else 0
    allowance = None if exempt else plan_talk_seconds(plan) + extra
    remaining = None if allowance is None else max(0, allowance - used)
    return {
        "plan": plan,
        "plan_name": PLANS[plan]["name"],
        "exempt": exempt,
        "billing_interval": row["billing_interval"] if row is not None else None,
        "plan_status": (row["plan_status"] if row is not None else None) or "inactive",
        "plan_expires_at": row["plan_expires_at"] if row is not None else None,
        "payments_open": payments_open(),
        "talk_period": PLANS[plan]["talk_period"],
        "talk_seconds_allowance": allowance,
        "extra_talk_seconds": extra,
        "talk_seconds_used": used,
        "talk_seconds_remaining": remaining,
        "talk_minutes_remaining": (
            None if remaining is None else round(remaining / 60, 1)),
        "talk_warning": bool(remaining is not None
                             and 0 < remaining <= WARNING_SECONDS),
        "limits": {
            "max_clones": None if exempt else max_clones_for(plan),
            "max_family": None if exempt else max_family_for(plan),
            "max_memories": (None if plan != "free" or exempt
                             else free_max_memories()),
        },
    }


def plans_view() -> dict:
    def tier(key):
        p = PLANS[key]
        return {
            "name": p["name"],
            "monthly_usd": p["monthly_usd"],
            "yearly_usd": p["yearly_usd"],
            "talk_minutes": plan_talk_seconds(key) // 60,
            "talk_period": p["talk_period"],
            "max_clones": max_clones_for(key),
            "max_family": max_family_for(key),
            "max_memories": free_max_memories() if key == "free" else None,
            "languages": "all 14",
        }
    return {
        "headline": "Start free. Continue for $5/month billed annually.",
        "payments_open": payments_open(),
        "free": tier("free"),
        "plus": tier("plus"),
        "legacy": tier("legacy"),
        "extra_minutes": {"minutes": EXTRA_MINUTES,
                          "price_usd": EXTRA_PRICE_USD},
    }


# ---------- hosted checkout (stdlib HTTPS only) ----------

def price_id(plan: str, interval: str) -> str:
    return os.environ.get(_PRICE_ENV.get((plan, interval), ""), "")


def payments_open() -> bool:
    return bool(os.environ.get("STRIPE_SECRET_KEY")
                and any(price_id(p, i) for p, i in _PRICE_ENV))


def _stripe_post(path: str, fields: dict) -> dict:
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        "https://api.stripe.com" + path, data=data, method="POST",
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.loads(res.read().decode())
    except (urllib.error.URLError, ValueError, TimeoutError) as exc:
        raise RuntimeError("payment provider unreachable") from exc


def create_checkout_session(user: dict, plan: str = "plus",
                            interval: str = "month") -> str:
    """Subscription (plus/legacy) or one-time extra-minutes
    checkout; returns its URL. Caller checks the price exists."""
    base = os.environ.get("TWINVISIT_PUBLIC_URL", "https://twinvisit.com").rstrip("/")
    fields = {
        "line_items[0][price]": price_id(plan, interval),
        "line_items[0][quantity]": "1",
        "client_reference_id": str(user["id"]),
        "customer_email": user["email"],
        "metadata[user_id]": str(user["id"]),
        "metadata[plan]": plan,
        "metadata[interval]": interval,
        "success_url": base + "/#billing-success",
        "cancel_url": base + "/#billing-cancelled",
        "allow_promotion_codes": "true",
    }
    if plan == "extra":
        fields["mode"] = "payment"
    else:
        fields["mode"] = "subscription"
        fields["subscription_data[metadata][user_id]"] = str(user["id"])
        fields["subscription_data[metadata][plan]"] = plan
        fields["subscription_data[metadata][interval]"] = interval
    session = _stripe_post("/v1/checkout/sessions", fields)
    url = session.get("url") or ""
    if not url.startswith("https://"):
        raise RuntimeError("payment provider returned no checkout url")
    return url


def cancel_subscription(user: dict) -> str:
    """Cancel at period end. Returns 'canceling' or 'downgraded'
    (a paid plan with no provider subscription — e.g. granted by
    hand — simply ends). Caller checks entitlement first."""
    row = _row(user["id"])
    sub_id = row["stripe_subscription_id"] if row is not None else None
    if sub_id and os.environ.get("STRIPE_SECRET_KEY"):
        _stripe_post(f"/v1/subscriptions/{urllib.parse.quote(sub_id)}",
                     {"cancel_at_period_end": "true"})
        _set_plan(user["id"], status="canceling")
        return "canceling"
    _set_plan(user["id"], plan="free", status="inactive", expires=None,
              subscription_id=None, interval=None)
    return "downgraded"


# ---------- webhook ----------

def verify_webhook(payload: bytes, signature_header: str,
                   secret: str | None = None, tolerance: int = 300) -> bool:
    secret = secret if secret is not None else os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if not secret or not signature_header:
        return False
    parts = {}
    for piece in signature_header.split(","):
        if "=" in piece:
            k, v = piece.split("=", 1)
            parts.setdefault(k.strip(), []).append(v.strip())
    try:
        stamp = int(parts["t"][0])
    except (KeyError, IndexError, ValueError):
        return False
    if abs(time.time() - stamp) > tolerance:
        return False
    signed = f"{stamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, v) for v in parts.get("v1", []))


def _set_plan(user_id, plan=None, status=None, expires="keep",
              customer_id="keep", subscription_id="keep",
              interval="keep", add_extra_seconds=0):
    sets, values = [], []
    if plan is not None:
        sets.append("plan = ?"); values.append(plan)
    if status is not None:
        sets.append("plan_status = ?"); values.append(status)
    if expires != "keep":
        sets.append("plan_expires_at = ?"); values.append(expires)
    if customer_id != "keep":
        sets.append("stripe_customer_id = ?"); values.append(customer_id)
    if subscription_id != "keep":
        sets.append("stripe_subscription_id = ?"); values.append(subscription_id)
    if interval != "keep":
        sets.append("billing_interval = ?"); values.append(interval)
    if add_extra_seconds:
        sets.append("extra_talk_seconds = extra_talk_seconds + ?")
        values.append(int(add_extra_seconds))
    if not sets:
        return
    conn = db.connect()
    try:
        conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?",
                     (*values, user_id))
        conn.commit()
    finally:
        conn.close()


def _user_id_for(obj: dict):
    meta = obj.get("metadata") or {}
    for candidate in (meta.get("user_id"), obj.get("client_reference_id")):
        try:
            return int(candidate)
        except (TypeError, ValueError):
            pass
    customer = obj.get("customer")
    if customer:
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT id FROM users WHERE stripe_customer_id = ?",
                (customer,)).fetchone()
            return row["id"] if row else None
        finally:
            conn.close()
    return None


def _stamp(epoch):
    try:
        return datetime.fromtimestamp(int(epoch), timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        return None


def apply_webhook_event(event: dict) -> str:
    """Apply one verified event. Idempotent by event id; unknown
    types are recorded and ignored. Returns a short outcome."""
    event_id = str(event.get("id") or "")
    kind = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}
    conn = db.connect()
    try:
        if event_id:
            cur = conn.execute(
                "INSERT OR IGNORE INTO billing_events (id, type) VALUES (?, ?)",
                (event_id, kind))
            conn.commit()
            if cur.rowcount == 0:
                return "duplicate"
    finally:
        conn.close()
    user_id = _user_id_for(obj)
    if user_id is None:
        return "no-user"
    meta = obj.get("metadata") or {}
    plan = meta.get("plan") if meta.get("plan") in ("plus", "legacy") else "plus"
    interval = meta.get("interval") if meta.get("interval") in ("month", "year") else "month"
    if kind == "checkout.session.completed":
        if obj.get("payment_status") not in (None, "paid", "no_payment_required"):
            return "unpaid"
        if meta.get("plan") == "extra":
            _set_plan(user_id, customer_id=obj.get("customer"),
                      add_extra_seconds=EXTRA_MINUTES * 60)
            return "extra"
        days = 372 if interval == "year" else 32
        expires = (datetime.now(timezone.utc) + timedelta(days=days)).strftime(
            "%Y-%m-%d %H:%M:%S")
        _set_plan(user_id, plan=plan, status="active", expires=expires,
                  customer_id=obj.get("customer"),
                  subscription_id=obj.get("subscription"),
                  interval=interval)
        return plan
    if kind in ("customer.subscription.updated",
                "customer.subscription.created"):
        status = obj.get("status") or ""
        if status in ("active", "trialing", "past_due"):
            _set_plan(user_id, plan=plan,
                      status="canceling" if obj.get("cancel_at_period_end") else "active",
                      expires=_stamp(obj.get("current_period_end")),
                      customer_id=obj.get("customer"),
                      subscription_id=obj.get("id"), interval=interval)
            return plan
        _set_plan(user_id, plan="free", status="inactive", expires=None,
                  interval=None)
        return "free"
    if kind == "customer.subscription.deleted":
        _set_plan(user_id, plan="free", status="inactive", expires=None,
                  subscription_id=None, interval=None)
        return "free"
    if kind == "invoice.paid":
        expires = None
        lines = ((obj.get("lines") or {}).get("data") or [])
        if lines:
            expires = _stamp(((lines[0].get("period") or {}).get("end")))
        row = _row(user_id)
        current = row["plan"] if row is not None and row["plan"] in ("plus", "legacy") else plan
        _set_plan(user_id, plan=current, status="active",
                  expires=expires or "keep",
                  customer_id=obj.get("customer"),
                  subscription_id=obj.get("subscription"))
        return current
    return "ignored"
