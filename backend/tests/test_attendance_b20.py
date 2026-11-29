"""Batch b20 (PR #1433): attendance doors + Footfall names.

R13  ordinary staff record their OWN attendance (check-in / check-out are not
     behind the finance-role gate); other employees' records stay manager-only.
R14  re-saving an attendance day without times keeps the stored times; only an
     explicit null clears; a change writes a before/after audit row; a
     check-out before the stored check-in is refused.
R15  POST /attendance/mark writes the store the caller names (validated), the
     employee must belong to it, and a day recorded at another store is
     refused instead of silently moved.
L2-POS-F02  GET /walkouts/walkins/status names every roster row.

Discriminating power (measured by restoring the base files): R13 cases 403 at
the role gate; R14 resave nulls both times and writes no audit row; R15 writes
store S1 and accepts the foreign store / non-member; F02 has no staff_names.
Native-Mongo evidence for the same cases: C:/ims-wt/b20-probe/probe.py.
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("JWT_SECRET_KEY", "test")
os.environ.setdefault("ENVIRONMENT", "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api.routers import hr, hr_self_service, walkouts  # noqa: E402
from tests.test_hr_attendance_fix import (  # noqa: E402
    _FakeAttendanceRepo,
    _FakeAuditRepo,
    _headers,
)

FLOOR = ["OPTOMETRIST", "CASHIER", "SALES_STAFF", "WORKSHOP_STAFF"]


class _Users:
    def __init__(self, users):
        self.users = users

    def find_one(self, filt):
        return next((u for u in self.users if u["user_id"] == filt.get("user_id")), None)

    def find_many(self, filt=None, **kw):
        return list(self.users)


USERS = _Users(
    [
        {"user_id": "emp-a", "store_ids": ["S1"]},
        {"user_id": "emp-ab", "store_ids": ["S1", "S2"]},
    ]
)


def _patch_hr(monkeypatch, att, audit=None, users=USERS):
    monkeypatch.setattr(hr, "get_attendance_repository", lambda: att)
    monkeypatch.setattr(hr, "get_user_repository", lambda: users)
    monkeypatch.setattr(hr, "get_audit_repository", lambda: audit)
    monkeypatch.setattr(hr, "_store_coords", lambda sid: {"lat": None, "lng": None, "radius_m": None})
    monkeypatch.setattr(hr, "_resolve_employee_shift", lambda eid, sid: None)


@pytest.fixture
def hr_client(monkeypatch):
    def make(att, audit=None):
        _patch_hr(monkeypatch, att, audit)
        app = FastAPI()
        app.include_router(hr.router, prefix="/hr")
        app.include_router(hr_self_service.router, prefix="/hr")
        return TestClient(app)

    return make


# --------------------------------------------------------------------------- R13


@pytest.mark.parametrize("role", FLOOR)
def test_r13_floor_staff_check_in_and_out_through_the_real_app(monkeypatch, role):
    """Mounted exactly as production (main.py gates + RBAC middleware)."""
    from api.main import app

    att = _FakeAttendanceRepo([])
    _patch_hr(monkeypatch, att)
    c = TestClient(app)
    h = _headers([role], user_id=f"u-{role}", store_id="S1")
    ci = c.post("/api/v1/hr/attendance/check-in", params={"store_id": "S1"}, headers=h)
    assert ci.status_code == 200, ci.text
    co = c.post("/api/v1/hr/attendance/check-out", params={"store_id": "S1"}, headers=h)
    assert co.status_code == 200, co.text
    (row,) = att.find_many({"employee_id": f"u-{role}"})
    assert row["check_in"] and row["check_out"] and row["store_id"] == "S1"


def test_r13_staff_still_cannot_touch_other_records(monkeypatch):
    from api.main import app

    _patch_hr(monkeypatch, _FakeAttendanceRepo([]))
    c = TestClient(app)
    h = _headers(["SALES_STAFF"], user_id="u-s", store_id="S1")
    assert c.post("/api/v1/hr/attendance/mark", json={"employee_id": "emp-a", "date": "2026-11-02", "status": "ABSENT"}, headers=h).status_code == 403
    assert c.get("/api/v1/hr/attendance", headers=h).status_code == 403
    assert c.post("/api/v1/hr/attendance/x/check-out", headers=h).status_code == 403
    # and cannot clock in at a store they do not belong to
    assert c.post("/api/v1/hr/attendance/check-in", params={"store_id": "S2"}, headers=h).status_code == 403


# --------------------------------------------------------------------------- R14


def test_r14_resave_without_times_keeps_them_and_null_clears(hr_client):
    att, audit = _FakeAttendanceRepo([]), _FakeAuditRepo()
    c = hr_client(att, audit)
    base = {"employee_id": "emp-a", "date": "2026-11-03"}
    r = c.post("/hr/attendance/mark", headers=_headers(), json={**base, "status": "PRESENT", "check_in": "2026-11-03T10:00:00", "check_out": "2026-11-03T18:00:00"})
    assert r.status_code == 200, r.text
    r = c.post("/hr/attendance/mark", headers=_headers(), json={**base, "status": "PRESENT"})
    assert r.status_code == 200
    (row,) = att.find_many({})
    assert row["check_in"].startswith("2026-11-03T10:00") and row["check_out"].startswith("2026-11-03T18:00")
    assert audit.rows == []  # nothing changed -> nothing to audit

    r = c.post("/hr/attendance/mark", headers=_headers(), json={**base, "status": "HALF_DAY", "check_out": None})
    assert r.status_code == 200
    (row,) = att.find_many({})
    assert row["check_out"] is None and row["check_in"].startswith("2026-11-03T10:00")
    (a,) = audit.rows
    assert a["action"] == "ATTENDANCE_EDIT"
    assert set(a["detail"]["changed_fields"]) == {"status", "check_out"}
    assert a["before_state"]["check_out"].startswith("2026-11-03T18:00")


def test_r14_checkout_before_stored_checkin_refused(hr_client):
    att = _FakeAttendanceRepo([])
    c = hr_client(att)
    base = {"employee_id": "emp-a", "date": "2026-11-03"}
    c.post("/hr/attendance/mark", headers=_headers(), json={**base, "status": "PRESENT", "check_in": "2026-11-03T10:00:00"})
    r = c.post("/hr/attendance/mark", headers=_headers(), json={**base, "status": "PRESENT", "check_out": "2026-11-03T09:00:00"})
    assert r.status_code == 422
    assert "after check_in" in r.json()["detail"]


# --------------------------------------------------------------------------- R15


def test_r15_mark_writes_the_named_store(hr_client):
    att = _FakeAttendanceRepo([])
    c = hr_client(att)
    r = c.post("/hr/attendance/mark", headers=_headers(["ADMIN"], store_id="S1"), json={"employee_id": "emp-ab", "date": "2026-11-02", "status": "PRESENT", "store_id": "S2"})
    assert r.status_code == 200, r.text
    (row,) = att.find_many({})
    assert row["store_id"] == "S2"


def test_r15_foreign_store_and_non_member_refused(hr_client):
    att = _FakeAttendanceRepo([])
    c = hr_client(att)
    sm = _headers(["STORE_MANAGER"], store_id="S1")
    assert c.post("/hr/attendance/mark", headers=sm, json={"employee_id": "emp-ab", "date": "2026-11-02", "status": "PRESENT", "store_id": "S2"}).status_code == 403
    r = c.post("/hr/attendance/mark", headers=_headers(["ADMIN"]), json={"employee_id": "emp-a", "date": "2026-11-02", "status": "PRESENT", "store_id": "S2"})
    assert r.status_code == 422
    assert att.find_many({}) == []


def test_r15_day_recorded_at_other_store_not_moved(hr_client):
    att = _FakeAttendanceRepo([{"attendance_id": "x1", "employee_id": "emp-ab", "date": "2026-11-02", "store_id": "S1", "status": "PRESENT", "check_in": "2026-11-02T10:00:00+05:30"}])
    c = hr_client(att)
    r = c.post("/hr/attendance/mark", headers=_headers(["ADMIN"]), json={"employee_id": "emp-ab", "date": "2026-11-02", "status": "ABSENT", "store_id": "S2"})
    assert r.status_code == 409
    row = att.find_one({"attendance_id": "x1"})
    assert row["store_id"] == "S1" and row["status"] == "PRESENT"


# --------------------------------------------------------------------- L2-POS-F02


class _Coll:
    def __init__(self, docs):
        self.docs = docs

    def find(self, filt=None, projection=None):
        ids = set()
        for clause in (filt or {}).get("$or", []):
            for k, v in clause.items():
                ids |= {(k, i) for i in v["$in"]}
        return [d for d in self.docs if any((k, d.get(k)) in ids for k in ("user_id", "id"))]


class _DB:
    def __init__(self, users):
        self.users = _Coll(users)

    def get_collection(self, name):
        return self.users if name == "users" else _Coll([])


def test_f02_status_names_zero_activity_staff(monkeypatch):
    new = {"user_id": "5b0f7f0a-new", "full_name": "New Sales Person", "roles": ["SALES_STAFF"], "store_ids": ["S1"], "is_active": True}

    class _Roster:
        def find_by_store(self, store_id, active_only=True):
            return [new]

    monkeypatch.setattr(walkouts, "get_user_repository", lambda: _Roster())
    monkeypatch.setattr(walkouts, "get_walkin_counter_repository", lambda: None)
    monkeypatch.setattr(walkouts, "get_db", lambda: _DB([new]))
    app = FastAPI()
    app.include_router(walkouts.router, prefix="/walkouts")
    r = TestClient(app).get("/walkouts/walkins/status", headers=_headers(["STORE_MANAGER"], store_id="S1"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["staff_missing"] == ["5b0f7f0a-new"]
    assert body["staff_names"] == {"5b0f7f0a-new": "New Sales Person"}


# ------------------------------------------- #1433 Codex round 1 (real repository)
#
# These run the REAL AttendanceRepository over a mongomock collection that
# carries the production unique (employee_id, date) index, through the real
# app (main.py handlers, JWT, RBAC). Faults are injected on the collection the
# way Codex did on native PyMongo: AutoReconnect from insert_one / update_one /
# find_one / find, plus a "landed, acknowledgement lost" variant.
# Discriminating power (measured by restoring the round-0 head's hr.py,
# hr_self_service.py, hr_repository.py, main.py): every 503 case answered 200
# with no row / an unchanged row and a false audit row; the legacy-date today
# read was null; the no-shop day was adopted into S1.

from datetime import datetime as _dt  # noqa: E402

import mongomock  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

from database.repositories.hr_repository import AttendanceRepository  # noqa: E402

DAY = "2026-11-05"


@pytest.fixture
def real(monkeypatch):
    from api.main import app

    coll = mongomock.MongoClient().db.attendance
    coll.create_index([("employee_id", 1), ("date", 1)], unique=True)
    audit = _FakeAuditRepo()
    _patch_hr(monkeypatch, AttendanceRepository(coll), audit)

    class _Db:
        def get_collection(self, name):
            return coll

    monkeypatch.setattr(hr_self_service, "_get_db", lambda: _Db())
    return TestClient(app, raise_server_exceptions=False), coll, audit


def _boom(*a, **kw):
    raise AutoReconnect("injected attendance failure")


def _lost_ack(method):
    def run(*a, **kw):
        method(*a, **kw)
        raise AutoReconnect("write landed, acknowledgement lost")

    return run


def _admin():
    return _headers(["ADMIN"], user_id="adm", store_id="S1")


GEO = {"store_id": "S1"}


def _seed(c):
    r = c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "PRESENT", "check_in": DAY + "T10:00:00+05:30"})
    assert r.status_code == 200, r.text


def test_codex_failed_mark_and_put_are_503_with_no_audit(real, monkeypatch):
    c, coll, audit = real
    _seed(c)
    before = coll.find_one({"employee_id": "emp-a"})
    monkeypatch.setattr(coll, "update_one", _boom)
    r = c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "ABSENT"})
    assert r.status_code == 503, r.text
    r2 = c.put(f"/api/v1/hr/attendance/{before['attendance_id']}", headers=_admin(), json={"status": "ABSENT"})
    assert r2.status_code == 503, r2.text
    assert coll.find_one({"employee_id": "emp-a"}) == before
    assert audit.rows == []  # no audit of a change that never landed


def test_codex_mark_lost_ack_is_reconciled_and_audited_once(real, monkeypatch):
    c, coll, audit = real
    _seed(c)
    upd = coll.update_one
    monkeypatch.setattr(coll, "update_one", _lost_ack(upd))
    body = {"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "HALF_DAY"}
    assert c.post("/api/v1/hr/attendance/mark", headers=_admin(), json=body).status_code == 200
    monkeypatch.setattr(coll, "update_one", upd)
    assert c.post("/api/v1/hr/attendance/mark", headers=_admin(), json=body).status_code == 200  # identical retry
    assert coll.find_one({"employee_id": "emp-a"})["status"] == "HALF_DAY"
    assert [a["detail"]["changed_fields"] for a in audit.rows] == [["status"]]


def test_codex_self_check_in_and_out_failures_are_503(real, monkeypatch):
    c, coll, _ = real
    h = _headers(["CASHIER"], user_id="u-cash", store_id="S1")
    ins = coll.insert_one
    monkeypatch.setattr(coll, "insert_one", _boom)
    assert c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=h).status_code == 503
    assert coll.count_documents({"employee_id": "u-cash"}) == 0
    # landed but unacknowledged: success, one row, and a retry keeps the time
    monkeypatch.setattr(coll, "insert_one", _lost_ack(ins))
    assert c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=h).status_code == 200
    monkeypatch.setattr(coll, "insert_one", ins)
    first = coll.find_one({"employee_id": "u-cash"})
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=h)
    assert r.json()["already_checked_in"] is True
    assert coll.count_documents({"employee_id": "u-cash"}) == 1
    assert coll.find_one({"employee_id": "u-cash"})["check_in"] == first["check_in"]
    upd = coll.update_one
    monkeypatch.setattr(coll, "update_one", _boom)
    assert c.post("/api/v1/hr/attendance/check-out", params=GEO, headers=h).status_code == 503
    assert c.post(f"/api/v1/hr/attendance/{first['attendance_id']}/check-out", headers=_admin()).status_code == 503
    assert coll.find_one({"employee_id": "u-cash"}).get("check_out") is None
    monkeypatch.setattr(coll, "update_one", upd)
    assert c.post("/api/v1/hr/attendance/check-out", params=GEO, headers=h).status_code == 200
    assert coll.find_one({"employee_id": "u-cash"})["check_out"]


def test_codex_own_read_failure_is_503_not_an_empty_day(real, monkeypatch):
    c, coll, _ = real
    h = _headers(["SALES_STAFF"], user_id="u-s", store_id="S1")
    assert c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=h).status_code == 200
    monkeypatch.setattr(coll, "find_one", _boom)
    r = c.get("/api/v1/hr/me/attendance", headers=h)
    assert r.status_code == 503, r.text
    monkeypatch.setattr(coll, "find", _boom)
    g = c.get("/api/v1/hr/attendance/grid", params={"month": DAY[:7], "store_id": "S1"}, headers=_admin())
    assert g.status_code == 503, g.text


def test_codex_legacy_datetime_day_is_today(real):
    from api.utils.ist import now_ist

    c, coll, _ = real
    today = now_ist().date().isoformat()
    coll.insert_one({"_id": "L1", "attendance_id": "L1", "employee_id": "u-w", "store_id": "S1", "date": _dt.fromisoformat(today), "status": "PRESENT", "check_in": today + "T04:30:00+05:30"})
    h = _headers(["WORKSHOP_STAFF"], user_id="u-w", store_id="S1")
    body = c.get("/api/v1/hr/me/attendance", headers=h).json()
    assert body["today"]["check_in"] == today + "T04:30:00+05:30"
    assert body["days"][today] == "P" and body["summary"]["present"] == 1
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=h)
    assert r.json()["already_checked_in"] is True
    assert coll.count_documents({"employee_id": "u-w"}) == 1


def test_d48_store_less_day_is_not_adopted_and_shows_read_only(real):
    c, coll, audit = real
    coll.insert_one({"_id": "N1", "attendance_id": "N1", "employee_id": "emp-a", "date": DAY, "status": "PRESENT"})
    sm = _headers(["STORE_MANAGER"], user_id="sm", store_id="S1")
    g = c.get("/api/v1/hr/attendance/grid", params={"month": DAY[:7], "store_id": "S1"}, headers=sm).json()
    (emp,) = [e for e in g["employees"] if e["employee_id"] == "emp-a"]
    assert emp["no_shop_days"] == ["5"] and "5" not in emp["days"]
    body = {"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "ABSENT"}
    r = c.post("/api/v1/hr/attendance/mark", headers=sm, json=body)
    assert r.status_code == 409 and "Shop not recorded" in r.json()["detail"]
    assert coll.find_one({"_id": "N1"}).get("store_id") is None and audit.rows == []
    r = c.post("/api/v1/hr/attendance/mark", headers=sm, json={**body, "assign_store_id": "S1"})
    assert r.status_code == 200, r.text
    assert coll.find_one({"_id": "N1"})["store_id"] == "S1"


# --------------------------------------------------------------------------- no repository
# #1433 internal review: in production an unreachable Mongo at boot leaves the
# seeded connection disconnected, so get_attendance_repository() is None. Every
# attendance writer used to skip the write and still answer 200 "recorded",
# and the own read answered an empty day ("You haven't checked in today").


@pytest.fixture
def prod_db_down(monkeypatch):
    """The real production path: Railway marker set, real Mongo disconnected,
    the real get_attendance_repository / _get_db (no lambda override)."""
    from api.main import app
    from database import connection

    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    # As after a failed boot connect: no handle, not connected (CI has a live
    # Mongo, so the session's handle must be hidden for this test only).
    monkeypatch.setattr(connection.db, "_connected", False)
    monkeypatch.setattr(connection.db, "_db", None)
    monkeypatch.setattr(connection.db, "connect", lambda *a, **kw: False)
    assert hr.get_attendance_repository() is None
    assert hr_self_service._get_db() is None
    return TestClient(app, raise_server_exceptions=False)


def test_no_repository_writers_and_own_read_are_503_not_recorded(prod_db_down):
    c = prod_db_down
    staff = _headers(["SALES_STAFF"], user_id="u-s", store_id="S1")
    calls = [
        c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "ABSENT"}),
        c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=staff),
        c.post("/api/v1/hr/attendance/check-out", params=GEO, headers=staff),
        c.post("/api/v1/hr/attendance/att-1/check-out", headers=_admin()),
        c.put("/api/v1/hr/attendance/att-1", headers=_admin(), json={"status": "ABSENT"}),
        c.get("/api/v1/hr/me/attendance", headers=staff),
    ]
    assert [r.status_code for r in calls] == [503] * len(calls), [r.text for r in calls]
    assert not any("recorded" in r.text or "marked" in r.text for r in calls)


def test_no_repository_readers_are_503_not_empty_reports(prod_db_down):
    """#1433 Codex round 2: the manager readers of the same attendance data
    answered 200 with an empty list / zero totals / 0 LWP days."""
    c = prod_db_down
    sm = _headers(["STORE_MANAGER"], user_id="sm", store_id="S1")
    month = {"store_id": "S1", "month": DAY[:7]}
    calls = [
        c.get("/api/v1/hr/attendance", params={"store_id": "S1"}, headers=sm),
        c.get("/api/v1/hr/attendance/grid", params=month, headers=sm),
        c.get("/api/v1/hr/attendance/summary", params=month, headers=sm),
        c.get("/api/v1/hr/attendance/late-marks", params=month, headers=sm),
        c.get("/api/v1/hr/reports/lwp", params={"store_id": "S1", "year": 2026, "month": 11}, headers=sm),
        c.get("/api/v1/reports/hr/attendance", params={"store_id": "S1", "year": 2026, "month": 11}, headers=_admin()),
    ]
    assert [r.status_code for r in calls] == [503] * len(calls), [r.text for r in calls]


# --------------------------------------------------------------------------- D48, every writer
# #1433 Codex round 2: the no-shop rule held on POST /mark only. A self
# check-in wrote the selected shop onto a no-shop day; PUT and by-id check-out
# corrected it with no shop named (validate_store_access(None) falls back to
# the caller's own shop).


def _noshop(coll, rid, emp, day, **extra):
    coll.insert_one({"_id": rid, "attendance_id": rid, "employee_id": emp, "date": day, "status": "PRESENT", **extra})


def test_d48_self_check_in_never_attributes_a_no_shop_day(real):
    from api.utils.ist import now_ist

    c, coll, audit = real
    today = now_ist().date().isoformat()
    _noshop(coll, "F1", "u-s", today, check_in=today + "T08:30:00+05:30")
    _noshop(coll, "F2", "u-c", today)  # pre-marked PRESENT, no times (an ABSENT day is refused: review r4)
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_headers(["SALES_STAFF"], user_id="u-s", store_id="S1"))
    assert r.status_code == 200 and r.json()["already_checked_in"] is True
    row = coll.find_one({"_id": "F1"})
    assert row.get("store_id") is None and row["check_in"] == today + "T08:30:00+05:30"
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_headers(["CASHIER"], user_id="u-c", store_id="S1"))
    assert r.status_code == 200, r.text
    row = coll.find_one({"_id": "F2"})
    assert row.get("store_id") is None and row["check_in"]
    assert coll.count_documents({}) == 2  # no second row for either day


def test_d48_put_and_by_id_checkout_need_the_shop_named(real):
    c, coll, audit = real
    _noshop(coll, "N2", "emp-a", DAY, check_in=DAY + "T10:00:00+05:30")
    sm = _headers(["STORE_MANAGER"], user_id="sm", store_id="S1")
    before = coll.find_one({"_id": "N2"})
    r = c.put("/api/v1/hr/attendance/N2", headers=sm, json={"status": "ABSENT"})
    assert r.status_code == 409 and "Shop not recorded" in r.json()["detail"]
    r = c.post("/api/v1/hr/attendance/N2/check-out", headers=sm)
    assert r.status_code == 409 and "Shop not recorded" in r.json()["detail"]
    assert coll.find_one({"_id": "N2"}) == before and audit.rows == []
    # a shop the manager does not run, or the employee does not work at, is refused
    assert c.put("/api/v1/hr/attendance/N2", headers=sm, json={"status": "ABSENT", "assign_store_id": "S2"}).status_code == 403
    assert coll.find_one({"_id": "N2"}) == before
    # explicit attribution: corrected and audited with the shop it was given
    r = c.put("/api/v1/hr/attendance/N2", headers=sm, json={"status": "ABSENT", "assign_store_id": "S1"})
    assert r.status_code == 200, r.text
    row = coll.find_one({"_id": "N2"})
    assert row["store_id"] == "S1" and row["status"] == "ABSENT"
    assert sorted(audit.rows[-1]["detail"]["changed_fields"]) == ["status", "store_id"]
    # once it has a shop, PUT cannot move it to another
    adm = _admin()
    assert c.put("/api/v1/hr/attendance/N2", headers=adm, json={"status": "PRESENT", "assign_store_id": "S2"}).status_code == 409
    assert coll.find_one({"_id": "N2"})["store_id"] == "S1"


def test_report_roster_and_leave_read_failures_are_503(real, monkeypatch):
    """A failed users / leaves read used to become "No employees" / 0 LWP."""
    from database.repositories.user_repository import UserRepository

    c, coll, _ = real
    users = mongomock.MongoClient().db.users
    users.insert_one({"user_id": "emp-a", "store_ids": ["S1"], "is_active": True})
    leaves = mongomock.MongoClient().db.leaves
    monkeypatch.setattr(hr, "get_user_repository", lambda: UserRepository(users))
    monkeypatch.setattr(hr, "get_leave_repository", lambda: UserRepository(leaves))
    sm = _headers(["STORE_MANAGER"], user_id="sm", store_id="S1")
    month = {"store_id": "S1", "month": DAY[:7]}
    lwp = {"store_id": "S1", "year": 2026, "month": 11}
    ok = c.get("/api/v1/hr/attendance/grid", params=month, headers=sm)
    assert ok.status_code == 200 and [e["employee_id"] for e in ok.json()["employees"]] == ["emp-a"]
    assert c.get("/api/v1/hr/reports/lwp", params=lwp, headers=sm).status_code == 200
    monkeypatch.setattr(leaves, "find", _boom)
    assert c.get("/api/v1/hr/reports/lwp", params=lwp, headers=sm).status_code == 503
    monkeypatch.setattr(users, "find", _boom)
    for path, params in [("grid", month), ("summary", month)]:
        assert c.get(f"/api/v1/hr/attendance/{path}", params=params, headers=sm).status_code == 503
    assert c.get("/api/v1/hr/reports/lwp", params=lwp, headers=sm).status_code == 503


def test_self_check_out_never_lands_before_the_recorded_check_in(real):
    from api.utils.ist import now_ist

    c, coll, _ = real
    today = now_ist().date().isoformat()
    later = today + "T23:59:59+05:30"  # a manager-entered time later than now
    coll.insert_one({"_id": "L9", "attendance_id": "L9", "employee_id": "u-o", "store_id": "S1", "date": today, "status": "PRESENT", "check_in": later})
    r = c.post("/api/v1/hr/attendance/check-out", params=GEO, headers=_headers(["OPTOMETRIST"], user_id="u-o", store_id="S1"))
    assert r.status_code == 409, r.text
    assert coll.find_one({"_id": "L9"}).get("check_out") is None


def test_put_lost_ack_then_identical_retry_audits_once(real, monkeypatch):
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    upd = coll.update_one
    monkeypatch.setattr(coll, "update_one", _lost_ack(upd))
    r = c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"})
    assert r.status_code == 200, r.text
    monkeypatch.setattr(coll, "update_one", upd)
    r = c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"})
    assert r.status_code == 200 and r.json()["changed_fields"] == []
    assert coll.find_one({"employee_id": "emp-a"})["status"] == "HALF_DAY"
    assert [a["detail"]["changed_fields"] for a in audit.rows] == [["status"]]


def _lost_ack_and_read(coll, monkeypatch):
    """The write lands, its acknowledgement is lost AND the reconcile read-back
    fails too (primary still down): the request is a 503."""
    upd, find = coll.update_one, coll.find_one
    state = {"reads": 0}

    def update_one(*a, **kw):
        upd(*a, **kw)
        state["reads"] = 1
        raise AutoReconnect("write landed, acknowledgement lost")

    def find_one(*a, **kw):
        if state["reads"]:
            state["reads"] -= 1
            raise AutoReconnect("read-back failed too")
        return find(*a, **kw)

    monkeypatch.setattr(coll, "update_one", update_one)
    monkeypatch.setattr(coll, "find_one", find_one)
    return lambda: (monkeypatch.setattr(coll, "update_one", upd), monkeypatch.setattr(coll, "find_one", find))


@pytest.mark.parametrize("door", ["put", "mark"])
def test_landed_correction_with_lost_ack_and_failed_readback_is_audited_on_retry(real, monkeypatch, door):
    """Reviewers 2026-11-16: the correction landed but the reply was 503, so the
    manager retries the identical correction. The retry changes nothing, yet the
    ATTENDANCE_EDIT the landed correction owes must be written -- exactly once,
    with the true before-state."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]

    def send():
        if door == "put":
            return c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"})
        return c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "HALF_DAY"})

    restore = _lost_ack_and_read(coll, monkeypatch)
    assert send().status_code == 503
    restore()
    assert coll.find_one({"_id": rid})["status"] == "HALF_DAY"  # it landed
    assert audit.rows == []
    for _ in range(2):  # identical retry, then once more
        assert send().status_code == 200
    rows = [a for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]
    assert [a["detail"]["changed_fields"] for a in rows] == [["status"]]
    assert rows[0]["before_state"]["status"] == "PRESENT"
    assert rows[0]["after_state"]["status"] == "HALF_DAY"
    assert rows[0]["user_id"] == "adm"
    assert not coll.find_one({"_id": rid}).get("audit_pending")


