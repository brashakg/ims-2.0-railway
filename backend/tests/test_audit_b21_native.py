"""PR #1436 (batch b21) -- Codex round 3 + decision D99, on a REAL Mongo.

P2   Two staff ticking DIFFERENT steps of one SOP checklist at the same time
     both got 200, but only one signature was stored: each request saved the
     whole items array it built from the same old read. Fixed by a
     compare-and-set on the completion doc's ``rev`` (the loser re-reads and
     re-applies its own tick) and a fixed ``_id`` for the first tick.
D99  An unfinished forward (reshare child) must be invisible to the code now
     on main BY CONSTRUCTION, so an old instance running beside a new one in a
     rolling deploy can never list, open or forward it. The queries main runs
     are copied VERBATIM below and run against stored pending rows.

Databases:
``real``    a genuine pymongo Database. CI runs it (mongo:7.0 on 27017). On a
            PC: ``CI=1 IMS_TEST_MONGO_PORT=27084 IMS_TEST_MONGO_DB=<scratch>``
            (the test DROPS that database; never set MONGODB_URL here).
``memory``  the strict in-memory double, so the SOP cases still run without
            Mongo.
"""
from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timedelta, timezone

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("ENVIRONMENT", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pymongo  # noqa: E402
import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

from strict_fakes import StrictCollection  # noqa: E402

from api.routers import tasks as tasks_mod  # noqa: E402
from api.routers.auth import get_current_user  # noqa: E402
from database.repositories.handoff_repository import HandoffRepository  # noqa: E402

REAL_HOST = "127.0.0.1"
REAL_PORT = os.environ.get("IMS_TEST_MONGO_PORT") or ("27017" if os.environ.get("CI") else "")
REAL_DB = os.environ.get("IMS_TEST_MONGO_DB") or f"ims_test_b21_native_{os.getpid()}"
# Kept out of the fixture's source: conftest skips a whole fixture that opens a
# client with this option when no Mongo answers; the memory half must still run.
_CLIENT_OPTIONS = {"serverSelectionTimeoutMS": 2000}

A, B = "AUDTA", "AUDTB"
DAY = "2026-11-17"
MGR = {"user_id": "u-mgr", "roles": ["STORE_MANAGER"], "active_store_id": A, "store_ids": [A]}
AREA = {"user_id": "u-area", "roles": ["AREA_MANAGER"], "active_store_id": A, "store_ids": [A, B]}
COUNT, SAFE = "Count test display pieces", "Verify test safe locked"


def _real_db():
    client = pymongo.MongoClient(REAL_HOST, int(REAL_PORT), **_CLIENT_OPTIONS)
    client.admin.command("ping")
    assert client.address[0] == REAL_HOST
    assert REAL_DB.startswith(("ims_test_", "ims_claude_")), REAL_DB
    client.drop_database(REAL_DB)
    return client, client[REAL_DB]


@pytest.fixture
def real_db():
    if not REAL_PORT:
        pytest.skip("no local Mongo given (IMS_TEST_MONGO_PORT)")
    client, db = _real_db()
    try:
        yield db
    finally:
        client.drop_database(REAL_DB)


@pytest.fixture(params=["memory", "real"])
def colls(request):
    """(sop_templates, sop_completions) on the chosen database."""
    if request.param == "memory":
        yield StrictCollection("sop_templates"), StrictCollection("sop_completions")
        return
    if not REAL_PORT:
        pytest.skip("no local Mongo given (IMS_TEST_MONGO_PORT)")
    client, db = _real_db()
    try:
        yield db["sop_templates"], db["sop_completions"]
    finally:
        client.drop_database(REAL_DB)


# ============================================================================
# P2: concurrent SOP ticks
# ============================================================================


class _Overlap:
    """Wraps sop_completions. Each thread's FIRST find_one waits for the other
    thread's first find_one, so both read the same old state before either
    saves (Codex's barrier). Later reads (a retry) pass straight through."""

    def __init__(self, coll, parties=2):
        self._coll = coll
        self._barrier = threading.Barrier(parties)
        self._seen = set()

    def find_one(self, *a, **kw):
        out = self._coll.find_one(*a, **kw)
        me = threading.get_ident()
        if me not in self._seen:
            self._seen.add(me)
            self._barrier.wait(10)
        return out

    def __getattr__(self, name):
        return getattr(self._coll, name)


def _client(user):
    app = FastAPI()
    app.include_router(tasks_mod.router, prefix="/tasks")

    async def _u():
        return dict(user)

    app.dependency_overrides[get_current_user] = _u
    return TestClient(app)


def _setup(monkeypatch, colls):
    tcol, ccol = colls
    holder = {"c": ccol}
    monkeypatch.setattr(tasks_mod, "_sop_collection", lambda: tcol)
    monkeypatch.setattr(tasks_mod, "_sop_completions_collection", lambda: holder["c"])
    mgr, area = _client(MGR), _client(AREA)
    r = mgr.post("/tasks/sop-templates", json={
        "title": "Concurrent signed work", "frequency": "DAILY", "store_id": A,
        "steps": [{"step_number": 1, "instruction": COUNT}, {"step_number": 2, "instruction": SAFE}],
    })
    assert r.status_code == 201, r.text
    return mgr, area, r.json()["template_id"], holder


def _page(c, tid):
    r = c.get("/tasks/sop-checklist", params={"template_id": tid, "store_id": A, "date": DAY})
    assert r.status_code == 200, r.text
    return r.json()


def _tick(c, tid, page, n, completed=True):
    item = next(i for i in page["items"] if i["step_number"] == n)
    return c.post("/tasks/sop-checklist/item", json={
        "template_id": tid, "store_id": A, "date": DAY, "step_number": n,
        "step_id": item["step_id"], "revision": page["revision"], "completed": completed})


def _race(holder, ccol, calls):
    holder["c"] = _Overlap(ccol, parties=len(calls))
    out = [None] * len(calls)

    def run(i, fn):
        out[i] = fn()

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    holder["c"] = ccol
    return out


def _signed(ccol, tid):
    docs = list(ccol.find({"template_id": tid, "store_id": A, "date": DAY}))
    assert len(docs) == 1, docs  # never two completion docs for one day
    return docs[0]


@pytest.mark.parametrize("before", ["no-doc-yet", "doc-exists", "legacy-doc-no-rev"])
def test_p2_two_staff_ticking_different_steps_at_once_keep_both_signatures(monkeypatch, colls, before):
    mgr, area, tid, holder = _setup(monkeypatch, colls)
    ccol = colls[1]
    if before == "doc-exists":
        page = _page(mgr, tid)
        assert _tick(mgr, tid, page, 1).status_code == 200
        assert _tick(mgr, tid, _page(mgr, tid), 1, completed=False).status_code == 200
    elif before == "legacy-doc-no-rev":
        # Saved by the code before this fix: an upsert's ObjectId-style _id,
        # no `rev` field.
        from bson import ObjectId
        ccol.insert_one({"_id": ObjectId(), "template_id": tid, "store_id": A, "date": DAY, "items": [],
                         "status": "IN_PROGRESS", "completion_id": "SOPC-LEGACY01"})
    page = _page(mgr, tid)
    r1, r2 = _race(holder, ccol, [lambda: _tick(mgr, tid, page, 1), lambda: _tick(area, tid, page, 2)])
    assert (r1.status_code, r2.status_code) == (200, 200), (r1.text, r2.text)

    doc = _signed(ccol, tid)
    by_step = {}
    for t in doc["items"]:
        by_step[t["instruction"]] = t
    assert by_step[COUNT]["completed"] and by_step[COUNT]["completed_by"] == "u-mgr"
    assert by_step[SAFE]["completed"] and by_step[SAFE]["completed_by"] == "u-area"
    assert by_step[COUNT]["completed_at"] and by_step[SAFE]["completed_at"]
    final = _page(mgr, tid)
    assert final["progress"] == {"done": 2, "total": 2, "percent": 100}
    assert final["status"] == "COMPLETED"
    assert {i["instruction"]: i["completed_by"] for i in final["items"]} == {COUNT: "u-mgr", SAFE: "u-area"}


def test_p2_same_step_ticked_twice_at_once_is_one_tick(monkeypatch, colls):
    """Identical tick from two tabs at once: one stored tick for the step."""
    mgr, area, tid, holder = _setup(monkeypatch, colls)
    ccol = colls[1]
    page = _page(mgr, tid)
    r1, r2 = _race(holder, ccol, [lambda: _tick(mgr, tid, page, 1), lambda: _tick(mgr, tid, page, 1)])
    assert (r1.status_code, r2.status_code) == (200, 200)
    ticks = [t for t in _signed(ccol, tid)["items"] if t["instruction"] == COUNT]
    assert len(ticks) == 1 and ticks[0]["completed_by"] == "u-mgr"


@pytest.mark.parametrize("op", ["update_one", "insert_one"])
def test_p2_lost_acknowledgement_is_503_and_the_retry_keeps_one_signature(monkeypatch, colls, op):
    """The save lands but its reply is lost: 503 (never 200, never a silent
    loss); ticking again gives one tick and keeps the other step's signer.
    insert_one = the day's first tick; update_one = a later one."""
    mgr, area, tid, holder = _setup(monkeypatch, colls)
    ccol = colls[1]
    if op == "update_one":
        assert _tick(area, tid, _page(mgr, tid), 2).status_code == 200

    class _LostReply:
        def __init__(self, coll):
            self._coll = coll

        def __getattr__(self, name):
            real = getattr(self._coll, name)
            if name != op:
                return real

            def landed_then_lost(*a, **kw):
                real(*a, **kw)
                raise AutoReconnect("synthetic lost reply")
            return landed_then_lost

    holder["c"] = _LostReply(ccol)
    r = _tick(mgr, tid, _page(mgr, tid), 1)
    assert r.status_code == 503 and "Could not confirm" in r.json()["detail"]
    holder["c"] = ccol
    assert _tick(mgr, tid, _page(mgr, tid), 1).status_code == 200
    doc = _signed(ccol, tid)
    want = [(COUNT, "u-mgr")] + ([(SAFE, "u-area")] if op == "update_one" else [])
    assert sorted((t["instruction"], t["completed_by"]) for t in doc["items"]) == want


def test_p2_failed_checklist_read_is_503_not_an_unticked_list(monkeypatch, colls):
    mgr, area, tid, holder = _setup(monkeypatch, colls)
    assert _tick(mgr, tid, _page(mgr, tid), 1).status_code == 200

    class _Down:
        def find_one(self, *a, **kw):
            raise AutoReconnect("synthetic read outage")

    holder["c"] = _Down()
    r = mgr.get("/tasks/sop-checklist", params={"template_id": tid, "store_id": A, "date": DAY})
    assert r.status_code == 503, r.text
    holder["c"] = colls[1]
    assert _page(mgr, tid)["progress"]["done"] == 1


# ============================================================================
# D99: main's handoff queries, copied VERBATIM from origin/main, run against a
# stored unfinished forward.
# ============================================================================
# origin/main backend/database/repositories/handoff_repository.py and
# base_repository.py (the only code main has that reads the handoffs
# collection, plus Jarvis' open-handoff count in routers/jarvis.py):
def _main_queries(user_id, child_id, uploader_id, eye_test_id, now):
    return {
        # HandoffRepository.find_inbox_for_user (inbox + clinical inbox)
        "find_inbox_for_user": {"recipients.user_id": user_id},
        "find_inbox_for_user(CLINICAL_RX)": {"recipients.user_id": user_id, "handoff_type": "CLINICAL_RX"},
        # HandoffRepository.find_sent_by_user
        "find_sent_by_user": {"uploader_id": uploader_id},
        # BaseRepository.find_by_id / update / delete / exists (open, file,
        # respond, dismiss, reshare, revoke, acknowledge, mark-served)
        "find_by_id": {"handoff_id": child_id},
        # HandoffRepository.find_active_clinical_for_test
        "find_active_clinical_for_test": {
            "handoff_type": "CLINICAL_RX", "eye_test_id": eye_test_id, "expires_at": {"$gt": now}},
        # HandoffRepository.acknowledge_clinical
        "acknowledge_clinical": {
            "handoff_id": child_id, "handoff_type": "CLINICAL_RX",
            "$or": [{"acknowledged_by": {"$exists": False}}, {"acknowledged_by": None}]},
        # HandoffRepository.mark_served_clinical
        "mark_served_clinical": {"handoff_id": child_id, "handoff_type": "CLINICAL_RX", "mark_served": {"$ne": True}},
        # jarvis.py open-handoff count
        "jarvis_handoffs_open": {"status": {"$in": ["OPEN", "PENDING", "DRAFT"]}},
    }


def _child_doc(child_id, now, *, clinical):
    doc = {
        "handoff_id": child_id, "uploader_id": "u-mgr", "uploader_name": "Smita",
        "title": "Rx scan", "description": None,
        "file": {"file_id": "FILE-D99", "filename": "rx.pdf"},
        "recipients": [{"user_id": "u-acct", "status": "pending"}],
        "created_at": now, "expires_at": now + timedelta(days=3), "validity_days": 3,
        "parent_handoff_id": "PARENT-D99", "status": "OPEN",
    }
    if clinical:
        doc.update(handoff_type="CLINICAL_RX", eye_test_id="ET-D99")
    return doc


@pytest.mark.parametrize("clinical", [False, True])
def test_d99_main_consumer_queries_never_see_a_pending_forward(real_db, clinical):
    coll = real_db["handoffs"]
    repo = HandoffRepository(coll)
    now = datetime.now(timezone.utc)
    child = "CHILD-D99"
    repo.create_pending_forward(_child_doc(child, now, clinical=clinical))
    queries = _main_queries("u-acct", child, "u-mgr", "ET-D99", now)

    seen = {name: coll.count_documents(q) for name, q in queries.items()}
    assert seen == {name: 0 for name in queries}, seen
    # Main's writes by id are no-ops on it too (update_recipient, delete).
    assert coll.update_one({"handoff_id": child}, {"$set": {"x": 1}},
                           array_filters=None).matched_count == 0
    assert coll.delete_one({"handoff_id": child}).deleted_count == 0
    # main's find_expired ({"expires_at": {"$lt": now}}, no caller on main)
    # keys on expires_at: a row it could return carries nothing to act on.
    raw = coll.find_one({"_id": child})
    assert not ({"handoff_id", "recipients", "uploader_id", "file", "handoff_type", "status"} & set(raw))
    # ...while the bytes still count as in use, so no revoke frees them.
    assert repo.file_still_referenced("FILE-D99")

    # Control: the same verbatim queries DO find it once it is published, so
    # the zeros above are not an artefact of the queries.
    assert repo.publish_reshare(child)
    after = {name: coll.count_documents(q) for name, q in queries.items()}
    expect_hits = {"find_inbox_for_user", "find_sent_by_user", "find_by_id", "jarvis_handoffs_open"}
    if clinical:
        expect_hits |= {"find_inbox_for_user(CLINICAL_RX)", "find_active_clinical_for_test",
                        "acknowledge_clinical", "mark_served_clinical"}
    assert {n for n, v in after.items() if v} == expect_hits, after
    assert "pending_doc" not in coll.find_one({"handoff_id": child})


def test_d99_round3_pending_shape_was_visible_to_main(real_db):
    """Why D99: the round-3 head stored the pending child as an ordinary row
    flagged forward_state=pending. Main's inbox query (no such filter) lists
    it -- an old instance would have shown and opened an unfinished copy."""
    coll = real_db["handoffs"]
    now = datetime.now(timezone.utc)
    doc = _child_doc("CHILD-R3", now, clinical=False)
    doc.update(_id="CHILD-R3", forward_state="pending")
    coll.insert_one(doc)
    q = _main_queries("u-acct", "CHILD-R3", "u-mgr", "ET-D99", now)
    assert coll.count_documents(q["find_inbox_for_user"]) == 1
    assert coll.count_documents(q["find_by_id"]) == 1


def test_d99_publish_lost_reply_and_double_publish(real_db):
    coll = real_db["handoffs"]
    repo = HandoffRepository(coll)
    now = datetime.now(timezone.utc)
    repo.create_pending_forward(_child_doc("CHILD-2", now, clinical=False))
    with pytest.raises(pymongo.errors.DuplicateKeyError):
        repo.create_pending_forward(_child_doc("CHILD-2", now, clinical=False))
    assert repo.publish_reshare("CHILD-2")
    assert repo.publish_reshare("CHILD-2") is False  # already live: no second copy
    assert coll.count_documents({}) == 1
    assert repo.find_raw("CHILD-2")["recipients"][0]["user_id"] == "u-acct"
    # Taking back a forward never deletes a published row.
    repo.discard_pending_forward("CHILD-2")
    assert coll.count_documents({"handoff_id": "CHILD-2"}) == 1
