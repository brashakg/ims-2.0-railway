"""
IMS 2.0 - Prescriptions Router
===============================
Prescription management endpoints
"""

from api.utils.event_time import utc_now_iso

from fastapi import APIRouter, HTTPException, Depends, Query, UploadFile, File
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional
from typing_extensions import Literal
from datetime import date, datetime, timedelta

from ..utils.ist import IST, now_ist_naive
import uuid

from .auth import get_current_user
from ..services.rx_print_values import (
    format_rx_value,
    is_absent_rx_value,
    rx_axis_or,
    rx_binocular_pd,
    RX_DATE_NOT_RECORDED,
    rx_date_ymd,
    rx_issue_date_value,
    rx_power_or,
    rx_text_or,
)
from ..services.rx_patient import (
    load_rx_patient,
    read_by_id_strict,
    read_rx_for_customer_strict,
    read_rx_for_patient_strict,
)
from ..dependencies import (
    get_prescription_repository,
    get_customer_repository,
    get_audit_repository,
    get_user_repository,
    can_access_store_scoped,
    filter_docs_by_store,
)

router = APIRouter()


# Roles permitted to READ clinical prescriptions. Rx carry medical data
# (SPH/CYL/AXIS, IPD, lens Rx) + patient PII, so the read surface is limited to
# clinical, POS-fulfilment, workshop, and management roles. This is ADDITIVE
# defense on top of the per-object store-scope guard (BUG-088): it blocks
# CASHIER (payment-only), ACCOUNTANT, CATALOG_MANAGER and INVENTORY_HQ -- roles
# with no clinical need -- from reading any prescription, even in their own
# store. SUPERADMIN/ADMIN pass via membership. POS order-building runs as
# SALES_STAFF/SALES_CASHIER (both allowed); workshop lens-grinding as
# WORKSHOP_STAFF; Rx capture as OPTOMETRIST.
_RX_READ_ROLES = {
    "SUPERADMIN",
    "ADMIN",
    "AREA_MANAGER",
    "STORE_MANAGER",
    "OPTOMETRIST",
    "SALES_CASHIER",
    "SALES_STAFF",
    "WORKSHOP_STAFF",
}


def require_rx_read(current_user: dict = Depends(get_current_user)) -> dict:
    """Gate clinical-Rx READS to roles with a clinical/fulfilment need.

    Returns the caller (so it is a drop-in replacement for the get_current_user
    dependency on read endpoints). Store-scope is still enforced separately.
    """
    roles = set(current_user.get("roles") or [])
    if roles & _RX_READ_ROLES:
        return current_user
    raise HTTPException(
        status_code=403,
        detail="This role is not permitted to read clinical prescriptions",
    )


# Roles permitted to WRITE/edit a prescription's clinical content (PUT edit,
# 4-version PATCH). Same set create_prescription uses. Narrower than
# _RX_READ_ROLES on purpose: POS/workshop roles may READ an Rx to fulfil it
# but must never ALTER medical data.
_RX_WRITE_ROLES = {"SUPERADMIN", "ADMIN", "STORE_MANAGER", "OPTOMETRIST"}


def _require_rx_write_roles(current_user: dict) -> None:
    """Inline role gate for Rx WRITE paths. Raises the canonical body-specific
    clinical 403 (asserted by tests + mirrored as ``self_enforced`` in
    rbac_policy) when the caller holds no clinical-write role."""
    roles = set(current_user.get("roles") or [])
    if roles & _RX_WRITE_ROLES:
        return
    raise HTTPException(
        status_code=403,
        detail="Only optometrists and managers can edit prescriptions. "
        "Your role does not have clinical access.",
    )


