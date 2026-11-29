"""
IMS 2.0 — Handoffs Router
==========================

A user-to-user file-handoff feature: any authenticated user uploads
an image / PDF (≤25 MB), assigns it to one or more recipients (Store
Manager / Accountant / Admin / SUPERADMIN), sets a 3-30 day TTL, and
the recipient sees it on their Hub. The recipient picks one of:

  approved · denied · accepted · received · reshared

plus an optional single-line comment.

Auto-deletion (TTL):
  - Mongo TTL index on `expires_at` removes the handoff doc.
  - The GridFS blob is NOT freed on TTL expiry: no sweep exists. Bytes are
    freed only by revoke / an abandoned forward (_release_file).

Reshare (per user direction):
  - Creates a NEW handoff doc with `parent_handoff_id` set + the SAME
    `expires_at` as the original, so the chain inherits the original
    TTL window. Resharing does not extend the deadline.

Post-reply UX:
  - The recipient hits one of the 5 response options. The card on
    their Hub then opens a "dismiss / keep / snooze" modal — the
    server tracks `dismissed`, `kept`, and `snooze_until` per recipient.
  - The Hub query filters out cards where dismissed=True OR
    snooze_until > now (until snooze expires).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from .auth import get_current_user, require_roles
from ..dependencies import (
    get_handoff_repository,
    get_user_repository,
    get_prescription_repository,
    get_audit_repository,
)
from ..utils.event_time import parse_event_utc
from ..services.file_store import (
    ANY_KIND,
    get_file_store,
    ALLOWED_MIME_TYPES,
    MAX_FILE_SIZE_BYTES,
)

router = APIRouter()
logger = logging.getLogger(__name__)


# ============================================================================
# Constants
# ============================================================================

# Roles eligible to be RECIPIENTS — per user direction. Senders may
# be anyone authenticated.
ELIGIBLE_RECIPIENT_ROLES = frozenset(
    {
        "STORE_MANAGER",
        "ACCOUNTANT",
        "ADMIN",
        "SUPERADMIN",
    }
)

# Allowed responses (must match frontend)
VALID_RESPONSES = frozenset(
    {
        "approved",
        "denied",
        "accepted",
        "received",
        "reshared",
    }
)

MIN_VALIDITY_DAYS = 3
MAX_VALIDITY_DAYS = 30

# F50 -- clinical->retail handover. The CLINICAL_RX handoff is minted by the
# clinical router's send-to-floor endpoint; these constants gate who may VIEW /
# ACKNOWLEDGE / MARK-SERVED it from the sales floor. Deliberately distinct from
# ELIGIBLE_RECIPIENT_ROLES (the general file-handoff recipient set) so the
# existing file-handoff flow is untouched -- SALES_STAFF / SALES_CASHIER can
# receive a CLINICAL_RX but NOT a general file handoff.
HANDOFF_TYPE_CLINICAL = "CLINICAL_RX"
_CLINICAL_INBOX_ROLES = frozenset(
    {
        "SALES_STAFF",
        "SALES_CASHIER",
        "STORE_MANAGER",
        "AREA_MANAGER",
        "ADMIN",
        "SUPERADMIN",
    }
)
# Acknowledge / mark-served are floor actions: the associate who is actually
# closing the sale. AREA_MANAGER / ADMIN see the inbox (oversight) but the
# act-on roles are the floor + their direct manager.
_CLINICAL_ACTION_ROLES = frozenset(
    {
        "SALES_STAFF",
        "SALES_CASHIER",
        "STORE_MANAGER",
        "SUPERADMIN",
    }
)


# ============================================================================
# Schemas
# ============================================================================


class HandoffResponseInput(BaseModel):
    response: str = Field(..., description="approved | denied | accepted | received")
    comment: Optional[str] = Field(None, max_length=200)

    @field_validator("response")
    @classmethod
    def _v_response(cls, v):
        v = (v or "").strip().lower()
        # Reshare goes through the dedicated /reshare endpoint
        allowed = VALID_RESPONSES - {"reshared"}
        if v not in allowed:
            raise ValueError(f"response must be one of {sorted(allowed)}")
        return v


class HandoffReshareInput(BaseModel):
    recipient_user_ids: List[str] = Field(..., min_length=1)
    comment: Optional[str] = Field(None, max_length=200)


class HandoffDismissInput(BaseModel):
    action: str = Field(..., description="dismiss | keep | snooze")
    snooze_minutes: Optional[int] = Field(
        None,
        ge=15,
        le=24 * 60 * 7,  # cap at 7 days
        description="Required if action=snooze. Minutes until card reappears.",
    )

    @field_validator("action")
    @classmethod
    def _v_action(cls, v):
        v = (v or "").strip().lower()
        if v not in {"dismiss", "keep", "snooze"}:
            raise ValueError("action must be dismiss | keep | snooze")
        return v


# ============================================================================
# Helpers
# ============================================================================


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _scrub(doc: Optional[Dict]) -> Optional[Dict]:
    if doc is None:
        return None
    doc.pop("_id", None)
    return doc


def _user_view(handoff: Dict, user_id: str) -> Dict:
    """Trim a handoff doc to the per-user inbox view: the recipient
    sub-doc for THIS user, alongside the public top-level fields."""
    base = _scrub(handoff) or {}
    my_recipient = next(
        (r for r in base.get("recipients", []) if r.get("user_id") == user_id),
        None,
    )
    return {
        "handoff_id": base.get("handoff_id"),
        "uploader_id": base.get("uploader_id"),
        "uploader_name": base.get("uploader_name"),
        "title": base.get("title"),
        "description": base.get("description"),
        "file": base.get("file"),
        "created_at": base.get("created_at"),
        "expires_at": base.get("expires_at"),
        "validity_days": base.get("validity_days"),
        "parent_handoff_id": base.get("parent_handoff_id"),
        "my_status": (my_recipient or {}).get("status", "pending"),
        "my_response": (my_recipient or {}).get("response"),
        "my_comment": (my_recipient or {}).get("comment"),
        "my_responded_at": (my_recipient or {}).get("responded_at"),
        "my_dismissed": (my_recipient or {}).get("dismissed", False),
        "my_kept": (my_recipient or {}).get("kept", False),
        "my_snooze_until": (my_recipient or {}).get("snooze_until"),
    }


def _is_visible_on_hub(my_recipient: Dict, now: datetime) -> bool:
    """Visibility rule for the Hub inbox: hide if dismissed=True (and
    not kept), and hide if snoozed."""
    if my_recipient.get("kept"):
        return True  # explicit keep overrides everything
    if my_recipient.get("dismissed"):
        return False
    # Audit R22: ordinary PyMongo hands snooze_until back NAIVE (UTC), and
    # comparing that with the aware `now` raised a TypeError that was
    # swallowed -- so every snoozed card stayed on the Hub. Read it as UTC.
    snooze_dt = parse_event_utc(my_recipient.get("snooze_until"))
    if snooze_dt is not None and snooze_dt > now:
        return False
    return True


def _resolve_recipients(recipient_ids: List[str], user_repo) -> List[Dict]:
    """Look up each user_id; skip missing or role-ineligible. Returns a
    list of {user_id, user_name, role} stubs ready to embed in the
    handoff doc."""
    out: List[Dict] = []
    if user_repo is None:
        return out
    seen = set()
    for uid in recipient_ids:
        if not uid or uid in seen:
            continue
        seen.add(uid)
        u = user_repo.find_by_id(uid)
        if not u:
            continue
        roles = u.get("roles") or []
        if not any(r in ELIGIBLE_RECIPIENT_ROLES for r in roles):
            # Recipient must hold one of the eligible roles
            continue
        out.append(
            {
                "user_id": uid,
                "user_name": u.get("name")
                or u.get("full_name")
                or u.get("username")
                or uid,
                "role": next(
                    (r for r in roles if r in ELIGIBLE_RECIPIENT_ROLES),
                    roles[0] if roles else "",
                ),
                "status": "pending",
                "response": None,
                "comment": None,
                "responded_at": None,
                "dismissed": False,
                "kept": False,
                "snooze_until": None,
            }
        )
    return out


# ============================================================================
# Endpoints
# ============================================================================


@router.post("", status_code=201)
@router.post("/", status_code=201, include_in_schema=False)
async def create_handoff(
    file: UploadFile = File(...),
    title: str = Form(..., min_length=2, max_length=120),
    description: Optional[str] = Form(None),
    recipient_ids: str = Form(..., description="JSON array of user_ids"),
    validity_days: int = Form(7),
    current_user: dict = Depends(get_current_user),
):
    """Upload a file + create a handoff doc assigned to one or more
    eligible recipients."""
    # Validate inputs up front so the user gets clean 422s
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")
    mime = (file.content_type or "").lower()
    if mime not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"File type '{mime}' not allowed. Accepted: {sorted(ALLOWED_MIME_TYPES)}",
        )
    if validity_days < MIN_VALIDITY_DAYS or validity_days > MAX_VALIDITY_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"validity_days must be between {MIN_VALIDITY_DAYS} and {MAX_VALIDITY_DAYS}",
        )
    try:
        recipient_id_list = json.loads(recipient_ids)
        if not isinstance(recipient_id_list, list) or not recipient_id_list:
            raise ValueError
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="recipient_ids must be a non-empty JSON array of user_id strings",
        )

    # Read the file payload + size-check before persisting anything
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB cap",
        )

    handoff_repo = get_handoff_repository()
    if handoff_repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    # Resolve recipients via the user repository (validates each id +
    # skips role-ineligible users).
    user_repo = get_user_repository()
    recipients = _resolve_recipients(recipient_id_list, user_repo)
    if not recipients:
        raise HTTPException(
            status_code=400,
            detail="No eligible recipients (must hold STORE_MANAGER / ACCOUNTANT / ADMIN / SUPERADMIN)",
        )

    handoff_id = str(uuid.uuid4())

    # Persist file blob first; if that fails we don't write the doc.
    fs = get_file_store()
    if fs is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")
    file_id = fs.put(
        content=content,
        filename=file.filename,
        mime_type=mime,
        metadata={"handoff_id": handoff_id, "uploader_id": current_user.get("user_id")},
    )
    if not file_id:
        raise HTTPException(status_code=500, detail="File store write failed")

    now = _now()
    expires_at = now + timedelta(days=validity_days)
    doc = {
        "handoff_id": handoff_id,
        "uploader_id": current_user.get("user_id"),
        "uploader_name": current_user.get("name") or current_user.get("username", ""),
        "title": title.strip(),
        "description": (description or "").strip() or None,
        "file": {
            "file_id": file_id,
            "filename": file.filename,
            "mime_type": mime,
            "size_bytes": len(content),
        },
        "recipients": recipients,
        "created_at": now,
        "expires_at": expires_at,
        "validity_days": validity_days,
        "parent_handoff_id": None,
    }

    saved = handoff_repo.create(doc)
    if saved is None:
        # Best-effort cleanup of the orphaned blob
        try:
            fs.delete(file_id)
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="Failed to persist handoff")

    return _scrub(saved)


def _read_rows(read) -> List[Dict]:
    """A list read that cannot be done is 503, never a false empty list."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Handoffs are unavailable right now")
    try:
        return read(repo)
    except Exception:
        logger.exception("[HANDOFF] list read failed")
        raise HTTPException(status_code=503, detail="Handoffs are unavailable right now")


