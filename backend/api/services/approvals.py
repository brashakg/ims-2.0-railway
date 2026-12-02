"""
IMS 2.0 - E4 Approval / PIN + Maker-Checker engine
====================================================
A reusable, PIN-gated, time-limited, store-scoped, audit-chained maker-checker
engine that every domain consumes instead of ad-hoc approval logic.

Lifecycle (one collection: ``approval_requests``):

  1. request()  -- any maker records a REQUESTED doc with a 60-minute TTL.
  2. approve()  -- an approver with the right role AND a set PIN flips the doc
                   from REQUESTED -> APPROVED, minting an approval_token in the
                   SAME single atomic find_one_and_update. Two racing approves
                   -> exactly one token. Wrong PIN increments a brute-force
                   throttle counter on the user doc.
  3. consume_approval() -- the maker spends the approval EXACTLY ONCE via another
                   single atomic find_one_and_update guarded on
                   ``consumed:false, status:APPROVED, expires_at>now``.
  4. expire_stale() -- TASKMASTER's 5-min tick flips overdue REQUESTED docs to
                   EXPIRED (no Mongo TTL-delete index; expired rows stay
                   auditable). Every individual read also lazy-flips an overdue
                   row.
  5. Audit       -- every transition writes a hash-chained row to ``audit_logs``
                   via AuditRepository.create (entity_type "approval_request").
                   PIN values + bcrypt hashes never appear in any audit row.

Atomicity (CORRECTIONS P1/E4, R1): this is standalone Mongo -- NO transactions.
Every state change is a SINGLE find_one_and_update on a SINGLE document whose
FILTER encodes the guard, mirroring vouchers.redeem_voucher_atomic. The
approval_token is minted in the same op. A double-submit can never consume an
approval twice.

Tiers (CORRECTIONS): refund.tier.* thresholds are read from E2 ``get_policy``
(paisa-integers). E4 owns NO _DEFAULT_TIERS constant -- E2's registry default IS
the fallback. The PIN validity window comes from ``approval.pin_validity_min``.

PIN (CORRECTIONS): a PIN is a short password -- hashed/verified with bcrypt via
auth.py ``hash_password`` / ``verify_password``. Brute-force throttle:
``pin_attempts`` sub-doc on the user (count + window_start); five failures in
15 minutes -> 423 Locked.

Conventions (CLAUDE.md): NO emoji (Windows cp1252); ASCII log tag [APPROVALS].
Fail-soft everywhere: ``db=None`` => reads empty, writes no-op, never raises.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from .cost_mask import AP_ROLES, COST_VISIBLE_ROLES
from .payables_mask import SUPPLIER_MONEY_ACTIONS, can_see_payables

logger = logging.getLogger(__name__)


# ============================================================================
# Status + action-type enums
# ============================================================================


class ApprovalStatus(str, Enum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CONSUMED = "CONSUMED"


# Action types supported at launch. journal_entry is maker-checker enforced
# (approver must differ from maker).
ACTION_TYPES: frozenset = frozenset({
    "discount_override",
    "refund",
    "journal_entry",
    "profile_merge",
    "petty_cash",
    "endless_aisle",
    "rtv",
    # E3w: a manager override for a return blocked by a serial mismatch. Resolves to
    # the "auto" tier (STORE_MANAGER+); single-use + store-bound at approve-time, so
    # a manager of store A cannot approve an override consumed against store B.
    "RETURN_SERIAL_OVERRIDE",
    # F26: a remote PIN-gated leave approval. amount=None -> resolves to the "auto"
    # tier (STORE_MANAGER+), single-use + store-bound at approve-time so a manager
    # of store A cannot approve a leave filed against store B. Self-approval (the
    # applicant approving their own leave) is blocked at the leave-router layer,
    # which knows the leave doc's employee_id (the engine does not).
    "leave_approval",
    # F27: a refund gated by the configurable refund approval matrix. The request
    # carries an EXPLICIT required_tier (resolved by required_tier_for_refund from
    # the amount-band x reason x role matrix) and is single-use + store/refund
    # bound at consume-time (expected_store_id + expected_context={"refund_id":...})
    # so a token minted for refund A cannot authorize refund B or a refund in
    # another store. Self-approval is blocked because this is a MAKER_CHECKER
    # action (the requester cannot PIN-approve their own refund).
    "REFUND_APPROVAL_MATRIX",
    # POS Wave 4 (owner ruling): delivering an order that still carries a
    # balance_due is a credit decision — a non-manager needs a manager's
    # PIN-approved token. amount=None -> "auto" tier (STORE_MANAGER+),
    # single-use, store-bound, and context-bound to the exact order at
    # consume-time (expected_context={"order_id": ...}).
    "CREDIT_DELIVERY",
})

# Actions that REQUIRE separation of duties (approver != maker).
# petty_cash: an over-threshold petty-cash payout is real two-person control --
# the manager who raises the request cannot also PIN-approve it (F17).
# REFUND_APPROVAL_MATRIX (F27): the cashier/manager who requests a refund cannot
# PIN-approve their own refund -- SYSTEM_INTENT "Requester CANNOT approve own
# request" / separation of duties for revenue-out money movement.
# rtv (owner ruling 2026-10-12, R1 + R2): the accounts roles both record a
# supplier credit and approve its 'rtv' approval, so whoever raises one cannot
# also PIN-approve it -- the E4 two-person control on a large supplier credit
# (services/vendor_rma.credit_requires_approval) needs a second accounts person.
# discount_override (owner 2026-10-18): a seller asks for a discount over their
# own limit and a DIFFERENT manager approves it (services/discount_approval.py
# also refuses to spend one its own requester approved).
MAKER_CHECKER_ACTIONS: frozenset = frozenset(
    {"journal_entry", "petty_cash", "REFUND_APPROVAL_MATRIX", "rtv", "discount_override"}
)

# Role tiers. A request resolved to a tier may be approved by any role at or
# above that tier. SUPERADMIN passes everything.
_TIER_ROLES: Dict[str, List[str]] = {
    "auto": ["SUPERADMIN", "ADMIN", "AREA_MANAGER", "STORE_MANAGER"],
    "admin": ["SUPERADMIN", "ADMIN", "AREA_MANAGER"],
    "super": ["SUPERADMIN"],
}

# Roles that bypass store-scope (HQ). STORE_MANAGER / AREA_MANAGER are scoped to
# their assigned stores; ADMIN/SUPERADMIN see every store.
_HQ_ROLES: frozenset = frozenset({"SUPERADMIN", "ADMIN"})


# Supplier-money approvals (owner ruling 2026-10-12, R1). An 'rtv' request is
# the supplier credit recorded on a vendor RMA, so it goes to the accounts
# roles -- ADMIN / SUPERADMIN / ACCOUNTANT -- at EVERY amount tier, and to no
# one else: the payables rule (payables_mask.can_see_payables ->
# cost_mask.can_see_cost(user, "payables")) decides who may act on one, and
# the roles it is routed to are AP_ROLES plus SUPERADMIN. Store and area
# managers neither see one in their inbox nor approve one. ACCOUNTANT becomes
# an approver for these action types only. Every check reads the action type,
# never the required_roles stored on the request, so a request raised before
# the ruling (stored with the manager tier) routes the same way. Whoever raised
# one cannot approve it ('rtv' is in MAKER_CHECKER_ACTIONS): a second accounts
# person always does.
def _is_supplier_money(doc: Optional[Dict[str, Any]]) -> bool:
    return (doc or {}).get("action_type") in SUPPLIER_MONEY_ACTIONS


# Journal approvals (decision D4, 2026-11-11; audit L3-25). Only ADMIN /
# SUPERADMIN may approve or reject a journal -- the journal screen's rule
# (je_service reads this same set). A small journal's request was routed by
# its amount tier to store and area managers as well: they got the bell and
# the Approve / Reject buttons, and their click decided the request while the
# journal stayed SUBMITTED for good. A 'journal_entry' request is therefore
# routed to the checker roles AMONG its tier's roles -- narrowed, never
# widened (a journal in the Superadmin tier stays the Superadmin's). Like the
# supplier-money rule above, the check reads the action type, so a request
# stored with the manager roles before the decision is held to it too, and no
# stored row is rewritten.
JOURNAL_CHECKER_ROLES: frozenset = frozenset({"ADMIN", "SUPERADMIN"})


def approver_roles_for(doc: Optional[Dict[str, Any]]) -> List[str]:
    """The roles a request is routed to: the accounts roles for a supplier-money
    request, else the roles its amount tier resolved to -- for a journal, the
    journal checker roles among them."""
    if _is_supplier_money(doc):
        return ["SUPERADMIN", *AP_ROLES]
    roles = list((doc or {}).get("required_roles") or [])
    if (doc or {}).get("action_type") == "journal_entry":
        roles = [r for r in roles if r in JOURNAL_CHECKER_ROLES]
    return roles


def _may_approve_supplier_money(roles) -> bool:
    return can_see_payables({"roles": sorted(r for r in (roles or []) if r)})


def may_approve(doc: Optional[Dict[str, Any]], roles) -> bool:
    """True when a caller holding ``roles`` may approve / reject ``doc`` by role
    (store scope and maker-checker are separate checks). A supplier-money
    request asks the payables rule; any other asks the roles it is routed to
    (approver_roles_for), and SUPERADMIN passes everything."""
    if _is_supplier_money(doc):
        return _may_approve_supplier_money(roles)
    have = {r for r in (roles or []) if r}
    return "SUPERADMIN" in have or bool(have & set(approver_roles_for(doc)))


def _journal_hidden(doc: Optional[Dict[str, Any]], roles) -> bool:
    """A journal's request is read only by the journal readers -- the accounts
    roles (owner decision 2026-10-18, audit FU-17: the store managers' read of
    journal vouchers was dropped; the journal routes' _JE_READER_ROLES is this
    same set). Decision D4 already took the managers' bell and buttons away."""
    return (doc or {}).get("action_type") == "journal_entry" and not (
        {r for r in (roles or []) if r} & COST_VISIBLE_ROLES
    )


