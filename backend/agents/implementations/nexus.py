"""
IMS 2.0 — NEXUS: Data & Integration Orchestration
====================================================
Hero Identity: Cyborg / Victor Stone (DC)
"Can interface with any digital system on Earth. NEXUS bridges every
external platform into one unified data layer."

NEXUS owns the integration boundary:
  - Shopify product / order / inventory sync
  - Razorpay payment reconciliation
  - Shiprocket shipment lifecycle (label, AWB, tracking)
  - Tally daily ledger export at 11 PM
  - Webhook processing queue
  - Sync status tracking with retry + dead-letter

Default schedule: Hourly + on webhook event.
Activation: Only the integrations that have credentials configured run;
otherwise the sub-task no-ops.

Scope of MVP implementation:
  - Reads connected integrations from MongoDB `integrations` collection
  - Logs a sync_run heartbeat per integration that's enabled
  - Emits `sync.failed` events on any failure (handled by SENTINEL + CORTEX)
  - Real provider API calls are wired through admin.py routes which
    NEXUS would call into next pass
"""

from typing import Dict, Any, List, Optional
from datetime import datetime, timezone, timedelta
import logging
import re

from ..base import JarvisAgent, AgentType, AgentResponse, AgentContext
from api.utils.ist import ist_day_start_utc, ist_today, now_ist
from api.services.online_order_status import SALE_DONE_STATUSES
from ..nexus_providers import (
    SyncResult,
    TallyExportError,
    order_identity,
    shopify_pull_orders,
    razorpay_list_payments,
    shiprocket_track_awb,
    tally_build_day_voucher_xml_checked,
    tally_resolve_state_maps,
    validate_voucher_balance,
)

logger = logging.getLogger(__name__)


# Integrations NEXUS knows how to sync. Each declares its sync cadence
# (subset of the agent's hourly tick — e.g. tally is once-a-day at 23:00).
INTEGRATION_SCHEDULES = {
    "shopify":    {"every_tick": True,                       "tier": 1},  # bi-directional product/order
    "razorpay":   {"every_tick": True,                       "tier": 1},  # payment reconciliation
    "shiprocket": {"every_tick": True,                       "tier": 1},  # shipment status
    "tally":      {"only_at_hour": 23,                       "tier": 2},  # nightly ledger export
    "whatsapp":   {"every_tick": False, "via_event": True,   "tier": 1},  # event-driven only (notif_service)
    "gst_portal": {"only_at_hour": 23,                       "tier": 2},  # nightly GSTIN cache refresh
}


def _raise_if_failed(result: Any) -> None:
    """SF03: the Shopify services are fail-soft and RETURN their failures
    ({"status": "error"} or {"reason": "exception:<Type>"}) instead of raising.
    Turn those into an exception so the inbox row is recorded as failed and
    retried, never read as done. Business outcomes (duplicate, order_not_found,
    credit_failed -> accountant queue, skipped for a real reason) are NOT
    failures."""
    r = result if isinstance(result, dict) else {}
    reason = str(r.get("reason") or "")
    if r.get("status") == "error" or reason.startswith("exception:"):
        raise RuntimeError(f"handler reported failure: {r.get('error') or reason or 'error'}")
    if r.get("sync_failed"):
        # The order mapper's status sync did not land (online_order_mapper).
        raise RuntimeError(f"order status sync failed: {r['sync_failed']}")
    if r.get("booking_unsettled"):
        # A booked order whose stock claim is not stamped (shopify_ingest).
        raise RuntimeError(f"booking not settled: {r['booking_unsettled']}")


