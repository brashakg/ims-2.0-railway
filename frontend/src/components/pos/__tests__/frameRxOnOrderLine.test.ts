// The bill's Rx on a frame line (DEC05-WORKSHOP-02 residual).
// rr4: a frame-only Rx sale is a prescription order, but only LENS lines
// carried a prescription_id, so the stored order had a FRAME line with no Rx
// and the lab job was built with none. The till sends the bill's Rx on the
// frame the workshop job is built from.
// rr5: that Rx must ride ONLY on a prescription order. The General Counter
// shares the POS store (cart and customer carry across), so an Rx picked on
// Billing is still in the store when the counter rings plain sunglasses as a
// quick sale; a line Rx there made the server send a paid take-away to the
// lab (phantom PENDING job, /ready refused, the sale never handed over).
import { describe, it, expect, vi, beforeEach } from 'vitest';

const quoteBill = vi.fn();
vi.mock('../../../services/api', () => ({
  orderApi: { quoteBill: (...a: unknown[]) => quoteBill(...a) },
}));

import { orderPayloadOf } from '../orderPayload';
import { refreshBillQuote } from '../billQuote';
import { usePOSStore } from '../../../stores/posStore';

const frame = { product_id: 'p-f', name: 'Frame', category: 'FRAME', quantity: 1, unit_price: 3000 };
const sunglass = { product_id: 'p-s', name: 'Sunglass', category: 'SUNGLASS', quantity: 1, unit_price: 2000 };
const lens = {
  product_id: 'lens-1', name: 'Lens', category: 'OPTICAL_LENS', quantity: 1, unit_price: 1000,
  linked_prescription_id: 'rx-lens',
};
const accessory = { product_id: 'p-a', name: 'Case', category: 'ACCESSORIES', quantity: 1, unit_price: 100 };

const lines = (store: any) => orderPayloadOf({ store_id: 'S1', ...store }).items;

describe('the bill Rx rides on the workshop frame of a prescription order only', () => {
  it('a frame-only Rx prescription order stores the Rx on its frame line', () => {
    const [f] = lines({ cart: [frame], prescription: { id: 'rx-1' }, sale_type: 'prescription_order' });
    expect(f.prescription_id).toBe('rx-1');
  });

  it('only the job frame takes it: a second sunglass is not fitted; a lens keeps its own; an accessory never', () => {
    const [f, s, l, a] = lines({
      cart: [frame, sunglass, lens, accessory], prescription: { id: 'rx-1' }, sale_type: 'prescription_order',
    });
    expect(f.prescription_id).toBe('rx-1');
    expect(s.prescription_id).toBeUndefined();
    expect(l.prescription_id).toBe('rx-lens');
    expect(a.prescription_id).toBeUndefined();
  });

  it('a quick sale with an Rx left on the bill sends no line Rx (sunglass or frame)', () => {
    const [s, f] = lines({ cart: [sunglass, frame], prescription: { id: 'rx-1' }, sale_type: 'quick_sale' });
    expect(s.prescription_id).toBeUndefined();
    expect(f.prescription_id).toBeUndefined();
  });

  it('no sale type yet: no line Rx', () => {
    const [s] = lines({ cart: [sunglass], prescription: { id: 'rx-1' } });
    expect(s.prescription_id).toBeUndefined();
  });

  it('no Rx on the bill: the frame line carries none', () => {
    const [f] = lines({ cart: [frame], prescription: null, sale_type: 'prescription_order' });
    expect(f.prescription_id).toBeUndefined();
  });
});

describe('the General Counter with an Rx carried over from Billing (shared store)', () => {
  beforeEach(() => {
    usePOSStore.setState({ cart: [], customer: null, patient: null, prescription: null, sale_type: 'quick_sale' } as never);
    quoteBill.mockReset().mockResolvedValue({ grand_total: 2000, round_off: 0, tax: 0, total_discount: 0 });
  });

  const carriedRxSunglass = () => {
    const s = usePOSStore.getState();
    s.setCustomer({ id: 'c-1', name: 'Asha Verma', phone: '9876543210' } as never);
    s.setPrescription({ id: 'rx-carried', rightEye: {}, leftEye: {} } as never);
    s.addToCart({ ...sunglass, id: 'p-s', price: 2000, mrp: 2000, tax_rate: 18 } as never);
  };

  it('the counter press (quick_sale) sends the sunglass with no prescription_id', () => {
    carriedRxSunglass();
    usePOSStore.getState().setSaleType('quick_sale'); // what GeneralCounterSurface does at press
    const [s] = orderPayloadOf(usePOSStore.getState()).items;
    expect(usePOSStore.getState().prescription?.id).toBe('rx-carried'); // the store is not cleared
    expect(s.prescription_id).toBeUndefined();
  });

  it("the quote prices exactly the sale's lines: no line Rx on a quick sale, the job frame's Rx on a prescription order", async () => {
    carriedRxSunglass();
    usePOSStore.getState().setSaleType('quick_sale');
    await refreshBillQuote();
    expect(quoteBill.mock.calls[0][0].items).toEqual(orderPayloadOf(usePOSStore.getState()).items);
    expect(quoteBill.mock.calls[0][0].items[0].prescription_id).toBeUndefined();

    usePOSStore.getState().setSaleType('prescription_order');
    await refreshBillQuote();
    expect(quoteBill.mock.calls[1][0].items).toEqual(orderPayloadOf(usePOSStore.getState()).items);
    expect(quoteBill.mock.calls[1][0].items[0].prescription_id).toBe('rx-carried');
  });
});
