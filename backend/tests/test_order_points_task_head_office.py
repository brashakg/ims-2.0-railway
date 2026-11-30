"""D81(1), #1393: the 'points not yet taken back' task is a head-office item.

An edit that lowers what a bill earns, after the customer spent those points,
puts a task on the Tasks board (edit_ops._points_task). Closing it by hand
waives points, so -- the same rule as owner ruling 15 (11-09) for #1397's
points exception -- it is routed to ADMIN/SUPERADMIN and only ADMIN/SUPERADMIN
may complete or cancel it. A store or area manager who reaches the shop still
sees it; the person holding it, if not head office, cannot close it either.
IMS itself still closes it once the claw lands.

Driven through the real task routes (test_task_visibility's world) and the real
TaskRepository / UserRepository over mongomock. No emoji (Windows cp1252).
"""
import mongomock
import pytest

from test_task_visibility import S1, _task, world  # noqa: F401  (fixture)

TID = "PTS-EXC"
REF = "order_points_unclawed:ORD-9"


def _points_task(db, holder="u-admin"):
    db.tasks.insert_one(_task(TID, holder, S1, source_ref=REF, category="Accounts"))
    return db.tasks.find_one({"task_id": TID})


CLOSERS = [
    ("patch", f"/api/v1/tasks/{TID}/complete", {"completion_notes": "looked at it"}),
    ("patch", f"/api/v1/tasks/{TID}", {"status": "CANCELLED"}),
    ("put", f"/api/v1/tasks/{TID}", {"status": "CANCELLED"}),
]


@pytest.mark.parametrize("role,holder", [
    ("STORE_MANAGER", "u-admin"),
    ("AREA_MANAGER", "u-admin"),
    ("STORE_MANAGER", "u-mgr"),  # the task-holder, raised before D81 or reassigned
])
def test_a_manager_or_holder_sees_it_but_cannot_close_it(world, role, holder):
    as_role, db = world
    before = _points_task(db, holder)
    client = as_role(role)
    assert client.get(f"/api/v1/tasks/{TID}").status_code == 200
    for verb, url, body in CLOSERS:
        r = getattr(client, verb)(url, json=body)
        assert r.status_code == 403, (verb, url, r.text)
        assert "admin" in r.json()["detail"].lower()
    assert db.tasks.find_one({"task_id": TID}) == before


@pytest.mark.parametrize("role", ["ADMIN", "SUPERADMIN"])
@pytest.mark.parametrize("verb,url,body,status", [
    ("patch", f"/api/v1/tasks/{TID}/complete", {"completion_notes": "settled by hand"}, "COMPLETED"),
    ("patch", f"/api/v1/tasks/{TID}", {"status": "CANCELLED"}, "CANCELLED"),
])
def test_head_office_closes_it(world, role, verb, url, body, status):
    as_role, db = world
    _points_task(db)
    r = getattr(as_role(role), verb)(url, json=body)
    assert r.status_code == 200, r.text
    assert db.tasks.find_one({"task_id": TID})["status"] == status


def test_a_manager_still_closes_an_ordinary_task(world):
    as_role, db = world
    db.tasks.insert_one(_task("ORD-TASK", "u-mgr", S1, source_ref="order_stock_unsettled:ORD-9"))
    r = as_role("STORE_MANAGER").patch("/api/v1/tasks/ORD-TASK/complete", json={"completion_notes": "done"})
    assert r.status_code == 200, r.text


@pytest.fixture
def boards(monkeypatch):
    from api import dependencies as dm
    from database.repositories.task_repository import TaskRepository
    from database.repositories.user_repository import UserRepository

    db = mongomock.MongoClient().db
    tasks, users = TaskRepository(db.tasks), UserRepository(db.users)
    monkeypatch.setattr(dm, "get_task_repository", lambda: tasks)
    monkeypatch.setattr(dm, "get_user_repository", lambda: users)
    db.users.insert_many([
        {"user_id": "u-mgr", "roles": ["STORE_MANAGER"], "store_ids": [S1], "is_active": True},
        {"user_id": "u-super", "roles": ["SUPERADMIN"], "store_ids": [], "is_active": True},
    ])
    return db


ORDER = {"order_id": "ORD-9", "order_number": "BV-9", "store_id": S1, "customer_id": "C-1"}


