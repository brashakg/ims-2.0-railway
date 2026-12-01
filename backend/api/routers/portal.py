"""
IMS 2.0 - Customer Self-Service Portal Router (PUBLIC)
======================================================
Customer-facing surface. Mounted OUTSIDE the JWT-protected family of routers
because real customers hit this WITHOUT an IMS user account.

Two flows, two different trust models (decided by the product owner):

  1. ORDER TRACKING -- PUBLIC tokenized link, no login.
     The order carries a long unguessable `tracking_token`
     (secrets.token_urlsafe). The token in the URL IS the credential, same
     shape Stripe / Linear / the existing vendor portal use. We return a
     SAFE subset of the order: status + timeline + expected delivery +
     items as "Brand Category" + store name/phone. NEVER cost, margin,
     salesperson, or any internal field.

  2. PRESCRIPTION (Rx) VIEWING -- OTP-gated, because an Rx is medical data.
     Customer enters their phone -> we mint a 6-digit OTP, store it HASHED
     with a short TTL + attempt counter, and send it as a TRANSACTIONAL
     message (OTP bypasses the MEGAPHONE promotional DND window). On
     verify we issue a short-lived signed view token scoped to the
     customer_id. GET /rx then returns only THAT customer's prescriptions.

Security posture (mirrors core philosophy -- Control over Convenience):
  - Never reveal whether a phone number exists (always generic success on
    request-otp). Blocks account enumeration.
  - OTP stored as SHA-256(otp + phone) -- the plaintext OTP never persists.
  - Attempt lockout after N wrong tries; TTL expiry independent of attempts.
  - Per-IP rate-limit on tracking lookups; per-phone rate-limit on OTP
    requests.
  - Everything fail-soft: missing DB / dep = clean empty/`503`, never a
    500 stack trace, never an accidental JWT requirement.

This router has NO auth dependency -- requests carry their own token/OTP.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import hashlib
import logging
import os
import secrets

import jwt
from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, Field

from ..services.rx_patient import rx_patient_identity
from ..services.rx_print_values import (
    rx_binocular_pd,
    rx_date_ymd,
    rx_issue_date_value,
)

logger = logging.getLogger(__name__)
router = APIRouter()


# ============================================================================
# DB helper (project convention)
# ============================================================================


def _get_db():
    from database.connection import get_db

    return get_db().db


# ============================================================================
# Config
# ============================================================================

# OTP lifetime + attempt budget. Short TTL keeps a leaked OTP useless fast.
_OTP_TTL_SECONDS = int(os.getenv("PORTAL_OTP_TTL_SECONDS", "300"))  # 5 min
_OTP_MAX_ATTEMPTS = int(os.getenv("PORTAL_OTP_MAX_ATTEMPTS", "5"))
# View token (issued after a successful OTP verify) lifetime.
_VIEW_TOKEN_TTL_MINUTES = int(os.getenv("PORTAL_VIEW_TOKEN_MINUTES", "15"))
# In DEBUG mode (non-prod / explicit opt-in) we return the OTP in the
# response so it can be tested without a live SMS gateway. NEVER enable in
# production -- it would let anyone read any customer's Rx.
_OTP_DEBUG = os.getenv("PORTAL_OTP_DEBUG", "").lower() in ("1", "true", "yes")

# Custom audience claim so a leaked IMS user JWT can't be replayed here and a
# portal view token can't be replayed against the main app.
_VIEW_TOKEN_AUDIENCE = "ims-portal-rx"


def _jwt_secret() -> str:
    """Reuse the app's JWT secret so we don't introduce a second key to
    manage. auth.py already fails fast at import if it's unset, so by the
    time this module runs it is guaranteed present -- but stay defensive.

    Portal view tokens gate access to MEDICAL data (a customer's Rx), so we
    must never sign them with a hardcoded fallback constant: a leaked default
    would let anyone forge a valid view token. Fail loudly instead (the app's
    core philosophy), matching api.routers.auth's import-time guard."""
    secret = os.getenv("JWT_SECRET_KEY")
    if not secret:
        raise RuntimeError(
            "JWT_SECRET_KEY environment variable is required to sign portal "
            "view tokens. Generate one with: openssl rand -hex 32"
        )
    return secret


# ============================================================================
# RATE LIMITS -- THE shared sliding window (api/utils/rate_limit, fail-open)
# ============================================================================
# These are best-effort throttles, not a security boundary. They cap a rogue
# script without punishing a human refreshing (the OTP attempt lockout in
# Mongo is the real brute-force guard).

_TRACK_RATE_LIMIT = int(os.getenv("PORTAL_TRACK_RATE_PER_MIN", "30"))
_OTP_REQ_RATE_LIMIT = int(os.getenv("PORTAL_OTP_RATE_PER_MIN", "5"))
_RATE_WINDOW = 60.0


def _client_ip(request: Optional[Request]) -> str:
    if request is None:
        return "unknown"
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate(kind: str, key: str, limit: int, label: str) -> None:
    """Raise 429 when `key` is over its per-minute budget for `kind`."""
    from ..utils.rate_limit import allow

    if not allow(f"portal_{kind}:{key}", limit, _RATE_WINDOW):
        raise HTTPException(
            status_code=429,
            detail=f"Too many {label} requests. Please wait a minute and try again.",
        )


# ============================================================================
# Customer-facing item label ("Ray-Ban Sunglass", "Zeiss Spectacle Lens").
# Never leaks SKU/cost. The ONE implementation: the frontend copy went with
# the thermal receipt on 2026-09-04; its cases are pinned in
# tests/test_portal.py.
# ============================================================================

_CATEGORY_LABELS = {
    "FRAMES": "Spectacle Frame",
    "FRAME": "Spectacle Frame",
    "SPECTACLE_FRAME": "Spectacle Frame",
    "SPECTACLE_FRAMES": "Spectacle Frame",
    "SUNGLASSES": "Sunglass",
    "SUNGLASS": "Sunglass",
    "OPTICAL_LENS": "Spectacle Lens",
    "OPTICAL_LENSES": "Spectacle Lens",
    "SPECTACLE_LENS": "Spectacle Lens",
    "SPECTACLE_LENSES": "Spectacle Lens",
    "LENS": "Spectacle Lens",
    "LENSES": "Spectacle Lens",
    "CONTACT_LENS": "Contact Lens",
    "CONTACT_LENSES": "Contact Lens",
    "CONTACTLENS": "Contact Lens",
    "READING_GLASSES": "Reading Glasses",
    "READERS": "Reading Glasses",
    "WATCH": "Watch",
    "WATCHES": "Watch",
    "MECHANICAL_WATCH": "Watch",
    "QUARTZ_WATCH": "Watch",
    "SMART_WATCH": "Watch",
    "ACCESSORIES": "Accessory",
    "ACCESSORY": "Accessory",
    "CASE": "Accessory",
    "CLOTH": "Accessory",
    "SERVICE": "Service",
    "SERVICES": "Service",
    "REPAIR": "Service",
}


def _category_label(category: Optional[str]) -> str:
    if not category:
        return "Item"
    key = str(category).upper().replace("-", "_").replace(" ", "_")
    key = "_".join(p for p in key.split("_") if p)
    if key in _CATEGORY_LABELS:
        return _CATEGORY_LABELS[key]
    # Title-case the raw category so we never show UPPER_CASE to a customer.
    return " ".join(w[:1] + w[1:].lower() for w in key.split("_") if w) or "Item"


def _describe_for_customer(item: Dict[str, Any]) -> str:
    """ "Brand Category" line; falls back to subbrand, then product name."""
    brand = (item.get("brand") or "").strip()
    cat = _category_label(item.get("category") or item.get("item_type"))
    if brand:
        return f"{brand} {cat}"
    sub = (item.get("subbrand") or "").strip()
    if sub:
        return f"{sub} {cat}"
    name = (item.get("product_name") or item.get("name") or "").strip()
    return name or cat


# ============================================================================
# ORDER TRACKING
# ============================================================================


def ensure_tracking_token(order_repo, order: Dict[str, Any]) -> str:
    """Return the order's tracking token, lazily minting + persisting one if
    missing. Backfill-safe: old orders created before this feature get a
    token the first time anyone looks them up. Fail-soft -- if the persist
    fails we still return the freshly minted token so the link works for
    this request (it just won't be queryable until a later write succeeds)."""
    token = order.get("tracking_token")
    if token:
        return token
    token = secrets.token_urlsafe(24)
    try:
        if order_repo is not None and order.get("order_id"):
            order_repo.update(order["order_id"], {"tracking_token": token})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] tracking-token backfill failed: %s", exc)
    return token


