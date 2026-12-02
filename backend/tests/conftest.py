"""
IMS 2.0 - Test Configuration
==============================
Shared fixtures for backend tests.
Uses FastAPI TestClient with the real app but no external DB dependency.

Opt-in session clock (off unless set; CI never sets it):
  IMS_TEST_CLOCK=<ISO datetime>   e.g. 2026-12-31T18:45:00Z -- the whole
      session runs with the clock moved to that instant (ticking, freezegun).
      No offset = UTC. Use it to prove no test depends on today's date.
  IMS_TEST_IST_CLOCK=HH:MM | "YYYY-MM-DD HH:MM"   the same at an IST wall time.
See the hook at the end of this file.
"""

import datetime as _dt
import io
import os
import re as _re
import sys

import pytest

# Add backend to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# Cross-test isolation on CI's SHARED mongo
# ---------------------------------------------------------------------------
# CI runs a real `mongo:7.0`; every HTTP (`client`) test talks to the SAME app
# database (`ims_2_0`). Without cleanup, rows written by one test leak into the
# next -- which is exactly how a test that asserts "expected empty" (e.g.
# reports/non-moving-stock) flakes depending on test order, and how a real
# Stock Ledger bug stayed hidden behind that noise. (`mongo_db`-style tests are
# already isolated -- they use their own throwaway `ims_test_*` databases.)
#
# Fix: before each `client` test, clear EVERY collection in the app DB except a
# small preserve-set of seeded/reference collections (a DENYLIST, not an
# allowlist) so every test starts from a known-empty state AND a newly-added
# transactional collection can never silently start leaking across the test
# order. (The allowlist this replaced went stale four times -- marketplace_channels,
# leaves, attendance, pt_slabs each leaked until someone remembered to list it,
# each surfacing only as an order-dependent CI flake.) We deliberately do NOT
# touch the startup-seeded / reference collections (see _PRESERVE_COLLECTIONS)
# so store/user validation and the idempotent startup seeds keep working.
# Fail-soft: with no DB connected (local runs), this is a no-op and DB-needing
# tests still skip.
# Collections SEEDED at startup / holding reference data the whole session
# depends on -- these are NEVER wiped. migrations.py seeds the superadmin
# `users` row, a `stores` doc and the `lens_enum_config` singleton; main.py's
# lifespan seeds `hsn_gst_master` (services/gst_rates) and the 8 `agent_config`
# rows; `sso_jti` is the JWT-revocation TTL collection. EVERYTHING ELSE in the
# app DB is transactional and is cleared before each test (see
# _reset_churn_collections). Add a collection here only if it is startup-seeded
# or otherwise expected to persist across the whole session.
_PRESERVE_COLLECTIONS = frozenset(
    {
        "stores",
        "users",
        "entities",
        "hsn_gst_master",
        "agent_config",
        "lens_enum_config",
        "sso_jti",
    }
)


# Post-startup snapshot of the preserve-set, captured once on the first reset
# (after the app lifespan has seeded users/stores/hsn_gst_master/agent_config/...
# but before any test has mutated them). It is RESTORED before every test so a
# test that edits a seeded/reference collection -- test_tally_export inserts into
# `stores`, test_admin_hsn/test_gst_master edit `hsn_gst_master` rates, the
# lens-config tests upsert `lens_enum_config` -- cannot leak that mutation into a
# later test that asserts the seeded baseline. That is the second, subtler half
# of the order-flake; the denylist clear below handles the leak-into-empty half.
# Together they make the whole app DB deterministic before every test.
_PRESERVE_BASELINE = None


