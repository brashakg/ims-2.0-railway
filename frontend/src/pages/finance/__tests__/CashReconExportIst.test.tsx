// ============================================================================
// DEC05-TILL-TIME-01, the export door: Cash Reconciliation's CSV writes the
// till close in India time, the same clock the screen shows. A Blind EOD row
// (UTC, no zone mark) and a Cash Register row (+00:00) of the SAME instant
// carry the same "Closed At (IST)" cell - never 06:21 beside 11:51 am.
// ============================================================================
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
const recon = vi.hoisted(() => ({ summary: vi.fn(), signoff: vi.fn() }));
vi.mock('../../../services/api/cashReconciliation', () => ({ cashReconciliationApi: recon }));
vi.mock('../../../services/api/stores', () => ({ storeApi: { getStores: vi.fn(async () => ({ stores: [] })) } }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { user_id: 'u-sm', id: 'u-sm', roles: ['STORE_MANAGER'], activeRole: 'STORE_MANAGER', activeStoreId: 'BV-1' },
  }),
}));

import CashReconciliationPage from '../CashReconciliationPage';

const base = {
  session_date: '2026-12-05', store_name: 'Shop', variance_status: 'BALANCED', variance: 0, by_mode: {},
  closed_by_name: 'Manager', signoff: { reviewed: false },
};

describe('Cash Reconciliation CSV', () => {
  it('writes Closed At in IST for both spellings of the same instant', async () => {
    recon.summary.mockResolvedValue({
      totals: {},
      rows: [
        { ...base, session_id: 'TILL-1', source: 'till', blind: true, locked: true,
          closed_at: '2026-12-05T06:21:45.456000' },
        { ...base, session_id: 'CR-1', source: 'cash_register', closed_at: '2026-12-05T06:21:45.456000+00:00' },
        { ...base, session_id: 'CR-2', source: 'cash_register', closed_at: null },
      ],
    });
    let csv = '';
    const realBlob = globalThis.Blob;
    vi.stubGlobal('Blob', class { constructor(parts: string[]) { csv = parts.join(''); } });
    URL.createObjectURL = vi.fn(() => 'blob:x');
    URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    render(<CashReconciliationPage />);
    await screen.findAllByText('Shop');
    fireEvent.click(screen.getByRole('button', { name: /Export/ }));
    vi.stubGlobal('Blob', realBlob);

    const [header, till, register, open] = csv.split('\n');
    const col = header.split(',').indexOf('Closed At (IST)');
    expect(col).toBeGreaterThan(-1);
    // No earlier cell holds a comma; the quoted time is the only one that does.
    const cell = (line: string) => line.split(',').slice(col, col + 2).join(',');
    expect(cell(till)).toBe('"05 Dec 2026, 11:51 am"');
    expect(cell(register)).toBe(cell(till));
    expect(csv).not.toMatch(/06:21/);
    expect(open.split(',')[col]).toBe(''); // a row never closed stays blank
  });
});
