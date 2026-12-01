"""Prescription A5 print card + redo tracking.

Moved verbatim out of the 3,158-line api/routers/clinical.py (Wave 6
package split): no path, method, dependency, status code, response_model,
default or validation was changed.
"""

from api.utils.event_time import utc_event_iso

from fastapi import HTTPException, Depends, Header, Path
from fastapi.responses import HTMLResponse
from typing import Optional
from datetime import datetime
from html import escape as _html_escape
import uuid
from ..auth import require_roles
from ...dependencies import (
    can_access_store_scoped,
    get_prescription_repository,
    get_store_repository,
)
from ...services.rx_print_values import (
    is_absent_rx_value,
    format_axis_value,
    format_rx_value,
    rx_binocular_pd,
    RX_DATE_NOT_RECORDED,
    rx_date_ymd,
    rx_issue_date_value,
    rx_text_or,
)
from ...services.rx_patient import load_rx_patient, read_by_id_strict, rx_patient_identity
from ._shared import _REDO_ROLES, require_rx_read, router
from .models import RedoCreate


# ============================================================================
# PRESCRIPTION PRINT (A5 card) + REDO TRACKING
# ============================================================================


def _eye_block(rx: dict, key: str) -> dict:
    """Normalise a per-eye block. Prescriptions store eyes under several shapes:
    right_eye/left_eye with sph/cyl/axis/add (the auto-created Rx in
    complete_test) or sphere/cylinder. Return a dict of raw values; rendering
    is left to format_rx_value / format_axis_value."""
    eye = rx.get(key) or {}
    if not isinstance(eye, dict):
        eye = {}
    return {
        "sph": eye.get("sph", eye.get("sphere")),
        "cyl": eye.get("cyl", eye.get("cylinder")),
        "axis": eye.get("axis"),
        "add": eye.get("add"),
        "pd": eye.get("pd"),
    }


def _rx_date(rx: dict) -> str:
    """The recorded issue date printed on the Rx card, as its IST calendar day.

    The SHARED rule (services.rx_print_values): prescription_date, else the
    exam's test_date, shifted onto the IST day when stored as an instant
    (BUG-104). L2-CLIN-F02 round 1: this door used to fall back to created_at
    -- when the ROW was written, not a date a clinician recorded -- so an
    undated legacy Rx printed '01 Nov 2026' here while the canonical print and
    the portal showed no date. Unknown stays unknown, on every door.
    """
    ymd = rx_date_ymd(rx_issue_date_value(rx))
    if not ymd:
        return RX_DATE_NOT_RECORDED
    try:
        return datetime.strptime(ymd, "%Y-%m-%d").strftime("%d %b %Y")
    except ValueError:
        return ymd


