// ============================================================================
// DEC05 STORE-B4-03 sibling (found by Claude, not a Codex register row): the
// time-left figure reads the saved due time (UTC, no zone mark) with the ONE
// shared reader. Codex's task: now 10:19:52 IST, due 06 Dec 10:00 IST -> 23 h
// 40 min left ("24h"), not the 18 h 10 min a browser-local read gave.
// ============================================================================
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { normaliseTask } from '../tasksQueries';
import { humanizeMinutes } from '../TasksSplitView';

let tz: string | undefined;
beforeAll(() => { tz = process.env.TZ; process.env.TZ = 'Asia/Kolkata'; });
afterAll(() => { process.env.TZ = tz; });
afterEach(() => vi.useRealTimers());

const dueInMin = (due_at: string) => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-12-05T04:49:52Z'));
  return normaliseTask({ task_id: 'T', due_at }).dueInMin;
};

describe('task time-left is measured from the saved UTC instant', () => {
  it('the API spelling (no zone mark) gives 23 h 40 min in an India browser', () => {
    expect(new Date().getTimezoneOffset()).toBe(-330); // the test really runs in IST
    const min = dueInMin('2026-12-06T04:30:00');
    expect(min).toBe(1420);
    expect(humanizeMinutes(min)).toBe('24h');
  });
  it.each(['2026-12-06T04:30:00Z', '2026-12-06T10:00:00+05:30'])('control: %s is the same instant', (s) => {
    expect(dueInMin(s)).toBe(1420);
  });
  it('a new 30-minute task is not born overdue', () => {
    expect(dueInMin('2026-12-05T05:19:52')).toBe(30);
  });
});
