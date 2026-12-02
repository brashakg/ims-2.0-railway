"""F-1433-C: a correction whose audit is still owed never dead-ends the
employee's own check-in / check-out.

The !7 (#1433) verifier's case C (claude-verify/PR-1433-5d06fa77.md, N1): staff
checks in; a manager PUTs a note while the audit insert is refused (D84: 503,
the row keeps its audit_pending marker); the staff member's Check Out then
answered 409 "changed or removed meanwhile. Reload and try again" for good,
because the check-out compare-and-set requires no marker and nothing settled
it. Mark and PUT already settle first (_settle_or_503); check-in, check-out
and check-out-by-id now do the same: the owed ATTENDANCE_EDIT row is written
once, then the stamp lands. If the audit store is still down the answer is
the precise existing 503, never the misleading 409, and nothing is stamped.

Two databases, the same code:
``memory``  mongomock collections carrying the production unique indexes.
``real``    a genuine pymongo database on a loopback mongod. CI runs it on its
            mongo service (27017); on a PC give it a port and a scratch name:
            ``CI=1 IMS_TEST_MONGO_PORT=27084 IMS_TEST_MONGO_DB=<scratch name>``.
            The test empties and then leaves its two collections
            (attendance_f1433c, audit_logs_f1433c) for inspection; it never
            drops the database. Never set MONGODB_URL for this.
Both use the REAL AttendanceRepository and the REAL AuditRepository (hash
chain, unique log_id) through the real app (main.py, JWT, RBAC). The audit
fault is injected on the audit collection's insert_one, as the verifier did.
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("JWT_SECRET_KEY", "test")
os.environ.setdefault("ENVIRONMENT", "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock  # noqa: E402
import pymongo  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

from api.routers import hr, hr_self_service  # noqa: E402
from database.repositories.audit_repository import AuditRepository  # noqa: E402
from database.repositories.hr_repository import AttendanceRepository  # noqa: E402
from tests.test_attendance_b20 import USERS  # noqa: E402
from tests.test_hr_attendance_fix import _headers  # noqa: E402

REAL_HOST = "127.0.0.1"
REAL_PORT = os.environ.get("IMS_TEST_MONGO_PORT") or ("27017" if os.environ.get("CI") else "")
REAL_DB = os.environ.get("IMS_TEST_MONGO_DB") or "ims_test_f1433c"
_CLIENT_OPTIONS = {"serverSelectionTimeoutMS": 2000}

OWED_503 = (
    "An earlier correction to this day is not yet in the audit log, "
    "so this change was not saved. Try again in a minute."
)
D84_503 = "Attendance saved, but its record was not written. Press Save again."
STALE_409 = "This attendance record was changed or removed meanwhile. Reload and try again."
GEO = {"store_id": "S1"}


def _db(kind):
    if kind == "memory":
        return mongomock.MongoClient().db
    if not REAL_PORT:
        pytest.skip("no native Mongo port (set IMS_TEST_MONGO_PORT); CI runs this")
    client = pymongo.MongoClient(REAL_HOST, int(REAL_PORT), **_CLIENT_OPTIONS)
    client.admin.command("ping")
    assert client.address[0] == REAL_HOST  # loopback only
    db = client[REAL_DB]
    assert db.name == REAL_DB
    return db


@pytest.fixture(params=["memory", "real"])
def rig(request, monkeypatch):
    from api.main import app

    db = _db(request.param)
    att = db.get_collection("attendance_f1433c")
    aud = db.get_collection("audit_logs_f1433c")
    att.delete_many({})
    aud.delete_many({})
    att.create_index([("employee_id", 1), ("date", 1)], unique=True)
    aud.create_index("log_id", unique=True, sparse=True)
    audit_repo = AuditRepository(aud)
    monkeypatch.setattr(hr, "get_attendance_repository", lambda: AttendanceRepository(att))
    monkeypatch.setattr(hr, "get_audit_repository", lambda: audit_repo)
    monkeypatch.setattr(hr, "get_user_repository", lambda: USERS)
    monkeypatch.setattr(hr, "_store_coords", lambda sid: {"lat": None, "lng": None, "radius_m": None})
    monkeypatch.setattr(hr, "_resolve_employee_shift", lambda eid, sid: None)

    class _Db:
        def get_collection(self, name):
            return att

    monkeypatch.setattr(hr_self_service, "_get_db", lambda: _Db())
    return TestClient(app, raise_server_exceptions=False), att, aud


def _staff():
    return _headers(["SALES_STAFF"], user_id="emp-a", store_id="S1")


def _mgr():
    return _headers(["STORE_MANAGER"], user_id="mgr-1", store_id="S1")


def _edits(aud):
    return list(aud.find({"action": "ATTENDANCE_EDIT"}))




class _AuditFault:
    """Toggle a fault on the audit collection's insert_one: 'refused' raises
    before the insert, 'lost_ack' lets it land then raises."""

    def __init__(self, monkeypatch, aud):
        self.mode = None
        real_insert = aud.insert_one

        def insert_one(*a, **kw):
            if self.mode == "refused":
                raise AutoReconnect("injected: audit insert refused")
            out = real_insert(*a, **kw)
            if self.mode == "lost_ack":
                raise AutoReconnect("injected: audit insert landed, acknowledgement lost")
            return out

        monkeypatch.setattr(aud, "insert_one", insert_one)


def _owed_note(c, att, aud, fault, check_in=True):
    """Case C steps 1-2: (staff checked in, or the manager pre-marked the
    day PRESENT); the manager's note landed with its audit still owed (D84
    503, marker kept)."""
    if check_in:
        r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    else:
        r = c.post("/api/v1/hr/attendance/mark", headers=_mgr(), json={
            "employee_id": "emp-a", "store_id": "S1",
            "date": hr.now_ist_naive().date().isoformat(), "status": "PRESENT"})
    assert r.status_code == 200, r.text
    rid = att.find_one({"employee_id": "emp-a"})["attendance_id"]
    fault.mode = "refused"
    r = c.put(f"/api/v1/hr/attendance/{rid}", headers=_mgr(), json={"notes": "late bus"})
    assert r.status_code == 503 and r.json()["detail"] == D84_503, r.text
    row = att.find_one({"_id": rid})
    assert row["notes"] == "late bus" and row.get("audit_pending")
    assert _edits(aud) == []
    return rid


def _check_out(c, door, rid):
    if door == "self":
        return c.post("/api/v1/hr/attendance/check-out", params=GEO, headers=_staff())
    return c.post(f"/api/v1/hr/attendance/{rid}/check-out", headers=_mgr())  # by-id is the manager door


def _one_note_edit(aud):
    edits = _edits(aud)
    assert len(edits) == 1, edits
    assert edits[0]["detail"]["changed_fields"] == ["notes"]
    assert edits[0]["before_state"].get("notes") is None
    assert edits[0]["after_state"]["notes"] == "late bus"


@pytest.mark.parametrize("door", ["self", "by_id"])
@pytest.mark.parametrize("settle_fault", [None, "lost_ack"])
def test_case_c_check_out_settles_the_owed_audit_then_stamps(rig, monkeypatch, door, settle_fault):
    c, att, aud = rig
    fault = _AuditFault(monkeypatch, aud)
    rid = _owed_note(c, att, aud, fault)
    fault.mode = settle_fault  # audit store back (or its ack is lost once)
    r = _check_out(c, door, rid)
    assert r.status_code == 200, r.text  # was 409 STALE_409, for good
    fault.mode = None
    row = att.find_one({"_id": rid})
    assert row.get("check_out") and not row.get("audit_pending")
    assert row["notes"] == "late bus"  # the manager's correction stands
    _one_note_edit(aud)
    # The manager's identical retry (what D84's wording asks) writes nothing more.
    r = c.put(f"/api/v1/hr/attendance/{rid}", headers=_mgr(), json={"notes": "late bus"})
    assert r.status_code == 200, r.text
    _one_note_edit(aud)
    # The employee's identical retry keeps the first stamp.
    r = _check_out(c, door, rid)
    assert r.status_code == 409 and "Already checked out" in r.json()["detail"], r.text
    assert att.find_one({"_id": rid})["check_out"] == row["check_out"]


@pytest.mark.parametrize("door", ["self", "by_id"])
def test_case_c_audit_still_down_is_the_precise_503_and_stamps_nothing(rig, monkeypatch, door):
    c, att, aud = rig
    fault = _AuditFault(monkeypatch, aud)
    rid = _owed_note(c, att, aud, fault)
    before = att.find_one({"_id": rid})
    r = _check_out(c, door, rid)  # audit insert still refused
    assert r.status_code == 503 and r.json()["detail"] == OWED_503, r.text
    assert att.find_one({"_id": rid}) == before  # no stamp, marker kept
    assert _edits(aud) == []
    fault.mode = None
    assert _check_out(c, door, rid).status_code == 200
    _one_note_edit(aud)


def test_case_c_check_in_on_a_pre_marked_day_settles_then_stamps(rig, monkeypatch):
    c, att, aud = rig
    fault = _AuditFault(monkeypatch, aud)
    rid = _owed_note(c, att, aud, fault, check_in=False)
    before = att.find_one({"_id": rid})
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 503 and r.json()["detail"] == OWED_503, r.text
    assert att.find_one({"_id": rid}) == before
    fault.mode = None
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 200 and r.json()["already_checked_in"] is False, r.text
    row = att.find_one({"_id": rid})
    assert row.get("check_in") and not row.get("audit_pending") and row["notes"] == "late bus"
    _one_note_edit(aud)


def test_case_c_two_check_outs_at_once_audit_once_and_stamp_once(rig, monkeypatch):
    """Check-out B read the row (marker owed) before check-out A settled and
    stamped: B settles idempotently (the fixed log_id is already written) and
    its compare-and-set loses -- one audit row, the first stamp kept."""
    c, att, aud = rig
    fault = _AuditFault(monkeypatch, aud)
    rid = _owed_note(c, att, aud, fault)
    fault.mode = None
    find = hr._find_day_row
    state = {"inner": None}

    def a_completes_after_b_reads(repo, emp, store, day):
        row = find(repo, emp, store, day)
        if state["inner"] is None:
            monkeypatch.setattr(hr, "_find_day_row", find)
            state["inner"] = _check_out(c, "self", rid)
        return row

    monkeypatch.setattr(hr, "_find_day_row", a_completes_after_b_reads)
    r = _check_out(c, "self", rid)
    assert state["inner"].status_code == 200, state["inner"].text
    assert r.status_code == 409, r.text
    stamp = state["inner"].json()["checkOutTime"]
    assert att.find_one({"_id": rid})["check_out"] == stamp
    _one_note_edit(aud)
