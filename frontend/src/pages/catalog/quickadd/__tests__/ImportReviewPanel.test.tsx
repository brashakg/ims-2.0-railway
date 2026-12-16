import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const updateProduct = vi.fn();
const approveImport = vi.fn();
const toastError = vi.fn();
const toastSuccess = vi.fn();
vi.mock('../../../../services/api/products', () => ({
  productApi: {
    updateProduct: (...a: unknown[]) => updateProduct(...a),
    approveImport: (...a: unknown[]) => approveImport(...a),
  },
}));
vi.mock('../../../../context/ToastContext', () => ({
  useToast: () => ({ error: toastError, success: toastSuccess, warning: vi.fn() }),
}));

import { ImportReviewPanel } from '../ImportReviewPanel';

const NOTES = [
  { code: 'BRAND_TYPO', message: 'Brand spelled BRUBERRY in TechCherry.', severity: 'warning' as const, suggestion: 'Burberry' },
  { code: 'COST_PLACEHOLDER', message: 'TechCherry cost looks like a placeholder; not imported.', severity: 'info' as const },
];

function show(over: Partial<Parameters<typeof ImportReviewPanel>[0]> = {}) {
  const onApproved = vi.fn();
  render(
    <ImportReviewPanel
      productId="P-IMP-1"
      initialNotes={NOTES}
      source={{ system: 'TECHCHERRY', label: 'FR-BRUBERRY-BE1355-1319-52-METAL', group: 'BURBERRY FRAME', barcodes: ['00020425'] }}
      dirty={false}
      onApproved={onApproved}
      {...over}
    />,
  );
  return { onApproved };
}

describe('Imported product review panel', () => {
  beforeEach(() => {
    updateProduct.mockReset();
    approveImport.mockReset();
    toastError.mockReset();
    toastSuccess.mockReset();
  });

  it('says where it came from and what the import noticed', () => {
    show();
    expect(screen.getByText(/Imported from Techcherry/)).toBeInTheDocument();
    expect(screen.getByText('FR-BRUBERRY-BE1355-1319-52-METAL')).toBeInTheDocument();
    expect(screen.getByText('00020425')).toBeInTheDocument();
    expect(screen.getByText(/BRUBERRY in TechCherry/)).toBeInTheDocument();
    expect(screen.getByText('Burberry')).toBeInTheDocument();
  });

  it('Approve waits for unsaved edits', () => {
    show({ dirty: true });
    expect(screen.getByTestId('import-approve')).toBeDisabled();
    expect(screen.getByText(/Save your changes first/)).toBeInTheDocument();
  });

  it('Approve switches it on and hands back', async () => {
    approveImport.mockResolvedValue({ product_id: 'P-IMP-1', is_active: true });
    const { onApproved } = show();
    fireEvent.click(screen.getByTestId('import-approve'));
    await waitFor(() => expect(onApproved).toHaveBeenCalled());
    expect(approveImport).toHaveBeenCalledWith('P-IMP-1');
    expect(toastSuccess).toHaveBeenCalled();
  });

  it('a refused Approve says why and stays', async () => {
    approveImport.mockRejectedValue(new Error('Finish the product before approving it -- still missing: Colour Code.'));
    const { onApproved } = show();
    fireEvent.click(screen.getByTestId('import-approve'));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(expect.stringMatching(/Colour Code/)));
    expect(onApproved).not.toHaveBeenCalled();
  });

  it('Dismiss saves the notes without that one', async () => {
    updateProduct.mockResolvedValue({});
    show();
    fireEvent.click(screen.getAllByRole('button', { name: /dismiss/i })[0]);
    await waitFor(() => expect(screen.queryByText(/BRUBERRY in TechCherry/)).not.toBeInTheDocument());
    expect(updateProduct).toHaveBeenCalledWith('P-IMP-1', { review_notes: [NOTES[1]] });
  });
});
