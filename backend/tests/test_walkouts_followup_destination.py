"""
STORE-F01 / D161 / UXP-26 -- walkout follow-up destination + Not known details.

One rule (routers/walkouts.allowed_followup_modes): a walkout with no phone can
only get an In person follow-up; call / WhatsApp / SMS / email are refused by
create AND update until a phone is added (email is refused for every walkout:
there is no email address to send to); adding the phone later allows the
schedule once; clearing the phone while such a round is open is refused.
Details the visitor did not give may be recorded as NOT KNOWN; a missing field
or an invented value is still refused. No message is sent by any of this.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_walkouts import patched_walkouts, _full_payload  # noqa: E402,F401


def _repo():
    from api.routers import walkouts as wm

    return wm._walkout_repo()


def _fu(rnd, mode):
    return {"round": rnd, "scheduled_date": "2026-12-08", "scheduled_time": "10:00", "mode": mode}


def _no_phone(client, headers):
    r = client.post("/api/v1/walkouts", json=_full_payload(mobile=""), headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize("mode", ["WHATSAPP", "CALL", "SMS", "EMAIL"])
def test_no_phone_refuses_remote_followup(client, auth_headers, patched_walkouts, mode):
    wo = _no_phone(client, auth_headers)
    r = client.post(f"/api/v1/walkouts/{wo['walkout_id']}/followups", json=_fu(1, mode), headers=auth_headers)
    assert r.status_code == 422, r.text
    assert "In person" in r.json()["detail"]
    stored = _repo().find_by_walkout_id(wo["walkout_id"])
    assert not stored.get("followups")


def test_no_phone_in_person_followup_allowed(client, auth_headers, patched_walkouts):
    wo = _no_phone(client, auth_headers)
    assert wo["allowed_followup_modes"] == ["IN-PERSON"]
    r = client.post(f"/api/v1/walkouts/{wo['walkout_id']}/followups", json=_fu(1, "IN-PERSON"), headers=auth_headers)
    assert r.status_code == 201, r.text
    assert r.json()["followups"][0]["mode"] == "IN-PERSON"


def test_no_phone_policy_suggests_in_person(client, auth_headers, patched_walkouts):
    wo = _no_phone(client, auth_headers)
    assert wo["policy_suggestion"]["suggested_fu_channel"] == "IN-PERSON"
    # control: same reason with a phone keeps the reason-driven channel
    r = client.post("/api/v1/walkouts", json=_full_payload(), headers=auth_headers)
    assert r.json()["policy_suggestion"]["suggested_fu_channel"] == "WHATSAPP"


def test_update_route_refuses_switch_to_whatsapp_without_phone(client, auth_headers, patched_walkouts):
    wo = _no_phone(client, auth_headers)
    wid = wo["walkout_id"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "IN-PERSON"), headers=auth_headers).status_code == 201
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"mode": "WHATSAPP"}, headers=auth_headers)
    assert r.status_code == 422, r.text
    stored = _repo().find_by_walkout_id(wid)
    assert stored["followups"][0]["mode"] == "IN-PERSON"
    # notes-only edit and closing still work
    assert client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"notes": "ask at counter"}, headers=auth_headers).status_code == 200


def test_legacy_unusable_round_can_be_closed_not_rescheduled(client, auth_headers, patched_walkouts):
    """A pre-fix PENDING WhatsApp round on a no-phone walkout: closing it is
    allowed (truthful exit), rescheduling it as-is is refused."""
    wo = _no_phone(client, auth_headers)
    wid = wo["walkout_id"]
    repo = _repo()
    repo.append_followup(wid, {"round": 1, "mode": "WHATSAPP", "status": "PENDING", "scheduled_date": None})
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"scheduled_date": "2026-12-09"}, headers=auth_headers)
    assert r.status_code == 422, r.text
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"status": "NOT REQUIRED"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"status": "PENDING"}, headers=auth_headers)
    assert r.status_code == 422, r.text


def test_adding_phone_later_allows_schedule_once(client, auth_headers, patched_walkouts):
    wo = _no_phone(client, auth_headers)
    wid = wo["walkout_id"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "WHATSAPP"), headers=auth_headers).status_code == 422
    r = client.patch(f"/api/v1/walkouts/{wid}", json={"mobile": "9876501234"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert "WHATSAPP" in r.json()["allowed_followup_modes"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "WHATSAPP"), headers=auth_headers).status_code == 201
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "WHATSAPP"), headers=auth_headers).status_code == 409
    stored = _repo().find_by_walkout_id(wid)
    assert [f["mode"] for f in stored["followups"]] == ["WHATSAPP"]


def test_clearing_phone_refused_while_phone_round_open(client, auth_headers, patched_walkouts):
    r = client.post("/api/v1/walkouts", json=_full_payload(), headers=auth_headers)
    wid = r.json()["walkout_id"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "WHATSAPP"), headers=auth_headers).status_code == 201
    r = client.patch(f"/api/v1/walkouts/{wid}", json={"mobile": ""}, headers=auth_headers)
    assert r.status_code == 409, r.text
    assert _repo().find_by_walkout_id(wid)["mobile"] == "9473457157"
    # after switching the round to In person the number can be removed
    assert client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"mode": "IN-PERSON"}, headers=auth_headers).status_code == 200
    assert client.patch(f"/api/v1/walkouts/{wid}", json={"mobile": ""}, headers=auth_headers).status_code == 200


def test_phone_walkout_keeps_every_mode(client, auth_headers, patched_walkouts):
    r = client.post("/api/v1/walkouts", json=_full_payload(), headers=auth_headers)
    wid = r.json()["walkout_id"]
    assert r.json()["allowed_followup_modes"] == ["CALL", "WHATSAPP", "SMS", "IN-PERSON"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "WHATSAPP"), headers=auth_headers).status_code == 201
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(2, "CALL"), headers=auth_headers).status_code == 201


def test_email_never_offered_or_accepted_even_with_phone(client, auth_headers, patched_walkouts):
    """A walkout has no email address and the outbound passes none, so an
    EMAIL round could never be delivered. Refused on create and on update."""
    r = client.post("/api/v1/walkouts", json=_full_payload(), headers=auth_headers)
    wid = r.json()["walkout_id"]
    assert "EMAIL" not in r.json()["allowed_followup_modes"]
    r = client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "EMAIL"), headers=auth_headers)
    assert r.status_code == 422, r.text
    assert "no email address" in r.json()["detail"]
    assert not _repo().find_by_walkout_id(wid).get("followups")
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "CALL"), headers=auth_headers).status_code == 201
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"mode": "EMAIL"}, headers=auth_headers)
    assert r.status_code == 422, r.text
    assert _repo().find_by_walkout_id(wid)["followups"][0]["mode"] == "CALL"


def test_legacy_email_round_can_be_closed_not_rescheduled(client, auth_headers, patched_walkouts):
    r = client.post("/api/v1/walkouts", json=_full_payload(), headers=auth_headers)
    wid = r.json()["walkout_id"]
    _repo().append_followup(wid, {"round": 1, "mode": "EMAIL", "status": "PENDING", "scheduled_date": None})
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"scheduled_date": "2026-12-09"}, headers=auth_headers)
    assert r.status_code == 422, r.text
    assert client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"notes": "no email on file"}, headers=auth_headers).status_code == 200
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"status": "NOT REQUIRED"}, headers=auth_headers)
    assert r.status_code == 200, r.text


NOT_KNOWN_FIELDS = [
    "age_group", "gender", "product_interested", "has_prescription",
    "displayed_price_range", "required_price_range", "purchase_planned_in",
]


def test_not_known_details_accepted_and_stored(client, auth_headers, patched_walkouts):
    payload = _full_payload(mobile="", **{f: "NOT KNOWN" for f in NOT_KNOWN_FIELDS})
    r = client.post("/api/v1/walkouts", json=payload, headers=auth_headers)
    assert r.status_code == 201, r.text
    stored = _repo().find_by_walkout_id(r.json()["walkout_id"])
    assert all(stored[f] == "NOT KNOWN" for f in NOT_KNOWN_FIELDS)


@pytest.mark.parametrize("field", NOT_KNOWN_FIELDS)
def test_required_detail_still_required(client, auth_headers, patched_walkouts, field):
    payload = _full_payload()
    payload.pop(field)
    assert client.post("/api/v1/walkouts", json=payload, headers=auth_headers).status_code == 422
    assert client.post("/api/v1/walkouts", json=_full_payload(**{field: "UNKNOWNISH"}), headers=auth_headers).status_code == 422


def test_reason_has_no_not_known(client, auth_headers, patched_walkouts):
    """The walkout reason is the staff member's own record, not a visitor detail."""
    r = client.post("/api/v1/walkouts", json=_full_payload(primary_walkout_reason="NOT KNOWN"), headers=auth_headers)
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Residual pass (r3 review + pre-Codex check)
# ---------------------------------------------------------------------------


