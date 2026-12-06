"""
IMS 2.0 - Payroll & Salary Router
==================================
Salary management, advances, payslips, and incentive integration
Indian salary structure with PF, ESI, PT, TDS deductions
"""

from api.utils.event_time import utc_now_iso

from fastapi import APIRouter, Depends, Query, HTTPException, Body
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Dict, Literal
from datetime import datetime, date, timedelta
from calendar import monthrange
import uuid
from pymongo.errors import DuplicateKeyError
import math
import logging

logger = logging.getLogger(__name__)

from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from .auth import get_current_user, require_roles
from .points import self_only_rows
from ..dependencies import store_in_view
from ..dependencies import (
    get_audit_repository,
    validate_store_access,
    resolve_store_scope,
    can_access_store_scoped,
)
from ..utils.ist import now_ist, ist_day_start_utc, ist_date_str, ist_month_window_utc
from ..services.name_resolver import order_actor_id, order_actor_name_map
from ..services.online_order_status import SALE_DONE_STATUSES
from ..services.payroll_engine import (
    DEFAULT_PT_SLABS,
    pt_for,
    pt_code_for_state,
    compute_payroll,
    PayrollInputError,
    POSTED_PAYROLL_STATUSES,
)
from ..services import payroll_period_guard
from ..services.payroll_exports import (
    statutory_summary,
    build_salary_jv_xml,
    build_pf_ecr,
    build_payslip_html,
)
from ..services.salary_visibility import SALARY_ADMIN_ROLES

# Import database connection
import sys
import os

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

try:
    from database.connection import get_db

    DATABASE_AVAILABLE = True
except ImportError:
    DATABASE_AVAILABLE = False

router = APIRouter()


# ============================================================================
# SCHEMAS
# ============================================================================


class OtherAllowance(BaseModel):
    """A named extra earning line in the CTC."""

    name: str
    amount: float = 0.0


# Owner ruling 2026-11-11 (audit L3-17): the admin records the employee's
# gender on the salary setup and the payroll engine uses it to pick the
# Professional Tax slab in a state whose slab differs by gender. "" (or
# nothing) means NOT SET: the engine then uses the general (male) slab,
# exactly as it did before this field existed.
Gender = Optional[Literal["MALE", "FEMALE", ""]]
_GENDER_HELP = (
    "MALE / FEMALE, for the Professional Tax slab. Empty = not set "
    "(the general slab applies)"
)


class SalaryConfig(BaseModel):
    """Employee Structured-CTC salary configuration. All amounts are MONTHLY.

    Earnings = basic + hra + conveyance + medical + special_allowance + sum(other).
    Statutory deductions (PF/ESI/PT/TDS) are computed by the payroll engine
    (Phase 2); this config only stores the inputs/flags + identifiers.
    """

    employee_id: str
    entity_id: Optional[str] = Field(default=None, description="Employing legal entity")
    store_id: Optional[str] = Field(
        default=None, description="Primary work store (PT state)"
    )
    designation: Optional[str] = None
    department: Optional[str] = None
    date_of_joining: Optional[str] = None
    # Earnings (monthly)
    basic: float = Field(..., gt=0, description="Monthly Basic")
    hra: float = Field(default=0.0, ge=0, description="Monthly HRA (absolute)")
    conveyance: float = Field(default=0.0, ge=0, description="Monthly conveyance")
    medical: float = Field(default=0.0, ge=0, description="Monthly medical")
    special_allowance: float = Field(default=0.0, ge=0)
    other_allowances: List[OtherAllowance] = Field(default_factory=list)
    # Statutory toggles + params
    pf_applicable: bool = Field(default=True)
    pf_wage_ceiling_cap: bool = Field(
        default=True, description="PF on min(basic, 15000) when True"
    )
    esi_applicable: Optional[bool] = Field(
        default=None, description="None -> auto-eligible when gross <= 21000"
    )
    pt_applicable: bool = Field(default=True)
    gender: Gender = Field(default=None, description=_GENDER_HELP)
    tds_monthly: float = Field(default=0.0, ge=0, description="Manual monthly TDS")
    # Statutory identifiers
    uan: Optional[str] = Field(default=None, description="PF Universal Account Number")
    esi_ip_number: Optional[str] = None
    pan: Optional[str] = None
    # Bank (for salary register / transfer)
    bank_account_no: Optional[str] = None
    bank_ifsc: Optional[str] = None
    bank_name: Optional[str] = None
    # Commission (HR-3): percentage of closed-order revenue earned as commission.
    # Default 0 means commission is not applicable for this employee.
    commission_rate_percent: float = Field(
        default=0.0,
        ge=0,
        le=100,
        description="Commission rate (%) applied to closed order revenue",
    )


class SalaryConfigUpdate(BaseModel):
    """Partial update for an existing salary config (all fields optional)."""

    entity_id: Optional[str] = None
    store_id: Optional[str] = None
    designation: Optional[str] = None
    department: Optional[str] = None
    date_of_joining: Optional[str] = None
    basic: Optional[float] = Field(default=None, gt=0)
    hra: Optional[float] = Field(default=None, ge=0)
    conveyance: Optional[float] = Field(default=None, ge=0)
    medical: Optional[float] = Field(default=None, ge=0)
    special_allowance: Optional[float] = Field(default=None, ge=0)
    other_allowances: Optional[List[OtherAllowance]] = None
    pf_applicable: Optional[bool] = None
    pf_wage_ceiling_cap: Optional[bool] = None
    esi_applicable: Optional[bool] = None
    pt_applicable: Optional[bool] = None
    gender: Gender = Field(default=None, description=_GENDER_HELP)
    tds_monthly: Optional[float] = Field(default=None, ge=0)
    uan: Optional[str] = None
    esi_ip_number: Optional[str] = None
    pan: Optional[str] = None
    bank_account_no: Optional[str] = None
    bank_ifsc: Optional[str] = None
    bank_name: Optional[str] = None
    is_active: Optional[bool] = None
    commission_rate_percent: Optional[float] = Field(default=None, ge=0, le=100)


class SalaryAdvance(BaseModel):
    """Salary advance request"""

    employee_id: str
    amount: float = Field(..., gt=0)
    date_requested: date = Field(default_factory=date.today)
    reason: Optional[str] = None


class AdvanceSettlement(BaseModel):
    """Settle advance from salary"""

    advance_id: str
    settlement_month: int = Field(..., ge=1, le=12)
    settlement_year: int


class PayslipRequest(BaseModel):
    """Request payslip generation"""

    employee_id: str
    month: int = Field(..., ge=1, le=12)
    year: int


# ============================================================================
# RESPONSE SCHEMAS
# ============================================================================


class SalaryBreakdown(BaseModel):
    """Detailed salary breakdown"""

    basic: float
    hra: float
    conveyance: float
    medical: float
    special_allowance: float
    gross_salary: float
    pf_employee: float
    pf_employer: float
    professional_tax: float
    esi: float
    tds: float
    lwp_deduction: float
    advance_deduction: float
    net_pay: float


class SalaryRecord(BaseModel):
    """Monthly salary record"""

    salary_record_id: str
    employee_id: str
    employee_name: str
    month: int
    year: int
    breakdown: SalaryBreakdown
    status: str  # draft, calculated, approved, paid


class PayslipData(BaseModel):
    """Payslip data"""

    payslip_id: str
    employee_id: str
    employee_name: str
    employee_number: str
    designation: str
    department: str
    month: int
    year: int
    breakdown: SalaryBreakdown
    bank_account: Optional[str]
    generated_at: str


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def _get_db():
    """Get database connection.

    Prefer the shared ``dependencies.get_db`` (which falls back to the SEEDED
    mock DB when no live Mongo is connected) so payroll config / PT-slab / salary
    endpoints work in a mock / test / fresh environment like every other router.
    The old code returned ``database.connection.get_db()`` directly, a
    NOT-connected handle whose ``get_collection()`` is None -> 500 with
    "'NoneType' object has no attribute 'find'" whenever Mongo was absent."""
    try:
        from ..dependencies import get_db as _dep_get_db

        db = _dep_get_db()
        if db is not None:
            return db
    except Exception:  # noqa: BLE001
        pass
    if not DATABASE_AVAILABLE:
        return None
    return get_db()


def _get_employee_details(db, employee_id: str, strict: bool = False) -> dict:
    """Get employee details from users collection.

    ``strict`` (the payroll run): a failed read refuses with 503 instead of
    answering an employee with no name, which would be saved on the row."""
    # ``is None``, never ``not db``: the staff payslip door (GET /hr/me/payslip)
    # hands in the raw Mongo database, which refuses a truth test. That raised
    # here and the staff member was told "no payslip" for a saved payroll run.
    if db is None:
        return {}
    try:
        users_coll = db.get_collection("users")
        user = users_coll.find_one({"user_id": employee_id})
        return user or {}
    except Exception as e:
        logger.error(f"Error in _get_employee_details: {str(e)}", exc_info=True)
        if strict:
            raise HTTPException(
                status_code=503,
                detail=f"The record of employee {employee_id} could not be read, "
                "so nothing was calculated or saved. Try again.",
            )
        return {}


def _get_salary_config(db, employee_id: str) -> Optional[dict]:
    """Get salary configuration for employee"""
    if db is None:  # see _get_employee_details
        return None
    try:
        salary_config_coll = db.get_collection("salary_config")
        config = salary_config_coll.find_one({"employee_id": employee_id})
        return config
    except Exception as e:
        logger.error(f"Error in _get_salary_config: {str(e)}", exc_info=True)
        return None


def _strip_id(doc: Optional[dict]) -> Optional[dict]:
    """Drop Mongo's _id so the doc is JSON-serializable."""
    if doc and "_id" in doc:
        return {k: v for k, v in doc.items() if k != "_id"}
    return doc


# ============================================================================
# SELF-OR-ADMIN GATE for the payslip routes that take a FREE employee id
# ============================================================================
# OWNER RULING 2026-08-09, verbatim: "nobody except admin/superadmin should see
# anyone elses salary."
#
# So reading ANOTHER employee's payslip is ADMIN / SUPERADMIN only. ACCOUNTANT,
# AREA_MANAGER and STORE_MANAGER get their OWN payslip and nothing else. This is
# STRICTER than both layers above it -- the rbac_policy rows for these paths
# (ACCOUNTANT / ADMIN / AREA_MANAGER / STORE_MANAGER) and the router-level mount
# gate at main.py:1509 (``require_roles(*_FINANCE_ROLES)``) still admit the whole
# manager tier one layer earlier, and this gate then refuses them on somebody
# else's id. That is a REAL loss of access for those three roles, taken
# deliberately on the owner's instruction; the PR body lists the exact screens.
#
# The tuple itself now lives in services/salary_visibility.py. It used to be a
# private constant here, and that is exactly how finance.py and payout.py came
# to leak the same figures by arithmetic: a rule that lives in one router's
# private tuple is a rule the next router never hears about. This alias keeps
# every existing reader in this file (and its tests) working unchanged while
# there is only ONE definition in the codebase.
_SALARY_CROSS_EMPLOYEE_ROLES = SALARY_ADMIN_ROLES

# The commission ledger keeps the WIDER manager tier. It is a sales-performance
# surface aggregated from orders attributed to staff, not salary, so the owner
# ruling above does not reach it and this PR leaves its behaviour byte-identical.
# Deliberately its OWN constant: the two rules are genuinely different now, and a
# single shared tuple would silently drag commission along the next time the
# salary rule moves (which is exactly what just happened to this file).
_COMMISSION_MANAGER_ROLES = (
    "SUPERADMIN",
    "ADMIN",
    "AREA_MANAGER",
    "STORE_MANAGER",
    "ACCOUNTANT",
)


def _is_commission_manager(current_user: dict) -> bool:
    """True when the caller may see commission rows for staff other than self."""
    caller_roles = current_user.get("roles") or []
    return any(r in caller_roles for r in _COMMISSION_MANAGER_ROLES)


def _is_salary_admin(current_user: dict) -> bool:
    """True for the only roles allowed to see other people's salary data."""
    caller_roles = current_user.get("roles") or []
    return any(r in caller_roles for r in _SALARY_CROSS_EMPLOYEE_ROLES)