@pytest.mark.parametrize("reason", ["balance_underflow", "claw_move_underflow"])
def test_the_task_is_routed_to_head_office(boards, reason):
    from api.routers.orders.edit_ops import _points_task

    boards.users.insert_one({"user_id": "u-admin", "roles": ["ADMIN"], "store_ids": [], "is_active": True})
    _points_task(dict(ORDER), {"ok": False, "reason": reason, "delta": 10})
    row = boards.tasks.find_one({"source_ref": REF})
    assert row["assigned_to"] == "u-admin" and row["store_id"] == S1 and row["status"] == "OPEN"
    # IMS still closes it itself once the claw lands.
    _points_task(dict(ORDER), {"ok": True, "clawed": 10})
    assert boards.tasks.find_one({"source_ref": REF})["status"] == "COMPLETED"


def test_with_no_admin_it_goes_to_a_superadmin(boards):
    from api.routers.orders.edit_ops import _points_task

    _points_task(dict(ORDER), {"ok": False, "reason": "balance_underflow", "delta": 10})
    assert boards.tasks.find_one({"source_ref": REF})["assigned_to"] == "u-super"


# Codex round 8 R8-A: the answer of _points_task is what keeps an edit OPEN
# until the task is on the board (the door-level cases are in
# test_order_edit_recovery.py).

SPENT = {"ok": False, "reason": "balance_underflow", "delta": 10}


def test_it_says_whether_the_task_is_on_the_board(boards, monkeypatch):
    from api.routers.orders.edit_ops import _points_task

    kind = type(boards.tasks)
    real = kind.insert_one

    def refused(self, doc, *a, **k):
        if self.name == "tasks":
            raise ConnectionError("tasks unreachable")
        return real(self, doc, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(kind, "insert_one", refused)
        assert _points_task(dict(ORDER), dict(SPENT)) is False
    assert boards.tasks.count_documents({"source_ref": REF}) == 0
    assert _points_task(dict(ORDER), dict(SPENT)) is True
    # A task already open is the handoff: True, and nothing raised beside it.
    assert _points_task(dict(ORDER), dict(SPENT)) is True
    assert boards.tasks.count_documents({"source_ref": REF}) == 1
    # Nothing to raise or close: nothing owed.
    assert _points_task(dict(ORDER), {"ok": False, "reason": "ledger_read_failed"}) is True
    assert _points_task(dict(ORDER), {"ok": True, "clawed": 10}) is True
    assert boards.tasks.find_one({"source_ref": REF})["status"] == "COMPLETED"


def test_overlapping_runners_raise_one_task(boards, monkeypatch):
    """Two runners that both read 'no task yet' (two edits of one bill, or a
    runner whose lease lapsed under it) insert the same _id: the database keeps
    one, and both read it back as their handoff."""
    from api.routers.orders.edit_ops import _points_task

    kind = type(boards.tasks)
    real, other = kind.insert_one, []

    def insert(self, doc, *a, **k):
        if self.name == "tasks" and not other:
            other.append(None)
            other[0] = _points_task(dict(ORDER), dict(SPENT))  # inside this runner's window
        return real(self, doc, *a, **k)

    monkeypatch.setattr(kind, "insert_one", insert)
    mine = _points_task(dict(ORDER), dict(SPENT))
    assert boards.tasks.count_documents({"source_ref": REF}) == 1, "one task, not one per runner"
    assert mine is True and other == [True]


def test_a_later_edit_raises_it_again_after_an_admin_closed_it(boards):
    """Unchanged by R8-A: a task an admin closed stays closed, and a later edit
    that still cannot take the points raises a new one."""
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(ORDER), dict(SPENT)) is True
    boards.tasks.update_one({"source_ref": REF}, {"$set": {"status": "COMPLETED"}})
    assert _points_task(dict(ORDER), dict(SPENT)) is True
    rows = sorted(t["status"] for t in boards.tasks.find({"source_ref": REF}))
    assert rows == ["COMPLETED", "OPEN"]


# Verifier 11-30 (D81 stale figure): the open task says what head office must
# decide NOW. A later edit that changes the points owed rewrites its figure;
# a later edit after which nothing is owed closes it saying what happened,
# never "IMS took back" when nothing was taken.

