"""STORE-B4-02 (Codex 2026-12-05): the manager's Leave Requests card showed
no employee. A leave row stores only employee_id (apply_leave never wrote a
name), so GET /hr/leaves must name it from the user record, falling back to
the stable id. Store scope is unchanged: a foreign-shop row is still never
returned. No emoji (Windows cp1252)."""
import asyncio

from api.routers import hr as hr_mod


class _Repo:
    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]

    def find_many(self, filter=None, sort=None, skip=0, limit=100):
        out = []
        for r in self.rows:
            ok = True
            for k, v in (filter or {}).items():
                if isinstance(v, dict) and "$in" in v:
                    ok = ok and r.get(k) in v["$in"]
                else:
                    ok = ok and r.get(k) == v
            if ok:
                out.append(dict(r))
        return out[:limit]


_USERS = [
    {"user_id": "E1", "full_name": "Asha Kumari", "name": "asha"},
    {"user_id": "E2", "name": "Bina Only-Name"},
    {"user_id": "E9", "full_name": "Foreign Person"},
]
# Rows as apply_leave writes them: employee_id, no employee_name.
_LEAVES = [
    {"leave_id": "L1", "employee_id": "E1", "store_id": "S-A", "status": "PENDING"},
    {"leave_id": "L2", "employee_id": "E2", "store_id": "S-A", "status": "APPROVED"},
    {"leave_id": "L3", "employee_id": "GHOST", "store_id": "S-A", "status": "PENDING"},
    {"leave_id": "L9", "employee_id": "E9", "store_id": "S-B", "status": "PENDING"},
]
_MANAGER = {
    "user_id": "M1",
    "roles": ["STORE_MANAGER"],
    "store_ids": ["S-A"],
    "active_store_id": "S-A",
}


def _list(monkeypatch, user=_MANAGER):
    monkeypatch.setattr(hr_mod, "get_leave_repository", lambda: _Repo(_LEAVES))
    monkeypatch.setattr(hr_mod, "get_user_repository", lambda: _Repo(_USERS))
    return asyncio.run(
        hr_mod.list_leaves(employee_id=None, status=None, store_id=None, current_user=user)
    )


def test_manager_sees_who_asked_for_leave_before_deciding(monkeypatch):
    body = _list(monkeypatch)
    names = {lv["leave_id"]: lv["employee_name"] for lv in body["leaves"]}
    assert names == {"L1": "Asha Kumari", "L2": "Bina Only-Name", "L3": "GHOST"}


def test_foreign_shop_leave_stays_out_of_reach(monkeypatch):
    body = _list(monkeypatch)
    assert "L9" not in {lv["leave_id"] for lv in body["leaves"]}
    assert "Foreign Person" not in str(body)


class _BrokenUsers:
    def find_many(self, *a, **k):
        raise RuntimeError("users collection unavailable")


def test_a_failed_name_lookup_falls_back_to_the_id_never_blank(monkeypatch):
    monkeypatch.setattr(hr_mod, "get_leave_repository", lambda: _Repo(_LEAVES))
    monkeypatch.setattr(hr_mod, "get_user_repository", lambda: _BrokenUsers())
    body = asyncio.run(
        hr_mod.list_leaves(employee_id=None, status=None, store_id=None, current_user=_MANAGER)
    )
    names = {lv["leave_id"]: lv["employee_name"] for lv in body["leaves"]}
    assert names == {"L1": "E1", "L2": "E2", "L3": "GHOST"}


def test_a_stored_employee_name_is_kept(monkeypatch):
    rows = [dict(_LEAVES[0], employee_name="Asha (as filed)")]
    monkeypatch.setattr(hr_mod, "get_leave_repository", lambda: _Repo(rows))
    monkeypatch.setattr(hr_mod, "get_user_repository", lambda: _Repo(_USERS))
    body = asyncio.run(
        hr_mod.list_leaves(employee_id=None, status=None, store_id=None, current_user=_MANAGER)
    )
    assert [lv["employee_name"] for lv in body["leaves"]] == ["Asha (as filed)"]
