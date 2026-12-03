"""
PR #1415 (D15 draft discard) -- Codex round 1, 2026-11-15, on a REAL Mongo
==========================================================================
P1  A discard that stalled past the payroll guard's 120-second lease, then
    failed to write its audit row, PUT THE DRAFT BACK after a period lock had
    committed: a DRAFT inside a locked month, approve and discard 423 for good.
P2  A delete whose acknowledgement was lost removed the draft with no audit
    row; the retry answered 404 and the trace of who discarded what was gone.

The correction: each removal is a durable operation (``payroll_discards``)
written before the delete, holding who asked and the exact draft. A removed
draft is never put back; a lost answer at any step is finished by the next
identical request (or the period lock) from that record, and its audit row is
written exactly once (fixed id, ``audit_logs._id`` unique).

Runs on the real Mongo and the strict in-memory double of
test_audit_b09_payroll_native.py (see its notes for
``CI=1 IMS_TEST_MONGO_PORT=27084 IMS_TEST_MONGO_DB=<your scratch name>``).
Faults are injected at the native collection / audit-repository boundary.
"""

from __future__ import annotations

import os
import sys
import time

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("ENVIRONMENT", "test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

from test_audit_b09_payroll_native import (  # noqa: E402,F401  (rig is a fixture)
    ADMIN,
    EMP,
    EMP2,
    MONTH,
    STORE,
    YEAR,
    _in_thread,
    rig,
)

from api.routers import payroll as payroll_router  # noqa: E402
from database.repositories.audit_repository import AuditRepository  # noqa: E402

DISCARD = "/api/v1/payroll/discard-draft"
ONE = {"month": MONTH, "year": YEAR, "employee_id": EMP}
SHOP = {"month": MONTH, "year": YEAR, "store_id": STORE}
OTHER_ADMIN = {**ADMIN, "user_id": "admin-b27-other", "username": "other"}


@pytest.fixture
def audited(rig, monkeypatch):
    """The real AuditRepository on the rig's own database."""
    monkeypatch.setattr(
        payroll_router, "get_audit_repository",
        lambda: AuditRepository(rig.db.get_collection("audit_logs")), raising=False,
    )
    assert rig.run().status_code == 200
    assert rig.statuses() == ["DRAFT", "DRAFT"]
    return rig


def _discard(rig, body=ONE, user=ADMIN):
    return rig.client(user).post(DISCARD, json=body)


def _row(rig, emp=EMP):
    return rig.db.get_collection("payroll").find_one(
        {"employee_id": emp, "month": MONTH, "year": YEAR})


def _audits(rig, emp=EMP):
    return list(rig.db.get_collection("audit_logs").find(
        {"action": "PAYROLL_DRAFT_DISCARDED", "detail.employee_id": emp}))


def _ops(rig, emp=EMP):
    return list(rig.db.get_collection("payroll_discards").find({"employee_id": emp}))


def _fail_audit_once(monkeypatch, then=None, land=False):
    """The discard's audit write fails once (``land``: it is written but the
    answer is lost). ``then`` runs at that moment, from inside the request;
    the audit log stays down until that first write has answered."""
    real = AuditRepository.create
    state = {"calls": 0, "down": False}

    def create(self, doc):
        if doc.get("action") != "PAYROLL_DRAFT_DISCARDED":
            return real(self, doc)
        if state["down"]:
            return None
        if state["calls"]:
            return real(self, doc)
        state["calls"] += 1
        state["down"] = True
        try:
            if then:
                then()
            if land:
                real(self, doc)
            return None
        finally:
            state["down"] = False

    monkeypatch.setattr(AuditRepository, "create", create)
    return state


def _fault_payroll_delete(monkeypatch, rig, land):
    """The draft's delete_one raises AutoReconnect once: after the real delete
    (``land``: the acknowledgement is lost) or before it (it never ran)."""
    original = rig.coll_cls.delete_one
    fired = []

    def delete_one(self, filter, *a, **k):
        if self.name != "payroll" or fired:
            return original(self, filter, *a, **k)
        fired.append(True)
        if land:
            original(self, filter, *a, **k)
        raise AutoReconnect("synthetic lost delete acknowledgement")

    monkeypatch.setattr(rig.coll_cls, "delete_one", delete_one)
    return fired


def _the_one_audit_says(rig, draft, user=ADMIN):
    [log] = _audits(rig)
    assert log["user_id"] == user["user_id"]
    assert log["entity_id"] == draft["payroll_id"]
    assert log["detail"]["net_salary"] == draft["net_salary"] > 0
    assert (log["detail"]["month"], log["detail"]["year"]) == (MONTH, YEAR)
    return log


# ===========================================================================
# P1 -- a removed draft is never put back, so none can land behind a lock
# ===========================================================================


def test_p1_expired_discard_whose_audit_fails_after_a_lock_leaves_no_draft_behind_it(
    audited, monkeypatch
):
    """Codex's exact sequence: at the audit write the guard's heartbeat is 180
    seconds old (a stalled request), "lock anyway" commits, the audit write
    fails. Before: the draft was put back INSIDE the locked month."""
    rig = audited
    # Codex's month had one employee: the other draft would stop the lock.
    rig.db.get_collection("payroll").delete_one({"employee_id": EMP2})
    draft = _row(rig)
    seen = {}

    def stall_then_lock():
        assert _row(rig) is None  # the delete has happened
        rig.db.get_collection("payroll_period_guards").update_one(
            {"_id": f"{YEAR}-{MONTH:02d}"}, {"$set": {"beat": time.time() - 180}})
        t, box = _in_thread(lambda: rig.lock(without_payroll=True))
        t.join(30)
        seen["lock"] = box["reply"]

    _fail_audit_once(monkeypatch, then=stall_then_lock)
    first = _discard(rig)

    # The audit log is down at that moment, so the lock cannot log the removed
    # draft either: it waits (review round 2) instead of closing the month
    # over an unlogged discard.
    assert seen["lock"].status_code == 503, seen["lock"].text
    assert first.status_code == 500 and "Press Discard again" in first.json()["detail"]
    assert rig.lock_rows() == []
    assert _row(rig) is None and not rig.stranded()
    assert [o["state"] for o in _ops(rig)] == ["PENDING"] and _audits(rig) == []

    # The retry finishes the log entry; then the month locks.
    again = _discard(rig)
    assert again.status_code == 200, again.text
    assert again.json()["employees"] == [{"employee_id": EMP, "employee_name": "ZZ Native One"}]
    _the_one_audit_says(rig, draft)
    assert [o["state"] for o in _ops(rig)] == ["DONE"]
    assert rig.lock(without_payroll=True).status_code == 200
    assert _discard(rig).status_code == 423  # the locked month refuses anything new
    assert len(_audits(rig)) == 1 and not rig.stranded()


def test_p1_a_lock_finishes_the_log_of_a_discard_nobody_pressed_again(audited, monkeypatch):
    """The page was reloaded after the failed audit write: the draft has gone
    from the list, so nobody presses Discard again. Locking the month writes
    the missing audit row before the books close."""
    rig = audited
    draft = _row(rig)
    _fail_audit_once(monkeypatch)
    assert _discard(rig).status_code == 500

    assert rig.lock(without_payroll=True).status_code == 409  # EMP2 is a draft
    _the_one_audit_says(rig, draft)
    assert [o["state"] for o in _ops(rig)] == ["DONE"]


# ===========================================================================
# P2 -- an uncertain delete is finished, with its trace, by the retry
# ===========================================================================


def test_p2_lost_delete_acknowledgement_is_finished_by_the_identical_retry(audited, monkeypatch):
    rig = audited
    draft = _row(rig)
    fired = _fault_payroll_delete(monkeypatch, rig, land=True)

    first = _discard(rig)
    assert fired and first.status_code == 500
    assert _row(rig) is None and _audits(rig) == []  # the delete really landed

    again = _discard(rig)
    assert again.status_code == 200, again.text
    assert again.json()["discarded"] == 1
    _the_one_audit_says(rig, draft)
    # And a third press says plainly there is nothing left, adding nothing.
    assert _discard(rig).status_code == 404
    assert len(_audits(rig)) == 1


def test_p2_delete_that_never_ran_is_done_by_the_retry_once(audited, monkeypatch):
    rig = audited
    draft = _row(rig)
    _fault_payroll_delete(monkeypatch, rig, land=False)
    assert _discard(rig).status_code == 500
    assert _row(rig) == draft and _audits(rig) == []

    assert _discard(rig).status_code == 200
    assert _row(rig) is None
    _the_one_audit_says(rig, draft)


def test_lost_acknowledgement_of_the_discard_record_is_reused_by_the_retry(audited, monkeypatch):
    """The durable record is written, its answer is lost: nothing was deleted.
    The retry finds that same record (same who, same draft) and finishes."""
    rig = audited
    draft = _row(rig)
    original = rig.coll_cls.insert_one
    fired = []

    def insert_one(self, doc, *a, **k):
        if self.name != "payroll_discards" or fired:
            return original(self, doc, *a, **k)
        fired.append(True)
        original(self, doc, *a, **k)
        raise AutoReconnect("synthetic lost insert acknowledgement")

    monkeypatch.setattr(rig.coll_cls, "insert_one", insert_one)
    assert _discard(rig).status_code == 500
    assert _row(rig) == draft and [o["state"] for o in _ops(rig)] == ["PENDING"]

    assert _discard(rig, user=OTHER_ADMIN).status_code == 200
    assert _row(rig) is None and len(_ops(rig)) == 1
    _the_one_audit_says(rig, draft, user=ADMIN)


def test_lost_audit_acknowledgement_gives_one_audit_row(audited, monkeypatch):
    rig = audited
    draft = _row(rig)
    _fail_audit_once(monkeypatch, land=True)
    # It landed; only the answer was lost. The row is read back by its fixed
    # id, so this request already knows the discard is logged.
    assert _discard(rig).status_code == 200
    _the_one_audit_says(rig, draft)
    assert _discard(rig).status_code == 404
    assert len(_audits(rig)) == 1


def test_the_retry_by_another_admin_keeps_who_asked(audited, monkeypatch):
    rig = audited
    draft = _row(rig)
    _fault_payroll_delete(monkeypatch, rig, land=True)
    assert _discard(rig).status_code == 500
    assert _discard(rig, user=OTHER_ADMIN).status_code == 200
    _the_one_audit_says(rig, draft, user=ADMIN)


def test_two_identical_discards_at_once_write_one_audit_row(audited, monkeypatch):
    """The second request arrives while the first is writing its audit row."""
    rig = audited
    draft = _row(rig)
    second = {}

    def twin():
        t, box = _in_thread(lambda: _discard(rig))
        t.join(30)
        second["r"] = box["reply"]

    real = AuditRepository.create
    fired = []

    def create(self, doc):
        if doc.get("action") == "PAYROLL_DRAFT_DISCARDED" and not fired:
            fired.append(True)
            twin()
        return real(self, doc)

    monkeypatch.setattr(AuditRepository, "create", create)
    first = _discard(rig)

    assert first.status_code == 200, first.text
    assert second["r"].status_code == 200, second["r"].text
    _the_one_audit_says(rig, draft)
    assert [o["state"] for o in _ops(rig)] == ["DONE"]
    # The refused twin write leaves the hash chain intact.
    from database.repositories.audit_chain import verify_chain

    assert verify_chain(rig.db.get_collection("audit_logs"))["intact"] is True


def test_a_rerun_between_the_failed_try_and_the_retry_logs_the_figure_removed(
    audited, monkeypatch
):
    """Retry with changed content: the first try never deleted; a rerun then
    changed the draft (an advance recovery). The retry removes the NEW draft
    and logs ITS figure, once; the old request is cancelled, unlogged."""
    rig = audited
    _fault_payroll_delete(monkeypatch, rig, land=False)
    assert _discard(rig).status_code == 500
    old = _row(rig)
    assert rig.run(advances={EMP: 500}).status_code == 200
    new = _row(rig)
    assert new["payroll_id"] == old["payroll_id"] and new["net_salary"] == old["net_salary"] - 500

    assert _discard(rig).status_code == 200
    assert _row(rig) is None
    _the_one_audit_says(rig, new)


def test_a_draft_approved_after_the_failed_try_is_never_discarded(audited, monkeypatch):
    rig = audited
    _fault_payroll_delete(monkeypatch, rig, land=False)
    assert _discard(rig).status_code == 500
    assert rig.approve().status_code == 200
    approved = _row(rig)

    r = _discard(rig)
    assert r.status_code == 409 and "APPROVED" in r.json()["detail"]
    assert _row(rig) == approved and _audits(rig) == []
    assert [o["state"] for o in _ops(rig)] == ["CANCELLED"]


def test_a_new_draft_run_after_a_lost_delete_is_not_mistaken_for_the_old_one(
    audited, monkeypatch
):
    """The delete landed (answer lost) and payroll was run again, making a NEW
    draft. The retry logs the removed one and leaves the new one alone; a
    second discard then removes the new one with its own audit row."""
    rig = audited
    gone = _row(rig)
    _fault_payroll_delete(monkeypatch, rig, land=True)
    assert _discard(rig).status_code == 500
    assert rig.run().status_code == 200
    fresh = _row(rig)
    assert fresh["payroll_id"] != gone["payroll_id"]

    r = _discard(rig)
    assert r.status_code == 200 and r.json()["discarded"] == 2  # the old log + the new draft
    assert sorted(a["entity_id"] for a in _audits(rig)) == sorted(
        [gone["payroll_id"], fresh["payroll_id"]])
    assert _row(rig) is None


def test_a_shop_discard_failing_halfway_is_finished_by_the_retry(audited, monkeypatch):
    rig = audited
    nets = {r["employee_id"]: r["net_salary"] for r in rig.rows()}
    real = AuditRepository.create
    calls = []

    def create(self, doc):
        if doc.get("action") != "PAYROLL_DRAFT_DISCARDED":
            return real(self, doc)
        calls.append(doc["detail"]["employee_id"])
        return None if len(calls) == 2 else real(self, doc)

    monkeypatch.setattr(AuditRepository, "create", create)
    r = _discard(rig, SHOP)
    assert r.status_code == 500 and "1 draft(s) before it" in r.json()["detail"]
    assert rig.rows() == []  # both removed; the second one's log is pending

    monkeypatch.setattr(AuditRepository, "create", real)
    again = _discard(rig, SHOP)
    assert again.status_code == 200 and again.json()["discarded"] == 1
    logged = {}
    for emp in (EMP, EMP2):
        [a] = _audits(rig, emp)
        logged[emp] = a["detail"]["net_salary"]
    assert logged == nets
    assert _discard(rig, SHOP).status_code == 404


# ===========================================================================
# Review round 2 (internal, 2026-11-16)
# ===========================================================================


def test_a_discard_that_read_the_draft_before_a_finished_twin_does_not_log_it_again(
    audited, monkeypatch
):
    """B reads the draft, then A discards it to the end (DONE, one audit row),
    then B opens its own discard of that same draft. Before: B replaced A's
    finished record and wrote a SECOND audit row naming B's admin, whose
    request removed nothing."""
    rig = audited
    draft = _row(rig)
    original = rig.coll_cls.find
    first = {}

    def find(self, *a, **k):
        if self.name != "payroll" or first:
            return original(self, *a, **k)
        rows = list(original(self, *a, **k))  # B has read the draft ...
        first["a"] = None
        t, box = _in_thread(lambda: _discard(rig))  # ... A discards it to the end
        t.join(30)
        first["a"] = box["reply"]
        return rows

    monkeypatch.setattr(rig.coll_cls, "find", find)
    b = _discard(rig, user=OTHER_ADMIN)

    assert first["a"].status_code == 200, first["a"].text
    assert b.status_code == 200 and b.json()["discarded"] == 0, b.text  # A removed it
    assert _row(rig) is None
    _the_one_audit_says(rig, draft, user=ADMIN)
    [op] = _ops(rig)
    assert op["state"] == "DONE" and op["by"]["user_id"] == ADMIN["user_id"]
    assert op["audit_id"] == _audits(rig)[0]["log_id"]


def test_a_discard_whose_record_was_replaced_after_a_rerun_does_not_log_the_other_removal(
    audited, monkeypatch
):
    """Review round 3 (2026-11-29). A reads the draft (v1) and opens its
    discard record, then stalls before its delete. A rerun rewrites the draft
    (v2, same payroll_id). B discards v2 to the end: A's record is cancelled
    and replaced by B's. A then resumes. Before: A took B's removal for its
    own and wrote a SECOND audit row naming A and the v1 figure, answering
    'discarded: 1' for a request that removed nothing."""
    rig = audited
    v1 = _row(rig)
    original = rig.coll_cls.delete_one
    seen = {}

    def delete_one(self, filter, *a, **k):
        if self.name == "payroll" and not seen:
            seen["v1"] = True  # A is stalled here, its record written
            assert rig.run(advances={EMP: 500}).status_code == 200
            seen["v2"] = _row(rig)
            t, box = _in_thread(lambda: _discard(rig, user=OTHER_ADMIN))
            t.join(30)
            seen["b"] = box["reply"]
        return original(self, filter, *a, **k)

    monkeypatch.setattr(rig.coll_cls, "delete_one", delete_one)
    a = _discard(rig)

    v2 = seen["v2"]
    assert v2["payroll_id"] == v1["payroll_id"] and v2["updated_at"] != v1["updated_at"]
    assert seen["b"].status_code == 200 and seen["b"].json()["discarded"] == 1
    assert _row(rig) is None
    _the_one_audit_says(rig, v2, user=OTHER_ADMIN)
    assert a.status_code == 200 and a.json()["discarded"] == 0, a.text
    [op] = _ops(rig)
    assert op["state"] == "DONE" and op["by"]["user_id"] == OTHER_ADMIN["user_id"]


def test_a_lock_is_refused_while_a_removed_draft_cannot_be_logged(audited, monkeypatch):
    """The audit log is down at the discard AND at the lock. Before: the lock
    swallowed the failure and committed, leaving the removed draft unlogged in
    a closed month with no Discard button left to finish it."""
    rig = audited
    rig.db.get_collection("payroll").delete_one({"employee_id": EMP2})
    draft = _row(rig)
    real = AuditRepository.create

    def down(self, doc):
        if doc.get("action") == "PAYROLL_DRAFT_DISCARDED":
            return None
        return real(self, doc)

    monkeypatch.setattr(AuditRepository, "create", down)
    assert _discard(rig).status_code == 500
    assert _row(rig) is None and [o["state"] for o in _ops(rig)] == ["PENDING"]

    refused = rig.lock(without_payroll=True)
    assert refused.status_code == 503, refused.text
    assert "audit log" in refused.json()["detail"]
    assert rig.lock_rows() == [] and not (rig.guard() or {}).get("locked")
    assert _audits(rig) == [] and [o["state"] for o in _ops(rig)] == ["PENDING"]

    monkeypatch.setattr(AuditRepository, "create", real)  # the log is back
    assert rig.lock(without_payroll=True).status_code == 200
    assert len(rig.lock_rows()) == 1
    _the_one_audit_says(rig, draft)
    assert [o["state"] for o in _ops(rig)] == ["DONE"]


# ===========================================================================
# Review round 3 (internal, 2026-11-16): the lock reads payroll, THEN settles
# ===========================================================================


@pytest.mark.parametrize("stall", ["before_delete", "before_record"])
def test_a_stalled_discard_landing_inside_the_lock_never_closes_the_month_unlogged(
    audited, monkeypatch, stall
):
    """A discard stalls past the 120-second lease (``before_delete``: its
    record is written, its delete is not; ``before_record``: neither). A lock
    starts meanwhile and the stalled discard's writes land between the lock's
    look at unfinished discards and its payroll read; then the discard's own
    audit write fails. Before: the lock settled first, saw the draft still
    there, read payroll after the delete and committed -- a closed month whose
    removed draft has no audit row and no Discard button left to finish it."""
    rig = audited
    rig.db.get_collection("payroll").delete_one({"employee_id": EMP2})
    draft = _row(rig)
    coll = rig.coll_cls
    real_insert, real_delete, real_find = coll.insert_one, coll.delete_one, coll.find
    stalled, seen, audit_down = {}, {}, {"on": False}

    def land_the_stalled_writes():
        if "op" in stalled:
            real_insert(rig.db.get_collection("payroll_discards"), stalled["op"])
        stalled["deleted"] = real_delete(
            rig.db.get_collection("payroll"), stalled["filter"])

    def find(self, *a, **k):
        # The lock's month-wide payroll read: the stalled discard lands first.
        if self.name == "payroll" and a and a[0] == {"month": MONTH, "year": YEAR} \
                and "filter" in stalled and "deleted" not in stalled:
            land_the_stalled_writes()
        return real_find(self, *a, **k)

    def stall_then_lock():
        rig.db.get_collection("payroll_period_guards").update_one(
            {"_id": f"{YEAR}-{MONTH:02d}"}, {"$set": {"beat": time.time() - 180}})
        t, box = _in_thread(lambda: rig.lock(without_payroll=True))
        t.join(30)
        seen["lock"] = box["reply"]
        audit_down["on"] = True  # the discard's own audit write then fails

    def insert_one(self, doc, *a, **k):
        if self.name == "payroll_discards" and stall == "before_record" and not stalled:
            stalled.update(op=dict(doc), filter={
                "employee_id": EMP, "month": MONTH, "year": YEAR,
                "status": "DRAFT", "updated_at": doc["version"]})
            stall_then_lock()
            assert "deleted" in stalled
            return None  # its record landed inside the lock
        return real_insert(self, doc, *a, **k)

    def delete_one(self, filter, *a, **k):
        if self.name == "payroll" and stall == "before_delete" and not stalled:
            stalled["filter"] = filter
            stall_then_lock()
            assert "deleted" in stalled
            return stalled["deleted"]  # its delete landed inside the lock
        return real_delete(self, filter, *a, **k)

    real_create = AuditRepository.create

    def create(self, doc):
        if doc.get("action") == "PAYROLL_DRAFT_DISCARDED" and audit_down["on"]:
            return None
        return real_create(self, doc)

    monkeypatch.setattr(coll, "find", find)
    monkeypatch.setattr(coll, "insert_one", insert_one)
    monkeypatch.setattr(coll, "delete_one", delete_one)
    monkeypatch.setattr(AuditRepository, "create", create)
    first = _discard(rig)

    assert "deleted" in stalled and _row(rig) is None
    # The month closes only with the removed draft logged, by the lock itself.
    assert seen["lock"].status_code == 200, seen["lock"].text
    assert len(rig.lock_rows()) == 1 and not rig.stranded()
    _the_one_audit_says(rig, draft)
    assert [o["state"] for o in _ops(rig)] == ["DONE"]
    # The stalled request finds its discard already logged: one row, no 500.
    assert first.status_code == 200, first.text
    assert len(_audits(rig)) == 1


# ---------------------------------------------------------------------------
# Round 3 (independent review of dedb4cae): a period lock that cannot be
# read is never read as "open" by a discard
# ---------------------------------------------------------------------------


def test_a_discard_whose_lock_read_fails_removes_nothing_in_a_locked_month(
        audited, monkeypatch):
    """A month locked before the payroll guard existed (a ``period_locks`` row
    and no guard document): the read of that row fails once. Read fail-soft it
    meant "not locked", the guard claim inserted a fresh open guard and the
    draft was removed inside the locked month (200). Now 503, nothing moves."""
    rig = audited
    rig.db.get_collection("period_locks").insert_one(
        {"month": MONTH, "year": YEAR, "locked_by": "older-lock"})
    # An older lock: no guard document (the run above opened one; drop it),
    # so the guard claim alone would open the month again.
    rig.db.get_collection("payroll_period_guards").delete_many({})
    assert rig.guard() is None
    before = _row(rig)
    original = rig.coll_cls.find_one
    fired = []

    def find_one(self, *a, **k):
        if self.name == "period_locks" and not fired:
            fired.append(True)
            raise AutoReconnect("synthetic period lock read failure")
        return original(self, *a, **k)

    monkeypatch.setattr(rig.coll_cls, "find_one", find_one)

    r = _discard(rig)

    assert fired, "the lock read was never made"
    assert r.status_code == 503, r.text
    assert _row(rig) == before
    assert _audits(rig) == [] and _ops(rig) == []
    # The same request with the read healthy is the plain 423.
    assert _discard(rig).status_code == 423
    assert _row(rig) == before


# ---------------------------------------------------------------------------
# Round 4 (independent review of 06298474): a discard working from an old copy
# of a draft that another request already removed and logged
# ---------------------------------------------------------------------------

THIRD_ADMIN = {**ADMIN, "user_id": "admin-b27-third", "username": "third"}


@pytest.mark.parametrize("b_discards_the_new_draft", [True, False])
def test_a_stale_discard_of_a_draft_already_removed_logs_nothing_and_claims_nothing(
        audited, monkeypatch, b_discards_the_new_draft):
    """C reads v1, then stalls. Meanwhile A discards v1 to the end (DONE, one
    audit row), payroll is run again (a NEW draft p2, another payroll_id) and
    -- ``b_discards_the_new_draft`` -- B discards p2 (A's record replaced by
    B's, DONE). C then resumes.
    Before (with B): C replaced B's finished record with its own v1 snapshot,
    removed nothing and wrote a SECOND audit row for v1 naming C, answering
    'discarded: 1'. Before (without B): C reused A's record and answered
    'discarded: 1' while p2 was still a draft. Now C removes nothing, logs
    nothing and says so (discarded: 0)."""
    rig = audited
    v1 = _row(rig)
    original = rig.coll_cls.find
    seen = {}

    def find(self, *a, **k):
        if self.name != "payroll" or seen:
            return original(self, *a, **k)
        rows = list(original(self, *a, **k))  # C has read v1 ...
        seen["c_read"] = True
        t, box = _in_thread(lambda: _discard(rig))  # ... A removes it to the end
        t.join(30)
        seen["a"] = box["reply"]
        assert rig.run().status_code == 200  # a NEW draft for the employee
        seen["p2"] = _row(rig)
        if b_discards_the_new_draft:
            t, box = _in_thread(lambda: _discard(rig, user=OTHER_ADMIN))
            t.join(30)
            seen["b"] = box["reply"]
        return rows

    monkeypatch.setattr(rig.coll_cls, "find", find)
    c = _discard(rig, user=THIRD_ADMIN)

    p2 = seen["p2"]
    assert seen["a"].status_code == 200 and seen["a"].json()["discarded"] == 1
    assert p2["payroll_id"] != v1["payroll_id"]
    assert c.status_code == 200, c.text
    logs = _audits(rig)
    assert [l["user_id"] for l in logs if l["entity_id"] == v1["payroll_id"]] == [ADMIN["user_id"]]
    assert not [l for l in logs if l["user_id"] == THIRD_ADMIN["user_id"]]
    if b_discards_the_new_draft:
        assert seen["b"].status_code == 200 and seen["b"].json()["discarded"] == 1
        assert _row(rig) is None
        assert [l["user_id"] for l in logs if l["entity_id"] == p2["payroll_id"]] == [
            OTHER_ADMIN["user_id"]]
        [op] = _ops(rig)
        assert op["state"] == "DONE" and op["by"]["user_id"] == OTHER_ADMIN["user_id"]
    else:
        assert _row(rig) == p2  # the new draft is untouched, and not claimed
        assert len(logs) == 1
        [op] = _ops(rig)
        assert op["state"] == "DONE" and op["by"]["user_id"] == ADMIN["user_id"]
    assert c.json()["discarded"] == 0, c.text  # C removed nothing


# ---------------------------------------------------------------------------
# F-1415-S (D153 follow-up): a stale discard that meets ANOTHER request's
# unfinished record for the same draft
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("a_answer", ["audit_failed", "stalled_after_delete"])
def test_f1415s_a_stale_discard_finishing_another_removal_claims_nothing(
        audited, monkeypatch, a_answer):
    """C reads v1, then stalls. A removes v1 but its record stays PENDING
    (``audit_failed``: A's audit write fails, A answers 500;
    ``stalled_after_delete``: A is still alive, stalled after its delete).
    Payroll is run again: a NEW draft p2. C resumes and finds A's open record
    for the same v1 ('same' path); its delete matches nothing.
    Before: C answered 'discarded: 1' while p2 was still a DRAFT. Now C says
    discarded: 0, p2 is untouched, and v1 has exactly ONE audit row naming A."""
    rig = audited
    v1 = _row(rig)
    original = rig.coll_cls.find
    seen = {}

    if a_answer == "audit_failed":
        _fail_audit_once(monkeypatch)

        def a_removes_v1():
            seen["a"] = _discard(rig)
    else:
        # A deletes v1 and stalls right there (its record PENDING); C runs to
        # its end meanwhile; A resumes after C.
        real_create = AuditRepository.create
        gate = {}

        def create(self, doc):
            # A's audit write is the first one: it stalls there until C is done.
            if doc.get("action") == "PAYROLL_DRAFT_DISCARDED" and "a_thread" in gate \
                    and not gate["stalled"].is_set():
                gate["stalled"].set()
                gate["go"].wait(30)
            return real_create(self, doc)

        monkeypatch.setattr(AuditRepository, "create", create)

        def a_removes_v1():
            import threading
            gate.update(stalled=threading.Event(), go=threading.Event())

            def a():
                seen["a"] = _discard(rig)

            gate["a_thread"] = threading.Thread(target=a)
            gate["a_thread"].start()
            assert gate["stalled"].wait(30), "A never reached its audit write"
            assert _row(rig) is None  # A's delete has happened

        seen["gate"] = gate

    def find(self, *a, **k):
        if self.name != "payroll" or seen.get("c_read"):
            return original(self, *a, **k)
        rows = list(original(self, *a, **k))  # C has read v1 ...
        seen["c_read"] = True
        a_removes_v1()  # ... A removes it, its record still PENDING
        assert [o["state"] for o in _ops(rig)] == ["PENDING"]
        assert rig.run().status_code == 200  # a NEW draft for the employee
        seen["p2"] = _row(rig)
        return rows

    monkeypatch.setattr(rig.coll_cls, "find", find)
    c = _discard(rig, user=THIRD_ADMIN)
    if a_answer == "stalled_after_delete":
        gate = seen["gate"]
        gate["released"] = True
        gate["go"].set()
        gate["a_thread"].join(30)
        assert seen["a"].status_code == 200 and seen["a"].json()["discarded"] == 1
    else:
        assert seen["a"].status_code == 500, seen["a"].text

    p2 = seen["p2"]
    assert p2["payroll_id"] != v1["payroll_id"] and p2["status"] == "DRAFT"
    assert c.status_code == 200, c.text
    assert c.json()["discarded"] == 0, c.text  # C removed nothing
    assert _row(rig) == p2  # the new draft is untouched
    logs = _audits(rig)
    assert [l["user_id"] for l in logs] == [ADMIN["user_id"]]  # one row, A's
    assert logs[0]["entity_id"] == v1["payroll_id"]
    assert logs[0]["detail"]["net_salary"] == v1["net_salary"]
    [op] = _ops(rig)
    assert op["state"] == "DONE" and op["by"]["user_id"] == ADMIN["user_id"]