TOOK = "IMS took back the points this bill no longer earns."


def _row(db):
    rows = list(db.tasks.find({"source_ref": REF}))
    assert len(rows) == 1, rows
    return rows[0]


def test_a_later_edit_rewrites_the_figure_on_the_open_task(boards):
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(ORDER), dict(SPENT)) is True
    assert _points_task(dict(ORDER), {**SPENT, "delta": 20}) is True
    row = _row(boards)
    assert row["status"] == "OPEN"
    assert "20 loyalty points" in row["title"] and "by 20" in row["description"]
    assert row["payload"]["points"] == 20 and row["payload"]["owed"] is False
    # The claw recorded but not yet moved: the task now says IMS takes them.
    assert _points_task(dict(ORDER), {"ok": False, "reason": "claw_move_underflow", "delta": 20}) is True
    row = _row(boards)
    assert row["payload"]["owed"] is True and "IMS has recorded taking them back" in row["description"]


def test_a_figure_that_could_not_be_rewritten_keeps_the_edit_owed(boards, monkeypatch):
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(ORDER), dict(SPENT)) is True
    kind = type(boards.tasks)
    real = kind.update_many

    def refused(self, *a, **k):
        if self.name == "tasks":
            raise ConnectionError("tasks unreachable")
        return real(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(kind, "update_many", refused)
        assert _points_task(dict(ORDER), {**SPENT, "delta": 20}) is False
    assert _row(boards)["payload"]["points"] == 10
    assert _points_task(dict(ORDER), {**SPENT, "delta": 20}) is True
    assert _row(boards)["payload"]["points"] == 20


@pytest.mark.parametrize("raised,settled,taken", [
    (SPENT, {"ok": True, "clawed": 10}, True),          # the balance now covered it
    (SPENT, {"ok": True, "clawed": 0}, False),          # a later edit: the bill earns them again
    ({"ok": False, "reason": "claw_move_underflow", "delta": 10},
     {"ok": True, "clawed": 0}, True),                  # the recorded claw's move landed
    (SPENT, {"ok": True, "clawed": 0, "skipped_reason": "already_reversed"}, False),
])
def test_the_closing_note_says_what_happened(boards, raised, settled, taken):
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(ORDER), dict(raised)) is True
    assert _points_task(dict(ORDER), dict(settled)) is True
    row = _row(boards)
    assert row["status"] == "COMPLETED" and row["completed_by"] == "system"
    assert (row["completion_notes"] == TOOK) is taken, row["completion_notes"]
    if not taken:
        assert "took nothing back" in row["completion_notes"]


def test_a_rewrite_that_finds_the_task_closed_is_not_the_handoff(boards, monkeypatch):
    """Verifier 11-30: an Admin closes the old-figure task between the rewrite
    and its read-back. The read-back found no task and answered True (all of
    nothing), so the edit settled with its new figure on no task. Now it is
    False, as on the create path, and the next runner raises the task."""
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(ORDER), dict(SPENT)) is True
    kind = type(boards.tasks)
    real = kind.update_many

    def closed_by_an_admin(self, flt, *a, **k):
        if self.name == "tasks":
            self.update_one({"source_ref": REF}, {"$set": {"status": "COMPLETED"}})
            return real(self, flt, *a, **k)
        return real(self, flt, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(kind, "update_many", closed_by_an_admin)
        assert _points_task(dict(ORDER), {**SPENT, "delta": 20}) is False
    assert _points_task(dict(ORDER), {**SPENT, "delta": 20}) is True
    rows = [t for t in boards.tasks.find({"source_ref": REF}) if t["status"] == "OPEN"]
    assert len(rows) == 1 and rows[0]["payload"]["points"] == 20


def test_another_customers_task_is_left_for_head_office(boards):
    """Verifier 11-30: a task about the customer the bill moved off, on which
    IMS recorded nothing (balance_underflow), is neither closed nor rewritten by
    an answer about the bill's new customer; a recorded claw's task (owed) is
    closed once the answer says every claw moved."""
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(ORDER), dict(SPENT)) is True
    moved = {**ORDER, "customer_id": "C-2"}
    assert _points_task(moved, {"ok": True, "clawed": 0, "customer_id": "C-2"}) is True
    assert _row(boards)["status"] == "OPEN"
    assert _points_task(moved, {**SPENT, "delta": 5, "customer_id": "C-2"}) is False
    row = _row(boards)
    assert row["status"] == "OPEN" and row["payload"] == {**row["payload"], "customer_id": "C-1", "points": 10}
    boards.tasks.update_one({"source_ref": REF}, {"$set": {"payload.owed": True}})
    assert _points_task(moved, {"ok": True, "clawed": 0, "customer_id": "C-2"}) is True
    row = _row(boards)
    assert row["status"] == "COMPLETED" and row["completion_notes"] == TOOK