def _store_scope_or_404(doc: dict, current_user: dict) -> None:
    """Per-object store-scope guard for Rx WRITE paths (BUG-088 class): the
    caller must be scoped to the prescription's store. 404 -- not 403 -- so an
    out-of-scope caller can't even confirm the Rx exists (same hiding the
    sibling READ guards use). Unattributed (no store_id) docs are writable
    only by cross-store admins, exactly like the reads."""
    if not can_access_store_scoped((doc or {}).get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Prescription not found")


def _audit_rx(
    action: str,
    prescription_id: Optional[str],
    current_user: dict,
    *,
    customer_id: Optional[str] = None,
    rx_kind: Optional[str] = None,
    before_state: Optional[dict] = None,
    after_state: Optional[dict] = None,
    detail: Optional[dict] = None,
) -> None:
    """Best-effort domain audit for a prescription action -> append-only
    audit_logs (source="domain"). Clinical / Rx saves were invisible in the
    Activity Log; this records who saved which Rx for which customer. FAIL-SOFT:
    any audit failure is swallowed so it can never undo or 500 the Rx write.
    ``timestamp`` is stamped explicitly (the Activity Log sorts + range-filters
    on it; BaseRepository only sets created_at/updated_at)."""
    try:
        audit_repo = get_audit_repository()
        if audit_repo is None:
            return
        merged_detail = {"customer_id": customer_id, "rx_kind": rx_kind}
        if detail:
            merged_detail.update(detail)
        row = {
            "action": action,
            "entity_type": "PRESCRIPTION",
            "entity_id": prescription_id,
            "store_id": current_user.get("active_store_id"),
            "user_id": current_user.get("user_id"),
            "user_name": current_user.get("full_name") or current_user.get("username"),
            "timestamp": datetime.utcnow(),
            "severity": "INFO",
            "source": "domain",
            "detail": merged_detail,
        }
        if before_state is not None:
            row["before_state"] = before_state
        if after_state is not None:
            row["after_state"] = after_state
        audit_repo.create(row)
    except Exception:  # noqa: BLE001 - audit must never break the Rx write
        pass


# ============================================================================
# Prescription Value Validation Ranges — per IMS 2.0 business rules
# (see CLAUDE.md and docs/reference/IMS2_Complete_App_Summary.docx §6.3).
# ============================================================================
# The canonical Rx limits + value validators now live in the shared module
# api.services.rx_validation so the POS / order-create path (orders.py) reuses
# the EXACT same checks rather than re-deriving them. The names are re-exported
# here so existing importers (e.g. clinical.py: `from .prescriptions import
# _validate_rx_value`) and the EyeData / version validators below keep working
# byte-for-byte. _RX_LIMITS / _validate_rx_value / _validate_rx_number are the
# ONLY source of truth -- don't duplicate the ranges anywhere.
#   SPH -25..+25 (0.25) - CYL -6..+6 (0.25) - AXIS 1-180 whole - ADD +0.75..+4.00 (0.25)
#   PD binocular 40-80 mm / per-eye monocular 20-45 mm (measurement -> no 0.25 grid)
#   CL base_curve 8.0-9.5 mm - CL diameter 13.0-15.0 mm
from ..services.rx_validation import (  # noqa: E402
    _RX_LIMITS,
    _validate_measurement,
    _validate_rx_value,
    _validate_rx_number,
    _validate_axis,
    _validate_visual_acuity,
)

# ============================================================================
# Contact-lens (CL) prescription support (additive, May 2026)
# ============================================================================
# A contact-lens Rx is a DISTINCT thing from a spectacle Rx: it is fit by
# base-curve (BC) + diameter (DIA) rather than PD, and the powers are
# vertex-adjusted to sit on the cornea. We reuse the SAME prescriptions
# collection + validity/expiry/optometrist/store machinery, discriminated by
# a top-level `rx_kind` field. `rx_kind` defaults to "SPECTACLE" so every
# existing prescription + endpoint behaves identically.
#
# CL field names mirror the just-shipped CL inventory product master
# (products.py: cl_power/cl_cyl/cl_axis/cl_add/base_curve/diameter/modality)
# so the Rx and the product it binds to never disagree on naming.

# Allowed CL replacement modalities -- kept in sync with products.CL_MODALITIES.
CL_MODALITIES = ("DAILY", "FORTNIGHTLY", "MONTHLY", "QUARTERLY", "YEARLY", "COLOR")

# CL power ranges are CL-specific (a soft CL can carry a high minus power that a
# spectacle lens would not). Base-curve + diameter use the CANONICAL fit ranges
# from rx_validation._RX_LIMITS (single source of truth: BC 8.0-9.5, DIA
# 13.0-15.0) so the Rx door and the shared validator never disagree.
_CL_LIMITS = {
    "cl_power": (-30.0, 30.0),
    "cl_cyl": (-10.0, 10.0),
    "cl_add": (0.0, 4.0),
    "base_curve": _RX_LIMITS["base_curve"],
    "diameter": _RX_LIMITS["diameter"],
}


# ============================================================================
# SCHEMAS
# ============================================================================


class EyeData(BaseModel):
    sph: Optional[str] = None
    cyl: Optional[str] = None
    axis: Optional[int] = Field(None, ge=1, le=180)
    add: Optional[str] = None
    pd: Optional[str] = None
    prism: Optional[str] = None
    base: Optional[str] = None
    acuity: Optional[str] = None
    # PATIENT SAFETY / AUDIT: how THIS eye's axis came to be recorded.
    #   None (absent)   = recorded by the clinician on the prescription -- normal.
    #   COUNTER_ENTERED = supplied at the POS counter because the prescription
    #                     carried a cylinder but no axis. POS never invents an
    #                     axis; it asks, and stamps the answer here.
    # It lives on the EYE, not in `remarks`, deliberately: `remarks` is projected
    # to the OTP-gated CUSTOMER portal (portal._safe_prescription_view -> "notes")
    # and printed on the patient-facing Rx card, while NO internal staff screen
    # renders it -- so provenance there would tell the PATIENT their axis was
    # supplied at the counter and stay invisible to the optician handling the
    # remake dispute it exists for. Exactly inverted. Per-eye also beats a single
    # free-text note when only one eye was counter-entered.
    # Persisted automatically by `right_eye.model_dump()` in create_prescription
    # -- no router change needed. WHO/WHEN are already on the doc (`created_by`,
    # `prescription_date`), so they are not duplicated onto the eye.
    # Add new members to the Literal (do not loosen to a bare str) so a typo can
    # never masquerade as a valid provenance value.
    axis_source: Optional[Literal["COUNTER_ENTERED"]] = None

    @field_validator("sph")
    @classmethod
    def validate_sph(cls, v: Optional[str]) -> Optional[str]:
        return _validate_rx_value(v, "sph")

    @field_validator("cyl")
    @classmethod
    def validate_cyl(cls, v: Optional[str]) -> Optional[str]:
        return _validate_rx_value(v, "cyl")

    @field_validator("add")
    @classmethod
    def validate_add(cls, v: Optional[str]) -> Optional[str]:
        return _validate_rx_value(v, "add")

    @field_validator("pd")
    @classmethod
    def validate_pd(cls, v: Optional[str]) -> Optional[str]:
        # Per-eye PD is MONOCULAR (~half the binocular PD, ~20-45 mm); validate
        # against the monocular range so a valid 32 mm isn't rejected by the
        # 40-80 binocular limit. See rx_validation._RX_LIMITS.
        return _validate_rx_value(v, "pd_mono")

    @field_validator("acuity")
    @classmethod
    def validate_acuity(cls, v: Optional[str]) -> Optional[str]:
        # Visual acuity is a CLOSED clinical set, not free text: "banana" and
        # "20/9999" used to save with a 200 and print on the patient's card.
        return _validate_visual_acuity(v, "acuity")

    @field_validator("prism")
    @classmethod
    def validate_prism(cls, v: Optional[str]) -> Optional[str]:
        # BUG-117c: prism is a magnitude in prism dioptres (0-10). Blank/None ok.
        if v is None or str(v).strip() == "":
            return v
        try:
            mag = float(str(v).strip())
        except (ValueError, TypeError):
            raise ValueError("prism must be a number in prism dioptres (0-10)")
        if not (0.0 <= mag <= 10.0):
            raise ValueError("prism must be between 0 and 10 prism dioptres")
        return v

    @field_validator("base")
    @classmethod
    def validate_base(cls, v: Optional[str]) -> Optional[str]:
        # BUG-117c: prism base direction must be one of UP / DOWN / IN / OUT.
        if v is None or str(v).strip() == "":
            return v
        if str(v).strip().upper() not in ("UP", "DOWN", "IN", "OUT"):
            raise ValueError("base must be one of UP, DOWN, IN, OUT")
        return v

    @model_validator(mode="after")
    def _cyl_requires_axis(self) -> "EyeData":
        # BUG-117d: a non-zero cylinder is clinically un-grindable without an axis.
        # When cyl is present and not plano (0), axis (1-180) is mandatory.
        cyl = self.cyl
        if cyl is not None and str(cyl).strip() != "":
            try:
                cyl_num = float(str(cyl).strip())
            except (ValueError, TypeError):
                cyl_num = None
            if cyl_num is not None and abs(cyl_num) > 1e-9 and self.axis is None:
                raise ValueError(
                    f"cylinder {_fmt_power(cyl)} recorded but no axis - an axis "
                    f"(1-180 whole degrees) is required when cylinder is non-zero"
                )
        return self


class CLEyeData(BaseModel):
    """Per-eye contact-lens parameters. Fit by base-curve + diameter (not PD);
    cl_cyl/cl_axis present only for toric lenses, cl_add only for multifocal.
    Powers are stored as floats (the CL inventory master uses floats too)."""

    cl_power: Optional[float] = None
    cl_cyl: Optional[float] = None  # toric
    cl_axis: Optional[int] = Field(None, ge=0, le=180)  # toric (CL axis is 0-180)
    cl_add: Optional[float] = None  # multifocal
    base_curve: Optional[float] = None  # BC, mm
    diameter: Optional[float] = None  # DIA, mm
    acuity: Optional[str] = None  # visual acuity, e.g. "6/6"

    @field_validator("acuity")
    @classmethod
    def validate_acuity(cls, v: Optional[str]) -> Optional[str]:
        return _validate_visual_acuity(v, "acuity")


class PrescriptionCreate(BaseModel):
    patient_id: str
    customer_id: str
    # rx_kind discriminates a spectacle Rx from a contact-lens Rx. Defaults to
    # SPECTACLE so every pre-existing prescription stays a spectacle Rx and all
    # existing create calls (which omit rx_kind) behave exactly as before.
    rx_kind: Literal["SPECTACLE", "CONTACT_LENS"] = "SPECTACLE"
    source: str = "TESTED_AT_STORE"  # TESTED_AT_STORE, FROM_DOCTOR
    optometrist_id: Optional[str] = None
    # Human-readable name of the optometrist who recorded this Rx. The owner saw
    # a raw optometrist_id on Rx cards, so the create-door now captures the
    # logged-in user's NAME alongside the id and persists it. Optional: when the
    # caller omits it, the endpoint derives it from the JWT (full_name/username),
    # and read-back resolves it from the users collection for older docs.
    optometrist_name: Optional[str] = None
    # Outside Rx (FROM_DOCTOR): the EXTERNAL doctor's real name. Without it the
    # card attributed the Rx to whichever staff member keyed it in — the actual
    # prescriber was unrecordable (crm.py's doctor_name read field had no
    # writer). Ignored for TESTED_AT_STORE.
    doctor_name: Optional[str] = Field(default=None, max_length=120)
    validity_months: Optional[int] = Field(default=None, ge=6, le=24)
    # Optional back-date: when supplied the prescription is stamped with this
    # date instead of utcnow(), and expiry_date is derived from it. Must not be
    # in the future. Omitting it (or passing null) keeps the original behaviour
    # (utcnow()). Accepts a full ISO-8601 datetime or a plain YYYY-MM-DD date.
    prescription_date: Optional[datetime] = None

    @model_validator(mode="after")
    def _set_validity_months_default(self) -> "PrescriptionCreate":
        """Apply kind-aware validity_months defaults: CONTACT_LENS -> 12 months,
        SPECTACLE -> 24 months. Only when validity_months is omitted/None; an
        explicit value (even if it matches the default) always wins."""
        if self.validity_months is None:
            self.validity_months = 12 if self.rx_kind == "CONTACT_LENS" else 24
        return self
    # Spectacle eyes default to empty EyeData so a CONTACT_LENS payload need not
    # send them; a SPECTACLE payload still validates powers as before.
    right_eye: EyeData = Field(default_factory=EyeData)
    left_eye: EyeData = Field(default_factory=EyeData)
    # ---- Contact-lens (CL) block. All optional + only used when CONTACT_LENS. ----
    cl_right: Optional[CLEyeData] = None
    cl_left: Optional[CLEyeData] = None
    cl_brand: Optional[str] = None
    cl_series: Optional[str] = None
    modality: Optional[str] = None
    color: Optional[str] = None  # for cosmetic / coloured lenses
    cl_product_id: Optional[str] = None  # bind to a CONTACT_LENS product
    lens_recommendation: Optional[str] = None
    coating_recommendation: Optional[str] = None
    # IPD (single binocular inter-pupillary distance) + next-checkup date.
    # Additive PARITY fields so a spectacle Rx created at POS carries the SAME
    # data the clinical Final-Rx captures. Optional -> existing create calls
    # (which omit them) behave exactly as before.
    ipd: Optional[str] = None
    next_checkup: Optional[str] = None
    remarks: Optional[str] = None

    @field_validator("ipd")
    @classmethod
    def validate_ipd(cls, v: Optional[str]) -> Optional[str]:
        # BINOCULAR PD (40-80mm) -- the number that centres BOTH lenses. Its
        # per-eye monocular twin was already gated; this one was not, on either
        # this door or the clinical exam's. zero_is_blank=False: a 0mm IPD is
        # anatomically impossible and this field carries no legacy "0" corpus.
        return _validate_measurement(v, "pd", zero_is_blank=False)

    @model_validator(mode="after")
    def _validate_contact_lens_block(self) -> "PrescriptionCreate":
        """BUG-117e: when rx_kind==CONTACT_LENS, require at least one of cl_right/
        cl_left, each present eye carrying cl_power + base_curve + diameter, and a
        valid modality. Spectacle Rx (default) are unaffected."""
        if self.rx_kind != "CONTACT_LENS":
            return self
        
        # At least one eye must be present.
        if self.cl_right is None and self.cl_left is None:
            raise ValueError(
                "When rx_kind=CONTACT_LENS, at least one of cl_right or cl_left "
                "must be present."
            )
        
        # Validate each present eye has required fields.
        def _check_eye_required_fields(eye: Optional[CLEyeData], label: str):
            if eye is None:
                return
            if eye.cl_power is None:
                raise ValueError(
                    f"{label}: cl_power is required for a contact-lens Rx."
                )
            if eye.base_curve is None:
                raise ValueError(
                    f"{label}: base_curve is required for a contact-lens Rx."
                )
            if eye.diameter is None:
                raise ValueError(
                    f"{label}: diameter is required for a contact-lens Rx."
                )
        
        _check_eye_required_fields(self.cl_right, "Right eye")
        _check_eye_required_fields(self.cl_left, "Left eye")
        
        # modality is strongly recommended (though optional at the model level,
        # it should be present for a complete CL Rx). The endpoint-level check
        # still allows omission for backwards-compat, but at least validate it
        # if supplied.
        if self.modality is not None and self.modality not in CL_MODALITIES:
            raise ValueError(
                f"Invalid modality. Allowed: {', '.join(CL_MODALITIES)}."
            )
        
        return self


class EyeDataEdit(BaseModel):
    """Same shape as EyeData but WITHOUT the field-level validators.

    On an edit we want a clean 400 (a deliberate business-rule rejection) for an
    out-of-range power, not Pydantic's 422 body-parse error. So the eye is
    accepted as-is here, then the handler runs the SAME `_validate_rx_value`
    ranges explicitly and raises HTTPException(400). axis stays Field-bounded
    (1-180) because that's a structural constraint, identical to EyeData.

    `axis_source` is deliberately ABSENT here, and must stay absent: this is the
    CLINIC edit door, and the only defined marker (COUNTER_ENTERED) means "typed
    at the POS counter", which a clinic edit can never truthfully claim. The
    clinician does not have to clear it by hand either -- `_merge_eye_subdoc`
    drops a stale marker automatically whenever the edit actually moves the
    axis. Adding the field here would give the clinic door a way to stamp a
    counter marker on a measured axis, which is the exact misattribution the
    marker exists to prevent.
    """

    sph: Optional[str] = None
    cyl: Optional[str] = None
    axis: Optional[int] = Field(None, ge=1, le=180)
    add: Optional[str] = None
    pd: Optional[str] = None
    prism: Optional[str] = None
    base: Optional[str] = None
    acuity: Optional[str] = None


class PrescriptionUpdate(BaseModel):
    """Editable fields of an existing prescription (clinic Edit flow).

    Every field is optional: the handler patches ONLY the keys the caller sends
    (exclude_unset), so a partial edit never blanks out fields it didn't touch.
    The eye blocks are range-checked by the SAME canonical validators
    (rx_validation: SPH -25..+25, CYL -6..+6, AXIS 1-180 whole, ADD +0.75..+4.00,
    0.25 steps) that guard create -- an out-of-range Rx can't be saved here
    (rejected 400). Never restate the numbers; they live in _RX_LIMITS only.

    Identity / provenance fields (patient_id, customer_id, store_id, source,
    rx_kind, prescription_number, created_by) are intentionally NOT editable:
    editing a prescription must never silently re-assign it to another patient
    or rewrite who/where it came from. Create a new Rx for that instead.
    """

    right_eye: Optional[EyeDataEdit] = None
    left_eye: Optional[EyeDataEdit] = None
    cl_right: Optional[CLEyeData] = None
    cl_left: Optional[CLEyeData] = None
    cl_brand: Optional[str] = None
    cl_series: Optional[str] = None
    modality: Optional[str] = None
    color: Optional[str] = None
    lens_recommendation: Optional[str] = None
    coating_recommendation: Optional[str] = None
    ipd: Optional[str] = None
    next_checkup: Optional[str] = None
    remarks: Optional[str] = None
    optometrist_id: Optional[str] = None
    doctor_name: Optional[str] = Field(default=None, max_length=120)
    # Re-dating an edit: when validity_months changes we recompute expiry_date.
    validity_months: Optional[int] = Field(default=None, ge=6, le=24)


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def generate_rx_number() -> str:
    """Generate unique prescription number"""
    return f"RX-{datetime.now().strftime('%y%m%d')}-{str(uuid.uuid4())[:6].upper()}"


# ---------------------------------------------------------------------------
# PATIENT SAFETY: the toric-axis gate (shared by every Rx write path)
# ---------------------------------------------------------------------------
# A cylinder (CYL) is astigmatism correction; it is ground at a specific AXIS.
# A non-zero CYL with no axis is UN-GRINDABLE -- the lab guesses an axis, the
# patient gets headaches/blur, and the job comes back as a remake. And the axis
# is a WHOLE degree: the workshop spec has no fractional degrees, so 90.5 must
# be REJECTED (an optometrist who typed it made an error worth surfacing) and
# never silently rounded to 91 while 90.5 is what gets stored.
#
# The range/whole-number rule itself lives in the ONE canonical validator
# (api.services.rx_validation._validate_axis: whole degree 1-180, mandatory when
# cyl != 0). These helpers only wrap it in a plain-English HTTP error that names
# the eye and the cylinder, so a clinician sees what to fix. Do NOT re-derive
# the range here.


def _fmt_power(value) -> str:
    """Render a dioptric power for an error message: -1.25 / +2.00 / raw text.

    Delegates to the ONE renderer. The local copy this replaces produced
    "-0.00" for a zero (`sign = "+" if num > 0 else "-"` -- a zero is neither),
    which is not a power anyone can read. Unreachable today because the only
    caller is behind `_cyl_is_toric`, but a second copy of a sign rule is
    exactly how the first one drifted."""
    rendered = format_rx_value(value)
    return rendered if rendered != "" else str(value)


def _cyl_is_toric(cyl) -> bool:
    """True when the cylinder is a real (non-zero, numeric) astigmatic power."""
    if cyl is None or str(cyl).strip() in ("", "0"):
        return False
    try:
        return abs(float(str(cyl).strip())) > 1e-9
    except (TypeError, ValueError):
        return False


def _is_blank(value) -> bool:
    """True for a not-entered value (None or an empty/whitespace string)."""
    return value is None or str(value).strip() == ""


def _eye_value(eye: dict, *keys):
    """First non-blank value among `keys` on a stored eye.

    A stored eye can carry the canonical sph/cyl/add AND the transitional
    sphere/cylinder/addition aliases the 4-version finalize mirror writes, and
    either side may be present-but-null. `eye.get("cylinder", eye.get("cyl"))`
    returns None whenever the alias key exists with a null value, silently
    skipping the real power -- this picks the first key that actually has one.
    """
    if not isinstance(eye, dict):
        return None
    for key in keys:
        value = eye.get(key)
        if not _is_blank(value):
            return value
    return None


def _validate_eye_axis(eye_label: str, cyl, axis, status_code: int = 422) -> None:
    """Enforce the AXIS rules for ONE eye. Raises HTTPException on a violation.

    * a non-zero CYL with a missing axis is rejected, naming the eye and the
      cylinder ("Right eye has cylinder -1.25 but no axis - ...");
    * anything else (out of range, fractional, non-numeric) is delegated to the
      canonical `rx_validation._validate_axis` so validation and storage agree.

    A zero / absent cylinder is unaffected: an eye with no astigmatism needs no
    axis and passes straight through.
    """
    if _cyl_is_toric(cyl) and _is_blank(axis):
        raise HTTPException(
            status_code=status_code,
            detail=(
                f"{eye_label} has cylinder {_fmt_power(cyl)} but no axis - "
                f"an axis (1-180 whole degrees) is required"
            ),
        )
    try:
        _validate_axis(axis, cyl=cyl)
    except ValueError as exc:
        raise HTTPException(status_code=status_code, detail=f"{eye_label} {exc}")


# ---------------------------------------------------------------------------
# Partial eye edits: deep-merge instead of replacing the sub-document
# ---------------------------------------------------------------------------
# The prescription eyes are the four sub-documents below. The repository writes
# with `$set`, which REPLACES a whole sub-document -- so a PUT carrying only one
# field of an eye would blank that eye's remaining powers. Merge here (at the
# router), never by changing the shared repository's $set semantics: every other
# module depends on that behaviour.
_EYE_SUBDOCS = ("right_eye", "left_eye", "cl_right", "cl_left")

# Transitional alias pairs: the 4-version finalize mirror (_canonical_eye) writes
# BOTH the canonical sph/cyl/add and the sphere/cylinder/addition aliases that
# the progression chart reads. A merge must not leave the two disagreeing, so an
# alias ALREADY PRESENT on the stored eye is re-pointed at the new value when the
# patch touches its canonical twin. Aliases are never invented.
_EYE_KEY_ALIASES = {"sph": "sphere", "cyl": "cylinder", "add": "addition"}

# ---------------------------------------------------------------------------
# A CORRECTED axis must not keep the old axis's provenance
# ---------------------------------------------------------------------------
# `axis_source` records how THIS eye's axis came to be recorded -- absent means
# "recorded by the clinician on the prescription" (the normal case) and
# COUNTER_ENTERED means "typed at the POS counter because the prescription
# carried a cylinder but no axis". It describes the AXIS, not the eye, so the
# moment the axis VALUE changes the old marker is a false statement: after an
# optometrist re-measures and corrects a counter-entered axis, the record would
# otherwise go on attributing the clinician's measurement to a counter guess --
# in a remake dispute, the one place the marker is ever read.
#
# We CLEAR it rather than re-stamp a CLINICIAN_CORRECTED marker, deliberately:
# absence ALREADY means "clinician-recorded", so a second value for the same
# meaning would give every reader two vocabularies for one fact and let a reader
# that knows only one of them draw the wrong conclusion. Who and when are
# already captured by `updated_by` / `updated_at` on the same write, and this
# door is role-gated to clinical roles, so nothing is lost by clearing.
#
# Only an actual CHANGE clears it. Re-sending the same axis unchanged (a
# full-eye PUT that touches something else) is not a correction, and the marker
# is still true of the value that is stored.
_EYE_PROVENANCE_KEYS = ("axis_source",)


def _axis_value_changed(stored_axis, patch_axis) -> bool:
    """True when a patch actually MOVES the axis (not merely re-sends it).

    Compared numerically so a legacy stored "85" and a patched 85 read as the
    same meridian; falls back to a trimmed string compare for anything
    non-numeric. Blank-vs-value counts as a change in either direction.
    """
    stored_blank, patch_blank = _is_blank(stored_axis), _is_blank(patch_axis)
    if stored_blank and patch_blank:
        return False
    if stored_blank or patch_blank:
        return True
    try:
        return float(str(stored_axis).strip()) != float(str(patch_axis).strip())
    except (TypeError, ValueError):
        return str(stored_axis).strip() != str(patch_axis).strip()


def _merge_eye_subdoc(stored, patch):
    """Deep-merge ONE eye sub-document: stored values survive unless the caller
    actually supplied that field.

    `patch` holds only the keys the caller set (Pydantic exclude_unset), so an
    explicit null still CLEARS a field while an omitted field keeps its stored
    value. A non-dict patch (or a non-dict stored eye) is returned as-is.

    The alias sync runs in BOTH directions because the two Rx doors are keyed
    differently: the spectacle doors patch sph/cyl/add while the 4-version door
    patches sphere/cylinder/addition, and a stored eye can carry either shape
    (or both). Whichever twin the caller supplied, the other is re-pointed at
    the new value -- otherwise `_canonical_eye`, which reads `sph` BEFORE
    `sphere`, would mirror the PRE-EDIT power into the dispensing record on
    finalize. An alias is only ever updated, never invented.

    Axis PROVENANCE (`axis_source`) is dropped when the patch actually changes
    the axis, so a corrected axis can never keep the previous axis's marker --
    see `_axis_value_changed`. A patch that supplies its own provenance keeps
    it; the caller said something explicit and we do not overrule it.
    """
    if not isinstance(patch, dict):
        return patch
    base = dict(stored) if isinstance(stored, dict) else {}
    merged = {**base, **patch}
    for canonical, alias in _EYE_KEY_ALIASES.items():
        if canonical in patch and alias in base:
            merged[alias] = patch[canonical]
        elif alias in patch and canonical in base:
            merged[canonical] = patch[alias]
    if "axis" in patch and _axis_value_changed(base.get("axis"), patch.get("axis")):
        for provenance_key in _EYE_PROVENANCE_KEYS:
            if provenance_key not in patch:
                merged.pop(provenance_key, None)
    return merged


# ---------------------------------------------------------------------------
# Partial VERSION patches: deep-merge the SLOT, not replace it
# ---------------------------------------------------------------------------
# `prescription_versions.merge_version` assigns `versions[name] = payload`, i.e.
# it REPLACES the whole version sub-document -- the same bug class as the eye
# replace above, one level deeper. A PATCH carrying only right_eye.sphere used
# to drop that slot's left_eye / pd / source AND blank the rest of right_eye.
# That matters clinically because `versions.final` is MIRRORED into the
# top-level right_eye/left_eye that POS and the workshop read (finalize), so a
# blanked version power can propagate into the dispensing record.
#
# Merge here at the router, exactly like the PUT door: the merged slot is what
# gets validated and what gets written, in that order.
_VERSION_EYE_KEYS = (("right_eye", "Right eye"), ("left_eye", "Left eye"))

# Provenance is re-stamped on every write (who captured THIS edit), so it is
# never carried over from the stored slot by the merge.
_VERSION_PROVENANCE_KEYS = ("captured_at", "captured_by")


def _merge_version_slot(stored, patch):
    """Deep-merge ONE version slot (before_testing/after_testing/manual/final).

    Slot-level keys (pd, source, override_reason, signed_off_by) merge the same
    way the eyes do: `patch` holds only what the caller set (exclude_unset), so
    an omitted key keeps its stored value while an explicit null still CLEARS
    it. Each eye sub-document is deep-merged with `_merge_eye_subdoc` so a
    single-power edit cannot blank the rest of that eye; an eye sent as an
    explicit null still clears the whole eye.

    `captured_at` / `captured_by` are dropped from the merged slot so
    `merge_version` re-stamps them with the clinician making THIS edit -- a
    partial edit must not stay attributed to whoever first filled the slot.
    """
    if not isinstance(patch, dict):
        return patch
    base = dict(stored) if isinstance(stored, dict) else {}
    merged = {**base, **patch}
    for eye_key, _label in _VERSION_EYE_KEYS:
        if isinstance(patch.get(eye_key), dict):
            merged[eye_key] = _merge_eye_subdoc(base.get(eye_key), patch[eye_key])
    for provenance_key in _VERSION_PROVENANCE_KEYS:
        merged.pop(provenance_key, None)
    return merged


def _validate_version_eye(eye_label: str, eye) -> None:
    """Validate ONE eye of a version slot. Raises HTTPException(422).

    Always call this on the MERGED eye, never on the raw patch -- what is about
    to be STORED is what has to be clinically valid. Validating the patch alone
    is how `{"axis": null}` sailed through on an eye whose stored cylinder is
    -1.25, leaving an un-grindable toric Rx one finalize away from the workshop.

    `_eye_value` resolves either field-name shape: a version eye is keyed
    sphere/cylinder/addition, but a slot backfilled from a legacy doc (or
    written by the finalize mirror) carries the canonical sph/cyl/add twin.

    Per-eye PD is deliberately NOT range-checked here: VersionEyeData has no
    `pd` field, so a merged per-eye pd can only have come from storage, and a
    stale one must not lock the clinician out of correcting the powers.
    """
    if not isinstance(eye, dict):
        return
    cyl = _eye_value(eye, "cylinder", "cyl")
    try:
        _validate_rx_number(_eye_value(eye, "sphere", "sph"), "sph")
        _validate_rx_number(cyl, "cyl")
        _validate_rx_number(_eye_value(eye, "addition", "add"), "add")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{eye_label}: {exc}")
    # PATIENT SAFETY: toric (non-zero CYL) needs a whole-degree axis 1-180.
    _validate_eye_axis(eye_label, cyl, eye.get("axis"), status_code=422)


def _validate_cl_eye(eye_label: str, eye):
    """Validate one eye of a contact-lens Rx. Raises HTTPException(422) on a
    bad value. CL axis is 0-180 (toric); modality is checked separately at the
    top level. All fields optional -- only present values are range-checked.

    `eye` may be a CLEyeData model (create door) OR a plain dict (the MERGED
    sub-document the edit door is about to $set). Both shapes go through the
    SAME rules: validating the model while writing the merged dict is how a
    toric CL slipped through with no axis.

    PATIENT SAFETY -- the contact-lens twin of the spectacle toric gate: a soft
    toric CL is ORDERED by power/cyl/axis. With a cylinder and no axis the lens
    cannot be ordered, so the counter guesses (usually 180) and the patient
    wears a rotationally-wrong toric: blur, ghosting, a refit, a returned box.
    NOTE the CL axis domain is 0-180 (CLEyeData.cl_axis), NOT the spectacle
    1-180 -- do not merge the two rules.
    """
    if eye is None:
        return

    def _field(name):
        if isinstance(eye, dict):
            return eye.get(name)
        return getattr(eye, name, None)

    cl_cyl = _field("cl_cyl")
    cl_axis = _field("cl_axis")

    if _cyl_is_toric(cl_cyl) and _is_blank(cl_axis):
        raise HTTPException(
            status_code=422,
            detail=(
                f"{eye_label} has contact-lens cylinder {_fmt_power(cl_cyl)} but "
                f"no axis - a CL axis (0-180) is required"
            ),
        )
    if not _is_blank(cl_axis):
        # A merged dict can carry a string / fractional axis that never went
        # through CLEyeData's Optional[int] coercion, so re-check it here.
        try:
            axis_num = float(cl_axis)
        except (TypeError, ValueError):
            axis_num = None
        bad_axis = axis_num is None or not (0 <= axis_num <= 180)
        if bad_axis or axis_num != int(axis_num):
            raise HTTPException(
                status_code=422,
                detail=f"{eye_label} CL AXIS must be a whole number between 0 and 180",
            )
    for field_name, lo, hi in (
        ("cl_power", *_CL_LIMITS["cl_power"]),
        ("cl_cyl", *_CL_LIMITS["cl_cyl"]),
        ("cl_add", *_CL_LIMITS["cl_add"]),
        ("base_curve", *_CL_LIMITS["base_curve"]),
        ("diameter", *_CL_LIMITS["diameter"]),
    ):
        val = _field(field_name)
        if _is_blank(val):
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=422,
                detail=f"{eye_label} {field_name} must be a valid number, got '{val}'",
            )
        if num < lo or num > hi:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{eye_label} {field_name} value {val} is outside the valid "
                    f"range ({lo} to {hi}). Please double-check the prescription."
                ),
            )