def _reset_churn_collections():
    """Make the app DB deterministic before each HTTP test: (1) clear every
    transactional collection (denylist -- everything except _PRESERVE_COLLECTIONS)
    and (2) restore the preserve-set to its post-startup baseline, undoing any
    in-test mutation of seeded/reference data. The baseline is captured lazily on
    the first call. No-op (fail-soft) when no DB is connected."""
    global _PRESERVE_BASELINE
    try:
        from database.connection import get_seeded_db

        # HTTP dependencies use this same connection: real Mongo on CI, the
        # seeded fallback off-line. Resetting get_db() alone skipped the local
        # fallback and leaked products (duplicate 409s) into the next test.
        db = get_seeded_db()
        if not (db and getattr(db, "is_connected", False)):
            return
        mongo = getattr(db, "db", None)
        if mongo is None:
            return
        # Capture the seeded baseline once, before any test has mutated it.
        if _PRESERVE_BASELINE is None:
            snap = {}
            for name in _PRESERVE_COLLECTIONS:
                try:
                    snap[name] = list(mongo[name].find({}))
                except Exception:  # noqa: BLE001
                    snap[name] = []
            _PRESERVE_BASELINE = snap
        # (1) Clear every transactional collection.
        for name in mongo.list_collection_names():
            if name in _PRESERVE_COLLECTIONS or name.startswith("system."):
                continue
            try:
                mongo[name].delete_many({})
            except Exception:  # noqa: BLE001
                pass
        # (2) Restore the preserve-set to its captured baseline.
        for name, docs in _PRESERVE_BASELINE.items():
            try:
                mongo[name].delete_many({})
                if docs:
                    mongo[name].insert_many([dict(d) for d in docs])
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


def pytest_collection_modifyitems(config, items):
    """Force a deterministic, machine-independent collection order. pytest's
    default order follows the filesystem directory-scan order, which differs
    between this container and the CI runner -- so an order-sensitive failure
    can hit CI yet never reproduce locally (and vice versa). Sorting by file
    path (Python's stable sort preserves each file's original in-file order)
    makes the suite run in the SAME order everywhere: CI becomes reproducible
    locally, and collection nondeterminism can no longer mask or unmask a
    failure. Inert under pytest-randomly (only installed locally) when that
    plugin is left active; pass -p no:randomly to honour this order."""
    items.sort(key=lambda it: str(getattr(it, "fspath", "") or it.nodeid))
    _skip_own_frozen_clock_modules(config, items)
    _skip_real_mongo_tests_without_mongo(items)


# ---------------------------------------------------------------------------
# No local MongoDB -> skip the tests that need a real one, never on CI
# ---------------------------------------------------------------------------
# Tests that talk to a REAL Mongo do it through a fixture that opens a
# pymongo.MongoClient (with serverSelectionTimeoutMS) and has NO mongomock
# fallback. On a PC without Mongo each such module waits on its own connect
# probe; here we probe ONCE per session (1.5 s) and skip them all up front with
# one clear reason. CI (env CI set, real mongo:7.0 service) never probes and
# never skips, so it runs exactly the same tests as before.
NO_MONGO_REASON = "no MongoDB reachable - CI runs this"
_mongo_reachable_cache = {}


def _mongo_url():
    return (
        os.getenv("MONGODB_URL")
        or os.getenv("MONGODB_URI")
        or "mongodb://localhost:27017"
    )


def mongo_reachable(url=None, timeout_ms=1500):
    """True when a real Mongo answers a ping at `url` (default: the same env
    the tests use). Cached per URL for the session."""
    url = url or _mongo_url()
    if url not in _mongo_reachable_cache:
        try:
            from pymongo import MongoClient

            c = MongoClient(url, serverSelectionTimeoutMS=timeout_ms)
            try:
                c.admin.command("ping")
                _mongo_reachable_cache[url] = True
            finally:
                c.close()
        except Exception:  # noqa: BLE001
            _mongo_reachable_cache[url] = False
    return _mongo_reachable_cache[url]


_needs_real_mongo_cache = {}


def _source(func):
    try:
        import inspect

        return inspect.getsource(func)
    except (OSError, TypeError):
        return ""


def _src_needs_real_mongo(src):
    return (
        "MongoClient(" in src
        and "serverSelectionTimeoutMS" in src
        and "mongomock" not in src
        and "connect=False" not in src  # a lazy client never dials out
    )


