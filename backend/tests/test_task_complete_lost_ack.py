"""DEC05 TASK-COMPLETE-ACK: a completion that landed but whose answer was lost
tells staff to open the task and check it, never "Failed to complete"; the
re-press reads the durable COMPLETED state and adds no second completion."""

from api.routers import tasks as tasks_mod
from test_task_visibility import uid, world  # noqa: F401  (world is the fixture)


def test_lost_completion_ack_says_check_the_task_and_retry_adds_nothing(world, monkeypatch):
    as_role, db = world
    repo = tasks_mod.get_task_repository()
    real = repo.update

    def landed_but_unconfirmed(task_id, data, *args, **kwargs):
        real(task_id, data, *args, **kwargs)
        return False  # BaseRepository.update's answer when the ACK is lost

    monkeypatch.setattr(repo, "update", landed_but_unconfirmed)
    path = "/api/v1/tasks/P-SALES_STAFF/complete"
    first = as_role("SALES_STAFF").patch(path, json={"completion_notes": "done it"})
    assert first.status_code == 503, first.text
    assert first.json()["detail"] == tasks_mod._NOT_SAVED
    saved = db.tasks.find_one({"task_id": "P-SALES_STAFF"})
    assert saved["status"] == "COMPLETED" and saved["completed_by"] == uid("SALES_STAFF")
    assert sum(h.get("action") == "completed" for h in saved["history"]) == 1

    monkeypatch.setattr(repo, "update", real)
    retry = as_role("SALES_STAFF").patch(path, json={"completion_notes": "done it"})
    assert retry.status_code == 400 and "COMPLETED" in retry.json()["detail"], retry.text
    assert db.tasks.find_one({"task_id": "P-SALES_STAFF"}) == saved


import pytest  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from api import dependencies as deps  # noqa: E402


@pytest.mark.parametrize("door", ["complete", "cancel"])
def test_lost_close_ack_on_a_flag_task_settles_its_flags_on_the_re_press(world, monkeypatch, door):
    """The close landed but its answer was lost (503), so on_task_closed never
    ran; the re-press reads the terminal task (400) and settles the flags it
    left open, so none stay 'open' on a closed task for good."""
    as_role, db = world
    tid = "P-SALES_STAFF"
    db.tasks.update_one({"task_id": tid}, {"$set": {"payload": {"kind": "catalog_flag"}}})
    db.products.insert_one({"product_id": "p1", "flags": [
        {"flag_id": "f1", "task_id": tid, "status": "open"},
        {"flag_id": "f2", "task_id": "other-task", "status": "open"},
    ]})
    monkeypatch.setattr(deps, "get_product_repository", lambda: SimpleNamespace(collection=db.products))
    repo = tasks_mod.get_task_repository()
    real = repo.update

    def landed_but_unconfirmed(task_id, data, *args, **kwargs):
        real(task_id, data, *args, **kwargs)
        return False

    path, method, body, final, flag = {
        "complete": (f"/api/v1/tasks/{tid}/complete", "patch", {"completion_notes": "fixed it"}, "COMPLETED", "fixed"),
        "cancel": (f"/api/v1/tasks/{tid}", "patch", {"status": "CANCELLED"}, "CANCELLED", "withdrawn"),
    }[door]
    monkeypatch.setattr(repo, "update", landed_but_unconfirmed)
    first = getattr(as_role("ADMIN"), method)(path, json=body)
    assert first.status_code == 503, first.text
    assert db.tasks.find_one({"task_id": tid})["status"] == final
    assert db.products.find_one({"product_id": "p1"})["flags"][0]["status"] == "open"

    monkeypatch.setattr(repo, "update", real)
    task_before = db.tasks.find_one({"task_id": tid})
    retry = getattr(as_role("ADMIN"), method)(path, json=body)
    assert retry.status_code == 400, retry.text
    flags = db.products.find_one({"product_id": "p1"})["flags"]
    assert [f["status"] for f in flags] == [flag, "open"]  # only this task's flag
    assert flags[0]["fixed_by"] == "u-admin"
    assert db.tasks.find_one({"task_id": tid}) == task_before  # task untouched


