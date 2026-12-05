// ============================================================================
// DEC05-WORKSHOP-02 review round 3: a job door that moved the JOB but not its
// customer ORDER says so. The server returns order_warning (sibling job still in
// the lab, order on hold, lost race...); the label scan box and the lab-station
// terminal must show it instead of plain success, or the counter cannot find an
// order the bench was just told is done.
// ============================================================================
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const { scanAdvance, labScan } = vi.hoisted(() => ({ scanAdvance: vi.fn(), labScan: vi.fn() }));
vi.mock('../../../services/api/labels', () => ({
  labelsApi: {
    scanAdvance: (...a: unknown[]) => scanAdvance(...a),
    labScan: (...a: unknown[]) => labScan(...a),
    getStationQueue: () => Promise.resolve({ jobs: [] }),
  },
}));
vi.mock('../printLabel', () => ({ printJobLabel: () => Promise.resolve() }));
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => ({ user: { activeStoreId: 'S1' } }) }));

import { ScanToAdvance } from '../ScanToAdvance';
import { StationScanPage } from '../../../pages/workshop/StationScanPage';

const WARNING = 'The job is DELIVERED but its order ORD-1 stayed CONFIRMED: job WS-J-2 has not passed QC';

beforeEach(() => {
  scanAdvance.mockReset();
  labScan.mockReset();
});

const scan = (placeholder: RegExp) => {
  const input = screen.getByPlaceholderText(placeholder);
  fireEvent.change(input, { target: { value: 'WS-J-1' } });
  fireEvent.keyDown(input, { key: 'Enter' });
};

describe('job scans show an order that could not follow', () => {
  it('label scan-advance: the success banner carries the order warning', async () => {
    scanAdvance.mockResolvedValue({
      ok: true, message: 'Advanced to Delivered.', job_number: 'WS-J-1', previous: 'READY',
      stage: 'DELIVERED', stage_label: 'Delivered', order_status: 'CONFIRMED', order_warning: WARNING,
    });
    render(<ScanToAdvance resolveJobId={() => 'J-1'} autoPrintStage={false} />);
    scan(/scan a job label/i);
    expect(await screen.findByText(`Order not moved: ${WARNING}`)).toBeTruthy();
  });

  it('lab station: a held status and an order warning are shown, not plain success', async () => {
    labScan.mockResolvedValue({
      ok: true, job_number: 'WS-J-1', customer_name: 'Asha', station_label: 'Front-desk Pickup',
      advanced_status: null, status_gate_blocked: 'STATUS_CHANGED',
      message: 'Scanned in at Front-desk Pickup. Status not changed: the job moved meanwhile.',
      order_warning: WARNING,
    });
    render(
      <MemoryRouter initialEntries={['/workshop/station/PICKUP']}>
        <Routes>
          <Route path="/workshop/station/:stationCode" element={<StationScanPage />} />
        </Routes>
      </MemoryRouter>,
    );
    scan(/scan job barcode/i);
    expect(await screen.findByText(/Status not changed: the job moved meanwhile/)).toBeTruthy();
    expect(screen.getByText(`Order not moved: ${WARNING}`)).toBeTruthy();
  });
});
