// Residual rr4 (DEC05-WORKSHOP-02): a frame-only Rx sale is a prescription
// order (needsWorkshopJob), but only LENS lines carried a prescription_id, so
// the stored order had a FRAME line with no Rx anywhere and the server judged
// it "no lab needed" -- /ready and /deliver then handed it over with no job
// and no QC. The till now sends the bill's Rx on the frame line.
import { describe, it, expect } from 'vitest';
import { orderPayloadOf } from '../orderPayload';

const frame = { product_id: 'p-f', name: 'Frame', category: 'FRAME', quantity: 1, unit_price: 3000 };
const sunglass = { product_id: 'p-s', name: 'Sunglass', category: 'SUNGLASS', quantity: 1, unit_price: 2000 };
const lens = {
  product_id: 'lens-1', name: 'Lens', category: 'OPTICAL_LENS', quantity: 1, unit_price: 1000,
  linked_prescription_id: 'rx-lens',
};
const accessory = { product_id: 'p-a', name: 'Case', category: 'ACCESSORIES', quantity: 1, unit_price: 100 };

const lines = (store: any) => orderPayloadOf({ store_id: 'S1', ...store }).items;

describe('the bill Rx rides on the frame line', () => {
  it('a frame-only Rx sale stores the Rx on its frame line', () => {
    const [f] = lines({ cart: [frame], prescription: { id: 'rx-1' }, sale_type: 'prescription_order' });
    expect(f.prescription_id).toBe('rx-1');
  });

  it('a sunglass line takes it too; a lens keeps its own; an accessory never', () => {
    const [s, l, a] = lines({ cart: [sunglass, lens, accessory], prescription: { id: 'rx-1' } });
    expect(s.prescription_id).toBe('rx-1');
    expect(l.prescription_id).toBe('rx-lens');
    expect(a.prescription_id).toBeUndefined();
  });

  it('no Rx on the bill: the frame line carries none', () => {
    const [f] = lines({ cart: [frame], prescription: null, sale_type: 'quick_sale' });
    expect(f.prescription_id).toBeUndefined();
  });
});
