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
