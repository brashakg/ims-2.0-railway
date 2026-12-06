// ============================================================================
// D161 / UXP-26 frontend half (Codex re-audit 2026-12-05).
// - Intake and detail edit offer NOT KNOWN on the seven visitor-detail fields
//   and submit it (the backend test proves the API accepts it).
// - The intake no-phone warning shows the SAME sentence the follow-up picker
//   shows (walkoutRules.NO_PHONE_FOLLOWUP_COPY).
// - The intake header separates logging a walkout, scheduling a follow-up and
//   the General Counter "+1 walk-in" count.
//
// Discriminating power: with the WALKOUT_* arrays / WALKOUT_YES_NO, the intake
// copy or the detail page reverted to base, these cases fail.
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import type { Walkout } from '../../../types';

const createWalkout = vi.fn();
const getWalkout = vi.fn();
const updateWalkout = vi.fn();
vi.mock('../../../services/api', () => ({
  walkoutsApi: {
    createWalkout: (...a: unknown[]) => createWalkout(...a),
    getWalkout: (...a: unknown[]) => getWalkout(...a),
    updateWalkout: (...a: unknown[]) => updateWalkout(...a),
  },
}));
vi.mock('../../../services/api/stores', () => ({
  adminUserApi: { getUsers: vi.fn().mockResolvedValue([]) },
  adminStoreApi: { getStoreUsers: vi.fn().mockResolvedValue([]) },
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Sales One', roles: ['SALES_STAFF'], activeRole: 'SALES_STAFF', activeStoreId: 'S1' },
    hasRole: () => false,
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

import { WalkoutIntakeModal } from '../WalkoutIntakeModal';
import { WalkoutDetailPage } from '../WalkoutDetailPage';

// The seven visitor details D161 allows to be Not known.
const INTAKE_FIELDS: Record<string, string> = {
  age_group: 'Age group *',
  gender: 'Gender *',
  product_interested: 'Product *',
  has_prescription: 'Has Rx? *',
  displayed_price_range: 'Displayed price range *',
  required_price_range: 'Required price range *',
  purchase_planned_in: 'Purchase planned in *',
};
const DETAIL_FIELDS: Record<string, string> = {
  age_group: 'Age group',
  gender: 'Gender',
  product_interested: 'Product interested',
  has_prescription: 'Has prescription',
  displayed_price_range: 'Displayed price',
  required_price_range: 'Required price',
  purchase_planned_in: 'Purchase planned in',
};

// Literal, not imported: reverting the shared copy must fail this test.
const NO_PHONE_SENTENCE =
  'No phone number, so the only follow-up you can schedule is In person, if they come back. ' +
  'WhatsApp and call follow-ups need a phone number - you can add it to this walkout later. ' +
  'Scheduling a follow-up never sends a message by itself.';

function intakeSelect(label: string): HTMLSelectElement {
  return screen.getByText(label, { selector: 'label' }).parentElement!.querySelector('select')!;
}
function optionValues(sel: HTMLSelectElement): string[] {
  return within(sel).getAllByRole('option').map((o) => (o as HTMLOptionElement).value);
}

describe('D161 intake: Not known on the seven visitor details + shared no-phone copy', () => {
  beforeEach(() => {
    createWalkout.mockReset().mockResolvedValue({ walkout_id: 'WO-NEW' });
  });

  it('offers NOT KNOWN, submits it, and the no-phone warning is the picker sentence', async () => {
    render(<WalkoutIntakeModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
    fireEvent.change(screen.getByPlaceholderText('As told to you'), { target: { value: 'Not known' } });
    for (const label of Object.values(INTAKE_FIELDS)) {
      const sel = intakeSelect(label);
      expect(optionValues(sel)).toContain('NOT KNOWN');
      fireEvent.change(sel, { target: { value: 'NOT KNOWN' } });
      expect(sel.value).toBe('NOT KNOWN');
    }
    fireEvent.change(intakeSelect('Primary walkout reason *'), { target: { value: 'ENQUIRY ONLY' } });
    fireEvent.click(screen.getByRole('button', { name: 'Log walkout' }));

    // No phone -> confirmation shows the exact shared sentence before saving.
    expect(await screen.findByText(NO_PHONE_SENTENCE)).toBeTruthy();
    expect(createWalkout).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Save anyway' }));
    await waitFor(() => expect(createWalkout).toHaveBeenCalledTimes(1));
    const body = createWalkout.mock.calls[0][0];
    for (const key of Object.keys(INTAKE_FIELDS)) expect(body[key]).toBe('NOT KNOWN');
    expect(body.mobile).toBe('');
  });

  it('header separates logging a walkout, a follow-up and the General Counter +1 walk-in', () => {
    render(<WalkoutIntakeModal isOpen onClose={vi.fn()} onSaved={vi.fn()} />);
    const header = screen.getByRole('heading', { name: 'Log Walkout' }).parentElement!;
    expect(header.textContent).toMatch(/logs the visit only/);
    expect(header.textContent).toMatch(/follow-up is scheduled separately/);
    expect(header.textContent).toMatch(/not the General Counter "\+1 walk-in"/);
    expect(header.textContent).toMatch(/choose NOT KNOWN rather than guessing/);
  });
});

describe('D161 detail edit: Not known on the seven visitor details', () => {
  it('offers NOT KNOWN on each field and saves it', async () => {
    const w = {
      walkout_id: 'WO-T-1', store_id: 'S1', date: '2026-12-06', date_str: '2026-12-06',
      customer_id: null, customer_name: 'Visitor', mobile: '',
      age_group: '26-35', gender: 'MALE', product_interested: 'FRAME',
      has_prescription: 'YES', displayed_price_range: '<1000',
      required_price_range: '<1000', primary_walkout_reason: 'BUDGET/PRICE',
      secondary_walkout_reason: null, brand_interest: '', competitor_mentioned: '',
      purchase_planned_in: 'NEXT DAY', sales_person_id: 'u1', followups: [],
      result: null, result_set_at: null, converted_order_id: null, action_remarks: '',
      created_at: '', created_by: 'u1', updated_at: '',
    } as unknown as Walkout;
    getWalkout.mockReset().mockResolvedValue(w);
    updateWalkout.mockReset().mockResolvedValue(w);
    render(
      <MemoryRouter initialEntries={['/walkouts/WO-T-1']}>
        <Routes><Route path="/walkouts/:walkoutId" element={<WalkoutDetailPage />} /></Routes>
      </MemoryRouter>,
    );
    await screen.findByRole('heading', { name: 'Visitor' });
    for (const label of Object.values(DETAIL_FIELDS)) {
      const sel = screen.getByLabelText(label) as HTMLSelectElement;
      expect(optionValues(sel)).toContain('NOT KNOWN');
      fireEvent.change(sel, { target: { value: 'NOT KNOWN' } });
    }
    fireEvent.click(screen.getByRole('button', { name: /Save changes/ }));
    await waitFor(() => expect(updateWalkout).toHaveBeenCalledTimes(1));
    const draft = updateWalkout.mock.calls[0][1];
    for (const key of Object.keys(DETAIL_FIELDS)) expect(draft[key]).toBe('NOT KNOWN');
  });
});