def _safe_status_history(order: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Project status_history to customer-safe fields only (status + when).
    We strip changed_by -- the customer doesn't need staff identities."""
    out: List[Dict[str, Any]] = []
    for entry in order.get("status_history") or []:
        if not isinstance(entry, dict):
            continue
        out.append(
            {
                "status": entry.get("status"),
                "timestamp": entry.get("timestamp") or entry.get("changed_at"),
            }
        )
    # If there's no recorded history at all, synthesize a single "placed"
    # row from created_at so the timeline never renders empty.
    if not out:
        created = order.get("created_at")
        status = order.get("status") or "DRAFT"
        out.append({"status": status, "timestamp": created})
    return out


def _store_public_contact(store_id: Optional[str]) -> Dict[str, Optional[str]]:
    """Resolve a store's customer-facing name + phone. Fail-soft -> blanks."""
    if not store_id:
        return {"name": None, "phone": None}
    try:
        from ..dependencies import get_store_repository

        repo = get_store_repository()
        if repo is None:
            return {"name": None, "phone": None}
        store = repo.find_by_id(store_id)
        if not store:
            return {"name": None, "phone": None}
        return {
            "name": store.get("store_name") or store.get("name"),
            "phone": store.get("phone") or store.get("contact_phone"),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] store contact lookup failed: %s", exc)
        return {"name": None, "phone": None}


def _public_order_view(order: Dict[str, Any]) -> Dict[str, Any]:
    """Build the SAFE subset returned to an unauthenticated tracker.

    Deliberately excludes: cost_at_sale, margin, unit_price, discounts,
    salesperson, customer_id, internal notes, payment amounts, lens
    reservations -- anything an outsider shouldn't see. Only what a customer
    needs to know "where is my order".
    """
    items = [
        {
            "description": _describe_for_customer(it),
            "quantity": it.get("quantity", 1),
        }
        for it in (order.get("items") or [])
    ]
    store = _store_public_contact(order.get("store_id"))
    return {
        "order_number": order.get("order_number"),
        "status": order.get("status"),
        "status_history": _safe_status_history(order),
        "expected_delivery": order.get("expected_delivery"),
        "delivery_priority": order.get("delivery_priority"),
        "placed_at": order.get("created_at"),
        "item_count": sum(
            int(it.get("quantity", 1) or 1) for it in (order.get("items") or [])
        ),
        "items": items,
        # First name only -- enough for "Hi Avinash" without leaking the
        # full record. We never echo the phone back to a public link.
        "customer_first_name": (order.get("customer_name") or "").strip().split(" ")[0]
        or None,
        "store_name": store["name"],
        "store_phone": store["phone"],
    }


@router.get("/track/{token}")
async def track_order(
    request: Request,
    token: str = Path(..., min_length=16, max_length=128),
):
    """PUBLIC. Look up an order by its tracking token and return a safe
    subset. 404 on any unknown / malformed token (same response either way
    blocks enumeration)."""
    _check_rate("track", _client_ip(request), _TRACK_RATE_LIMIT, "tracking")

    try:
        from ..dependencies import get_order_repository

        repo = get_order_repository()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] order repo unavailable: %s", exc)
        repo = None

    if repo is None:
        raise HTTPException(status_code=404, detail="Order not found")

    order = repo.find_one({"tracking_token": token})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    return _public_order_view(order)


