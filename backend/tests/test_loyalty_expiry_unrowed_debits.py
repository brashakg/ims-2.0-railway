"""
IMS 2.0 - the loyalty expiry run never sheds used points and survives a
text-dated ledger row (F-1438-B, decision D143)
=========================================================================
Nothing calls POST /loyalty/expire yet (D138). Before anyone switches it on:

(1) Over-expiry. Due lot A=100, valid lot B=100, balance 200. A manual credit
    of 50 lands on the balance without its ledger row, then a bill redeem of 50
    lands under money_guard key ``redeem:<order>`` without its REDEEM row. The
    ledger the run reads still says A=100, B=100 and the balance 200 agrees, so
    the run debited 100 from A -- but FIFO had already charged the redeem to A:
    50 valid points lost for good. Now the run counts a ``redeem:`` debit with
    no REDEEM row as used points (the rule ``_bill_redeemed`` applies), and a
    lot WAITS (503 naming it) when the balance is ABOVE the ledger as well as
    below.

(2) Crash. ``family_wallet`` wrote POOL_EARN / POOL_REDEEM ledger rows with a
    text created_at. Sorting one customer's ledger raised TypeError outside the
    per-customer guard: the run answered 500 and skipped every later customer.
    Now text and datetime created_at sort as the same UTC instant, the FIFO runs
    inside the guard (one bad customer is listed in a 503, the others finish),
    and family_wallet writes new rows with the UTC datetime.

Every route test runs on TWO stores: ``memory`` (the strict in-memory double)
and ``real`` (a genuine pymongo database; CI's mongo service on 27017, or on a
PC ``CI=1 IMS_TEST_MONGO_PORT=27084 IMS_TEST_MONGO_DB=<scratch name>``; the
test DROPS that database). Every test asserts the STORED account and ledger.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("JWT_SECRET_KEY", "test-key-loyalty-expiry-unrowed")

URL = "/api/v1/loyalty/expire"
T0 = datetime(2026, 1, 1)
DUE = datetime(2026, 1, 31)
LATER = datetime(2099, 1, 1)

REAL_HOST = "127.0.0.1"
REAL_PORT = os.environ.get("IMS_TEST_MONGO_PORT") or ("27017" if os.environ.get("CI") else "")
REAL_DB = os.environ.get("IMS_TEST_MONGO_DB") or f"ims_test_loyalty_unrowed_{os.getpid()}"
# Out of the fixture source on purpose (conftest skips fixtures that open a
# client with this option when no Mongo answers on the default port).
_CLIENT_OPTIONS = {"serverSelectionTimeoutMS": 2000}


def _earn(txn_id, points, customer_id, created=T0, expires=DUE):
    return {"_id": txn_id, "txn_id": txn_id, "type": "EARN", "points": points,
            "customer_id": customer_id, "created_at": created, "expires_at": expires}


@pytest.fixture(params=["memory", "real"])
def env(request, monkeypatch):
    from api.routers import loyalty as loyalty_mod
    from database.repositories.loyalty_repository import (
        LoyaltyAccountRepository,
        LoyaltyTransactionRepository,
    )

    client = None
    if request.param == "real":
        if not REAL_PORT:
            pytest.skip("no local Mongo given (IMS_TEST_MONGO_PORT)")
        import pymongo

        client = pymongo.MongoClient(REAL_HOST, int(REAL_PORT), **_CLIENT_OPTIONS)
        client.drop_database(REAL_DB)
        db = client[REAL_DB]
        assert db.name == REAL_DB
        txns, accounts = db["loyalty_transactions"], db["loyalty_accounts"]
    else:
        from strict_fakes import StrictCollection

        txns = StrictCollection("loyalty_transactions")
        accounts = StrictCollection("loyalty_accounts")
    t_repo, a_repo = LoyaltyTransactionRepository(txns), LoyaltyAccountRepository(accounts)
    monkeypatch.setattr(loyalty_mod, "get_loyalty_transaction_repository", lambda: t_repo)
    monkeypatch.setattr(loyalty_mod, "get_loyalty_account_repository", lambda: a_repo)
    monkeypatch.setattr(loyalty_mod, "get_audit_repository", lambda: None)

    class Env:
        pass

    e = Env()
    e.txns, e.accounts, e.t_repo, e.a_repo = txns, accounts, t_repo, a_repo

    def seed(customer_id, *rows, balance=None):
        for row in rows:
            txns.insert_one(dict(row))
        accounts.insert_one({
            "_id": customer_id, "customer_id": customer_id,
            "balance_points": (sum(r["points"] for r in rows if r["type"] == "EARN")
                               if balance is None else balance),
        })
    e.seed = seed
    e.balance = lambda cid: accounts.find_one({"customer_id": cid})["balance_points"]
    e.expire_rows = lambda cid: list(txns.find({"customer_id": cid, "type": "EXPIRE"}))
    e.marked = lambda lot_id: bool(txns.find_one({"txn_id": lot_id}).get("expired"))
    yield e
    if client is not None:
        client.drop_database(REAL_DB)
        client.close()


def _two_lots(env, cid):
    """Due lot A=100, valid lot B=100 (later, expires in 2099), balance 200."""
    env.seed(cid, _earn(f"A-{cid}", 100, cid),
             _earn(f"B-{cid}", 100, cid, created=T0 + timedelta(days=5), expires=LATER))


def _credit_without_row(env, cid, points):
    """POST /loyalty/adjust (or the referral reward) whose txns.create failed:
    the balance moved, its ledger row never landed."""
    env.a_repo.adjust_balance(cid, delta_points=points)


def _bill_redeem_without_row(env, cid, order_id, points):
    """The bill redeem's guarded debit (the real try_debit under redeem:<order>,
    as /loyalty/redeem calls it) whose REDEEM row insert failed (503
    redeem_not_recorded)."""
    assert env.a_repo.try_debit(
        cid, points, delta_lifetime_redeemed=points,
        idempotency_key=f"redeem:{order_id}",
        ledger_extra={"requested_points": points, "rupee_value": float(points),
                      "was_capped": False, "created_by": "staff-1"},
    ) is not None


# ---------------------------------------------------------------------------
# (1) over-expiry: never shed points a redeem already used
# ---------------------------------------------------------------------------


def test_unrowed_credit_and_unrowed_bill_redeem_never_shed_the_valid_lot(client, auth_headers, env):
    """THE reported case. Before: 200 {1, 100}, balance 100 -- 50 of the
    customer's 150 valid points (B 100 + the 50 credit) gone for good."""
    _two_lots(env, "c1")
    _credit_without_row(env, "c1", 50)
    _bill_redeem_without_row(env, "c1", "ORD-1", 50)
    assert env.balance("c1") == 200

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 503, res.text
    assert res.json()["detail"]["incomplete_lots"] == ["A-c1"]
    assert env.balance("c1") == 200 and env.expire_rows("c1") == []
    assert env.marked("A-c1") is False
    # A retry changes nothing: the account still disagrees with its ledger.
    assert client.post(URL, headers=auth_headers).status_code == 503
    assert env.balance("c1") == 200 and env.expire_rows("c1") == []


