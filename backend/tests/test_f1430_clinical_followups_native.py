"""F-1430-E, F-1430-T, F-1430-R (D147) on a REAL Mongo (native PyMongo).

The !5 (#1430) verifier found three pre-existing gaps with native Mongo, where
in-memory doubles hid them:

  E  GET /prescriptions?customer_id= (and ?patient_id=) and
     GET /prescriptions/customer/{id}/progression read through the
     error-swallowing find_many: a read fault answered 200 with an EMPTY list,
     which staff read as "no prescriptions on file".
  T  progression_diffs compared raw created_at values: one customer's rows
     mixing a string and a datetime raised TypeError (a 500).
  R  POST /clinical/prescriptions/{id}/redo had no idempotency key: a lost
     reply followed by a second press stored a second redo row.

Runs against MONGODB_URL in CI; locally against IMS_NATIVE_MONGO_URL (a
throwaway ims_claude_* database, dropped after each test)."""
from __future__ import annotations

import os
import sys
import threading
import uuid
from datetime import datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pymongo.collection import Collection  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

import api.dependencies as deps  # noqa: E402
from api.routers import clinical, prescriptions  # noqa: E402
from api.routers.auth import get_current_user  # noqa: E402
from api.routers.clinical import rx_print  # noqa: E402

URL = os.getenv("IMS_NATIVE_MONGO_URL") or os.getenv("MONGODB_URL") or "mongodb://localhost:27017"
STORE, CID, PID = "BV-F1430-01", "CUST-F1430", "PAT-F1430"
USER = {
    "user_id": "u-f1430",
    "username": "opto",
    "full_name": "Dr Opto",
    "active_store_id": STORE,
    "store_ids": [STORE],
    "roles": ["OPTOMETRIST"],
}


@pytest.fixture
def native(monkeypatch):
    from pymongo import MongoClient

    from database.connection import DatabaseConnection

    client = MongoClient(URL, serverSelectionTimeoutMS=3000)
    name = f"ims_claude_r6_f1430_{uuid.uuid4().hex[:8]}"
    db = client[name]
    assert db.name == name and name.startswith("ims_claude_")
    conn = object.__new__(DatabaseConnection)
    conn._client, conn._db, conn._connected = client, db, True
    monkeypatch.setattr("api.dependencies.get_db", lambda: conn)
    yield db
    assert db.name == name
    client.drop_database(name)


def _app(user=USER):
    app = FastAPI()
    app.include_router(clinical.router, prefix="/clinical")
    app.include_router(prescriptions.router, prefix="/prescriptions")

    async def _user():
        return dict(user)

    app.dependency_overrides[get_current_user] = _user
    return TestClient(app, raise_server_exceptions=False)


def _rx(n, created_at, **extra):
    return {
        "prescription_id": f"RX-F1430-{n}",
        "customer_id": CID,
        "patient_id": PID,
        "store_id": STORE,
        "prescription_date": f"2026-0{n}-01T10:00:00",
        "created_at": created_at,
        "right_eye": {"sph": -1.0 - n * 0.25, "cyl": -0.5, "axis": 90},
        "left_eye": {"sph": -1.25, "cyl": None, "axis": None},
        **extra,
    }


def _fault(monkeypatch, db, method):
    """A native read fault on this test's database only (an outage / step-down)."""
    real = getattr(Collection, method)

    def broken(self, *a, **k):
        if self.database.name == db.name and self.name == "prescriptions":
            raise AutoReconnect("127.0.0.1:27084: connection closed")
        return real(self, *a, **k)

    monkeypatch.setattr(Collection, method, broken)


# ---------------------------------------------------------------- F-1430-E