# ============================================================================
# Rx OTP FLOW
# ============================================================================


class RxOtpRequest(BaseModel):
    phone: str = Field(..., min_length=6, max_length=20)


class RxOtpVerify(BaseModel):
    phone: str = Field(..., min_length=6, max_length=20)
    otp: str = Field(..., min_length=4, max_length=8)


# THE provider phone form -- the same function the send uses, so an OTP row
# is always looked up under the number it was sent to. This was a hand copy
# ("mirrors agents.providers") carrying the same leading-91 bug (L1-F31).
from agents.providers import _normalize_phone  # noqa: E402


def _hash_otp(otp: str, phone_norm: str) -> str:
    """Salt the OTP with the normalized phone so two customers with the same
    random OTP don't collide and a stolen hash isn't a bare 6-digit rainbow
    lookup."""
    return hashlib.sha256(f"{otp}:{phone_norm}".encode()).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _store_otp(db, phone_norm: str, customer_id: str, otp: str) -> None:
    """Persist a hashed OTP row to `otp_codes`. One active row per phone --
    we delete prior rows so a customer requesting a new OTP invalidates the
    old one (prevents an attacker racing two outstanding codes)."""
    coll = db.get_collection("otp_codes")
    try:
        coll.delete_many({"phone": phone_norm})
    except Exception:  # noqa: BLE001
        pass
    now = _utcnow()
    coll.insert_one(
        {
            "phone": phone_norm,
            "customer_id": customer_id,
            "otp_hash": _hash_otp(otp, phone_norm),
            "attempts": 0,
            "max_attempts": _OTP_MAX_ATTEMPTS,
            "created_at": now,
            "expires_at": now + timedelta(seconds=_OTP_TTL_SECONDS),
        }
    )


