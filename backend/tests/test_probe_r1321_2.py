"""Probe (review round 2 of #1321): uneven give-back then undo."""
import pytest

from tests.test_transfer_per_piece import (  # noqa: F401
    ADMIN, MGR_BOK, _bills, _complete, _run, _scan_in, _shipped_box, _unit, _write_off, world,
)


def _box3(world):
    world["stock_units"].update_one({"stock_id": "SU-1"}, {"$set": {"unit_cost": 3000.0}})
    world["stock_units"].update_one({"stock_id": "SU-2"}, {"$set": {"unit_cost": 1000.0}})
    world["stock_units"].update_one({"stock_id": "SU-3"}, {"$set": {"unit_cost": 2000.0}})
    t = _shipped_box(world)
    _scan_in(t["id"], "BVQX002", user=MGR_BOK, damaged=True, reason="Cracked rim")
    _scan_in(t["id"], "BVQX003", user=MGR_BOK, damaged=True, reason="Cracked rim")
    _complete(t["id"], user=MGR_BOK)
    (inv,) = [b for b in _bills(world, t["id"]) if b.get("doc_type") != "TRANSFER_CREDIT_NOTE"]
    return t, inv


def _held(world, inv):
    rows = list(world["itc_writeoff_reversals"].find({"bill_id": inv["bill_id"]}))
    return round(sum((r.get("cgst") or 0) for r in rows
                     if r["kind"] == "REVERSAL" and not r.get("superseded")
                     or r["kind"] == "RECLAIM" and (r.get("topup") or r.get("trim") and not r.get("superseded"))), 2)


@pytest.mark.parametrize("back", ["SU-2", "SU-3"])
def test_two_kept_before_note_then_one_back(world, back):
    from api.routers import transfers
    from api.services import writeoff_itc

    t, inv = _box3(world)
    assert (inv["cgst_total"]) == 150.0
    _write_off(world, "SU-2")
    _write_off(world, "SU-3")
    _run(transfers.write_off_missing_piece(t["id"], "SU-1", ADMIN))
    print({r["_id"]: r["cgst"] for r in world["itc_writeoff_reversals"].find({"bill_id": inv["bill_id"]})})
    assert _held(world, inv) == 75.0
    writeoff_itc.undo_writeoff(world, _unit(world, back))
    print({r["_id"]: r["cgst"] for r in world["itc_writeoff_reversals"].find({"bill_id": inv["bill_id"]})})
    assert _held(world, inv) == 37.5