@router.get("/inbox")
async def list_inbox(current_user: dict = Depends(get_current_user)):
    """Return handoffs visible on THIS user's Hub (pending or kept,
    not dismissed, not currently snoozed)."""
    uid = current_user.get("user_id")
    rows = _read_rows(lambda repo: repo.find_inbox_for_user(uid))
    now = _now()
    visible: List[Dict] = []
    for h in rows:
        my_r = next(
            (r for r in h.get("recipients", []) if r.get("user_id") == uid),
            None,
        )
        if my_r is None:
            continue
        if not _is_visible_on_hub(my_r, now):
            continue
        visible.append(_user_view(h, uid))
    return {"handoffs": visible, "total": len(visible)}


@router.get("/sent")
async def list_sent(current_user: dict = Depends(get_current_user)):
    """List handoffs uploaded by the current user."""
    rows = _read_rows(lambda repo: repo.find_sent_by_user(current_user.get("user_id")))
    return {"handoffs": [_scrub(r) for r in rows], "total": len(rows)}


@router.get("/clinical-inbox")
async def list_clinical_inbox(
    current_user: dict = Depends(require_roles(*sorted(_CLINICAL_INBOX_ROLES))),
):
    """Store-scoped CLINICAL_RX inbox for the sales floor (F50).

    Returns only CLINICAL_RX handoffs where the caller is a recipient, that have
    not expired (the send endpoint sets expires_at = now + 8h; the TTL index
    eventually deletes them, this filter hides them immediately on expiry), and
    that the caller has not dismissed / snoozed. Each card carries a live Rx
    summary. NO file, NO outbound message -- the bell is the only channel.

    MUST be registered before GET /{handoff_id} so the literal path wins over the
    {handoff_id} param (FastAPI matches in registration order)."""
    uid = current_user.get("user_id")
    rows = _read_rows(
        lambda repo: repo.find_inbox_for_user(uid, handoff_type=HANDOFF_TYPE_CLINICAL)
    )
    now = _now()
    visible: List[Dict] = []
    for h in rows:
        # Expiry guard (immediate hide; TTL index does the eventual delete).
        # pymongo (no tz_aware) returns NAIVE datetimes from Mongo, but _now() is
        # aware UTC -- comparing them raises TypeError (500 on every real inbox row).
        # Normalize the stored value to aware UTC before comparing.
        exp = h.get("expires_at")
        if isinstance(exp, datetime):
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= now:
                continue
        my_r = next(
            (r for r in h.get("recipients", []) if r.get("user_id") == uid),
            None,
        )
        if my_r is None:
            continue
        if not _is_visible_on_hub(my_r, now):
            continue
        visible.append(_clinical_view(h, uid))
    return {"handoffs": visible, "total": len(visible)}


