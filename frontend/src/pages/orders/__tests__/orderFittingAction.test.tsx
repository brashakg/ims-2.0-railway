// ============================================================================
// DEC05-WORKSHOP-01: Sales confirms a workshop job's fitting from ORDERS
// ============================================================================
// Workshop refuses to start a job until sales confirm its fitting, and Sales
// cannot open the Workshop screen (its route stays Admin/Manager/Workshop).
// The order that owns the job offers the SAME door, only to _FITTING_ROLES,
// and only while the job is PENDING and unconfirmed. Workshop staff must
// never see it (they may not self-confirm the gate that lets them start).
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

let currentUser: Record<string, unknown> = {};
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => ({ user: currentUser }) }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));

const getJob = vi.fn();
const updateFittingDetails = vi.fn();
vi.mock('../../../services/api/sales', () => ({
  workshopApi: {
    getJob: (...a: unknown[]) => getJob(...a),
    updateFittingDetails: (...a: unknown[]) => updateFittingDetails(...a),
  },
}));
vi.mock('../../../components/pos/LensFittingFormModal', () => ({
  LensFittingFormModal: (p: { onSave: (v: unknown) => void }) => (
    <button type="button" onClick={() => p.onSave({ dia: '65', confirmed_by_sales: true })}>save-fitting</button>
  ),
}));

import { OrderFittingAction } from '../OrderFittingAction';

const PENDING = { status: 'PENDING', fitting_details: null };

beforeEach(() => {
  getJob.mockReset().mockResolvedValue(PENDING);
  updateFittingDetails.mockReset().mockResolvedValue({});
});

describe('Confirm fitting details on Orders', () => {
  it('Sales Staff confirms the waiting job through the fitting door', async () => {
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'] };
    render(<OrderFittingAction jobId="job-1" />);
    fireEvent.click(await screen.findByRole('button', { name: /confirm fitting details/i }));
    fireEvent.click(screen.getByText('save-fitting'));
    await waitFor(() => expect(updateFittingDetails).toHaveBeenCalledTimes(1));
    expect(updateFittingDetails.mock.calls[0][0]).toBe('job-1');
    expect(updateFittingDetails.mock.calls[0][1]).toMatchObject({ confirmed_by_sales: true });
    await waitFor(() => expect(screen.queryByRole('button', { name: /confirm fitting details/i })).toBeNull());
  });

  it('Workshop staff never get the action (no self-confirmation)', async () => {
    currentUser = { id: 'u-w', activeRole: 'WORKSHOP_STAFF', roles: ['WORKSHOP_STAFF'] };
    render(<OrderFittingAction jobId="job-1" />);
    await new Promise((r) => setTimeout(r, 20));
    expect(getJob).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /confirm fitting details/i })).toBeNull();
  });

  it('a failed job read is shown with a retry, never a silently missing action', async () => {
    // Sales cannot open the Workshop screen: this is their only fitting door.
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'] };
    getJob.mockRejectedValueOnce(new Error('offline'));
    render(<OrderFittingAction jobId="job-1" />);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/could not check whether the workshop is waiting/i);
    expect(screen.queryByRole('button', { name: /confirm fitting details/i })).toBeNull();
    // Retry reads the job again; the read works now and the action appears.
    fireEvent.click(screen.getByRole('button', { name: /try again/i }));
    await screen.findByRole('button', { name: /confirm fitting details/i });
    expect(getJob).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('a 503 (the server could not read the job) is a failed read: alert and Try again', async () => {
    // GET /workshop/jobs/{id} answers 503 on a failed job read, never 404, so
    // this is the server-side failure the 404 rule must not swallow.
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'] };
    getJob.mockRejectedValueOnce(
      Object.assign(new Error('Could not load this workshop job - try again.'), { response: { status: 503 } }),
    );
    render(<OrderFittingAction jobId="job-1" />);
    expect((await screen.findByRole('alert')).textContent).toMatch(/could not check/i);
    fireEvent.click(screen.getByRole('button', { name: /try again/i }));
    await screen.findByRole('button', { name: /confirm fitting details/i });
    expect(getJob).toHaveBeenCalledTimes(2);
  });

  it('a 404 (job gone or not this shop) shows nothing: no action, no dead retry', async () => {
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'] };
    getJob.mockRejectedValue(Object.assign(new Error('Not found'), { status: 404 }));
    render(<OrderFittingAction jobId="job-1" />);
    await waitFor(() => expect(getJob).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('button', { name: /confirm fitting details/i })).toBeNull();
  });

  it('a failed read shows Workshop staff nothing (they never read the job here)', async () => {
    currentUser = { id: 'u-w', activeRole: 'WORKSHOP_STAFF', roles: ['WORKSHOP_STAFF'] };
    getJob.mockRejectedValue(new Error('offline'));
    render(<OrderFittingAction jobId="job-1" />);
    await new Promise((r) => setTimeout(r, 20));
    expect(getJob).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('nothing to confirm: already confirmed, started, or no workshop job', async () => {
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'] };
    getJob.mockResolvedValue({ status: 'PENDING', fitting_details: { confirmed_by_sales: true } });
    const { unmount } = render(<OrderFittingAction jobId="job-1" />);
    await waitFor(() => expect(getJob).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: /confirm fitting details/i })).toBeNull();
    unmount();
    getJob.mockResolvedValue({ status: 'IN_PROGRESS', fitting_details: null });
    render(<OrderFittingAction jobId="job-2" />);
    await waitFor(() => expect(getJob).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('button', { name: /confirm fitting details/i })).toBeNull();
    render(<OrderFittingAction jobId={null} />);
    expect(getJob).toHaveBeenCalledTimes(2);
  });
});