# Verifier V1 of c89f4888 (D81): an answer about a bill that has since been
# edited again never closes, lowers or raises the task. Two layers, each tested
# on its own: the bill is re-read right before each write (`orders`), and the
# write itself matches no task a newer bill wrote (`bill_ops`).

V1, V2 = {**ORDER, "edit_ops": ["op-1"]}, {**ORDER, "edit_ops": ["op-1", "op-2"]}


def test_a_stale_answer_matches_no_task_a_newer_bill_wrote(boards):
    """No bill re-read here: the write's own filter is what holds. The task a
    newer bill wrote (20 owed) is neither closed as 'system' nor rewritten down
    to 10 by an answer about the bill one edit older."""
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(V2), {**SPENT, "delta": 20}) is True
    assert _points_task(dict(V1), {"ok": True, "clawed": 0}) is False
    assert _points_task(dict(V1), dict(SPENT)) is False
    row = _row(boards)
    assert (row["status"], row["payload"]["points"], row["payload"].get("bill_ops")) == ("OPEN", 20, 2), row
    # The answer about the bill as it stands still closes it, truthfully.
    assert _points_task(dict(V2), {"ok": True, "clawed": 0}) is True
    assert _row(boards)["status"] == "COMPLETED"


class _Bills:
    """The order repository as settle passes it: the bill as it stands now."""

    def __init__(self, bill):
        self.bill = bill

    def find_by_id(self, order_id):
        return dict(self.bill) if order_id == self.bill["order_id"] else None


@pytest.mark.parametrize("answer", [{"ok": True, "clawed": 0}, {**SPENT, "delta": 5}, {**SPENT, "delta": 20}])
def test_an_answer_about_a_bill_that_moved_writes_nothing(boards, answer):
    """The task was written for the bill this runner read (so the filter alone
    would let the write through), but another edit has landed since: nothing is
    closed or rewritten, and the edit stays owed."""
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(V1), dict(SPENT), _Bills(V1)) is True
    before = _row(boards)
    assert _points_task(dict(V1), dict(answer), _Bills(V2)) is False
    assert _row(boards) == before
    assert _points_task(dict(V1), dict(answer), _Bills(V1)) is True  # not moved: it writes


def test_a_stale_answer_raises_no_task(boards):
    from api.routers.orders.edit_ops import _points_task

    assert _points_task(dict(V1), dict(SPENT), _Bills(V2)) is False
    assert boards.tasks.count_documents({"source_ref": REF}) == 0


def test_a_stale_runner_that_wins_the_insert_is_rewritten_by_the_newer_one(boards, monkeypatch):
    """Two runners read 'no task yet'; the one about the OLDER bill (10 owed)
    lands its insert inside the newer one's window (20 owed). Before, the newer
    runner read back 'a task is there' and settled on the smaller figure. Now
    its read-back must say ITS figure, so it rewrites the stale one."""
    from api.routers.orders.edit_ops import _points_task

    kind = type(boards.tasks)
    real, other = kind.insert_one, []

    def insert(self, doc, *a, **k):
        if self.name == "tasks" and not other:
            other.append(None)
            other[0] = _points_task(dict(V1), dict(SPENT))  # the stale runner lands first
        return real(self, doc, *a, **k)

    monkeypatch.setattr(kind, "insert_one", insert)
    assert _points_task(dict(V2), {**SPENT, "delta": 20}) is True
    assert other == [True]
    row = _row(boards)
    assert (row["status"], row["payload"]["points"], row["payload"].get("bill_ops")) == ("OPEN", 20, 2), row