def test_pending_audit_is_not_duplicated_when_marker_clear_fails(real, monkeypatch):
    """The owed audit landed but clearing the row's marker failed: the next
    touch must not write a second audit row (the audit id is fixed)."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    upd = coll.update_one
    calls = {"n": 0}

    def update_one(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # 1 = the correction, 2 = clearing the marker
            raise AutoReconnect("marker clear failed")
        return upd(*a, **kw)

    monkeypatch.setattr(coll, "update_one", update_one)
    assert c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"}).status_code == 200
    monkeypatch.setattr(coll, "update_one", upd)
    assert coll.find_one({"_id": rid}).get("audit_pending")
    assert c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"}).status_code == 200
    assert [a["detail"]["changed_fields"] for a in audit.rows] == [["status"]]
    assert not coll.find_one({"_id": rid}).get("audit_pending")


# Reviewers 2026-11-16 (round 4): the owed-audit marker must never be lost.
# Discriminating power (measured by restoring ca0e48a1's hr.py): the second
# correction answered 200 and overwrote marker M1, so PRESENT->HALF_DAY was
# never audited; a concurrent correction's marker was wiped by the first
# request's unconditional clear; a correction overwrote a marker that landed
# between its read and its write.


def _correct(c, door, rid, status):
    if door == "put":
        return c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": status})
    return c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": status})


@pytest.mark.parametrize("door", ["put", "mark"])
def test_unsettled_audit_blocks_next_correction_until_recorded(real, monkeypatch, door):
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    create = audit.create
    monkeypatch.setattr(audit, "create", lambda row: None)  # audit store failing (fail-soft None)
    assert _correct(c, door, rid, "HALF_DAY").status_code == 503  # D84: saved, audit owed
    m1 = coll.find_one({"_id": rid})["audit_pending"]
    r = _correct(c, door, rid, "ABSENT")  # audit still failing
    assert r.status_code == 503, r.text
    row = coll.find_one({"_id": rid})
    assert row["status"] == "HALF_DAY" and row["audit_pending"] == m1  # M1 kept
    monkeypatch.setattr(audit, "create", create)  # audit store recovers
    assert _correct(c, door, rid, "ABSENT").status_code == 200
    edits = [(a["before_state"]["status"], a["after_state"]["status"]) for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]
    assert edits == [("PRESENT", "HALF_DAY"), ("HALF_DAY", "ABSENT")]
    assert all(a["user_id"] == "adm" for a in audit.rows)
    assert not coll.find_one({"_id": rid}).get("audit_pending")


def test_settling_never_clears_another_requests_marker(real, monkeypatch):
    """A's audit lands, and meanwhile B's correction (with marker MB) lands on
    the row: A's marker clear must leave MB in place."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    create = audit.create
    mb = {"log_id": "ATTEDIT-B", "changed": ["status"], "before": {"status": "HALF_DAY"}, "user_id": "mgr-b", "full_name": "B"}

    def create_then_b_lands(row):
        out = create(row)
        coll.update_one({"_id": rid}, {"$set": {"status": "ABSENT", "audit_pending": mb}})
        return out

    monkeypatch.setattr(audit, "create", create_then_b_lands)
    assert _correct(c, "put", rid, "HALF_DAY").status_code == 200
    assert coll.find_one({"_id": rid})["audit_pending"] == mb