_OTP_NOT_SENT = "The code could not be sent. Try again or ask the shop"


async def _send_otp_transactional(
    phone_norm: str, customer_id: str, customer_name: str, store_id: str, otp: str
) -> bool:
    """Send the OTP as a TRANSACTIONAL message; True only when it was sent.

    An OTP is transactional, NOT promotional, so it MUST bypass the
    MEGAPHONE promotional DND window (9PM-9AM). We therefore call the raw
    provider send path in agents.providers DIRECTLY (no DND gate there).

    D91 / D141: THE one code-message sender (send_code_now) stores the row
    first with the code masked, as SENDING (never PENDING, so the MEGAPHONE
    drain can never send it a second time), then hands the real message to
    the provider and records its status (SENT / SIMULATED / FAILED). Not
    stored -> nothing is sent and the caller answers "The code could not be
    sent". The code is never stored or logged (PORTAL_OTP_DEBUG is the only
    test path that shows it).
    """
    message = (
        f"Your Better Vision verification code is {otp}. "
        f"It expires in {_OTP_TTL_SECONDS // 60} minutes. Do not share it with anyone."
    )
    try:
        from ..services.notification_service import send_code_now

        row = await send_code_now(
            code=otp,
            message=message,
            store_id=store_id or "",
            customer_id=customer_id,
            customer_phone=phone_norm,
            customer_name=customer_name or "",
            template_id="RX_PORTAL_OTP",
            channel="SMS",
            category="TRANSACTIONAL",
            triggered_by="portal_rx_otp",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] OTP send failed: %s", exc)
        return False
    return bool(row.get("delivered"))


def _generate_otp() -> str:
    """Cryptographically-random 6-digit code (000000-999999)."""
    return f"{secrets.randbelow(1_000_000):06d}"


@router.post("/rx/request-otp")
async def request_rx_otp(payload: RxOtpRequest, request: Request):
    """PUBLIC. Generate + send an OTP for Rx access.

    Returns the same generic success whether or not the phone maps to a
    real customer -- revealing "no such customer" leaks who is/isn't in the
    database. Rate-limited per phone. D91: when the code could not be stored
    or sent it answers 503 "The code could not be sent. Try again or ask the
    shop", never "has been sent".
    """
    phone_norm = _normalize_phone(payload.phone)
    # Generic envelope for a sent code and for an unknown number alike
    generic = {
        "ok": True,
        "message": "If this number is registered with us, a verification code has been sent.",
        "expires_in_seconds": _OTP_TTL_SECONDS,
    }

    if not phone_norm:
        # Don't even reveal "bad phone" beyond the generic message.
        return generic

    _check_rate("otp", phone_norm, _OTP_REQ_RATE_LIMIT, "verification code")

    try:
        db = _get_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] db unavailable for OTP request: %s", exc)
        db = None
    if db is None:
        # D91: nothing can be stored, for any number alike (no enumeration).
        raise HTTPException(status_code=503, detail=_OTP_NOT_SENT)

    # Look up the customer. find_by_mobile matches both `mobile` and `phone`
    # fields; we also try the normalized 91-prefixed and bare 10-digit forms.
    try:
        from ..dependencies import get_customer_repository

        cust_repo = get_customer_repository()
    except Exception:  # noqa: BLE001
        cust_repo = None
    if cust_repo is None:
        # D91: no lookup possible, for any number alike (no enumeration).
        raise HTTPException(status_code=503, detail=_OTP_NOT_SENT)

    # strict: a customers read that FAILS raises (the repository's default
    # reads a failure as "no such customer", which answered "a code has been
    # sent" during an outage, Codex 1419 R2-A). A genuine miss stays generic.
    customer = None
    try:
        for candidate in {phone_norm, phone_norm[-10:], payload.phone.strip()}:
            if not candidate:
                continue
            customer = cust_repo.find_by_mobile(candidate, strict=True)
            if customer:
                break
    except Exception as exc:  # noqa: BLE001
        # D91: the lookup is down, for any number alike (no enumeration).
        logger.warning("[PORTAL] customer lookup failed for OTP request: %s", exc)
        raise HTTPException(status_code=503, detail=_OTP_NOT_SENT)

    if not customer:
        # No such customer -- still return generic success (no enumeration).
        return generic

    otp = _generate_otp()
    try:
        _store_otp(
            db,
            phone_norm,
            customer.get("customer_id") or customer.get("id") or "",
            otp,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] OTP persist failed: %s", exc)
        raise HTTPException(status_code=503, detail=_OTP_NOT_SENT)

    if not await _send_otp_transactional(
        phone_norm,
        customer.get("customer_id") or "",
        customer.get("name") or "",
        customer.get("store_id") or customer.get("home_store_id") or "",
        otp,
    ):
        # D91: the code was not stored or not sent -- never "has been sent".
        raise HTTPException(status_code=503, detail=_OTP_NOT_SENT)

    # In explicit debug mode, echo the OTP so automated/local testing can
    # complete the flow without a live SMS gateway. Guarded behind an env
    # var that must NEVER be set in production.
    if _OTP_DEBUG:
        return {**generic, "debug_otp": otp}
    return generic


