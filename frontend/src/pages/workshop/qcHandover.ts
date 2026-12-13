/**
 * Workshop QC-handover helpers (pure, no React) — extracted so they can be unit
 * tested. See backend/api/routers/workshop.py for the authoritative rules; these
 * only steer the UI toward the right next action, they never authorise anything.
 */

import { getErrorDetail } from '../../utils/errorHandler';
import { FITTING_REMEDY } from '../orders/handoverRoles';

/** Minimal shape these helpers need. The real Job type is a superset. */
export interface QcJobLike {
  status: string;
  qc_passed?: boolean;
  qc_waived?: boolean;
  current_station?: string | null;
  fitting_details?: { confirmed_by_sales?: boolean } | null;
}

/**
 * PATIENT SAFETY: a job is cleared for handover only when lens QC PASSED or was
 * explicitly (audited) waived — identical to the backend predicate
 * workshop._qc_cleared, including its strict `=== true` comparison so a truthy
 * string like 'false' does NOT read as a pass. Both fields are absent on a job
 * that was never QC'd, so absent reads as "not recorded".
 */
export const hasQcOnFile = (job: QcJobLike) =>
  job.qc_passed === true || job.qc_waived === true;

/**
 * Statuses on which the backend accepts a QC submission (workshop.py
 * _QC_INPUT_STATUSES). COMPLETED and QC_FAILED are omitted here only because the
 * detail panel already renders dedicated QC buttons for them; PENDING is omitted
 * because the backend refuses it (a QC pass would route an unstarted job to
 * READY, skipping the sales-confirm and Delivery-Challan gates on the
 * -> IN_PROGRESS leg).
 *
 * IN_PROGRESS is the one that matters most: no station in the scan flow ever
 * sets COMPLETED, so a job whose DISPATCH -> READY leg is HELD for missing QC
 * keeps the IN_PROGRESS it got at INTAKE and walks on to the PICKUP station.
 * That held job is the state the handover gate actually produces.
 */
export const QC_ACTIONABLE_STATUSES: string[] = ['IN_PROGRESS', 'PROCESSING', 'READY'];

/** Stations at which the job is physically at/next to the handover point. */
export const HANDOVER_STATIONS = ['DISPATCH', 'PICKUP'];

/**
 * True when a missing QC record is an ACTIONABLE counter problem right now: the
 * job is on the pickup shelf, or it has walked to the dispatch/pickup end of the
 * bench with its status held. An early-stage job legitimately has no QC yet, and
 * warning on those would train staff to ignore the message that matters.
 */
export const awaitingHandoverQc = (job: QcJobLike) =>
  !hasQcOnFile(job) &&
  job.status !== 'DELIVERED' &&
  job.status !== 'CANCELLED' &&
  (job.status === 'READY' ||
    HANDOVER_STATIONS.includes((job.current_station || '').toUpperCase()) ||
    // EVERY un-QC'd PENDING job, station or no station. The backend handover
    // gate blocks these (they are the live in-flight shape, and a PENDING job
    // can have walked the whole bench while its status never moved), so the
    // screen has to say so -- an earlier version only warned when sales had NOT
    // confirmed the fitting, which is exactly the shape the live rows are NOT
    // in, leaving both screens silent on every order in flight.
    job.status === 'PENDING');

/**
 * A PENDING job that sales have not yet confirmed the fitting for. Sales
 * confirmation -- not QC -- is the FIRST thing blocking such a job, so the note
 * names that step instead.
 */
export const isAwaitingSalesConfirmation = (job: QcJobLike) =>
  job.status === 'PENDING' && !job.fitting_details?.confirmed_by_sales;

/**
 * The sentence to show for a job that needs attention before handover. Branches
 * on WHY it is stuck, so the note always names a step that actually exists --
 * telling staff to "run QC" on a PENDING job would name an API that refuses it.
 * Mirrors the backend's _handover_block_detail.
 */
export const handoverBlockerMessage = (job: QcJobLike): string => {
  if (isAwaitingSalesConfirmation(job)) {
    return `Sales have not confirmed the fitting for this job yet — confirm the fitting details before it can go to the bench. ${FITTING_REMEDY}`;
  }
  if (job.status === 'PENDING') {
    return 'This job has not been started yet — start it, complete it and run QC before handing it over.';
  }
  return 'No QC recorded for this job — run QC before handing it over.';
};

/**
 * Read an order line's prescription id regardless of casing.
 *
 * orders.item_to_frontend serialises the field as `prescriptionId`, so reading
 * only the snake_case name sent a BLANK prescription_id on every job created
 * from the Workshop page — which both dropped the Rx link the bench grinds
 * against AND made the backend's Rx verification a silent no-op (it returns
 * early on a blank id). That is the fallback route POS tells staff to use when
 * auto-create fails, so the gate has to fire there.
 */
export const resolveItemPrescriptionId = (item: unknown): string => {
  const row = (item ?? {}) as { prescriptionId?: unknown; prescription_id?: unknown };
  return String(row.prescriptionId || row.prescription_id || '');
};

/**
 * F9: the create-job DC hardlock, read off the shared client's ApiError
 * (`.detail` -- the error never carries an axios `.response`, so the old
 * `err.response.data.detail` reader never opened the banner or the ADMIN
 * override input). The banner text when it is the hardlock, else null.
 */
export function dcHardlockMessage(error: unknown): string | null {
  const detail = getErrorDetail(error) as { code?: unknown; message?: unknown } | undefined;
  if (!detail || typeof detail !== 'object') return null;
  if (detail.code !== 'DC_HARDLOCK' && detail.code !== 'DC_HARDLOCK_OVERRIDE_FORBIDDEN') return null;
  return typeof detail.message === 'string' && detail.message
    ? detail.message
    : 'No Delivery Challan logged for this lens.';
}

/**
 * What a ready-for-pickup notify really did, from the server's whatsapp_status
 * (SENT | SIMULATED | FAILED | no_phone). One wording for the Workshop board
 * and the station terminal: only SENT says the customer was notified.
 */
export function readyNotifyWording(waStatus?: string | null): { ok: boolean; text: string } {
  if (waStatus === 'SENT') return { ok: true, text: 'Customer notified via WhatsApp' };
  if (waStatus === 'SIMULATED') return { ok: true, text: 'Pickup notification logged (dispatch off — not sent live)' };
  if (waStatus === 'no_phone') return { ok: false, text: 'No customer phone on file — logged only' };
  return { ok: false, text: 'Notification logged but WhatsApp send failed' };
}