def test_mode_change_checked_even_when_closing(client, auth_headers, patched_walkouts):
    """A PATCH that sets a closing status together with an unreachable mode is
    refused: no 'DONE via WhatsApp' on a walkout with no phone."""
    wo = _no_phone(client, auth_headers)
    wid = wo["walkout_id"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "IN-PERSON"), headers=auth_headers).status_code == 201
    r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"status": "DONE", "mode": "WHATSAPP"}, headers=auth_headers)
    assert r.status_code == 422, r.text
    fu = _repo().find_by_walkout_id(wid)["followups"][0]
    assert (fu["mode"], fu["status"]) == ("IN-PERSON", "PENDING")
    # control: closing as DONE in person still works
    assert client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"status": "DONE"}, headers=auth_headers).status_code == 200


def test_closed_round_cannot_switch_to_unreachable_mode(client, auth_headers, patched_walkouts):
    wo = _no_phone(client, auth_headers)
    wid = wo["walkout_id"]
    assert client.post(f"/api/v1/walkouts/{wid}/followups", json=_fu(1, "IN-PERSON"), headers=auth_headers).status_code == 201
    assert client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"status": "NOT REQUIRED"}, headers=auth_headers).status_code == 200
    for mode in ("EMAIL", "WHATSAPP"):
        r = client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"mode": mode}, headers=auth_headers)
        assert r.status_code == 422, r.text
    fu = _repo().find_by_walkout_id(wid)["followups"][0]
    assert (fu["mode"], fu["status"]) == ("IN-PERSON", "NOT REQUIRED")
    # notes on the closed round still editable
    assert client.patch(f"/api/v1/walkouts/{wid}/followups/1", json={"notes": "left town"}, headers=auth_headers).status_code == 200