# ============================================================================
# ENDPOINTS
# ============================================================================


# NOTE: Specific routes MUST come before /{prescription_id}
@router.get("/patient/{patient_id}")
async def get_patient_prescriptions(
    patient_id: str, current_user: dict = Depends(require_rx_read)
):
    """Get all prescriptions for a patient"""
    repo = get_prescription_repository()

    if repo is not None:
        # BUG-088: only return Rx for stores the caller may access (admins see all).
        prescriptions = filter_docs_by_store(
            repo.find_by_patient(patient_id), current_user
        )
        return {"prescriptions": prescriptions, "total": len(prescriptions)}

    return {"prescriptions": [], "total": 0}


@router.get("/patient/{patient_id}/latest")
async def get_latest_prescription(
    patient_id: str, current_user: dict = Depends(require_rx_read)
):
    """Get latest prescription for a patient"""
    repo = get_prescription_repository()

    if repo is not None:
        # BUG-088: scope to the caller's stores, then take the latest in-scope Rx
        # (don't trust a limit=1 fetch that could return an out-of-scope newest).
        prescriptions = filter_docs_by_store(
            repo.find_by_patient(patient_id), current_user
        )
        if prescriptions:
            return {"prescription": prescriptions[0]}
        return {"prescription": None}

    return {"prescription": None}