def _fixture_needs_real_mongo(func):
    """The fixture opens a real client itself, or through a module-level helper
    it calls (one level deep, e.g. `_mongo_db()`)."""
    hit = _needs_real_mongo_cache.get(func)
    if hit is None:
        code = getattr(func, "__code__", None)
        glb = getattr(func, "__globals__", {})
        helpers = [
            glb[n]
            for n in (code.co_names if code else ())
            if callable(glb.get(n)) and hasattr(glb.get(n), "__code__")
        ]
        own = _source(func)
        # A mongomock fallback in the fixture itself covers its helpers too.
        hit = "mongomock" not in own and (
            _src_needs_real_mongo(own)
            or any(_src_needs_real_mongo(_source(h)) for h in helpers)
        )
        _needs_real_mongo_cache[func] = hit
    return hit


def _item_needs_real_mongo(item):
    if item.get_closest_marker("integration"):
        return True
    # A test that opens the client itself (or via a helper it calls).
    fn = getattr(item, "function", None)
    if fn is not None and _fixture_needs_real_mongo(fn):
        return True
    info = getattr(item, "_fixtureinfo", None)
    for defs in (getattr(info, "name2fixturedefs", None) or {}).values():
        if defs and _fixture_needs_real_mongo(defs[-1].func):
            return True
    return False


def _skip_real_mongo_tests_without_mongo(items, in_ci=None, reachable=None):
    """Mark real-Mongo tests skip when no Mongo answers. `in_ci`/`reachable`
    are injectable for the detector's own test."""
    if in_ci is None:
        in_ci = bool(os.getenv("CI"))
    if in_ci:
        return
    needing = [it for it in items if _item_needs_real_mongo(it)]
    if not needing:
        return
    if reachable is None:
        reachable = mongo_reachable()
    if reachable:
        return
    marker = pytest.mark.skip(reason=NO_MONGO_REASON)
    for it in needing:
        it.add_marker(marker)


# Three BUG-104 files build their OWN frozen clock as a datetime subclass with a
# custom metaclass (`class _FrozenDatetime(datetime, metaclass=...)`). freezegun
# replaces `datetime.datetime` with its own metaclassed FakeDatetime, and Python
# refuses to derive from two unrelated metaclasses -- so under IMS_TEST_IST_CLOCK
# every test in those files dies with "metaclass conflict". That is a HARNESS
# COLLISION, not a finding: those files pin FIXED instants on both sides and have
# nothing to learn from a shifted session clock. Skip them, matched by shape
# rather than by name so a fourth one is skipped too instead of erroring.
_OWN_FROZEN_CLOCK = _re.compile(r"datetime\s*,\s*metaclass=")
_own_frozen_clock_cache = {}


def _skip_own_frozen_clock_modules(config, items):
    if getattr(config, "_ims_ist_clock", None) is None:
        return
    reason = (
        "IMS_TEST_IST_CLOCK: this module builds its own datetime subclass with a "
        "custom metaclass, which cannot derive from freezegun's FakeDatetime. It "
        "pins fixed instants, so a shifted session clock has nothing to add."
    )
    marker = pytest.mark.skip(reason=reason)
    for item in items:
        path = str(getattr(item, "fspath", "") or "")
        if not path.endswith(".py"):
            continue
        hit = _own_frozen_clock_cache.get(path)
        if hit is None:
            try:
                source = io.open(path, encoding="utf-8", errors="replace").read()
            except OSError:
                source = ""
            hit = bool(_OWN_FROZEN_CLOCK.search(source))
            _own_frozen_clock_cache[path] = hit
        if hit:
            item.add_marker(marker)


def _noop_close(*_args, **_kwargs):
    """No-op replacement for close_db (see app fixture)."""
    return None


@pytest.fixture(scope="session", autouse=True)
def _patch_close_db():
    """Runs once before ANY test (session + autouse): neuter close_db so NO
    TestClient lifespan teardown closes the shared singleton Mongo client. The
    teardown fires from the session `client` fixture AND from any test that
    opens its own `with TestClient(app)`; either one calling the real close_db
    made every later test fail with 'pymongo.errors.InvalidOperation: Cannot
    use MongoClient after close'. Patching here (autouse, not inside the `app`
    fixture) guarantees it applies even for tests that never request
    `app`/`client`. init_db is idempotent so the live client is reused across
    tests; the process exit reclaims it. Other shutdown steps still run."""
    os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
    try:
        import api.main as _main

        _main.close_db = _noop_close
    except Exception:  # noqa: BLE001
        pass
    try:
        import database.connection as _conn

        _conn.close_db = _noop_close
    except Exception:  # noqa: BLE001
        pass
    # Bulletproof: neuter MongoClient.close itself for the whole test session.
    # Neutering close_db (above) only covers the lifespan path; the shared client
    # was STILL torn down mid-session via some other route (a stray
    # `with MongoClient(...)`, a duplicate-module disconnect, or GC), so every
    # later test 500'd with 'Cannot use MongoClient after close'. Patching the
    # method means NO path can close the shared client during the run; the CI
    # process is ephemeral, so the OS reclaims the sockets at exit.
    try:
        from pymongo import MongoClient

        MongoClient.close = lambda self, *a, **k: None  # type: ignore[method-assign]
    except Exception:  # noqa: BLE001
        pass
    yield


