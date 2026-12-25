"""Billing HTTP routes. The money logic is in billing.py."""
from __future__ import annotations

import json
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth, billing


class CheckoutBody(BaseModel):
    plan: str = Field(default="plus", max_length=20)
    interval: str = Field(default="year", max_length=10)


def build(rate) -> APIRouter:
    """rate is main's limiter, passed in to avoid a circular import."""
    router = APIRouter()

    @router.get("/api/billing/plans")
    def billing_plans():
        return billing.plans_view()


    @router.get("/api/billing/me")
    def billing_me(user: dict = Depends(auth.current_user)):
        return billing.plan_view(user)


    @router.post("/api/billing/checkout")
    def billing_checkout(body: CheckoutBody, request: Request,
                         user: dict = Depends(auth.current_user)):
        rate("billing_checkout_user", str(user["id"]), 10, 3600)
        plan, interval = body.plan.strip().lower(), body.interval.strip().lower()
        if plan == "extra":
            interval = "once"
        if (plan, interval) not in (("plus", "month"), ("plus", "year"),
                                    ("legacy", "month"), ("legacy", "year"),
                                    ("extra", "once")):
            raise HTTPException(status_code=422, detail="Choose Plus, Legacy Family, or extra minutes.")
        if billing.is_exempt(user):
            raise HTTPException(status_code=409, detail="This account is unlimited and is never charged.")
        current = billing.effective_plan(user)
        if plan != "extra" and current == plan:
            raise HTTPException(
                status_code=409,
                detail=f"You already have {billing.PLANS[plan]['name']}.")
        if plan != "extra" and billing.has_subscription(user):
            raise HTTPException(status_code=409, detail="You already have a subscription. Cancel it before choosing another plan.")
        if not os.environ.get("STRIPE_SECRET_KEY") or not billing.price_id(plan, interval):
            # Honest until the owner connects payment keys for this
            # plan: no fake charge, no pretend upgrade.
            raise HTTPException(
                status_code=503,
                detail="Payments opening soon — this plan will open here. "
                       "Your minutes keep working meanwhile.")
        try:
            url = billing.create_checkout_session(user, plan, interval)
        except RuntimeError:
            raise HTTPException(
                status_code=502,
                detail="Payments could not be reached just now. Nothing was charged — please try again.")
        return {"url": url}


    @router.post("/api/billing/cancel")
    def billing_cancel(request: Request, user: dict = Depends(auth.current_user)):
        rate("billing_cancel_user", str(user["id"]), 10, 3600)
        if billing.is_exempt(user):
            raise HTTPException(status_code=409, detail="This account is unlimited and is never charged.")
        if not billing.is_plus(user):
            raise HTTPException(status_code=409, detail="You are on the free plan — nothing to cancel.")
        try:
            outcome = billing.cancel_subscription(user)
        except RuntimeError:
            raise HTTPException(
                status_code=502,
                detail="Payments could not be reached just now. Your plan is unchanged — please try again.")
        return {"ok": True, "outcome": outcome, **billing.plan_view(user)}


    @router.post("/api/billing/webhook")
    async def billing_webhook(request: Request):
        payload = await request.body()
        if not os.environ.get("STRIPE_WEBHOOK_SECRET"):
            raise HTTPException(status_code=503, detail="Payments are not connected yet.")
        if not billing.verify_webhook(payload, request.headers.get("stripe-signature", "")):
            raise HTTPException(status_code=400, detail="Invalid signature.")
        try:
            event = json.loads(payload.decode())
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail="Invalid event.")
        outcome = billing.apply_webhook_event(event)
        if outcome == "no-user":
            # Non-2xx so the provider retries (events can arrive early).
            raise HTTPException(status_code=503, detail="Account not linked yet.")
        return {"ok": True, "outcome": outcome}

    return router