@pytest.mark.parametrize("door", ["put", "mark"])
def test_correction_never_overwrites_a_marker_that_landed_meanwhile(real, monkeypatch, door):
    """B's correction (marker MB) lands between A's read and A's write: A is
    refused (409) and MB survives for its audit."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    mb = {"log_id": "ATTEDIT-B", "changed": ["status"], "before": {"status": "PRESENT"}, "user_id": "mgr-b", "full_name": "B"}
    orig = hr._pending_attendance_audit

    def pending_then_b_lands(*a, **kw):
        coll.update_one({"_id": rid}, {"$set": {"status": "ABSENT", "audit_pending": mb}})
        return orig(*a, **kw)

    monkeypatch.setattr(hr, "_pending_attendance_audit", pending_then_b_lands)
    r = _correct(c, door, rid, "HALF_DAY")
    assert r.status_code == 409, r.text
    row = coll.find_one({"_id": rid})
    assert row["status"] == "ABSENT" and row["audit_pending"] == mb


# D84 (lead, 2026-11-16): a correction whose audit row could not be written
# answers 503 "Attendance saved, but its record was not written. Press Save
# again." (never 200); the identical retry writes the audit row once and
# settles the row's marker. Discriminating power (measured by restoring
# 8c8d436a's hr.py): both doors answered 200 with the marker left on the row.

_D84 = "Attendance saved, but its record was not written. Press Save again."


@pytest.mark.parametrize("door", ["put", "mark"])
@pytest.mark.parametrize("fault", ["refused", "landed_ack_lost"])
def test_d84_failed_audit_insert_is_503_and_identical_retry_audits_once(real, monkeypatch, door, fault):
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    create = audit.create

    def failing(row):
        if fault == "landed_ack_lost":
            create(row)
            raise AutoReconnect("audit insert landed, acknowledgement lost")
        return None  # AuditRepository.create is fail-soft: None = not written

    monkeypatch.setattr(audit, "create", failing)
    r = _correct(c, door, rid, "HALF_DAY")
    assert r.status_code == 503, r.text
    assert r.json().get("detail") == _D84 or _D84 in r.text
    row = coll.find_one({"_id": rid})
    assert row["status"] == "HALF_DAY" and row.get("audit_pending")  # saved, audit owed
    monkeypatch.setattr(audit, "create", create)  # audit store back
    r2 = _correct(c, door, rid, "HALF_DAY")  # staff press Save again
    assert r2.status_code == 200, r2.text
    edits = [(a["before_state"]["status"], a["after_state"]["status"]) for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]
    assert edits == [("PRESENT", "HALF_DAY")]  # exactly one row
    assert not coll.find_one({"_id": rid}).get("audit_pending")
    assert _correct(c, door, rid, "HALF_DAY").status_code == 200  # third press: still one
    assert len([a for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]) == 1


# ------------------------------------------------- Codex PR-1433 round 3 (R3-A/B/C)


@pytest.mark.parametrize("door", ["put", "mark"])
def test_r3a_missing_audit_repository_keeps_the_obligation(real, monkeypatch, door):
    """R3-A: the audit repository disappears right after the correction lands.
    Never 200 with the audit forgotten: 503 (D84 wording), marker kept, and the
    healthy retry -- by another manager -- writes ONE row in the original
    actor's name."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    monkeypatch.setattr(hr, "get_audit_repository", lambda: None)
    r = _correct(c, door, rid, "HALF_DAY")
    assert r.status_code == 503, r.text
    assert _D84 in r.text
    row = coll.find_one({"_id": rid})
    assert row["status"] == "HALF_DAY" and row["audit_pending"]["user_id"] == "adm"
    monkeypatch.setattr(hr, "get_audit_repository", lambda: audit)
    other = _headers(["STORE_MANAGER"], user_id="mgr-2", store_id="S1")
    if door == "put":
        r2 = c.put(f"/api/v1/hr/attendance/{rid}", headers=other, json={"status": "HALF_DAY"})
    else:
        r2 = c.post("/api/v1/hr/attendance/mark", headers=other, json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "HALF_DAY"})
    assert r2.status_code == 200, r2.text
    edits = [a for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]
    assert [(a["user_id"], a["before_state"]["status"], a["after_state"]["status"]) for a in edits] == [("adm", "PRESENT", "HALF_DAY")]
    assert not coll.find_one({"_id": rid}).get("audit_pending")