@pytest.fixture(scope="session")
def app():
    """Create the FastAPI app for testing."""
    # Set test env vars before importing the app
    os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
    os.environ.setdefault("MONGODB_URI", "")  # empty = no DB
    from api.main import app as _app

    return _app


@pytest.fixture(scope="session")
def client(app):
    """Session-scoped TestClient: the app lifespan runs ONCE (startup connects
    the DB; shutdown closes it only at session end). Per-test isolation is the
    job of the autouse `_isolate_db` fixture below. Session scope deliberately
    avoids the per-test lifespan churn -- a function-scoped client closed the
    shared Mongo client on every test teardown, so a later test hit
    'pymongo.errors.InvalidOperation: Cannot use MongoClient after close'."""
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _isolate_db(client):
    """Before EVERY test, clear the transactional collections from the app DB so
    no test inherits rows left behind by an earlier one on CI's shared mongo.
    Requests the session-scoped `client` so the DB is connected first. Fail-soft
    no-op when no DB is connected (local runs)."""
    _reset_churn_collections()
    yield


@pytest.fixture(autouse=True)
def _reset_auth_singletons():
    """Reset the auth router's PROCESS-GLOBAL in-memory singletons before every
    test so login/auth tests are order-independent.

    ``api.routers.auth`` holds two module-level singletons that outlive any one
    test (they are created at import, never torn down):

      * ``_login_limiter`` -- a sliding-window brute-force guard that records
        EVERY failed login per client IP. TestClient always presents the same
        host ("testclient"), so failed-login assertions scattered across the
        suite (test_force_password_change, test_cors, test_core_endpoints, ...)
        all accumulate against ONE IP bucket. After 5 failures in 15 min the IP
        is locked out and the limiter returns 429 to ALL later logins -- which
        silently breaks any later test that expects a 200/401/422 from
        /auth/login (test_module_rbac::test_login_*, test_rbac_access_matrix::
        TestPublicEndpoints, test_rbac_enforcement::test_public_login_*). This
        passed in isolation but flaked in the full suite purely on test order.
      * ``_token_blacklist`` -- the logout revocation set; a leaked revoked
        token hash could likewise bleed across tests.

    The conftest ``_isolate_db`` fixture already resets Mongo state; this does
    the same for the auth in-memory state. Fail-soft: never breaks a test if the
    auth module or its internals change shape."""
    try:
        from api.routers import auth as _auth

        limiter = getattr(_auth, "_login_limiter", None)
        if limiter is not None:
            limiter._attempts.clear()
            limiter._lockouts.clear()
        blacklist = getattr(_auth, "_token_blacklist", None)
        if blacklist is not None:
            blacklist._revoked.clear()
    except Exception:  # noqa: BLE001 - test hygiene must never break a test
        pass
    # Rotating refresh-token store (2026-07 token hardening): clear the
    # in-memory fallback used when Mongo is absent so refresh chains cannot
    # leak across tests. (On CI's real mongo the `refresh_tokens` collection is
    # transactional and already wiped by _isolate_db's denylist clear.)
    try:
        from api.services.refresh_tokens import refresh_token_store

        refresh_token_store._mem.clear()
    except Exception:  # noqa: BLE001
        pass
    yield


