"""F-1423-L (decisions D104, D131(1), D131(3)): the LIVE Shopify refund doors
-- the refunds/create webhook (AUTO) and the accountant's Confirm on the
returns screen -- check `uniq_shopify_refund_id` on `returns` STRICTLY, with
the one helper the order-history import uses
(shopify_refund._ensure_unique_refund_index(..., strict=True)).

Before (main 5cc4a1b8): the doors called it fail-soft, so with the index
missing (or not confirmable) a door claimed and booked a credit note under a
claim that was no claim: nothing in the database stopped a second claim of
the same refund. Now the door books nothing (no credit note, no ledger row,
no returns doc): the webhook answers an error its inbox records failed and
retries, the Confirm answers 422 with the existing 'could not tell' wording
and its ONE instruction (confirm again after 15 minutes). With the index back
the same door books the refund once.

Unchanged: one claim (D125), CLAIM_UNREADABLE raises (D118), an import claim
is never re-claimed (D103(1)), one stock step (D129/D130).

mongomock here; the same scenarios on native Mongo in test_native_* (CI's
mongo service; locally IMS_NATIVE_MONGO_URL, a throwaway ims_claude_* db).
No emoji (cp1252).
"""
import os
import uuid

import mongomock
import pytest

os.environ.setdefault("JWT_SECRET_KEY", "test_x")
os.environ.setdefault("ENVIRONMENT", "test")

from test_import_refund_one_claim import (  # noqa: E402
    books,
    confirm_at_the_screen,
    inbox_marks_it_done,
    import_run,
    live_webhook,
    no_claim_index,
    seed,
    wire,
)

pytestmark = pytest.mark.usefixtures("gst_numbers")


def nothing_booked(db, s):
    b = books(db, s)
    assert (len(b.rows), len(b.docs), b.returned) == (0, 0, 0.0), (
        [r.get("ref") for r in b.rows], [d.get("return_id") for d in b.docs], b.returned)


def webhook_without_the_index_books_nothing_and_retries(db, monkeypatch, tag="L1"):
    """AUTO on, the index missing and not buildable: the webhook books
    nothing and its inbox row is recorded failed (retried). Redelivered once
    the index is back, it books the refund once; a further redelivery is the
    duplicate."""
    monkeypatch.setenv("SHOPIFY_REFUND_AUTO", "on")
    s = seed(db, tag, never_shipped=True)
    index_back = no_claim_index(monkeypatch, db)
    for _ in range(2):  # an identical retry while the index is still missing
        out = live_webhook(db, s)
        assert out["status"] == "error" and out.get("claim_unknown") is True, out
        assert not inbox_marks_it_done(out), out
        nothing_booked(db, s)
    index_back()
    assert live_webhook(db, s)["status"] == "credited"
    assert live_webhook(db, s)["status"] == "duplicate"
    b = books(db, s)
    assert len(b.rows) == 1 and (b.gross, b.tax) == (s.gross, s.tax) and len(b.docs) == 1


def confirm_without_the_index_says_could_not_tell_and_books_nothing(db, monkeypatch, tag="L2"):
    """Default mode: the webhook queued the review row; the accountant's
    Confirm with the index missing answers 422 'could not tell' with its one
    instruction, books nothing and leaves the row open. With the index back
    the same Confirm books once; the import then reads the refund booked."""
    from fastapi import HTTPException

    monkeypatch.delenv("SHOPIFY_REFUND_AUTO", raising=False)
    s = seed(db, tag)
    assert live_webhook(db, s)["status"] == "queued"
    index_back = no_claim_index(monkeypatch, db)
    for _ in range(2):
        with pytest.raises(HTTPException) as refused:
            confirm_at_the_screen(db, s)
        detail = refused.value.detail
        assert refused.value.status_code == 422 and "could not tell" in detail, detail
        assert "after 15 minutes" in detail
        assert "confirm it again." not in detail.replace("confirm it again after", ""), detail
        nothing_booked(db, s)
        row = db.shopify_refund_review.find_one({"shopify_refund_id": s.refund_id})
        assert row.get("resolved") is not True, row
    # The import meanwhile books nothing either (D104, or the open review row).
    run = import_run(db, s)
    assert run["credit_notes"] == 0, run
    nothing_booked(db, s)
    index_back()
    confirmed = confirm_at_the_screen(db, s)
    assert confirmed["result"]["status"] == "credited", confirmed
    again = import_run(db, s)
    assert (again["credit_notes"], again["cn_failed"], again["duplicate_refunds"]) == (0, 0, 1)
    b = books(db, s)
    assert len(b.rows) == 1 and (b.gross, b.tax) == (s.gross, s.tax) and len(b.docs) == 1


@pytest.fixture
def db(monkeypatch, pin_clock):
    # The bills here are dated Oct 2026: their credit-note window (section 34)
    # closes 30 Nov 2027. Run on a day inside it, whatever today is (F-TZ-2).
    pin_clock("2026-12-04T06:30:00Z")
    from test_b11_finance_ap_pnl import _Positional

    d = mongomock.MongoClient()[f"fl_{uuid.uuid4().hex[:8]}"]
    wire(monkeypatch, d, _Positional(d.orders))
    return d


def test_a_webhook_without_the_claim_index_books_nothing_and_is_retried(db, monkeypatch):
    webhook_without_the_index_books_nothing_and_retries(db, monkeypatch)


def test_a_confirm_without_the_claim_index_says_could_not_tell_and_books_nothing(db, monkeypatch):
    confirm_without_the_index_says_could_not_tell_and_books_nothing(db, monkeypatch)


@pytest.fixture
def native_db(monkeypatch, pin_clock):
    # The bills here are dated Oct 2026: their credit-note window (section 34)
    # closes 30 Nov 2027. Run on a day inside it, whatever today is (F-TZ-2).
    pin_clock("2026-12-04T06:30:00Z")
    from pymongo import MongoClient

    url = os.getenv("IMS_NATIVE_MONGO_URL") or os.getenv("MONGODB_URL") or "mongodb://localhost:27017"
    client = MongoClient(url, serverSelectionTimeoutMS=2000)
    client.admin.command("ping")
    name = f"ims_claude_f1423l_{uuid.uuid4().hex[:8]}"
    d = client[name]
    assert d.name == name and name.startswith("ims_claude_")
    wire(monkeypatch, d)
    yield d
    assert d.name == name
    client.drop_database(name)


def test_native_a_webhook_without_the_claim_index_books_nothing_and_is_retried(native_db, monkeypatch):
    webhook_without_the_index_books_nothing_and_retries(native_db, monkeypatch, tag="NL1")


def test_native_a_confirm_without_the_claim_index_says_could_not_tell_and_books_nothing(native_db, monkeypatch):
    confirm_without_the_index_says_could_not_tell_and_books_nothing(native_db, monkeypatch, tag="NL2")