def test_unrowed_bill_redeem_is_counted_as_used_points(client, auth_headers, env):
    """Only the redeem's row is missing: balance 150, ledger A=100 B=100. FIFO
    charges the redeem to A, so A sheds its real 50 and B keeps 100; never 100
    from A, never a second debit on the retry."""
    _two_lots(env, "c2")
    _bill_redeem_without_row(env, "c2", "ORD-2", 50)

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json() == {"expired_txns": 1, "points_expired": 50}
    assert env.balance("c2") == 100
    assert [(r["source_earn_txn_id"], r["points"]) for r in env.expire_rows("c2")] == [("A-c2", 50)]
    assert client.post(URL, headers=auth_headers).json() == {"expired_txns": 0, "points_expired": 0}
    assert env.balance("c2") == 100


def test_redeem_row_written_later_is_not_counted_twice(client, auth_headers, env):
    """The REDEEM row of the debit lands (a tender or cancel completes it)
    before the run: the debit and its row are one redemption, counted once."""
    _two_lots(env, "c3")
    _bill_redeem_without_row(env, "c3", "ORD-3", 50)
    from api.routers.loyalty import _complete_redeem_row, _redeem_claim

    claim = _redeem_claim(env.accounts.find_one({"customer_id": "c3"}), "redeem:ORD-3")
    _complete_redeem_row(env.t_repo, "c3", "ORD-3", claim)
    assert len(list(env.txns.find({"customer_id": "c3", "type": "REDEEM"}))) == 1

    assert client.post(URL, headers=auth_headers).json() == {"expired_txns": 1, "points_expired": 50}
    assert env.balance("c3") == 100


def test_unrowed_redeem_debit_without_a_time_makes_the_lots_wait(client, auth_headers, env):
    """A redeem debit whose marker carries no readable time cannot be placed
    in FIFO order; the run never guesses: the customer's lots wait."""
    _two_lots(env, "c7")
    _bill_redeem_without_row(env, "c7", "ORD-7", 50)
    marks = env.accounts.find_one({"customer_id": "c7"})["money_ledger"]
    for m in marks:
        m.pop("created_at", None)
    env.accounts.update_one({"customer_id": "c7"}, {"$set": {"money_ledger": marks}})

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 503, res.text
    assert res.json()["detail"]["incomplete_lots"] == ["A-c7"]
    assert env.balance("c7") == 150 and env.expire_rows("c7") == []


