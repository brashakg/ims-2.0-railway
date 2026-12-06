"""D160 guard: a role the policy registry names as a WRITER of a key must be
let through by the settings PUT/DELETE middleware row, or the Settings help
advertises a door the API slams shut (Codex 2026-12-05: Area Manager was
listed as a till-variance writer, yet every PUT got 403 before the handler).

The fix is always to narrow the registry (owner D160: never widen the
middleware to make a listed role work). No emoji (Windows cp1252).
"""
from api.services import rbac_policy
from api.services.policy_registry import REGISTRY


def _specs():
    return REGISTRY.values() if isinstance(REGISTRY, dict) else REGISTRY


def test_every_registry_writer_passes_the_settings_middleware():
    unreachable = []
    for spec in _specs():
        path = f"/api/v1/settings/policies/{spec.key}"
        for role in spec.write_roles:
            for method in ("PUT", "DELETE"):
                if not rbac_policy.check_access(method, path, [role]):
                    unreachable.append((spec.key, role, method))
    assert unreachable == []


def test_area_manager_views_but_never_writes_till_variance():
    spec = next(s for s in _specs() if s.key == "till.variance_tolerance_paisa")
    assert "AREA_MANAGER" not in spec.write_roles
    assert {"SUPERADMIN", "ADMIN", "STORE_MANAGER"} <= set(spec.write_roles)
    path = "/api/v1/settings/policies/till.variance_tolerance_paisa"
    assert rbac_policy.check_access("GET", path, ["AREA_MANAGER"])
    assert not rbac_policy.check_access("PUT", path, ["AREA_MANAGER"])
