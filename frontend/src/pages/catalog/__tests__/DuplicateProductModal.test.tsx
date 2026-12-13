// ============================================================================
// IMS 2.0 - DuplicateProductModal tests (duplicate-rescue popup)
// ============================================================================
// Locks the popup contract: shows the EXISTING product from the enriched 409
// payload, Enter fires the default "add a new colour/size" action, Esc fires
// "go back" (the parent leaves the form untouched), the secondary action
// navigates to the existing product, and there is NO "create anyway" path.

import { render, screen, fireEvent } from '@testing-library/react';
import { vi } from 'vitest';
import { DuplicateProductModal } from '../DuplicateProductModal';
import type { DuplicateProductInfo } from '../../../services/api/products';

const INFO: DuplicateProductInfo = {
  product_id: 'P-1',
  sku: 'SGRAYBANRB2140BLK',
  name: 'Ray-Ban RB-2140',
  brand: 'Ray-Ban',
  model: 'RB-2140',
  colour_code: 'BLK',
  size: '52',
  mrp: 5000,
  offer_price: 4500,
  is_active: true,
  catalog_status: 'ACTIVE',
  image_url: '/api/v1/products/image/img-1',
};

function renderModal(overrides: Partial<Parameters<typeof DuplicateProductModal>[0]> = {}) {
  const onAddVariant = vi.fn();
  const onOpenExisting = vi.fn();
  const onClose = vi.fn();
  render(
    <DuplicateProductModal
      info={INFO}
      onAddVariant={onAddVariant}
      onOpenExisting={onOpenExisting}
      onClose={onClose}
      {...overrides}
    />
  );
  return { onAddVariant, onOpenExisting, onClose };
}

afterEach(() => {
  vi.clearAllMocks();
});