def _issue_view_token(customer_id: str) -> str:
    """Mint a short-lived signed JWT scoped to one customer_id, with a
    portal-specific audience so it can't be replayed against the main app."""
    now = _utcnow()
    payload = {
        "sub": customer_id,
        "customer_id": customer_id,
        "scope": "portal_rx",
        "aud": _VIEW_TOKEN_AUDIENCE,
        "iat": now,
        "exp": now + timedelta(minutes=_VIEW_TOKEN_TTL_MINUTES),
    }
    return jwt.encode(payload, _jwt_secret(), algorithm="HS256")


def _decode_view_token(token: str) -> Dict[str, Any]:
    """Decode + validate a portal view token. Raises 401 on any problem."""
    try:
        return jwt.decode(
            token,
            _jwt_secret(),
            algorithms=["HS256"],
            audience=_VIEW_TOKEN_AUDIENCE,
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=401, detail="Your access link has expired. Please verify again."
        )
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=401, detail="Invalid access token")


@router.post("/rx/verify-otp")
async def verify_rx_otp(payload: RxOtpVerify):
    """PUBLIC. Verify an OTP and, on success, issue a short-lived view token
    scoped to the customer. Locks the row out after too many wrong tries."""
    phone_norm = _normalize_phone(payload.phone)
    if not phone_norm:
        raise HTTPException(status_code=400, detail="A valid phone number is required")

    try:
        db = _get_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] db unavailable for OTP verify: %s", exc)
        db = None
    if db is None:
        raise HTTPException(
            status_code=503, detail="Verification is temporarily unavailable"
        )

    coll = db.get_collection("otp_codes")
    row = coll.find_one({"phone": phone_norm})
    if not row:
        raise HTTPException(
            status_code=400,
            detail="No verification code found. Please request a new one.",
        )

    # Expiry check (independent of attempts).
    expires_at = row.get("expires_at")
    if isinstance(expires_at, datetime):
        # Mongo may return naive datetimes; treat them as UTC.
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if _utcnow() > expires_at:
            try:
                coll.delete_many({"phone": phone_norm})
            except Exception:  # noqa: BLE001
                pass
            raise HTTPException(
                status_code=400,
                detail="Your verification code has expired. Please request a new one.",
            )

    # Attempt lockout.
    attempts = int(row.get("attempts", 0) or 0)
    max_attempts = int(row.get("max_attempts", _OTP_MAX_ATTEMPTS) or _OTP_MAX_ATTEMPTS)
    if attempts >= max_attempts:
        try:
            coll.delete_many({"phone": phone_norm})
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect attempts. Please request a new code.",
        )

    expected_hash = row.get("otp_hash")
    provided = "".join(c for c in (payload.otp or "") if c.isdigit())
    if not provided or _hash_otp(provided, phone_norm) != expected_hash:
        # Wrong code -> bump attempts. Report remaining tries so the customer
        # knows when they're about to be locked out.
        remaining = max_attempts - (attempts + 1)
        try:
            coll.update_one({"phone": phone_norm}, {"$inc": {"attempts": 1}})
        except Exception:  # noqa: BLE001
            pass
        if remaining <= 0:
            try:
                coll.delete_many({"phone": phone_norm})
            except Exception:  # noqa: BLE001
                pass
            raise HTTPException(
                status_code=429,
                detail="Too many incorrect attempts. Please request a new code.",
            )
        raise HTTPException(
            status_code=400,
            detail=f"Incorrect code. {remaining} attempt(s) remaining.",
        )

    # Success -> consume the OTP (single-use) and mint a view token.
    customer_id = row.get("customer_id") or ""
    try:
        coll.delete_many({"phone": phone_norm})
    except Exception:  # noqa: BLE001
        pass

    if not customer_id:
        raise HTTPException(
            status_code=400, detail="We couldn't match this code to a customer."
        )

    token = _issue_view_token(customer_id)
    return {
        "ok": True,
        "view_token": token,
        "token_type": "bearer",
        "expires_in": _VIEW_TOKEN_TTL_MINUTES * 60,
    }


