// ============================================================================
// DEC05 UXP-22 (second half, TASK-CONTINUITY-OBSERVATION) + TASK-COMPLETE-ACK
// under a status filter: every ordinary save on the task panel (two notes,
// Start, Reassign) and a Complete whose answer was lost keep THE SAME task on
// screen with its stored state - even when the re-read list (Open filter) no
// longer holds it - and say so. A deliberate filter change is still respected.
// ============================================================================
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }));
vi.mock('../../../services/api', () => ({
  tasksApi: {
    getTasks: vi.fn(), getTask: vi.fn(), getTaskSummary: vi.fn(), getSilentTasks: vi.fn(),
    getFakeClosures: vi.fn(), completeTask: vi.fn(), updateTask: vi.fn(), reassignTask: vi.fn(),
    getTaskFile: vi.fn(),
  },
}));
const auth = vi.hoisted(() => ({ user: { id: 'u-sm', activeStoreId: 'S1', roles: ['STORE_MANAGER'] } }));
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

import { tasksApi } from '../../../services/api';
import { TasksSplitView } from '../TasksSplitView';

const api = tasksApi as unknown as Record<string, ReturnType<typeof vi.fn>>;
const D147 = 'The change could not be confirmed. Open the task to check it before trying again.';
const ONE = {
  task_id: 'TASK-1', title: 'Check the window', description: 'Wipe both panes', priority: 'P2',
  status: 'OPEN', assigned_to: 'u-sales', assigned_to_name: 'Sales One', assigned_by_name: 'Manager',
  store_id: 'S1', created_at: '2026-12-05T04:49:31',
};
const TWO = { ...ONE, task_id: 'TASK-2', title: 'Other open job', description: '' };
const note = (text: string) => ({ text, by: 'u-sales', by_name: 'Sales One', at: '2026-12-05T05:00:00' });

// The server list for the ONE status the screen asked for, from `store`.
let store: Array<Record<string, any>>;
beforeEach(() => {
  Object.values(api).forEach((f) => f.mockReset());
  Object.values(toast).forEach((f) => f.mockReset());
  store = [{ ...ONE }, { ...TWO }];
  auth.user = { ...auth.user, activeStoreId: 'S1' };
  api.getTasks.mockImplementation(async (p: { status?: string; priority?: string }) => {
    const tasks = store.filter((t) => t.store_id === auth.user.activeStoreId).filter(
      (t) => (!p?.status || t.status === p.status) && (!p?.priority || t.priority === p.priority),
    );
    return { tasks, total: tasks.length };
  });
  api.getTask.mockImplementation(async (id: string) => ({ ...store.find((t) => t.task_id === id) }));
});

let qc: QueryClient;
async function open(filter?: string) {
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = () => (
    <MemoryRouter><QueryClientProvider client={qc}><TasksSplitView scope="team" emptyLine="none" /></QueryClientProvider></MemoryRouter>
  );
  const view = render(ui());
  if (filter) fireEvent.change(screen.getByTitle('Filter by status'), { target: { value: filter } });
  fireEvent.click(await screen.findByText('Check the window'));
  await screen.findByRole('heading', { name: 'Check the window' });
  return () => view.rerender(ui());
}
const heading = () => screen.getByRole('heading', { level: 3 }).textContent;
const set = (patch: Record<string, any>) => Object.assign(store[0], patch);

