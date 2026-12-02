"""F-1411-D: ApprovalEngine.pending_count answered 0 when its read failed --
the false-zero class (a badge saying nothing waits while requests wait). A
failed read is now UNKNOWN (None) on a lenient engine and raises on a strict
one; a later successful read gives the true count."""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import mongomock
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.services.approvals import ApprovalEngine  # noqa: E402


class _Flaky:
    """A real (mongomock) database whose approval reads can be made to fail."""

    def __init__(self):
        self.db = mongomock.MongoClient().db
        self.down = False

    def get_collection(self, name):
        coll = self.db.get_collection(name)
        if name != ApprovalEngine.COLLECTION or not self.down:
            return coll

        class _Down:
            def __getattr__(self, attr):
                if attr == "find":
                    def _fail(*a, **k):
                        raise RuntimeError("approval store read failed")
                    return _fail
                return getattr(coll, attr)

        return _Down()


def _seed(flaky, n):
    now = datetime.now(timezone.utc)
    flaky.db.get_collection(ApprovalEngine.COLLECTION).insert_many([
        {"request_id": f"APR-{i}", "action_type": "petty_cash", "status": "REQUESTED",
         "requested_by": f"u{i}", "store_id": "S1", "amount": 100,
         "created_at": now, "expires_at": now + timedelta(hours=1)}
        for i in range(n)])


def test_a_failed_read_is_unknown_never_zero_and_recovers():
    flaky = _Flaky()
    _seed(flaky, 2)
    eng = ApprovalEngine(db=flaky)
    assert eng.pending_count(["ADMIN"], ["S1"]) == 2
    flaky.down = True
    assert eng.pending_count(["ADMIN"], ["S1"]) is None  # was 0
    flaky.down = False
    assert eng.pending_count(["ADMIN"], ["S1"]) == 2


def test_no_database_is_unknown_and_a_strict_engine_raises():
    assert ApprovalEngine(db=None).pending_count(["ADMIN"]) is None  # was 0
    flaky = _Flaky()
    flaky.down = True
    with pytest.raises(RuntimeError):
        ApprovalEngine(db=flaky, strict=True).pending_count(["ADMIN"], ["S1"])


def test_a_lenient_list_is_unchanged():
    """The lenient list keeps its old answer (no rows) -- only the count,
    which has no 'could not read' shape of its own, says unknown."""
    flaky = _Flaky()
    _seed(flaky, 1)
    flaky.down = True
    assert ApprovalEngine(db=flaky).list_inbox(["ADMIN"], ["S1"], status="REQUESTED") == []


def test_a_really_empty_inbox_counts_zero():
    assert ApprovalEngine(db=_Flaky()).pending_count(["ADMIN"], ["S1"]) == 0


# ---------------------------------------------------------------------------
# The topbar bell (/notifications), which carries the approval_request
# notifications ApprovalEngine._notify_approvers writes: a failed read is a
# 503, never 200 {unread_count: 0} or an empty list (Codex review of #1444).
# ---------------------------------------------------------------------------


def _bell(monkeypatch, coll):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.routers import notifications
    from api.routers.auth import get_current_user

    app = FastAPI()
    app.include_router(notifications.router, prefix="/notifications")

    async def _user():
        return {"user_id": "U-ADMIN", "roles": ["ADMIN"]}

    app.dependency_overrides[get_current_user] = _user
    monkeypatch.setattr(notifications, "_coll", lambda: coll)
    return TestClient(app)


def _bell_db():
    coll = mongomock.MongoClient().db.get_collection("notifications")
    coll.insert_many([
        {"notification_id": f"N{i}", "user_id": "U-ADMIN", "status": "PENDING",
         "type": "approval_request", "created_at": datetime(2026, 11, 30, 9, i)}
        for i in range(3)])
    return coll


class _DeadColl:
    def find(self, *_a, **_k):
        raise RuntimeError("server selection timeout")

    count_documents = find


@pytest.mark.parametrize("coll", [_DeadColl(), None], ids=["read_fails", "db_down"])
def test_bell_read_failure_is_unknown_not_zero(monkeypatch, coll):
    client = _bell(monkeypatch, coll)
    assert client.get("/notifications/unread-count").status_code == 503
    assert client.get("/notifications", params={"limit": 20}).status_code == 503


def test_bell_healthy_read_gives_the_true_count(monkeypatch):
    client = _bell(monkeypatch, _bell_db())
    assert client.get("/notifications/unread-count").json() == {"unread_count": 3}
    body = client.get("/notifications", params={"limit": 20}).json()
    assert body["unread_count"] == 3 and len(body["notifications"]) == 3