# ---------------------------------------------------------------------------
# What a customer may see of ONE eye
# ---------------------------------------------------------------------------
# An ALLOWLIST of clinical keys, deliberately NOT a denylist of internal ones.
#
# The eye sub-document is written by a whole-model dump on the write side
# (routers/prescriptions.EyeData -> right_eye.model_dump()), so ANY field added
# to that model persists with no router change at all. Projecting the stored eye
# verbatim therefore publishes every future internal field to the patient's
# browser by default, and a denylist only ever catches the ones someone
# remembered to add. Listing what a customer MAY see makes the wrong thing
# impossible instead of merely caught.
#
# The field that proved it: `axis_source` ("COUNTER_ENTERED" -- this axis was
# typed at the shop counter rather than measured by a clinician). It was moved
# off `remarks` and off both printed Rx cards, but the verbatim projection here
# still shipped it to the OTP-gated customer endpoint, so a patient reading
# their own prescription received a machine-readable flag saying their
# astigmatic axis was a counter entry. That marker exists for the optician
# handling a remake dispute; it is not a patient disclosure.
#
# Add a key here ONLY when it is a clinical value that IS the customer's own
# data. Provenance, audit, workflow and internal ids never belong on this list.
_CUSTOMER_EYE_KEYS = frozenset(
    {
        # Canonical spectacle powers.
        "sph",
        "cyl",
        "axis",
        "add",
        "pd",
        "prism",
        "base",
        "acuity",
        "va",
        # Transitional aliases the 4-version finalize mirror writes
        # (prescriptions._EYE_KEY_ALIASES) -- an older doc may carry only these.
        "sphere",
        "cylinder",
        "addition",
        # Upper-case shapes the portal page also reads (RxPortalPage.eyeVal
        # falls back to key.toUpperCase()), kept so legacy rows still render.
        "SPH",
        "CYL",
        "AXIS",
        "ADD",
        "PD",
    }
)


def _safe_eye_view(eye: Any) -> Optional[Dict[str, Any]]:
    """Project ONE eye sub-document down to the clinical values a customer may
    see. Anything not on `_CUSTOMER_EYE_KEYS` is dropped, including fields that
    did not exist when this was written. A missing or malformed eye reads as
    None rather than leaking whatever shape was stored."""
    if not isinstance(eye, dict):
        return None
    return {k: v for k, v in eye.items() if k in _CUSTOMER_EYE_KEYS}


def _first_recorded(*values: Any) -> Any:
    """First value that was actually RECORDED, else None.

    Absence is tested EXPLICITLY -- None, or a string that is empty once
    trimmed. It is never a truthiness test, because a recorded 0 (a plano
    sphere, an eye with no astigmatism, no reading addition) is a real clinical
    finding and `x or y` throws it away. This mirrors the frontend rule in
    utils/rxPowerValue.ts; keep the two in step.
    """
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and value.strip() == "":
            continue
        return value
    return None