@pytest.mark.parametrize("path", [
    f"/prescriptions?customer_id={CID}",
    f"/prescriptions/?customer_id={CID}",
    f"/prescriptions?patient_id={PID}",
    f"/prescriptions/customer/{CID}/progression",
])
def test_a_read_fault_is_503_never_an_empty_history(native, monkeypatch, path):
    native.prescriptions.insert_many([_rx(1, datetime(2026, 1, 1)), _rx(2, datetime(2026, 2, 1))])
    client = _app()
    assert client.get(path).status_code == 200  # healthy control first
    _fault(monkeypatch, native, "find")
    r = client.get(path)
    assert r.status_code == 503, r.text
    assert "could not be loaded" in r.json()["detail"]


@pytest.mark.parametrize("path", [
    f"/prescriptions?customer_id={CID}",
    f"/prescriptions?patient_id={PID}",
    f"/prescriptions/customer/{CID}/progression",
])
def test_no_prescription_store_is_503_never_an_empty_history(native, monkeypatch, path):
    for mod in (prescriptions, deps):
        monkeypatch.setattr(mod, "get_prescription_repository", lambda: None)
    assert _app().get(path).status_code == 503


def test_healthy_lookups_still_list_and_a_truly_empty_customer_is_200_empty(native):
    native.prescriptions.insert_many([_rx(1, datetime(2026, 1, 1)), _rx(2, datetime(2026, 2, 1))])
    client = _app()
    r = client.get(f"/prescriptions?customer_id={CID}").json()
    assert r["total"] == 2 and [p["prescription_id"] for p in r["prescriptions"]] == ["RX-F1430-2", "RX-F1430-1"]
    assert client.get(f"/prescriptions?patient_id={PID}").json()["total"] == 2
    p = client.get(f"/prescriptions/customer/{CID}/progression").json()
    assert p["visits"] == 2 and len(p["deltas"]) == 1
    empty = client.get("/prescriptions?customer_id=CUST-NOBODY")
    assert empty.status_code == 200 and empty.json() == {"prescriptions": [], "total": 0}
    none = client.get("/prescriptions/customer/CUST-NOBODY/progression")
    assert none.status_code == 200 and none.json()["deltas"] == []


def test_a_foreign_shop_caller_still_sees_no_rows(native):
    native.prescriptions.insert_many([_rx(1, datetime(2026, 1, 1)), _rx(2, datetime(2026, 2, 1))])
    other = dict(USER, active_store_id="BV-OTHER", store_ids=["BV-OTHER"])
    client = _app(other)
    assert client.get(f"/prescriptions?customer_id={CID}").json()["total"] == 0
    assert client.get(f"/prescriptions/customer/{CID}/progression").json()["visits"] == 0


# ---------------------------------------------------------------- F-1430-T

def test_progression_tolerates_mixed_string_naive_and_aware_dates(native):
    native.prescriptions.insert_many([
        _rx(3, "2026-03-01T09:00:00"),                    # legacy ISO string
        _rx(1, datetime(2026, 1, 1, 9, 0)),                # BSON date (naive UTC)
        _rx(2, "2026-02-01T09:00:00+05:30"),               # offset-aware string
        _rx(4, None),                                      # undated
    ])
    before = list(native.prescriptions.find({}, {"_id": 0}).sort("prescription_id"))
    r = _app().get(f"/prescriptions/customer/{CID}/progression")
    assert r.status_code == 200, r.text
    order = [(d["from_prescription_id"], d["to_prescription_id"]) for d in r.json()["deltas"]]
    assert order == [("RX-F1430-4", "RX-F1430-1"), ("RX-F1430-1", "RX-F1430-2"), ("RX-F1430-2", "RX-F1430-3")]
    # Normalised at read only: stored history is byte-for-byte unchanged.
    assert list(native.prescriptions.find({}, {"_id": 0}).sort("prescription_id")) == before


# ---------------------------------------------------------------- F-1430-R