describe('a save on the task panel keeps that task selected', () => {
  it('switching the active store after a save drops the kept task: the new shop is shown', async () => {
    store.push({ ...ONE, task_id: 'TASK-9', title: 'Shop two job', store_id: 'S2' });
    api.updateTask.mockResolvedValue({});
    vi.spyOn(window, 'prompt').mockReturnValueOnce('a note');
    const rerender = await open();
    fireEvent.click(screen.getByRole('button', { name: /Add note/ }));
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Note added'));
    await waitFor(() => expect(api.getTask).toHaveBeenCalled());
    auth.user = { ...auth.user, activeStoreId: 'S2' };
    rerender();
    await screen.findByText('Shop two job');
    await waitFor(() => expect(heading()).toBe('Shop two job'));
    expect(screen.queryByText('Check the window')).toBeNull();
  });

  it('two notes: brief and actor stay, both notes show, the task stays', async () => {
    api.updateTask.mockImplementation(async (_id: string, body: { notes: string }) => {
      set({ notes_log: [...(store[0].notes_log || []), note(body.notes)] });
    });
    const prompt = vi.spyOn(window, 'prompt');
    await open('OPEN');
    for (const text of ['First note', 'Second note']) {
      prompt.mockReturnValueOnce(text);
      fireEvent.click(screen.getByRole('button', { name: /Add note/ }));
      expect(await screen.findByText(text)).toBeInTheDocument();
      expect(toast.success).toHaveBeenLastCalledWith('Note added');
      expect(heading()).toBe('Check the window');
    }
    expect(screen.getByText('First note')).toBeInTheDocument();
    expect(screen.getByText('Wipe both panes')).toBeInTheDocument(); // brief
    expect(screen.getByText(/Created .* by Manager/)).toBeInTheDocument(); // actor
    expect(screen.getAllByText(/Sales One/).length).toBeGreaterThanOrEqual(2); // note authors
  });

  it('Start under the Open filter: same task, now in progress, list re-read without it', async () => {
    api.updateTask.mockImplementation(async () => { set({ status: 'IN_PROGRESS' }); });
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Start/ }));
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Task marked in progress'));
    await waitFor(() => expect(screen.queryByRole('button', { name: /Start/ })).toBeNull());
    expect(heading()).toBe('Check the window');
    expect(document.querySelector('.t-body')!.classList.contains('detail-open')).toBe(true);
    // The Open list itself no longer holds it: the filter is still honoured.
    await waitFor(() => expect(document.querySelectorAll('.t-item')).toHaveLength(1));
  });

  it('Reassign: same task stays with the new owner', async () => {
    api.reassignTask.mockImplementation(async () => { set({ assigned_to: 'u-2', assigned_to_name: 'New Owner' }); });
    vi.spyOn(window, 'prompt').mockReturnValueOnce('u-2').mockReturnValueOnce('');
    await open();
    fireEvent.click(screen.getByRole('button', { name: /Reassign/ }));
    expect(await screen.findByText('New Owner (current)')).toBeInTheDocument();
    expect(toast.success).toHaveBeenCalledWith('Task reassigned');
    expect(heading()).toBe('Check the window');
  });

  it('a Complete whose answer was lost, under the Open filter: the stored COMPLETED of the same task', async () => {
    api.completeTask.mockImplementation(async () => {
      set({ status: 'COMPLETED', completion_notes: 'done it', completed_at: '2026-12-05T05:10:00' });
      throw Object.assign(new Error('x'), { response: { status: 503, data: { detail: D147 } } });
    });
    vi.spyOn(window, 'prompt').mockReturnValue('done it');
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Complete/ }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(D147));
    expect(await screen.findByText('Completion note')).toBeInTheDocument();
    expect(heading()).toBe('Check the window'); // never the other open task
    expect(screen.queryByRole('button', { name: /Complete/ })).toBeNull();
    await waitFor(() => expect(document.querySelectorAll('.t-item')).toHaveLength(1));
    expect(heading()).toBe('Check the window');
    expect(api.completeTask).toHaveBeenCalledTimes(1);
  });

  // TASK-COMPLETE-ACK on the other saves: a note, Start or Reassign that landed
  // while its answer was lost re-reads the same task, so the stored change
  // shows and a second press (extra history) is not invited.
  const lost = (patch: Record<string, any>) => async () => {
    set(patch);
    throw Object.assign(new Error('x'), { response: { status: 503, data: { detail: D147 } } });
  };
  it('a note whose answer was lost: the stored note shows', async () => {
    api.updateTask.mockImplementation(lost({ notes_log: [note('landed note')] }));
    vi.spyOn(window, 'prompt').mockReturnValueOnce('landed note');
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Add note/ }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(D147));
    expect(await screen.findByText('landed note')).toBeInTheDocument();
    expect(heading()).toBe('Check the window');
  });

  it('a Start whose answer was lost: the Start button goes', async () => {
    api.updateTask.mockImplementation(lost({ status: 'IN_PROGRESS' }));
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Start/ }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(D147));
    await waitFor(() => expect(screen.queryByRole('button', { name: /Start/ })).toBeNull());
    expect(heading()).toBe('Check the window');
  });

  it('a Reassign whose answer was lost: the new owner shows', async () => {
    api.reassignTask.mockImplementation(lost({ assigned_to: 'u-2', assigned_to_name: 'New Owner' }));
    vi.spyOn(window, 'prompt').mockReturnValueOnce('u-2').mockReturnValueOnce('');
    await open();
    fireEvent.click(screen.getByRole('button', { name: /Reassign/ }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(D147));
    expect(await screen.findByText('New Owner (current)')).toBeInTheDocument();
    expect(heading()).toBe('Check the window');
  });

  it('a deliberate filter change afterwards is respected: the kept task goes', async () => {
    api.updateTask.mockImplementation(async () => { set({ status: 'IN_PROGRESS' }); });
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Start/ }));
    await waitFor(() => expect(document.querySelectorAll('.t-item')).toHaveLength(1));
    expect(heading()).toBe('Check the window');
    fireEvent.change(screen.getByTitle('Filter by priority'), { target: { value: 'P0' } });
    await screen.findByText('No tasks here');
    expect(screen.queryByRole('heading', { name: 'Check the window' })).toBeNull();
  });

  it('if the single read fails, the same task is held as last seen, not another task', async () => {
    api.updateTask.mockImplementation(async () => { set({ status: 'IN_PROGRESS' }); });
    api.getTask.mockRejectedValue(new Error('down'));
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Start/ }));
    await waitFor(() => expect(document.querySelectorAll('.t-item')).toHaveLength(1));
    expect(heading()).toBe('Check the window');
  });
});

describe('the held task never outlives the save that held it', () => {
  it('a colleague starts the task after my note: a later list re-read re-reads the held task too', async () => {
    api.updateTask.mockImplementation(async (_id: string, body: { notes: string }) => {
      set({ notes_log: [note(body.notes)] });
    });
    vi.spyOn(window, 'prompt').mockReturnValueOnce('my note');
    await open('OPEN');
    fireEvent.click(screen.getByRole('button', { name: /Add note/ }));
    expect(await screen.findByText('my note')).toBeInTheDocument();
    await waitFor(() => expect(api.getTask).toHaveBeenCalled());
    // Later a colleague presses Start; a focus refetch / reload() re-reads.
    set({ status: 'IN_PROGRESS' });
    await qc.invalidateQueries({ queryKey: ['tasks'] });
    await waitFor(() => expect(document.querySelectorAll('.t-item')).toHaveLength(1));
    expect(heading()).toBe('Check the window');
    // The stale OPEN copy (with a live Start that would write a second
    // IN_PROGRESS history entry) must be gone.
    await waitFor(() => expect(screen.queryByRole('button', { name: /Start/ })).toBeNull());
    expect(screen.getByText('my note')).toBeInTheDocument();
  });
});
