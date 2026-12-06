// The take-away handover: a completed, paid sale the customer walks out with
// IS the handover, so the order ends DELIVERED with the signed-in user on the
// handover record. Owner ruling 2026-09-04 (general counter) and D157
// (2026-12-05: the same for a fully paid no-lens Billing sale). Home delivery
// and lens/workshop orders are NOT handed over here - they keep Ready ->
// Delivery Counter.
//
// Through the server's existing doors only: /ready (Rx hold + QC gate + atomic
// claim), then /deliver (money gate + the same holds + atomic DELIVERED claim +
// handover record). A failure is LOUD but never un-completes the sale: the
// money is recorded and the order waits in the delivery queue.
import { orderApi } from '../../services/api/sales';

/** The order-note tag a home-delivery bill carries (see the general counter's
 *  withFulfilmentTag). Such a bill is never handed over at the till. */
export const HOME_DELIVERY_TAG = '[HOME DELIVERY]';

export async function handOverTakeaway(
  orderId: string,
  orderNumber: string | undefined,
  user: { id?: string; name?: string } | null | undefined,
): Promise<{ delivered: boolean; warning?: string }> {
  try {
    await orderApi.markReady(orderId);
    const out = await orderApi.deliverOrder(orderId, {
      handover: {
        delivered_by_id: user?.id,
        delivered_by_name: user?.name,
      },
    });
    if (out?.status !== 'DELIVERED') throw new Error(`server answered ${out?.status || 'unknown'}`);
    return { delivered: true };
  } catch (e: any) {
    const detail = typeof e?.detail === 'string' ? e.detail : e?.message;
    return {
      delivered: false,
      warning:
        `Sale ${orderNumber || orderId} is saved and paid, but it could NOT be ` +
        `marked delivered${detail ? `: ${detail}` : ''}. ` +
        'Mark it delivered from the Orders screen so the handover is on record.',
    };
  }
}