class NexusAgent(JarvisAgent):
    """Integration orchestration — sync, webhook routing, retry, audit."""

    agent_id = "nexus"
    agent_name = "NEXUS"
    agent_type = AgentType.INTEGRATOR
    description = "Data & integrations — Shopify, Razorpay, Shiprocket, Tally, GST, webhook queue"
    version = "1.0.0"
    toggleable = True

    capabilities = [
        "shopify_sync",
        "razorpay_reconcile",
        "shiprocket_status_pull",
        "tally_daily_export",
        "webhook_queue_drain",
        "sync_audit",
    ]

    def __init__(self, db=None):
        super().__init__(db=db)
        self._sync_runs = 0

    async def _do_background_work(self):
        """
        Hourly tick. For each enabled integration whose schedule fires this
        hour, run the sync and record a sync_run row. Real sync work hands
        off to the existing admin.py integration endpoints (next pass).
        """
        await self._retry_failed_webhooks()
        from api.routers.orders.workshop import repair_workshop_handoffs

        repair_workshop_handoffs(self.db)

        configured = await self._get_enabled_integrations()
        if not configured:
            logger.debug("[NEXUS] No integrations enabled — tick skipped")
            return

        now = now_ist()
        runs = []

        for integ_type in configured:
            schedule = INTEGRATION_SCHEDULES.get(integ_type, {})
            should_run = (
                schedule.get("every_tick", False)
                or schedule.get("only_at_hour") == now.hour
            )
            if not should_run:
                continue
            try:
                result = await self._run_integration_sync(integ_type)
                runs.append(result)
                if not result.get("ok"):
                    await self._emit_sync_failed(integ_type, result.get("error"))
            except Exception as e:
                logger.warning(f"[NEXUS] {integ_type} sync raised: {e}")
                await self._emit_sync_failed(integ_type, str(e))

        if runs:
            await self._record_sync_runs(runs)
            self._sync_runs += len(runs)
            logger.info(f"[NEXUS] Tick complete — {len(runs)} integration(s) synced")

    async def _get_enabled_integrations(self) -> List[str]:
        """Return integration IDs that are configured + enabled."""
        coll = self.get_collection("integrations")
        if coll is None:
            return []
        try:
            return [
                doc["type"]
                for doc in coll.find({"enabled": True}, {"_id": 0, "type": 1})
                if doc.get("type")
            ]
        except Exception:
            return []

    async def _run_integration_sync(self, integ_type: str) -> Dict[str, Any]:
        """
        Dispatch to the right provider client. Each call returns a
        SyncResult which we normalize into the sync_runs row shape.
        Fails soft — a single bad integration returns ok=False but
        doesn't stop the tick from processing the others.
        """
        ran_at = datetime.now(timezone.utc).isoformat()
        result: SyncResult

        try:
            if integ_type == "shopify":
                # Missed-webhook catch-up: every Shopify order created in the
                # window (>= 48 h, further back when the last live pull is
                # older) that is not yet in IMS is fed through the SAME mapper
                # the webhook path uses. See nexus_providers.shopify_pull_orders.
                result = await shopify_pull_orders(self.db)
            elif integ_type == "razorpay":
                # Reconcile payments — read-only, safe in any DISPATCH_MODE
                result = await razorpay_list_payments(self.db, since_hours=2)
            elif integ_type == "shiprocket":
                # Pull tracking for recently-shipped orders — one call per AWB.
                # MVP: just heartbeat for now; real iteration happens in
                # _sync_shiprocket_outbound below when we have outbound AWBs.
                result = await self._sync_shiprocket_outbound()
            elif integ_type == "tally":
                # Nightly export (only runs at 23:00 per INTEGRATION_SCHEDULES)
                result = await self._build_tally_export()
            else:
                # Integrations we declared but don't yet have a client for
                result = SyncResult(
                    ok=True,
                    provider=integ_type,
                    kind="pull",
                    items_synced=0,
                    notes=f"{integ_type} — no provider client yet, heartbeat only",
                )
        except Exception as e:
            logger.warning(f"[NEXUS] {integ_type} sync raised: {e}")
            result = SyncResult(ok=False, provider=integ_type, kind="pull", error=str(e))

        # Normalize for sync_runs collection
        return {
            "integration": integ_type,
            "ok": result.ok,
            "ran_at": ran_at,
            "kind": result.kind,
            "items_synced": result.items_synced,
            "error": result.error,
            "notes": result.notes,
            "payload": result.payload,
        }

    async def _sync_shiprocket_outbound(self) -> SyncResult:
        """
        For each order with an AWB whose status a courier DELIVERED moves
        (the ONE transition table: online_order_status.moved_by -- an order
        held at CONFIRMED with its parcel out is asked too, as the webhook
        asks it), pull the latest tracking status from Shiprocket and update
        orders if changed. A courier DELIVERED is the delivery (owner ruling
        2026-09-28): it moves the order through the table -- asked on every
        poll, not only on a tracking change, so a held order or a lost race
        retries next hour.
        """
        from api.services.online_order_status import DELIVER, apply_fact, courier_fact, moved_by
        from api.services.shopify_fulfillment import awb_filter, tracked_awbs

        orders_coll = self.get_collection("orders")
        if orders_coll is None:
            return SyncResult(ok=True, provider="shiprocket", kind="pull",
                              notes="orders collection unavailable — heartbeat")
        try:
            # Least-recently polled first (never polled sorts first): an order
            # the courier never reports DELIVERED (an RTO, an AWB Shiprocket
            # cannot track) stays SHIPPED, and without the rotation 50 of them
            # would hold every slot and starve each later delivery. An order
            # with a parcel to track by tracked_awbs' rule (awb_filter), the
            # webhook's: a live parcel's AWB in the parcel list while the
            # order's own awb is empty is still asked about.
            shipped_with_awb = list(orders_coll.find({
                "status": {"$in": list(moved_by(DELIVER))},
                **awb_filter({"$gt": ""}),
            }).sort("tracking_polled_at", 1).limit(50))
        except Exception as e:
            return SyncResult(ok=False, provider="shiprocket", kind="pull", error=str(e))

        updated = delivered = 0
        for order in shipped_with_awb:
            answers = []
            # Every live parcel of a split shipment (tracked_awbs): the one
            # the courier delivers is the delivery.
            for awb in tracked_awbs(order):
                try:
                    r = await shiprocket_track_awb(self.db, awb)
                except Exception as e:  # noqa: BLE001 -- one bad AWB / answer never stops the poll
                    # An unexpected tracking JSON shape, or an AWB httpx refuses
                    # (InvalidURL is no HTTPError), raises out of the call. Left
                    # unstamped it would sort first and abort every run.
                    logger.warning(f"[NEXUS] Shiprocket track failed for AWB {awb!r}: {e}")
                    r = None
                answers.append((r.payload or {}).get("latest_status") if r and r.ok else None)
            now = datetime.now(timezone.utc).isoformat()
            stamp = {"tracking_polled_at": now}  # asked, answered or not: to the back
            new_status = next((s for s in answers if courier_fact(s) == DELIVER),
                              next((s for s in answers if s), None))
            if new_status and new_status != order.get("tracking_status"):
                stamp.update(tracking_status=new_status, tracking_updated_at=now)
            try:
                orders_coll.update_one({"_id": order["_id"]}, {"$set": stamp})
                updated += "tracking_status" in stamp
            except Exception as e:
                logger.warning(f"[NEXUS] Order tracking update failed: {e}")
            if courier_fact(new_status) == DELIVER and apply_fact(
                self.db, order, DELIVER, source="SHIPROCKET"
            )["to"]:
                delivered += 1

        return SyncResult(
            ok=True, provider="shiprocket", kind="pull",
            items_synced=updated,
            notes=f"Checked {len(shipped_with_awb)} AWBs, {updated} status changes, {delivered} delivered",
        )

    async def _build_tally_export(self, target_date: Optional[datetime] = None,
                                   store_id: Optional[str] = None) -> SyncResult:
        """
        Nightly Tally XML export — split per active store.

        For each active store with at least one matching order on
        `target_date` (defaults to today UTC), generates a voucher XML,
        runs a balance-validation gate (taxable + tax ≈ grand_total per
        order; subtotal arithmetic per batch), and writes one row per
        (date, store_id) tuple to `tally_exports`.

        Per the user direction (Phase I-6) the CA imports the XML in a
        Tally Company **per branch** through Remote Desktop, so each
        store gets its own download. Old single-doc rows (pre-I-6)
        remain queryable; new rows are distinguished by the presence
        of a `store_id` field.

        When `store_id` is supplied (manual /regenerate trigger), only
        that store is processed. Without it, all active stores run.

        When the orders for a store fail balance validation, the row
        is still written (so the operator can see what's wrong) but
        with `balanced=False`, `balance_issues`, and an `_UNBALANCED`
        XML filename suffix. An `agent.event("tally.unbalanced", ...)`
        is emitted so SENTINEL can flag it.

        MONEY GATE: the XML is built through
        `tally_build_day_voucher_xml_checked`, which applies the CANONICAL
        finance sales-JV tax reshape (taxable vs CGST/SGST vs IGST) and then
        refuses to emit any voucher that does not balance or that under-books
        output GST.

        A rejected order is QUARANTINED, not fatal to the store: the good
        vouchers still export, the row records `gate_skipped_orders` and is
        forced `balanced=False` so it downloads as `*_UNBALANCED.xml`, and the
        run returns ok=False (sync_runs row + `sync.failed` event + verbatim
        error from /regenerate). One bad imported row must never black out a
        store's books night after night with no operator escape.

        When NOTHING can be priced for a store, a POISON row is upserted
        (xml="", voucher_count=0, balanced=False, gate_error=...). A bare
        `continue` would have left any PRE-EXISTING row for that
        (date, store_id) in place, and admin.py streams it unmarked -- so a
        stale or pre-fix zero-GST voucher would have downloaded clean.

        The head split (CGST/SGST vs IGST) is only as good as the state data:
        the gates verify the TOTAL output GST, not which head it lands on.
        """
        orders_coll = self.get_collection("orders")
        export_coll = self.get_collection("tally_exports")
        if orders_coll is None or export_coll is None:
            return SyncResult(ok=True, provider="tally", kind="export",
                              notes="required collection unavailable — heartbeat")

        # Resolve the day-window for the export.
        #
        # BUG-104 RULING (round-4 verifier find; FIXED, not tabled). The
        # window is one COMPLETE IST business day, bounded backward via
        # ist_day_start_utc. The old window was the CURRENT UTC day
        # (datetime.now(timezone.utc) at UTC midnight), which ends 05:30 IST
        # TOMORROW -- but the nightly tick fires at 23:00 IST
        # (INTEGRATION_SCHEDULES), so orders placed 23:00-05:30 IST landed in
        # a window whose export had already run and reached NO automatic
        # nightly file; manual /regenerate was the only recovery. Exporting
        # the PREVIOUS complete IST day trades freshness for completeness: a
        # day's file is generated the following 23:00, final and whole, and
        # every voucher <DATE> inside (ist_date_str in nexus_providers)
        # equals the file's own day. Tally was dark in production at the
        # switchover (no integrations row, zero tally_exports rows --
        # verified 2026-08-24), so no overlap with historical UTC-day files
        # exists.
        if target_date is not None:
            # Manual /regenerate names a calendar day (admin.py anchors it at
            # UTC midnight purely for the row key's shape). The day the
            # SUPERADMIN means is the IST business day of that date.
            export_day = target_date.date()
        else:
            export_day = ist_today() - timedelta(days=1)
        ds_dt = ist_day_start_utc(export_day)
        de_dt = ist_day_start_utc(export_day + timedelta(days=1))
        # Row key: keep the reader-expected '<day>T00:00:00+00:00' shape
        # (admin.py's _normalise_export_date contract); the key's date now
        # truthfully names the IST day whose complete orders the file holds.
        export_date_iso = datetime(
            export_day.year, export_day.month, export_day.day, tzinfo=timezone.utc
        ).isoformat()

        # created_at is stored as a naive-UTC BSON DATETIME for both POS orders
        # (BaseRepository._add_timestamps) and online orders (shopify_ingest now
        # writes datetimes too). LEGACY online orders wrote ISO STRINGS. MongoDB
        # type-brackets a Date range away from a string field, so query BOTH
        # shapes via $or -- otherwise one type is silently dropped from the
        # Tally day export. The string bounds are the naive-UTC isoformats of
        # the SAME instants (legacy strings are naive-UTC too; an aware
        # '+00:00'-suffixed legacy string still orders correctly against them
        # lexically).
        created_or = [
            {"created_at": {"$gte": ds_dt, "$lt": de_dt}},
            {"created_at": {"$gte": ds_dt.isoformat(), "$lt": de_dt.isoformat()}},
        ]

        # Resolve the list of stores to process
        try:
            from api.dependencies import get_store_repository
            store_repo = get_store_repository()
        except Exception as e:
            logger.warning(f"[NEXUS] StoreRepository unavailable: {e}")
            store_repo = None

        if store_id:
            store = store_repo.find_by_id(store_id) if store_repo else None
            stores = [store] if store else []
            if not stores:
                return SyncResult(ok=False, provider="tally", kind="export",
                                  error=f"store_id '{store_id}' not found")
        else:
            stores = store_repo.find_active() if store_repo else []
            if not stores:
                # Fallback: no store directory available — single-row legacy path
                logger.warning("[NEXUS] No active stores; falling back to chain-wide single export.")
                return await self._build_tally_export_legacy(
                    ds_dt, de_dt, export_date_iso, orders_coll, export_coll
                )

        rows_written = 0
        unbalanced_stores: List[str] = []
        gate_failures: List[str] = []
        total_vouchers = 0

        # Resolve the store/customer state maps ONCE for the whole tick. They
        # are full scans of `stores` + `customers`; rebuilding them inside the
        # per-store loop meant 6 scans of each every night.
        try:
            store_states, customer_states = tally_resolve_state_maps(self.db)
        except TallyExportError as e:
            logger.error("[NEXUS] Tally export ABORTED on %s: %s", export_date_iso, e)
            return SyncResult(ok=False, provider="tally", kind="export", error=str(e))

        for store in stores:
            sid = store.get("store_id")
            if not sid:
                continue
            try:
                orders = list(orders_coll.find({
                    "$or": created_or,
                    "status": {"$in": SALE_DONE_STATUSES},
                    "store_id": sid,
                }))
            except Exception as e:
                # A store whose orders could not be READ must not leave last
                # night's row downloadable and green -- that is the same stale
                # -row hole the poison upsert exists to close.
                logger.error(f"[NEXUS] orders query failed for store {sid}: {e}")
                gate_failures.append(f"{sid}: orders query failed: {e}")
                self._write_poison_export_row(
                    export_coll, export_date_iso, sid,
                    self._store_meta(store, sid),
                    f"orders query failed: {e}",
                )
                continue

            store_meta = self._store_meta(store, sid)

            if not orders:
                # No qualifying orders today. If a PRIOR row exists for this
                # (date, store) it is now superseded -- the day's only order may
                # have been cancelled since -- so it must not keep downloading
                # as a healthy export. Invariant: after a tick, every
                # (date, active store) has a freshly-written row or no row.
                self._supersede_stale_export_row(export_coll, export_date_iso, sid, store_meta)
                continue

            balance = validate_voucher_balance(orders)
            try:
                xml, priced, rejected = tally_build_day_voucher_xml_checked(
                    self.db, orders, store_meta=store_meta,
                    store_states=store_states, customer_states=customer_states,
                )
            except (TallyExportError, ValueError, TypeError) as e:
                # NOTHING could be priced for this store. Write a POISON ROW
                # rather than `continue`: a bare continue left any PRE-EXISTING
                # row for this (date, store) untouched, and admin.py streams
                # that with `suffix = "" if row.get("balanced", True)` -- i.e.
                # a stale or pre-fix zero-GST voucher downloads green and
                # unmarked. The poison row makes the failure a VISIBLE row and
                # forces `_UNBALANCED` + `X-Tally-Balanced: 0` on any download.
                # ValueError/TypeError are caught too so one junk document can
                # only ever fail ITS store, never the whole chain.
                logger.error(
                    "[NEXUS] Tally export ABORTED for store %s on %s: %s",
                    sid, export_date_iso, e,
                )
                gate_failures.append(f"{sid}: {e}")
                self._write_poison_export_row(
                    export_coll, export_date_iso, sid, store_meta, str(e)
                )
                continue

            if rejected:
                logger.error(
                    "[NEXUS] Tally export QUARANTINED %d order(s) for store %s on %s: %s",
                    len(rejected), sid, export_date_iso,
                    "; ".join(f"{r['order_id']}: {r['reason']}" for r in rejected[:5]),
                )
                gate_failures.append(
                    f"{sid}: {len(rejected)} order(s) quarantined "
                    f"({', '.join(r['order_id'] for r in rejected[:5])})"
                )

            # The row must describe the FILE, not the day. `balance` above is
            # computed over every order considered; scoring the row with it made
            # a row claim Rs 4,180 / 4 orders while the XML the CA actually
            # imports held Rs 3,000 / 3 vouchers with mismatch_count 0.
            priced_balance = validate_voucher_balance(priced) if rejected else balance
            skipped_totals = (
                validate_voucher_balance(
                    [o for o in orders if order_identity(o) in
                     {r["order_id"] for r in rejected}]
                )["totals"]
                if rejected
                else {}
            )

            row = {
                "agent_id": self.agent_id,
                "export_date": export_date_iso,
                "store_id": sid,
                "store_code": store_meta["store_code"],
                "store_name": store_meta["store_name"],
                "voucher_count": len(priced),
                "xml": xml,
                # A quarantined order means the file is INCOMPLETE, so it must
                # download as *_UNBALANCED.xml even when the vouchers that DID
                # make it are individually perfect.
                "balanced": bool(priced_balance["ok"]) and not rejected,
                # Scoped to the vouchers actually in the XML.
                "balance_check": priced_balance,
                # What the file is MISSING, so the gap is legible without
                # re-deriving it from the order collection.
                "skipped_totals": skipped_totals,
                "unverified_count": priced_balance.get("unverified_count", 0),
                "gate_skipped_orders": [r["order_id"] for r in rejected],
                "gate_skipped_reasons": rejected[:20],
                "gate_error": "",
                # Distinguishes post-fix rows (canonical GST reshape applied)
                # from the pre-fix zero-GST rows still sitting in the
                # collection, so a backfill can find and re-issue them.
                "builder_version": 2,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "consumed": False,
            }

            try:
                # Replace any prior row for the same (date, store_id) so
                # /regenerate is idempotent. Compound natural key.
                export_coll.update_one(
                    {"export_date": export_date_iso, "store_id": sid},
                    {"$set": row},
                    upsert=True,
                )
                rows_written += 1
                total_vouchers += len(priced)
                if not row["balanced"]:
                    unbalanced_stores.append(sid)
            except Exception as e:
                logger.warning(f"[NEXUS] tally_exports write failed for store {sid}: {e}")

        if unbalanced_stores:
            try:
                from ..registry import dispatch_event
                await dispatch_event(
                    "tally.unbalanced",
                    {"date": export_date_iso, "stores": unbalanced_stores},
                )
            except Exception:
                pass  # event bus is fail-soft

        # A gate failure is a HARD failure of the export even when other stores
        # (and the other orders in the same store) exported fine: ok=False makes
        # _run_integration_sync record it in sync_runs and _do_background_work
        # dispatch `sync.failed`, and the SUPERADMIN /regenerate endpoint
        # surfaces the error text verbatim.
        if gate_failures:
            shown = " | ".join(gate_failures[:3])
            more = f" (+{len(gate_failures) - 3} more)" if len(gate_failures) > 3 else ""
            return SyncResult(
                ok=False,
                provider="tally",
                kind="export",
                items_synced=total_vouchers,
                error=(
                    f"Tally voucher gate rejected orders in {len(gate_failures)} "
                    f"store(s): {shown}{more}"
                ),
                notes=(
                    f"{rows_written} store row(s) written; affected rows are "
                    "marked UNBALANCED with gate_skipped_orders"
                ),
            )

        if rows_written == 0:
            return SyncResult(ok=True, provider="tally", kind="export",
                              notes="No completed orders today across active stores.")

        notes = f"Exported {rows_written} store row(s), {total_vouchers} voucher(s) total"
        if unbalanced_stores:
            notes += f", {len(unbalanced_stores)} unbalanced"
        return SyncResult(
            ok=True,
            provider="tally",
            kind="export",
            items_synced=total_vouchers,
            notes=notes,
        )

    @staticmethod
    def _store_meta(store: Dict[str, Any], sid: str) -> Dict[str, Any]:
        return {
            "store_id": sid,
            "store_code": store.get("store_code") or sid,
            "store_name": store.get("store_name") or sid,
        }

    def _supersede_stale_export_row(self, export_coll, export_date_iso, sid,
                                    store_meta) -> None:
        """A store with NO qualifying orders today must not keep serving an
        earlier row for the same date (the day's only order may since have been
        cancelled, or an earlier /regenerate may have written a fuller file).
        Only touches the row if one already exists -- a store that simply had no
        sales still gets no row at all."""
        try:
            existing = export_coll.find_one(
                {"export_date": export_date_iso, "store_id": sid}
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] tally_exports lookup failed for {sid}: {e}")
            return
        if not existing:
            return
        logger.error(
            "[NEXUS] Tally export for store %s on %s SUPERSEDED: no qualifying "
            "orders now, but a prior row existed",
            sid, export_date_iso,
        )
        self._write_poison_export_row(
            export_coll, export_date_iso, sid, store_meta,
            "no qualifying orders -- prior export superseded",
        )

    def _write_poison_export_row(self, export_coll, export_date_iso, sid,
                                 store_meta, error: str) -> None:
        """Upsert a VISIBLE failure row for a store whose export was rejected.

        Leaving the prior row in place was the real defect: `admin.py` streams
        whatever row exists with no `_UNBALANCED` suffix when `balanced` is
        truthy, so a stale (or pre-fix zero-GST) voucher downloaded clean and
        green while the run reported ok=False somewhere the CA never looks.
        Poisoning the row keeps the failure on the accountant's screen and
        makes any download self-identify as unusable. Fail-soft: a write error
        is logged, never raised, so one store cannot abort the tick."""
        try:
            export_coll.update_one(
                {"export_date": export_date_iso, "store_id": sid},
                {"$set": {
                    "agent_id": self.agent_id,
                    "export_date": export_date_iso,
                    "store_id": sid,
                    "store_code": store_meta.get("store_code") or sid,
                    "store_name": store_meta.get("store_name") or sid,
                    "voucher_count": 0,
                    "xml": "",
                    "balanced": False,
                    "gate_error": error,
                    "gate_skipped_orders": [],
                    # CLEAR the previous run's assertions. Leaving them meant a
                    # 0-byte *_UNBALANCED.xml sat next to totals still claiming
                    # a clean Rs 4.7L day.
                    "balance_check": {},
                    "gate_skipped_reasons": [],
                    "skipped_totals": {},
                    "unverified_count": 0,
                    "builder_version": 2,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "consumed": False,
                }},
                upsert=True,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] poison tally_exports write failed for {sid}: {e}")

    async def _build_tally_export_legacy(
        self, ds_dt, de_dt, export_date_iso, orders_coll, export_coll
    ) -> SyncResult:
        """Single-row chain-wide export — used when StoreRepository
        is unavailable so we never silently skip the export. Mirrors
        the pre-I-6 behavior.

        Takes the caller's ALREADY-RESOLVED naive-UTC IST-day bounds and row
        key (BUG-104): computing its own would let the fallback path drift
        back to the UTC day the per-store path no longer uses."""
        # Dual-type created_at match: orders persist created_at as a naive-UTC BSON
        # datetime (POS + online), but legacy online orders wrote ISO strings -- a
        # Date range never matches a string field (Mongo type bracketing), so $or
        # both shapes to avoid silently dropping either from the export.
        try:
            todays_orders = list(orders_coll.find({
                "$or": [
                    {"created_at": {"$gte": ds_dt, "$lt": de_dt}},
                    {"created_at": {"$gte": ds_dt.isoformat(), "$lt": de_dt.isoformat()}},
                ],
                "status": {"$in": SALE_DONE_STATUSES},
            }))
        except Exception as e:
            return SyncResult(ok=False, provider="tally", kind="export", error=str(e))

        if not todays_orders:
            return SyncResult(ok=True, provider="tally", kind="export",
                              notes="No completed orders today (legacy path)")
        legacy_meta = {"store_id": None, "store_code": "CHAIN", "store_name": "CHAIN"}
        try:
            xml, priced, rejected = tally_build_day_voucher_xml_checked(
                self.db, todays_orders
            )
        except (TallyExportError, ValueError, TypeError) as e:
            # Same money gate as the per-store path: emit nothing, fail loud --
            # and POISON any prior row so it cannot keep downloading green.
            logger.error("[NEXUS] Tally legacy export ABORTED: %s", e)
            self._write_poison_export_row(
                export_coll, export_date_iso, None, legacy_meta, str(e)
            )
            return SyncResult(ok=False, provider="tally", kind="export",
                              error=f"Tally voucher gate rejected the export: {e}")
        if rejected:
            logger.error(
                "[NEXUS] Tally legacy export QUARANTINED %d order(s): %s",
                len(rejected),
                "; ".join(f"{r['order_id']}: {r['reason']}" for r in rejected[:5]),
            )
        # Scoped to the vouchers actually in the file, not to every order looked at.
        balance = validate_voucher_balance(priced)
        try:
            # UPSERT on (export_date, store_id=None): `insert_one` accumulated a
            # duplicate chain-wide row for the same day on every re-run.
            export_coll.update_one(
                {"export_date": export_date_iso, "store_id": None},
                {"$set": {
                    "agent_id": self.agent_id,
                    "export_date": export_date_iso,
                    "store_id": None,
                    "voucher_count": len(priced),
                    "xml": xml,
                    "unverified_count": balance.get("unverified_count", 0),
                    "gate_skipped_orders": [r["order_id"] for r in rejected],
                    "gate_skipped_reasons": rejected[:20],
                    "gate_error": "",
                    "builder_version": 2,
                    "balanced": bool(balance["ok"]) and not rejected,
                    "balance_check": balance,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "consumed": False,
                }},
                upsert=True,
            )
        except Exception as e:
            return SyncResult(ok=False, provider="tally", kind="export",
                              error=f"tally_exports write failed: {e}")

        if rejected:
            return SyncResult(
                ok=False, provider="tally", kind="export",
                items_synced=len(priced),
                error=(
                    f"Tally voucher gate quarantined {len(rejected)} order(s): "
                    + ", ".join(r["order_id"] for r in rejected[:5])
                ),
                notes="Row written and marked UNBALANCED with gate_skipped_orders",
            )
        return SyncResult(
            ok=True, provider="tally", kind="export",
            items_synced=len(priced),
            notes=f"Legacy chain-wide export: {len(priced)} voucher(s)",
        )

    async def _record_sync_runs(self, runs: List[Dict[str, Any]]):
        coll = self.get_collection("sync_runs")
        if coll is None:
            return
        try:
            for r in runs:
                coll.insert_one({**r, "agent_id": self.agent_id})
        except Exception as e:
            logger.warning(f"[NEXUS] Failed to record sync_runs: {e}")

    async def _emit_sync_failed(self, integ_type: str, error: str):
        from ..registry import dispatch_event
        try:
            await dispatch_event(
                "sync.failed",
                {"integration": integ_type, "error": error or "unknown"},
                source=self.agent_id,
            )
        except Exception:
            pass

    async def on_event(self, event: str, payload: Dict[str, Any]):
        """
        Webhook events — Phase I-2.

        Two payload shapes are handled here:

        1. {"webhook_id": <uuid>, "vendor": "razorpay|shopify|shiprocket"}
           Emitted by `api/routers/webhooks.py` after a signed inbound POST.
           We look up the inbox row, dispatch to the vendor-specific
           handler stub, and mark the row processed=true.

        2. {"integration": "shopify"}  (legacy / scheduler-style)
           Older callers that just want to nudge a poll. We re-run the
           integration's sync.
        """
        if event != "webhook.received":
            return

        webhook_id = payload.get("webhook_id")
        vendor = payload.get("vendor") or payload.get("integration")

        if webhook_id and vendor:
            await self._handle_inbox_webhook(webhook_id, vendor)
            return

        # Legacy/scheduler shape — just trigger a sync.
        if vendor:
            logger.info(f"[NEXUS] Webhook nudge for {vendor} — running sync")
            await self._run_integration_sync(vendor)

    # SF03: an inbox row moves received -> processing -> succeeded | failed |
    # dead. `processed` keeps its old meaning for every existing reader: True =
    # the work is DONE (succeeded, or an explicit terminal skip written by the
    # receiver). A handler failure leaves processed=False with status=failed,
    # the error and the attempt count, so a vendor redelivery
    # (webhooks._duplicate_response) or the hourly retry sweep re-runs it; after
    # WEBHOOK_MAX_ATTEMPTS it parks as status=dead (dead letter: counted in the
    # failed-webhooks number on the SUPERADMIN sync-health card and listed in
    # that route's webhooks.dead_letters) and nothing re-runs it again; ONE
    # open task per provider tells an admin (_raise_dead_webhook_task).
    WEBHOOK_MAX_ATTEMPTS = 5
    # A drain that died mid-run (worker killed) leaves status=processing; after
    # this lease another drain may claim it. Business handlers keep their own
    # idempotency claims, so a late second run cannot double-apply.
    WEBHOOK_PROCESSING_LEASE = timedelta(minutes=15)

    async def _handle_inbox_webhook(self, webhook_id: str, vendor: str):
        """
        Claim the inbox row, hand off to the vendor handler, record the outcome.

        Stays fail-soft: a missing inbox row, a handler exception, or a
        Mongo update failure is logged but never raised -- the agent loop
        must keep ticking. A handler exception is RECORDED (status=failed),
        never turned into success.
        """
        coll = self.get_collection("webhook_inbox")
        if coll is None:
            logger.warning(f"[NEXUS] webhook_inbox collection unavailable — cannot drain {webhook_id}")
            return

        import uuid

        from pymongo import ReturnDocument

        now = datetime.now(timezone.utc)
        # This drain's fence: the outcome write lands only while the row still
        # carries it, so a drain that outlived its lease (another took the row
        # over) can never overwrite the newer run's outcome.
        claim = uuid.uuid4().hex
        try:
            # Atomic claim: only a row that is not done, not dead and not
            # freshly in flight elsewhere. Terminal skips carry processed=True,
            # so they are never claimed.
            doc = coll.find_one_and_update(
                {
                    "webhook_id": webhook_id,
                    "processed": {"$ne": True},
                    "status": {"$ne": "dead"},
                    "$or": [
                        {"status": {"$ne": "processing"}},
                        {"processing_at": {"$lt": now - self.WEBHOOK_PROCESSING_LEASE}},
                    ],
                },
                {"$set": {"status": "processing", "processing_at": now, "claim": claim},
                 "$inc": {"attempts": 1}},
                return_document=ReturnDocument.AFTER,
            )
        except Exception as e:
            logger.warning(f"[NEXUS] inbox claim failed for {webhook_id}: {e}")
            return

        if not doc:
            # Missing (swept), already done, dead, or being drained right now.
            logger.info(f"[NEXUS] inbox row {webhook_id} not claimable (done, dead, in flight or missing)")
            # A dead row whose Admin alert never landed raises it now (D55).
            self._settle_dead_alerts(coll, {"webhook_id": webhook_id}, vendor)
            return

        webhook_payload = doc.get("payload") or {}
        handler_error: str = ""
        terminal = False
        outcome = None
        try:
            if vendor == "razorpay":
                outcome = await self._handle_razorpay_webhook(webhook_payload)
            elif vendor == "shopify":
                # Stash the inbox headers so the handler can read the Shopify
                # topic (orders/create) + the X-Shopify-Webhook-Id for the
                # idempotent ingestion, WITHOUT changing the handler's 1-arg
                # call signature (the handler still takes just `payload`).
                self._current_webhook_headers = doc.get("headers") or {}
                await self._handle_shopify_webhook(webhook_payload)
            elif vendor == "shiprocket":
                await self._handle_shiprocket_webhook(webhook_payload)
            elif vendor == "msg91":
                # L1-F26: the msg91 receiver runs this interpreter inline on
                # arrival; a row it could not finish (status=failed, or a run
                # that died) is retried here. It raises on an unapplied effect.
                # Without this branch the sweep parked such a row as
                # "unknown_vendor" -> processed, i.e. deduped for ever.
                from api.routers.webhooks import _process_msg91_events

                outcome = _process_msg91_events(
                    str(doc.get("channel") or ""), webhook_payload
                )
            elif vendor == "whatsapp":
                # 1416-P2a/P2b: one row per inbound Meta message. The receiver
                # runs this interpreter inline; a message it could not finish
                # is finished here, and its intent is applied exactly once
                # (the row carries intent_applied_at). Raises when unapplied.
                from api.routers.webhooks import _process_whatsapp_message

                outcome = await _process_whatsapp_message(coll, doc, claim)
            else:
                # Explicit terminal skip: no retry can grow a handler.
                terminal = True
                handler_error = f"unknown_vendor:{vendor}"
                logger.warning(f"[NEXUS] no handler for vendor={vendor!r} (webhook_id={webhook_id})")
        except Exception as e:
            handler_error = f"{type(e).__name__}: {e}"
            logger.warning(f"[NEXUS] {vendor} handler raised on {webhook_id}: {e}")

        done_at = datetime.now(timezone.utc).isoformat()
        attempts = int(doc.get("attempts") or 1)
        dead = False
        if terminal:
            update = {"$set": {"processed": True, "processed_at": done_at,
                               "status": "skipped", "handler_error": handler_error}}
        elif not handler_error:
            update = {"$set": {"processed": True, "processed_at": done_at,
                               "status": "succeeded",
                               **({"outcome": outcome} if outcome else {})},
                      "$unset": {"handler_error": ""}}
        else:
            dead = attempts >= self.WEBHOOK_MAX_ATTEMPTS
            update = {"$set": {"processed": False, "status": "dead" if dead else "failed",
                               "handler_error": handler_error[:500],
                               "failed_at": done_at,
                               # The Admin alert is owed by the SAME write that
                               # parks the row dead (D55): cleared only once an
                               # open task names it (_settle_dead_alerts).
                               **({"alert_pending": True} if dead else {})}}
            if dead:
                logger.error(
                    f"[NEXUS] {vendor} webhook {webhook_id} DEAD after {attempts} attempts: {handler_error}"
                )
        try:
            res = coll.update_one({"webhook_id": webhook_id, "claim": claim}, update)
            if not getattr(res, "matched_count", 1):
                logger.warning(
                    f"[NEXUS] {webhook_id}: outcome not written -- another drain took "
                    f"the row over after this one's lease ran out"
                )
        except Exception as e:
            logger.warning(f"[NEXUS] outcome update failed on {webhook_id}: {e}")
        if dead:
            # Parked dead: nothing retries the webhook again, so its alert is
            # raised now -- or, if that fails (or the outcome write's answer
            # was lost), by the next drain of the row / the hourly sweep.
            self._settle_dead_alerts(coll, {"webhook_id": webhook_id}, vendor)

    def _settle_dead_alerts(self, coll, match: Dict[str, Any], vendor: Optional[str] = None,
                            limit: int = 50) -> None:
        """A row parked dead owes an Admin alert (D13) until an open task names
        it. The obligation is stored ON the row (alert_pending, written by the
        write that parks it dead), so a task insert that failed or a drain that
        died between the two writes is raised again here, from the next drain
        of the row or the hourly sweep (D55). Fail-soft."""
        try:
            # Least recently tried first (never tried = no alert_tried_at =
            # first): a row whose alert keeps failing moves to the back, so it
            # can never fill the sweep's window and starve the rest.
            rows = list(coll.find({**match, "status": "dead", "alert_pending": True})
                        .sort("alert_tried_at", 1).limit(limit))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] pending dead-webhook alerts not read: {e}")
            return
        for row in rows:
            wid = row.get("webhook_id")
            if not self._raise_dead_webhook_task(
                row.get("vendor") or vendor or "", wid, row,
                str(row.get("handler_error") or ""), int(row.get("attempts") or 0),
            ):
                try:  # still owed: asked again next time, behind the others
                    coll.update_one({"webhook_id": wid, "alert_pending": True},
                                    {"$set": {"alert_tried_at": datetime.now(timezone.utc).isoformat()}})
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[NEXUS] dead-webhook alert retry for {wid} not queued: {e}")
                continue
            try:
                coll.update_one({"webhook_id": wid, "alert_pending": True},
                                {"$unset": {"alert_pending": ""},
                                 "$set": {"alert_raised_at": datetime.now(timezone.utc).isoformat()}})
            except Exception as e:  # noqa: BLE001 -- re-raising later only re-finds the task
                logger.warning(f"[NEXUS] dead-webhook alert for {wid} raised, not marked: {e}")

    def _raise_dead_webhook_task(
        self, vendor: str, webhook_id: str, doc: Dict[str, Any], handler_error: str, attempts: int
    ) -> bool:
        """A webhook parked dead is retried by nothing, so a person must see
        it (audit L1-F29, decision D13). ONE open task per provider for an
        admin, on the Tasks board every other background failure uses
        (task_triggers.create_system_task, deduped on its source_ref). While
        that task is open a later dead webhook from the same provider opens no
        second one: it is added as a line to the open task, so an outage that
        parks forty rows is one item that names them. Fail-soft: the drain
        must keep ticking.

        True once an open task names this webhook (created, joined, or already
        listed: a replay after a lost acknowledgement adds nothing). False when
        that could not be written or checked -- the caller keeps the alert owed.
        One task per episode (D55): its id is the next episode number -- one
        past the HIGHEST episode id still stored for the provider, read BEFORE
        the open-task read -- so two drains raising at once insert the SAME id,
        the database refuses the second and it joins the first; a closed task
        makes the next episode. (A count of the ref's tasks stalled for good
        once an earlier episode was deleted: the count landed on ids still
        stored, every insert collided, Codex 1412-round2 R2-B.)

        Every webhook is NAMED on the task, however many there are (Codex
        1412-round2 R2-A): past the readable length its line is cut to the
        topic and id, never dropped -- a webhook the task does not name is
        never reported alerted."""
        try:
            from api.services.task_triggers import (
                _ACTIVE,
                _person_holding,
                active_tasks,
                create_system_task,
            )
            from database.repositories.task_repository import TaskRepository

            tasks = self.get_collection("tasks")
            if tasks is None:
                return False
            repo = TaskRepository(tasks)
            ref = f"webhook_dead_letter:{vendor}"
            name = str(vendor or "provider").capitalize()
            # Any stored shape: a classic MSG91 SMS report body is a JSON LIST,
            # and a topic read that raised kept that row's alert owed for good.
            headers, payload = doc.get("headers"), doc.get("payload")
            topic = (
                (headers.get("x-shopify-topic") if isinstance(headers, dict) else None)
                or (payload.get("event") if isinstance(payload, dict) else None)
                or doc.get("channel")
                or "unknown type"
            )
            line = f"{topic}, id {webhook_id}. Last error: {handler_error[:200]}"
            prefix = f"TSK-DEADLETTER-{str(vendor).upper()}-"
            for _ in range(3):
                stored = tasks.find({"_id": {"$regex": f"^{re.escape(prefix)}[0-9]+$"}}, {"_id": 1})
                episode = max((int(str(t["_id"])[len(prefix):]) for t in stored), default=0) + 1
                task = next(iter(active_tasks(repo, ref)), None)
                if task is not None:
                    text = str(task.get("description") or "")
                    if f"id {webhook_id}." in text:
                        return True  # already listed (a replay after a lost answer)
                    # Past the readable length: the id and topic only, never dropped.
                    more = line if len(text) < 4000 else f"{topic}, id {webhook_id}"
                    # Still open AND unchanged: closing a task leaves its text
                    # alone, so a text-only check let a late line land on a
                    # task an Admin had just closed (no open task named it).
                    if repo.update_if(task.get("task_id"),
                                      {"description": task.get("description"),
                                       "status": {"$in": sorted(_ACTIVE)}},
                                      {"description": f"{text} Also not processed: {more}."}):
                        return True
                    continue  # changed or closed first: read again (none open = next episode)
                if create_system_task(
                    repo,
                    title=f"{name} notification not processed after {attempts} tries",
                    description=(
                        f"IMS stopped retrying a {name} notification after {attempts} failed "
                        "tries. What it was meant to do (book or update an order, a refund, "
                        "a cancellation, a delivery update, a payment) has NOT been applied "
                        f"in IMS: check that record against {name} and correct it, or ask "
                        "for the notification to be re-run. Close this task when every "
                        f"notification listed here is dealt with. Not processed: {line}."
                    ),
                    priority="P2",
                    category="Integrations",
                    store_id=None,
                    dedupe_ref=ref,
                    assigned_to=_person_holding("ADMIN", None, any_store=True),
                    extra={
                        # msg91 / WhatsApp rows reach here too since #1416:
                        # only a Shopify alert links to the Shopify screen.
                        **({"link": "/online-store/shopify"} if vendor == "shopify" else {}),
                        "payload": {"vendor": vendor, "webhook_id": webhook_id, "topic": topic},
                    },
                    # Deterministic: a second drain raising the same episode is
                    # refused by the database, then joins the task (D55).
                    task_id=f"{prefix}{episode}",
                ):
                    return True
                # Not written (lost a race, failed, or written with its answer
                # lost): the next pass reads the open task again.
            return False
        except Exception as e:  # noqa: BLE001 - a missing task never stops the drain
            logger.warning(f"[NEXUS] dead-webhook task not raised for {webhook_id}: {e}")
            return False

    async def _retry_failed_webhooks(self, limit: int = 50):
        """Bounded retry: re-run inbox rows whose handler FAILED (not dead, not
        skipped), and rows a drain was killed in (a deploy or restart left them
        status=processing past the lease -- the drain's claim takes those over).
        Called from the hourly tick, so the tick is the back-off. Fail-soft.
        Also raises every dead row's Admin alert still owed (D55)."""
        coll = self.get_collection("webhook_inbox")
        if coll is None:
            return
        self._settle_dead_alerts(coll, {}, limit=limit)
        abandoned = datetime.now(timezone.utc) - self.WEBHOOK_PROCESSING_LEASE
        try:
            rows = list(
                coll.find({"processed": {"$ne": True},
                           "$or": [{"status": "failed"},
                                   {"status": "processing",
                                    "processing_at": {"$lt": abandoned}}]},
                          {"webhook_id": 1, "vendor": 1})
                .sort("received_at", 1)
                .limit(limit)
            )
        except Exception as e:
            logger.warning(f"[NEXUS] failed-webhook sweep query failed: {e}")
            return
        for row in rows:
            if row.get("webhook_id") and row.get("vendor"):
                await self._handle_inbox_webhook(row["webhook_id"], row["vendor"])

    # ------------------------------------------------------------------
    # Vendor-specific handlers — stubs for now. Each one is the logical
    # entry point for "translate this vendor envelope into an IMS-side
    # mutation". MVP: log the event type. Phase I-3 will fill in:
    #   razorpay:  payment.captured -> mark order PAID, refund.created -> mark REFUNDED
    #   shopify:   orders/create -> sync inbound order, products/update -> refresh catalog mirror
    #   shiprocket: shipment status -> update order.tracking_status
    # ------------------------------------------------------------------

    async def _handle_razorpay_webhook(self, payload: Dict[str, Any]):
        """Post THIS row's payment (L2-PAYMENT-F01): the one reconcile, the
        same for inline and queued delivery. A bill it names but cannot credit
        raises, so the row records failed (retried, then dead) -- never
        succeeded with no tender. Returns the outcome stamped on the row."""
        evt = payload.get("event") or payload.get("type") or "unknown"
        logger.info(f"[NEXUS] razorpay webhook event={evt}")
        from api.services.upi_qr import reconcile_razorpay_event

        return reconcile_razorpay_event(self.db, payload)

    # Shopify ORDER topics the mapper handles. orders/create + orders/paid create
    # the IMS order (count-once); orders/updated + orders/cancelled SYNC the status
    # of the order already booked (the mapper never creates a 2nd for the same id).
    _SHOPIFY_ORDER_TOPICS = (
        "orders/create",
        "orders/paid",
        "orders/updated",
        "orders/cancelled",
        "orders/fulfilled",
        "orders/partially_fulfilled",
    )

    # BVI-retirement phase 0: the non-order Shopify topics IMS must handle once BVI
    # is retired. A dispatch table (topic -> handler-method name) replaces the old
    # blanket "non-order topics just log" early-return. Each handler is fail-soft.
    #   refunds/create      -> GST credit note (output-tax reversal) + stock restock
    #   fulfillments/*      -> reconcile shipped/tracking onto the IMS online order
    #   customers/*         -> upsert into IMS CRM (dedupe on mobile/email, merge)
    #   orders/delete       -> VOID the IMS online order (soft; never hard-delete)
    #   customers/delete    -> flag the IMS customer for data erasure (keep history)
    #   app/uninstalled     -> loud alert + integration-health record (token gone)
    _SHOPIFY_TOPIC_HANDLERS = {
        "refunds/create": "_handle_shopify_refund_topic",
        "fulfillments/create": "_handle_shopify_fulfillment_topic",
        "fulfillments/update": "_handle_shopify_fulfillment_topic",
        "customers/create": "_handle_shopify_customer_topic",
        "customers/update": "_handle_shopify_customer_topic",
        "orders/delete": "_handle_shopify_order_delete_topic",
        "customers/delete": "_handle_shopify_customer_delete_topic",
        "app/uninstalled": "_handle_shopify_app_uninstalled_topic",
        "checkouts/create": "_handle_shopify_checkout_topic",
        "checkouts/update": "_handle_shopify_checkout_topic",
    }

    # Catalog / collection / inventory reverse-sync is CONSCIOUSLY UNBUILT (owner
    # policy = edit-only-in-IMS: products, collections and stock levels are edited
    # in IMS and pushed OUT to Shopify, never pulled back). We match these topic
    # families so they log a clear, greppable "intentionally ignored" line rather
    # than falling through as an anonymous no-op.
    _SHOPIFY_EDIT_ONLY_PREFIXES = (
        "products/",
        "collections/",
        "inventory_levels/",
        "inventory_items/",
        "product_listings/",
    )

    async def _handle_shopify_webhook(self, payload: Dict[str, Any]):
        """Route a verified Shopify webhook to the right IMS handler via the
        topic dispatch table.

        For the seller's own bettervision.in storefront, IMS is the GST invoice
        system-of-record. ORDER topics route through api.services.online_order_
        mapper (the SINGLE authoritative Shopify-order -> IMS-order mapper); the
        non-order topics IMS took over from BVI (refunds / fulfillments /
        customers) route through their dedicated services. Catalog / collection /
        inventory topics are intentionally ignored (edit-only-in-IMS) but LOGGED so
        the choice is greppable, not silent.

        The Shopify topic + X-Shopify-Webhook-Id are read from the inbox headers
        stashed on `self._current_webhook_headers` by `_handle_inbox_webhook`
        (kept off the call signature so the existing 1-arg handler contract is
        preserved). They also fall back to fields on the payload body.

        Failures are NOT swallowed (SF03): a handler that raises, or whose service
        reports {"status": "error"} / an "exception:" reason, re-raises so
        `_handle_inbox_webhook` records the row as failed and it is retried.
        Handlers still SIMULATE when the DB is unavailable.
        """
        headers = getattr(self, "_current_webhook_headers", None)
        headers = headers if isinstance(headers, dict) else {}
        topic = (
            payload.get("topic")
            or payload.get("event")
            or headers.get("x-shopify-topic")
            or "unknown"
        )
        logger.info(f"[NEXUS] shopify webhook topic={topic}")
        t = str(topic).strip().lower()

        # Order topics keep their existing mapper path (count-once + status sync).
        if t in self._SHOPIFY_ORDER_TOPICS:
            await self._dispatch_shopify_order(payload, str(topic), headers)
            return

        # Non-order topics IMS now owns (BVI-retirement phase 0).
        handler_name = self._SHOPIFY_TOPIC_HANDLERS.get(t)
        if handler_name is not None:
            handler = getattr(self, handler_name, None)
            if handler is not None:
                await handler(payload, str(topic))
                return

        # Catalog / collection / inventory reverse-sync: consciously unbuilt.
        if t.startswith(self._SHOPIFY_EDIT_ONLY_PREFIXES):
            logger.info(
                "[NEXUS] shopify topic=%s intentionally ignored under "
                "edit-only-in-IMS policy (catalog/inventory reverse-sync "
                "consciously unbuilt)",
                topic,
            )
            return

        # Anything else: an unmapped topic. Log so it is greppable, do nothing.
        logger.info("[NEXUS] shopify topic=%s has no IMS handler -- ignored", topic)

    async def _dispatch_shopify_order(self, payload, topic: str, headers: Dict[str, Any]):
        """Translate a verified Shopify ORDER webhook into a canonical IMS order
        via api.services.online_order_mapper (Phase 3b):
          * orders/create + orders/paid -> idempotently create an IMS order tagged
            channel='ONLINE' with a consecutive GST tax invoice (per-line HSN +
            taxable + tax, IGST vs CGST+SGST by place of supply), AFTER resolving
            each Shopify variant -> catalog_variants -> the IMS sku and matching /
            creating the IMS customer.
          * orders/updated + orders/cancelled -> SYNC the existing order's
            payment / fulfillment / lifecycle status (NEVER a 2nd order).
        A replayed delivery (same Shopify order id or same X-Shopify-Webhook-Id)
        creates NOTHING further -- revenue is never double-counted. Fail-soft."""
        try:
            # Through the routing door (multi-location PR 5): Shopify's
            # assigned location decides the shop that ships + bills the order.
            from api.services.online_fulfillment_route import map_routed_order

            result = await map_routed_order(
                payload,
                self.db,
                webhook_id=headers.get("x-shopify-webhook-id"),
                topic=str(topic),
            )
            logger.info(
                "[NEXUS] shopify order map -> status=%s ims_order=%s invoice=%s "
                "customer=%s store=%s",
                result.get("status"),
                result.get("order_id"),
                result.get("invoice_number"),
                result.get("customer_id"),
                result.get("store_id"),
            )
            _raise_if_failed(result)
            if result.get("status") in ("duplicate", "replayed") and not result.get("order_id"):
                # Backstop: "already booked" with no order behind it is not done.
                raise RuntimeError(f"order {result.get('status')} with no IMS order")
        except Exception as e:  # noqa: BLE001 - logged here, recorded by the inbox drain
            logger.warning(f"[NEXUS] shopify order mapping failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_refund_topic(self, payload: Dict[str, Any], topic: str):
        """refunds/create -> GST credit note (output-tax reversal) + stock restock,
        via api.services.shopify_refund. DEFAULT routes to an accountant review
        queue; full auto-credit-note+restock is DARK behind SHOPIFY_REFUND_AUTO.
        Idempotent on the Shopify refund id. Fail-soft."""
        try:
            from api.services.shopify_refund import handle_shopify_refund

            headers = getattr(self, "_current_webhook_headers", None)
            headers = headers if isinstance(headers, dict) else {}
            result = handle_shopify_refund(
                self.db,
                payload,
                webhook_id=headers.get("x-shopify-webhook-id"),
                topic=str(topic),
            )
            logger.info(
                "[NEXUS] shopify refund -> status=%s refund=%s order=%s gross=%s",
                result.get("status"),
                result.get("refund_id"),
                result.get("order_id"),
                result.get("gross_refund"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001 - logged here, recorded by the inbox drain
            logger.warning(f"[NEXUS] shopify refund handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_fulfillment_topic(self, payload: Dict[str, Any], topic: str):
        """fulfillments/create + fulfillments/update -> reconcile shipped status +
        tracking onto the matching IMS online order, via
        api.services.shopify_fulfillment. Fail-soft if the order isn't found."""
        try:
            from api.services.shopify_fulfillment import reconcile_fulfillment

            result = reconcile_fulfillment(self.db, payload, topic=str(topic))
            logger.info(
                "[NEXUS] shopify fulfilment -> status=%s order=%s fulfilment=%s "
                "order_status=%s",
                result.get("status"),
                result.get("order_id"),
                result.get("fulfillment_id"),
                result.get("order_status"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] shopify fulfilment handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_customer_topic(self, payload: Dict[str, Any], topic: str):
        """customers/create + customers/update -> upsert into the IMS CRM (dedupe
        on mobile/email, merge don't clobber), via api.services.shopify_customer_
        sync. Fail-soft."""
        try:
            from api.services.shopify_customer_sync import upsert_shopify_customer

            result = upsert_shopify_customer(self.db, payload, topic=str(topic))
            logger.info(
                "[NEXUS] shopify customer -> status=%s customer=%s shopify_id=%s",
                result.get("status"),
                result.get("customer_id"),
                result.get("shopify_customer_id"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] shopify customer handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_checkout_topic(self, payload: Dict[str, Any], topic: str):
        """checkouts/create + checkouts/update -> upsert the raw essentials of an
        abandoned checkout (contact + line summary + totals, consent-aware, NO
        marketing send) into abandoned_checkouts keyed on the checkout token, via
        api.services.shopify_checkout_capture. Idempotent. Fail-soft."""
        try:
            from api.services.shopify_checkout_capture import capture_checkout

            result = capture_checkout(self.db, payload, topic=str(topic))
            logger.info(
                "[NEXUS] shopify checkout -> status=%s token=%s items=%s",
                result.get("status"),
                result.get("token"),
                result.get("item_count"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] shopify checkout handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_order_delete_topic(self, payload: Dict[str, Any], topic: str):
        """orders/delete -> VOID the matching IMS online order (soft status change +
        shopify_deleted_at stamp; NEVER hard-delete), via
        api.services.shopify_order_delete. Idempotent on the shopify_deleted_at
        marker. Fail-soft if the order isn't found."""
        try:
            from api.services.shopify_order_delete import handle_shopify_order_delete

            result = handle_shopify_order_delete(self.db, payload, topic=str(topic))
            logger.info(
                "[NEXUS] shopify order delete -> status=%s order=%s shopify_order=%s",
                result.get("status"),
                result.get("order_id"),
                result.get("shopify_order_id"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] shopify order delete handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_customer_delete_topic(self, payload: Dict[str, Any], topic: str):
        """customers/delete -> flag the matching IMS customer for data erasure
        (shopify_erasure_requested + timestamp; NEVER hard-delete PII-linked
        history), via api.services.shopify_customer_delete. Idempotent. Fail-soft."""
        try:
            from api.services.shopify_customer_delete import handle_shopify_customer_delete

            result = handle_shopify_customer_delete(self.db, payload, topic=str(topic))
            logger.info(
                "[NEXUS] shopify customer delete -> status=%s customer=%s shopify_id=%s",
                result.get("status"),
                result.get("customer_id"),
                result.get("shopify_customer_id"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] shopify customer delete handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shopify_app_uninstalled_topic(self, payload: Dict[str, Any], topic: str):
        """app/uninstalled -> LOUD log + integration-health/alert record + a HIGH
        audit alert that the Shopify connection is gone (access token revoked), via
        api.services.shopify_app_uninstall. Idempotent (the HIGH alert fires once).
        Fail-soft."""
        try:
            from api.services.shopify_app_uninstall import handle_shopify_app_uninstalled

            result = await handle_shopify_app_uninstalled(self.db, payload, topic=str(topic))
            logger.error(
                "[NEXUS] shopify APP UNINSTALLED -> status=%s shop=%s alerted=%s",
                result.get("status"),
                result.get("shop"),
                result.get("alerted"),
            )
            _raise_if_failed(result)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NEXUS] shopify app-uninstalled handling failed: {e}")
            raise  # SF03: the inbox row records the failure

    async def _handle_shiprocket_webhook(self, payload: Dict[str, Any]):
        """A signed Shiprocket status push. A courier DELIVERED on a known AWB
        is the delivery: the ONE transition table (online_order_status)
        decides. Field names are Shiprocket's documented ones (awb,
        current_status); the hourly poll is the path that is known to work."""
        from api.services.online_order_status import DELIVER, apply_fact, courier_fact
        from api.services.shopify_fulfillment import awb_filter

        evt = payload.get("current_status") or payload.get("event") or "unknown"
        logger.info(f"[NEXUS] shiprocket webhook status={evt}")
        awb = str(payload.get("awb") or "").strip()
        if not awb or courier_fact(payload.get("current_status")) != DELIVER:
            return
        orders = self.get_collection("orders")
        order = orders.find_one(awb_filter(awb)) if orders is not None else None
        if order and apply_fact(self.db, order, DELIVER, source="SHIPROCKET_WEBHOOK").get("failed"):
            # SF03: nothing was written; record the row as failed so it is
            # retried (the status claim makes a repeat DELIVER a no-op).
            raise RuntimeError(f"shiprocket DELIVER not applied for awb={awb}")

    async def run(self, query: str, context: AgentContext) -> AgentResponse:
        """On-demand: report recent sync runs."""
        coll = self.get_collection("sync_runs")
        if coll is None:
            return AgentResponse(success=False, agent_id=self.agent_id, message="sync_runs collection unavailable")
        try:
            recent = list(coll.find({"agent_id": self.agent_id}, {"_id": 0}).sort("ran_at", -1).limit(20))
        except Exception as e:
            return AgentResponse(success=False, agent_id=self.agent_id, message=str(e))
        return AgentResponse(
            success=True,
            agent_id=self.agent_id,
            data={"recent_syncs": recent, "session_count": self._sync_runs},
            message=f"NEXUS: {len(recent)} recent sync run(s)",
        )