def _assert_salary_admin(current_user: dict, action: str = "") -> None:
    """ADMIN / SUPERADMIN only -- for the AGGREGATE salary reads and the
    payroll SIGN-OFF writes.

    A store's salary sheet, the payroll-run grid, the statutory registers and
    the Tally / PF-ECR exports have no "self" row to fall back to: they are
    other people's pay by construction. Under the owner ruling they are simply
    closed to everyone below ADMIN.

    The totals-only exports (registers/summary, tally/salary-jv) are included
    DELIBERATELY even though they carry no per-employee row: these stores run
    1-5 staff, so a monthly net-pay total IS an individual's salary by
    subtraction, and a single-employee store's total is that person's pay
    exactly. Closing the per-employee routes while leaving the totals open
    would be a rule that only looks strict.

    OWNER RULING 2026-08-10 extends this to payroll SIGN-OFF: whoever approves
    payroll must be able to see what they are approving. An approval on figures
    the approver cannot read is a rubber stamp, not a control -- so the approve
    writes carry this same gate even though their responses contain no salary.
    ``action`` names the attempted action in the 403 so the toast reads as a
    permission message rather than a failure.

    ``detail`` is written in plain English because the frontend shows it to a
    store manager verbatim.
    """
    if _is_salary_admin(current_user):
        return
    raise HTTPException(
        status_code=403,
        detail=(
            f"Only an administrator may {action}. Please ask an administrator."
            if action
            else (
                "Payroll and salary data is restricted to administrators. "
                "Please ask an administrator."
            )
        ),
    )


def _assert_self_or_salary_admin(
    employee_id: str, current_user: dict, what: str = "payslip"
) -> None:
    """Authorize a read of ``employee_id``'s payslip (owner ruling + P1 panel).

    The three payslip routes took the employee id as a FREE path parameter with
    ``Depends(get_current_user)`` only -- no gate of their own -- so every caller
    the router-level mount admits (main.py:1509: ADMIN / AREA_MANAGER /
    STORE_MANAGER / ACCOUNTANT, plus SUPERADMIN, which ``require_roles``
    auto-passes) could read anyone's NET PAY, full CTC breakdown and BANK ACCOUNT
    by typing an id. The adversarial panel reproduced both halves of that in the
    real app: a store-less ACCOUNTANT received a body byte-identical to ADMIN's,
    and a STORE_MANAGER pinned to one store read employees of other stores and
    other legal entities.

    NOTE on what this does NOT fix: floor roles (CASHIER, SALES_STAFF,
    OPTOMETRIST, ...) never reached these routes in the first place -- the mount
    gate stops them -- and a per-user capability GRANT of ``payroll:read`` does
    not get them in either (it defeats the RBAC middleware but is then stopped by
    that same mount gate, verified pre-fix and post-fix). The exposure this gate
    closes is manager-tier and self-service, not floor staff.

    Rule (owner, 2026-08-09): SELF always; anyone ELSE is ADMIN / SUPERADMIN only.

    ``employee_id`` IS the user_id -- ``_get_employee_details`` looks it up as
    ``users.user_id`` -- so the self comparison is against the token's user_id.

    Rejects with 403 rather than silently rewriting the id to the caller's own: a
    PATH parameter names whose slip this is, and serving someone else's URL with
    your own numbers would be a lie the FE renders as fact.

    NOT additionally store-scoped. ``can_access_store_scoped`` returns False for
    EVERY store when an account carries no ``store_ids``, so that guard would
    404 such an admin outright; the panel verified it. Role + self is the whole
    rule.
    """
    caller_id = current_user.get("user_id") or current_user.get("id")
    if employee_id and caller_id and employee_id == caller_id:
        return
    if _is_salary_admin(current_user):
        return
    raise HTTPException(
        status_code=403,
        detail=(
            f"Only an administrator may view another employee's {what}. "
            "You can always see your own."
        ),
    )


# ============================================================================
# SALARY CONFIGURATION ENDPOINTS
# ============================================================================


