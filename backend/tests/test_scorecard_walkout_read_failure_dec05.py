"""
IMS 2.0 - STORE-F03-SIB1: a FAILED walkout read is not "zero walkouts"
=======================================================================
Money door: a daily points row feeds eligibility and the incentive payout.

When a manager saves today's row without typing a conversion figure the engine
reads the day's walkouts (and the prior 90 days for retro credit). On main a
read ERROR was swallowed twice (repository -> [] and engine -> []), so:
  * failed today-read  -> scored as zero walkouts -> full 20 points, row saved
  * failed 90-day read -> retro credit dropped    -> under-scored, row saved

Required: either failed read REFUSES the save (503, "could not be read ...
this entry was not saved") and NO row is written; a healthy read scores exactly as
before; a genuinely empty day still scores 20; the manager override (explicit
conversion) and the role / store boundaries are unchanged.

Every test drives the REAL route + REAL WalkoutRepository; only the walkouts
collection's ``find`` is made to raise for the chosen window.
"""
from __future__ import annotations

import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test")
os.environ.setdefault("ENVIRONMENT", "test")

from test_n3_footfall import (  # noqa: E402,F401  (patched is a fixture)
    OTHER_STORE,
    STORE,
    _hdr,
    _today,
    _yesterday,
    patched,
)

URL = "/api/v1/incentive/points/daily"
MGR = ("MGR", ["STORE_MANAGER"])


class _ReadFault(Exception):
    """Stands in for a pymongo read error (network / timeout / not primary)."""