@router.get("/patient/{patient_id}/valid")
async def get_valid_prescriptions(
    patient_id: str, current_user: dict = Depends(require_rx_read)
):
    """Get valid (non-expired) prescriptions for a patient"""
    repo = get_prescription_repository()

    if repo is not None:
        # BUG-088: only return Rx for stores the caller may access (admins see all).
        prescriptions = filter_docs_by_store(repo.find_valid(patient_id), current_user)
        return {"prescriptions": prescriptions, "total": len(prescriptions)}

    return {"prescriptions": [], "total": 0}


@router.get("/expiring")
async def get_expiring_prescriptions(
    days: int = Query(30, ge=7, le=90), current_user: dict = Depends(require_rx_read)
):
    """Get prescriptions expiring within specified days"""
    repo = get_prescription_repository()

    if repo is not None:
        # BUG-088: a store-level caller only sees their own stores' expiring Rx.
        prescriptions = filter_docs_by_store(
            repo.find_expiring_soon(days), current_user
        )
        return {"prescriptions": prescriptions, "total": len(prescriptions)}

    return {"prescriptions": [], "total": 0}


@router.get("")
@router.get("/")
async def list_prescriptions(
    patient_id: Optional[str] = Query(None),
    customer_id: Optional[str] = Query(None),
    optometrist_id: Optional[str] = Query(None),
    store_id: Optional[str] = Query(None),
    rx_kind: Optional[Literal["SPECTACLE", "CONTACT_LENS"]] = Query(None),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    current_user: dict = Depends(require_rx_read),
):
    """List prescriptions with filters -- the real Rx library across dates.

    This is the store-scoped, role-gated (AUTHENTICATED) list the Prescriptions
    page reads to show the whole Rx library, not just today's eye-tests. When no
    patient/customer/optometrist filter is given it scopes to the caller's active
    store (or an explicit ``store_id``) and honours an inclusive ``from_date`` /
    ``to_date`` window on prescription_date. ``rx_kind=CONTACT_LENS`` (or
    SPECTACLE) narrows by kind; a doc with no stored rx_kind is treated as
    SPECTACLE (back-compat). ``skip`` / ``limit`` paginate. ``total`` reflects
    the page (the repo applies the window before slicing)."""
    repo = get_prescription_repository()
    active_store = store_id or current_user.get("active_store_id")

    # 30-DAY BROWSE HORIZON (owner ruling 2026-09-01). Everyone except ADMIN /
    # SUPERADMIN browses only the last 30 days. Naming ONE patient or customer
    # is a lookup, not browsing, so the whole Rx history of the person being
    # served stays available - that is the point of the exemption.
    #
    # It bounds `created_at`, NOT the caller's `from_date`. An earlier version
    # raised from_date and would have emptied this screen in production:
    # from_date filters `prescription_date`, which the create door writes as an
    # ISO STRING and which is MISSING on 5 of the 8 stored prescriptions, so a
    # security clamp there matches nothing on most rows and hides the rest.
    # `created_at` is a real BSON Date on 100% of rows.
    from ..services.data_horizon import horizon_start

    _horizon = horizon_start(
        current_user, customer_scoped=bool(patient_id or customer_id)
    )

    # F-1430-E: a named patient / customer lookup is what the history screens
    # read. A missing store or a failed read is 503 "could not load", never a
    # 200 empty list that reads as "no prescriptions on file".
    _down = "Prescriptions could not be loaded; try again"
    if repo is None and (patient_id or customer_id):
        raise HTTPException(status_code=503, detail=_down)

    if repo is not None:
        if patient_id:
            prescriptions = read_rx_for_patient_strict(repo, patient_id, _down)
        elif customer_id:
            prescriptions = read_rx_for_customer_strict(repo, customer_id, _down)
        elif optometrist_id:
            # Browsing by clinician is still browsing, not a named-customer
            # lookup, so it is clamped like any other list.
            prescriptions = repo.find_by_optometrist(optometrist_id, from_date, to_date)
            if _horizon is not None:
                prescriptions = [
                    p
                    for p in prescriptions
                    if isinstance(p.get("created_at"), datetime)
                    and p["created_at"] >= _horizon
                ]
        elif active_store:
            prescriptions = repo.find_by_store(
                active_store, from_date, to_date, created_after=_horizon
            )
        else:
            # ONE implementation of the clamp - apply_horizon, not a hand-rolled
            # copy. (A previous version inlined it here, which made the module
            # that preaches "one implementation" the third copy of the rule.)
            from ..services.data_horizon import apply_horizon

            _flt: dict = {}
            apply_horizon(
                _flt,
                current_user,
                customer_scoped=bool(patient_id or customer_id),
            )
            prescriptions = repo.find_many(_flt, skip=skip, limit=limit)

        if rx_kind is not None:
            prescriptions = [
                p for p in prescriptions if (p.get("rx_kind") or "SPECTACLE") == rx_kind
            ]

        # BUG-088: drop any Rx outside the caller's store scope BEFORE paginating
        # (admins/area-managers keep their full scope). A non-admin passing
        # ?store_id=<other store> gets an empty page rather than a cross-store leak.
        prescriptions = filter_docs_by_store(prescriptions, current_user)

        # Pagination: the repo helpers (find_by_store / find_by_customer /
        # find_by_patient) don't take skip/limit, so apply the page window here
        # so a large Rx library doesn't ship every row to the browser at once.
        # The bare find_many({}) branch already paged at the DB; re-slicing it
        # by the same skip/limit is a no-op (idempotent), so this stays correct
        # for every branch.
        total = len(prescriptions)
        paged = prescriptions[skip : skip + limit]
        # Backfill optometrist_name (older docs only stored optometrist_id) so
        # the Prescriptions library never shows a raw id. Cached per request.
        _opt_name_cache: dict = {}
        paged = [_enrich_optometrist_name(p, _opt_name_cache) for p in paged]
        return {"prescriptions": paged, "total": total}

    return {"prescriptions": [], "total": 0}


# ---- Family Rx view helpers --------------------------------------------


