"""Residual p3f2 (DELIVERY-WA-WORDING on the station path): the in-app row a
ready-for-pickup notify writes says 'sent' only when the WhatsApp was SENT.
With dispatch off (SIMULATED), no phone or a provider failure, it says the
customer was NOT messaged. No emoji / non-ASCII (Windows cp1252)."""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")


class _Coll:
    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(doc)


class _DB:
    is_connected = True

    def __init__(self):
        self.notifications = _Coll()

    def get_collection(self, name):
        return self.notifications if name == "notifications" else _Coll()


@pytest.mark.parametrize("wa, phone", [("SENT", "919876500001"), ("SIMULATED", "919876500001"),
                                       ("FAILED", "919876500001"), ("no_phone", None)])
def test_the_in_app_row_says_sent_only_for_a_sent_whatsapp(monkeypatch, wa, phone):
    from agents import providers
    from api.routers.workshop import lens

    async def _send(*a, **kw):
        return providers.DispatchResult(ok=wa != "FAILED", status=wa, provider_id=None, channel="whatsapp")

    db = _DB()
    monkeypatch.setattr(providers, "send_whatsapp", _send)
    monkeypatch.setattr(lens, "get_db", lambda: db)
    monkeypatch.setattr(lens, "get_workshop_repository", lambda: None)
    job = {"job_id": "J-1", "job_number": "WS-1", "store_id": "S1", "customer_phone": phone}

    out = asyncio.run(lens._perform_ready_notify(job, "u-1"))

    assert out["whatsapp_status"] == wa
    [row] = db.notifications.docs
    text = (row["title"] + " " + row["message"]).lower()
    if wa == "SENT":
        assert row["title"] == "Pickup notification sent" and "WHATSAPP" in row["channels"]
    else:
        assert "not sent" in text and "not messaged" in text and "notified" not in text
        assert row["channels"] == ["IN_APP"]