@pytest.mark.parametrize("door", ["put", "mark"])
def test_r3b_overlapping_identical_retry_whose_audit_the_other_wrote_is_saved(real, monkeypatch, door):
    """R3-B: two identical retries settle the same owed audit. The one whose
    existence check missed and whose insert is refused (the other wrote the
    fixed log_id first) confirms the row by its id: 200, one row -- not a
    spurious 503."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    create = audit.create
    monkeypatch.setattr(audit, "create", lambda row: None)
    assert _correct(c, door, rid, "HALF_DAY").status_code == 503  # audit owed
    find = audit.find_by_id
    seen = {"n": 0}

    def find_misses_once(log_id):
        seen["n"] += 1
        return None if seen["n"] == 1 else find(log_id)

    def other_request_wins(row):
        create(dict(row))  # the overlapping request's insert landed first
        return None  # ours: refused on the duplicate log_id

    monkeypatch.setattr(audit, "find_by_id", find_misses_once)
    monkeypatch.setattr(audit, "create", other_request_wins)
    r = _correct(c, door, rid, "HALF_DAY")
    assert r.status_code == 200, r.text
    assert len([a for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]) == 1
    assert not coll.find_one({"_id": rid}).get("audit_pending")


@pytest.mark.parametrize("door", ["put", "mark"])
def test_r3c_correction_over_a_change_made_after_its_read_is_refused(real, monkeypatch, door):
    """R3-C: manager 1 reads PRESENT; manager 2's HALF_DAY correction completes
    in between; manager 1's ABSENT must not land with an audit row claiming
    PRESENT -> ABSENT. It is a 409 and the stored day keeps HALF_DAY."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    settle = hr._settle_or_503

    def other_manager_completes_first(repo, row):
        settle(repo, row)
        coll.update_one({"_id": rid}, {"$set": {"status": "HALF_DAY"}})

    monkeypatch.setattr(hr, "_settle_or_503", other_manager_completes_first)
    r = _correct(c, door, rid, "ABSENT")
    assert r.status_code == 409, r.text
    assert coll.find_one({"_id": rid})["status"] == "HALF_DAY"
    assert [a for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"] == []
    monkeypatch.setattr(hr, "_settle_or_503", settle)
    assert _correct(c, door, rid, "ABSENT").status_code == 200  # reload + save again
    edits = [(a["before_state"]["status"], a["after_state"]["status"]) for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]
    assert edits == [("HALF_DAY", "ABSENT")]


def test_r3c_mark_that_loses_the_first_write_race_is_refused_not_overwritten(real, monkeypatch):
    """R3-C (reviewer must-fix): no row yet; the staff check-in (10:00) and a
    manager's first mark (ABSENT, no times) both read 'no row'. The check-in
    inserts first. The mark's insert then hits the unique index; it must not
    patch the winner's row (that wiped check_in and changed PRESENT -> ABSENT
    with no ATTENDANCE_EDIT row). It is a 409 and the check-in is kept; the
    reloaded mark then goes through the audited existing-row branch."""
    c, coll, audit = real
    find = hr._find_day_row
    calls = {"n": 0}

    def check_in_lands_between_read_and_insert(repo, emp, store, day):
        calls["n"] += 1
        if calls["n"] == 1:
            coll.insert_one({"_id": "ci-1", "attendance_id": "ci-1", "employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "PRESENT", "check_in": DAY + "T04:30:00+00:00"})
            return None
        return find(repo, emp, store, day)

    monkeypatch.setattr(hr, "_find_day_row", check_in_lands_between_read_and_insert)
    r = c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "ABSENT"})
    assert r.status_code == 409, r.text
    row = coll.find_one({"_id": "ci-1"})
    assert row["status"] == "PRESENT" and row["check_in"] == DAY + "T04:30:00+00:00"
    assert coll.count_documents({"employee_id": "emp-a"}) == 1
    assert [a for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"] == []
    r = c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": DAY, "status": "ABSENT"})
    assert r.status_code == 200, r.text
    row = coll.find_one({"_id": "ci-1"})
    assert row["status"] == "ABSENT" and row["check_in"] == DAY + "T04:30:00+00:00"
    edits = [(a["before_state"]["status"], a["after_state"]["status"]) for a in audit.rows if a["action"] == "ATTENDANCE_EDIT"]
    assert edits == [("PRESENT", "ABSENT")]


# ------------------------------------------------- reviewer round 4 must-fix
# Ordinary staff could undo a manager's audited ABSENT / LWP / LEAVE by
# pressing check-in again: the repeat tap rewrote status to PRESENT with no
# ATTENDANCE_EDIT row (marked_by still named the manager). Discriminating
# power: on head 1dec5634 the repeat tap answers 200 and the stored row is
# PRESENT; the race case stores PRESENT over the manager's HALF_DAY.


def _today():
    return hr.now_ist_naive().date().isoformat()


def _staff():
    return _headers(["SALES_STAFF"], user_id="emp-a", store_id="S1")


def _mgr_mark(c, status):
    return c.post("/api/v1/hr/attendance/mark", headers=_admin(), json={"employee_id": "emp-a", "store_id": "S1", "date": _today(), "status": status})


@pytest.mark.parametrize("status", ["ABSENT", "LWP", "LEAVE"])
def test_repeat_check_in_never_undoes_a_managers_correction(real, status):
    c, coll, audit = real
    assert c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff()).status_code == 200
    assert _mgr_mark(c, status).status_code == 200
    row_before = coll.find_one({"employee_id": "emp-a"})
    audits_before = list(audit.rows)
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 200 and r.json()["already_checked_in"] is True
    row = coll.find_one({"employee_id": "emp-a"})
    assert row["status"] == status and row == row_before  # the tap writes nothing
    assert audit.rows == audits_before


@pytest.mark.parametrize("status", ["ABSENT", "LWP", "LEAVE"])
def test_first_check_in_over_a_managers_mark_is_refused(real, status):
    """No check-in yet but the manager already recorded the day: the staff tap
    may not silently turn it PRESENT (no audit row); the manager corrects it."""
    c, coll, audit = real
    assert _mgr_mark(c, status).status_code == 200
    row_before = coll.find_one({"employee_id": "emp-a"})
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 409, r.text
    assert coll.find_one({"employee_id": "emp-a"}) == row_before


def test_check_in_racing_a_manager_correction_never_overwrites_it(real, monkeypatch):
    """A manager PRESENT row with no times; the staff check-in reads it, the
    manager's HALF_DAY lands, then the check-in write: it is a 409, the
    manager's HALF_DAY stands."""
    c, coll, audit = real
    assert _mgr_mark(c, "PRESENT").status_code == 200
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    find = hr._find_day_row

    def manager_lands_after_read(repo, emp, store, day):
        row = find(repo, emp, store, day)
        coll.update_one({"_id": rid}, {"$set": {"status": "HALF_DAY"}})
        return row

    monkeypatch.setattr(hr, "_find_day_row", manager_lands_after_read)
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 409, r.text
    row = coll.find_one({"_id": rid})
    assert row["status"] == "HALF_DAY" and not row.get("check_in")


def test_check_out_racing_a_manager_correction_never_overwrites_it(real, monkeypatch):
    c, coll, audit = real
    assert c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff()).status_code == 200
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    find = hr._find_day_row

    def manager_lands_after_read(repo, emp, store, day):
        row = find(repo, emp, store, day)
        coll.update_one({"_id": rid}, {"$set": {"status": "ABSENT"}})
        return row

    monkeypatch.setattr(hr, "_find_day_row", manager_lands_after_read)
    r = c.post("/api/v1/hr/attendance/check-out", params=GEO, headers=_staff())
    assert r.status_code == 409, r.text
    row = coll.find_one({"_id": rid})
    assert row["status"] == "ABSENT" and not row.get("check_out")


