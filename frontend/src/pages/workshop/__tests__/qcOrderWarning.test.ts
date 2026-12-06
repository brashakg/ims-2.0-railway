// ============================================================================
// DEC05-WORKSHOP-02 review round 3: the QC modal shows the server's
// order_warning. A QC pass whose order could not go READY (sibling job in the
// lab, order on hold) - or a failed re-QC that took the order back off the
// pickup queue - must not read as plain success at the bench.
// ============================================================================
import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

const { qcJob, updateJobStatus, toast } = vi.hoisted(() => ({
  qcJob: vi.fn(),
  updateJobStatus: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));
vi.mock('../../../services/api', () => ({
  workshopApi: {
    qcJob: (...a: unknown[]) => qcJob(...a),
    updateJobStatus: (...a: unknown[]) => updateJobStatus(...a),
    getJobs: () => Promise.resolve({ jobs: [] }),
    getDashboardKpis: () => Promise.resolve({}),
  },
  orderApi: {},
}));
vi.mock('../../../services/api/settings', () => ({ settingsApi: { getPrinterSettings: () => Promise.resolve({ auto_print_stage_sticker: false }) } }));
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => ({ user: { activeStoreId: 'S1', activeRole: 'WORKSHOP_STAFF' } }) }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));
vi.mock('../../../components/labels/printLabel', () => ({ printJobLabel: () => Promise.resolve() }));

import { useWorkshopPage } from '../useWorkshopPage';

describe('QC submit shows an order that could not follow the job', () => {
  it('a pass whose order stayed CONFIRMED warns with the server reason', async () => {
    const warning = 'The job is READY but its order ORD-1 stayed CONFIRMED: job WS-J-2 has not passed QC';
    qcJob.mockResolvedValue({ status: 'READY', qc_passed: true, order_status: 'CONFIRMED', order_warning: warning });
    const { result } = renderHook(() => useWorkshopPage());
    await act(async () => {
      await result.current.handleQcSubmit('J-1', true, '');
    });
    expect(toast.success).toHaveBeenCalled();
    expect(toast.warning).toHaveBeenCalledWith(warning);
  });
});

// Residual pass (r3:1): the Workshop board's detail-button "Mark Delivered" is
// the exact door where the register saw job DELIVERED / order CONFIRMED. Its
// order_warning must reach the screen, and a clean handover must not warn.
describe('Workshop Mark Delivered shows an order that could not follow the job', () => {
  it('a DELIVERED job whose order stayed behind warns with the server reason', async () => {
    toast.warning.mockClear();
    const warning = 'The job is DELIVERED but its order ORD-1 stayed READY: balance due';
    updateJobStatus.mockResolvedValue({ status: 'DELIVERED', order_status: 'READY', order_warning: warning });
    const { result } = renderHook(() => useWorkshopPage());
    await act(async () => {
      await result.current.handleStatusChange('J-1', 'DELIVERED');
    });
    expect(updateJobStatus).toHaveBeenCalledWith('J-1', 'DELIVERED', undefined, undefined);
    expect(toast.success).toHaveBeenCalled();
    expect(toast.warning).toHaveBeenCalledWith(warning);
  });

  it('a clean handover (order DELIVERED too) does not warn', async () => {
    toast.warning.mockClear();
    updateJobStatus.mockResolvedValue({ status: 'DELIVERED', order_status: 'DELIVERED' });
    const { result } = renderHook(() => useWorkshopPage());
    await act(async () => {
      await result.current.handleStatusChange('J-1', 'DELIVERED');
    });
    expect(toast.warning).not.toHaveBeenCalled();
  });
});