def _parse_dt(value):
    """Best-effort parse of an ISO date/datetime (or passthrough) -> datetime, else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "").split(".")[0])
    except Exception:  # noqa: BLE001
        return None


def _add_months(dt: datetime, months: int) -> datetime:
    """Add whole months to a datetime, clamping the day to the target month."""
    m = dt.month - 1 + months
    year = dt.year + m // 12
    month = m % 12 + 1
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    dim = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    return dt.replace(year=year, month=month, day=min(dt.day, dim))


def _resolve_optometrist_name(optometrist_id):
    """Best-effort lookup of an optometrist's display name by user id.

    Used both on create (when the caller didn't supply a name) and on read-back
    (to backfill the name on older docs that only stored optometrist_id, so the
    owner never sees a raw id on an Rx card). FAIL-SOFT: any error or missing
    user returns None and the caller falls back gracefully."""
    if not optometrist_id:
        return None
    try:
        user_repo = get_user_repository()
        if user_repo is None:
            return None
        user = user_repo.find_by_id(optometrist_id)
        if not user:
            return None
        return user.get("full_name") or user.get("name") or user.get("username")
    except Exception:  # noqa: BLE001 - name resolution must never break a read
        return None


def _enrich_optometrist_name(rx: dict, cache: Optional[dict] = None) -> dict:
    """Return a copy of an Rx doc guaranteed to carry a human-readable
    optometrist_name. Honours a stored name; otherwise resolves it from the
    users collection by optometrist_id (cached per-request to avoid N lookups
    when enriching a whole list/family). Never raises."""
    if not isinstance(rx, dict):
        return rx
    name = (rx.get("optometrist_name") or "").strip()
    if name:
        return rx
    opt_id = rx.get("optometrist_id")
    if not opt_id:
        return rx
    if cache is not None and opt_id in cache:
        resolved = cache[opt_id]
    else:
        resolved = _resolve_optometrist_name(opt_id)
        if cache is not None:
            cache[opt_id] = resolved
    if resolved:
        out = dict(rx)
        out["optometrist_name"] = resolved
        return out
    return rx


def _rx_validity(rx: dict):
    """(expiry_datetime | None, is_valid | None) for a prescription using
    prescription_date / test_date + validity_months (defaults 12), tolerant of
    snake/camel fields. prescription_date is checked first so that back-dated
    prescriptions created via POST /prescriptions (which stores prescription_date)
    compute the correct expiry rather than falling back to created_at."""
    raw = rx.get("prescription_date") or rx.get("test_date") or rx.get("testDate")
    from_stored_instant = False
    if not raw:
        raw = rx.get("created_at") or rx.get("createdAt")
        from_stored_instant = True
    td = _parse_dt(raw)
    # L2-CLIN-F02 round 1: a date stored WITH an offset (the clinical exam's
    # test_date '...+00:00' without a fraction, or an aware created_at) parsed
    # to an AWARE datetime, and comparing it with the naive IST clock below
    # raised TypeError -- one such row 500'd the whole family history. An
    # offset-bearing value is an instant: move it onto the IST wall clock.
    # (_parse_dt drops the offset of a fractional-second string; re-read it.)
    if isinstance(raw, str):
        try:
            aware = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if aware.tzinfo is not None:
                td = aware
        except ValueError:
            pass
    if td is not None and td.tzinfo is not None:
        td = td.astimezone(IST).replace(tzinfo=None)
        from_stored_instant = False  # already on the IST wall clock
    months = rx.get("validity_months") or rx.get("validityMonths") or 12
    try:
        months = int(months)
    except (TypeError, ValueError):
        months = 12
    if td is None:
        return None, None
    # BUG-104, VALUE rule, on the LEGACY FALLBACK LEG only. prescription_date
    # / test_date are IST business dates (frame-less calendar values -- leave
    # them). created_at is a stored instant on the UTC wall clock (a BSON
    # datetime via BaseRepository, or a naive-UTC ISO string on the oldest
    # rows -- _parse_dt also strips a trailing Z back to the naive-UTC
    # instant), so for an eye test recorded 00:00-05:30 IST the displayed
    # expiry_date was a day early. Shift that leg (+5:30, India has no DST)
    # onto the IST wall clock so both legs share the IST frame, and compare
    # validity against the IST clock -- not the UTC box clock, which between
    # 00:00 and 05:30 IST called an Rx valid/expired 5h30m off its IST
    # expiry moment.
    if from_stored_instant and td.tzinfo is None:
        td = td + timedelta(hours=5, minutes=30)
    expiry = _add_months(td, months)
    return expiry, now_ist_naive() < expiry


@router.get("/family/{customer_id}")
async def family_prescriptions(
    customer_id: str, current_user: dict = Depends(require_rx_read)
):
    """Family Rx view: a customer account's prescriptions grouped by family
    member (patient), each annotated with expiry + validity. Lets POS / clinical
    see the whole household's prescriptions in one place. Patients with no Rx are
    still listed; any prescription whose patient_id isn't on the account surfaces
    under an 'Unlinked patient' group (legacy/imported data)."""
    repo = get_prescription_repository()
    customer_repo = get_customer_repository()
    # A missing store is not "this family has no prescriptions" (nor "no such
    # customer"): 503, never a false empty history or a false 404.
    if repo is None or customer_repo is None:
        raise HTTPException(
            status_code=503, detail="Prescription history is temporarily unavailable"
        )

    # PR-1430 review 2: the repositories' own reads swallow a native read
    # error into None / [] -- a false 404 or a false empty history. Strict.
    _down = "Prescription history is temporarily unavailable"
    customer = read_by_id_strict(customer_repo, customer_id, _down)
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    # BUG-062 tail: the Rx below are store-filtered, but the customer ROSTER
    # (names / relations / DOB) was returned unscoped -- a store-scoped caller
    # could read another store's family PII by id. Existence-hide a cross-store
    # customer (404). Admins/area-managers pass; null-store legacy docs are left
    # readable to avoid over-blocking unattributed accounts.
    _cust_stores = [
        customer.get(k)
        for k in ("preferred_store_id", "home_store_id", "primary_store_id", "store_id")
        if customer.get(k)
    ]
    if _cust_stores and not any(
        can_access_store_scoped(s, current_user) for s in _cust_stores
    ):
        raise HTTPException(status_code=404, detail="Customer not found")
    patients = customer.get("patients", []) or []

    # BUG-088: scope the household Rx view to stores the caller may access so a
    # single-store user can't pull another store's family clinical PII by id.
    all_rx = filter_docs_by_store(
        read_rx_for_customer_strict(repo, customer_id, _down), current_user
    )
    by_patient: dict = {}
    for rx in all_rx:
        by_patient.setdefault(rx.get("patient_id"), []).append(rx)

    # Per-request cache so backfilling optometrist names across the whole
    # household never hits the users collection more than once per id.
    _opt_name_cache: dict = {}

    def _enrich(rx_list):
        rows, valid_count, latest = [], 0, None
        ordered = sorted(
            rx_list,
            key=lambda r: str(
                r.get("prescription_date")
                or r.get("test_date")
                or r.get("testDate")
                or r.get("created_at")
                or ""
            ),
            reverse=True,
        )
        for rx in ordered:
            expiry, is_valid = _rx_validity(rx)
            # Backfill optometrist_name from the users collection for older docs
            # that only stored optometrist_id (owner saw a raw id on the card).
            row = dict(_enrich_optometrist_name(rx, _opt_name_cache))
            row["expiry_date"] = expiry.isoformat() if expiry else None
            row["is_valid"] = bool(is_valid) if is_valid is not None else None
            rows.append(row)
            if is_valid:
                valid_count += 1
            if latest is None:
                latest = row
        return rows, valid_count, latest

    members, seen = [], set()
    for p in patients:
        pid = p.get("patient_id")
        seen.add(pid)
        rows, valid_count, latest = _enrich(by_patient.get(pid, []))
        members.append(
            {
                "patient_id": pid,
                "name": p.get("name"),
                "relation": p.get("relation"),
                "dob": p.get("dob"),
                "prescription_count": len(rows),
                "valid_count": valid_count,
                "latest": latest,
                "prescriptions": rows,
            }
        )
    for pid, rx_list in by_patient.items():
        if pid in seen:
            continue
        rows, valid_count, latest = _enrich(rx_list)
        members.append(
            {
                "patient_id": pid,
                "name": (latest or {}).get("patient_name") or "Unlinked patient",
                "relation": None,
                "dob": None,
                "prescription_count": len(rows),
                "valid_count": valid_count,
                "latest": latest,
                "prescriptions": rows,
            }
        )

    return {
        "customer_id": customer_id,
        "customer_name": customer.get("name"),
        "members": members,
        "member_count": len(members),
        "total_prescriptions": len(all_rx),
    }


@router.post("", status_code=201)
@router.post("/", status_code=201, include_in_schema=False)
async def create_prescription(
    rx: PrescriptionCreate, current_user: dict = Depends(get_current_user)
):
    """Create a new prescription"""
    repo = get_prescription_repository()
    customer_repo = get_customer_repository()

    # Role-based access: only qualified roles may create prescriptions
    user_roles = current_user.get("roles", [])
    CLINICAL_ROLES = {"SUPERADMIN", "ADMIN", "STORE_MANAGER", "OPTOMETRIST"}
    is_clinical = bool(set(user_roles) & CLINICAL_ROLES)
    if not is_clinical:
        raise HTTPException(
            status_code=403,
            detail="Only optometrists and managers can create prescriptions. "
            "Your role does not have clinical access.",
        )

    is_admin = any(r in user_roles for r in ["SUPERADMIN", "ADMIN", "STORE_MANAGER"])
    if rx.source == "TESTED_AT_STORE" and not rx.optometrist_id and not is_admin:
        raise HTTPException(
            status_code=400, detail="Optometrist required for store tests"
        )
    # If FROM_DOCTOR, optometrist_id is optional
    if rx.source == "FROM_DOCTOR" and not rx.optometrist_id:
        rx.optometrist_id = current_user.get("user_id", "external-doctor")

    # Capture the optometrist's NAME so the Rx card never shows a raw id.
    # Priority: explicit name from the caller -> the logged-in user's name from
    # the JWT (when the optometrist is the current user) -> a lookup on the
    # users collection by optometrist_id. Stored on the doc so reads are cheap.
    optometrist_name = (rx.optometrist_name or "").strip() or None
    if not optometrist_name:
        if rx.optometrist_id and rx.optometrist_id == current_user.get("user_id"):
            optometrist_name = (
                current_user.get("full_name") or current_user.get("username")
            )
        elif rx.optometrist_id:
            optometrist_name = _resolve_optometrist_name(rx.optometrist_id)
        if not optometrist_name:
            # Final fallback: the person creating the record.
            optometrist_name = (
                current_user.get("full_name") or current_user.get("username")
            )

    # Validate prescription power ranges via the SINGLE canonical validator
    # (rx_validation._validate_rx_value) -- the same one the POS order-create
    # gate + the EyeData field-validators use. This previously re-derived a
    # tighter SPH bound (-20..+20) inline, which REJECTED a valid +/-25 Rx in
    # the clinic while POS accepted it. Never re-derive the ranges here; delegate
    # so every Rx path enforces identical limits (SPH +/-25, CYL +/-6, ADD +4.00).
    def _validate_power(eye_label: str, eye: EyeData):
        try:
            _validate_rx_value(eye.sph, "sph")
            _validate_rx_value(eye.cyl, "cyl")
            _validate_rx_value(eye.add, "add")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{eye_label} {exc}")
        # PATIENT SAFETY: toric (non-zero CYL) Rx must carry a whole-degree axis.
        # EyeData's model validator already rejects a missing axis at parse time;
        # this is the same rule enforced at the handler (defense in depth, and it
        # is what produces the plain-English message when the model is bypassed).
        _validate_eye_axis(eye_label, eye.cyl, eye.axis, status_code=422)

    if rx.rx_kind == "CONTACT_LENS":
        # Contact-lens Rx: validate CL fields (modality + per-eye BC/DIA/power/
        # toric axis) instead of spectacle powers. Spectacle eyes are ignored.
        if rx.modality and rx.modality not in CL_MODALITIES:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid modality. Allowed: {', '.join(CL_MODALITIES)}",
            )
        _validate_cl_eye("Right eye", rx.cl_right)
        _validate_cl_eye("Left eye", rx.cl_left)
    else:
        # Spectacle Rx (default): unchanged power validation.
        _validate_power("Right eye", rx.right_eye)
        _validate_power("Left eye", rx.left_eye)

    if repo is not None:
        # Verify customer exists
        if customer_repo is not None:
            customer = customer_repo.find_by_id(rx.customer_id)
            is_walkin = not customer and (
                rx.customer_id.startswith("walkin-") or rx.customer_id == "walk-in"
            )
            if not customer and not is_walkin:
                raise HTTPException(status_code=404, detail="Customer not found")

        # Resolve the effective prescription date.
        # If the caller supplies prescription_date, honour it (back-dated Rx).
        # Guard: a prescription issued in the future makes no clinical sense.
        # Today (midnight) is allowed so a prescription written earlier today
        # is never rejected due to timezone rounding.
        if rx.prescription_date is not None:
            # Strip any timezone info so comparison stays naive throughout.
            supplied = rx.prescription_date.replace(tzinfo=None)
            # A date in the future is rejected.  "Today" is allowed: a
            # prescription written earlier this morning must not be blocked by
            # a sub-second clock skew, so we compare against end-of-today.
            end_of_today = datetime.now().replace(
                hour=23, minute=59, second=59, microsecond=999999
            )
            if supplied > end_of_today:
                raise HTTPException(
                    status_code=400,
                    detail="prescription_date cannot be in the future",
                )
            prescription_date = supplied
        else:
            prescription_date = datetime.now()

        expiry_date = _add_months(prescription_date, rx.validity_months)

        rx_data = {
            "prescription_number": generate_rx_number(),
            "patient_id": rx.patient_id,
            "customer_id": rx.customer_id,
            "rx_kind": rx.rx_kind,
            "store_id": current_user.get("active_store_id"),
            "source": rx.source,
            "optometrist_id": rx.optometrist_id,
            "optometrist_name": optometrist_name,
            # Only meaningful for FROM_DOCTOR; harmless None otherwise.
            "doctor_name": (rx.doctor_name or "").strip() or None,
            "prescription_date": prescription_date.isoformat(),
            # test_date mirrors prescription_date so legacy readers (clinical
            # report queries, _rx_validity, family-view sort) that look for
            # test_date before prescription_date still get the correct date.
            "test_date": prescription_date.isoformat(),
            "expiry_date": expiry_date.isoformat(),
            "validity_months": rx.validity_months,
            # Spectacle eyes are always persisted (empty for a CL Rx) so any
            # reader expecting right_eye/left_eye keys never KeyErrors.
            "right_eye": rx.right_eye.model_dump(),
            "left_eye": rx.left_eye.model_dump(),
            "lens_recommendation": rx.lens_recommendation,
            "coating_recommendation": rx.coating_recommendation,
            "ipd": rx.ipd,
            "next_checkup": rx.next_checkup,
            "remarks": rx.remarks,
            "created_by": current_user.get("user_id"),
        }

        # Persist the CL block only for a contact-lens Rx so spectacle docs
        # stay byte-for-byte identical to before.
        if rx.rx_kind == "CONTACT_LENS":
            rx_data.update(
                {
                    "cl_right": rx.cl_right.model_dump() if rx.cl_right else None,
                    "cl_left": rx.cl_left.model_dump() if rx.cl_left else None,
                    "cl_brand": rx.cl_brand,
                    "cl_series": rx.cl_series,
                    "modality": rx.modality,
                    "color": rx.color,
                    "cl_product_id": rx.cl_product_id,
                }
            )

        created = repo.create(rx_data)
        if created:
            _audit_rx(
                "PRESCRIPTION_CREATED",
                created.get("prescription_id"),
                current_user,
                customer_id=rx.customer_id,
                rx_kind=rx.rx_kind,
                after_state={
                    "prescription_number": created.get("prescription_number"),
                    "patient_id": rx.patient_id,
                    "source": rx.source,
                    "optometrist_id": rx.optometrist_id,
                    "optometrist_name": optometrist_name,
                },
            )
            return {
                "prescription_id": created["prescription_id"],
                "prescription_number": created["prescription_number"],
                "message": "Prescription created",
            }

        raise HTTPException(status_code=500, detail="Failed to create prescription")

    return {
        "prescription_id": str(uuid.uuid4()),
        "prescription_number": generate_rx_number(),
        "message": "Prescription created",
    }


_RX_PHOTO_KIND = "rx_photo"
_RX_PHOTO_MIMES = frozenset(
    {"image/jpeg", "image/jpg", "image/png", "image/heic", "image/heif", "image/webp"}
)


@router.post("/{prescription_id}/photo", status_code=201)
async def upload_prescription_photo(
    prescription_id: str,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Attach a photo of an OUTSIDE prescription (the paper the customer
    brought). Stored in GridFS with kind=rx_photo; the doc keeps only the
    file id (GRN #760 pattern: id validated by the store, not trusted).
    Re-upload replaces the photo; the old blob is deleted best-effort."""
    user_roles = current_user.get("roles", [])
    if not set(user_roles) & {
        "SUPERADMIN", "ADMIN", "STORE_MANAGER", "OPTOMETRIST",
        "SALES_CASHIER", "SALES_STAFF", "CASHIER",
    }:
        raise HTTPException(status_code=403, detail="Not authorised")

    repo = get_prescription_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    rx_doc = repo.find_by_id(prescription_id)
    if not rx_doc:
        raise HTTPException(status_code=404, detail="Prescription not found")
    # Codex #1378: object store rule BEFORE any blob write/delete -- a foreign
    # or unattributed Rx keeps its photo untouched (404, same hiding as reads).
    _store_scope_or_404(rx_doc, current_user)

    mime = (file.content_type or "").lower()
    if mime not in _RX_PHOTO_MIMES:
        raise HTTPException(
            status_code=415,
            detail=f"Photo must be an image ({sorted(_RX_PHOTO_MIMES)}); got '{mime}'",
        )
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    from ..services.file_store import MAX_FILE_SIZE_BYTES, get_file_store

    if len(content) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Photo exceeds {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB cap",
        )
    fs = get_file_store()
    if fs is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")
    file_id = fs.put(
        content=content,
        filename=file.filename or "prescription.jpg",
        mime_type=mime,
        metadata={
            "kind": _RX_PHOTO_KIND,
            "prescription_id": prescription_id,
            "uploader_id": current_user.get("user_id"),
        },
    )
    if not file_id:
        raise HTTPException(status_code=500, detail="File store write failed")

    old_file_id = rx_doc.get("rx_photo_file_id")
    repo.update(
        prescription_id,
        {
            "rx_photo_file_id": file_id,
            "rx_photo_uploaded_by": current_user.get("user_id"),
            "rx_photo_uploaded_at": utc_now_iso(),
        },
    )
    if old_file_id and old_file_id != file_id:
        try:
            fs.delete(old_file_id)
        except Exception:
            pass  # orphaned blob is a cleanup nit, not a failure

    _audit_rx(
        "PRESCRIPTION_PHOTO_UPLOADED",
        prescription_id,
        current_user,
        customer_id=rx_doc.get("customer_id"),
        after_state={"rx_photo_file_id": file_id},
    )
    return {"prescription_id": prescription_id, "rx_photo_file_id": file_id}


@router.get("/{prescription_id}/photo")
async def download_prescription_photo(
    prescription_id: str,
    current_user: dict = Depends(require_rx_read),
):
    """Stream the attached outside-Rx photo (kind-checked in the store).
    Same clinical role gate + per-object store rule as GET /{id} (Codex #1378)."""
    repo = get_prescription_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    rx_doc = read_by_id_strict(repo, prescription_id)
    if not rx_doc:
        raise HTTPException(status_code=404, detail="Prescription not found")
    _store_scope_or_404(rx_doc, current_user)
    file_id = rx_doc.get("rx_photo_file_id")
    if not file_id:
        raise HTTPException(status_code=404, detail="No photo attached")
    from ..services.file_store import get_file_store

    fs = get_file_store()
    if fs is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")
    blob = fs.get(file_id, require_kind=_RX_PHOTO_KIND)
    if blob is None:
        raise HTTPException(status_code=404, detail="Photo no longer available")
    content, filename, mime_type = blob
    return Response(
        content=content,
        media_type=mime_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, max-age=300",
        },
    )