@router.get("/{handoff_id}")
async def get_handoff(
    handoff_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Fetch a single handoff doc. Permission: uploader, any recipient,
    or SUPERADMIN."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    uid = current_user.get("user_id")
    roles = current_user.get("roles") or []
    is_uploader = handoff.get("uploader_id") == uid
    is_recipient = any(r.get("user_id") == uid for r in handoff.get("recipients", []))
    is_super = "SUPERADMIN" in roles
    if not (is_uploader or is_recipient or is_super):
        raise HTTPException(
            status_code=403, detail="Not authorised to view this handoff"
        )

    return _scrub(handoff)


@router.get("/{handoff_id}/file")
async def download_handoff_file(
    handoff_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Stream the underlying file. Same permission gate as GET."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    uid = current_user.get("user_id")
    roles = current_user.get("roles") or []
    is_uploader = handoff.get("uploader_id") == uid
    is_recipient = any(r.get("user_id") == uid for r in handoff.get("recipients", []))
    is_super = "SUPERADMIN" in roles
    if not (is_uploader or is_recipient or is_super):
        raise HTTPException(status_code=403, detail="Not authorised to view this file")

    file_meta = handoff.get("file") or {}
    file_id = file_meta.get("file_id")
    if not file_id:
        raise HTTPException(status_code=404, detail="File reference missing")

    fs = get_file_store()
    if fs is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")
    # ANY_KIND is deliberate: file_id is not from the request -- it was
    # minted by fs.put() at upload and read back off the handoff after the
    # uploader/recipient check, so the record IS the authorisation.
    blob = fs.get(file_id, require_kind=ANY_KIND)
    if blob is None:
        raise HTTPException(status_code=404, detail="File no longer available")

    content, filename, mime_type = blob
    return Response(
        content=content,
        media_type=mime_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, max-age=300",
        },
    )


@router.post("/{handoff_id}/respond")
async def respond_handoff(
    handoff_id: str,
    payload: HandoffResponseInput,
    current_user: dict = Depends(get_current_user),
):
    """Recipient submits one of the canonical responses + optional
    single-line comment. Once submitted the response is final."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    uid = current_user.get("user_id")
    my_r = next(
        (r for r in handoff.get("recipients", []) if r.get("user_id") == uid), None
    )
    if my_r is None:
        raise HTTPException(
            status_code=403, detail="You are not a recipient of this handoff"
        )
    if my_r.get("status") == "responded":
        raise HTTPException(
            status_code=409,
            detail=f"Already responded ({my_r.get('response')}); cannot change",
        )

    updates = {
        "status": "responded",
        "response": payload.response,
        "comment": (payload.comment or "").strip() or None,
        "responded_at": _now(),
    }
    ok = repo.update_recipient(handoff_id, uid, updates)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to record response")

    fresh = repo.find_by_id(handoff_id)
    return _user_view(fresh or handoff, uid)


@router.post("/{handoff_id}/reshare", status_code=201)
async def reshare_handoff(
    handoff_id: str,
    payload: HandoffReshareInput,
    current_user: dict = Depends(get_current_user),
):
    """Forward a handoff to new recipients. Creates a NEW handoff doc
    pointing at the SAME GridFS file_id (no duplication of bytes), with
    `parent_handoff_id` linking back to the original. The original
    recipient's status is marked `responded` with response='reshared'.

    Per user direction: TTL stays anchored to the ORIGINAL upload
    date — `expires_at` is copied verbatim from the parent. A reshare
    can never extend the deadline.
    """
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    parent = repo.find_by_id(handoff_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    uid = current_user.get("user_id")
    my_r = next(
        (r for r in parent.get("recipients", []) if r.get("user_id") == uid), None
    )
    if my_r is None:
        raise HTTPException(
            status_code=403, detail="Only a recipient can reshare a handoff"
        )

    # Resolve the new recipients (must hold an eligible role)
    user_repo = get_user_repository()
    new_recipients = _resolve_recipients(payload.recipient_user_ids, user_repo)
    if not new_recipients:
        raise HTTPException(status_code=400, detail="No eligible recipients in reshare")

    new_handoff_id = str(uuid.uuid4())
    parent_file = parent.get("file") or {}
    parent_expires = parent.get("expires_at") or _now() + timedelta(
        days=MIN_VALIDITY_DAYS
    )

    new_doc = {
        "handoff_id": new_handoff_id,
        "uploader_id": uid,
        "uploader_name": current_user.get("name") or current_user.get("username", ""),
        "title": parent.get("title"),
        "description": ((payload.comment or "").strip() or parent.get("description")),
        "file": parent_file,  # same GridFS reference — no duplication
        "recipients": new_recipients,
        "created_at": _now(),
        "expires_at": parent_expires,
        "validity_days": parent.get("validity_days"),
        "parent_handoff_id": parent.get("handoff_id"),
    }
    file_id = parent_file.get("file_id")

    # Insert the child FIRST as an unfinished forward (D99: stored where no
    # handoff query, old or new, can see it), so any revoke that runs after our
    # commit below sees it as a reference and keeps the bytes.
    try:
        repo.create_pending_forward(new_doc)
    except Exception:
        # The insert may still have landed (lost reply): take it back.
        logger.exception("[HANDOFF] reshare pending insert failed")
        _abandon_forward(repo, new_handoff_id, file_id)
        raise HTTPException(
            status_code=500, detail="Failed to persist reshared handoff"
        )
    # Commit: one write on the parent row proves it is still live. Revoke
    # deletes that row, so either we commit first (its reference check will see
    # our child) or the parent is gone and we take the child back. Never a 201
    # for a copy whose file may be gone.
    try:
        committed = repo.commit_reshare(handoff_id)
    except Exception:
        _abandon_forward(repo, new_handoff_id, file_id)
        raise HTTPException(
            status_code=503,
            detail="Could not confirm the forward; nothing was forwarded. Try again.",
        )
    if not committed:
        _abandon_forward(repo, new_handoff_id, file_id)
        raise HTTPException(
            status_code=409,
            detail="The sender withdrew this handoff while you were forwarding it; nothing was forwarded",
        )
    if not _publish_forward(repo, new_handoff_id):
        # Committed, so its bytes are safe either way. The copy is most likely
        # still pending (invisible, removed by the TTL index) and the card stays
        # on this recipient's desk, so trying again is safe: at worst the
        # recipient gets the same file twice. No screen lists Sent handoffs.
        raise HTTPException(
            status_code=503,
            detail="Could not confirm the forward; it may not have gone through. Please try again.",
        )
    saved = new_doc

    # Mark the parent recipient's record as 'reshared'
    repo.update_recipient(
        handoff_id,
        uid,
        {
            "status": "responded",
            "response": "reshared",
            "comment": (payload.comment or "").strip() or None,
            "responded_at": _now(),
        },
    )

    return _scrub(saved)


@router.post("/{handoff_id}/dismiss")
async def dismiss_handoff(
    handoff_id: str,
    payload: HandoffDismissInput,
    current_user: dict = Depends(get_current_user),
):
    """Recipient's per-card visibility action: dismiss / keep / snooze.
    Mutates only the calling recipient's sub-doc."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    uid = current_user.get("user_id")
    my_r = next(
        (r for r in handoff.get("recipients", []) if r.get("user_id") == uid), None
    )
    if my_r is None:
        raise HTTPException(
            status_code=403, detail="You are not a recipient of this handoff"
        )

    if payload.action == "dismiss":
        updates = {"dismissed": True, "kept": False, "snooze_until": None}
    elif payload.action == "keep":
        updates = {"kept": True, "dismissed": False, "snooze_until": None}
    else:  # snooze
        if not payload.snooze_minutes:
            raise HTTPException(
                status_code=400, detail="snooze_minutes required for action=snooze"
            )
        snooze_until = _now() + timedelta(minutes=payload.snooze_minutes)
        updates = {"snooze_until": snooze_until, "dismissed": False, "kept": False}

    ok = repo.update_recipient(handoff_id, uid, updates)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to update handoff")
    fresh = repo.find_by_id(handoff_id)
    return _user_view(fresh or handoff, uid)


@router.delete("/{handoff_id}")
async def revoke_handoff(
    handoff_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Uploader can revoke a handoff before TTL. Best-effort GridFS
    cleanup happens here too (no sweep exists; bytes it cannot free stay)."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    uid = current_user.get("user_id")
    roles = current_user.get("roles") or []
    is_uploader = handoff.get("uploader_id") == uid
    is_super = "SUPERADMIN" in roles
    if not (is_uploader or is_super):
        raise HTTPException(
            status_code=403, detail="Only the uploader can revoke a handoff"
        )

    file_id = (handoff.get("file") or {}).get("file_id")
    repo.delete(handoff_id)
    _release_file(repo, file_id)
    return {"deleted": True, "handoff_id": handoff_id}


def _abandon_forward(repo, child_id: str, file_id: Optional[str]) -> None:
    """Take back a reshare child that was never committed. It is still pending,
    so even if this delete fails the row stays invisible to every route (the
    TTL index removes the row; its bytes are then never freed, storage only);
    its bytes are freed here only when nothing uses them."""
    try:
        repo.discard_pending_forward(child_id)
    except Exception:
        logger.exception("[HANDOFF] could not take back pending forward %s", child_id)
        return
    _release_file(repo, file_id)


def _publish_forward(repo, child_id: str) -> bool:
    """Flip a committed child to live; on an unclear driver reply read back
    the real state. Two tries."""
    for _ in range(2):
        try:
            if repo.publish_reshare(child_id):
                return True
        except Exception:
            pass
        try:
            if repo.find_raw(child_id) is not None:
                return True
        except Exception:
            pass
    return False


def _release_file(repo, file_id: Optional[str]) -> None:
    """Free a handoff's bytes once no handoff uses them (audit R23). A
    reshare points its child at the SAME blob, so revoking one handoff never
    breaks the original's (or a forwarded) copy. Runs only AFTER the handoff
    doc is deleted. Safe against in-flight forwards (D47): a forward inserts
    its pending child BEFORE committing on its live parent, so a zero count
    here means every handoff using this file is already gone and any later
    forward's commit fails; a pending child is counted too. A failed check
    keeps the bytes (storage only; no sweep frees them later)."""
    if not file_id:
        return
    try:
        if repo.file_still_referenced(file_id):
            return
    except Exception:
        return
    fs = get_file_store()
    if fs is not None:
        try:
            fs.delete(file_id)
        except Exception:
            pass


# ============================================================================
# F50 — Clinical->retail handover (CLINICAL_RX)
# ============================================================================
# The CLINICAL_RX handoff doc is MINTED by the clinical router
# (POST /clinical/tests/{id}/send-to-floor). These endpoints are the sales-floor
# side: read the inbox, acknowledge (first-seen), and mark-served (logs the 50/50
# conversion credit per DECISIONS sec 3). NO outbound message is sent anywhere --
# the only delivery channel is the in-app bell (notifications collection) written
# by the send endpoint. The comms channel is dark (WhatsApp disabled by Meta).


def _audit_handover(action: str, handoff: Dict, current_user: dict, detail: Dict) -> None:
    """Best-effort domain audit for a CLINICAL_RX action. FAIL-SOFT: any audit
    failure is swallowed so it can never undo / 500 the handover action. Uses the
    AuditRepository.create facade (never append_audit_entry)."""
    try:
        repo = get_audit_repository()
        if repo is None:
            return
        repo.create(
            {
                "action": action,
                "entity_type": "handoff",
                "entity_id": handoff.get("handoff_id"),
                "store_id": handoff.get("store_id"),
                "user_id": current_user.get("user_id"),
                "user_name": current_user.get("full_name")
                or current_user.get("username"),
                "timestamp": datetime.utcnow(),
                "severity": "INFO",
                "source": "domain",
                "detail": detail or {},
            }
        )
    except Exception:  # noqa: BLE001 — audit must never break the action
        pass


def _rx_summary(prescription_id: Optional[str]) -> Optional[Dict]:
    """Live-read the linked prescription and return a small Rx summary for the
    inbox card. The handover stores only the prescription_id (never a copy), so
    the card always reflects the current Rx. Fail-soft: a missing Rx / DB down
    returns None and the card simply omits the summary."""
    if not prescription_id:
        return None
    try:
        rx_repo = get_prescription_repository()
        if rx_repo is None:
            return None
        rx = rx_repo.find_by_id(prescription_id)
        if not rx:
            return None
        return {
            "right_eye": rx.get("right_eye"),
            "left_eye": rx.get("left_eye"),
            "expiry_date": rx.get("expiry_date"),
            "lens_recommendation": rx.get("lens_recommendation"),
            "prescription_number": rx.get("prescription_number"),
        }
    except Exception:  # noqa: BLE001
        return None


def _clinical_view(handoff: Dict, user_id: str) -> Dict:
    """Per-recipient inbox view of a CLINICAL_RX handoff. Enriched with the live
    Rx summary; recipient-private file/blob fields are absent (CLINICAL_RX has
    no file)."""
    base = _scrub(handoff) or {}
    my_recipient = next(
        (r for r in base.get("recipients", []) if r.get("user_id") == user_id),
        None,
    )
    return {
        "handoff_id": base.get("handoff_id"),
        "handoff_type": base.get("handoff_type"),
        "title": base.get("title"),
        "clinical_summary": base.get("clinical_summary"),
        "description": base.get("description"),
        "optometrist_id": base.get("optometrist_id"),
        "optometrist_name": base.get("optometrist_name"),
        "patient_name": base.get("patient_name"),
        "customer_id": base.get("customer_id"),
        "patient_id": base.get("patient_id"),
        "prescription_id": base.get("prescription_id"),
        "eye_test_id": base.get("eye_test_id"),
        "store_id": base.get("store_id"),
        "product_recommendations": base.get("product_recommendations") or [],
        "created_at": base.get("created_at"),
        "expires_at": base.get("expires_at"),
        "acknowledged_by": base.get("acknowledged_by"),
        "acknowledged_at": base.get("acknowledged_at"),
        "mark_served": bool(base.get("mark_served")),
        "served_by": base.get("served_by"),
        "served_at": base.get("served_at"),
        "rx_summary": _rx_summary(base.get("prescription_id")),
        "my_status": (my_recipient or {}).get("status", "pending"),
        "my_dismissed": (my_recipient or {}).get("dismissed", False),
        "my_kept": (my_recipient or {}).get("kept", False),
        "my_snooze_until": (my_recipient or {}).get("snooze_until"),
    }


def _is_recipient(handoff: Dict, user_id: str) -> bool:
    return any(
        r.get("user_id") == user_id for r in (handoff.get("recipients") or [])
    )


@router.patch("/{handoff_id}/acknowledge")
async def acknowledge_clinical_handover(
    handoff_id: str,
    current_user: dict = Depends(require_roles(*sorted(_CLINICAL_ACTION_ROLES))),
):
    """Sales associate acknowledges a CLINICAL_RX handover (first-seen).

    Idempotent: the first caller to acknowledge stamps acknowledged_by/at
    (guarded atomic find_one_and_update); a second acknowledge returns 200
    without overwriting the original. NO send -- in-app only."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    if handoff.get("handoff_type") != HANDOFF_TYPE_CLINICAL:
        raise HTTPException(status_code=404, detail="Not a clinical handover")

    uid = current_user.get("user_id")
    if not _is_recipient(handoff, uid):
        raise HTTPException(
            status_code=403, detail="You are not a recipient of this handover"
        )

    already = handoff.get("acknowledged_by")
    if not already:
        claimed = repo.acknowledge_clinical(handoff_id, uid)
        if claimed:
            # Also reflect on the caller's recipient sub-doc + audit.
            repo.update_recipient(
                handoff_id,
                uid,
                {"status": "responded", "response": "accepted", "responded_at": _now()},
            )
            _audit_handover(
                "CLINICAL_HANDOVER_ACKNOWLEDGED",
                handoff,
                current_user,
                {"acknowledged_by": uid, "eye_test_id": handoff.get("eye_test_id")},
            )

    fresh = repo.find_by_id(handoff_id) or handoff
    return {
        "ok": True,
        "handoff_id": handoff_id,
        "acknowledged_by": fresh.get("acknowledged_by"),
        "acknowledged_at": fresh.get("acknowledged_at"),
    }


@router.patch("/{handoff_id}/mark-served")
async def mark_served_clinical_handover(
    handoff_id: str,
    current_user: dict = Depends(require_roles(*sorted(_CLINICAL_ACTION_ROLES))),
):
    """Sales associate marks a CLINICAL_RX handover Served (manual, post-sale).

    Records the conversion-credit split 50/50 between the sending optometrist
    and the serving associate (DECISIONS sec 3) into the audit detail -- the SC
    incentive engine consumes it later, so no credit is lost. A second
    mark-served returns 409 (the guarded atomic write only flips it once, so the
    credit can never be double-counted). NO send."""
    repo = get_handoff_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")
    handoff = repo.find_by_id(handoff_id)
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    if handoff.get("handoff_type") != HANDOFF_TYPE_CLINICAL:
        raise HTTPException(status_code=404, detail="Not a clinical handover")

    uid = current_user.get("user_id")
    if not _is_recipient(handoff, uid):
        raise HTTPException(
            status_code=403, detail="You are not a recipient of this handover"
        )

    if handoff.get("mark_served"):
        raise HTTPException(status_code=409, detail="Already marked served")

    flipped = repo.mark_served_clinical(handoff_id, uid)
    if not flipped:
        # Lost the race to a concurrent mark-served — treat as already-served.
        raise HTTPException(status_code=409, detail="Already marked served")

    now = _now()
    optometrist_id = handoff.get("optometrist_id")
    _audit_handover(
        "CLINICAL_HANDOVER_SERVED",
        handoff,
        current_user,
        {
            "optometrist_id": optometrist_id,
            "served_by": uid,
            "eye_test_id": handoff.get("eye_test_id"),
            "prescription_id": handoff.get("prescription_id"),
            # DECISIONS sec 3: handover conversion credit split 50/50 between the
            # sending (logging) associate/optometrist and the closing associate.
            "conversion_credit": "50_50_split",
            "credit_split": {
                "optometrist_id": optometrist_id,
                "optometrist_share": 0.5,
                "served_by": uid,
                "served_by_share": 0.5,
            },
        },
    )
    return {"ok": True, "handoff_id": handoff_id, "served_by": uid, "served_at": now}


@router.get("/eligible-recipients/list")
async def list_eligible_recipients(
    q: Optional[str] = Query(None, description="Search by name or username"),
    current_user: dict = Depends(get_current_user),
):
    """Return the universe of users this caller can SEND to: anyone
    holding STORE_MANAGER / ACCOUNTANT / ADMIN / SUPERADMIN. Optional
    name/username substring filter."""
    user_repo = get_user_repository()
    if user_repo is None:
        return {"recipients": [], "total": 0}
    needle = (q or "").strip().lower()
    out: List[Dict[str, Any]] = []
    try:
        # Pull all users; filter in-Python (eligible-role population is small).
        users = user_repo.find_many({}, limit=500) or []
    except Exception:
        users = []
    for u in users:
        roles = u.get("roles") or []
        if not any(r in ELIGIBLE_RECIPIENT_ROLES for r in roles):
            continue
        # Don't suggest yourself
        if u.get("user_id") == current_user.get("user_id"):
            continue
        name = (u.get("name") or u.get("full_name") or "").strip()
        username = (u.get("username") or "").strip()
        if needle and needle not in name.lower() and needle not in username.lower():
            continue
        out.append(
            {
                "user_id": u.get("user_id"),
                "name": name or username,
                "username": username,
                "role": next(
                    (r for r in roles if r in ELIGIBLE_RECIPIENT_ROLES), roles[0]
                ),
            }
        )
    out.sort(key=lambda r: (r["role"], r["name"]))
    return {"recipients": out, "total": len(out)}