@pytest.mark.parametrize("door", ["complete", "cancel"])
def test_re_press_by_a_non_fixer_on_a_closed_flag_task_is_refused_and_leaves_flags_open(world, monkeypatch, door):
    """The re-press settles flags only for people who may clear a flag
    (catalog_flags.clears_flags: ADMIN / CATALOG_MANAGER / SUPERADMIN). A shop
    manager re-pressing Cancel/Complete on an already-closed catalogue-flag
    task gets 403 and the flag stays 'open' -- never 400 with it withdrawn."""
    as_role, db = world
    tid = "P-SALES_STAFF"
    final = {"complete": "COMPLETED", "cancel": "CANCELLED"}[door]
    db.tasks.update_one({"task_id": tid}, {"$set": {"payload": {"kind": "catalog_flag"}, "status": final}})
    db.products.insert_one({"product_id": "p1", "flags": [{"flag_id": "f1", "task_id": tid, "status": "open"}]})
    monkeypatch.setattr(deps, "get_product_repository", lambda: SimpleNamespace(collection=db.products))
    path, body = {
        "complete": (f"/api/v1/tasks/{tid}/complete", {"completion_notes": "fixed it"}),
        "cancel": (f"/api/v1/tasks/{tid}", {"status": "CANCELLED"}),
    }[door]
    task_before = db.tasks.find_one({"task_id": tid})
    resp = as_role("STORE_MANAGER").patch(path, json=body)
    assert resp.status_code == 403, resp.text
    assert db.products.find_one({"product_id": "p1"})["flags"][0]["status"] == "open"
    assert db.tasks.find_one({"task_id": tid}) == task_before


def test_lost_acknowledge_ack_says_check_the_task_and_re_press_reads_the_stored_state(world, monkeypatch):
    """The sibling door: POST /tasks/{id}/acknowledge answered 500 "Failed to
    acknowledge task" for a write that landed. Same _saved rule as every other
    task write; the re-press reads the stored IN_PROGRESS and writes nothing."""
    as_role, db = world
    repo = tasks_mod.get_task_repository()
    real = repo.update

    def landed_but_unconfirmed(task_id, data, *args, **kwargs):
        real(task_id, data, *args, **kwargs)
        return False

    monkeypatch.setattr(repo, "update", landed_but_unconfirmed)
    path = "/api/v1/tasks/P-SALES_STAFF/acknowledge"
    first = as_role("SALES_STAFF").post(path)
    assert first.status_code == 503, first.text
    assert first.json()["detail"] == tasks_mod._NOT_SAVED
    saved = db.tasks.find_one({"task_id": "P-SALES_STAFF"})
    assert saved["status"] == "IN_PROGRESS" and saved["acknowledged_by"] == uid("SALES_STAFF")

    monkeypatch.setattr(repo, "update", real)
    retry = as_role("SALES_STAFF").post(path)
    assert retry.status_code == 200 and retry.json()["message"] == "Task already acknowledged", retry.text
    assert db.tasks.find_one({"task_id": "P-SALES_STAFF"}) == saved


def test_a_confirmed_acknowledge_still_answers_200(world):
    as_role, db = world
    resp = as_role("SALES_STAFF").post("/api/v1/tasks/P-SALES_STAFF/acknowledge")
    assert resp.status_code == 200 and resp.json()["message"] == "Task acknowledged", resp.text
    assert db.tasks.find_one({"task_id": "P-SALES_STAFF"})["status"] == "IN_PROGRESS"


def test_one_task_read_carries_the_same_people_names_as_the_list(world, monkeypatch):
    """UXP-22: the panel re-reads ONE task after a save. That read names the
    people exactly as the list does, so the kept task never shows user ids."""
    as_role, db = world
    db.users.update_one({"user_id": uid("SALES_STAFF")}, {"$set": {"full_name": "Asha Sales"}})
    db.users.update_one({"user_id": "u-mgr"}, {"$set": {"full_name": "Meera Manager"}})
    db.tasks.update_one({"task_id": "P-SALES_STAFF"}, {"$set": {"assigned_by": "u-mgr"}})
    monkeypatch.setattr(tasks_mod, "get_db", lambda: db)
    c = as_role("SALES_STAFF")
    one = c.get("/api/v1/tasks/P-SALES_STAFF").json()
    assert (one["assigned_to_name"], one["assigned_by_name"]) == ("Asha Sales", "Meera Manager")
    listed = next(t for t in c.get("/api/v1/tasks").json()["tasks"] if t["task_id"] == "P-SALES_STAFF")
    assert (listed["assigned_to_name"], listed["assigned_by_name"]) == ("Asha Sales", "Meera Manager")
    assert c.get("/api/v1/tasks/P-PEER").status_code == 404  # a colleague's task stays closed