def test_put_over_a_concurrent_change_to_another_field_is_refused(real, monkeypatch):
    """Reviewer minor: manager 1 PUTs status while manager 2's check_in change
    lands after manager 1's read; the audit snapshot would show the old
    check_in. The correction is a 409 instead, and the reloaded save is
    audited against the true stored row."""
    c, coll, audit = real
    _seed(c)
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    settle = hr._settle_or_503

    def other_manager_changes_check_in(repo, row):
        settle(repo, row)
        coll.update_one({"_id": rid}, {"$set": {"check_in": DAY + "T11:00:00+05:30"}})

    monkeypatch.setattr(hr, "_settle_or_503", other_manager_changes_check_in)
    r = c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"})
    assert r.status_code == 409, r.text
    assert coll.find_one({"_id": rid})["status"] == "PRESENT"
    monkeypatch.setattr(hr, "_settle_or_503", settle)
    r = c.put(f"/api/v1/hr/attendance/{rid}", headers=_admin(), json={"status": "HALF_DAY"})
    assert r.status_code == 200 and r.json()["record"]["checkIn"] == DAY + "T11:00:00+05:30"


# ------------------------------------------------- reviewer round 5 must-fix
# The check-in's empty-day insert lost the unique (employee_id, date) race and
# _create_day_row_safe PATCHED the winner: a manager's ABSENT became PRESENT
# with no ATTENDANCE_EDIT row, and a second racing check-in replaced the first
# stamp. Discriminating power: on head 471d9efd (a) answers 200 with the row
# PRESENT, (b) stores the second tap's check_in.