@pytest.fixture
def brand_is_for_the_website(monkeypatch):
    """The product's brand is one Settings > Brand Master sends to the website.

    For suites that test the Shopify push's OTHER mechanics over fake DBs that
    hold no brand_masters. The brand rule itself (owner D6: the brand default
    always decides, push refused otherwise) is tested against real Brand Master
    rows in test_add_product_owner_rulings.py."""
    from api.services import catalog_dictionary

    monkeypatch.setattr(
        catalog_dictionary, "brand_website_refusal", lambda db, brand: None
    )


@pytest.fixture(autouse=True)
def _mongomock_builds_the_refund_claim_index(monkeypatch):
    """uniq_shopify_refund_id is a PARTIAL unique index: real Mongo indexes
    only docs that carry a string refund id. mongomock ignores
    partialFilterExpression -- over docs with no refund id it refuses to build
    the index (every one of them is a 'duplicate' null) and then enforces
    nothing. The order-history import books nothing when that index cannot be
    confirmed (PR #1423 review F-1423-G), so build it SPARSE on mongomock: the
    same index for docs that either carry a string refund id or none. The
    same for uniq_shopify_order_id on orders, which the order-history import
    confirms before it inserts an order (decision D104(2)). Only these two
    indexes, only on mongomock."""
    try:
        import mongomock
    except ImportError:
        return
    real = mongomock.collection.Collection.create_index

    def create_index(self, keys, *args, **kwargs):
        if (kwargs.get("name") in ("uniq_shopify_refund_id", "uniq_shopify_order_id")
                and "partialFilterExpression" in kwargs):
            kwargs = {k: v for k, v in kwargs.items() if k != "partialFilterExpression"}
            kwargs["sparse"] = True
        return real(self, keys, *args, **kwargs)

    monkeypatch.setattr(mongomock.collection.Collection, "create_index", create_index)


@pytest.fixture
def gst_numbers(monkeypatch):
    """Each GST document door gets the next number of a stub mint.

    For suites that test a return's, refund's or debit note's OTHER mechanics
    over fake DBs that hold no store records or counters (no record, no
    number: the real mint refuses). The mint itself -- formats, one series per
    shop, atomicity, FY, refusals -- is tested on the real code in
    test_gst_document_numbers.py and test_gst_invoice_number_16.py."""
    import itertools

    serial = itertools.count(1)

    def mint(db, store_id, series="", when=None, store_doc=None):
        n = next(serial)
        return f"TST01/{series}2627/{n:04d}" if series else f"TST01/2627/{n:05d}"

    for door in ("api.routers.returns", "api.services.rtv_debit_note",
                 "api.routers.orders.admin_edit"):
        monkeypatch.setattr(f"{door}.next_document_number", mint)
    return mint


@pytest.fixture
def auth_headers(client):
    """Get a valid JWT for an admin user by calling login.
    Falls back to creating a token directly if login requires a DB.
    """
    from api.routers.auth import create_access_token

    token = create_access_token(
        {
            "user_id": "test-admin-001",
            "username": "testadmin",
            "roles": ["SUPERADMIN"],
            "store_ids": ["BV-TEST-01"],
            "active_store_id": "BV-TEST-01",
        }
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def staff_headers():
    """JWT for a regular sales staff user."""
    from api.routers.auth import create_access_token

    token = create_access_token(
        {
            "user_id": "test-staff-001",
            "username": "teststaff",
            "roles": ["SALES_STAFF"],
            "store_ids": ["BV-TEST-01"],
            "active_store_id": "BV-TEST-01",
            "discount_cap": 10.0,
        }
    )
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# IMS_TEST_IST_CLOCK -- run a whole session at a chosen IST wall-clock time
# ---------------------------------------------------------------------------
# The backend suite was red every night between 00:00 and 05:30 IST and green
# all day: the box runs UTC, so in that band the UTC date is YESTERDAY, and any
# fixture that seeded a business date off the box clock asked for a day its own
# row was not in. A bug you can only reproduce by staying up is a bug nobody
# verifies, so this hook moves the clock instead:
#
#     IMS_TEST_IST_CLOCK=01:40              pytest tests/test_cash_register.py
#     IMS_TEST_IST_CLOCK=05:29              pytest tests/...   # last minute in the band
#     IMS_TEST_IST_CLOCK=05:31              pytest tests/...   # first minute out
#     IMS_TEST_IST_CLOCK="2026-09-01 01:40" pytest tests/...   # month start, in the band
#
# "HH:MM" means today's IST date at that time; "YYYY-MM-DD HH:MM" pins the date
# too (month and financial-year starts are where the month-window bugs hide).
# Time still TICKS -- an open-then-close ordering inside a test has to stay
# real, so this is not a freeze.
#
# IMS_TEST_CLOCK=<ISO datetime> moves the clock to an EXACT instant instead
# (F-TZ-2): a test that mixes FIXED calendar dates with the REAL clock passes
# for eleven months and fails the day the month or year turns. Run the suite
# at the turn on purpose rather than waiting for it:
#
#     IMS_TEST_CLOCK=2026-12-31T18:45:00Z  pytest tests/...   # 00:15 IST, 1 Jan
#     IMS_TEST_CLOCK=2027-03-01T00:30:00Z  pytest tests/...   # FY-end month turn
#     IMS_TEST_CLOCK=2028-02-29T12:00:00Z  pytest tests/...   # leap day
#
# A value without an offset is read as UTC (production runs UTC). It wins over
# IMS_TEST_IST_CLOCK when both are set. Time ticks here too.
#
# Unset (the default, and CI's default) neither hook does anything at all.
_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))