def _safe_prescription_view(
    rx: Dict[str, Any], customer: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Project a prescription to the read-only fields a customer should see.
    Keeps clinical values (SPH/CYL/AXIS/ADD) -- those ARE the customer's own
    data -- but drops internal optometrist IDs / audit columns.

    The EYES are projected key-by-key through `_safe_eye_view`, never handed
    over verbatim: see the note on `_CUSTOMER_EYE_KEYS`."""
    return {
        "prescription_id": rx.get("prescription_id") or rx.get("id"),
        "prescription_number": rx.get("prescription_number"),
        # L2-CLIN-F03: the shared reader rule (services/rx_print_values) -- a
        # clinical exam's Rx records its date as `test_date` and its binocular
        # PD as `ipd`, so reading one spelling each showed the patient
        # "Issued -" and no PD for an exam that recorded both.
        # Round 1: projected as the IST CALENDAR DAY ('YYYY-MM-DD'), never the
        # raw stored instant -- the page formatted '2026-11-13T20:30:00+00:00'
        # in the VIEWER's timezone, so one exam read 14 Nov in India and
        # 13 Nov in New York. None when no issue date was recorded.
        "prescription_date": rx_date_ymd(rx_issue_date_value(rx)) or None,
        # D71: one account holds the whole family's prescriptions; every card
        # names the member examined (shared rule, services.rx_patient -- never
        # the holder's name for a dependent; None when nobody can be named).
        "patient_name": rx_patient_identity(rx, customer).get("name"),
        "expiry_date": rx.get("expiry_date"),
        "type": rx.get("type") or rx.get("prescription_type"),
        "right_eye": _safe_eye_view(rx.get("right_eye") or rx.get("od")),
        "left_eye": _safe_eye_view(rx.get("left_eye") or rx.get("os")),
        "pd": rx_binocular_pd(rx),
        # PATIENT SAFETY: `or` is a truthiness test, and a recorded ADD of 0 is
        # falsy -- so a patient whose prescription says "no reading addition"
        # had that finding silently dropped and read a blank on their own Rx
        # page. A 0 is a RECORDED value here (`pd` above goes through the shared
        # present-value rule too). Fall through to
        # the alias only when the canonical key holds nothing at all.
        "add_power": _first_recorded(rx.get("add_power"), rx.get("add")),
        "notes": rx.get("remarks") or rx.get("notes"),
        "optometrist_name": rx.get("optometrist_name"),
        "store_name": rx.get("store_name"),
    }


@router.get("/rx")
async def get_my_prescriptions(request: Request):
    """OTP-GATED. Return the authenticated customer's prescriptions.

    Auth is the portal view token in the Authorization header
    (`Bearer <view_token>`), issued by /rx/verify-otp. The token is scoped to
    a single customer_id, so no other customer's data is reachable.
    """
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401, detail="Verification required to view prescriptions"
        )
    token = auth.split(" ", 1)[1].strip()
    claims = _decode_view_token(token)
    if claims.get("scope") != "portal_rx":
        raise HTTPException(status_code=401, detail="Invalid access token")
    customer_id = claims.get("customer_id") or claims.get("sub")
    if not customer_id:
        raise HTTPException(status_code=401, detail="Invalid access token")

    try:
        from ..dependencies import get_prescription_repository, get_customer_repository

        rx_repo = get_prescription_repository()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PORTAL] prescription repo unavailable: %s", exc)
        rx_repo = None

    # A missing store is NOT "you have no prescriptions": answer 503 so the
    # patient sees "try again", never a false empty list.
    if rx_repo is None:
        raise HTTPException(
            status_code=503, detail="Prescriptions are temporarily unavailable"
        )

    # PR-1430 review 2: the repositories' own reads swallow a native read
    # error into [] / None (a false empty list, unnamed cards). Strict reads:
    # any failure is 503 "try again". The account gives the greeting and each
    # card's member name (D71).
    from ..services.rx_patient import read_by_id_strict, read_rx_for_customer_strict

    _down = "Prescriptions are temporarily unavailable"
    rows = read_rx_for_customer_strict(rx_repo, customer_id, _down)
    try:
        cust_repo = get_customer_repository()
    except Exception:  # noqa: BLE001
        cust_repo = None
    cust = read_by_id_strict(cust_repo, customer_id, _down)
    first_name = (
        ((cust or {}).get("name") or "").strip().split(" ")[0] or None
    )
    prescriptions = [_safe_prescription_view(r, cust) for r in rows]

    return {
        "customer_id": customer_id,
        "customer_first_name": first_name,
        "prescriptions": prescriptions,
        "count": len(prescriptions),
    }