def _row_lands_between_read_and_insert(monkeypatch, coll, row):
    find = hr._find_day_row
    calls = {"n": 0}

    def racing(repo, emp, store, day):
        calls["n"] += 1
        if calls["n"] == 1:
            coll.insert_one(dict(row))
            return None
        return find(repo, emp, store, day)

    monkeypatch.setattr(hr, "_find_day_row", racing)


@pytest.mark.parametrize("status", ["ABSENT", "LWP", "LEAVE"])
def test_r5_check_in_that_loses_the_race_to_a_managers_mark_is_refused(real, monkeypatch, status):
    c, coll, audit = real
    winner = {"_id": "m-1", "attendance_id": "m-1", "employee_id": "emp-a", "store_id": "S1", "date": _today(), "status": status, "marked_by": "adm"}
    _row_lands_between_read_and_insert(monkeypatch, coll, winner)
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 409, r.text
    assert f"already recorded as {status}" in r.json()["detail"]
    assert coll.find_one({"_id": "m-1"}) == winner
    assert coll.count_documents({"employee_id": "emp-a"}) == 1
    assert audit.rows == []


def test_r5_two_racing_check_ins_keep_the_first_stamp(real, monkeypatch):
    c, coll, audit = real
    first = {"_id": "ci-1", "attendance_id": "ci-1", "employee_id": "emp-a", "store_id": "S1", "date": _today(), "status": "PRESENT", "check_in": _today() + "T09:00:00+05:30", "is_late": False, "late_minutes": 0}
    _row_lands_between_read_and_insert(monkeypatch, coll, first)
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 200, r.text
    assert r.json()["already_checked_in"] is True
    assert r.json()["checkInTime"] == first["check_in"]
    assert coll.find_one({"_id": "ci-1"}) == first
    assert coll.count_documents({"employee_id": "emp-a"}) == 1