def _hidden_from(doc: Optional[Dict[str, Any]], roles) -> bool:
    """A request the caller may not see answers them exactly like a request
    that does not exist (404 not_found), never 'not your tier': a
    supplier-money request they may not approve (R1), a journal's request
    they may not read (_journal_hidden)."""
    if _is_supplier_money(doc):
        return not may_approve(doc, roles)
    return _journal_hidden(doc, roles)


def _is_maker_checker(doc: Optional[Dict[str, Any]]) -> bool:
    """Its maker may not approve it: stamped on the request when raised, or
    read from its action type -- so an 'rtv' raised before it joined
    MAKER_CHECKER_ACTIONS (stored maker_checker False) is held to it too."""
    d = doc or {}
    return bool(d.get("maker_checker")) or d.get("action_type") in MAKER_CHECKER_ACTIONS


# PIN brute-force throttle (CORRECTIONS P1/E4).
_PIN_MAX_ATTEMPTS = 5
_PIN_WINDOW_MIN = 15

# Approval-request validity window default (minutes). The live value is read
# from E2 get_policy("approval.pin_validity_min"); this is only the no-E2/no-DB
# fallback. DECISIONS sec 4: 60 minutes.
_DEFAULT_VALIDITY_MIN = 60

# PIN format: 4-6 digits.
_PIN_MIN_LEN = 4
_PIN_MAX_LEN = 6

# Human labels for the bell message (mirrors the FE ApprovalRequestCard map).
_ACTION_LABELS: Dict[str, str] = {
    "discount_override": "Discount Override",
    "refund": "Refund",
    "journal_entry": "Journal Entry",
    "profile_merge": "Profile Merge",
    "petty_cash": "Petty Cash",
    "endless_aisle": "Endless Aisle",
    "rtv": "Return to Vendor",
    "RETURN_SERIAL_OVERRIDE": "Return Serial Override",
    "REFUND_APPROVAL_MATRIX": "Refund Approval",
    "leave_approval": "Leave Approval",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if hasattr(dt, "isoformat"):
        return dt.isoformat()
    return str(dt)


def _validity_minutes() -> int:
    """Approval-request validity window in minutes, from E2 get_policy with a
    safe code fallback. Never raises."""
    try:
        from api.services.policy_engine import get_policy

        val = get_policy("approval.pin_validity_min", default=_DEFAULT_VALIDITY_MIN)
        return int(val)
    except Exception:  # noqa: BLE001 - fail-soft to the locked 60-min default
        return _DEFAULT_VALIDITY_MIN


# ============================================================================
# PIN helpers (module-level) -- bcrypt via auth.py; brute-force throttle
# ============================================================================


def _hash_password(pin: str) -> str:
    from api.routers.auth import hash_password

    return hash_password(pin)


def _verify_password(pin: str, hashed: str) -> bool:
    from api.routers.auth import verify_password

    try:
        return verify_password(pin, hashed)
    except Exception:  # noqa: BLE001
        return False


def _users_coll(db):
    """Resolve the ``users`` collection from a pymongo Database or a wrapper that
    exposes get_collection(). None when no DB."""
    if db is None:
        return None
    getter = getattr(db, "get_collection", None)
    if callable(getter):
        try:
            return getter("users")
        except Exception:  # noqa: BLE001
            return None
    try:
        return db["users"]
    except Exception:  # noqa: BLE001
        return None


def _is_pin_valid_format(pin: str) -> bool:
    return (
        isinstance(pin, str)
        and pin.isdigit()
        and _PIN_MIN_LEN <= len(pin) <= _PIN_MAX_LEN
    )


def set_approver_pin(db, user_id: str, pin: str, set_by: str) -> Dict[str, Any]:
    """Set/rotate an approver PIN (bcrypt). Validates 4-6 digits, clears the
    brute-force throttle, audits ``pin_set``. The hash never leaves this layer.
    Fail-soft on no DB."""
    if not _is_pin_valid_format(pin):
        return {"ok": False, "error": "invalid_pin_format"}
    coll = _users_coll(db)
    if coll is None:
        return {"ok": False, "error": "no_db"}
    now = _now()
    try:
        res = coll.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "approval_pin_hash": _hash_password(pin),
                    "approval_pin_set_at": now,
                    "pin_attempts": {"count": 0, "window_start": now},
                }
            },
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[APPROVALS] set_approver_pin failed for %s: %s", user_id, e)
        return {"ok": False, "error": "write_failed"}
    if getattr(res, "matched_count", 1) == 0:
        return {"ok": False, "error": "user_not_found"}
    ApprovalEngine(db=db)._write_pin_audit("pin_set", user_id, set_by)
    return {"ok": True, "pin_set_at": _iso(now)}