def _build_rx_card_html(
    rx: dict, store: Optional[dict], patient: Optional[dict] = None
) -> str:
    """Build a self-contained, printable A5 Rx card (no external assets).

    PURE-ish: depends only on its dict args, so it renders deterministically
    for a given prescription + store + resolved patient. All dynamic text is
    HTML-escaped. `patient` is services.rx_patient's identity (the route loads
    the account); without it only the Rx's embedded fields are used.
    """
    store = store or {}

    def esc(v) -> str:
        return _html_escape("" if v is None else str(v))

    clinic_name = (
        store.get("store_name")
        or store.get("storeName")
        or store.get("name")
        or "Eye Clinic"
    )
    addr_parts = [
        store.get("address"),
        store.get("city"),
        store.get("state"),
        store.get("pincode"),
    ]
    clinic_addr = ", ".join(str(p) for p in addr_parts if p)
    clinic_phone = store.get("phone") or store.get("contact_number") or ""
    clinic_gstin = store.get("gstin") or ""

    # L2-CLIN-F02: the examined person (dependent or holder) from ONE shared
    # rule -- never a generic "Patient", never the holder for a dependent.
    if patient is None:
        patient = rx_patient_identity(rx, None)
    patient_name = rx_text_or(patient.get("name"), "Not recorded")
    age = rx.get("patient_age", rx.get("age"))
    phone = patient.get("phone")
    optometrist = rx.get("optometrist_name") or rx.get("optometristName") or ""
    rx_number = rx.get("prescription_number") or rx.get("prescription_id") or ""
    rx_date = _rx_date(rx)

    od = _eye_block(rx, "right_eye")
    os_ = _eye_block(rx, "left_eye")

    # L2-CLIN-F02: the per-eye MONOCULAR PDs and the BINOCULAR IPD are
    # different measurements and print separately. This card used to collapse
    # them into one "PD" (top-level pd, else right-eye pd, else left-eye pd), so
    # an Rx with OD 31 / OS 32.5 / IPD 63.5 printed "PD: 31 mm" -- one eye's
    # number as if it were the whole -- and the clinical exam's `ipd` was never
    # read at all. A missing value stays missing (a dash in its own cell); it is
    # never filled from the other measurement. A recorded 0 is still printed.
    ipd = rx_binocular_pd(rx)
    pd_str = "" if is_absent_rx_value(ipd) else str(ipd)

    def row(label: str, eye: dict) -> str:
        return (
            "<tr>"
            f"<td class='eye'>{esc(label)}</td>"
            f"<td>{esc(format_rx_value(eye['sph']))}</td>"
            f"<td>{esc(format_rx_value(eye['cyl']))}</td>"
            f"<td>{esc(format_axis_value(eye['axis']))}</td>"
            f"<td>{esc(format_rx_value(eye['add']))}</td>"
            f"<td>{esc(rx_text_or(eye['pd']))}</td>"
            "</tr>"
        )

    # Optional meta lines built only when present.
    age_html = f"<span><b>Age:</b> {esc(age)}</span>" if age not in (None, "") else ""
    phone_html = (
        f"<span><b>Phone:</b> {esc(phone)}</span>" if phone not in (None, "") else ""
    )
    # `if pd_str` would be a truthiness test again; "0" is truthy so it happens
    # to work, but the explicit form is the one that stays correct.
    pd_html = (
        f"<div class='pd'><b>IPD (binocular):</b> {esc(pd_str)} mm</div>"
        if pd_str != ""
        else ""
    )
    gstin_html = (
        f"<div class='clinic-gstin'>GSTIN: {esc(clinic_gstin)}</div>"
        if clinic_gstin
        else ""
    )
    addr_html = (
        f"<div class='clinic-addr'>{esc(clinic_addr)}</div>" if clinic_addr else ""
    )
    phone_line_html = (
        f"<div class='clinic-phone'>Ph: {esc(clinic_phone)}</div>"
        if clinic_phone
        else ""
    )
    rxno_html = (
        f"<span class='rx-no'>Rx No: {esc(rx_number)}</span>" if rx_number else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Prescription {esc(rx_number)}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    font-family: Arial, Helvetica, sans-serif;
    color: #111827;
    margin: 0;
    background: #f3f4f6;
  }}
  .card {{
    width: 148mm;
    min-height: 210mm;
    margin: 8mm auto;
    padding: 12mm;
    background: #ffffff;
    border: 1px solid #e5e7eb;
  }}
  .clinic {{ text-align: center; border-bottom: 2px solid #111827; padding-bottom: 6px; }}
  .clinic-name {{ font-size: 18px; font-weight: bold; }}
  .clinic-addr, .clinic-phone, .clinic-gstin {{ font-size: 11px; color: #4b5563; }}
  .doc-title {{
    text-align: center; font-size: 13px; font-weight: bold;
    letter-spacing: 2px; margin: 10px 0 6px;
  }}
  .meta {{ display: flex; flex-wrap: wrap; gap: 4px 18px; font-size: 12px; margin-bottom: 4px; }}
  .meta-row {{ display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 8px; }}
  table.rx {{ width: 100%; border-collapse: collapse; margin: 10px 0; }}
  table.rx th, table.rx td {{
    border: 1px solid #9ca3af; padding: 6px 4px; text-align: center; font-size: 13px;
  }}
  table.rx th {{ background: #f9fafb; font-size: 11px; }}
  table.rx td.eye {{ text-align: left; font-weight: bold; }}
  .pd {{ font-size: 12px; margin: 6px 0; }}
  .footer {{ margin-top: 18mm; display: flex; justify-content: space-between; align-items: flex-end; }}
  .sign {{ text-align: center; font-size: 11px; }}
  .sign .line {{ border-top: 1px solid #111827; width: 48mm; margin-bottom: 2px; }}
  .rx-no {{ color: #6b7280; }}
  @media print {{
    @page {{ size: A5; margin: 0; }}
    body {{ background: #ffffff; }}
    .card {{ margin: 0; border: none; }}
  }}
</style>
</head>
<body onload="window.print()">
  <div class="card">
    <div class="clinic">
      <div class="clinic-name">{esc(clinic_name)}</div>
      {addr_html}
      {phone_line_html}
      {gstin_html}
    </div>
    <div class="doc-title">PRESCRIPTION</div>
    <div class="meta-row">
      <span><b>Patient:</b> {esc(patient_name)}</span>
      {rxno_html}
    </div>
    <div class="meta">
      {age_html}
      {phone_html}
      <span><b>Date:</b> {esc(rx_date)}</span>
    </div>
    <table class="rx">
      <thead>
        <tr><th>Eye</th><th>SPH</th><th>CYL</th><th>AXIS</th><th>ADD</th><th>PD (mono)</th></tr>
      </thead>
      <tbody>
        {row("Right (OD)", od)}
        {row("Left (OS)", os_)}
      </tbody>
    </table>
    {pd_html}
    <div class="footer">
      <div></div>
      <div class="sign">
        <div class="line"></div>
        <div>{esc(optometrist) or "Optometrist"}</div>
      </div>
    </div>
  </div>
</body>
</html>"""


@router.get("/prescriptions/{prescription_id}/print")
async def print_prescription(
    prescription_id: str = Path(...),
    current_user: dict = Depends(require_rx_read),
):
    """Return a self-contained, printable A5 Rx card (read-only).

    Same gate as GET /prescriptions/{id} (audit L2-CLIN-F01): the clinical
    read roles, and the Rx's own store (404 cross-store). With the DB
    unavailable it answers 503 (never a blank card presented as an Rx).
    """
    rx_repo = get_prescription_repository()
    if rx_repo is None:
        # PR-1430 round 1: this used to print an EMPTY card with a 200 -- a
        # blank prescription a patient could be handed as if it were theirs.
        # A missing store is "try again", never a printed Rx.
        raise HTTPException(
            status_code=503, detail="Prescription is temporarily unavailable"
        )

    # A failed read is 503, never a false "Prescription not found" (PR-1430 r2).
    rx = read_by_id_strict(rx_repo, prescription_id)
    # BUG-088 / L2-CLIN-F01: store-scope the Rx (404 hides existence cross-store).
    if not rx or not can_access_store_scoped(rx.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Prescription not found")

    store = None
    store_repo = get_store_repository()
    store_id = rx.get("store_id")
    if store_repo is not None and store_id:
        try:
            store = store_repo.find_by_id(store_id)
        except Exception:
            store = None  # Header is optional; never block the printout.

    return HTMLResponse(_build_rx_card_html(rx, store, load_rx_patient(rx)))


def _redo_reply(prescription_id: str, entry: dict, count: int, replayed: bool = False) -> dict:
    out = {
        "message": "Redo already recorded" if replayed else "Redo recorded",
        "prescriptionId": prescription_id,
        "redo": entry,
        "redoCount": count,
    }
    if replayed:
        out["replayed"] = True
    return out


@router.post("/prescriptions/{prescription_id}/redo")
async def create_prescription_redo(
    prescription_id: str = Path(...),
    body: RedoCreate = ...,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    current_user: dict = Depends(require_roles(*_REDO_ROLES)),
):
    """Record a redo against a prescription (lens remake / re-dispense).

    Appends to the prescription's `redos` array AND stamps the latest-redo
    fields (redo_of / redo_reason / redo_by / redo_at) so both an audit list
    and a quick "was this redone?" check are cheap. Gated to optometry/manager
    roles.

    F-1430-R (D147): an optional ``Idempotency-Key`` header makes the press
    insert-once. The entry is stored with that key and a redo_id derived from
    it (D128(1) style), so a resend of the same press -- after a lost reply,
    or two at once -- finds its own entry and answers it again instead of
    storing a second row. The same key with a different reason is refused
    (409, nothing written). A new press (new key) still stores a new redo.
    """
    rx_repo = get_prescription_repository()
    if rx_repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    idem_key = idempotency_key.strip()[:200] if isinstance(idempotency_key, str) else ""
    now = datetime.utcnow()
    redo_entry = {
        "redo_id": (
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"ims-rx-redo:{prescription_id}:{idem_key}"))
            if idem_key
            else str(uuid.uuid4())
        ),
        "reason": body.reason,
        "redo_by": current_user.get("user_id", ""),
        "redo_by_name": current_user.get("full_name", current_user.get("username", "")),
        "redo_at": utc_event_iso(now),
    }
    if idem_key:
        redo_entry["idempotency_key"] = idem_key

    # PR-1430 r2 (R2-A): a failed read is 503, never a false "not found".
    # The append is a compare-and-set on the redo_count this request read: two
    # redos marked at once used to both read the same list and the second
    # $set wiped the first. A lost race re-reads and tries again -- and on
    # that re-read a keyed resend finds the entry its twin already stored.
    for _attempt in range(5):
        rx = read_by_id_strict(rx_repo, prescription_id)
        # BUG-088 / L2-CLIN-F01: store-scope the Rx (404 hides existence cross-store).
        if not rx or not can_access_store_scoped(rx.get("store_id"), current_user):
            raise HTTPException(status_code=404, detail="Prescription not found")
        existing = rx.get("redos") or []
        if not isinstance(existing, list):
            existing = []
        if idem_key:
            stored = next(
                (
                    e for e in existing
                    if isinstance(e, dict) and e.get("idempotency_key") == idem_key
                ),
                None,
            )
            if stored is not None:
                if stored.get("reason") != body.reason:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "This redo was already recorded with a different reason; "
                            "nothing new was saved"
                        ),
                    )
                return _redo_reply(prescription_id, stored, len(existing), replayed=True)
        updated = existing + [redo_entry]
        try:
            landed = rx_repo.update_if(
                prescription_id,
                {"redo_count": rx.get("redo_count")},
                {
                    "redos": updated,
                    "redo_count": len(updated),
                    # Latest-redo shortcut fields (linked back to the original Rx).
                    "redo_of": prescription_id,
                    "redo_reason": body.reason,
                    "redo_by": redo_entry["redo_by"],
                    "redo_at": redo_entry["redo_at"],
                },
            )
        except Exception as exc:  # noqa: BLE001 - the write may or may not have landed
            raise HTTPException(
                status_code=503,
                detail="Redo could not be confirmed; check the redo list before marking it again",
            ) from exc
        if landed:
            break
    else:
        raise HTTPException(status_code=409, detail="Prescription is busy; try again")

    return _redo_reply(prescription_id, redo_entry, len(updated))


@router.get("/prescriptions/{prescription_id}/redos")
async def list_prescription_redos(
    prescription_id: str = Path(...),
    current_user: dict = Depends(require_rx_read),
):
    """Return the redo history for a prescription (most recent last)."""
    # PR-1430 r2 (R2-A): no store / a failed read is 503 -- never a false
    # empty redo history or a false "not found".
    rx = read_by_id_strict(get_prescription_repository(), prescription_id)
    # BUG-088 / L2-CLIN-F01: store-scope the Rx (404 hides existence cross-store).
    if not rx or not can_access_store_scoped(rx.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Prescription not found")

    redos = rx.get("redos") or []
    if not isinstance(redos, list):
        redos = []
    return {"redos": redos, "total": len(redos)}