def test_balance_above_the_ledger_makes_the_lot_wait(client, auth_headers, env):
    """A credit with no ledger row: balance 250, ledger 200. The run cannot
    tell which lot the extra points belong to, so the lot waits (503 naming
    it) with nothing moved. Before: 200 {1, 100}."""
    _two_lots(env, "c4")
    _credit_without_row(env, "c4", 50)

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 503, res.text
    assert res.json()["detail"]["incomplete_lots"] == ["A-c4"]
    assert env.balance("c4") == 250 and env.expire_rows("c4") == []


def test_one_drifted_customer_waits_and_the_others_finish(client, auth_headers, env):
    _two_lots(env, "c5")
    _credit_without_row(env, "c5", 50)
    env.seed("c6", _earn("A-c6", 100, "c6"))

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 503
    detail = res.json()["detail"]
    assert detail["incomplete_lots"] == ["A-c5"]
    assert (detail["expired_txns"], detail["points_expired"]) == (1, 100)
    assert env.balance("c5") == 250 and env.balance("c6") == 0


# ---------------------------------------------------------------------------
# (2) a text created_at never crashes the run
# ---------------------------------------------------------------------------


def _pool_row(txn_id, cid, ttype, points, created_at):
    return {"_id": txn_id, "txn_id": txn_id, "household_id": "H1", "customer_id": cid,
            "type": ttype, "points": points, "rupee_value": None, "order_id": None,
            "reason": "pool", "expires_at": None, "created_by": "u1", "created_at": created_at}


def test_text_dated_pool_row_does_not_stop_the_run(client, auth_headers, env):
    """The verifier's case: customer X has a due EARN and a POOL_REDEEM row
    stamped as IST text; customer Y has a due EARN. Before: 500, both kept
    their points, no audit row."""
    env.seed("cx", _earn("A-cx", 100, "cx"),
             _pool_row("P-cx", "cx", "POOL_REDEEM", 30, "2026-01-10T10:00:00+05:30"))
    env.seed("cy", _earn("A-cy", 100, "cy"))

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json() == {"expired_txns": 2, "points_expired": 200}
    assert env.balance("cx") == 0 and env.balance("cy") == 0


def test_unreadable_created_at_lists_that_customer_and_finishes_the_others(
    client, auth_headers, env
):
    env.seed("cz", _earn("A-cz", 100, "cz"),
             {"_id": "R-cz", "txn_id": "R-cz", "type": "REDEEM", "points": 10,
              "customer_id": "cz", "created_at": "not a date"}, balance=90)
    env.seed("cw", _earn("A-cw", 100, "cw"))

    res = client.post(URL, headers=auth_headers)
    assert res.status_code == 503, res.text
    detail = res.json()["detail"]
    assert detail["incomplete_lots"] == ["A-cz"]
    assert (detail["expired_txns"], detail["points_expired"]) == (1, 100)
    assert env.balance("cz") == 90 and env.expire_rows("cz") == []
    assert env.balance("cw") == 0


def test_text_and_datetime_created_at_sort_as_the_same_utc_instant():
    from api.services.loyalty_engine import _txn_sort_key, expirable_points_by_lot

    naive_utc = {"txn_id": "x", "created_at": datetime(2026, 1, 10, 4, 30)}
    ist_text = {"txn_id": "x", "created_at": "2026-01-10T10:00:00+05:30"}
    assert _txn_sort_key(naive_utc) == _txn_sort_key(ist_text)
    # Ordering follows the instant, not the wall-clock text: the expiry of lot
    # A (text, 04:30 UTC) comes BEFORE lot B is earned (05:00 UTC), so it can
    # only shed A; B keeps all 100.
    ledger = [
        _earn("A", 100, "c", created=datetime(2026, 1, 1)),
        _earn("B", 100, "c", created=datetime(2026, 1, 10, 5, 0), expires=LATER),
        {"txn_id": "R", "type": "REDEEM", "points": 150, "customer_id": "c",
         "created_at": "2026-01-10T10:00:00+05:30"},
    ]
    # The redeem (04:30 UTC) can only use A's 100 (B did not exist yet) and the
    # extra 50 has no lot: B stays whole. Read as wall clock 10:00 it would
    # have eaten 50 of B.
    assert expirable_points_by_lot(ledger, datetime(2100, 1, 1)) == {"B": 100}


def test_family_wallet_ledger_rows_carry_the_utc_datetime(monkeypatch):
    from api.services import family_wallet
    from strict_fakes import StrictDB

    db = StrictDB()
    monkeypatch.setattr("api.services.family_wallet.utc_now_naive",
                        lambda: datetime(2026, 11, 29, 3, 0))
    family_wallet._loyalty_txn(db, txn_id="T1", household_id="H1", customer_id="c1",
                               ttype="POOL_EARN", points=10, order_id=None,
                               reason="r", actor="u1")
    row = db.get_collection("loyalty_transactions").find_one({"txn_id": "T1"})
    assert row["created_at"] == datetime(2026, 11, 29, 3, 0)