def _redo(client, reason="wrong axis", key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post("/clinical/prescriptions/RX-F1430-1/redo", json={"reason": reason}, headers=headers)


def _stored(db):
    doc = db.prescriptions.find_one({"prescription_id": "RX-F1430-1"})
    return doc.get("redos") or [], doc.get("redo_count")


def test_a_lost_reply_then_a_second_press_stores_one_redo(native, monkeypatch):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    real = Collection.update_one
    calls = {"n": 0}

    def lands_then_drops(self, *a, **k):
        res = real(self, *a, **k)
        if self.database.name == native.name and self.name == "prescriptions" and calls["n"] == 0:
            calls["n"] += 1
            raise AutoReconnect("reply lost after the write landed")
        return res

    monkeypatch.setattr(Collection, "update_one", lands_then_drops)
    first = _redo(client, key="press-1")
    assert first.status_code == 503 and "could not be confirmed" in first.json()["detail"]
    assert len(_stored(native)[0]) == 1  # it DID land
    again = _redo(client, key="press-1")
    assert again.status_code == 200, again.text
    assert again.json()["replayed"] is True and again.json()["redoCount"] == 1
    redos, count = _stored(native)
    assert len(redos) == 1 and count == 1
    assert again.json()["redo"]["redo_id"] == redos[0]["redo_id"]


def test_an_identical_retry_stores_one_row_and_answers_the_same_redo(native):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    a = _redo(client, key="press-2").json()
    b = _redo(client, key="press-2").json()
    assert a["redo"]["redo_id"] == b["redo"]["redo_id"] and b.get("replayed") is True
    assert len(_stored(native)[0]) == 1 and _stored(native)[1] == 1


def test_the_same_key_with_a_changed_reason_is_refused_and_writes_nothing(native):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    assert _redo(client, "wrong axis", key="press-3").status_code == 200
    r = _redo(client, "coating defect", key="press-3")
    assert r.status_code == 409, r.text
    redos, count = _stored(native)
    assert [e["reason"] for e in redos] == ["wrong axis"] and count == 1


def test_two_identical_presses_at_once_store_one_row(native, monkeypatch):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    real_read = rx_print.read_by_id_strict
    barrier = threading.Barrier(2, timeout=10)
    seen = {"n": 0}
    lock = threading.Lock()

    def both_read_first(*a, **k):
        doc = real_read(*a, **k)
        with lock:
            seen["n"] += 1
            first_two = seen["n"] <= 2
        if first_two:
            barrier.wait()  # both requests hold the same pre-write copy
        return doc

    monkeypatch.setattr(rx_print, "read_by_id_strict", both_read_first)
    out = []
    threads = [threading.Thread(target=lambda: out.append(_redo(client, key="press-4"))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in out) == [200, 200]
    assert sum(1 for r in out if r.json().get("replayed")) == 1
    redos, count = _stored(native)
    assert len(redos) == 1 and count == 1


def test_a_genuinely_new_redo_later_still_stores(native):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    assert _redo(client, key="press-5").status_code == 200
    second = _redo(client, "coating defect", key="press-6")
    assert second.status_code == 200 and second.json()["redoCount"] == 2
    redos, count = _stored(native)
    assert [e["reason"] for e in redos] == ["wrong axis", "coating defect"] and count == 2
    assert redos[0]["redo_id"] != redos[1]["redo_id"]


def test_a_write_that_never_landed_stores_nothing_and_the_resend_stores_once(native, monkeypatch):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    real = Collection.update_one
    calls = {"n": 0}

    def fails_once(self, *a, **k):
        if self.database.name == native.name and self.name == "prescriptions" and calls["n"] == 0:
            calls["n"] += 1
            raise AutoReconnect("write never reached the server")
        return real(self, *a, **k)

    monkeypatch.setattr(Collection, "update_one", fails_once)
    assert _redo(client, key="press-7").status_code == 503
    assert _stored(native)[0] == []
    r = _redo(client, key="press-7")
    assert r.status_code == 200 and not r.json().get("replayed")
    assert len(_stored(native)[0]) == 1


def test_a_press_without_a_key_keeps_the_old_behaviour(native):
    native.prescriptions.insert_one(_rx(1, datetime(2026, 1, 1)))
    client = _app()
    assert _redo(client).status_code == 200 and _redo(client).status_code == 200
    assert len(_stored(native)[0]) == 2
