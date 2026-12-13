// ============================================================================
// IMS 2.0 - Walkouts: who sees what + where a follow-up can go. One file.
// ============================================================================
// STORE-F02: the route gate and the Walkouts page's Dashboard link used to be
// two lists; the link showed for Sales Staff / Cashier and ended on
// Unauthorized. Both now read WALKOUT_DASHBOARD_ROLES (access unchanged).
//
// STORE-F01 / D161: a walkout with no phone can only get an In person
// follow-up (if the visitor returns) or none. The SERVER owns that rule and
// returns `allowed_followup_modes` on every walkout; the picker shows exactly
// those. The warning copy below is the same sentence the intake and the
// picker show, so they cannot drift apart. Nothing here sends a message.

import { FOLLOWUP_MODES, type FollowUpMode, type UserRole, type Walkout } from '../../types';

/** Walkouts list + detail (unchanged pre-split route gate). */
export const WALKOUT_MODULE_ROLES: UserRole[] = [
  'SUPERADMIN', 'ADMIN', 'AREA_MANAGER', 'STORE_MANAGER', 'ACCOUNTANT', 'SALES_STAFF', 'CASHIER',
];

/** Walkouts dashboard: managers + accounts only (unchanged route gate). */
export const WALKOUT_DASHBOARD_ROLES: UserRole[] = [
  'SUPERADMIN', 'ADMIN', 'AREA_MANAGER', 'STORE_MANAGER', 'ACCOUNTANT',
];

/** /pos/footfall route gate (unchanged list, moved here so links to it can
 *  read the same one). Accountant is NOT on it, so no Footfall link for them. */
export const FOOTFALL_ROUTE_ROLES: UserRole[] = [
  'SUPERADMIN', 'ADMIN', 'AREA_MANAGER', 'STORE_MANAGER', 'CASHIER', 'SALES_STAFF', 'OPTOMETRIST',
];

export const NO_PHONE_FOLLOWUP_COPY =
  'No phone number, so the only follow-up you can schedule is In person, if they come back. ' +
  'WhatsApp and call follow-ups need a phone number - you can add it to this walkout later. ' +
  'Scheduling a follow-up never sends a message by itself.';

/** Modes the picker may offer: the server's list. No local copy of the rule -
 *  if a payload ever lacks it, the server still refuses an unusable mode. */
export function followUpModesFor(walkout: Pick<Walkout, 'allowed_followup_modes'>): FollowUpMode[] {
  return walkout.allowed_followup_modes?.length ? walkout.allowed_followup_modes : FOLLOWUP_MODES;
}
