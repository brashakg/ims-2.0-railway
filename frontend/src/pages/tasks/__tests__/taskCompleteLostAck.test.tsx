// ============================================================================
// DEC05 TASK-COMPLETE-ACK: a Complete whose answer was lost (503, D147
// wording) says "check the task", then re-reads the list so the stored
// COMPLETED shows and the Complete button goes, instead of an open task a
// re-press refuses.
// ============================================================================
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

const toastError = vi.fn();
vi.mock('../../../services/api', () => ({
  tasksApi: {
    getTasks: vi.fn(), getTaskSummary: vi.fn(), getSilentTasks: vi.fn(), getFakeClosures: vi.fn(),
    completeTask: vi.fn(), updateTask: vi.fn(), reassignTask: vi.fn(), getTaskFile: vi.fn(),
  },
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-sm', activeStoreId: 'S1', roles: ['STORE_MANAGER'] } }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: toastError, info: vi.fn(), warning: vi.fn() }),
}));

import { tasksApi } from '../../../services/api';
import { TasksSplitView } from '../TasksSplitView';

const api = tasksApi as unknown as Record<string, ReturnType<typeof vi.fn>>;
const D147 = 'The change could not be confirmed. Open the task to check it before trying again.';
const row = (status: string) => ({
  task_id: 'TASK-1', title: 'Check the window', description: '', priority: 'P2',
  status, assigned_to: 'u-sm', store_id: 'S1', created_at: '2026-12-05T04:49:31',
});

describe('lost completion answer', () => {
  it('shows the D147 text, re-reads, and the stored COMPLETED hides Complete', async () => {
    api.getTasks.mockResolvedValueOnce({ tasks: [row('OPEN')], total: 1 })
      .mockResolvedValue({ tasks: [row('COMPLETED')], total: 1 });
    api.getTaskSummary.mockResolvedValue({ summary: {}, total: 1, overdue: 0 });
    api.getSilentTasks.mockResolvedValue({ silent: [], count: 0 });
    api.getFakeClosures.mockResolvedValue({ flagged: [], count: 0 });
    api.completeTask.mockRejectedValue(
      Object.assign(new Error('x'), { response: { status: 503, data: { detail: D147 } } }),
    );
    vi.spyOn(window, 'prompt').mockReturnValue('done it');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <MemoryRouter><QueryClientProvider client={qc}><TasksSplitView scope="team" emptyLine="none" /></QueryClientProvider></MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole('button', { name: /Complete/ }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(D147));
    await waitFor(() => expect(api.getTasks.mock.calls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(screen.queryByRole('button', { name: /Complete/ })).toBeNull());
  });
});