class _FailingFind:
    """Wraps the walkouts collection: ``find`` raises for the chosen window.
    window: 'today' (date_from == date_to), 'prior' (the 90-day range) or
    'all'. Everything else passes through to the real fake collection."""

    def __init__(self, inner, window):
        self._inner = inner
        self._window = window
        self.find_calls = 0

    def find(self, filt=None, *args, **kwargs):
        self.find_calls += 1
        rng = (filt or {}).get("date_str") or {}
        is_today = rng.get("$gte") == rng.get("$lte")
        if (
            self._window == "all"
            or (self._window == "today" and is_today)
            or (self._window == "prior" and not is_today)
        ):
            raise _ReadFault("simulated walkout read failure")
        return self._inner.find(filt, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _scores(conversion=None):
    # Non-conversion categories sum to 53 (9+9+8+10+9+0+0+8).
    return {
        "attendance": 9, "conversion": conversion, "task": 9, "visufit": 8,
        "punctuality": 10, "behaviour": 9, "kicker_1": 0, "kicker_2": 0,
        "reviews": 8,
    }


def _seed(patched, *, walk_ins=10, walkouts_today=3, retro=0, staff="S1"):
    """Real stored state: `walk_ins` footfall, `walkouts_today` walkouts today,
    `retro` earlier walkouts that CONVERTED today (90-day retro credit)."""
    today = _today()
    if walk_ins:
        patched["walkin_repo"].set_per_staff(
            store_id=STORE, staff_id=staff, walk_ins=walk_ins,
            updated_by="MGR", date_str=today,
        )
    col = patched["db"].get_collection("walkouts")
    for i in range(walkouts_today):
        col.insert_one({
            "_id": f"WO-T-{staff}-{i}", "store_id": STORE, "date_str": today,
            "sales_person_id": staff, "result": "PENDING",
        })
    earlier = (date.fromisoformat(today) - timedelta(days=5)).isoformat()
    for i in range(retro):
        col.insert_one({
            "_id": f"WO-R-{staff}-{i}", "store_id": STORE, "date_str": earlier,
            "sales_person_id": staff, "result": "CONVERTED",
            "result_set_at": f"{today}T11:00:00",
        })


def _break_reads(patched, window):
    repo = patched["walkout_repo"]
    repo.collection = _FailingFind(repo.collection, window)
    return repo.collection


def _points_rows(patched):
    return list(patched["db"].get_collection("points_log").docs)


def _create_audits(patched):
    return [
        d for d in patched["db"].get_collection("audit_logs").docs
        if d.get("action") == "points.create"
    ]


def _post(client, staff="S1", conversion=None, day=None, who=MGR, params=None):
    return client.post(
        URL,
        json={"date": day or _today(), "staff_id": staff,
              "scores": _scores(conversion)},
        headers=_hdr(*who),
        params=params,
    )


# ---------------------------------------------------------------------------
# Controls: a healthy read scores exactly as on main
# ---------------------------------------------------------------------------


def test_healthy_read_scores_real_walkouts_and_saves(client, patched):
    """10 walk-ins, 3 walkouts, 1 retro -> round((10-3+1)/10*20) = 16."""
    _seed(patched, walk_ins=10, walkouts_today=3, retro=1)
    resp = _post(client)
    assert resp.status_code == 201, resp.text
    assert resp.json()["conversion"] == 16
    assert resp.json()["total"] == 53 + 16
    rows = _points_rows(patched)
    assert len(rows) == 1
    assert rows[0]["conversion"] == 16 and rows[0]["total"] == 69
    assert rows[0]["conversion_missing_footfall"] is False


def test_genuine_zero_walkout_day_still_scores_full(client, patched):
    """The read SUCCEEDED and found nothing: that is a real 20, unchanged."""
    _seed(patched, walk_ins=10, walkouts_today=0)
    resp = _post(client)
    assert resp.status_code == 201, resp.text
    assert resp.json()["conversion"] == 20
    assert len(_points_rows(patched)) == 1


def test_missing_footfall_is_still_the_422_refusal(client, patched):
    _seed(patched, walk_ins=0, walkouts_today=3)
    resp = _post(client)
    assert resp.status_code == 422, resp.text
    assert "footfall" in resp.json()["detail"].lower()
    assert _points_rows(patched) == []


# ---------------------------------------------------------------------------
# The fix: a failed read refuses the save and writes nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("window", ["today", "prior", "all"])
def test_failed_walkout_read_refuses_save_and_writes_no_row(
    client, patched, window
):
    """On main: 'today'/'all' saved a full 20 (true score 16); 'prior' saved
    14 (retro credit silently dropped). Now: 503, nothing stored."""
    _seed(patched, walk_ins=10, walkouts_today=3, retro=1)
    broken = _break_reads(patched, window)
    resp = _post(client)
    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert "could not be read" in detail.lower()
    assert "this entry was not saved" in detail.lower()
    assert "footfall" not in detail.lower()  # not the wrong-screen 422 text
    assert broken.find_calls >= 1  # the refusal came from the read itself
    assert _points_rows(patched) == []
    assert _create_audits(patched) == []


def test_retry_after_the_outage_saves_the_true_score_once(client, patched):
    _seed(patched, walk_ins=10, walkouts_today=3, retro=1)
    repo = patched["walkout_repo"]
    healthy = repo.collection
    _break_reads(patched, "today")
    assert _post(client).status_code == 503
    assert _points_rows(patched) == []
    repo.collection = healthy  # outage over
    resp = _post(client)
    assert resp.status_code == 201, resp.text
    assert resp.json()["conversion"] == 16
    rows = _points_rows(patched)
    assert len(rows) == 1 and rows[0]["conversion"] == 16
    assert len(_create_audits(patched)) == 1


def test_explicit_conversion_still_saves_during_the_outage(client, patched):
    """Manager override: an explicit figure never reaches the read."""
    _seed(patched, walk_ins=10, walkouts_today=3)
    broken = _break_reads(patched, "all")
    resp = _post(client, conversion=15)
    assert resp.status_code == 201, resp.text
    assert resp.json()["conversion"] == 15
    assert broken.find_calls == 0
    assert len(_points_rows(patched)) == 1


def test_past_date_never_reads_walkouts_so_is_unchanged(client, patched):
    """Past date + null conversion -> 0 as before (no auto-fill, no read)."""
    _seed(patched, walk_ins=10, walkouts_today=3)
    broken = _break_reads(patched, "all")
    resp = _post(client, day=_yesterday())
    assert resp.status_code == 201, resp.text
    assert resp.json()["conversion"] == 0
    assert broken.find_calls == 0


def test_bulk_save_reports_the_refusal_per_row_and_saves_the_rest(
    client, patched
):
    """The Daily Scorecard screen saves through /daily/bulk: the auto-fill row
    is refused with the 503 reason, the explicit-conversion row still saves."""
    _seed(patched, walk_ins=10, walkouts_today=3, staff="S1")
    _seed(patched, walk_ins=8, walkouts_today=0, staff="S2")
    _break_reads(patched, "today")
    resp = client.post(
        URL + "/bulk",
        json={"rows": [
            {"date": _today(), "staff_id": "S1", "scores": _scores(None)},
            {"date": _today(), "staff_id": "S2", "scores": _scores(12)},
        ]},
        headers=_hdr(*MGR),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["saved_count"] == 1 and body["failed_count"] == 1
    failure = body["failures"][0]
    assert failure["staff_id"] == "S1" and failure["status_code"] == 503
    assert "could not be read" in failure["detail"].lower()
    assert "this entry was not saved" in failure["detail"].lower()
    rows = _points_rows(patched)
    assert [r["staff_id"] for r in rows] == ["S2"]
    assert rows[0]["conversion"] == 12


# ---------------------------------------------------------------------------
# Role and store boundaries are unchanged (healthy and during the outage)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("window", [None, "all"])
def test_floor_staff_cannot_score_a_colleague(client, patched, window):
    _seed(patched, walk_ins=10, walkouts_today=3)
    broken = _break_reads(patched, window) if window else None
    resp = _post(client, staff="S1", who=("S2", ["SALES_STAFF"]))
    assert resp.status_code == 403, resp.text
    assert _points_rows(patched) == []
    if broken is not None:
        assert broken.find_calls == 0  # refused before any walkout read


def test_manager_foreign_store_override_is_ignored(client, patched):
    """A store manager's ?store_id=<foreign> is ignored: the row is scored
    from, and saved to, their OWN store (unchanged)."""
    _seed(patched, walk_ins=10, walkouts_today=3)
    patched["db"].get_collection("walkouts").insert_one({
        "_id": "WO-FOREIGN", "store_id": OTHER_STORE, "date_str": _today(),
        "sales_person_id": "S1", "result": "PENDING",
    })
    resp = _post(client, params={"store_id": OTHER_STORE})
    assert resp.status_code == 201, resp.text
    assert resp.json()["store_id"] == STORE
    assert resp.json()["conversion"] == 14  # own store's 3 walkouts only


# ---------------------------------------------------------------------------
# Engine + repository seams
# ---------------------------------------------------------------------------


def test_engine_raises_unreadable_not_none_or_zero():
    from api.services import scorecard_engine as eng

    class _Boom:
        def list_walkouts(self, **kwargs):
            raise _ReadFault("down")

    class _Walkin:
        def get_today(self, store_id, date_str):
            return {"per_staff": {"S1": 10}}

    with pytest.raises(eng.WalkoutsUnreadableError) as exc:
        eng.conversion_score(
            STORE, "2026-06-08", "S1", walkout_repo=_Boom(), walkin_repo=_Walkin()
        )
    assert exc.value.date_str == "2026-06-08"
    assert isinstance(exc.value.__cause__, _ReadFault)


def test_engine_asks_the_repository_for_strict_reads():
    """Both reads must pass strict=True: without it the real repository turns
    a read error into [] before the engine can see it."""
    from api.services import scorecard_engine as eng

    seen = []

    class _Repo:
        def list_walkouts(self, **kwargs):
            seen.append(kwargs.get("strict"))
            return []

    class _Walkin:
        def get_today(self, store_id, date_str):
            return {"per_staff": {"S1": 10}}

    assert eng.conversion_score(
        STORE, "2026-06-08", "S1", walkout_repo=_Repo(), walkin_repo=_Walkin()
    ) == 20
    assert seen == [True, True]


def test_repository_strict_raises_and_default_stays_fail_soft(patched):
    """strict=True surfaces the read error; the default (dashboards) is the
    historical fail-soft [] -- this PR does not change any other reader."""
    repo = patched["walkout_repo"]
    _break_reads(patched, "all")
    with pytest.raises(_ReadFault):
        repo.list_walkouts(store_id=STORE, strict=True)
    assert repo.list_walkouts(store_id=STORE) == []