@router.put("/{prescription_id}")
async def update_prescription(
    prescription_id: str,
    rx: PrescriptionUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Edit an existing prescription's mutable Rx fields (clinic Edit flow).

    Gated identically to create_prescription (OPTOMETRIST / STORE_MANAGER /
    ADMIN / SUPERADMIN). Re-runs the canonical Rx-range validation
    (`_validate_rx_value`: SPH -25..+25, CYL -6..+6, ADD +0.75..+4.00 in 0.25
    steps; AXIS 1-180 whole) so an edit can never persist an invalid Rx. Only
    the keys the caller sends are written (PATCH-style merge), so a partial edit
    never blanks fields it didn't touch. Identity/provenance fields are immutable.

    PATIENT SAFETY -- the eye sub-documents are DEEP-merged (`_merge_eye_subdoc`)
    with the stored eye before the write. `exclude_unset` only protects TOP-LEVEL
    keys: sending `{"right_eye": {"sph": "-2.00"}}` used to $set the WHOLE
    right_eye sub-document, silently blanking that eye's cyl/axis/add/pd -- the
    corrected prescription then dispensed with missing powers. Now a partial eye
    edit changes only the fields actually supplied. An explicitly-sent null still
    CLEARS a field (exclude_unset distinguishes "not sent" from "sent as null").

    Validation runs on the MERGED (effective) eye, not just the supplied keys --
    what is about to be STORED is what has to be clinically valid. That is what
    catches a patch adding a cylinder to an eye that has no axis.
    """
    # --- Role gate (same set create_prescription uses) ---
    _require_rx_write_roles(current_user)

    repo = get_prescription_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    existing = repo.find_by_id(prescription_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Prescription not found")
    # Store-scope the WRITE like the reads (BUG-088): an optometrist in one
    # store must not be able to edit another store's Rx (404-hide).
    _store_scope_or_404(existing, current_user)

    # Only the explicitly-supplied keys are touched (PATCH-style merge).
    body = rx.model_dump(exclude_unset=True)
    if not body:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Fields the EDIT door writes that EyeDataEdit deliberately does not
    # field-validate (it wants a business 400, not Pydantic's 422). Checked on
    # what the CALLER SENT, never on the merged stored value: refusing to WRITE
    # junk must not make an existing record with a legacy value un-editable.
    try:
        for eye_key in ("right_eye", "left_eye"):
            sent = body.get(eye_key)
            if isinstance(sent, dict):
                _validate_visual_acuity(sent.get("acuity"), f"{eye_key} acuity")
        if "ipd" in body:
            # zero_is_blank left at its default HERE, unlike the create and exam
            # doors. The clinic Edit form loads the stored IPD into the box and
            # sends it straight back (`ipd: rxData.ipd || undefined`), so a
            # legacy "0" on an old record arrives looking exactly like a typed
            # one -- and refusing it would stop a clinician correcting a SPHERE
            # on that record. 9999 and 6.25 are still refused; a stored 0 is
            # read as "never measured", which is what it means.
            _validate_measurement(body.get("ipd"), "pd")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Re-validate spectacle powers against the canonical clinical ranges. We
    # call the SAME validators the create path / EyeData validators use, but
    # surface a 400 (deliberate business rejection) instead of 422.
    # `_validate_rx_number` is the tolerant twin of `_validate_rx_value` (same
    # limits + 0.25 grid) -- needed because a MERGED eye can carry a legacy
    # numeric value from the stored document, not just the caller's strings.
    def _validate_eye(eye_label: str, eye: dict):
        if not isinstance(eye, dict):
            return
        # `_eye_value` resolves the canonical key OR its legacy alias, so a
        # stored eye written by the finalize mirror is validated too.
        cyl = _eye_value(eye, "cyl", "cylinder")
        try:
            _validate_rx_number(_eye_value(eye, "sph", "sphere"), "sph")
            _validate_rx_number(cyl, "cyl")
            _validate_rx_number(_eye_value(eye, "add", "addition"), "add")
            # Per-eye PD is monocular (~half binocular); use the monocular range.
            _validate_rx_number(eye.get("pd"), "pd_mono")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{eye_label}: {exc}")
        # PATIENT SAFETY: toric (non-zero CYL) needs a whole-degree axis 1-180.
        _validate_eye_axis(eye_label, cyl, eye.get("axis"), status_code=400)

    # Deep-merge each supplied eye sub-document with the stored one BEFORE
    # validating or writing, so a single-field eye edit can never blank the rest
    # of that eye (see the endpoint docstring).
    merged_eyes = {}
    for eye_key in _EYE_SUBDOCS:
        if eye_key in body:
            merged_eyes[eye_key] = _merge_eye_subdoc(existing.get(eye_key), body[eye_key])

    if "right_eye" in merged_eyes:
        _validate_eye("Right eye", merged_eyes["right_eye"])
    if "left_eye" in merged_eyes:
        _validate_eye("Left eye", merged_eyes["left_eye"])

    # Contact-lens block (only when the edit touches CL fields).
    if body.get("modality") and body["modality"] not in CL_MODALITIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid modality. Allowed: {', '.join(CL_MODALITIES)}",
        )
    # PATIENT SAFETY: validate the MERGED contact-lens sub-documents, exactly
    # like the spectacle eyes above. Validating `rx.cl_right` (the raw patch)
    # while $setting the merged dict is how a toric CL reached storage with no
    # axis: the patch said only {"cl_axis": null} -- clean on its own -- while
    # the merge re-supplied the stored cl_cyl, producing a complete-looking
    # toric CL Rx whose only missing field is the axis.
    if "cl_right" in merged_eyes:
        _validate_cl_eye("Right eye", merged_eyes["cl_right"])
    if "cl_left" in merged_eyes:
        _validate_cl_eye("Left eye", merged_eyes["cl_left"])

    # If validity changed, recompute expiry off the original test/created date
    # so the edit stays internally consistent (expiry = test_date + N months).
    update_doc = dict(body)
    # The repository writes with $set, which REPLACES a whole sub-document; hand
    # it the merged eyes so the untouched powers survive the write.
    update_doc.update(merged_eyes)
    if rx.validity_months is not None:
        base_dt = (
            _parse_dt(
                existing.get("prescription_date")
                or existing.get("test_date")
                or existing.get("created_at")
            )
            or datetime.now()
        )
        update_doc["expiry_date"] = _add_months(base_dt, rx.validity_months).isoformat()

    update_doc["updated_by"] = current_user.get("user_id")
    update_doc["updated_at"] = utc_now_iso()

    repo.update(prescription_id, update_doc)
    refreshed = repo.find_by_id(prescription_id) or {**existing, **update_doc}
    _audit_rx(
        "PRESCRIPTION_UPDATED",
        prescription_id,
        current_user,
        customer_id=existing.get("customer_id"),
        rx_kind=existing.get("rx_kind"),
        detail={"fields": sorted(body.keys())},
    )
    return {
        "prescription_id": prescription_id,
        "message": "Prescription updated",
        "prescription": refreshed,
    }


@router.get("/{prescription_id}")
async def get_prescription(
    prescription_id: str, current_user: dict = Depends(require_rx_read)
):
    """Get prescription by ID"""
    repo = get_prescription_repository()

    # PR-1430 r2 (R2-A): a missing store or a failed read is 503 -- never a
    # bare 200 stub or a false "Prescription not found".
    prescription = read_by_id_strict(repo, prescription_id)
    # BUG-088: a prescription is clinical PII. Only a caller scoped to the
    # Rx's store (admins are cross-store) may read it. Return 404 -- not
    # 403 -- so we don't even confirm the Rx exists to an out-of-scope user.
    if prescription is None or not can_access_store_scoped(
        prescription.get("store_id"), current_user
    ):
        raise HTTPException(status_code=404, detail="Prescription not found")
    # Backfill optometrist_name for older docs that only stored the id.
    return _enrich_optometrist_name(prescription)


@router.get("/{prescription_id}/validate")
async def validate_prescription(
    prescription_id: str, current_user: dict = Depends(require_rx_read)
):
    """Advisory check of a STORED prescription: report Rx-value issues + expiry.
    Returns {valid, expired, issues:[...]}. Never blocks a write.

    Limits come from the ONE canonical validator (api.services.rx_validation),
    the same one create / PUT / POS order-create enforce. This endpoint used to
    carry its OWN copy of the ranges (SPH +/-20, ADD <= 3.50) which had drifted
    below the canonical limits (SPH +/-25, ADD 4.00) -- so a legitimate
    high-power patient was reported "out of range" and the check lost its
    credibility. Do NOT reintroduce literal limits here."""
    # PR-1430 r2: no store / a failed read is 503, never a false "valid".
    rx = read_by_id_strict(get_prescription_repository(), prescription_id)
    # BUG-088: store-scope the clinical Rx read (404 hides existence cross-store).
    if rx is None or not can_access_store_scoped(rx.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Prescription not found")

    issues = []

    def _check(eye_label, eye):
        if not isinstance(eye, dict):
            return
        sph = _eye_value(eye, "sphere", "sph")
        cyl = _eye_value(eye, "cylinder", "cyl")
        axis = eye.get("axis")
        add = _eye_value(eye, "add", "addition")
        # `_validate_rx_number` is the tolerant twin of `_validate_rx_value`
        # (identical limits + 0.25-diopter grid) -- stored eyes carry a mix of
        # strings and numbers, so the numeric-safe variant is the right door.
        for value, field_name in ((sph, "sph"), (cyl, "cyl"), (add, "add")):
            try:
                _validate_rx_number(value, field_name)
            except ValueError as exc:
                issues.append(f"{eye_label} {exc}")
        # AXIS: whole degree 1-180, and MANDATORY when the cylinder is non-zero
        # (a stored toric Rx with no axis is un-grindable -- report it).
        try:
            _validate_axis(axis, cyl=cyl)
        except ValueError as exc:
            issues.append(f"{eye_label} {exc}")

    _check("Right eye", rx.get("right_eye") or rx.get("rightEye"))
    _check("Left eye", rx.get("left_eye") or rx.get("leftEye"))

    # Expiry — 12 months from test/created date unless validity set.
    # BUG-104 closing sweep (self-found): this block was a private fork of
    # _rx_validity with THREE divergences -- it compared against utcnow()
    # (the UTC box clock, not the IST clock), it skipped the created_at
    # IST shift, and its hand-rolled month math raised ValueError on
    # month-end dates (31-Jan + 1 month), silently reporting expired=False
    # via the except. One validity computation now (day-clamped months, IST
    # frame, prescription_date preferred) so this advisory can never
    # disagree with the family-view expiry.
    expired = False
    try:
        _expiry, _valid = _rx_validity(rx)
        if _expiry is not None:
            expired = not _valid
    except Exception:
        pass

    return {
        "prescription_id": prescription_id,
        "valid": len(issues) == 0,
        "expired": expired,
        "issues": issues,
    }


_PRINT_STYLE = """
                body { font-family: Arial, sans-serif; padding: 20px; }
                .header { text-align: center; margin-bottom: 20px; }
                .rx-number { font-size: 14px; color: #666; }
                table { width: 100%; border-collapse: collapse; margin: 20px 0; }
                th, td { border: 1px solid #ddd; padding: 8px; text-align: center; }
                th { background: #f5f5f5; }
                .footer { margin-top: 40px; }
"""


# The absence rule lives in ONE place (services/rx_print_values.py) because
# there is more than one patient-facing Rx card -- this router renders two, and
# clinical.py renders a third that PrescriptionsPage offers on the SAME screen.
# A local copy here is how the rule drifted and a card printed "PD: None".
def _is_absent_rx_value(value) -> bool:
    """Thin alias for the shared rule; see services/rx_print_values.py."""
    return is_absent_rx_value(value)


def _cell(value) -> str:
    """Render a stored Rx cell value, falling back to '-' when absent."""
    return rx_text_or(value, "-")


def _power_cell(value) -> str:
    """Render a DIOPTRIC power cell on a printed card.

    `_cell` prints the stored string verbatim, which is how a power saved as
    "4" reached a patient's card as "4" instead of "+4.00". A power has to be
    RENDERED, not echoed. Same renderer the clinic's own A5 card uses, so the
    two cards this app can print for the same prescription finally agree."""
    return rx_power_or(value, "-")


def _axis_cell(value) -> str:
    """Render an AXIS cell -- a meridian, never signed."""
    return rx_axis_or(value, "-")


def _text(value, fallback: str = "-") -> str:
    """Render a free-text Rx field (lens/coating recommendation, remarks...)."""
    return rx_text_or(value, fallback)


def _rx_card_date(prescription: dict) -> str:
    """The recorded issue date (shared rule: prescription_date, else the
    clinical exam's test_date), YYYY-MM-DD. A clinical exam Rx carries only
    test_date, so reading prescription_date alone printed a blank date."""
    return rx_date_ymd(rx_issue_date_value(prescription)) or RX_DATE_NOT_RECORDED


def _patient_line_html(patient: Optional[dict]) -> str:
    """L2-CLIN-F02: name the person examined (shared rule, services.rx_patient)
    on the card. Escaped -- the name is free text typed at the counter."""
    from html import escape

    patient = patient or {}
    name = escape(_text(patient.get("name"), "Not recorded"))
    phone = patient.get("phone")
    phone_html = (
        "" if _is_absent_rx_value(phone) else f" &nbsp; <strong>Phone:</strong> {escape(str(phone))}"
    )
    return f"<p><strong>Patient:</strong> {name}{phone_html}</p>"


def _build_spectacle_print_html(
    prescription: dict, identity_html: str = "", patient: Optional[dict] = None
) -> str:
    """Spectacle Rx card. `identity_html` is the issuing store/entity supplier
    block (legal name, address, GSTIN, NCAHP/DMC reg, logo) prepended above the
    Rx so a customer-facing prescription always shows WHO issued it."""
    right = prescription.get("right_eye", {}) or {}
    left = prescription.get("left_eye", {}) or {}
    # The PD column is each eye's MONOCULAR PD; the binocular IPD is its own
    # line and is never copied into an eye's cell (L2-CLIN-F02).
    ipd = rx_binocular_pd(prescription)
    ipd_html = (
        ""
        if _is_absent_rx_value(ipd)
        else f"<p><strong>IPD (binocular):</strong> {_text(ipd)} mm</p>"
    )
    return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>Prescription {_text(prescription.get('prescription_number'), '')}</title>
            <style>{_PRINT_STYLE}</style>
        </head>
        <body>
            {identity_html}
            <div class="header">
                <h2>Eye Prescription</h2>
                <p class="rx-number">{_text(prescription.get('prescription_number'), '')}</p>
                <p>Date: {_rx_card_date(prescription)}</p>
            </div>
            {_patient_line_html(patient)}
            <table>
                <tr>
                    <th></th><th>SPH</th><th>CYL</th><th>AXIS</th><th>ADD</th><th>PD (mono)</th>
                </tr>
                <tr>
                    <td><strong>RE</strong></td>
                    <td>{_power_cell(right.get('sph'))}</td>
                    <td>{_power_cell(right.get('cyl'))}</td>
                    <td>{_axis_cell(right.get('axis'))}</td>
                    <td>{_power_cell(right.get('add'))}</td>
                    <td>{_cell(right.get('pd'))}</td>
                </tr>
                <tr>
                    <td><strong>LE</strong></td>
                    <td>{_power_cell(left.get('sph'))}</td>
                    <td>{_power_cell(left.get('cyl'))}</td>
                    <td>{_axis_cell(left.get('axis'))}</td>
                    <td>{_power_cell(left.get('add'))}</td>
                    <td>{_cell(left.get('pd'))}</td>
                </tr>
            </table>
            {ipd_html}
            <p><strong>Lens Recommendation:</strong> {_text(prescription.get('lens_recommendation'), 'N/A')}</p>
            <p><strong>Coating:</strong> {_text(prescription.get('coating_recommendation'), 'N/A')}</p>
            <p><strong>Remarks:</strong> {_text(prescription.get('remarks'))}</p>
            <div class="footer">
                <p>Valid until: {prescription.get('expiry_date', '')[:10]}</p>
            </div>
        </body>
        </html>
        """


def _build_cl_print_html(
    prescription: dict, identity_html: str = "", patient: Optional[dict] = None
) -> str:
    """Contact-lens Rx card: brand/series/modality header + per-eye
    power/CYL/AXIS/ADD/BC/DIA (no PD -- a CL is fit by base-curve+diameter).
    `identity_html` prepends the issuing store/entity supplier block."""
    right = prescription.get("cl_right") or {}
    left = prescription.get("cl_left") or {}
    brand = _text(prescription.get("cl_brand"))
    series = _text(prescription.get("cl_series"))
    modality = _text(prescription.get("modality"))
    color = prescription.get("color")
    # `if color` alone let the junk string "None" through as truthy.
    color_row = (
        "" if _is_absent_rx_value(color) else f"<p><strong>Color:</strong> {color}</p>"
    )
    return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <title>Contact Lens Prescription {_text(prescription.get('prescription_number'), '')}</title>
            <style>{_PRINT_STYLE}</style>
        </head>
        <body>
            {identity_html}
            <div class="header">
                <h2>Contact Lens Prescription</h2>
                <p class="rx-number">{_text(prescription.get('prescription_number'), '')}</p>
                <p>Date: {_rx_card_date(prescription)}</p>
            </div>
            {_patient_line_html(patient)}
            <p><strong>Brand:</strong> {brand} &nbsp; <strong>Series:</strong> {series}
               &nbsp; <strong>Modality:</strong> {modality}</p>
            {color_row}
            <table>
                <tr>
                    <th></th><th>POWER</th><th>CYL</th><th>AXIS</th><th>ADD</th>
                    <th>BC</th><th>DIA</th>
                </tr>
                <tr>
                    <td><strong>RE</strong></td>
                    <td>{_power_cell(right.get('cl_power'))}</td>
                    <td>{_power_cell(right.get('cl_cyl'))}</td>
                    <td>{_axis_cell(right.get('cl_axis'))}</td>
                    <td>{_power_cell(right.get('cl_add'))}</td>
                    <td>{_cell(right.get('base_curve'))}</td>
                    <td>{_cell(right.get('diameter'))}</td>
                </tr>
                <tr>
                    <td><strong>LE</strong></td>
                    <td>{_power_cell(left.get('cl_power'))}</td>
                    <td>{_power_cell(left.get('cl_cyl'))}</td>
                    <td>{_axis_cell(left.get('cl_axis'))}</td>
                    <td>{_power_cell(left.get('cl_add'))}</td>
                    <td>{_cell(left.get('base_curve'))}</td>
                    <td>{_cell(left.get('diameter'))}</td>
                </tr>
            </table>
            <p><strong>Remarks:</strong> {_text(prescription.get('remarks'))}</p>
            <div class="footer">
                <p>Valid until: {prescription.get('expiry_date', '')[:10]}</p>
            </div>
        </body>
        </html>
        """


def _rx_identity_html(prescription: dict) -> str:
    """Build the issuing store/entity supplier-identity HTML block for an Rx,
    resolved from the prescription's OWN store_id -> entity -> per-entity
    rx_card overrides. Fail-soft to '' so the Rx print never 500s; the goal is
    that a configured store always shows its identity (legal name, address,
    GSTIN, NCAHP/DMC reg, logo)."""
    try:
        from ..services.print_identity import (
            load_store,
            load_entity_for_store,
            load_overrides,
        )
        from ..services.print_legal import LegalHeader
        from ..services.print_render import supplier_identity_html

        store = load_store(prescription.get("store_id"))
        if not store:
            return ""
        entity = load_entity_for_store(store)
        overrides = load_overrides(entity, "rx_card")
        header = LegalHeader(
            entity=entity,
            store=store,
            doc_type="rx_card",
            overrides=overrides or None,
        )
        return supplier_identity_html(header)
    except Exception:  # noqa: BLE001 - identity is additive; never break the Rx print
        return ""


@router.get("/{prescription_id}/print")
async def print_prescription(
    prescription_id: str, current_user: dict = Depends(require_rx_read)
):
    """Generate printable prescription HTML. Renders a contact-lens card when
    the Rx is rx_kind=CONTACT_LENS, else the spectacle card. Both now carry the
    issuing store/entity supplier-identity block (legal name, address, GSTIN,
    NCAHP/DMC reg, logo) resolved from the Rx's own store."""
    repo = get_prescription_repository()

    if repo is not None:
        # A failed read is 503, never a false 404 (PR-1430 review 2).
        prescription = read_by_id_strict(repo, prescription_id)
        # BUG-088: store-scope the clinical Rx read (404 hides existence cross-store).
        if prescription is None or not can_access_store_scoped(
            prescription.get("store_id"), current_user
        ):
            raise HTTPException(status_code=404, detail="Prescription not found")

        identity_html = _rx_identity_html(prescription)
        patient = load_rx_patient(prescription)
        if (prescription.get("rx_kind") or "SPECTACLE") == "CONTACT_LENS":
            html = _build_cl_print_html(prescription, identity_html, patient)
        else:
            html = _build_spectacle_print_html(prescription, identity_html, patient)

        return {
            "html": html,
            "prescription_number": prescription.get("prescription_number"),
        }

    # PR-1430 round 1: a missing store answered 200 "Prescription not found",
    # a false not-found for an Rx that may well exist. 503 = try again.
    raise HTTPException(
        status_code=503, detail="Prescription is temporarily unavailable"
    )


# ============================================================================
# 4-VERSION PRESCRIPTION MODEL (May 2026)
# ============================================================================
# Per the YouTube competitor research (Optical CRM ships a 4-version Rx
# model), each visit captures FOUR distinct Rx states: before_testing /
# after_testing / manual / final. `final` is mirrored into top-level
# right_eye/left_eye/pd on finalize so existing POS code keeps working.
# Pure logic lives in `api/services/prescription_versions.py`.


class VersionEyeData(BaseModel):
    sphere: Optional[float] = None
    cylinder: Optional[float] = None
    axis: Optional[int] = Field(None, ge=1, le=180)
    addition: Optional[float] = None
    va: Optional[str] = None

    # Close the version-PATCH validation bypass (audit P2): range + 0.25-grid
    # check sphere/cylinder/addition exactly like the POST/PUT paths, so a value
    # like SPH +99 can't be saved into a version and mirrored to top-level on
    # finalize. axis is bounded structurally above (ge=1, le=180).
    @field_validator("sphere")
    @classmethod
    def _v_sphere(cls, v):
        return _validate_rx_number(v, "sph")

    @field_validator("cylinder")
    @classmethod
    def _v_cylinder(cls, v):
        return _validate_rx_number(v, "cyl")

    @field_validator("addition")
    @classmethod
    def _v_addition(cls, v):
        return _validate_rx_number(v, "add")


class PrescriptionVersionPayload(BaseModel):
    right_eye: Optional[VersionEyeData] = None
    left_eye: Optional[VersionEyeData] = None
    pd: Optional[float] = None
    source: Optional[str] = Field(
        None,
        description="auto_ref | subjective_refraction | manual_override | optometrist_signoff | etc",
    )
    override_reason: Optional[str] = None
    signed_off_by: Optional[str] = None  # Required for the `final` version


@router.patch("/{prescription_id}/version/{version_name}")
async def patch_prescription_version(
    prescription_id: str,
    version_name: str,
    payload: PrescriptionVersionPayload,
    current_user: dict = Depends(get_current_user),
):
    """Write one of the 4 Rx versions. Only writable while
    status='in_progress'. Use POST /finalize to lock the record.

    PATIENT SAFETY -- this is a PARTIAL update: the slot is DEEP-merged with
    the stored one (`_merge_version_slot`), not replaced. `merge_version` writes
    `versions[name] = payload`, so a PATCH carrying only right_eye.sphere used
    to drop that slot's left_eye / pd / source and blank the rest of right_eye.
    `versions.final` is mirrored into the top-level right_eye/left_eye that POS
    and the workshop read, so a blanked version power could propagate into the
    DISPENSING record. Now every power the caller does not mention survives,
    while an explicitly-sent null still CLEARS a field (exclude_unset
    distinguishes "not sent" from "sent as null").

    The three steps below run in this order and no other: MERGE, then VALIDATE
    THE MERGED SLOT, then WRITE. Validating the raw patch instead is how
    `{"axis": null}` passed on an eye whose stored cylinder is -1.25.

    Gated identically to PUT /{prescription_id} (audit P1): this path writes
    clinical Rx data (and the `final` slot is mirrored to top-level on
    finalize), so it must never be open to non-clinical roles or cross-store
    callers. It previously had NO role gate at all -- any authenticated
    cashier could overwrite Rx versions chain-wide.
    """
    from ..services.prescription_versions import (
        VALID_VERSION_NAMES,
        merge_version,
        backfill_versions_from_top_level,
    )

    # --- Role gate (same set update_prescription / create_prescription use) ---
    _require_rx_write_roles(current_user)

    if version_name not in VALID_VERSION_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"version_name must be one of {sorted(VALID_VERSION_NAMES)}",
        )

    repo = get_prescription_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = repo.find_by_id(prescription_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Prescription not found")
    # Store-scope the WRITE like the reads (BUG-088): 404-hide cross-store.
    _store_scope_or_404(doc, current_user)

    # Backfill legacy single-Rx docs so they're patchable as if they
    # had a versions block from the start.
    doc = backfill_versions_from_top_level(doc)

    body = payload.model_dump(exclude_unset=True)

    # --- STEP 1: MERGE ------------------------------------------------------
    # Deep-merge the patch onto the STORED slot first. `merge_version` writes
    # `versions[name] = payload`, which replaces the whole sub-document, so a
    # partial PATCH would otherwise blank every power it did not resend.
    stored_slot = (doc.get("versions") or {}).get(version_name)
    merged_slot = _merge_version_slot(stored_slot, body)

    # --- STEP 2: VALIDATE THE MERGED SLOT -----------------------------------
    # Never the raw patch: the merged slot is what is about to be stored, and
    # `versions.final` is mirrored into the top-level right_eye/left_eye that
    # POS and the workshop read on finalize. Checked here (not on
    # VersionEyeData) so the caller gets a plain-English string detail instead
    # of a Pydantic error list. An eye the PATCH did not touch is not
    # re-validated -- it is being rewritten byte-identical.
    for eye_key, eye_label in _VERSION_EYE_KEYS:
        if isinstance(body.get(eye_key), dict):
            _validate_version_eye(eye_label, merged_slot.get(eye_key))

    # --- STEP 3: WRITE ------------------------------------------------------
    # Nothing above this line touches the repository, so a rejected patch
    # leaves the stored Rx byte-identical (no write-then-rollback).
    try:
        new_doc = merge_version(
            doc, version_name, merged_slot, captured_by=current_user.get("user_id")
        )
    except ValueError as e:
        if "finalized" in str(e):
            raise HTTPException(status_code=409, detail=str(e))
        raise HTTPException(status_code=400, detail=str(e))

    repo.update(
        prescription_id,
        {
            "versions": new_doc["versions"],
            "status": new_doc["status"],
        },
    )
    return {"prescription_id": prescription_id, "versions": new_doc["versions"]}


@router.post("/{prescription_id}/finalize")
async def finalize_prescription(
    prescription_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Lock the prescription. Mirrors versions.final into top-level
    right_eye/left_eye/pd for backwards-compat. Only optometrist /
    superadmin / admin can finalize."""
    from ..services.prescription_versions import (
        can_finalize,
        mirror_final_to_top_level,
    )

    roles = current_user.get("roles") or []
    if not any(r in {"OPTOMETRIST", "SUPERADMIN", "ADMIN"} for r in roles):
        raise HTTPException(
            status_code=403,
            detail="Only OPTOMETRIST / SUPERADMIN / ADMIN can finalize a prescription",
        )

    repo = get_prescription_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = repo.find_by_id(prescription_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Prescription not found")
    # Store-scope the WRITE like the reads (BUG-088): 404-hide cross-store
    # BEFORE the 409/400 checks so status is never leaked out-of-scope.
    _store_scope_or_404(doc, current_user)
    if doc.get("status") == "finalized":
        raise HTTPException(status_code=409, detail="Already finalized")
    if not can_finalize(doc):
        raise HTTPException(
            status_code=400,
            detail="Cannot finalize: `final` version is missing right_eye / left_eye",
        )

    new_doc = mirror_final_to_top_level(doc)

    # PATIENT SAFETY: finalize is itself an Rx WRITE -- it copies versions.final
    # into the top-level right_eye/left_eye that POS and the workshop read. A
    # `final` captured before the toric-axis gate existed (or backfilled from a
    # legacy doc) can still carry a cylinder with no axis, so check what is
    # about to be mirrored rather than trusting its provenance. Fix the axis in
    # the version editor, then finalize.
    for eye_key, eye_label in (("right_eye", "Right eye"), ("left_eye", "Left eye")):
        eye = new_doc.get(eye_key)
        if isinstance(eye, dict):
            _validate_eye_axis(
                eye_label,
                _eye_value(eye, "cyl", "cylinder"),
                eye.get("axis"),
                status_code=422,
            )

    repo.update(
        prescription_id,
        {
            "right_eye": new_doc.get("right_eye"),
            "left_eye": new_doc.get("left_eye"),
            "pd": new_doc.get("pd"),
            "status": "finalized",
            "finalized_at": new_doc.get("finalized_at"),
        },
    )
    return {"prescription_id": prescription_id, "status": "finalized"}


@router.get("/{prescription_id}/versions")
async def get_prescription_versions(
    prescription_id: str,
    current_user: dict = Depends(require_rx_read),
):
    """Return all 4 versions for a prescription. Auto-backfills for
    legacy single-Rx docs."""
    from ..services.prescription_versions import backfill_versions_from_top_level

    repo = get_prescription_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = read_by_id_strict(repo, prescription_id)
    # BUG-088: store-scope the clinical Rx read (404 hides existence cross-store).
    if doc is None or not can_access_store_scoped(doc.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Prescription not found")
    doc = backfill_versions_from_top_level(doc)
    return {
        "prescription_id": prescription_id,
        "status": doc.get("status", "in_progress"),
        "versions": doc.get("versions"),
        "finalized_at": doc.get("finalized_at"),
    }


@router.get("/customer/{customer_id}/progression")
async def get_prescription_progression(
    customer_id: str,
    current_user: dict = Depends(require_rx_read),
):
    """Adjacent-visit deltas for a customer's FINAL Rx history. Useful
    for the clinical dashboard's progression chart ('is this myopia
    accelerating?')."""
    from ..services.prescription_versions import progression_diffs

    # F-1430-E: no store / a failed read is 503, never a false "no change".
    history = filter_docs_by_store(
        read_rx_for_customer_strict(
            get_prescription_repository(),
            customer_id,
            "Prescription progression could not be loaded; try again",
        ),
        current_user,
    )
    deltas = progression_diffs(history)
    return {"customer_id": customer_id, "deltas": deltas, "visits": len(history)}