def test_r5_check_in_that_loses_to_a_pre_marked_present_day_stamps_it_by_cas(real, monkeypatch):
    """The winner is a manager PRESENT with no times: the loser stamps the
    arrival through the same compare-and-set path a sequential tap uses."""
    c, coll, audit = real
    winner = {"_id": "m-2", "attendance_id": "m-2", "employee_id": "emp-a", "store_id": "S1", "date": _today(), "status": "PRESENT"}
    _row_lands_between_read_and_insert(monkeypatch, coll, winner)
    r = c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff())
    assert r.status_code == 200 and r.json()["already_checked_in"] is False, r.text
    row = coll.find_one({"_id": "m-2"})
    assert row["status"] == "PRESENT" and row["check_in"] and row["store_id"] == "S1"


def test_r5_two_racing_check_outs_by_id_keep_the_first_stamp(real, monkeypatch):
    c, coll, audit = real
    assert c.post("/api/v1/hr/attendance/check-in", params=GEO, headers=_staff()).status_code == 200
    rid = coll.find_one({"employee_id": "emp-a"})["attendance_id"]
    repo = hr.get_attendance_repository()
    find_one = repo.find_one

    def other_check_out_lands_after_read(flt):
        row = find_one(flt)
        coll.update_one({"attendance_id": rid}, {"$set": {"check_out": "FIRST"}})
        return row

    monkeypatch.setattr(repo, "find_one", other_check_out_lands_after_read)
    r = c.post(f"/api/v1/hr/attendance/{rid}/check-out", headers=_admin())
    assert r.status_code == 409, r.text
    assert coll.find_one({"attendance_id": rid})["check_out"] == "FIRST"