describe('DuplicateProductModal', () => {
  it('HQ-UX-05: a cost-only DRAFT reads POS-ready with only the cost pending, no supplier-order instruction', () => {
    // Codex 2026-12-05 + residual p3f1: a Catalogue Manager's save (no cost box)
    // is DRAFT only for the cost. gaps_before_cost is [] so neither a PO nor
    // the website is held -- the popup must not tell them to finish it first.
    renderModal({ info: { ...INFO, catalog_status: 'DRAFT', catalog_gaps: [] } });
    expect(
      screen.getByText('POS-ready. Only the cost price is pending — the first purchase brings it.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/before a supplier order/i)).toBeNull();
    expect(screen.queryByText(/not sellable/i)).toBeNull();
  });

  it('HQ-UX-05: a DRAFT with a real catalogue gap says finish it before a supplier order or the website', () => {
    renderModal({ info: { ...INFO, catalog_status: 'DRAFT', catalog_gaps: ['size'] } });
    expect(
      screen.getByText('POS-ready, catalogue not finished — finish it before a supplier order or the website'),
    ).toBeInTheDocument();
  });

  it('HQ-UX-05: an older server without catalog_gaps gets a neutral note with no instruction', () => {
    renderModal({ info: { ...INFO, catalog_status: 'DRAFT' } });
    expect(screen.getByText('POS-ready, catalogue not finished')).toBeInTheDocument();
    expect(screen.queryByText(/before a supplier order/i)).toBeNull();
  });

  it('shows the existing product name, SKU, colour, size, price and status', () => {
    renderModal();
    expect(screen.getByText('Ray-Ban RB-2140')).toBeInTheDocument();
    expect(screen.getByText('SGRAYBANRB2140BLK')).toBeInTheDocument();
    expect(screen.getByText(/Colour BLK/)).toBeInTheDocument();
    expect(screen.getByText(/Size 52/)).toBeInTheDocument();
    expect(screen.getByText(/MRP ₹5,000/)).toBeInTheDocument();
    expect(screen.getByText(/Offer ₹4,500/)).toBeInTheDocument();
    expect(screen.getByText('Active in your catalog')).toBeInTheDocument();
  });

  it('flags an inactive / draft existing row', () => {
    renderModal({ info: { ...INFO, is_active: false } });
    expect(screen.getByText('Inactive (archived)')).toBeInTheDocument();
  });

  it('offers exactly the three rescue actions — no "create anyway"', () => {
    renderModal();
    expect(
      screen.getByRole('button', { name: /Add a new colour\/size of this model/ })
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: /Open the existing product/ })
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Go back/ })).toBeInTheDocument();
    expect(screen.queryByText(/create anyway/i)).not.toBeInTheDocument();
  });

  it('Enter triggers the default add-variant action', () => {
    const { onAddVariant, onClose } = renderModal();
    fireEvent.keyDown(window, { key: 'Enter' });
    expect(onAddVariant).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('Esc triggers go-back (form left intact by the parent)', () => {
    const { onAddVariant, onClose } = renderModal();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onAddVariant).not.toHaveBeenCalled();
  });

  it('click handlers route to the right callbacks', () => {
    const { onAddVariant, onOpenExisting, onClose } = renderModal();
    fireEvent.click(screen.getByRole('button', { name: /Open the existing product/ }));
    expect(onOpenExisting).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: /Go back/ }));
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(
      screen.getByRole('button', { name: /Add a new colour\/size of this model/ })
    );
    expect(onAddVariant).toHaveBeenCalledTimes(1);
  });

  // Audit C3: the match is a manager's typed-in draft a receipt is holding
  // stock for. The default (Enter / primary) is to FINISH that draft.
  it('an ordered draft leads the cataloguer to finish it', () => {
    const { onAddVariant, onOpenExisting } = renderModal({
      info: { ...INFO, is_active: false, catalog_status: 'DRAFT', provisional: true },
    });
    expect(screen.getByText(/Ordered before it was catalogued/)).toBeInTheDocument();
    fireEvent.keyDown(window, { key: 'Enter' });
    expect(onOpenExisting).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: /Finish the ordered item/ }));
    expect(onOpenExisting).toHaveBeenCalledTimes(2);
    expect(onAddVariant).not.toHaveBeenCalled();
  });

  // R1-64: a draft an admin discarded, typed as another kind of product (the
  // same kind is brought back by the server) -- never a dead "archived".
  it('a discarded draft of another kind says how to bring it back', () => {
    renderModal({
      info: { ...INFO, category: 'FRAME', is_active: false, catalog_status: 'DRAFT', discarded_draft: true },
    });
    expect(screen.getByText(/A discarded draft, ordered before as Frame/)).toBeInTheDocument();
    expect(screen.queryByText(/Inactive \(archived\)/)).toBeNull();
  });

  // One-rule review: it is in neither the catalogue nor the stock list, so a
  // variant of it or "Open the existing product" lead nowhere (the hint offers
  // no link for it either). The way on is back, to choose its kind -- named as
  // the picker names it.
  it('a discarded draft of another kind offers only the way back', () => {
    const { onAddVariant, onOpenExisting, onClose } = renderModal({
      info: { ...INFO, category: 'WATCH', is_active: false, catalog_status: 'DRAFT', discarded_draft: true },
    });
    expect(screen.getByText(/ordered before as Wrist Watch — choose Wrist Watch/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /new colour\/size/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Open the existing product/ })).toBeNull();
    fireEvent.keyDown(window, { key: 'Enter' });
    expect(onAddVariant).not.toHaveBeenCalled();
    expect(onOpenExisting).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
    expect(screen.getByRole('button', { name: /Go back and choose Wrist Watch/ })).toBeInTheDocument();
  });

  it('busy disables the actions and suppresses the Enter shortcut', () => {
    const { onAddVariant } = renderModal({ busy: true });
    fireEvent.keyDown(window, { key: 'Enter' });
    expect(onAddVariant).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: /Loading/ })).toBeDisabled();
  });
});
