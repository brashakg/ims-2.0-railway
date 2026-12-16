// ============================================================================
// DEC05 STORE-B4-03: a task created 10:19:31 IST (stored 04:49:31 naive UTC)
// says "Created 05 Dec, 10:19 am", never the 05:30 am of a date-only
// midnight. Boundary: 18:45 UTC is the NEXT India day, 12:15 am.
// ============================================================================
import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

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
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

import { tasksApi } from '../../../services/api';
import { TasksSplitView } from '../TasksSplitView';

const api = tasksApi as unknown as Record<string, ReturnType<typeof vi.fn>>;

async function createdLine(created_at: string, extra: Record<string, unknown> = {}, line = /^Created /) {
  api.getTasks.mockResolvedValue({ tasks: [{
    task_id: 'TASK-R8EF2F86EC388', title: 'Check the window', description: '', priority: 'P2',
    status: 'OPEN', assigned_to: 'u-sm', assigned_by_name: 'Manager', store_id: 'S1', created_at,
    ...extra,
  }], total: 1 });
  api.getTaskSummary.mockResolvedValue({ summary: {}, total: 1, overdue: 0 });
  api.getSilentTasks.mockResolvedValue({ silent: [], count: 0 });
  api.getFakeClosures.mockResolvedValue({ flagged: [], count: 0 });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <MemoryRouter><QueryClientProvider client={qc}><TasksSplitView scope="team" emptyLine="none" /></QueryClientProvider></MemoryRouter>,
  );
  const text = (await screen.findByText(line)).textContent;
  view.unmount();
  return text;
}

describe('task Created shows the saved instant in IST', () => {
  it('10:19:31 IST reads 10:19 am, never 05:30 am', async () => {
    expect(await createdLine('2026-12-05T04:49:31.075000')).toMatch(/^Created 05 Dec, 10:19 am/);
  });
  it('an explicit Z instant reads the same clock', async () => {
    expect(await createdLine('2026-12-05T04:49:31.075Z')).toMatch(/^Created 05 Dec, 10:19 am/);
  });
  it('18:45 UTC is the next India day', async () => {
    expect(await createdLine('2026-12-04T18:45:00')).toMatch(/^Created 05 Dec, 12:15 am/);
  });
});

// Same mapper, completion side: cutting completed_at to its UTC date showed
// the PREVIOUS India day for anything done before 05:30 am IST.
describe('task Completed shows the saved instant in IST', () => {
  const done = (completed_at: string) => createdLine(
    '2026-12-04T10:00:00',
    { status: 'COMPLETED', completed_at, completion_notes: 'Done' },
    /^Completed /,
  );
  it('00:30 IST on 05 Dec (stored 04 Dec 19:00 UTC) reads 05 Dec', async () => {
    expect(await done('2026-12-04T19:00:00')).toMatch(/^Completed 05 Dec, 12:30 am/);
  });
  it('a mid-day completion keeps its clock', async () => {
    expect(await done('2026-12-05T04:49:31')).toMatch(/^Completed 05 Dec, 10:19 am/);
  });
});
