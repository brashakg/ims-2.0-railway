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