def clear_approver_pin(db, user_id: str, cleared_by: str) -> Dict[str, Any]:
    """Remove an approver PIN. Audits ``pin_cleared``. Fail-soft on no DB."""
    coll = _users_coll(db)
    if coll is None:
        return {"ok": False, "error": "no_db"}
    try:
        res = coll.update_one(
            {"user_id": user_id},
            {
                "$unset": {
                    "approval_pin_hash": "",
                    "approval_pin_set_at": "",
                    "pin_attempts": "",
                }
            },
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[APPROVALS] clear_approver_pin failed for %s: %s", user_id, e)
        return {"ok": False, "error": "write_failed"}
    if getattr(res, "matched_count", 1) == 0:
        return {"ok": False, "error": "user_not_found"}
    ApprovalEngine(db=db)._write_pin_audit("pin_cleared", user_id, cleared_by)
    return {"ok": True}


def verify_approver_pin(db, user_id: str, pin: str) -> bool:
    """Plain PIN verification (no throttle), used for self-rotation's current-PIN
    check. The brute-force-throttled path is ApprovalEngine._check_and_count_pin.
    Fail-soft -> False with no DB / no PIN."""
    coll = _users_coll(db)
    if coll is None:
        return False
    try:
        u = coll.find_one({"user_id": user_id})
    except Exception:  # noqa: BLE001
        return False
    if not u or not u.get("approval_pin_hash"):
        return False
    return _verify_password(pin, u.get("approval_pin_hash"))


def has_approver_pin(db, user_id: str) -> Dict[str, Any]:
    """Report whether a user has a PIN set (never the hash)."""
    coll = _users_coll(db)
    if coll is None:
        return {"has_pin": False}
    # A failed read is NOT "no PIN" (audit R43): let it raise, so the status
    # screen shows "could not check" and a self-rotation is refused instead of
    # skipping the current-PIN check.
    u = coll.find_one({"user_id": user_id})
    if not u:
        return {"has_pin": False}
    return {
        "has_pin": bool(u.get("approval_pin_hash")),
        "pin_set_at": _iso(u.get("approval_pin_set_at")),
    }


# ============================================================================
# Engine
# ============================================================================


class ApprovalEngine:
    """Lifecycle wrapper over the ``approval_requests`` collection. Modelled on
    ProposalStore; every method fail-soft on ``db is None``."""

    COLLECTION = "approval_requests"
    AUDIT_COLLECTION = "audit_logs"

    def __init__(self, db=None, *, strict: bool = False):
        self._db = db
        # strict (opt-in; the journal doors, je_service): a request read that
        # fails at the database, or finds no store, RAISES instead of
        # answering "no such request". Every other caller keeps the lenient
        # read (None).
        self._strict = strict

    # --- collection access -------------------------------------------------

    def _coll(self):
        if self._db is None:
            return None
        try:
            return self._db.get_collection(self.COLLECTION)
        except Exception:  # noqa: BLE001
            try:
                return self._db[self.COLLECTION]
            except Exception:  # noqa: BLE001
                return None

    def _audit_coll(self):
        if self._db is None:
            return None
        try:
            return self._db.get_collection(self.AUDIT_COLLECTION)
        except Exception:  # noqa: BLE001
            try:
                return self._db[self.AUDIT_COLLECTION]
            except Exception:  # noqa: BLE001
                return None

    def _users(self):
        return _users_coll(self._db)

    def ensure_indexes(self) -> None:
        """Idempotent index creation. NO TTL-delete index -- expired docs stay
        auditable. Best-effort; never raises."""
        coll = self._coll()
        if coll is None:
            return
        try:
            coll.create_index("request_id", unique=True)
            coll.create_index("approval_token", sparse=True, unique=True)
            coll.create_index([("status", 1), ("store_id", 1), ("created_at", -1)])
            coll.create_index([("requested_by", 1), ("status", 1), ("created_at", -1)])
            coll.create_index("expires_at")
            coll.create_index(
                "dedupe_key",
                unique=True,
                # MUST guard on $exists: a partial index does NOT skip docs missing the
                # field -- it indexes them as null, so two dedupe-less REQUESTED requests
                # (the normal case -- approvals sit pending up to 60 min) would collide
                # E11000. sparse cannot be combined with partialFilterExpression.
                partialFilterExpression={
                    "status": ApprovalStatus.REQUESTED.value,
                    "dedupe_key": {"$exists": True},
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug("[APPROVALS] ensure_indexes skipped", exc_info=True)

    # --- tier resolution (E2 seam) ----------------------------------------

    def _resolve_tier(
        self,
        amount: Optional[float],
        action_type: str,
        store_id: Optional[str] = None,
        entity_id: Optional[str] = None,
        required_tier: Optional[str] = None,
    ) -> str:
        """Resolve the approval tier from the rupee ``amount`` and the E2
        refund.tier.* thresholds (paisa-integers). E4 owns NO threshold
        constant -- E2's registry default is the fallback.

        ``required_tier`` (explicit) may only RAISE the tier (e.g. a serial-mismatch
        refund pins to "admin" even for a small amount, DECISIONS sec 7). It can NEVER
        lower it: a maker must not be able to route a high-value request to a low-tier
        approver by passing required_tier="auto" (tier-escalation bypass).
        """
        # E2 thresholds are paisa; the request amount is rupees. Convert E2 ->
        # rupees so the comparison is in one unit. Fail-soft to the locked
        # DECISIONS sec 6 defaults if E2 is unavailable.
        auto_below_rs = 500.0
        admin_above_rs = 2000.0
        super_above_rs = 10000.0
        scope = {}
        if store_id:
            scope["store_id"] = store_id
        if entity_id:
            scope["entity_id"] = entity_id
        try:
            from api.services.policy_engine import get_policy

            auto_below_rs = float(get_policy("refund.tier.auto_below", scope or None, default=50000)) / 100.0
            admin_above_rs = float(get_policy("refund.tier.admin_above", scope or None, default=200000)) / 100.0
            super_above_rs = float(get_policy("refund.tier.super_above", scope or None, default=1000000)) / 100.0
        except Exception:  # noqa: BLE001 - keep the locked defaults
            logger.debug("[APPROVALS] tier policy read failed; using defaults", exc_info=True)

        amt = float(amount or 0.0)
        if action_type == "REFUND_APPROVAL_MATRIX":
            # The refund matrix owns this action's amount ladder (owner ruling
            # 2026-10-23: above Rs 2,000 -> a STORE_MANAGER may approve), so the
            # generic refund.tier.* bands must not push it to ADMIN. The maker
            # passes the matrix tier the refund door named (it may only RAISE
            # this), and consume re-checks it via min_tier, so a lower-tier
            # token can never clear a refund the matrix gates higher.
            amount_tier = "auto"
        elif amt >= super_above_rs:
            amount_tier = "super"
        elif amt >= admin_above_rs:
            amount_tier = "admin"
        else:
            # < auto_below or between auto_below and admin_above -> auto tier
            # (managers can approve); only >= admin_above escalates.
            amount_tier = "auto"

        # required_tier may only RAISE the tier (max by severity), never lower it.
        _severity = {"auto": 0, "admin": 1, "super": 2}
        if required_tier in _TIER_ROLES and _severity.get(required_tier, 0) > _severity.get(amount_tier, 0):
            return required_tier  # type: ignore[return-value]
        return amount_tier

    @staticmethod
    def _tier_to_roles(tier: str) -> List[str]:
        return list(_TIER_ROLES.get(tier, _TIER_ROLES["auto"]))

    # --- create ------------------------------------------------------------

    def request(
        self,
        *,
        action_type: str,
        requested_by: str,
        requested_by_roles: Optional[List[str]] = None,
        store_id: Optional[str] = None,
        entity_id: Optional[str] = None,
        amount: Optional[float] = None,
        context: Optional[Dict[str, Any]] = None,
        reason: str = "",
        required_tier: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        only_roles: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Record a REQUESTED approval with a 60-min TTL. Dedupes an identical
        live (REQUESTED) request via dedupe_key. Fail-soft -> {"ok": False,
        "error": "no_db"} with no DB.

        ``only_roles`` may NARROW the roles the tier routes to (never widen):
        a discount over an area manager's cap goes to ADMIN / SUPERADMIN only
        (services/discount_approval)."""
        coll = self._coll()
        if coll is None:
            return {"ok": False, "error": "no_db"}

        if action_type not in ACTION_TYPES:
            return {"ok": False, "error": "unknown_action_type"}

        if action_type == "REFUND_APPROVAL_MATRIX":
            # A refund approval is bound to ONE bill and ONE amount: an
            # amount-less request cleared a refund of any size on the bill.
            # The approver card shows the bill's own number and customer, read
            # here -- never what the requester typed.
            ctx = dict(context or {})
            if not amount or float(amount) <= 0 or not ctx.get("order_id"):
                return {"ok": False, "error": "amount_and_order_required"}
            try:
                order = self._db.get_collection("orders").find_one({"order_id": ctx["order_id"]})
            except Exception:  # noqa: BLE001
                order = None
            if not order:
                return {"ok": False, "error": "order_not_found"}
            try:
                already = round(sum(
                    float(r.get("net_refund") or 0)
                    for r in self._db.get_collection("returns").find(
                        {"order_id": ctx["order_id"], "status": "COMPLETED"})
                ), 2)
            except Exception:  # noqa: BLE001
                already = None
            # First keys = what the approver card shows: the bill, the
            # customer, and what the bill has ALREADY refunded (split refunds).
            for k in ("order_number", "customer_name", "already_refunded", "prior_refunds", "running_total"):
                ctx.pop(k, None)
            context = {"order_number": order.get("order_number") or ctx["order_id"],
                       "customer_name": order.get("customer_name") or "",
                       "already_refunded": already, **ctx}

        # Dedupe: an identical live request returns the existing one.
        if dedupe_key:
            try:
                existing = coll.find_one(
                    {"dedupe_key": dedupe_key, "status": ApprovalStatus.REQUESTED.value,
                     "expires_at": {"$gt": _now()}},
                    {"_id": 0},
                )
                if existing:
                    return {
                        "ok": True,
                        "deduped": True,
                        "request_id": existing.get("request_id"),
                        "status": existing.get("status"),
                        "required_roles": existing.get("required_roles"),
                        "expires_at": _iso(existing.get("expires_at")),
                    }
            except Exception as e:  # noqa: BLE001
                logger.debug("[APPROVALS] dedupe lookup failed: %s", e)

        tier = self._resolve_tier(amount, action_type, store_id, entity_id, required_tier)
        # A supplier-money request is routed to the accounts roles whatever its
        # tier (R1); the tier itself is kept (consume's min_tier reads it).
        required_roles = approver_roles_for(
            {"action_type": action_type, "required_roles": self._tier_to_roles(tier)}
        )
        if only_roles:
            required_roles = [r for r in required_roles if r in set(only_roles)]
        now = _now()
        expires_at = now + timedelta(minutes=_validity_minutes())
        is_mc = action_type in MAKER_CHECKER_ACTIONS
        log_id = _new_log_id()

        doc: Dict[str, Any] = {
            "request_id": f"REQ-{uuid.uuid4().hex[:12]}",
            "action_type": action_type,
            "status": ApprovalStatus.REQUESTED.value,
            "requested_by": requested_by,
            "requested_by_roles": list(requested_by_roles or []),
            "store_id": store_id,
            "entity_id": entity_id,
            "amount": float(amount) if amount is not None else None,
            "required_tier": tier,
            "required_roles": required_roles,
            "context": context or {},
            "reason": reason or "",
            "maker_checker": is_mc,
            "created_at": now,
            "expires_at": expires_at,
            "reviewed_by": None,
            "reviewed_at": None,
            "reject_reason": None,
            # NO "approval_token" key until approve() mints one (L3-01). The
            # unique SPARSE index on approval_token skips a row only when the
            # field is MISSING: an explicit null IS indexed, so a second
            # pending request collided E11000 with the first one's null (and a
            # rejected / expired request held the null slot for good).
            "consumed": False,
            "consumed_at": None,
            "consumed_by": None,
            "audit_log_id": log_id,
            "audit_rows": {log_id: _owed("approval_requested", requested_by)},   # _record_trail
        }
        if dedupe_key:
            doc["dedupe_key"] = dedupe_key

        try:
            coll.insert_one(doc)
        except Exception as e:  # noqa: BLE001
            logger.warning("[APPROVALS] request insert failed (%s): %s", action_type, e)
            return {"ok": False, "error": "write_failed"}

        self._write_audit("approval_requested", doc, actor=requested_by, log_id=log_id)
        self._notify_approvers(doc)
        logger.info(
            "[APPROVALS] %s REQUESTED (%s, tier=%s) by %s",
            doc["request_id"], action_type, tier, requested_by,
        )
        return {
            "ok": True,
            "request_id": doc["request_id"],
            "status": doc["status"],
            "required_tier": tier,
            "required_roles": required_roles,
            "expires_at": _iso(expires_at),
        }

    # --- PIN throttle ------------------------------------------------------

    def _check_and_count_pin(self, user_id: str, pin: str) -> Dict[str, Any]:
        """Verify the PIN against the user's bcrypt hash with a brute-force
        throttle. Returns one of:
          {"ok": True}                                   -- correct PIN, counter reset
          {"ok": False, "error": "pin_not_set"}          -- no hash on the user
          {"ok": False, "error": "pin_locked", "retry_after_min": N}
          {"ok": False, "error": "wrong_pin", "remaining": N}

        The lock is enforced via a single atomic find_one_and_update on the user
        doc (Mongo, not Redis) so it works even with Redis absent. Five wrong
        attempts within a 15-minute rolling window lock the account.
        """
        from pymongo import ReturnDocument

        coll = self._users()
        if coll is None:
            return {"ok": False, "error": "no_db"}
        try:
            user = coll.find_one({"user_id": user_id})
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "no_db"}
        if not user:
            return {"ok": False, "error": "user_not_found"}

        pin_hash = user.get("approval_pin_hash")
        if not pin_hash:
            return {"ok": False, "error": "pin_not_set"}

        now = _now()
        attempts = user.get("pin_attempts") or {}
        count = int(attempts.get("count") or 0)
        window_start = attempts.get("window_start")
        window_open = (
            window_start is not None
            and (now - _as_aware(window_start)) < timedelta(minutes=_PIN_WINDOW_MIN)
        )

        # Locked: max attempts reached inside the live window.
        if window_open and count >= _PIN_MAX_ATTEMPTS:
            elapsed = now - _as_aware(window_start)
            retry_after = max(
                0, int((timedelta(minutes=_PIN_WINDOW_MIN) - elapsed).total_seconds() // 60) + 1
            )
            return {"ok": False, "error": "pin_locked", "retry_after_min": retry_after}

        if _verify_password(pin, pin_hash):
            # Correct -> clear the throttle.
            try:
                coll.update_one(
                    {"user_id": user_id},
                    {"$set": {"pin_attempts": {"count": 0, "window_start": now}}},
                )
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True}

        # Wrong PIN -> increment within the rolling window (reset the window if
        # it lapsed). Atomic on the single user doc.
        if window_open:
            try:
                updated = coll.find_one_and_update(
                    {"user_id": user_id},
                    {"$inc": {"pin_attempts.count": 1}},
                    return_document=ReturnDocument.AFTER,
                )
            except Exception:  # noqa: BLE001
                updated = None
            new_count = int(((updated or {}).get("pin_attempts") or {}).get("count") or count + 1)
        else:
            try:
                coll.update_one(
                    {"user_id": user_id},
                    {"$set": {"pin_attempts": {"count": 1, "window_start": now}}},
                )
            except Exception:  # noqa: BLE001
                pass
            new_count = 1

        if new_count >= _PIN_MAX_ATTEMPTS:
            return {"ok": False, "error": "pin_locked", "retry_after_min": _PIN_WINDOW_MIN}
        return {"ok": False, "error": "wrong_pin", "remaining": _PIN_MAX_ATTEMPTS - new_count}

    # --- approve (single atomic find_one_and_update mints the token) -------

    def approve(
        self,
        request_id: str,
        *,
        approver_user_id: str,
        approver_roles: List[str],
        pin: str,
        approver_store_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Approve a REQUESTED request, PIN-gated. The REQUESTED -> APPROVED
        transition is a SINGLE atomic find_one_and_update whose filter guards
        status/expiry/consumed AND mints the approval_token in the same op
        (CORRECTIONS P1/E4). Two racing approves -> exactly one token; the loser
        gets 409.

        Returns {"ok": True, "approval_token": ..., ...} or
        {"ok": False, "http": <code>, "error": <str>}.
        """
        from pymongo import ReturnDocument

        coll = self._coll()
        if coll is None:
            return {"ok": False, "http": 503, "error": "no_db"}

        req = self.get(request_id)
        if req is None:
            return {"ok": False, "http": 404, "error": "not_found"}

        # Pre-flight (non-atomic) gates: tier role + maker-checker + store scope.
        # These do not mutate; they 403 BEFORE we touch the PIN throttle so a
        # wrong-role caller can't burn an approver's attempts. The atomic guard
        # below is the only thing that flips the doc.
        roles = set(approver_roles or [])
        if _hidden_from(req, roles):
            return {"ok": False, "http": 404, "error": "not_found"}
        if not may_approve(req, roles):
            return {"ok": False, "http": 403, "error": "insufficient_tier"}

        if _is_maker_checker(req) and approver_user_id == req.get("requested_by"):
            return {"ok": False, "http": 403, "error": "cannot_approve_own"}

        if not self._store_scope_ok(req.get("store_id"), roles, approver_store_ids):
            return {"ok": False, "http": 403, "error": "store_scope"}

        # PIN gate + brute-force throttle.
        pin_res = self._check_and_count_pin(approver_user_id, pin)
        if not pin_res.get("ok"):
            err = pin_res.get("error")
            if err in ("pin_not_set", "pin_locked"):
                out = {"ok": False, "http": 423, "error": err}
            elif err == "wrong_pin":
                out = {"ok": False, "http": 403, "error": "wrong_pin",
                       "remaining": pin_res.get("remaining")}
            elif err in ("no_db",):
                out = {"ok": False, "http": 503, "error": "no_db"}
            else:
                out = {"ok": False, "http": 404, "error": err or "user_not_found"}
            if "retry_after_min" in pin_res:
                out["retry_after_min"] = pin_res["retry_after_min"]
            return out

        # THE atomic guard: only one writer can match-and-modify. The filter
        # encodes status==REQUESTED, not expired, not consumed; the update mints
        # the token in the SAME op.
        now = _now()
        token = f"APT-{uuid.uuid4().hex}"
        log_id = _new_log_id()
        updated = coll.find_one_and_update(
            {
                "request_id": request_id,
                "status": ApprovalStatus.REQUESTED.value,
                "consumed": False,
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "status": ApprovalStatus.APPROVED.value,
                    "approval_token": token,
                    "reviewed_by": approver_user_id,
                    # The roles the decider held when deciding. A domain that
                    # lets fewer roles decide than the tier routes to reads it
                    # (je_service: a journal takes only a checker's decision).
                    "reviewed_by_roles": sorted(roles),
                    "reviewed_at": now,
                    # Re-arm the validity window FROM THE APPROVAL (same atomic op):
                    # without this an approval minted at minute 50 of the request's
                    # 60-min TTL leaves only 10 min to consume -- "approve now,
                    # post at end-of-day" dead-ended. The token is now valid for a
                    # full validity window from the moment it was approved.
                    "expires_at": now + timedelta(minutes=_validity_minutes()),
                    f"audit_rows.{log_id}": _owed("approved", approver_user_id),   # _record_trail
                    "audit_log_id": log_id,
                }
            },
            return_document=ReturnDocument.AFTER,
        )

        if updated is None:
            # Disambiguate: expired vs already-reviewed (lost the race).
            return self._approve_failure(request_id)

        updated.pop("_id", None)
        self._write_audit("approved", updated, actor=approver_user_id, log_id=log_id)
        logger.info("[APPROVALS] %s APPROVED by %s", request_id, approver_user_id)
        return {
            "ok": True,
            "approval_token": token,
            "status": updated.get("status"),
            "reviewed_at": _iso(now),
            "request_id": request_id,
        }

    def _approve_failure(self, request_id: str) -> Dict[str, Any]:
        """Pure messaging helper after the atomic approve filter matched nothing.
        Lazy-flips an overdue REQUESTED row to EXPIRED."""
        doc = self._raw(request_id)
        if not doc:
            return {"ok": False, "http": 404, "error": "not_found"}
        self._record_trail([doc])
        status = doc.get("status")
        now = _now()
        if status == ApprovalStatus.REQUESTED.value and _as_aware(doc.get("expires_at")) <= now:
            self._lazy_expire(doc)
            return {"ok": False, "http": 410, "error": "expired"}
        if status in (ApprovalStatus.APPROVED.value, ApprovalStatus.REJECTED.value,
                      ApprovalStatus.CONSUMED.value):
            return {"ok": False, "http": 409, "error": "already_reviewed", "status": status}
        if status == ApprovalStatus.EXPIRED.value:
            return {"ok": False, "http": 410, "error": "expired"}
        return {"ok": False, "http": 409, "error": "conflict", "status": status}

    # --- reject ------------------------------------------------------------

    def reject(
        self,
        request_id: str,
        *,
        approver_user_id: str,
        approver_roles: List[str],
        pin: str,
        reason: str = "",
        approver_store_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Reject a REQUESTED request. Same PIN/role/scope/expiry guards as
        approve; atomic flip to REJECTED."""
        from pymongo import ReturnDocument

        coll = self._coll()
        if coll is None:
            return {"ok": False, "http": 503, "error": "no_db"}

        req = self.get(request_id)
        if req is None:
            return {"ok": False, "http": 404, "error": "not_found"}

        roles = set(approver_roles or [])
        if _hidden_from(req, roles):
            return {"ok": False, "http": 404, "error": "not_found"}
        if not may_approve(req, roles):
            return {"ok": False, "http": 403, "error": "insufficient_tier"}
        if not self._store_scope_ok(req.get("store_id"), roles, approver_store_ids):
            return {"ok": False, "http": 403, "error": "store_scope"}

        pin_res = self._check_and_count_pin(approver_user_id, pin)
        if not pin_res.get("ok"):
            err = pin_res.get("error")
            if err in ("pin_not_set", "pin_locked"):
                out = {"ok": False, "http": 423, "error": err}
            elif err == "wrong_pin":
                out = {"ok": False, "http": 403, "error": "wrong_pin",
                       "remaining": pin_res.get("remaining")}
            else:
                out = {"ok": False, "http": 503 if err == "no_db" else 404,
                       "error": err or "user_not_found"}
            if "retry_after_min" in pin_res:
                out["retry_after_min"] = pin_res["retry_after_min"]
            return out

        now = _now()
        log_id = _new_log_id()
        updated = coll.find_one_and_update(
            {
                "request_id": request_id,
                "status": ApprovalStatus.REQUESTED.value,
                "consumed": False,
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "status": ApprovalStatus.REJECTED.value,
                    "reviewed_by": approver_user_id,
                    "reviewed_by_roles": sorted(roles),
                    "reviewed_at": now,
                    "reject_reason": reason or "",
                    f"audit_rows.{log_id}": _owed("rejected", approver_user_id, reason),
                    "audit_log_id": log_id,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            return self._approve_failure(request_id)
        updated.pop("_id", None)
        self._write_audit("rejected", updated, actor=approver_user_id, reason=reason, log_id=log_id)
        logger.info("[APPROVALS] %s REJECTED by %s", request_id, approver_user_id)
        return {"ok": True, "status": updated.get("status"), "request_id": request_id}

    # --- consume (single atomic single-use) --------------------------------

    def consume_approval(
        self,
        *,
        consumed_by: str,
        action_type: str,
        request_id: Optional[str] = None,
        approval_token: Optional[str] = None,
        amount: Optional[float] = None,
        expected_store_id: Optional[str] = None,
        expected_context: Optional[Dict[str, Any]] = None,
        min_tier: Optional[str] = None,
        consumer_roles: Optional[List[str]] = None,
        consumed_for: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Spend an APPROVED approval EXACTLY ONCE. A SINGLE atomic
        find_one_and_update guards status==APPROVED, consumed==false, not
        expired; flips to CONSUMED in the same op. Two racing consumes -> exactly
        one wins; the loser gets "already_consumed".

        Post-match checks on the returned doc: action_type matches; (if an amount
        is supplied) amount <= the approved amount; and -- the P1-2 binding -- if
        ``expected_store_id`` is supplied it must equal the approval's store_id,
        and any key in ``expected_context`` must equal the approval's stored
        ``context`` value for that key (e.g. {"rma_id": "RMA-..."}). This binds a
        token to the exact resource + store it was minted for, so an APPROVED rtv
        token cannot be replayed against another store or another RMA. The
        binding is OPT-IN: callers that pass neither (the historical refund /
        discount_override / journal_entry / leave consumers) are UNAFFECTED. Any
        mismatch is rolled back so the approval is not silently burned.

        ``consumer_roles`` (opt-in, the generic /consume route passes the
        caller's): a supplier-money approval ('rtv', R1) is spent only by a role
        that may approve one -- anyone else gets "not_found", the answer a
        missing request gets, and the approval is left untouched.

        ``consumed_for`` (opt-in) names what spent the approval, stored in the
        SAME atomic write. A domain whose own write follows the spend reads it
        back to finish a spend whose write was lost (je_service.post_je: a
        journal's Post, D54) -- only ever for the action it names.
        """
        from pymongo import ReturnDocument

        coll = self._coll()
        if coll is None:
            return {"ok": False, "error": "no_db"}
        if not request_id and not approval_token:
            return {"ok": False, "error": "missing_identifier"}

        now = _now()
        ident: Dict[str, Any] = {}
        if request_id:
            ident["request_id"] = request_id
        if approval_token:
            ident["approval_token"] = approval_token

        if consumer_roles is not None:
            try:
                target = coll.find_one(ident, {"_id": 0, "action_type": 1})
            except Exception:  # noqa: BLE001
                if self._strict:
                    raise
                target = None
            if _hidden_from(target, consumer_roles):
                return {"ok": False, "error": "not_found"}

        log_id = _new_log_id()
        updated = coll.find_one_and_update(
            {
                **ident,
                "status": ApprovalStatus.APPROVED.value,
                "consumed": False,
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "status": ApprovalStatus.CONSUMED.value,
                    "consumed": True,
                    "consumed_at": now,
                    "consumed_by": consumed_by,
                    "consumed_for": consumed_for,
                    f"audit_rows.{log_id}": _owed("consumed", consumed_by),
                    "audit_log_id": log_id,
                }
            },
            return_document=ReturnDocument.AFTER,
        )

        if updated is None:
            return self._consume_failure(ident)

        updated.pop("_id", None)
        # The spend landed, whether it stands or is given back below: its row
        # is written now, after any row an earlier spend or give-back of this
        # request still owes. (A door that spends with no read first -- the
        # refund and discount doors -- would otherwise put this spend's row
        # ahead of theirs.)
        self._record_trail([updated])

        # Post-match validation. A mismatch must NOT keep the approval burned --
        # roll the doc back to APPROVED (atomic re-claim on consumed==True by us).
        # These are INDEPENDENT guards (not an elif chain): an in-bounds amount
        # must NOT short-circuit the store / context binding checks below.
        mismatch: Optional[str] = None
        if updated.get("action_type") != action_type:
            mismatch = "action_mismatch"
        if mismatch is None and amount is not None and updated.get("amount") is None                 and action_type == "REFUND_APPROVAL_MATRIX":
            mismatch = "amount_exceeded"  # an amount-less refund approval binds nothing
        if mismatch is None and amount is not None and updated.get("amount") is not None:
            # Compared in paise: float rupees drift by a fraction of a paisa.
            if int(round(float(amount) * 100)) > int(round(float(updated.get("amount")) * 100)):
                mismatch = "amount_exceeded"
        if mismatch is None and expected_store_id is not None \
                and updated.get("store_id") != expected_store_id:
            # P1-2: a token minted for store A cannot be consumed against store B.
            mismatch = "store_mismatch"
        if mismatch is None and expected_context:
            # P1-2: every supplied context key (e.g. rma_id) must match the value
            # the approval was minted with -- binds the token to its exact resource.
            stored_ctx = updated.get("context") or {}
            for _k, _v in expected_context.items():
                if stored_ctx.get(_k) != _v:
                    mismatch = "context_mismatch"
                    break
        if mismatch is None and min_tier is not None:
            # F27: the consumed token's approver STRENGTH must meet the caller's
            # required tier. The token's tier (required_tier) is minted from the
            # rupee amount alone; the refund matrix can demand MORE (reason-bump /
            # role-floor escalation). Without this guard a Rs 1,500 GOODWILL refund
            # (matrix -> 'admin') would be satisfiable by an amount-only 'auto'
            # token a STORE_MANAGER PIN-approved -- defeating the matrix. Reject +
            # roll back when the token is weaker than the matrix demands.
            _sev = {"auto": 0, "admin": 1, "super": 2}
            if _sev.get(updated.get("required_tier"), 0) < _sev.get(min_tier, 0):
                mismatch = "tier_too_low"

        if mismatch:
            # The spend landed and is given back: an audited give-back like
            # any other (release_consumption). Its 'consumed' row is written
            # (above) and a 'consume_released' row joins it, naming why.
            # Rolled back with no trace, a read of the request between the
            # two writes wrote 'consumed' for a spend with no give-back, and
            # the real spend then wrote a second one.
            self.release_consumption(updated.get("request_id"), consumed_by=consumed_by,
                                     reason=mismatch)
            return {"ok": False, "error": mismatch}

        logger.info("[APPROVALS] %s CONSUMED by %s", updated.get("request_id"), consumed_by)
        return {"ok": True, "request": _jsonable(updated)}

    def _unconsume(self, request_id: Optional[str], consumed_by: str, log_id: str, *,
                   reason: str = "") -> Optional[Dict[str, Any]]:
        """Put a spent approval back to APPROVED -- only the spender's own
        spend (atomic, guarded on consumed_by). The request as given back, or
        None when it was not.

        The same write names the give-back's own audit row on the request
        (``audit_rows.<log_id>``, _record_trail) with who released it and
        why. The spend it gives back did land and keeps its own 'consumed'
        row: every spend that is given back leaves the pair."""
        from pymongo import ReturnDocument

        coll = self._coll()
        if coll is None or not request_id:
            return None
        try:
            return coll.find_one_and_update(
                {"request_id": request_id, "consumed": True,
                 "consumed_by": consumed_by},
                {"$set": {
                    "status": ApprovalStatus.APPROVED.value,
                    "consumed": False,
                    "consumed_at": None,
                    "consumed_by": None,
                    "consumed_for": None,
                    f"audit_rows.{log_id}": _owed("consume_released", consumed_by, reason),
                }},
                projection={"_id": 0},
                return_document=ReturnDocument.AFTER,
            )
        except Exception:  # noqa: BLE001
            return None

    def release_consumption(self, request_id: str, *, consumed_by: str, reason: str = "") -> bool:
        """Give back a spent approval so it is not burned for nothing: its
        action then failed to save (the order that spent it was never
        written), or the spend did not match what was approved
        (consume_approval; ``reason`` says which). Audited as
        ``consume_released`` (a row the request names, so a release whose
        reply was lost still gets it: _record_trail)."""
        log_id = _new_log_id()
        doc = self._unconsume(request_id, consumed_by, log_id, reason=reason)
        if doc is None:
            return False
        self._record_trail([doc])
        return True

    def _consume_failure(self, ident: Dict[str, Any]) -> Dict[str, Any]:
        doc = None
        coll = self._coll()
        if coll is not None:
            try:
                doc = coll.find_one(ident)
            except Exception:  # noqa: BLE001
                if self._strict:
                    raise
                doc = None
        if not doc:
            return {"ok": False, "error": "not_found"}
        self._record_trail([doc])
        status = doc.get("status")
        if doc.get("consumed") or status == ApprovalStatus.CONSUMED.value:
            return {"ok": False, "error": "already_consumed"}
        if status == ApprovalStatus.REQUESTED.value and _as_aware(doc.get("expires_at")) <= _now():
            self._lazy_expire(doc)
            return {"ok": False, "error": "expired"}
        if status == ApprovalStatus.EXPIRED.value:
            return {"ok": False, "error": "expired"}
        if status != ApprovalStatus.APPROVED.value:
            return {"ok": False, "error": "not_approved", "status": status}
        if _as_aware(doc.get("expires_at")) <= _now():
            return {"ok": False, "error": "expired"}
        return {"ok": False, "error": "not_approved", "status": status}

    # --- read --------------------------------------------------------------

    def _raw(self, request_id: str) -> Optional[Dict[str, Any]]:
        coll = self._coll()
        if coll is None:
            if self._strict:
                raise RuntimeError("approval store unavailable")
            return None
        try:
            return coll.find_one({"request_id": request_id}, {"_id": 0})
        except Exception:  # noqa: BLE001
            if self._strict:
                raise
            return None

    def _unread(self, exc: Exception, strict: Optional[bool] = None) -> List[Dict[str, Any]]:
        """A list of requests that could not be read: a strict engine raises
        (the routes answer 503 -- an empty inbox would say nothing waits); a
        lenient one answers no rows, as before. ``strict`` overrides the
        engine's setting for one call (pending_count)."""
        if self._strict if strict is None else strict:
            raise exc
        return []

    def get(self, request_id: str) -> Optional[Dict[str, Any]]:
        """Single fetch; lazy-flips an overdue REQUESTED row to EXPIRED, and
        writes any audit row the request's decisions still owe (_record_trail)."""
        doc = self._raw(request_id)
        if doc is None:
            return None
        self._record_trail([doc])
        if (
            doc.get("status") == ApprovalStatus.REQUESTED.value
            and _as_aware(doc.get("expires_at")) <= _now()
        ):
            self._lazy_expire(doc)
            doc["status"] = ApprovalStatus.EXPIRED.value
        return doc

    def list_inbox(
        self,
        approver_roles: List[str],
        store_ids: Optional[List[str]] = None,
        status: Optional[str] = None,
        limit: int = 100,
        *,
        strict: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Pending/history inbox for an approver. HQ roles (ADMIN/SUPERADMIN) see
        every store; STORE/AREA managers are scoped to ``store_ids``. A
        supplier-money request ('rtv', R1) is listed only for a role that may
        approve one -- a manager's inbox never holds one. A strict engine
        raises when the list could not be read (_unread); a lenient one
        answers no rows."""
        coll = self._coll()
        if coll is None:
            return self._unread(RuntimeError("approval store unavailable"), strict)
        q: Dict[str, Any] = {}
        if status and status.upper() != "ALL":
            q["status"] = status.upper()
        roles = set(approver_roles or [])
        # The action types _hidden_from keeps from this caller, named positively
        # (ACTION_TYPES is the closed set request() admits) so the filter is a
        # plain $in.
        hidden = {a for a in ACTION_TYPES if _hidden_from({"action_type": a}, roles)}
        if hidden:
            q["action_type"] = {"$in": sorted(ACTION_TYPES - hidden)}
        if not (roles & _HQ_ROLES):
            scoped = list(store_ids or [])
            # A scoped approver sees their stores' requests plus store-less ones.
            q["store_id"] = {"$in": scoped + [None]}
        try:
            rows = list(coll.find(q, {"_id": 0}).sort("created_at", -1).limit(int(limit)))
        except Exception as e:  # noqa: BLE001
            return self._unread(e, strict)
        self._record_trail(rows)
        return [_jsonable(r) for r in rows]

    def list_mine(self, requested_by: str, limit: int = 100) -> List[Dict[str, Any]]:
        coll = self._coll()
        if coll is None:
            return self._unread(RuntimeError("approval store unavailable"))
        try:
            rows = list(
                coll.find({"requested_by": requested_by}, {"_id": 0})
                .sort("created_at", -1)
                .limit(int(limit))
            )
        except Exception as e:  # noqa: BLE001
            return self._unread(e)
        self._record_trail(rows)
        return [_jsonable(r) for r in rows]

    def pending_count(
        self, approver_roles: List[str], store_ids: Optional[List[str]] = None
    ) -> Optional[int]:
        """How many requests wait for this approver, or None when the list
        could not be read (F-1411-D): a failed read is UNKNOWN, never 0 -- a
        badge showing 0 says nothing waits. A strict engine raises, as its
        list does. Counts at most 500 (the inbox read's cap)."""
        try:
            rows = self.list_inbox(
                approver_roles, store_ids, status="REQUESTED", limit=500, strict=True
            )
        except Exception:  # noqa: BLE001
            if self._strict:
                raise
            return None
        return len(rows)

    # --- expiry ------------------------------------------------------------

    def expire_stale(self) -> int:
        """Flip every overdue REQUESTED doc to EXPIRED, one audit row each.
        Called by TASKMASTER's 5-min tick. NOT a TTL-delete (rows stay
        auditable). Fail-soft -> 0 with no DB."""
        coll = self._coll()
        if coll is None:
            return 0
        now = _now()
        try:
            stale = list(
                coll.find(
                    {"status": ApprovalStatus.REQUESTED.value, "expires_at": {"$lt": now}},
                    {"_id": 0},
                )
            )
        except Exception:  # noqa: BLE001
            return 0
        count = 0
        for doc in stale:
            if self._expire(doc):
                count += 1
        if count:
            logger.info("[APPROVALS] expire_stale flipped %d stale request(s)", count)
        return count

    def _expire(self, doc: Dict[str, Any]) -> bool:
        """Flip one overdue REQUESTED request to EXPIRED, with its audit row
        (named on the request in the same write, as each decision names its
        own: _record_trail). True when this call made the flip. Fail-soft."""
        coll = self._coll()
        if coll is None:
            return False
        log_id = _new_log_id()
        try:
            res = coll.update_one(
                {"request_id": doc.get("request_id"), "status": ApprovalStatus.REQUESTED.value},
                {"$set": {"status": ApprovalStatus.EXPIRED.value,
                          f"audit_rows.{log_id}": _owed("expired", "SYSTEM")}},
            )
        except Exception:  # noqa: BLE001
            return False
        if not getattr(res, "modified_count", 0):
            return False
        self._write_audit("expired", dict(doc, status=ApprovalStatus.EXPIRED.value),
                          actor="SYSTEM", log_id=log_id)
        return True

    def _lazy_expire(self, doc: Dict[str, Any]) -> None:
        self._expire(doc)

    # --- internals ---------------------------------------------------------

    def _store_scope_ok(
        self,
        request_store_id: Optional[str],
        approver_roles: set,
        approver_store_ids: Optional[List[str]],
    ) -> bool:
        if approver_roles & _HQ_ROLES:
            return True
        if not request_store_id:
            return True  # store-less request is org-wide
        return request_store_id in set(approver_store_ids or [])

    def can_act(
        self,
        doc: Dict[str, Any],
        *,
        approver_user_id: Optional[str],
        approver_roles: List[str],
        approver_store_ids: Optional[List[str]] = None,
    ) -> bool:
        """Would approve / reject get past their role, maker-checker and store
        gates for this caller? (The PIN and the live state are not checked.)
        The inbox stamps it on each row so a screen offers the buttons only
        where they work -- the same checks approve() runs, in one place."""
        roles = set(approver_roles or [])
        if not may_approve(doc, roles):
            return False
        if _is_maker_checker(doc) and approver_user_id == doc.get("requested_by"):
            return False
        return self._store_scope_ok(doc.get("store_id"), roles, approver_store_ids)

    def _set(self, request_id: str, fields: Dict[str, Any]) -> None:
        coll = self._coll()
        if coll is None or not fields:
            return
        try:
            coll.update_one({"request_id": request_id}, {"$set": fields})
        except Exception as e:  # noqa: BLE001
            logger.warning("[APPROVALS] update failed for %s: %s", request_id, e)

    def _notify_approvers(self, doc: Dict[str, Any]) -> None:
        """Best-effort in-app bell for every eligible approver + a durable bus
        event. Fail-soft; never blocks the request. Outbound WhatsApp is
        MEGAPHONE's job (DISPATCH_MODE gated) and is intentionally not done
        synchronously here.

        The topbar bell queries the ``notifications`` collection strictly by
        ``user_id`` (NOTIFICATION_SCHEMA), so a role-only doc would never reach a
        person. We therefore fan OUT one user-targeted bell per eligible approver
        (the request's required_roles, store-scoped for STORE/AREA managers,
        global for HQ), skipping the requester (they cannot approve their own).
        Deduped per (request_id, user_id) so a re-run never double-rings."""
        if self._db is None:
            return
        # 1. Durable bus event (cross-worker + audit/activity-feed). Fail-soft.
        self._emit_request_event(doc)
        try:
            ncoll = self._db.get_collection("notifications")
        except Exception:  # noqa: BLE001
            return
        if ncoll is None:
            return

        amount = doc.get("amount")
        # An 'rtv' amount is supplier money (owner ruling 2026-10-01). Its bell
        # rings only for the roles it is routed to -- the accounts roles, who
        # may see it (R1, _eligible_approver_ids) -- so it names the amount.
        msg_amt = ("Rs " + format(amount, ".2f")) if amount is not None else "review"
        action = str(doc.get("action_type") or "")
        # Refund-matrix approvals land on the refund-only queue; everything else
        # on the generic approvals inbox.
        action_url = (
            "/returns/approvals"
            if action == "REFUND_APPROVAL_MATRIX"
            else "/approvals"
        )
        label = _ACTION_LABELS.get(action, action.replace("_", " ").title() or "Approval")
        ctx = doc.get("context") or {}
        # Surface human context the maker stamped (cashier / customer / order) so
        # the bell reads in NAMES, not UUIDs.
        who = ctx.get("requested_by_name") or ""
        order_ref = ctx.get("order_number") or ctx.get("order_id") or ""
        bits = [f"{label} for {msg_amt}"]
        if order_ref:
            bits.append(f"order {order_ref}")
        if who:
            bits.append(f"raised by {who}")
        message = " - ".join(bits)

        now = _now()
        for uid in self._eligible_approver_ids(doc):
            try:
                ncoll.update_one(
                    {"request_id": doc.get("request_id"), "user_id": uid},
                    {
                        "$setOnInsert": {
                            "notification_id": f"NTF-APR-{uuid.uuid4().hex[:10]}",
                            "notification_type": "approval_request",
                            "user_id": uid,
                            "title": "Approval required",
                            "message": message,
                            "entity_type": "approval_request",
                            "entity_id": doc.get("request_id"),
                            "request_id": doc.get("request_id"),
                            "action_url": action_url,
                            "for_roles": doc.get("required_roles"),
                            "store_id": doc.get("store_id"),
                            "priority": "HIGH",
                            "status": "PENDING",
                            "source": "APPROVALS",
                            "created_at": now,
                        }
                    },
                    upsert=True,
                )
            except Exception:  # noqa: BLE001
                logger.debug("[APPROVALS] bell write skipped for %s", uid, exc_info=True)

    def _eligible_approver_ids(self, doc: Dict[str, Any]) -> List[str]:
        """Active users who may approve this request: anyone holding one of the
        roles it is routed to (approver_roles_for: the accounts roles for an
        'rtv', else its tier's), store-scoped for every non-HQ role (HQ roles
        see every store). Excludes the requester (maker-checker /
        cannot-approve-own). Fail-soft -> []."""
        users = self._users()
        if users is None:
            return []
        required = approver_roles_for(doc)
        if not required:
            return []
        requester = doc.get("requested_by")
        store_id = doc.get("store_id")
        out: List[str] = []
        seen = set()
        for role in required:
            q: Dict[str, Any] = {"roles": role, "is_active": True}
            # STORE/AREA managers are store-scoped; HQ roles are global. A
            # store-less request (org-wide) is visible to all of the role.
            if role not in _HQ_ROLES and store_id:
                q["store_ids"] = store_id
            try:
                rows = list(users.find(q))
            except Exception:  # noqa: BLE001
                continue
            for u in rows:
                uid = u.get("user_id") or u.get("_id")
                if not uid:
                    continue
                uid = str(uid)
                if uid == requester or uid in seen:
                    continue
                seen.add(uid)
                out.append(uid)
        return out

    def _emit_request_event(self, doc: Dict[str, Any]) -> None:
        """Publish an ``approval.requested`` event on the agent bus (cross-worker
        + persisted to agent_events for the activity feed). Fail-soft: any error
        (no bus, no loop, publish failure) is a silent no-op -- the bell + the
        request itself never depend on it."""
        try:
            import asyncio

            from agents.event_bus import get_event_bus

            bus = get_event_bus(db=self._db)
            payload = {
                "request_id": doc.get("request_id"),
                "action_type": doc.get("action_type"),
                "amount": doc.get("amount"),
                "store_id": doc.get("store_id"),
                "required_roles": doc.get("required_roles"),
                "required_tier": doc.get("required_tier"),
            }
            coro = bus.publish("approval.requested", payload, source="approvals")
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None and loop.is_running():
                # Inside an event loop (the FastAPI request path): fire-and-forget.
                loop.create_task(coro)
            else:
                asyncio.run(coro)
        except Exception:  # noqa: BLE001
            logger.debug("[APPROVALS] event emit skipped", exc_info=True)

    # --- audit -------------------------------------------------------------

    def _audit_repo(self):
        coll = self._audit_coll()
        if coll is not None:
            try:
                from database.repositories.audit_repository import AuditRepository

                return AuditRepository(coll)
            except Exception as e:  # noqa: BLE001
                logger.debug("[APPROVALS] AuditRepository build failed: %s", e)
        try:
            from api.dependencies import get_audit_repository

            return get_audit_repository()
        except Exception as e:  # noqa: BLE001
            logger.debug("[APPROVALS] get_audit_repository unavailable: %s", e)
            return None

    def _record_trail(self, docs: List[Dict[str, Any]]) -> None:
        """Write, once, every audit row the actions on the requests of
        ``docs`` still owe (D84), in the order they were made.

        request / approve / reject / consume_approval / release_consumption
        and the expiry each name their audit row on the request -- its log
        id, the action, who made it and why (``audit_rows.<log id>``, _owed)
        -- in the SAME single-document write that makes the change. A name is
        only ever added: a request spent and given back more than once keeps
        every spend's and every give-back's row named (one name per kind of
        action let a second spend replace the name of an earlier row not yet
        written, and that row was lost for good). When a write lands and its
        reply is lost the caller is told to try again (503) and the row was
        never written; when only the audit insert fails the change stands
        without it. Every engine read of a request -- get, the inbox and
        "mine" lists, the already-decided / already-spent answers a retry
        gets -- and every spend and give-back runs this: a row named on the
        request and missing from the trail is written under that id (the
        unique _id lets it land once), naming who made the action, never the
        reader.

        A request decided by a previous version carries no note and has its
        row already, so nothing of its is written here. Fail-soft: a check
        that fails writes nothing, and a row that cannot be written holds
        back the later rows of its request (the rows stay named; the next
        read, spend or give-back writes them, still in order)."""
        owed = {log_id: (doc, note)                     # in the order the request named them
                for doc in docs
                for log_id, note in ((doc or {}).get("audit_rows") or {}).items()
                if isinstance(note, dict) and note.get("action") in _TRAIL}
        if not owed:
            return
        try:
            written = {r.get("_id") for r in self._audit_coll().find(
                {"_id": {"$in": list(owed)}}, {"_id": 1})}
        except Exception as e:  # noqa: BLE001
            logger.warning("[APPROVALS] could not check the audit rows of %s: %s",
                           sorted({d.get("request_id") for d, _ in owed.values()}), e)
            return
        stuck = set()       # requests with a row that could not be written
        for log_id, (doc, note) in owed.items():
            if log_id in written or doc.get("request_id") in stuck:
                continue
            action = note["action"]
            if self._write_audit(
                action,
                # as the request stood when the action was made
                dict(doc, status=_TRAIL[action], consumed=action == "consumed"),
                actor=note.get("actor") or "SYSTEM",
                reason=note.get("reason") or "",
                log_id=log_id,
            ) is None:
                # Not written (the audit store failed, or another reader is
                # writing these same rows): none of this request's later
                # rows goes in ahead of it. The next read carries on.
                stuck.add(doc.get("request_id"))

    def _write_audit(
        self,
        action: str,
        request_doc: Dict[str, Any],
        *,
        actor: str,
        reason: str = "",
        log_id: Optional[str] = None,
    ) -> Optional[str]:
        """Append a hash-chained ``approval_request`` row via
        AuditRepository.create. NEVER includes the PIN value or any bcrypt hash.
        Fail-soft -> None; the lifecycle transition still happens."""
        repo = self._audit_repo()
        if repo is None:
            return None
        log_id = log_id or _new_log_id()
        # before/after snapshots are PIN-free by construction: request_doc is an
        # approval_requests row (no pin fields). Snapshot only auditable fields.
        snapshot = {
            "request_id": request_doc.get("request_id"),
            "action_type": request_doc.get("action_type"),
            "status": request_doc.get("status"),
            "amount": request_doc.get("amount"),
            "required_tier": request_doc.get("required_tier"),
            "store_id": request_doc.get("store_id"),
            "consumed": request_doc.get("consumed"),
        }
        doc = {
            "log_id": log_id,
            "action": action,
            "entity_type": "approval_request",
            "entity_id": request_doc.get("request_id"),
            "user_id": actor,
            "actor": actor,
            "source": "APPROVALS",
            "action_type": request_doc.get("action_type"),
            "before_state": None,
            "after_state": snapshot,
            "reason": reason or None,
            "severity": "INFO",
            "timestamp": _now(),
        }
        try:
            created = repo.create(doc)
        except Exception as e:  # noqa: BLE001
            logger.warning("[APPROVALS] audit write failed for %s: %s",
                           request_doc.get("request_id"), e)
            return None
        if created is None:
            return None
        return created.get("log_id", log_id)

    def _write_pin_audit(self, action: str, user_id: str, actor: str) -> Optional[str]:
        """Audit a PIN set/clear. The PIN value + hash are NEVER recorded."""
        repo = self._audit_repo()
        if repo is None:
            return None
        log_id = f"AUD-{uuid.uuid4().hex[:12]}"
        doc = {
            "log_id": log_id,
            "action": action,
            "entity_type": "approval_request",
            "entity_id": f"pin:{user_id}",
            "user_id": actor,
            "actor": actor,
            "source": "APPROVALS",
            "before_state": None,
            "after_state": {"pin_for_user": user_id, "has_pin": action == "pin_set"},
            "severity": "INFO",
            "timestamp": _now(),
        }
        try:
            created = repo.create(doc)
        except Exception:  # noqa: BLE001
            return None
        return (created or {}).get("log_id", log_id)


# ============================================================================
# Module helpers
# ============================================================================


def _new_log_id() -> str:
    return f"AUD-{uuid.uuid4().hex[:12]}"


# Each audited action a request names the row of (_record_trail), and the
# status the request had when it was made.
_TRAIL = {
    "approval_requested": ApprovalStatus.REQUESTED.value,
    "approved": ApprovalStatus.APPROVED.value,
    "rejected": ApprovalStatus.REJECTED.value,
    "consumed": ApprovalStatus.CONSUMED.value,
    "consume_released": ApprovalStatus.APPROVED.value,
    "expired": ApprovalStatus.EXPIRED.value,
}


def _owed(action: str, actor: str, reason: str = "") -> Dict[str, Any]:
    """What a request stores under ``audit_rows.<log id>`` for the audit row
    one of its actions owes (_record_trail): the action, who made it, why."""
    return {"action": action, "actor": actor, "reason": reason or None}


def _as_aware(dt: Any) -> datetime:
    """Coerce a stored datetime to a tz-aware UTC datetime for safe comparison.
    Mongo round-trips naive UTC; treat naive as UTC. A missing value sorts as
    'already expired' (epoch)."""
    if dt is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except Exception:  # noqa: BLE001
            return datetime.min.replace(tzinfo=timezone.utc)
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    return datetime.min.replace(tzinfo=timezone.utc)


def _jsonable(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(doc)
    out.pop("_id", None)
    for k in ("created_at", "expires_at", "reviewed_at", "consumed_at",
              "approval_pin_set_at"):
        if k in out:
            out[k] = _iso(out[k])
    return out


def request_approval(
    db,
    *,
    action_type: str,
    requested_by: str,
    requested_by_roles: Optional[List[str]] = None,
    store_id: Optional[str] = None,
    entity_id: Optional[str] = None,
    amount: Optional[float] = None,
    context: Optional[Dict[str, Any]] = None,
    reason: str = "",
    required_tier: Optional[str] = None,
    dedupe_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Module-level convenience so a domain router can open a request in one
    call. Fail-soft like create_proposal: returns None when there is no DB (or
    the underlying request could not be recorded); never raises."""
    if db is None:
        return None
    try:
        res = ApprovalEngine(db=db).request(
            action_type=action_type,
            requested_by=requested_by,
            requested_by_roles=requested_by_roles,
            store_id=store_id,
            entity_id=entity_id,
            amount=amount,
            context=context,
            reason=reason,
            required_tier=required_tier,
            dedupe_key=dedupe_key,
        )
        # A no_db / write_failed result is surfaced as None for the fail-soft
        # agent path (matches proposals.create_proposal).
        if not res or not res.get("ok"):
            return None
        return res
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("[APPROVALS] request_approval helper failed: %s", e)
        return None