def test_fu_due_segment_uses_only_the_walkouts_own_phone(monkeypatch):
    """A walkout whose phone was removed keeps its customer link; the
    follow-ups-due segment must NOT fall back to the customer's number, so a
    reminder rule or a campaign on that segment queues no message (the
    In person round still becomes a staff task)."""
    import asyncio as _asyncio

    from api.services import campaign_segments as seg
    from api.services import reminder_rail as rail
    from tests.ist_business_day import business_day
    from tests.test_reminder_rail_e6 import _FakeColl, _FakeDB, _cust, _patch_send, _rule

    today = business_day()
    # C1: legacy pending WhatsApp round; C2: In person round. Both walkouts
    # had their phone removed but kept the customer link.
    def _wo(wid, cid, mode):
        return {
            "walkout_id": wid, "store_id": "BV-PUN-01", "deleted_at": None,
            "customer_id": cid, "customer_name": f"Cust {cid}", "mobile": None,
            "followups": [{"round": 1, "mode": mode, "status": "PENDING", "scheduled_date": today}],
        }

    def _db():
        return _FakeDB({
            "customers": _FakeColl([_cust("C1", mobile="9000000001"), _cust("C2", mobile="9000000002")]),
            "walkouts": _FakeColl([_wo("WO-NP-1", "C1", "WHATSAPP"), _wo("WO-NP-2", "C2", "IN-PERSON")]),
            "follow_ups": _FakeColl(), "comms_ledger": _FakeColl(),
            "notification_logs": _FakeColl(), "tasks": _FakeColl(),
        })

    db = _db()
    rows = seg.resolve_segment(db, "fu_due_today", store_id="BV-PUN-01")
    wrows = [r for r in rows if (r.get("variables") or {}).get("source") == "walkout"]
    assert len(wrows) == 2 and all(r["phone"] == "" for r in wrows)

    rec = _patch_send(monkeypatch, db)
    rule = _rule(rule_type="fu_due_today", segment_key="fu_due_today", template_id="ANNUAL_CHECKUP_REMINDER")
    res = _asyncio.run(rail.evaluate_rule(db, rule, dry_run=False))
    assert rec.calls == [] and res["queued"] == 0
    assert res["skipped_no_phone"] == 1 and res["tasks_created"] == 1

    # campaign door: same segment, nothing queued, the row is skipped no_phone
    import api.routers.marketing as mk
    from api.services.campaign_dispatch import fan_out_campaign

    db2 = _db()
    monkeypatch.setattr(mk, "is_opted_out", lambda cid, d: False)
    monkeypatch.setattr(rail, "check_frequency_cap", lambda *a, **k: True)
    sent = []

    async def _send(**kw):
        sent.append(kw)
        return {"notification_id": "N", "persisted": True}

    out = _asyncio.run(fan_out_campaign(
        db2, {"campaign_id": "CMP-WO", "segment_key": "fu_due_today", "store_id": "BV-PUN-01",
              "template_id": "T", "channels": ["WHATSAPP"]},
        send_store_id="BV-PUN-01", triggered_by="test", send_notification=_send,
    ))
    assert sent == []
    assert {r["customer_id"]: r.get("reason") for r in out["results"]} == {"C1": "no_phone", "C2": "no_phone"}