@router.post("/config", status_code=201)
async def create_salary_config(
    config: SalaryConfig,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Create salary configuration for an employee (admin-only).

    Sets highly sensitive fields (basic salary, PAN, Aadhar, bank account),
    so it is restricted to ADMIN; SUPERADMIN auto-passes via require_roles.
    """
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        salary_config_coll = db.get_collection("salary_config")

        # Check if config already exists
        existing = salary_config_coll.find_one({"employee_id": config.employee_id})
        if existing:
            raise HTTPException(
                status_code=409, detail="Salary config already exists for this employee"
            )

        config_doc = config.model_dump()
        config_doc.update(
            {
                "config_id": str(uuid.uuid4()),
                "is_active": True,
                "created_at": utc_now_iso(),
                "updated_at": utc_now_iso(),
                "created_by": current_user.get("user_id"),
            }
        )

        salary_config_coll.insert_one(config_doc)

        return {"status": "success", "config_id": config_doc["config_id"]}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.get("/config/{employee_id}")
async def get_salary_config(
    employee_id: str, current_user: dict = Depends(get_current_user)
):
    """Get salary configuration for an employee.

    Store-scoped (BUG-062 sibling): the single-record GET carries the same
    bank/PAN/UAN/ESI PII as the LIST endpoint, but was gated only by
    authentication -- a STORE_MANAGER of store A could read ANY employee's
    full salary config by id. Mirror the per-object guard the prescriptions
    IDOR uses: resolve the config's store and 404-hide it from a caller whose
    store reach doesn't cover it. SUPERADMIN/ADMIN (cross-store) pass; a
    legacy config with NO store_id is readable only by those cross-store
    admins, never by store-scoped staff.

    OWNER RULING 2026-08-09: on top of that store guard, salary details for
    ANOTHER employee are ADMIN/SUPERADMIN only. A manager can still open their
    own config; the store guard below is kept as defence in depth.
    """
    _assert_self_or_salary_admin(employee_id, current_user, "salary details")
    db = _get_db()
    if db is None:
        return {"config": None}

    try:
        config = _get_salary_config(db, employee_id)
        if config and not can_access_store_scoped(
            config.get("store_id"), current_user
        ):
            # 404 (not 403) so an out-of-scope caller can't confirm the
            # employee/config even exists -- consistent with the Rx guards.
            raise HTTPException(status_code=404, detail="Salary config not found")
        return {"config": _strip_id(config) or {}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.put("/config/{employee_id}")
async def update_salary_config(
    employee_id: str,
    update: SalaryConfigUpdate,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Update an employee's salary configuration (admin-only). Partial update."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        coll = db.get_collection("salary_config")
        existing = coll.find_one({"employee_id": employee_id})
        if not existing:
            raise HTTPException(status_code=404, detail="Salary config not found")
        updates = {k: v for k, v in update.model_dump().items() if v is not None}
        if not updates:
            return {"status": "no_changes", "config_id": existing.get("config_id")}
        updates["updated_at"] = utc_now_iso()
        coll.update_one({"employee_id": employee_id}, {"$set": updates})
        return {
            "status": "success",
            "config": _strip_id(coll.find_one({"employee_id": employee_id})),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.get("/config")
async def list_salary_configs(
    store_id: Optional[str] = Query(None),
    entity_id: Optional[str] = Query(None),
    include_inactive: bool = Query(False),
    current_user: dict = Depends(get_current_user),
):
    """List salary configurations (optionally scoped by store or entity).

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only -- every row is somebody
    else's CTC, bank account and PAN.
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:  # an unreadable register is not an empty month
        raise HTTPException(status_code=503, detail="Database not available")
    # BUG-062 tail: salary configs carry bank/PAN/UAN PII -- a store-scoped role
    # must not read another store's by passing ?store_id (validate), nor all
    # stores by omitting it (pinned to own store; HQ roles still get all).
    store_id = resolve_store_scope(store_id, current_user)
    try:
        query: dict = {}
        if entity_id:
            query["entity_id"] = entity_id
        if store_id:
            query["store_id"] = store_id
        if not include_inactive:
            # legacy docs may lack is_active; treat absent as active
            query["is_active"] = {"$ne": False}
        configs = [_strip_id(c) for c in db.get_collection("salary_config").find(query)]
        # backlog #4: show the employee NAME, not the raw employee id.
        try:
            from ..services.name_resolver import employee_name_map

            nmap = employee_name_map(db, [c.get("employee_id") for c in configs])
            for c in configs:
                eid = c.get("employee_id")
                if eid and not c.get("employee_name") and str(eid) in nmap:
                    c["employee_name"] = nmap[str(eid)]
        except Exception:  # noqa: BLE001
            pass
        return {"configs": configs, "total": len(configs)}
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


class BulkSalaryConfig(BaseModel):
    """Wrapper for bulk salary-config upsert (backs the CSV import)."""

    configs: List[SalaryConfig]


@router.post("/config/bulk", status_code=201)
async def bulk_upsert_salary_config(
    payload: BulkSalaryConfig,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Bulk create/update salary configs (upsert by employee_id). CSV import target."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        coll = db.get_collection("salary_config")
        created, updated = 0, 0
        for cfg in payload.configs:
            doc = cfg.model_dump()
            existing = coll.find_one({"employee_id": cfg.employee_id})
            if existing:
                # A file with no gender column must not wipe the gender an
                # admin saved on the form (that would quietly move the
                # employee back to the general PT slab).
                if "gender" not in cfg.model_fields_set:
                    doc.pop("gender", None)
                doc["updated_at"] = utc_now_iso()
                coll.update_one({"employee_id": cfg.employee_id}, {"$set": doc})
                updated += 1
            else:
                doc.update(
                    {
                        "config_id": str(uuid.uuid4()),
                        "is_active": True,
                        "created_at": utc_now_iso(),
                        "updated_at": utc_now_iso(),
                        "created_by": current_user.get("user_id"),
                    }
                )
                coll.insert_one(doc)
                created += 1
        return {
            "status": "success",
            "created": created,
            "updated": updated,
            "total": created + updated,
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


# ============================================================================
# SALARY SHEET ENDPOINTS
# ============================================================================


def _flatten_payroll_row(record: dict) -> dict:
    """Convert a ``payroll`` collection row (written by the run engine) to the
    flat shape the salary-sheet and payslip endpoints return to the FE.

    The run engine stores a nested ``breakdown.earnings.*`` /
    ``breakdown.deductions.*`` structure. Feed this ONLY ``payroll`` rows: an
    old flat ``salary_records`` row has neither key and came out as all
    zeros beside its net pay (audit L3-16).
    """
    bd = record.get("breakdown") or {}
    earn = bd.get("earnings") or {}
    ded = bd.get("deductions") or {}

    basic = float(earn.get("basic", 0))
    hra = float(earn.get("hra", 0))
    conveyance = float(earn.get("conveyance", 0))
    medical = float(earn.get("medical", 0))
    # Two separate earnings, both inside gross: taking special OR other lost
    # one of them from the itemised payslip (DEC05 residual, r3).
    special = float(earn.get("special_allowance", 0) or 0)
    other = float(earn.get("other_allowances", 0) or 0)
    # A stored 0 is a real figure (a month spent on unpaid leave earns 0), so
    # fall back only when the key is MISSING -- `or` turned 0 into full gross.
    earned_gross = earn.get("earned_gross")
    if earned_gross is None:
        earned_gross = earn.get("full_gross")
    earned_gross = float(earned_gross or 0)
    incentive = float(earn.get("incentive", 0) or 0)
    # Gross = total earnings INCLUDING the incentive, the engine's own
    # total_earnings -- the figure the server print and the statutory summary
    # call Gross. Earned gross alone left a payslip of 20,000 gross - 100
    # deductions = 20,000 net that no one could reconcile (DEC05 HQ-PAY12).
    gross = earn.get("total_earnings")
    gross = float(earned_gross + incentive if gross is None else gross)
    pf_emp = float(ded.get("pf_employee", 0))
    esi_emp = float(ded.get("esi_employee", 0) or ded.get("esi", 0))
    pt = float(ded.get("professional_tax", 0))
    tds = float(ded.get("tds", 0))
    lwp_ded = float(ded.get("lwp_deduction", 0) or ded.get("advance_recovery", 0) * 0)
    adv_ded = float(ded.get("advance_recovery", 0) or ded.get("advance_deduction", 0))
    net = float(bd.get("net_pay", 0) or record.get("net_salary", 0))

    return {
        # ID field: payroll rows use payroll_id; legacy used salary_record_id.
        # Expose both so the FE key always resolves.
        "salary_record_id": record.get("payroll_id")
        or record.get("salary_record_id")
        or "",
        "payroll_id": record.get("payroll_id") or "",
        "employee_id": record.get("employee_id", ""),
        "employee_name": record.get("employee_name", ""),
        "basic": basic,
        "hra": hra,
        "conveyance": conveyance,
        "medical": medical,
        "allowances": conveyance + medical + special + other,
        "other_allowances": other,
        "incentive": incentive,
        "gross_salary": gross,
        "pf_employee": pf_emp,
        "esi": esi_emp,
        "professional_tax": pt,
        "tds": tds,
        "lwp_deduction": lwp_ded,
        "advance_deduction": adv_ded,
        "net_pay": net,
        "status": record.get("status", "DRAFT"),
        # Keep the nested breakdown so the print endpoint / Tally export still work.
        "breakdown": {
            "basic": basic,
            "hra": hra,
            "conveyance": conveyance,
            "medical": medical,
            "special_allowance": special,
            "other_allowances": other,
            "incentive": incentive,
            "gross_salary": gross,
            "pf_employee": pf_emp,
            "pf_employer": float(
                (record.get("breakdown") or {})
                .get("employer_contributions", {})
                .get("pf_employer_total", 0)
            ),
            "esi": esi_emp,
            "professional_tax": pt,
            "tds": tds,
            "lwp_deduction": lwp_ded,
            "advance_deduction": adv_ded,
            "total_deductions": float(ded.get("total_deductions", 0)),
            "net_pay": net,
        },
    }


@router.get("/salary-sheet")
async def get_salary_sheet(
    month: int,
    year: int,
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get monthly salary sheet for all employees in a store.

    Reads ONLY the ``payroll`` collection (written by POST /payroll/run).
    Owner ruling 2026-11-11 (audit L3-16): the payroll engine is the official
    salary calculation. A month with no payroll run is an empty sheet -- the
    old ``salary_records`` rows are no longer shown here (they came out as
    zero Basic/HRA/Gross/deductions beside a net pay). Those rows stay stored,
    untouched.

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only. A store's salary sheet is
    every colleague's pay in one table; there is no "self" version of it (staff
    use GET /hr/me/payslip).
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:  # an unreadable sheet is not an empty month
        raise HTTPException(status_code=503, detail="Database not available")

    active_store = store_in_view(store_id, current_user)
    payroll_period_guard.sweep_stranded(db, year, month)

    try:
        query: dict = {"month": month, "year": year}
        if active_store:
            query["store_id"] = active_store

        records = list(db.get_collection("payroll").find(query))

        salary_data = [_flatten_payroll_row(r) for r in records]

        return {
            "month": month,
            "year": year,
            "store_id": active_store,
            "salaries": salary_data,
            "total": len(salary_data),
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


# REMOVED 2026-08-10 (owner decision): GET /payroll/salary/{employee_id}.
#
# It returned the RAW, unprojected ``salary_records`` document for any employee
# id -- bank_account_no, pan and ctc_annual included -- to any caller the router
# mount admitted, with no store check and no self check. The security panel
# pulled a Bokaro employee's bank account and PAN with a Pune manager's token.
#
# The owner chose REMOVAL over restriction: the route had NO frontend caller
# (verified across frontend/src), everything it served is available from
# GET /payroll/payslip/{employee_id} (self-or-admin) and GET /hr/me/payslip
# (self), and a deleted surface cannot be re-opened by a future capability
# grant, a policy-row edit or a mis-scoped refactor. Its rbac_policy row is
# deleted with it, so the route/policy parity check stays green in both
# directions.


# ============================================================================
# SALARY CALCULATION ENDPOINT
# ============================================================================


# Said to anyone who still calls the old salary writer. Plain words: the owner
# reads this on screen if an old bookmark or script hits the route.
OLD_SALARY_CALCULATION_OFF = (
    "The old salary calculation is switched off. Salaries are calculated in "
    "Payroll Run (HR > Payroll Run): run the month there. Nothing was saved."
)


@router.post("/salary/calculate")
async def calculate_salary(current_user: dict = Depends(get_current_user)):
    """SWITCHED OFF (owner ruling 2026-11-11, audit L3-16). Always refuses.

    This was a second salary calculator: for one and the same salary setup it
    gave a different net pay from the payroll engine (it read "ESI: auto" as
    "ESI: no", used a flat PT and its own TDS guess) and saved the result to
    ``salary_records``. The owner ruled the payroll engine (POST /payroll/run)
    the official calculation, so this door writes nothing and says where to go.
    The calculator itself is deleted; stored ``salary_records`` rows are left
    exactly as they are.

    The route (and its rbac_policy row) stays so an old caller gets this plain
    answer instead of a bare 404. ADMIN/SUPERADMIN are told 410; everyone else
    is refused 403 first, as before (owner ruling 2026-08-09/10).
    """
    _assert_salary_admin(current_user, "create or recalculate a salary record")
    raise HTTPException(status_code=410, detail=OLD_SALARY_CALCULATION_OFF)


# ============================================================================
# SALARY ADVANCE ENDPOINTS
# ============================================================================


@router.post("/advances", status_code=201)
async def record_salary_advance(
    advance: SalaryAdvance, current_user: dict = Depends(get_current_user)
):
    """Record a salary advance.

    OWNER RULING 2026-08-09/10, WRITE side: ADMIN/SUPERADMIN only, matching the
    read twin twelve lines below (GET /payroll/advances/{employee_id}), whose
    own docstring is the argument -- "an outstanding advance is a deduction from
    pay, so it is salary data". Gating one direction of the same data was the
    repo's dominant defect shape landing inside the file that had just swept
    for it.

    Reach before this gate: ANY manager-tier caller could author an advance
    against ANY employee ORG-WIDE. _get_employee_details resolves the name with
    a bare find_one({"user_id": ...}) and no store scope, and the row is stamped
    with the CALLER's active_store_id -- so the record crossed stores and legal
    entities, and its author could not read it back.

    ADMIN-only rather than self-or-admin, for the same reason as
    /salary/calculate: seeing your own pay is harmless, AUTHORING a deduction
    against yourself is the obvious way to launder one.
    """
    _assert_salary_admin(current_user, "record a salary advance")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        salary_advances_coll = db.get_collection("salary_advances")

        employee = _get_employee_details(db, advance.employee_id)
        if not employee:
            raise HTTPException(status_code=404, detail="Employee not found")

        advance_doc = {
            "advance_id": str(uuid.uuid4()),
            "employee_id": advance.employee_id,
            "employee_name": employee.get("full_name", ""),
            "store_id": current_user.get("active_store_id"),
            "amount": advance.amount,
            "date_requested": advance.date_requested.isoformat(),
            "reason": advance.reason,
            "status": "pending",  # pending, approved, settled, deducted
            "settlement_salary_record_id": None,
            "created_at": utc_now_iso(),
            "created_by": current_user.get("user_id"),
        }

        salary_advances_coll.insert_one(advance_doc)

        return {
            "status": "success",
            "advance_id": advance_doc["advance_id"],
            "message": "Salary advance recorded",
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.get("/advances/{employee_id}")
async def get_salary_advances(
    employee_id: str,
    status: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get salary advance history for an employee.

    OWNER RULING 2026-08-09: an outstanding advance is a deduction from pay, so
    it is salary data -- SELF, or ADMIN/SUPERADMIN for anyone else.
    """
    _assert_self_or_salary_admin(employee_id, current_user, "salary advances")
    db = _get_db()
    if db is None:
        return {"advances": [], "total": 0}

    try:
        salary_advances_coll = db.get_collection("salary_advances")

        query = {"employee_id": employee_id}
        if status:
            query["status"] = status

        # _strip_id: a stored advance carries Mongo's ObjectId, which cannot be
        # serialised -- the raw rows made this read answer 500 from the first
        # advance onwards (the empty list was the only case that worked).
        advances = [_strip_id(a) for a in salary_advances_coll.find(query)]

        return {
            "employee_id": employee_id,
            "advances": advances,
            "total": len(advances),
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.post("/advances/{advance_id}/settle", status_code=200)
async def settle_salary_advance(
    advance_id: str,
    settlement: AdvanceSettlement = Body(...),
    current_user: dict = Depends(get_current_user),
):
    """Settle advance against salary.

    OWNER RULING 2026-08-09/10, WRITE side: ADMIN/SUPERADMIN only, matching the
    read twin. Before this gate any manager-tier caller could mark ANY advance
    settled without being able to read it -- and the response says "Advance
    settled and will be deducted from salary", a promise nothing in the payroll
    run currently keeps. Gating it now is what stops that becoming a real
    deduction the day someone wires it up.
    """
    _assert_salary_admin(current_user, "settle a salary advance")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        salary_advances_coll = db.get_collection("salary_advances")

        # Get advance
        advance = salary_advances_coll.find_one({"advance_id": advance_id})
        if not advance:
            raise HTTPException(status_code=404, detail="Advance not found")

        # Update advance status
        salary_advances_coll.update_one(
            {"advance_id": advance_id},
            {
                "$set": {
                    "status": "settled",
                    "settlement_month": settlement.settlement_month,
                    "settlement_year": settlement.settlement_year,
                    "settled_at": utc_now_iso(),
                    "settled_by": current_user.get("user_id"),
                }
            },
        )

        return {
            "status": "success",
            "advance_id": advance_id,
            "message": "Advance settled and will be deducted from salary",
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


# ============================================================================
# PAYSLIP ENDPOINTS
# ============================================================================


def _build_payslip_from_run_row(run_row: dict, employee: dict, db: object) -> dict:
    """Build a payslip dict from a ``payroll`` collection run row.

    Returns the flat breakdown shape the FE payslip display expects.
    """
    flat = _flatten_payroll_row(run_row)
    cfg = _get_salary_config(db, run_row.get("employee_id", ""))
    return {
        "payslip_id": run_row.get("payroll_id") or str(uuid.uuid4()),
        "employee_id": run_row.get("employee_id", ""),
        "employee_name": employee.get("full_name", "")
        or run_row.get("employee_name", ""),
        "employee_number": employee.get("employee_number", ""),
        "designation": employee.get("designation", ""),
        "department": employee.get("department", ""),
        "month": run_row.get("month"),
        "year": run_row.get("year"),
        "breakdown": flat["breakdown"],
        "bank_account": cfg.get("bank_account") if cfg else None,
        "generated_at": run_row.get("updated_at")
        or run_row.get("created_at")
        or datetime.now().isoformat(),
        # DRAFT / APPROVED / PAID: every payslip screen and print shows it.
        "status": run_row.get("status", "DRAFT"),
    }


def _is_posted(run_row: dict) -> bool:
    """True once an administrator has approved the row (APPROVED or PAID)."""
    return run_row.get("status") in POSTED_PAYROLL_STATUSES


def _copy_issued(copy: dict) -> bool:
    """May staff see this STORED payslip copy (``payslips`` collection)?

    The staff rule for a run row applied to a copy: a copy that says what it
    is must say APPROVED or PAID. A copy explicitly marked DRAFT (or any other
    status) is withheld from staff exactly like a DRAFT run row; an
    administrator still sees it, labelled with its status.

    A copy with NO status at all is an old-format slip, written before
    payslips carried a status (the salary-record path below still writes
    them). Those have always been shown to their employee as issued payslips
    and still are -- nothing on them says draft, and hiding them would take
    away history staff can see today.
    """
    status = copy.get("status")
    return not status or str(status).upper() in POSTED_PAYROLL_STATUSES


def _not_ready(run_row: dict) -> dict:
    """The payslip-door answer for a DRAFT the caller may not see yet: no
    figures, only which month is still being prepared."""
    return {"month": run_row.get("month"), "year": run_row.get("year")}


def _latest_payslip(db, employee_id: str, include_draft: bool) -> dict:
    """An employee's most recent payslip, as the door's whole answer:
    ``{"payslip": ...}`` plus ``"not_ready": {month, year}`` when a newer DRAFT
    was withheld. The ONE read behind GET /payroll/payslip/{employee_id} and
    the staff GET /hr/me/payslip.

    The ``payroll`` run row is the payslip: it is rebuilt from that row on
    every read and nothing is stored. The old code materialised a copy in
    ``payslips`` on the first read and served that copy forever, so a draft
    that was rerun, approved or paid afterwards kept showing its first figures.
    A copy is served only for a month NEWER than the newest run row (a month
    the run engine never computed); for the same month the run row wins.

    ``include_draft`` is True only for an administrator preparing payroll.
    Staff see a payslip once it is APPROVED or PAID: while the newest run row
    is a DRAFT they get their newest approved one (if any) and ``not_ready``.
    A stored copy is never the fallback then -- it may be the draft itself, as
    the old code materialised it. A stored copy explicitly marked DRAFT is
    withheld from staff too, wherever it sits (see _copy_issued); it is simply
    not shown, with no ``not_ready``, because no payroll run exists that
    could ever approve it.
    """

    def _newest(coll_name: str, extra: Optional[dict] = None) -> Optional[dict]:
        found = list(
            db.get_collection(coll_name)
            .find({"employee_id": employee_id, **(extra or {})})
            .sort([("year", -1), ("month", -1)])
            .limit(1)
        )
        return found[0] if found else None

    def _period(doc: dict) -> tuple:
        return (doc.get("year") or 0, doc.get("month") or 0)

    def _built(row: Optional[dict]) -> Optional[dict]:
        if not row:
            return None
        return _build_payslip_from_run_row(
            row, _get_employee_details(db, employee_id), db
        )

    run_row = _newest("payroll")
    # Newest stored copy this caller may see: staff skip a copy that is
    # explicitly not approved (see _copy_issued), the same rule as a run row.
    copies = (
        db.get_collection("payslips")
        .find({"employee_id": employee_id})
        .sort([("year", -1), ("month", -1)])
    )
    copy = next((c for c in copies if include_draft or _copy_issued(c)), None)
    if copy and (not run_row or _period(copy) > _period(run_row)):
        return {"payslip": _strip_id(copy)}
    if not run_row or include_draft or _is_posted(run_row):
        return {"payslip": _built(run_row)}
    posted = _newest("payroll", {"status": {"$in": list(POSTED_PAYROLL_STATUSES)}})
    return {"payslip": _built(posted), "not_ready": _not_ready(run_row)}


@router.get("/payslip/{employee_id}/{month}/{year}")
async def get_payslip(
    employee_id: str,
    month: int,
    year: int,
    current_user: dict = Depends(get_current_user),
):
    """Retrieve the payslip for an employee and month.

    Built from the ``payroll`` run row on EVERY read, so the payslip always
    agrees with the payroll run, the salary sheet and the printed slip -- while
    the run is a draft, after a rerun, and once it is approved and paid.
    Nothing is stored for a run row (see _latest_payslip for why).

    A DRAFT is shown only to an administrator (who is preparing it). Anyone
    else reading their OWN payslip gets ``payslip: None`` and ``not_ready``
    until the run is approved.

    A month the run engine never computed falls back to the legacy
    ``salary_records`` collection, materialised once in ``payslips`` exactly as
    before, so existing data is never lost.

    Self-or-ADMIN: see _assert_self_or_salary_admin. Live caller is the payslip
    tab of PayrollDashboard; under the owner ruling an ACCOUNTANT / AREA_MANAGER
    / STORE_MANAGER now only gets their own row there.
    """
    # Authorize BEFORE touching the DB so the answer is the same whether or not
    # Mongo is reachable (with no database the read answers 503).
    _assert_self_or_salary_admin(employee_id, current_user)
    db = _get_db()
    if db is None:  # an unreadable payslip is not "no payslip"
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        employee = _get_employee_details(db, employee_id)

        # The run-engine ``payroll`` row IS the payslip. Never cached.
        run_row = db.get_collection("payroll").find_one(
            {"employee_id": employee_id, "month": month, "year": year}
        )
        if run_row:
            if not (_is_posted(run_row) or _is_salary_admin(current_user)):
                return {"payslip": None, "not_ready": _not_ready(run_row)}
            return {"payslip": _build_payslip_from_run_row(run_row, employee, db)}

        # No run row for this month: the legacy path, unchanged.
        payslips_coll = db.get_collection("payslips")
        payslip = payslips_coll.find_one(
            {"employee_id": employee_id, "month": month, "year": year}
        )
        if payslip:
            # A stored copy explicitly marked DRAFT is a draft like any other:
            # only an administrator sees it (see _copy_issued).
            if not (_copy_issued(payslip) or _is_salary_admin(current_user)):
                return {"payslip": None}
            return {"payslip": _strip_id(payslip)}

        salary_record = db.get_collection("salary_records").find_one(
            {"employee_id": employee_id, "month": month, "year": year}
        )
        if not salary_record:
            return {"payslip": None}

        cfg = _get_salary_config(db, employee_id)
        payslip = {
            "payslip_id": str(uuid.uuid4()),
            "employee_id": employee_id,
            "employee_name": employee.get("full_name", ""),
            "employee_number": employee.get("employee_number", ""),
            "designation": employee.get("designation", ""),
            "department": employee.get("department", ""),
            "month": month,
            "year": year,
            "breakdown": salary_record.get("breakdown", {}),
            "bank_account": cfg.get("bank_account") if cfg else None,
            "generated_at": utc_now_iso(),
        }
        payslips_coll.insert_one({**payslip})
        return {"payslip": _strip_id(payslip)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.get("/payslip/{employee_id}")
async def get_latest_payslip(
    employee_id: str, current_user: dict = Depends(get_current_user)
):
    """Get the most recent payslip for an employee (see _latest_payslip).

    Self-or-ADMIN: see _assert_self_or_salary_admin. Staff self-service on the
    /my-work page goes through GET /hr/me/payslip (self-only, mounted WITHOUT
    the finance-roles gate) and is untouched. The live caller here is the HR
    page's own-slip card, which passes the caller's own id -- still allowed.
    """
    _assert_self_or_salary_admin(employee_id, current_user)
    db = _get_db()
    if db is None:  # an unreadable payslip is not "no payslip"
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        return _latest_payslip(
            db, employee_id, include_draft=_is_salary_admin(current_user)
        )
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


# ============================================================================
# INCENTIVE INTEGRATION
# ============================================================================


@router.get("/incentive-summary/{employee_id}/{month}/{year}")
async def get_incentive_summary(
    employee_id: str,
    month: int,
    year: int,
    current_user: dict = Depends(get_current_user),
):
    """Get incentive earned for a month (integrated from incentives module).

    OWNER RULING 2026-08-09: an incentive is an earning line on the payslip, so
    it is salary data -- SELF, or ADMIN/SUPERADMIN for anyone else.
    """
    _assert_self_or_salary_admin(employee_id, current_user, "incentive earnings")
    db = _get_db()
    if db is None:
        return {"incentive": None}

    try:
        # A failed read answers 500 below: it used to answer 200 "Incentive
        # data not found", which reads as "no incentive this month".
        incentive = db.get_collection("incentives").find_one(
            {"staff_id": employee_id, "month": month, "year": year}
        )
        return {"incentive": _strip_id(incentive)}
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


# ============================================================================
# PROFESSIONAL TAX (PT) SLABS - state-aware, editable
# ============================================================================

# DEFAULT_PT_SLABS and pt_for() live in api/services/payroll_engine.py (single
# source of truth) and are imported at the top of this module.


@router.get("/pt-slabs")
async def list_pt_slabs(current_user: dict = Depends(get_current_user)):
    """List Professional Tax slabs for all states (returns seed defaults if none stored)."""
    db = _get_db()
    if db is None:  # D83: an unreadable slab is not "no stored slab"
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        slabs = [_strip_id(s) for s in db.get_collection("pt_slabs").find({})]
        if not slabs:
            return {
                "pt_slabs": list(DEFAULT_PT_SLABS.values()),
                "total": len(DEFAULT_PT_SLABS),
                "source": "defaults",
            }
        return {"pt_slabs": slabs, "total": len(slabs), "source": "db"}
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.get("/pt-slabs/{state_code}")
async def get_pt_slab(state_code: str, current_user: dict = Depends(get_current_user)):
    """Get the PT slab for one state (falls back to a seeded default)."""
    state_code = state_code.upper()
    db = _get_db()
    default = DEFAULT_PT_SLABS.get(state_code)
    if db is None:  # D83: an unreadable slab is not "no stored slab"
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        slab = db.get_collection("pt_slabs").find_one({"state_code": state_code})
        return {"pt_slab": _strip_id(slab) or default}
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


_VALID_PT_BASIS = {"MONTHLY", "ANNUAL"}


class PtSlabUpsert(BaseModel):
    """Create/replace a state's Professional Tax slab table."""

    state_name: Optional[str] = None
    basis: str = Field(default="MONTHLY")
    gender_aware: bool = False
    slabs: List[dict] = Field(default_factory=list)
    notes: Optional[str] = None

    @field_validator("basis")  # type: ignore[call-overload]
    @classmethod
    def _validate_basis(cls, v: str) -> str:
        uv = v.strip().upper()
        if uv not in _VALID_PT_BASIS:
            raise ValueError(f"basis must be one of {sorted(_VALID_PT_BASIS)}")
        return uv

    @field_validator("slabs")
    @classmethod
    def _validate_slabs(cls, v: List[dict]) -> List[dict]:
        """Each slab entry must have a non-negative 'tax' amount."""
        for i, slab in enumerate(v):
            if not isinstance(slab, dict):
                raise ValueError(f"slabs[{i}] must be an object")
            tax = slab.get("tax")
            if tax is not None and (not isinstance(tax, (int, float)) or tax < 0):
                raise ValueError(f"slabs[{i}].tax must be a non-negative number")
        return v


@router.put("/pt-slabs/{state_code}")
async def upsert_pt_slab(
    state_code: str,
    payload: PtSlabUpsert,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Create or replace a state's PT slab (admin-only)."""
    from ..services.org_validation import INDIAN_STATE_CODES

    state_code = state_code.upper()
    if state_code not in INDIAN_STATE_CODES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown state_code '{state_code}'. Must be a 2-digit GST state code.",
        )
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        coll = db.get_collection("pt_slabs")
        doc = payload.model_dump()
        doc["state_code"] = state_code
        doc["updated_at"] = utc_now_iso()
        coll.update_one({"state_code": state_code}, {"$set": doc}, upsert=True)
        return {
            "status": "success",
            "pt_slab": _strip_id(coll.find_one({"state_code": state_code})),
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.post("/pt-slabs/seed", status_code=201)
async def seed_pt_slabs(current_user: dict = Depends(require_roles("ADMIN"))):
    """Seed default Jharkhand + Maharashtra PT slabs (idempotent; admin-only)."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        coll = db.get_collection("pt_slabs")
        seeded = 0
        for state_code, slab in DEFAULT_PT_SLABS.items():
            if not coll.find_one({"state_code": state_code}):
                doc = dict(slab)
                doc["updated_at"] = utc_now_iso()
                coll.insert_one(doc)
                seeded += 1
        return {
            "status": "success",
            "seeded": seeded,
            "states": list(DEFAULT_PT_SLABS.keys()),
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


# ============================================================================
# PAYROLL RUN (compute -> DRAFT -> APPROVED -> PAID/locked)
# ============================================================================

# OUTER gate for the payroll-run family. Since the owner rulings of 2026-08-09
# and 2026-08-10, ACCOUNTANT passes this gate but is then refused inside the
# handler by _assert_salary_admin on every route that returns salary or signs
# payroll off (run, approve, tally-jv, pf-ecr). The wider outer gate is kept on
# purpose: it lets the handler answer with a plain-English 403 that the payroll
# screens show verbatim, instead of require_roles' generic message. Do not read
# this tuple as "the accountant can run payroll" -- they cannot.
_RUN_ROLES = ("ADMIN", "ACCOUNTANT")  # SUPERADMIN auto-passes


class PayrollRunRequest(BaseModel):
    """Compute (and optionally save) payroll for a month + scope."""

    month: int = Field(..., ge=1, le=12)
    year: int = Field(..., ge=2000, le=2100)
    store_id: Optional[str] = None
    entity_id: Optional[str] = None
    lwp_days: Dict[str, float] = Field(
        default_factory=dict
    )  # employee_id -> unpaid days
    incentives: Optional[Dict[str, float]] = None  # override; else auto-fetched
    advances: Dict[str, float] = Field(
        default_factory=dict
    )  # employee_id -> recovery amount
    dry_run: bool = False  # true = preview, do not persist

    @field_validator("advances")
    @classmethod
    def _no_negative_recovery(cls, v: Dict[str, float]) -> Dict[str, float]:
        """A recovery takes money back. A negative one RAISED net pay, in the
        preview and in the saved run alike (the engine refuses it too)."""
        for emp, amount in v.items():
            if not math.isfinite(amount) or amount < 0:
                raise ValueError(
                    f"Advance recovery cannot be negative (employee {emp}). "
                    "Enter 0 or a positive amount."
                )
        return v


class PayrollBatchAction(BaseModel):
    """Approve/lock all matching payroll rows for a month + scope."""

    month: int = Field(..., ge=1, le=12)
    year: int = Field(..., ge=2000, le=2100)
    store_id: Optional[str] = None
    entity_id: Optional[str] = None


class PayrollDiscardDraft(BaseModel):
    """Discard DRAFT payroll rows for one month: one employee's, or every
    draft of one shop. Exactly one of the two must be named."""

    month: int = Field(..., ge=1, le=12)
    year: int = Field(..., ge=2000, le=2100)
    employee_id: Optional[str] = None
    store_id: Optional[str] = None

    @model_validator(mode="after")
    def _one_employee_or_one_shop(self):
        if bool(self.employee_id) == bool(self.store_id):
            raise ValueError(
                "Name one employee, or one shop, whose payroll draft to discard."
            )
        return self


def _incentive_feed_for_store(db, store_id: Optional[str], month: int, year: int) -> dict:
    """{staff_id: rupees} from the LOCKED/PAID payout snapshot for a store-month.

    P0-4: the SC locked snapshot is the ONLY incentive source for payroll. The
    old `incentives`-collection read path is RETIRED -- payroll never sums two
    sources. No locked snapshot -> {} -> every staff gets 0 (never an estimate).
    """
    if db is None or not store_id:
        return {}
    from database.repositories.payout_snapshot_repository import (
        PayoutSnapshotRepository,
    )
    from api.services import scorecard_engine

    # A read failure raises: an unreadable payout is not an empty one.
    repo = PayoutSnapshotRepository(db.get_collection("payout_snapshots"))
    return scorecard_engine.get_incentive_for_payroll(
        store_id, year, month, snapshot_repo=repo
    )


def _stamp_consumed_snapshots(db, feed_cache: dict, month: int, year: int,
                              run_by: Optional[str]) -> None:
    """Stamp payroll_fed_at on each snapshot whose feed this run consumed.

    Idempotent across re-runs: the repo guard (find_one_and_update on
    payroll_fed_at:null) means only the FIRST run stamps. A later run still
    reads the SAME snapshot total (no double-count), it just doesn't re-stamp.
    Fail-soft -- a stamp failure never aborts the payroll run.
    """
    if db is None:
        return
    try:
        from database.repositories.payout_snapshot_repository import (
            PayoutSnapshotRepository,
        )

        repo = PayoutSnapshotRepository(db.get_collection("payout_snapshots"))
    except Exception:  # pragma: no cover - defensive
        return
    run_id = run_by or "payroll-run"
    for store_id, feed in (feed_cache or {}).items():
        if not feed:
            continue
        try:
            snap = repo.find_locked(store_id, year, month)
            if snap and snap.get("snapshot_id") and snap.get("payroll_fed_at") is None:
                repo.stamp_payroll_fed(
                    snap["snapshot_id"], f"{run_id}:{year}-{month:02d}"
                )
        except Exception:  # pragma: no cover - defensive
            continue


def _fetch_incentive(db, employee_id: str, month: int, year: int,
                     store_id: Optional[str] = None) -> float:
    """Monthly incentive for one employee from the LOCKED payout snapshot.

    P0-4: reads exactly ONE source (the SC snapshot feed). Returns 0.0 when
    the employee has no locked-snapshot incentive for the month."""
    feed = _incentive_feed_for_store(db, store_id, month, year)
    try:
        return round(float(feed.get(employee_id, 0.0)), 2)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0.0


def _resolve_pt_slab(db, config: dict) -> Optional[dict]:
    """Resolve the PT slab for an employee from their store's state.

    A failed read is not an empty read (D83): an unreadable shop is not a
    shop with no Professional Tax, and an unreadable stored slab is not "no
    stored slab", so neither falls back to the built-in slab. Both refuse the
    run (503) -- they run before anything is written."""
    state = None
    store_id = config.get("store_id")
    code = None
    try:
        if db is not None and store_id:
            store = db.get_collection("stores").find_one({"store_id": store_id})
            if store:
                state = store.get("state") or store.get("gst_state_code")
        code = pt_code_for_state(state)
        if not code:
            return None
        slab = (
            db.get_collection("pt_slabs").find_one({"state_code": code})
            if db is not None
            else None
        )
    except Exception as exc:
        logger.error("Payroll PT read failed: %s", exc)
        what = f"the Professional Tax slab for {code}" if code else f"shop {store_id}"
        raise HTTPException(
            status_code=503,
            detail=f"The Professional Tax for {config.get('employee_id')} could not "
            f"be worked out because {what} could not be read, so nothing was "
            "calculated or saved. Try again.",
        )
    return slab or DEFAULT_PT_SLABS.get(code)


def _scope_configs(db, store_id: Optional[str], entity_id: Optional[str]) -> list:
    query: dict = {"is_active": {"$ne": False}}
    if entity_id:
        query["entity_id"] = entity_id
    if store_id:
        query["store_id"] = store_id
    return list(db.get_collection("salary_config").find(query))


def _refuse_if_month_locked(db, year: int, month: int) -> None:
    """423 when the month's accounting period is locked. A locked month is
    also where a stalled run's late draft could sit, so it is swept first:
    that clean-up never waits for support."""
    from .finance import check_period_locked

    try:
        # strict: a lock that cannot be read refuses (503). Read as "not
        # locked", a run saved and an approval posted inside a locked month.
        check_period_locked(db, date(year, month, 1), strict=True)
    except HTTPException:
        payroll_period_guard.sweep_stranded(db, year, month)
        raise


@router.post("/run")
async def run_payroll(
    req: PayrollRunRequest,
    current_user: dict = Depends(require_roles(*_RUN_ROLES)),
):
    """Compute payroll for every active employee in scope.

    Persists DRAFT rows (idempotent per employee+month+year) unless dry_run.
    Already APPROVED/PAID rows are never overwritten. Saving is refused (423)
    when the month's accounting period is locked; a preview writes nothing and
    stays available.

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only. This is a WRITE, but its
    RESPONSE returns ``rows`` -- the full per-employee breakdown for everyone in
    scope -- so leaving it open to the ACCOUNTANT would hand back exactly the
    data the read routes now refuse. Running payroll is therefore an ADMIN task
    from here on; that operating cost is written up in the PR body.
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    # Financial control: saving a run writes payroll rows into the run's month,
    # the same as approve and lock below. Those two were gated and this was
    # not, so a draft could still be rewritten inside a closed month. A preview
    # (dry_run) writes nothing, so it is not gated.
    if not req.dry_run:
        _refuse_if_month_locked(db, req.year, req.month)
    try:
        configs = _scope_configs(db, req.store_id, req.entity_id)
        payroll_coll = db.get_collection("payroll")
        rows = []
        totals = {"gross": 0.0, "deductions": 0.0, "net": 0.0, "employer_cost": 0.0}
        # P0-4: incentive feed comes from the LOCKED payout snapshot ONLY, one
        # store-scoped fetch per store (cached across configs in the loop).
        _feed_cache: Dict[str, dict] = {}
        consumed: set = set()  # stores whose locked payout this run paid from

        def _store_feed(store_id: Optional[str]) -> dict:
            if not store_id:
                return {}
            if store_id not in _feed_cache:
                try:
                    _feed_cache[store_id] = _incentive_feed_for_store(
                        db, store_id, req.month, req.year
                    )
                except Exception as exc:
                    # A failed read is not "no incentive": saving 0 would
                    # underpay, or drop a clawback without a trace.
                    logger.error("Payroll incentive feed read failed: %s", exc)
                    raise HTTPException(
                        status_code=503,
                        detail=f"The locked incentive payout for shop {store_id}, "
                        f"{req.month:02d}/{req.year}, could not be read, so nothing "
                        "was calculated or saved. Try again.",
                    )
            return _feed_cache[store_id]

        # Every employee is computed BEFORE anything is written, so a run the
        # engine refuses (PayrollInputError) saves nothing for anyone.
        computed = []
        for cfg in configs:
            emp = cfg.get("employee_id")
            cfg_store = cfg.get("store_id")
            lwp = float(req.lwp_days.get(emp, 0) or 0)
            incentive = (req.incentives or {}).get(emp)
            locked = round(float(_store_feed(cfg_store).get(emp, 0.0)), 2)
            if incentive is None:
                consumed.add(cfg_store)
                incentive = max(locked, 0.0)
            # D67 (corrects D30, confirms D58(3)): a net clawback in the LOCKED
            # payout (roadmap decision #31: returns took back more kicker than
            # was earned) is never taken off pay by a run, with or without an
            # override. The full amount is kept on the row as not recovered;
            # only an explicit Accounts action deducts it (F-1410-A).
            set_aside = -locked if locked < 0 else 0.0  # never -0.0
            advance = float(req.advances.get(emp, 0) or 0)
            pt_slab = _resolve_pt_slab(db, cfg)
            employee_name = _get_employee_details(db, emp, strict=True).get("full_name", "")
            try:
                breakdown = compute_payroll(
                    cfg,
                    month=req.month,
                    year=req.year,
                    lwp_days=lwp,
                    incentive=incentive,
                    advance_recovery=advance,
                    pt_slab=pt_slab,
                    gender=cfg.get("gender", "ANY"),
                )
            except PayrollInputError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"{employee_name}: {exc}" if employee_name else str(exc),
                )
            doc = {
                "employee_id": emp,
                "employee_name": employee_name,
                "store_id": cfg.get("store_id"),
                "entity_id": cfg.get("entity_id"),
                "year": req.year,
                "month": req.month,
                "breakdown": breakdown,
                "basic_salary": breakdown["earnings"]["basic"],
                "allowances": round(
                    breakdown["earnings"]["earned_gross"]
                    - breakdown["earnings"]["basic"],
                    2,
                ),
                "incentives": breakdown["earnings"]["incentive"],
                "incentive_clawback_not_recovered": set_aside,
                "deductions": breakdown["deductions"]["total_deductions"],
                "advance_deduction": breakdown["deductions"]["advance_recovery"],
                "net_salary": breakdown["net_pay"],
                "status": "DRAFT",
                "updated_at": utc_now_iso(),
            }
            computed.append(doc)

        # The run and the period lock share one guard per month (see
        # payroll_period_guard): the claim is refused once the month is locked,
        # and the lock is refused while this run holds, or has touched, it.
        saving = not req.dry_run
        month_open = True  # False once the month is found locked under this run
        inserted: List[str] = []
        if saving:
            payroll_period_guard.claim_run(db, req.year, req.month)
        try:
            for doc in computed:
                emp = doc["employee_id"]
                breakdown = doc["breakdown"]
                if saving:
                    existing = payroll_coll.find_one(
                        {"employee_id": emp, "year": req.year, "month": req.month}
                    )
                    if existing and existing.get("status") in POSTED_PAYROLL_STATUSES:
                        rows.append(
                            {
                                "employee_id": emp,
                                "skipped": True,
                                "reason": f"already {existing.get('status')}",
                                "net_salary": existing.get("net_salary"),
                            }
                        )
                        continue
                    if not existing:
                        doc["payroll_id"] = str(uuid.uuid4())
                    # A new row's id is recorded in the guard in the same
                    # step, so if this insert stalls past a lock it is taken
                    # back (payroll_period_guard.sweep_stranded).
                    month_open = payroll_period_guard.renew_run(
                        db,
                        req.year,
                        req.month,
                        inserting=None if existing else doc["payroll_id"],
                    )
                    if not month_open:
                        break
                    if existing:
                        doc["payroll_id"] = existing.get("payroll_id")
                        # Written only if the row still has the status it was
                        # read with. Approve is one atomic update per row, so
                        # an approval given since that read wins: the row is
                        # never put back to DRAFT (D1: it is a cost from the
                        # moment it is approved), in an open month or behind a
                        # lock that this run stalled past.
                        key = {"employee_id": emp, "year": req.year, "month": req.month}
                        written = payroll_coll.update_one(
                            {**key, "status": existing.get("status")}, {"$set": doc}
                        )
                        if not getattr(written, "matched_count", 1):
                            now = payroll_coll.find_one(key)
                            rows.append(
                                {
                                    "employee_id": emp,
                                    "skipped": True,
                                    "reason": f"already {now.get('status')}"
                                    if now
                                    else "removed while this run was saving",
                                    "net_salary": (now or {}).get("net_salary"),
                                }
                            )
                            continue
                    else:
                        doc["created_at"] = utc_now_iso()
                        doc["created_by"] = current_user.get("user_id")
                        payroll_coll.insert_one(doc)
                        # Only once the insert is acknowledged: an insert
                        # that raised may still land later, so its id stays
                        # in the guard's ``pending`` for the sweep.
                        inserted.append(doc["payroll_id"])
                rows.append(_strip_id({k: v for k, v in doc.items()}))
                totals["gross"] += breakdown["earnings"]["total_earnings"]
                totals["deductions"] += breakdown["deductions"]["total_deductions"]
                totals["net"] += breakdown["net_pay"]
                totals["employer_cost"] += breakdown["ctc_cost"]
        finally:
            # Release, and take back any draft that landed behind a lock (only
            # after the run stalled past the guard's lease) -- also when the
            # release write fails, so none is left where it can never be
            # approved. A crash before this line is swept by the next payroll
            # request for the month (_refuse_if_month_locked).
            if saving and month_open:
                month_open = payroll_period_guard.finish_run(
                    db, req.year, req.month, inserted
                )
            elif saving:
                payroll_period_guard.sweep_stranded(db, req.year, req.month)
        if not month_open:
            raise HTTPException(
                status_code=423,
                detail=f"Accounting period {req.month:02d}/{req.year} is locked; "
                "cannot post to a closed month.",
            )
        # P0-4 double-feed guard: stamp payroll_fed_at on each consumed
        # snapshot. The repo's find_one_and_update is guarded on
        # payroll_fed_at:null so a SECOND run for the same month sees it
        # already stamped and the (re-read) feed is NOT added twice -- the
        # rows above already reflect the same single snapshot total.
        if not req.dry_run:
            _stamp_consumed_snapshots(
                db,
                {s: f for s, f in _feed_cache.items() if s in consumed},
                req.month,
                req.year,
                current_user.get("user_id"),
            )
        totals = {k: round(v, 2) for k, v in totals.items()}
        return {
            "status": "success",
            "month": req.month,
            "year": req.year,
            "count": len(rows),
            "dry_run": req.dry_run,
            "rows": rows,
            "totals": totals,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll run failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll run failed. Please try again."
        )


@router.get("/run/rows")
async def list_payroll_rows(
    month: int,
    year: int,
    store_id: Optional[str] = Query(None),
    entity_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """The salary register: saved payroll rows for a month + scope.

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only -- this is the whole run,
    every employee's gross, deductions and net pay.
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:  # an unreadable register is not an empty month
        raise HTTPException(status_code=503, detail="Database not available")
    # BUG-062 tail: scope the salary register to the caller's store reach.
    store_id = resolve_store_scope(store_id, current_user)
    # A stalled run's draft that landed behind a lock is gone before anyone
    # reads the register (payroll_period_guard.sweep_stranded).
    payroll_period_guard.sweep_stranded(db, year, month)
    try:
        query: dict = {"month": month, "year": year}
        if store_id:
            query["store_id"] = store_id
        if entity_id:
            query["entity_id"] = entity_id
        rows = [_strip_id(r) for r in db.get_collection("payroll").find(query)]
        totals = {
            "gross": round(
                sum(
                    (r.get("breakdown", {}).get("earnings", {}) or {}).get(
                        "total_earnings", 0
                    )
                    for r in rows
                ),
                2,
            ),
            "deductions": round(sum(r.get("deductions", 0) or 0 for r in rows), 2),
            "net": round(sum(r.get("net_salary", 0) or 0 for r in rows), 2),
        }
        return {"rows": rows, "total": len(rows), "totals": totals}
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.post("/approve")
async def approve_payroll(
    req: PayrollBatchAction,
    current_user: dict = Depends(require_roles(*_RUN_ROLES)),
):
    """Move DRAFT payroll rows to APPROVED for a month + scope.

    OWNER RULING 2026-08-10: ADMIN/SUPERADMIN only. The response carries no
    salary, so this is not a disclosure fix -- it is a controls fix. The
    ACCOUNTANT can no longer see the register (owner ruling 2026-08-09), and
    signing off figures you cannot read is a rubber stamp.
    """
    _assert_salary_admin(current_user, "approve a payroll run")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    # Financial control: approving payroll is a posting into the run's month.
    # Block it if that accounting period is locked (mirrors orders/returns/
    # vendors/expenses/finance-JE). Raises HTTPException(423) when locked.
    _refuse_if_month_locked(db, req.year, req.month)
    try:
        query: dict = {"month": req.month, "year": req.year, "status": "DRAFT"}
        if req.store_id:
            query["store_id"] = req.store_id
        if req.entity_id:
            query["entity_id"] = req.entity_id
        result = db.get_collection("payroll").update_many(
            query,
            {
                "$set": {
                    "status": "APPROVED",
                    "approved_by": current_user.get("user_id"),
                    "approved_at": utc_now_iso(),
                }
            },
        )
        return {"status": "success", "approved": getattr(result, "modified_count", 0)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll approve failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll approve failed. Please try again."
        )


@router.post("/lock")
async def lock_payroll(
    req: PayrollBatchAction,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    """Lock APPROVED payroll rows as PAID for a month + scope (final)."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    # Financial control: locking payroll as PAID is a posting into the run's
    # month. Block it if that accounting period is locked (mirrors orders/
    # returns/vendors/expenses/finance-JE). Raises HTTPException(423) when locked.
    _refuse_if_month_locked(db, req.year, req.month)
    try:
        query: dict = {"month": req.month, "year": req.year, "status": "APPROVED"}
        if req.store_id:
            query["store_id"] = req.store_id
        if req.entity_id:
            query["entity_id"] = req.entity_id
        result = db.get_collection("payroll").update_many(
            query,
            {"$set": {"status": "PAID", "paid_at": utc_now_iso()}},
        )
        return {"status": "success", "locked": getattr(result, "modified_count", 0)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payroll lock failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll lock failed. Please try again."
        )


@router.post("/discard-draft")
async def discard_payroll_draft(
    req: PayrollDiscardDraft,
    current_user: dict = Depends(get_current_user),
):
    """Remove DRAFT payroll rows: one employee's, or every draft of one shop,
    for one month. ADMIN / SUPERADMIN only.

    Decided 2026-11-11 (D15, audit L3-02 follow-up). A month cannot be locked
    while a payroll row is a draft, and a draft is rewritten only by a rerun,
    which covers ACTIVE salary setups. A draft whose setup was switched off
    afterwards was therefore stuck: the only way out was to approve a figure
    known to be wrong. A draft is never a cost (the P&L, Tally and the PF file
    count APPROVED and PAID rows only), so removing one cannot lose money.

    An APPROVED or PAID row is never removed (409), nothing is removed in a
    locked month (423), and every removed draft leaves an audit-log row: who,
    which employee, which month, the draft's net figure.

    Each removal is a durable operation (``payroll_discards``, see
    ``_open_discard``) written BEFORE the draft is deleted, holding who asked
    and the exact draft. A discard whose delete answer or audit write is lost
    is finished by the next identical request -- and by the period lock --
    from that record. A removed draft is never put back, so nothing can land
    behind a lock that committed meanwhile.
    """
    _assert_salary_admin(current_user, "discard a payroll draft")
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    audit_repo = get_audit_repository()
    if audit_repo is None:
        raise HTTPException(
            status_code=503,
            detail="The discard could not be written to the audit log, so "
            "nothing was discarded. Please try again.",
        )
    from .finance import check_period_locked

    period = {"month": req.month, "year": req.year}
    whose = (
        {"employee_id": req.employee_id}
        if req.employee_id
        else {"store_id": req.store_id}
    )
    # An earlier discard of this scope whose answer was lost is finished
    # first -- also in a month locked since: its draft is already gone, and
    # writing its audit row posts nothing.
    try:
        done = _settle_pending_discards(db, {**period, **whose}, audit_repo)
    except Exception as exc:  # noqa: BLE001
        logger.error("payroll discard settle failed: %s", exc)
        raise HTTPException(
            status_code=500,
            detail="An earlier discard here could not be finished and logged, "
            "so nothing new was discarded. Please try again.",
        )
    try:
        # strict, as run / approve / mark paid: a lock that cannot be read
        # refuses (503). Read as "not locked", a month locked before its guard
        # existed lost a draft (claim_run opens a fresh guard for it).
        check_period_locked(db, date(req.year, req.month, 1), strict=True)
    except HTTPException:
        if done:  # finished just now; nothing new is removed in a locked month
            return {"status": "success", "discarded": len(done), "employees": done}
        raise

    payroll_coll = db.get_collection("payroll")
    rows = list(payroll_coll.find({**period, **whose}))
    drafts = [r for r in rows if r.get("status") == "DRAFT"]
    if not drafts:
        if done:
            return {"status": "success", "discarded": len(done), "employees": done}
        posted = sorted(
            {r.get("status") for r in rows if r.get("status") in POSTED_PAYROLL_STATUSES}
        )
        if posted:
            raise HTTPException(
                status_code=409,
                detail=f"Payroll for {req.month}/{req.year} is already "
                f"{' / '.join(posted)} here, not a draft. Only a draft can be "
                "discarded: an approved or paid salary stays in the books.",
            )
        raise HTTPException(
            status_code=404,
            detail=f"There is no payroll draft to discard for {req.month}/{req.year}.",
        )

    # The claim is refused (423) once the month's guard is locked, also before
    # period_locks is written. Nothing here depends on holding it any longer:
    # a removed draft is never put back.
    payroll_period_guard.claim_run(db, req.year, req.month)
    try:
        for row in drafts:
            who = row.get("employee_name") or row.get("employee_id")
            try:
                op = _open_discard(db, row, current_user, audit_repo)
                one = op and _settle_discard(db, op, audit_repo, delete=True)
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 - said in plain words below
                logger.error("payroll discard of %s failed: %s", who, exc)
                before = (
                    f"{len(done)} draft(s) before it were discarded and logged. "
                    if done
                    else ""
                )
                raise HTTPException(
                    status_code=500,
                    detail=f"The discard of {who} could not be finished. {before}"
                    "Press Discard again to finish it: who asked and the "
                    "draft's figures are kept until then. If the row has gone "
                    "from the list, the month cannot be locked until it is "
                    "finished, and locking it finishes it.",
                )
            if one:
                done.append(one)
    finally:
        try:
            payroll_period_guard.release_run(db, req.year, req.month)
        except Exception:  # noqa: BLE001 - the claim lapses after its lease
            logger.exception("payroll discard: guard release failed")
    return {"status": "success", "discarded": len(done), "employees": done}


DISCARDS = "payroll_discards"


def _row_key(row: dict) -> dict:
    return {k: row.get(k) for k in ("employee_id", "year", "month")}


def _open_discard(db, row: dict, current_user: dict, audit_repo) -> Optional[dict]:
    """Write the durable discard operation for this exact draft BEFORE it is
    deleted: who asked, and the draft as it is now. One per employee-month
    (``_id``). An identical retry reuses the earlier, unfinished one. Any
    other unfinished one is settled first (finished if its draft is gone,
    cancelled if that draft was rewritten), then replaced. None when this
    exact draft is already gone (another request removed it after this one
    read it). 409 while another request replaces it."""
    ops = db.get_collection(DISCARDS)
    key = _row_key(row)
    op_id = "{employee_id}|{year}|{month}".format(**key)
    name = row.get("employee_name") or _get_employee_details(
        db, row.get("employee_id")
    ).get("full_name", "")
    op = {
        "_id": op_id,
        **key,
        "store_id": row.get("store_id"),
        "state": "PENDING",
        "version": row.get("updated_at"),
        "snapshot": {k: v for k, v in row.items() if k != "_id"},
        "employee_name": name,
        "by": {
            "user_id": current_user.get("user_id"),
            "user_name": current_user.get("full_name") or current_user.get("username"),
        },
        "requested_at": datetime.utcnow(),
        "audit_id": f"PAYROLL-DISCARD-{uuid.uuid4().hex}",
        "settled_at": None,
    }
    try:
        ops.insert_one(op)
        return op
    except DuplicateKeyError:
        pass
    old = ops.find_one({"_id": op_id})
    same = old and old.get("version") == op["version"] and (
        old.get("snapshot") or {}
    ).get("payroll_id") == row.get("payroll_id")
    if same and old.get("state") == "PENDING":
        # The same draft, asked again while it is still being discarded: this
        # request finishes that record, logged once, naming who asked first.
        return old
    if old and old.get("state") == "PENDING":
        _settle_discard(db, old, audit_repo)
        old = ops.find_one({"_id": op_id})
    # A finished record is replaced only for a draft that still exists exactly
    # as this request read it. Gone means another request removed (and logged)
    # it after this one read it: nothing to remove, nothing to log, not
    # counted. Read before the replacement, which is a compare-and-set, so a
    # competing discard of the same draft still loses with a 409.
    if old and old.get("state") != "PENDING" and db.get_collection("payroll").find_one(
        {**key, "payroll_id": row.get("payroll_id"), "status": "DRAFT",
         "updated_at": row.get("updated_at")}
    ) is None:
        return None
    if old and old.get("state") != "PENDING" and ops.find_one_and_update(
        {"_id": op_id, "audit_id": old.get("audit_id"), "state": old.get("state")},
        {"$set": {k: v for k, v in op.items() if k != "_id"}},
    ):
        return op  # finished (DONE/CANCELLED) or stale: this is a new discard
    raise HTTPException(
        status_code=409,
        detail="This draft is being discarded by someone else right now. "
        "Refresh the list.",
    )


def _settle_discard(db, op: dict, audit_repo, delete: bool = False) -> Optional[dict]:
    """Bring one discard operation to its end, idempotently. Returns the
    discarded employee once the draft is gone AND its audit row exists; None
    when the draft was not removed. Raises when a write fails: the operation
    stays PENDING and the next call carries on from where this one stopped.

    * ``delete``: remove the draft -- only the exact version the operation
      recorded, and only while it is a DRAFT. The caller is then told of a
      removal only when ITS delete removed the draft (F-1415-S): a draft
      already gone was removed by another request -- whose record this one
      may still finish and log, under that request's actor -- so this one
      answers None (the reply says discarded: 0), never counting a removal it
      did not make while a newer draft of the employee is still there.
    * the draft is still there unchanged: not removed yet (None, PENDING).
    * the same row was approved or rewritten by a rerun: this discard never
      happened (CANCELLED, no audit row).
    * the draft is gone: write its audit row exactly once (its id is fixed in
      the operation, and ``audit_logs._id`` is unique), drop its cached
      payslip copy, mark the operation DONE.
    """
    payroll = db.get_collection("payroll")
    ops = db.get_collection(DISCARDS)
    snap = op.get("snapshot") or {}
    key = _row_key(op)
    removed_here = True
    if delete:
        removed_here = bool(
            payroll.delete_one(
                {**key, "status": "DRAFT", "updated_at": op.get("version")}
            ).deleted_count
        )
    gone = {"employee_id": op.get("employee_id"), "employee_name": op.get("employee_name")}
    now = payroll.find_one(key)
    # A row with another payroll_id is a NEW draft run after this one was
    # removed; this discard's draft is gone all the same.
    if now is not None and now.get("payroll_id") == snap.get("payroll_id"):
        if now.get("status") == "DRAFT" and now.get("updated_at") == op.get("version"):
            return None
        ops.update_one(
            {"_id": op["_id"], "audit_id": op["audit_id"], "state": "PENDING"},
            {"$set": {"state": "CANCELLED", "settled_at": datetime.utcnow()}},
        )
        return None

    # Gone -- but maybe by ANOTHER request: this record may have been
    # cancelled (its draft was rewritten) and replaced while this request was
    # stalled. Then the removal is that request's, logged by it; this one only
    # counts if its own audit row was already written (someone finished it).
    if ops.find_one(
        {"_id": op["_id"], "audit_id": op["audit_id"], "state": {"$ne": "CANCELLED"}}
    ) is None:
        if removed_here and _audit_written(audit_repo, op["audit_id"]):
            return gone
        return None

    month, year = op.get("month"), op.get("year")
    name = op.get("employee_name") or op.get("employee_id")
    if not _audit_written(audit_repo, op["audit_id"]):
        logged = audit_repo.create(
            {
                "log_id": op["audit_id"],
                "action": "PAYROLL_DRAFT_DISCARDED",
                "entity_type": "PAYROLL",
                "entity_id": snap.get("payroll_id"),
                "store_id": snap.get("store_id"),
                "user_id": op["by"].get("user_id"),
                "user_name": op["by"].get("user_name"),
                "timestamp": op.get("requested_at") or datetime.utcnow(),
                "severity": "WARNING",
                "source": "domain",
                "description": f"Discarded the payroll draft of {name} for "
                f"{month}/{year} (net {snap.get('net_salary')})",
                "detail": {
                    "employee_id": op.get("employee_id"),
                    "employee_name": op.get("employee_name"),
                    "entity_id": snap.get("entity_id"),
                    "month": month,
                    "year": year,
                    "net_salary": snap.get("net_salary"),
                },
            }
        )
        # A lost answer, or a twin request that wrote it first (the fixed id
        # refused this one): what counts is that the row is there.
        if logged is None and not _audit_written(audit_repo, op["audit_id"]):
            raise RuntimeError("the audit-log row could not be written")
    # The old code kept a copy of a payroll row in ``payslips`` under the
    # row's own id, and the payslip doors fall back to that collection when
    # the month has no payroll row: without this the discarded figure would
    # come back as the employee's payslip. A payslip made from the legacy
    # salary records has its own id and is not touched.
    if snap.get("payroll_id"):
        db.get_collection("payslips").delete_many(
            {
                "employee_id": op.get("employee_id"),
                "month": month,
                "year": year,
                "payslip_id": snap["payroll_id"],
            }
        )
    ops.update_one(
        {"_id": op["_id"], "audit_id": op["audit_id"], "state": "PENDING"},
        {"$set": {"state": "DONE", "settled_at": datetime.utcnow()}},
    )
    return gone if removed_here else None


def _audit_written(audit_repo, log_id: str) -> bool:
    find = getattr(audit_repo, "find_by_id", None)
    return bool(callable(find) and find(log_id))


def _settle_pending_discards(db, scope: dict, audit_repo) -> List[dict]:
    """Finish every unfinished discard of this scope whose draft is already
    gone (an answer lost after the delete or at the audit write). Raises when
    one still cannot be finished, so a reply never claims what is not logged.
    A PENDING one whose draft is still there is left to the discard request."""
    done = []
    for op in list(db.get_collection(DISCARDS).find({**scope, "state": "PENDING"})):
        one = _settle_discard(db, op, audit_repo)
        if one:
            done.append(one)
    return done


def settle_month_discards(db, year: int, month: int) -> None:
    """For the period lock: finish the month's unfinished discards so the
    audit log is complete when the books close. Raises 503 while one cannot
    be finished: once the month is locked its removed draft has no Discard
    button left, so nothing would ever write its audit row."""
    scope = {"month": month, "year": year}
    try:
        if list(db.get_collection(DISCARDS).find({**scope, "state": "PENDING"})):
            audit_repo = get_audit_repository()
            if audit_repo is None:
                raise RuntimeError("the audit log is not available")
            _settle_pending_discards(db, scope, audit_repo)
    except Exception as exc:  # noqa: BLE001 - said in plain words below
        logger.error("payroll discard settle failed for %s/%s: %s", month, year, exc)
        raise HTTPException(
            status_code=503,
            detail=f"A payroll draft discarded for {month}/{year} could not be "
            "written to the audit log yet, so the month was not locked. Try "
            "again in a few minutes.",
        )


# ============================================================================
# PAYROLL EXPORTS (payslip print, Tally salary JV, PF ECR, statutory summary)
# ============================================================================


def _payroll_rows(
    db, month: int, year: int, store_id, entity_id, posted_only: bool = False
) -> list:
    """Payroll rows for a month + scope. ``posted_only`` keeps APPROVED and
    PAID rows only: what goes to Tally and to the PF file is what the P&L
    counts as a cost, never a DRAFT that can still be rerun."""
    query: dict = {"month": month, "year": year}
    if posted_only:
        query["status"] = {"$in": list(POSTED_PAYROLL_STATUSES)}
    if store_id:
        query["store_id"] = store_id
    if entity_id:
        query["entity_id"] = entity_id
    return [_strip_id(r) for r in db.get_collection("payroll").find(query)]


@router.get("/registers/summary")
async def payroll_statutory_summary(
    month: int,
    year: int,
    store_id: Optional[str] = Query(None),
    entity_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """PF/ESI/PT/TDS + gross/net totals for a month + scope (a filing aid).

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only. These are TOTALS, not rows,
    but a 1-5 person store's monthly net total is an individual's salary by
    inference (exactly so when a store has one employee), which is why the
    aggregate exports are closed alongside the per-employee ones.
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:  # an unreadable register is not an empty month
        raise HTTPException(status_code=503, detail="Database not available")
    # BUG-062 tail: scope statutory totals to the caller's store reach.
    store_id = resolve_store_scope(store_id, current_user)
    try:
        rows = _payroll_rows(db, month, year, store_id, entity_id)
        return {
            "summary": statutory_summary(rows),
            "month": month,
            "year": year,
            "count": len(rows),
        }
    except Exception as e:
        logger.error("Payroll operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payroll operation failed. Please try again."
        )


@router.get("/tally/salary-jv")
async def payroll_tally_jv(
    month: int,
    year: int,
    entity_id: Optional[str] = Query(None),
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(require_roles(*_RUN_ROLES)),
):
    """Balanced Tally salary Journal Voucher (XML) for a month + entity.

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only. The JV carries ledger
    TOTALS rather than employee rows, but "Salary Payable" for a 1-5 person
    store is an individual's net pay by inference -- see _assert_salary_admin.
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    # BUG-062 tail: scope the Tally salary-JV export to the caller's store reach.
    store_id = resolve_store_scope(store_id, current_user)
    try:
        rows = _payroll_rows(db, month, year, store_id, entity_id, posted_only=True)
        if not rows:
            raise HTTPException(
                status_code=404,
                detail="No approved payroll for this month and scope. "
                "Approve the payroll run first - a draft is not exported.",
            )
        entity = None
        if entity_id:
            entity = db.get_collection("entities").find_one({"entity_id": entity_id})
        xml = build_salary_jv_xml(entity, rows, month, year)
        filename = f"salary_jv_{year}_{month:02d}.xml"
        return Response(
            content=xml,
            media_type="application/xml",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Tally JV export failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Tally JV export failed. Please try again."
        )


@router.get("/registers/pf-ecr")
async def payroll_pf_ecr(
    month: int,
    year: int,
    entity_id: Optional[str] = Query(None),
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(require_roles(*_RUN_ROLES)),
):
    """EPFO PF ECR text file for a month + scope.

    OWNER RULING 2026-08-09: ADMIN/SUPERADMIN only. The ECR is the single most
    salary-bearing export in this module -- one line PER EMPLOYEE carrying UAN,
    name, gross wages, EPF/EPS wages and each contribution.
    """
    _assert_salary_admin(current_user)
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    # BUG-062 tail: scope the PF ECR export to the caller's store reach.
    store_id = resolve_store_scope(store_id, current_user)
    try:
        rows = _payroll_rows(db, month, year, store_id, entity_id, posted_only=True)
        emps = [r.get("employee_id") for r in rows]
        cfgs = (
            {
                c.get("employee_id"): c
                for c in db.get_collection("salary_config").find(
                    {"employee_id": {"$in": emps}}
                )
            }
            if emps
            else {}
        )
        text = build_pf_ecr(rows, cfgs)
        filename = f"pf_ecr_{year}_{month:02d}.txt"
        return PlainTextResponse(
            text,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("PF ECR export failed: %s", e)
        raise HTTPException(
            status_code=500, detail="PF ECR export failed. Please try again."
        )


@router.get("/payslip/{employee_id}/{month}/{year}/print", response_class=HTMLResponse)
async def payslip_print(
    employee_id: str,
    month: int,
    year: int,
    current_user: dict = Depends(get_current_user),
):
    """Branded, printable HTML payslip from the computed payroll row.

    Self-or-ADMIN: see _assert_self_or_salary_admin. The live caller is
    PayrollRunPage's Print button (screen gated to SUPERADMIN/ADMIN/ACCOUNTANT).
    Under the owner ruling the ACCOUNTANT on that screen can no longer print
    another employee's slip -- this is the sharpest access loss in the change
    and is called out in the PR body for an explicit owner exception.
    """
    _assert_self_or_salary_admin(employee_id, current_user)
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        row = db.get_collection("payroll").find_one(
            {"employee_id": employee_id, "month": month, "year": year}
        )
        if not row:
            raise HTTPException(
                status_code=404, detail="Payroll row not found for this month"
            )
        # Same rule as the payslip reads: a DRAFT prints only for the
        # administrator preparing it (and the print says Draft).
        if not (_is_posted(row) or _is_salary_admin(current_user)):
            raise HTTPException(
                status_code=404,
                detail="This month's payslip is not ready yet. "
                "It can be printed once payroll is approved.",
            )
        row = _strip_id(row)
        entity = None
        if row.get("entity_id"):
            entity = db.get_collection("entities").find_one(
                {"entity_id": row["entity_id"]}
            )
        employee = _get_employee_details(db, employee_id)
        return HTMLResponse(build_payslip_html(row, entity, employee))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Payslip print failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Payslip print failed. Please try again."
        )


# ============================================================================
# COMMISSION LEDGER  (HR-3 -- per-sale commission + staff leaderboard)
# ============================================================================
# Commission is derived from completed orders attributed to each staff member.
# We do NOT store a separate commission document -- we aggregate live from the
# ``orders`` collection on-demand.  The rate is read from salary_config
# (commission_rate_percent, default 0).  If the store has no per-staff rates
# configured the response returns zero commission but still shows the sales
# tally -- useful as a leaderboard even before commission rates are set up.
#
# Roles: any manager tier + accountant (same as salary-sheet). The tuple itself
# lives at the top of this module as _COMMISSION_MANAGER_ROLES, next to the
# stricter salary rule it must NOT be confused with; the local literal that used
# to sit here was left dead by an earlier edit and is removed.


@router.get("/commission/summary")
async def get_commission_summary(
    month: int = Query(..., ge=1, le=12, description="Calendar month (1-12)"),
    year: int = Query(..., ge=2020, le=2100, description="Calendar year"),
    store_id: Optional[str] = Query(None, description="Filter to a single store"),
    employee_id: Optional[str] = Query(
        None, description="Filter to a single employee (self-service)"
    ),
    current_user: dict = Depends(get_current_user),
):
    """Per-staff commission ledger for a month.

    Returns each staff member's: sales count, revenue, computed commission
    amount (revenue * commission_rate_percent / 100), and rank within the store.

    Any authenticated user may fetch their OWN commission (employee_id == their
    user_id).  Manager-tier roles see all staff in scope.
    """
    db = _get_db()
    caller_id = current_user.get("user_id") or current_user.get("id")

    # Non-managers only ever LOAD their own orders. Managers load the whole
    # store so the rank is against the full field -- but what they RECEIVE is
    # trimmed by self_only_rows below (owner ruling 2026-09-03: ADMIN/SUPERADMIN
    # see all, everyone else including managers sees their own row + rank).
    is_manager = _is_commission_manager(current_user)
    if not is_manager:
        # Non-manager: restrict to self only.
        employee_id = caller_id

    if db is None:
        return {"items": [], "month": month, "year": year, "total_commission": 0}

    try:
        # THE IST MONTH, as naive-UTC BOUNDS (BUG-104). The naive month-literal
        # window that used to sit here excluded every sale placed 00:00-05:30
        # IST on the 1st (it landed in the PREVIOUS month's ledger) and left a
        # one-second hole before midnight -- so this commission ledger
        # disagreed with the fixed leaderboards/payout roster every month.
        # Round 1 tabled this site for "a money-reviewed PR of its own"; this
        # is that PR.
        from_dt, to_dt = ist_month_window_utc(year, month)

        # Build order query.
        order_query: dict = {
            "status": {"$in": SALE_DONE_STATUSES},
            "created_at": {"$gte": from_dt, "$lt": to_dt},
        }
        active_store = store_in_view(store_id, current_user)
        if active_store:
            order_query["store_id"] = active_store
        if employee_id:
            # Mongo cannot express the credited-actor PRECEDENCE without
            # restating it, and a second copy of that rule is exactly the defect
            # this sweep removes. So the query is a deliberate SUPERSET (any
            # field naming the employee, indexable) and order_actor_id below is
            # the single authority on which of them actually wins.
            order_query["$or"] = [
                {"salesperson_id": employee_id},
                {"sales_person_id": employee_id},
                {"created_by": employee_id},
            ]

        orders = list(db.get_collection("orders").find(order_query).limit(50000))
        if employee_id:
            # Apply the canonical precedence the superset query could not.
            orders = [o for o in orders if order_actor_id(o) == employee_id]

        # Aggregate by staff.
        staff_map: dict = {}
        _actor_names = order_actor_name_map(db, orders)
        for o in orders:
            sid = order_actor_id(o)
            sname = _actor_names.get(sid) or sid
            store = o.get("store_id", "")
            if sid not in staff_map:
                staff_map[sid] = {
                    "employee_id": sid,
                    "name": sname,
                    "store_id": store,
                    "sales_count": 0,
                    "revenue": 0.0,
                    "orders": [],
                }
            amount = float(o.get("total_amount") or o.get("grand_total") or 0)
            staff_map[sid]["sales_count"] += 1
            staff_map[sid]["revenue"] += amount
            staff_map[sid]["orders"].append(
                {
                    "order_id": o.get("order_id") or o.get("_id", ""),
                    # The IST day, matching the window above -- a raw slice
                    # here re-badged the small-hours sale with yesterday.
                    "date": ist_date_str(o.get("created_at")),
                    "amount": amount,
                }
            )

        # Fetch commission rates from salary_config.
        emp_ids = list(staff_map.keys())
        rate_map: dict = {}
        if emp_ids:
            for cfg in db.get_collection("salary_config").find(
                {"employee_id": {"$in": emp_ids}},
                {"employee_id": 1, "commission_rate_percent": 1},
            ):
                rate_map[cfg["employee_id"]] = float(
                    cfg.get("commission_rate_percent") or 0
                )

        # Build result rows and rank by revenue.
        items = []
        for sid, stats in staff_map.items():
            rate = rate_map.get(sid, 0.0)
            commission = round(stats["revenue"] * rate / 100, 2)
            items.append(
                {
                    "employee_id": sid,
                    "name": stats["name"],
                    "store_id": stats["store_id"],
                    "sales_count": stats["sales_count"],
                    "revenue": round(stats["revenue"], 2),
                    "commission_rate_percent": rate,
                    "commission_amount": commission,
                    "rank": 0,
                    # Include last 10 orders for the detail drilldown.
                    "recent_orders": sorted(
                        stats["orders"], key=lambda x: x["date"], reverse=True
                    )[:10],
                }
            )

        items.sort(key=lambda x: x["revenue"], reverse=True)
        for i, item in enumerate(items):
            item["rank"] = i + 1

        items, visibility, total_participants = self_only_rows(
            items, current_user, key="employee_id"
        )
        # Totalled AFTER the trim: a store total beside one's own row is the
        # colleagues' commission by subtraction (see services/salary_visibility).
        total_commission = round(sum(x["commission_amount"] for x in items), 2)
        return {
            "month": month,
            "year": year,
            "store_id": active_store,
            "items": items,
            "total_commission": total_commission,
            "visibility": visibility,
            "total_participants": total_participants,
        }
    except HTTPException:
        raise  # the fail-closed 403 from self_only_rows must stay a 403
    except Exception as e:
        logger.error("Commission summary failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Commission summary failed. Please try again."
        )


@router.get("/commission/leaderboard")
async def get_commission_leaderboard(
    period: str = Query("month", description="today | week | month"),
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Staff sales leaderboard (revenue-ranked) for today/week/month.

    Reachable by the roles the payroll mount admits (_FINANCE_ROLES +
    SUPERADMIN). Owner ruling 2026-09-03: ADMIN/SUPERADMIN receive every row;
    everyone else (managers included) receives ONLY their own row, ranked
    against the full field (total_participants carries the field size).
    """
    db = _get_db()
    if db is None:
        return {"leaderboard": [], "period": period}

    try:
        now = now_ist()
        today = now.date()
        if period == "today":
            # IST-midnight today, as the equivalent naive-UTC instant for created_at
            from_dt = ist_day_start_utc(today)
        elif period == "week":
            # IST-midnight of the Monday of this IST week
            week_start = today - timedelta(days=now.weekday())
            from_dt = ist_day_start_utc(week_start)
        else:  # month
            # IST-midnight of the 1st of this IST month
            from_dt = ist_day_start_utc(today.replace(day=1))

        active_store = store_in_view(store_id, current_user)
        query: dict = {
            "status": {"$in": SALE_DONE_STATUSES},
            "created_at": {"$gte": from_dt},
        }
        if active_store:
            query["store_id"] = active_store

        orders = list(db.get_collection("orders").find(query).limit(50000))

        staff_map: dict = {}
        _actor_names = order_actor_name_map(db, orders)
        for o in orders:
            sid = order_actor_id(o)
            sname = _actor_names.get(sid) or sid
            if sid not in staff_map:
                staff_map[sid] = {"name": sname, "sales_count": 0, "revenue": 0.0}
            staff_map[sid]["sales_count"] += 1
            staff_map[sid]["revenue"] += float(
                o.get("total_amount") or o.get("grand_total") or 0
            )

        caller_id = current_user.get("user_id") or current_user.get("id")

        leaderboard = []
        for sid, stats in staff_map.items():
            leaderboard.append(
                {
                    "staff_id": sid,
                    "name": stats["name"],
                    "sales_count": stats["sales_count"],
                    "revenue": round(stats["revenue"], 2),
                    "rank": 0,
                    "badge": "",
                    "is_self": sid == caller_id,
                }
            )

        leaderboard.sort(key=lambda x: x["revenue"], reverse=True)
        badges = ["Champion", "Star Performer", "Rising Star"]
        for i, entry in enumerate(leaderboard):
            entry["rank"] = i + 1
            entry["badge"] = badges[i] if i < 3 else "Team Player"

        leaderboard, visibility, total_participants = self_only_rows(
            leaderboard, current_user
        )
        return {
            "leaderboard": leaderboard,
            "period": period,
            "visibility": visibility,
            "total_participants": total_participants,
        }
    except HTTPException:
        raise  # the fail-closed 403 from self_only_rows must stay a 403
    except Exception as e:
        logger.error("Commission leaderboard failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Commission leaderboard failed. Please try again."
        )


# ============================================================================
# ROOT ENDPOINT
# ============================================================================


@router.get("")
@router.get("/")
async def payroll_root():
    """Root endpoint for payroll module"""
    return {
        "module": "payroll",
        "status": "active",
        "endpoints": {
            "salary_sheet": "GET /payroll/salary-sheet",
            "employee_salary": "GET /payroll/salary/{employee_id}",
            "calculate_salary": "POST /payroll/salary/calculate",
            "salary_advances": "GET/POST /payroll/advances",
            "payslip": "GET /payroll/payslip/{employee_id}/{month}/{year}",
            "incentive_summary": "GET /payroll/incentive-summary/{employee_id}/{month}/{year}",
        },
    }