def _session_clock_from_env():
    """(UTC-naive instant, hook name) the session clock moves to, or None."""
    exact = os.environ.get("IMS_TEST_CLOCK", "").strip()
    if exact:
        when = _dt.datetime.fromisoformat(exact.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=_dt.timezone.utc)
        return when.astimezone(_dt.timezone.utc).replace(tzinfo=None), "IMS_TEST_CLOCK"
    target = os.environ.get("IMS_TEST_IST_CLOCK", "").strip()
    if not target:
        return None
    if " " in target:
        day_str, time_str = target.split(" ", 1)
        base = _dt.date.fromisoformat(day_str)
    else:
        time_str, base = target, _dt.datetime.now(_IST).date()
    hour, minute = (int(part) for part in time_str.split(":"))
    want_ist = _dt.datetime(base.year, base.month, base.day, hour, minute, tzinfo=_IST)
    return want_ist.astimezone(_dt.timezone.utc).replace(tzinfo=None), "IMS_TEST_IST_CLOCK"


def pytest_configure(config):
    wanted = _session_clock_from_env()
    if wanted is None:
        return
    want_utc_naive, source = wanted
    want_ist = want_utc_naive.replace(tzinfo=_dt.timezone.utc).astimezone(_IST)

    # pydantic.v1 subclasses datetime.date with its own metaclass. If
    # freezegun's FakeDate is installed first, that subclassing dies with
    # "metaclass conflict" the moment FastAPI lazily imports pydantic.v1 --
    # every collection errors. Import it before the freeze starts.
    from pydantic import v1 as _pydantic_v1  # noqa: F401
    from freezegun import freeze_time

    freezer = freeze_time(want_utc_naive, tick=True)
    freezer.start()
    config._ims_ist_clock = freezer
    print(
        "\n[%s] session clock: IST %s == UTC %s\n"
        % (
            source,
            want_ist.strftime("%Y-%m-%d %H:%M"),
            want_utc_naive.strftime("%Y-%m-%d %H:%M"),
        )
    )


def pytest_unconfigure(config):
    freezer = getattr(config, "_ims_ist_clock", None)
    if freezer is not None:
        freezer.stop()


@pytest.fixture(autouse=True)
def _shopify_identity_definition_in_place(monkeypatch):
    """The Shopify identity definition (ims.ims_product_id, unique values --
    audit SF-02) counts as already in place for every test, the state the
    store is in after the one-time ensure step. Otherwise the per-process
    ensure call would add Shopify calls to the FIRST create a test happens to
    make (order-dependent call counts). The ensure step itself is tested in
    test_shopify_create_recovery_and_edit_revision.py, which resets this."""
    from api.services.shopify_push import create_claim

    monkeypatch.setitem(create_claim._identity, "ready", True)
    monkeypatch.setitem(create_claim._identity, "retry_at", None)
