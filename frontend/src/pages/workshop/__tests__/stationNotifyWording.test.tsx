// ============================================================================
// Residual p3f2 (DELIVERY-WA-WORDING on the station path): a DISPATCH scan that
// auto-notifies says what the WhatsApp really did. With dispatch off the server
// answers notify.whatsapp_status SIMULATED - the terminal must never say
// "customer notified" for that, nor for no_phone / FAILED.
// ============================================================================
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const { labScan } = vi.hoisted(() => ({ labScan: vi.fn() }));
vi.mock('../../../services/api/labels', () => ({
  labelsApi: {
    labScan: (...a: unknown[]) => labScan(...a),
    getStationQueue: () => Promise.resolve({ jobs: [] }),
  },
}));
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => ({ user: { activeStoreId: 'S1' } }) }));

import { StationScanPage } from '../StationScanPage';

beforeEach(() => labScan.mockReset());

const dispatchScan = async (whatsapp_status: string) => {
  labScan.mockResolvedValue({
    ok: true, job_number: 'WS-J-1', customer_name: 'Asha', station_label: 'Dispatch',
    advanced_status: 'READY', auto_notify: true, notify: { whatsapp_status }, message: 'ok',
  });
  render(
    <MemoryRouter initialEntries={['/workshop/station/DISPATCH']}>
      <Routes>
        <Route path="/workshop/station/:stationCode" element={<StationScanPage />} />
      </Routes>
    </MemoryRouter>,
  );
  const input = screen.getByPlaceholderText(/scan job barcode/i);
  fireEvent.change(input, { target: { value: 'WS-J-1' } });
  fireEvent.keyDown(input, { key: 'Enter' });
  return screen.findByText(/Now at Dispatch/);
};

describe('station DISPATCH auto-notify wording', () => {
  it.each([
    ['SIMULATED', /not sent live/],
    ['no_phone', /No customer phone on file/],
    ['FAILED', /WhatsApp send failed/],
  ])('%s never says the customer was notified', async (wa, said) => {
    const line = await dispatchScan(wa);
    expect(line.textContent).toMatch(said);
    expect(line.textContent).not.toMatch(/customer notified/i);
  });

  it('SENT says notified via WhatsApp', async () => {
    const line = await dispatchScan('SENT');
    expect(line.textContent).toMatch(/Customer notified via WhatsApp/);
  });
});
