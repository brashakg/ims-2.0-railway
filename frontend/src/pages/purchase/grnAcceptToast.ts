// ============================================================================
// IMS 2.0 - What the shop floor is told after a goods receipt is accepted
// ============================================================================
// ONE reading of POST /vendors/grn/{id}/accept for every receiving screen
// (audit C1): a receipt that still HOLDS lines -- their product is not
// catalogued yet, so accept minted nothing for them -- is never announced as a
// green success. It says what reached the shelf and what each held line waits
// for (heldLinesSummary) -- naming no person the server may not have found:
// only a line waiting to be catalogued goes on the shelf by itself, once its
// product is finished (R1-91, R1-96).

/** UXP-08: the one wording for a receipt's draft supplier return, on every
 *  accept door. It promises no credit: a 'replacement' draft is owed pieces,
 *  not money, and supplier credit is recorded only when it is issued. */
export const DRAFT_RETURN_NOT_CREDIT =
  'A draft return is not a posted credit and records no money. Next, on Vendor Returns, confirm replacement ' +
  'or credit; Accounts price it before any note is issued.';

/** UXP-08: the accepted-only bill step, named on every accept door. */
export const ACCOUNTS_ACCEPTED_ONLY =
  "Next, Accounts: book the vendor's bill against this receipt in Purchase Invoices (Create from GRN), for the accepted pieces only.";

/** UXP-08: the Accounts line of the receive success card, built from what the
 *  server did. A no-PO receipt raises the "book this bill" task only when it is
 *  fully ACCEPTED and something was accepted (grn_accept
 *  _send_no_po_bill_to_accounts); `anyGood` is the same accepted_qty > 0 test on
 *  the lines sent (never units_added, which counts this attempt only). */
export function accountsNextStep(
  kind: string, anyGood: boolean, grnStatus: unknown, rejected: boolean,
): string {
  const only = rejected ? ', for the accepted pieces only' : '';
  if (kind === 'NO_PO') {
    if (!anyGood) return 'Nothing was accepted, so there is no bill for Accounts to book.';
    if (grnStatus === 'ACCEPTED') {
      return `Sent to accounts: a task to book this bill${only} (GST credit only from a GST-registered dealer).`;
    }
    return `Accounts get the task to book this bill${only} once the held lines are on the shelf.`;
  }
  if (kind === 'DELIVERY_CHALLAN') return `Accounts match the vendor's invoice to this challan when it arrives${only}.`;
  return ACCOUNTS_ACCEPTED_ONLY;
}

export interface GrnAcceptResult {
  units_added?: number;
  quarantined_units?: number;
  rejection_return_ids?: string[];
  po_status?: string | null;
  grn_status?: string;
  unresolved_lines?: unknown[];
  /** Set by acceptOrReadBack: an earlier press finished this receipt. */
  already_accepted?: boolean;
  total_accepted?: number;
  total_rejected?: number;
}

/** UXP-08 lost acknowledgement: an accept whose reply never arrived, pressed
 *  again, is refused ("GRN is not pending") although the first press finished.
 *  On any failed accept, read the receipt back: ACCEPTED means an earlier press
 *  went through (accept advances the status only after the rejected pieces and
 *  their draft returns are recorded), so report what it stored -- the same
 *  draft return ids -- instead of an error. Anything else is the real failure. */
export async function acceptOrReadBack(
  grnId: string,
  accept: (id: string) => Promise<GrnAcceptResult & Record<string, unknown>>,
  read: (id: string) => Promise<Record<string, unknown>>,
): Promise<GrnAcceptResult & Record<string, unknown>> {
  try {
    return await accept(grnId);
  } catch (err) {
    let grn: Record<string, unknown> | null = null;
    try {
      grn = await read(grnId);
    } catch {
      throw err;
    }
    if (grn?.status !== 'ACCEPTED') throw err;
    return {
      ...grn,
      grn_status: 'ACCEPTED',
      po_status: null,
      // A counter role's receipt view carries totals only (mask_receipt).
      units_added: Number(grn.units_added ?? grn.total_accepted ?? 0),
      quarantined_units: Number(grn.quarantined_units ?? grn.total_rejected ?? 0),
      rejection_return_ids: Array.isArray(grn.rejection_return_ids) ? grn.rejection_return_ids.map(String) : [],
      already_accepted: true,
    };
  }
}

interface ToastLike {
  success: (message: unknown, duration?: number) => void;
  warning: (message: unknown, duration?: number) => void;
}

export function reportGrnAccept(
  toast: ToastLike,
  grnNumber: string,
  res: GrnAcceptResult | null | undefined,
  fallbackUnits = 0,
): void {
  const units = res?.units_added ?? fallbackUnits;
  const rejected = res?.quarantined_units ?? 0;
  const quarantineSummary = rejected > 0
    ? ` · ${rejected} rejected unit(s) quarantined on a draft supplier return (not a posted credit)`
    : '';
  if (res?.already_accepted) {
    toast.success(`GRN ${grnNumber} is already in stock (the accept went through; its reply did not arrive); nothing was added twice` + quarantineSummary);
    return;
  }
  if (res?.grn_status === 'PARTIALLY_ACCEPTED') {
    const held = heldLinesSummary(res.unresolved_lines);
    toast.warning(
      `GRN ${grnNumber}: ${units} unit(s) added to stock; held: ${held.text}.` + quarantineSummary +
        (held.catalogue
          ? ' Lines waiting to be catalogued go on the shelf by themselves once their product is finished.'
          : ''),
      12000,
    );
    return;
  }
  toast.success(
    `GRN ${grnNumber} ${rejected > 0 ? 'posted' : 'accepted'} — ${units} units added to stock` + quarantineSummary +
      (res?.po_status ? ` · PO ${res.po_status}` : ''),
  );
}

/** What a held receipt is waiting for, read off the server's
 *  unresolved_lines[].reason: "over_order" lines are beyond what the PO
 *  ordered (a second receipt of the same box, say) and wait for the store
 *  manager; "not_catalogued" lines name no product the catalogue has, so
 *  nothing finishes them by itself; every other held line waits to be
 *  catalogued. `catalogue` counts those last ones. */
export function heldLinesSummary(lines: unknown): { text: string; catalogue: number; over: number } {
  const held = (Array.isArray(lines) ? lines : []) as Array<{ reason?: string }>;
  const over = held.filter((l) => l?.reason === 'over_order').length;
  const unknown = held.filter((l) => l?.reason === 'not_catalogued').length;
  const catalogue = held.length - over - unknown;
  const parts = [
    catalogue ? `${catalogue} line(s) waiting to be catalogued` : '',
    over ? `${over} line(s) beyond the order, for the store manager` : '',
    unknown ? `${unknown} line(s) for a product not in the catalogue` : '',
  ].filter(Boolean);
  return { text: parts.join(' · ') || 'some line(s) held', catalogue, over };
}
