// The till could not create the workshop job (DEC05-WORKSHOP-01).
// The warning used to say "add it manually from the Workshop page" - a screen
// Sales cannot open - and then "the workshop job was not created", which the
// till cannot know (the server's confirm_and_hand_off may already have made it,
// and createJob dedups). It now says only that the till could not confirm the
// job and sends Sales to Orders, with a manager as the fallback.
import { describe, it, expect, beforeEach, vi } from 'vitest';

vi.mock('../../../services/api', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    orderApi: {
      ...(actual.orderApi as object),
      createOrder: vi.fn(),
      addPayment: vi.fn(),
      quoteBill: vi.fn(),
    },
    workshopApi: { ...(actual.workshopApi as object), createJob: vi.fn() },
  };
});

import { orderApi, workshopApi } from '../../../services/api';
import { usePOSStore } from '../../../stores/posStore';
import { submitPosOrder } from '../submitOrder';

describe('the workshop job could not be created at the till', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(orderApi.createOrder).mockResolvedValue({ order_id: 'ord-1', order_number: 'BV-001' } as never);
    vi.mocked(orderApi.addPayment).mockResolvedValue({ payment_id: 'pmt-1' } as never);
    vi.mocked(orderApi.quoteBill).mockResolvedValue({
      grand_total: 3000, subtotal: 3000, taxable: 3000, tax: 0, total_discount: 0, round_off: 0,
    } as never);
    usePOSStore.setState({
      cart: [{ id: 'l-1', product_id: 'p-f', name: 'Frame', sku: 'F', category: 'FRAME', quantity: 1, unit_price: 3000, mrp: 3000, is_optical: true }],
      customer: { id: 'c-1', name: 'Asha Verma', phone: '9876543210' },
      prescription: { id: 'rx-1', rightEye: {}, leftEye: {} },
      sale_type: 'prescription_order',
      store_id: 'BV-BOK-01',
      cart_discount_percent: 0,
      cart_discount_amount: 0,
      cash_tender: null,
      payments: [{ method: 'CASH', amount: 3000, timestamp: '' }],
      pendingLoyaltyRedeem: null,
    } as never);
  });

  it('the sale is saved and the warning sends nobody to a screen Sales cannot open', async () => {
    vi.mocked(workshopApi.createJob).mockRejectedValue(new Error('offline'));
    const res = await submitPosOrder(usePOSStore.getState() as never, 'idem-job-fail');
    expect(res.ok).toBe(true);
    expect(workshopApi.createJob).toHaveBeenCalledTimes(1);
    expect(res.fittingJobId).toBeUndefined();
    expect(res.warning).toContain('this till could not confirm the workshop job');
    expect(res.warning).toContain('open Orders > View the order to check it');
    expect(res.warning).toContain('Orders > View the order > Confirm fitting details');
    expect(res.warning).toContain('if no job shows there, ask a manager to add it from the Workshop screen');
    expect(res.warning).not.toMatch(/job was not created/i);
    expect(res.warning).not.toMatch(/manually from the Workshop page/i);
  });
});
