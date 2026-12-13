/**
 * Roles permitted to CLOSE A HANDOVER (mark an order ready / delivered).
 *
 * MUST mirror `HANDOVER_ROLES` in backend/api/routers/orders.py. The backend is
 * the authority; this list exists only so the counter is never shown a green
 * button that 403s in front of a customer.
 *
 * The backend set is derived from the scan-role tuples (labels.SCAN_ROLES /
 * workshop._LAB_SCAN_ROLES) on the rule "whoever may scan a job to DELIVERED at
 * pickup must be able to close the order". OPTOMETRIST is in NEITHER scan tuple,
 * so it is deliberately absent here too -- rather than widen a clinical role's
 * transactional reach without an owner decision, the button is hidden for it.
 */
export const HANDOVER_ROLES = [
  'SUPERADMIN',
  'ADMIN',
  'AREA_MANAGER',
  'STORE_MANAGER',
  'SALES_CASHIER',
  'SALES_STAFF',
  'CASHIER',
  'WORKSHOP_STAFF',
] as const;

/**
 * True when the signed-in user may close a handover. Reads the full role set
 * with a fallback to activeRole, so a dual-role user is not wrongly blocked.
 */
export const canCloseHandover = (user: {
  roles?: string[] | null;
  activeRole?: string | null;
} | null | undefined): boolean => {
  if (!user) return false;
  const held = new Set<string>([
    ...((user.roles as string[] | undefined) ?? []),
    ...(user.activeRole ? [user.activeRole] : []),
  ]);
  return HANDOVER_ROLES.some((r) => held.has(r));
};

/**
 * True when the counter may mark an order in `status` delivered. MUST mirror
 * VALID_TRANSITIONS in backend/api/routers/orders/_shared.py: READY, and
 * SHIPPED -- an online order Shopify fulfilled (owner ruling 2026-09-28),
 * handed over at the counter (click-and-collect) or confirmed when no courier
 * feed reports it delivered.
 */
export const canMarkDelivered = (status: string | null | undefined): boolean =>
  status === 'READY' || status === 'SHIPPED';

/**
 * True when the counter may mark an order in `status` READY (onto the Delivery
 * Counter queue). MUST mirror VALID_TRANSITIONS: CONFIRMED / PROCESSING ->
 * READY. A no-lens Billing sale that is not handed over at the till (balance
 * due, later date, booked slot, home delivery) and an order whose hold was
 * cleared after QC have no other door to READY. The server's /ready door stays
 * the authority (Rx hold, every linked job QC-cleared, atomic claim).
 */
export const canMarkReady = (status: string | null | undefined): boolean =>
  status === 'CONFIRMED' || status === 'PROCESSING';

/**
 * True when the order needs the lab (lens line, or Rx + frame) but has no live
 * workshop job (none, or only a CANCELLED one): /ready refuses it, because the
 * QC gate only judges live linked jobs and such an order would otherwise go to
 * the counter un-QC'd. `needsWorkshopJobFirst` is the SERVER's own answer
 * (order_to_frontend -> order_lacks_live_job, the same call /ready makes),
 * never re-derived here from the job pointer.
 */
export const needsWorkshopJobFirst = (order: {
  needsWorkshopJobFirst?: boolean | null;
}): boolean => !!order.needsWorkshopJobFirst;

/**
 * Roles the server lets TAKE MONEY on a bill. MUST mirror `PAYMENT_ROLES` in
 * backend/api/routers/orders/_shared.py (the till roles, every order creator,
 * and ACCOUNTANT for credit-bill collection). The Orders screen hides
 * Collect Payment from everyone else, so it never offers a button that 403s.
 */
export const PAYMENT_ROLES = [
  'SUPERADMIN',
  'ADMIN',
  'AREA_MANAGER',
  'STORE_MANAGER',
  'SALES_CASHIER',
  'SALES_STAFF',
  'CASHIER',
  'OPTOMETRIST',
  'ACCOUNTANT',
] as const;

export const canTakePayment = (user: {
  roles?: string[] | null;
  activeRole?: string | null;
} | null | undefined): boolean => {
  if (!user) return false;
  const held = new Set<string>([
    ...((user.roles as string[] | undefined) ?? []),
    ...(user.activeRole ? [user.activeRole] : []),
  ]);
  return PAYMENT_ROLES.some((r) => held.has(r));
};

/**
 * WHERE the fitting is confirmed, in words. MUST mirror `FITTING_REMEDY` in
 * backend/api/routers/workshop/gates.py: Sales cannot open the Workshop
 * screen, so every text that tells someone to confirm a fitting names the
 * door Sales can reach -- never "the Workshop job" / "the Workshop page".
 */
export const FITTING_DOOR = 'Orders > View the order > Confirm fitting details';
export const FITTING_REMEDY = `Sales (or a manager) confirms them from ${FITTING_DOOR}.`;

/**
 * Roles that may CONFIRM A WORKSHOP JOB'S FITTING. MUST mirror `_FITTING_ROLES`
 * in backend/api/routers/workshop/_shared.py: confirming the fitting is a SALES
 * act, so WORKSHOP_STAFF is deliberately absent (it must never self-confirm the
 * gate that lets it start). Sales cannot open the Workshop screen, so the
 * Orders screen offers this action too (DEC05-WORKSHOP-01).
 */
export const FITTING_ROLES = [
  'SUPERADMIN',
  'ADMIN',
  'AREA_MANAGER',
  'STORE_MANAGER',
  'SALES_STAFF',
  'SALES_CASHIER',
  'CASHIER',
] as const;

export const canConfirmFitting = (user: {
  roles?: string[] | null;
  activeRole?: string | null;
} | null | undefined): boolean => {
  if (!user) return false;
  const held = new Set<string>([
    ...((user.roles as string[] | undefined) ?? []),
    ...(user.activeRole ? [user.activeRole] : []),
  ]);
  return FITTING_ROLES.some((r) => held.has(r));
};