def test_overdue_email_round_is_task_only():
    from api.routers import walkouts as wm
    from api.services import campaign_segments as seg

    assert "EMAIL" not in wm._MESSAGE_FU_MODES
    assert {"WHATSAPP", "SMS"} <= wm._MESSAGE_FU_MODES
    # one rule for both doors (overdue job + fu_due_today segment)
    assert wm._MESSAGE_FU_MODES is seg.WALKOUT_MESSAGE_FU_MODES


def test_fu_due_segment_email_round_on_phone_walkout_is_task_only(monkeypatch):
    """D167 on the reminder-rule door: a legacy PENDING EMAIL round on a walkout
    that HAS a phone becomes a staff task, and nothing is sent to that phone
    (generic follow_ups are untouched; this is walkout rows only)."""
    import asyncio as _asyncio

    from api.services import campaign_segments as seg
    from api.services import reminder_rail as rail
    from tests.ist_business_day import business_day
    from tests.test_reminder_rail_e6 import _FakeColl, _FakeDB, _cust, _patch_send, _rule

    today = business_day()
    db = _FakeDB({
        "customers": _FakeColl([_cust("C9", mobile="9000000009")]),
        "walkouts": _FakeColl([{
            "walkout_id": "WO-EM-1", "store_id": "BV-PUN-01", "deleted_at": None,
            "customer_id": "C9", "customer_name": "Cust C9", "mobile": "9000000009",
            "followups": [{"round": 1, "mode": "EMAIL", "status": "PENDING", "scheduled_date": today}],
        }]),
        "follow_ups": _FakeColl(), "comms_ledger": _FakeColl(),
        "notification_logs": _FakeColl(), "tasks": _FakeColl(),
    })
    rows = [r for r in seg.resolve_segment(db, "fu_due_today", store_id="BV-PUN-01")
            if (r.get("variables") or {}).get("source") == "walkout"]
    assert len(rows) == 1 and rows[0]["phone"] == "9000000009"
    assert rows[0]["variables"]["requested_mode"] == "EMAIL"

    rec = _patch_send(monkeypatch, db)
    rule = _rule(rule_type="fu_due_today", segment_key="fu_due_today", template_id="ANNUAL_CHECKUP_REMINDER")
    res = _asyncio.run(rail.evaluate_rule(db, rule, dry_run=False))
    assert rec.calls == [] and res["queued"] == 0
    assert res["tasks_created"] == 1
