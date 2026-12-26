"""Shared test setup.

The production free plan is small (1 Twin, 10 talk minutes total,
1 family member, 10 memories — app/billing.py). Most suites test
other behaviour with several clones/connections/memories, so the
test environment raises the free caps; tests/test_billing.py sets
the production values explicitly and pins the defaults.
"""
import os
os.environ.setdefault("TWINVISIT_AUDIO_WATERMARK", "0")
os.environ.setdefault("TWINVISIT_LOCAL_BRAIN", "0")
os.environ.setdefault("TWINVISIT_BRAIN_ENV", "0")  # no live owner key in tests  # no model in tests; prod defaults on
for _h in ("GEMINI", "GROQ", "OPENROUTER"):  # no live brain helpers in tests
    os.environ.setdefault(f"TWINVISIT_{_h}_HELPER", "0")
os.environ.setdefault("TWINVISIT_CONSENT_CHECK", "off")  # no recognizer in tests
os.environ.setdefault("TWINVISIT_SERVER_WATERMARK", "0")  # fake video bytes in tests
import pytest


@pytest.fixture(autouse=True)
def _generous_free_plan(monkeypatch):
    monkeypatch.setenv("TWINVISIT_FREE_MAX_CLONES", "5")
    monkeypatch.setenv("TWINVISIT_FREE_TALK_SECONDS", "86400")
    monkeypatch.setenv("TWINVISIT_FREE_MAX_FAMILY", "50")
    monkeypatch.setenv("TWINVISIT_FREE_MAX_MEMORIES", "1000")
    for key in ("STRIPE_SECRET_KEY", "STRIPE_PRICE_ID",
                "STRIPE_WEBHOOK_SECRET", "TWINVISIT_OWNER_EMAILS"):
        monkeypatch.delenv(key, raising=False)
