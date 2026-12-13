// ============================================================================
// Wave 6 B14 payroll split - one smoke test per section, the salary gate at
// every payroll address, and the HR nav's offer of those sections
// ============================================================================
// The old PayrollDashboard held three tabs behind one URL outside HRLayout
// and had no test. Each tab is now its own URL inside HRLayout, fed by
// PayrollLayout's one salary-sheet load through <Outlet context>. Every test
// drives the REAL hrRoutes table (the URL-to-section mapping and the gates
// the app ships), under the real HRLayout and the real ToastProvider.
//
// OWNER RULE: salary data is SUPERADMIN + ADMIN only. The gate tests below are
// the ones that must stay red if anyone widens SALARY_ROLES or drops the
// allowedRoles from the /hr/payroll route.

import { Suspense, useSyncExternalStore } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

// jsdom has no requestIdleCallback, so the layout's chunk-warming would fall
// back to a 1.5s setTimeout that can fire after teardown. Not under test.
vi.stubGlobal('requestIdleCallback', () => 0);

let currentRoles: string[] = [];

// The active shop changes IN PLACE in the real app (AuthContext.setActiveStore,
// no page reload), so the mock lets a test switch it under a mounted screen.
let currentStoreId = 'ZZ-STORE';
const storeListeners = new Set<() => void>();
const subscribeStore = (l: () => void) => { storeListeners.add(l); return () => { storeListeners.delete(l); }; };
function switchShop(storeId: string) {
  currentStoreId = storeId;
  storeListeners.forEach((l) => l());
}

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: {
      id: 'u-1', roles: currentRoles,
      activeStoreId: useSyncExternalStore(subscribeStore, () => currentStoreId),
    },
    isAuthenticated: true,
    isLoading: false,
    // Real AuthContext.hasRole semantics: SUPERADMIN/ADMIN pass every gate,
    // anyone else needs one of the listed roles.
    hasRole: (roles: string[]) =>
      currentRoles.includes('SUPERADMIN') || currentRoles.includes('ADMIN')
      || roles.some((r) => currentRoles.includes(r)),
    hasPermission: () => true,
    hasModuleAccess: () => true,
  }),
}));

// HRLayout's own reads (today's roster + leaves for its stat cards) and the
// check-in buttons' store lookup. None of it is under test; empty is fine.
vi.mock('../../../services/api', () => ({
  hrApi: {
    getAttendance: vi.fn(async () => ({ records: [] })),
    getLeaves: vi.fn(async () => ({ leaves: [] })),
    checkIn: vi.fn(),
    checkOut: vi.fn(),
  },
  storeApi: { getStore: vi.fn() },
}));

// The payroll reads go through the shared axios client directly (payrollApi
// in PayrollLayout). Routed by URL in beforeEach.
const get = vi.fn();
const post = vi.fn();
vi.mock('../../../services/api/client', () => ({
  default: {
    get: (...a: unknown[]) => get(...a),
    post: (...a: unknown[]) => post(...a),
  },
}));

import { ToastProvider } from '../../../context/ToastContext';
import { hrRoutes } from '../../../routes/hrRoutes';
import { SALARY_ROLES } from '../payroll/payrollShared';

// hrRoutes lazy-loads the layout and every section, and those chunks compile
// on demand under vitest - slow on a loaded machine. Same allowance as the
// other real-route tests (expensesSections, clinicalRoutesSplit).
const FIND = { timeout: 20000 };
vi.setConfig({ testTimeout: 30000 });

const SHEET = {
  salaries: [{
    salary_record_id: 'SR-1', employee_id: 'EMP-1', employee_name: 'ZZ Priya Sheet',
    month: 9, year: 2026, status: 'DRAFT',
    basic: 20000, hra: 8000, allowances: 2000, gross_salary: 30000, pf_employee: 1800,
    esi: 0, professional_tax: 200, tds: 0, lwp_deduction: 0, advance_deduction: 1000, net_pay: 27000,
  }],
};
const ADVANCES = {
  advances: [{
    advance_id: 'ADV-1', employee_id: 'EMP-1', employee_name: 'ZZ Priya Sheet',
    amount: 1000, date_requested: '2026-09-05', status: 'pending',
  }, {
    advance_id: 'ADV-2', employee_id: 'EMP-1', employee_name: 'ZZ Priya Sheet',
    amount: 500, date_requested: '2026-08-05', status: 'deducted',
  }],
};
const PAYSLIP = {
  payslip: {
    payslip_id: 'PS-1', employee_id: 'EMP-1', employee_name: 'ZZ Priya Sheet',
    employee_number: 'E001', designation: 'ZZ Optometrist', month: 9, year: 2026,
    generated_at: '2026-09-30',
    breakdown: {
      basic: 20000, hra: 8000, conveyance: 0, medical: 0, special_allowance: 2000,
      gross_salary: 30000, pf_employee: 1800, pf_employer: 1800, professional_tax: 200,
      esi: 0, tds: 0, lwp_deduction: 0, advance_deduction: 1000, net_pay: 27000,
    },
  },
};

beforeEach(() => {
  currentStoreId = 'ZZ-STORE';
  get.mockReset();
  get.mockImplementation(async (url: string) => {
    if (url === '/payroll/salary-sheet') return { data: SHEET };
    if (url.startsWith('/payroll/advances/')) return { data: ADVANCES };
    if (url.startsWith('/payroll/payslip/')) return { data: PAYSLIP };
    throw new Error(`unexpected GET ${url}`);
  });
});

// The REAL route table - the same URL-to-section mapping and gates the app
// ships (hrRoutes.tsx), never a hand-copied one.
function renderRoute(path: string, roles: string[]) {
  currentRoles = roles;
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Suspense fallback={null}>
            <Routes>
              {hrRoutes}
              <Route path="/unauthorized" element={<div>ZZ-DENIED</div>} />
            </Routes>
          </Suspense>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

const PAYROLL_LABELS = ['Salary Sheet', 'Advances', 'Payslips'];
const navButton = (label: string) => screen.queryByRole('button', { name: new RegExp(`^${label}$`) });

/** The section's own HRLayout nav row is the highlighted one - one URL per section. */
function expectActiveSection(label: string) {
  expect(navButton(label)).toHaveClass('text-bv-red-600');
}

describe('each payroll section renders at its own URL inside the HR module', () => {
  it('sheet (index): the salary table, under the HR header', async () => {
    renderRoute('/hr/payroll', ['ADMIN']);
    expect(await screen.findByText('ZZ Priya Sheet', undefined, FIND)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Export/ })).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/payroll/salary-sheet', {
      params: { month: expect.any(Number), year: expect.any(Number), store_id: 'ZZ-STORE' },
    });
    // Inside HRLayout now: the module header is on screen above the section.
    expect(screen.getByRole('heading', { name: /Who's on the floor/ })).toBeInTheDocument();
    expectActiveSection('Salary Sheet');
    // The old page header is kept on every payroll section, as an h2: HRLayout's
    // module header is the page's one h1.
    expect(screen.getByRole('heading', { level: 2, name: 'Month-end, by the rupee.' })).toBeInTheDocument();
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
  });

  // Audit L3-16 (owner ruling 2026-11-11): the sheet shows the payroll run and
  // nothing else. It used to say "No salary data", or list an old-calculation
  // row as zero Basic/HRA/Gross beside a net pay.
  it('sheet, a month with no payroll run: says so plainly and points to Payroll Run', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: { salaries: [], total: 0 } };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll', ['ADMIN']);
    expect(
      await screen.findByText(/^No payroll run is saved for \w+ \d{4}\. Salaries are calculated in \.$/, undefined, FIND),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Payroll Run' })).toHaveAttribute('href', '/hr/payroll-run');
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    // A successful empty read is not a failure: no error, no Retry.
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Export/ })).toBeEnabled();
  });

  it('advances: the employee picker is fed by the layout load; picking one loads their advances', async () => {
    renderRoute('/hr/payroll/advances', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    // The Deducted badge reads exactly 'Deducted' (the old tab printed a stray '$' before it).
    expect(screen.getByText('Deducted')).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/payroll/advances/EMP-1');
    expect(screen.getByRole('button', { name: /Record Advance/ })).toBeInTheDocument();
    expectActiveSection('Advances');
  });

  it('payslips: picking an employee loads the payslip for the picked month', async () => {
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('EARNINGS')).toBeInTheDocument();
    expect(screen.getByText('ZZ Optometrist')).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(expect.stringMatching(/^\/payroll\/payslip\/EMP-1\/\d+\/\d+$/));
    expectActiveSection('Payslips');
  });

  // Audit L3-23 (decided 2026-11-11): the administrator preparing payroll sees
  // a draft here, clearly labelled; an approved or paid one says so too.
  it.each([
    ['DRAFT', 'Draft - not yet approved'],
    ['APPROVED', 'Approved'],
    ['PAID', 'Paid'],
  ])('payslips: a %s payslip is labelled "%s"', async (status, label) => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/payslip/')) return { data: { payslip: { ...PAYSLIP.payslip, status } } };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('EARNINGS')).toBeInTheDocument();
    expect(screen.getByText(label)).toBeInTheDocument();
  });
});

// DEC05 HQ-PAY12: the Admin payslip lists the incentive, and the earnings
// rows add up to the gross the server sends (gross now includes incentive).
describe('payslips: the incentive is an earnings line and the gross includes it', () => {
  it('Codex fixture: 15,000 + 5,000 + incentive 100 = gross 20,100; - 100 = net 20,000', async () => {
    const DEC = {
      payslip: {
        ...PAYSLIP.payslip, status: 'PAID',
        breakdown: {
          ...PAYSLIP.payslip.breakdown, basic: 15000, hra: 5000, special_allowance: 0, incentive: 100,
          gross_salary: 20100, pf_employee: 0, professional_tax: 0, tds: 100, advance_deduction: 0,
          total_deductions: 100, net_pay: 20000,
        },
      },
    };
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/payslip/')) return { data: DEC };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    const row = (label: string) => (screen.getByText(label).parentElement as HTMLElement).textContent;
    expect(await screen.findByText('Incentive')).toBeInTheDocument();
    expect(row('Incentive')).toBe('Incentive₹100');
    expect(row('Gross Salary')).toBe('Gross Salary₹20,100');
    expect(row('Net Pay')).toBe('Net Pay₹20,000');
    // No other allowances on this slip: no empty row for them.
    expect(screen.queryByText('Other Allowances')).not.toBeInTheDocument();
  });

  // DEC05 residual (r3): special 2,000 AND other 500 are both earnings; the
  // other 500 used to be dropped, so the rows fell 500 short of gross.
  it('special 2,000 and other allowances 500 are separate rows that add up to gross', async () => {
    const OTH = {
      payslip: {
        ...PAYSLIP.payslip, status: 'PAID',
        breakdown: {
          ...PAYSLIP.payslip.breakdown, basic: 15000, hra: 5000, conveyance: 0, medical: 0,
          special_allowance: 2000, other_allowances: 500, incentive: 0,
          gross_salary: 22500, pf_employee: 0, professional_tax: 0, tds: 0, advance_deduction: 0,
          total_deductions: 0, net_pay: 22500,
        },
      },
    };
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/payslip/')) return { data: OTH };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    const row = (label: string) => (screen.getByText(label).parentElement as HTMLElement).textContent;
    expect(await screen.findByText('Other Allowances')).toBeInTheDocument();
    expect(row('Special Allowance')).toBe('Special Allowance₹2,000');
    expect(row('Other Allowances')).toBe('Other Allowances₹500');
    expect(row('Gross Salary')).toBe('Gross Salary₹22,500');
  });
});

// DEC05 HQ-UX11: a payslip read that FAILS is not "no payslip". The old slip
// still comes off the screen, the section says the read failed and offers
// Retry; a genuine empty answer keeps saying "No payslip found".
describe('payslips: a failed read says so, with Retry, never "No payslip found"', () => {
  const TWO = {
    salaries: [SHEET.salaries[0], { ...SHEET.salaries[0], salary_record_id: 'SR-2', employee_id: 'EMP-2', employee_name: 'ZZ Ravi Second' }],
  };
  const slip = (employee_id: string, net_pay: number) => ({
    payslip: { ...PAYSLIP.payslip, employee_id, breakdown: { ...PAYSLIP.payslip.breakdown, net_pay } },
  });

  it('employee 1 shown, employee 2 read fails -> error + Retry; Retry after recovery shows employee 2', async () => {
    let down = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: TWO };
      if (url.startsWith('/payroll/payslip/EMP-1/')) return { data: slip('EMP-1', 27000) };
      if (url.startsWith('/payroll/payslip/EMP-2/')) {
        if (down) throw Object.assign(new Error('503'), { response: { status: 503 } });
        return { data: slip('EMP-2', 25500) };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Ravi Second' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('₹27,000')).toBeInTheDocument();

    fireEvent.change(picker, { target: { value: 'EMP-2' } });
    expect(await screen.findByRole('alert')).toHaveTextContent(/could not be loaded/);
    expect(screen.queryByText('No payslip found for selected month')).not.toBeInTheDocument();
    expect(screen.queryByText('₹27,000')).not.toBeInTheDocument();
    expect(screen.queryByText('EARNINGS')).not.toBeInTheDocument();

    down = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('₹25,500')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(get).toHaveBeenLastCalledWith(expect.stringMatching(/^\/payroll\/payslip\/EMP-2\/\d+\/\d+$/));
  });

  it('a 403 shows the access notice, not the read-failed alert, no Retry, no "No payslip found"', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/payslip/')) {
        throw Object.assign(new Error('403'), {
          response: { status: 403, data: { detail: "Another employee's payslip is restricted to administrators." } },
        });
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('You do not have access to payroll data')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.queryByText('No payslip found for selected month')).not.toBeInTheDocument();
  });

  it('a genuine empty answer stays "No payslip found", with no error and no Retry', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/payslip/')) return { data: { payslip: null } };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('No payslip found for selected month')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });
});

// DEC05 HQ-UX11 siblings (the same layout's two other reads). A failed
// salary-sheet read used to show a banner beside "No payroll run is saved",
// with no Retry, and the next advances or payslip load wiped the banner, so a
// paid month could read as "no payroll run" with no error at all. The sheet
// also feeds the Advances and Payslips employee pickers, so its failure is
// shown above all three sections.
const serverDown = () => Object.assign(new Error('503'), { response: { status: 503 } });
const SHEET_ABSENT = /No payroll run is saved/;
const sheetParams = { params: { month: expect.any(Number), year: expect.any(Number), store_id: 'ZZ-STORE' } };

describe('salary sheet: a failed read says so, with Retry, never "No payroll run is saved"', () => {
  it('sheet read fails -> error + Retry, no absence text, Export off; Retry sends ONE read and shows the rows', async () => {
    let down = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') {
        if (down) throw serverDown();
        return { data: SHEET };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll', ['ADMIN']);
    expect(await screen.findByRole('alert', undefined, FIND)).toHaveTextContent(/salary sheet could not be loaded/);
    expect(screen.queryByText(SHEET_ABSENT)).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Payroll Run' })).not.toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    // An export now would be a header-only file: a "nobody was paid" sheet.
    expect(screen.getByRole('button', { name: /Export/ })).toBeDisabled();

    down = false;
    const readsBefore = get.mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('ZZ Priya Sheet')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Export/ })).toBeEnabled();
    expect(get.mock.calls.slice(readsBefore)).toEqual([['/payroll/salary-sheet', sheetParams]]);
  });

  it.each([
    ['/hr/payroll/advances', 'Select employee for advances'],
    ['/hr/payroll/payslips', 'Select employee for payslip'],
  ])('%s: the empty employee picker sits under the sheet error; Retry refills it', async (path, pickerTitle) => {
    let down = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') {
        if (down) throw serverDown();
        return { data: SHEET };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute(path, ['ADMIN']);
    expect(await screen.findByRole('alert', undefined, FIND)).toHaveTextContent(/salary sheet could not be loaded/);
    expect(await screen.findByTitle(pickerTitle, undefined, FIND)).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'ZZ Priya Sheet' })).not.toBeInTheDocument();

    down = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('the error survives an advances load and a payslip load: sheet fails, open Advances then Payslips with an employee picked, back on the sheet it still says failed', async () => {
    const thisMonth = new Date().getMonth() + 1;
    const failingMonth = thisMonth === 1 ? 2 : 1;
    let down = true;
    get.mockImplementation(async (url: string, config?: { params?: { month?: number } }) => {
      if (url === '/payroll/salary-sheet') {
        if (config?.params?.month === failingMonth && down) throw serverDown();
        return { data: SHEET };
      }
      if (url.startsWith('/payroll/advances/')) return { data: ADVANCES };
      if (url.startsWith('/payroll/payslip/')) return { data: PAYSLIP };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('EARNINGS')).toBeInTheDocument();

    // The month changes with the employee still picked; that month's sheet read fails.
    fireEvent.change(screen.getByTitle('Select payslip month'), { target: { value: String(failingMonth) } });
    expect(await screen.findByRole('alert')).toHaveTextContent(/salary sheet could not be loaded/);

    // Advances loads the picked employee's list on opening - the load that used to wipe the banner.
    fireEvent.click(navButton('Advances')!);
    await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/payroll/advances/EMP-1');
    expect(screen.getByRole('alert')).toHaveTextContent(/salary sheet could not be loaded/);

    fireEvent.click(navButton('Salary Sheet')!);
    expect(await screen.findByTitle('Select payroll month', undefined, FIND)).toHaveValue(String(failingMonth));
    expect(screen.getByRole('alert')).toHaveTextContent(/salary sheet could not be loaded/);
    expect(screen.queryByText(SHEET_ABSENT)).not.toBeInTheDocument();

    // Payslips loads the picked employee's payslip on opening - the other load that used to wipe it.
    const payslipReads = () => get.mock.calls.filter(([url]) => String(url).startsWith('/payroll/payslip/')).length;
    const payslipReadsBefore = payslipReads();
    fireEvent.click(navButton('Payslips')!);
    expect(await screen.findByText('EARNINGS', undefined, FIND)).toBeInTheDocument();
    expect(payslipReads()).toBe(payslipReadsBefore + 1);
    expect(screen.getByRole('alert')).toHaveTextContent(/salary sheet could not be loaded/);

    fireEvent.click(navButton('Salary Sheet')!);
    expect(await screen.findByTitle('Select payroll month', undefined, FIND)).toHaveValue(String(failingMonth));
    expect(screen.getByRole('alert')).toHaveTextContent(/salary sheet could not be loaded/);
    expect(screen.queryByText(SHEET_ABSENT)).not.toBeInTheDocument();

    down = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('table')).toBeInTheDocument();
    expect(screen.getByText('ZZ Priya Sheet')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  // The real client retries a failed GET for about 7 seconds before it gives
  // up, so "still in flight" is a window a person can act in. The salary-sheet
  // and advances reads used to share ONE loading flag: whichever answered
  // first ended the other's spinner, and the read still in flight showed as
  // "No payroll run is saved" / "No advances recorded".
  it('a sheet read still in flight is a spinner, never "No payroll run is saved", after an advances load finishes', async () => {
    const thisMonth = new Date().getMonth() + 1;
    const slowMonth = thisMonth === 1 ? 2 : 1;
    let failSlowMonth: () => void = () => {};
    get.mockImplementation(async (url: string, config?: { params?: { month?: number } }) => {
      if (url === '/payroll/salary-sheet') {
        if (config?.params?.month === slowMonth) {
          return new Promise((_resolve, reject) => { failSlowMonth = () => reject(serverDown()); });
        }
        return { data: SHEET };
      }
      if (url.startsWith('/payroll/advances/')) return { data: ADVANCES };
      if (url.startsWith('/payroll/payslip/')) return { data: PAYSLIP };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('EARNINGS')).toBeInTheDocument();

    // That month's sheet read starts and does not answer yet.
    fireEvent.change(screen.getByTitle('Select payslip month'), { target: { value: String(slowMonth) } });
    // The advances load starts and FINISHES while the sheet read is still out.
    fireEvent.click(navButton('Advances')!);
    await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByText('Pending')).toBeInTheDocument();

    fireEvent.click(navButton('Salary Sheet')!);
    expect(await screen.findByTitle('Select payroll month', undefined, FIND)).toHaveValue(String(slowMonth));
    expect(screen.queryByText(SHEET_ABSENT)).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Payroll Run' })).not.toBeInTheDocument();
    expect(screen.getByRole('status', { name: 'Loading the salary sheet' })).toBeInTheDocument();
    // An export now would be the same header-only "nobody was paid" file.
    expect(screen.getByRole('button', { name: /Export/ })).toBeDisabled();

    await act(async () => { failSlowMonth(); });
    expect(await screen.findByRole('alert')).toHaveTextContent(/salary sheet could not be loaded/);
    expect(screen.queryByText(SHEET_ABSENT)).not.toBeInTheDocument();
    expect(screen.queryByRole('status', { name: 'Loading the salary sheet' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Export/ })).toBeDisabled();
  });

  it('an advances read still in flight is a spinner, never "No advances recorded", after a sheet load finishes', async () => {
    const thisMonth = new Date().getMonth() + 1;
    const slowMonth = thisMonth === 1 ? 2 : 1;
    let releaseSheet: () => void = () => {};
    let releaseAdvances: () => void = () => {};
    get.mockImplementation(async (url: string, config?: { params?: { month?: number } }) => {
      if (url === '/payroll/salary-sheet') {
        if (config?.params?.month === slowMonth) {
          return new Promise((resolve) => { releaseSheet = () => resolve({ data: SHEET }); });
        }
        return { data: SHEET };
      }
      if (url.startsWith('/payroll/advances/')) {
        return new Promise((resolve) => { releaseAdvances = () => resolve({ data: ADVANCES }); });
      }
      if (url.startsWith('/payroll/payslip/')) return { data: PAYSLIP };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('EARNINGS')).toBeInTheDocument();

    // The month changes (sheet read out), then Advances opens (advances read out).
    fireEvent.change(screen.getByTitle('Select payslip month'), { target: { value: String(slowMonth) } });
    fireEvent.click(navButton('Advances')!);
    await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(get).toHaveBeenCalledWith('/payroll/advances/EMP-1');

    // The sheet answers first: the employee list is back, the advances read is still out.
    await act(async () => { releaseSheet(); });
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    expect(screen.queryByText('No advances recorded')).not.toBeInTheDocument();
    expect(screen.getByRole('status', { name: 'Loading advances' })).toBeInTheDocument();

    await act(async () => { releaseAdvances(); });
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    expect(screen.queryByRole('status', { name: 'Loading advances' })).not.toBeInTheDocument();
    expect(screen.queryByText('No advances recorded')).not.toBeInTheDocument();
  });

  it('changing the month after a failed read clears the error when the new month answers', async () => {
    const thisMonth = new Date().getMonth() + 1;
    const otherMonth = thisMonth === 1 ? 2 : 1;
    get.mockImplementation(async (url: string, config?: { params?: { month?: number } }) => {
      if (url === '/payroll/salary-sheet') {
        if (config?.params?.month === thisMonth) throw serverDown();
        return { data: { salaries: [], total: 0 } };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll', ['ADMIN']);
    expect(await screen.findByRole('alert', undefined, FIND)).toHaveTextContent(/salary sheet could not be loaded/);
    fireEvent.change(screen.getByTitle('Select payroll month'), { target: { value: String(otherMonth) } });
    // The other month genuinely has no payroll run: the absence text, and no error.
    expect(await screen.findByText(SHEET_ABSENT)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });

  it('a 403 shows the access notice, not the read-failed alert, no Retry, no "No payroll run is saved"', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') {
        throw Object.assign(new Error('403'), {
          response: { status: 403, data: { detail: 'The salary sheet is restricted to administrators.' } },
        });
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll', ['ADMIN']);
    expect(await screen.findByText('You do not have access to payroll data', undefined, FIND)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.queryByText(SHEET_ABSENT)).not.toBeInTheDocument();
  });
});

describe('advances: a failed read says so, with Retry, never "No advances recorded"', () => {
  const TWO = {
    salaries: [SHEET.salaries[0], { ...SHEET.salaries[0], salary_record_id: 'SR-2', employee_id: 'EMP-2', employee_name: 'ZZ Ravi Second' }],
  };
  const RAVI = {
    advances: [{
      advance_id: 'ADV-7', employee_id: 'EMP-2', employee_name: 'ZZ Ravi Second',
      amount: 7300, date_requested: '2026-09-07', status: 'approved',
    }],
  };

  async function openAdvances() {
    renderRoute('/hr/payroll/advances', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    return picker;
  }

  it('employee 1 shown, employee 2 read fails -> error + Retry; Retry sends ONE read and shows employee 2', async () => {
    let down = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: TWO };
      if (url === '/payroll/advances/EMP-1') return { data: ADVANCES };
      if (url === '/payroll/advances/EMP-2') {
        if (down) throw serverDown();
        return { data: RAVI };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    const picker = await openAdvances();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('₹1,000')).toBeInTheDocument();

    fireEvent.change(picker, { target: { value: 'EMP-2' } });
    expect(await screen.findByRole('alert')).toHaveTextContent(/advances could not be loaded/);
    expect(screen.queryByText('No advances recorded')).not.toBeInTheDocument();
    expect(screen.queryByText('Failed to load advances')).not.toBeInTheDocument();
    expect(screen.queryByText('₹1,000')).not.toBeInTheDocument();
    expect(screen.queryByText('Pending')).not.toBeInTheDocument();

    down = false;
    const readsBefore = get.mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('₹7,300')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(get.mock.calls.slice(readsBefore)).toEqual([['/payroll/advances/EMP-2']]);
  });

  it('picking another employee takes the failed read off the screen', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: TWO };
      if (url === '/payroll/advances/EMP-1') return { data: ADVANCES };
      if (url === '/payroll/advances/EMP-2') throw serverDown();
      throw new Error(`unexpected GET ${url}`);
    });
    const picker = await openAdvances();
    fireEvent.change(picker, { target: { value: 'EMP-2' } });
    expect(await screen.findByRole('alert')).toHaveTextContent(/advances could not be loaded/);
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('₹1,000')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('a 403 shows the access notice, not the read-failed alert, no Retry, no "No advances recorded"', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/advances/')) {
        throw Object.assign(new Error('403'), {
          response: { status: 403, data: { detail: "Another employee's salary advances are restricted to administrators." } },
        });
      }
      throw new Error(`unexpected GET ${url}`);
    });
    const picker = await openAdvances();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('You do not have access to payroll data')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.queryByText('No advances recorded')).not.toBeInTheDocument();
  });

  it('a genuine empty answer stays "No advances recorded", with no error and no Retry', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      if (url.startsWith('/payroll/advances/')) return { data: { advances: [] } };
      throw new Error(`unexpected GET ${url}`);
    });
    const picker = await openAdvances();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('No advances recorded')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });
});

// Audit L3-24: the payslip on screen must be the one for the month in the
// selector. It used to load only when the EMPLOYEE was picked, so changing the
// month left the previous month's payslip (and its net pay) on screen.
describe('payslips: the payslip follows the month and year selectors', () => {
  const slipFor = (month: number, year: number, netPay: number) => ({
    payslip: {
      ...PAYSLIP.payslip, month, year,
      breakdown: { ...PAYSLIP.payslip.breakdown, net_pay: netPay },
    },
  });
  const year = new Date().getFullYear();

  async function openSlip(answer: (month: number, year: number) => unknown) {
    get.mockImplementation(async (url: string) => {
      if (url === '/payroll/salary-sheet') return { data: SHEET };
      const m = /^\/payroll\/payslip\/EMP-1\/(\d+)\/(\d+)$/.exec(url);
      if (m) return { data: await answer(Number(m[1]), Number(m[2])) };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    fireEvent.change(await screen.findByTitle('Select payslip month', undefined, FIND), { target: { value: '2' } });
    const picker = screen.getByTitle('Select employee for payslip');
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
  }

  it('changing the month loads that month and takes the old payslip off the screen', async () => {
    await openSlip((month, y) => (month === 2 ? slipFor(2, y, 17650) : { payslip: null }));
    expect(await screen.findByText(`February ${year}`)).toBeInTheDocument();
    expect(screen.getByText('₹17,650')).toBeInTheDocument();

    fireEvent.change(screen.getByTitle('Select payslip month'), { target: { value: '3' } });
    expect(await screen.findByText('No payslip found for selected month')).toBeInTheDocument();
    expect(screen.queryByText(`February ${year}`)).not.toBeInTheDocument();
    expect(screen.queryByText('₹17,650')).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(`/payroll/payslip/EMP-1/3/${year}`);
  });

  it('changing the year reloads too', async () => {
    await openSlip((month, y) => slipFor(month, y, y === year ? 17650 : 16000));
    expect(await screen.findByText('₹17,650')).toBeInTheDocument();
    fireEvent.change(screen.getByTitle('Select payslip year'), { target: { value: String(year - 1) } });
    expect(await screen.findByText(`February ${year - 1}`)).toBeInTheDocument();
    expect(screen.getByText('₹16,000')).toBeInTheDocument();
  });

  it('a slow answer for the month you left never lands under the month you picked', async () => {
    let releaseFebruary: (v: unknown) => void = () => {};
    await openSlip((month, y) => (
      month === 2
        ? new Promise((resolve) => { releaseFebruary = () => resolve(slipFor(2, y, 17650)); })
        : slipFor(month, y, 15000)
    ));
    // February is still on its way when March is picked and answers first.
    fireEvent.change(screen.getByTitle('Select payslip month'), { target: { value: '3' } });
    expect(await screen.findByText(`March ${year}`)).toBeInTheDocument();
    releaseFebruary(null);
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByText(`March ${year}`)).toBeInTheDocument();
    expect(screen.getByText('₹15,000')).toBeInTheDocument();
    expect(screen.queryByText('₹17,650')).not.toBeInTheDocument();
  });

  // Audit L3-24, the fourth selector: the shop. The picked employee belongs to
  // the shop they were picked in; their payslip stayed on screen under a picker
  // that already listed the new shop's staff.
  it('changing the shop clears the picked employee and takes their payslip off the screen', async () => {
    const OTHER_SHOP = { salaries: [{ ...SHEET.salaries[0], employee_id: 'EMP-9', employee_name: 'ZZ Other Shop' }] };
    get.mockImplementation(async (url: string, config?: { params?: { store_id?: string } }) => {
      if (url === '/payroll/salary-sheet') {
        return { data: config?.params?.store_id === 'ZZ-STORE-B' ? OTHER_SHOP : SHEET };
      }
      if (url.startsWith('/payroll/payslip/EMP-1/')) return { data: slipFor(2, year, 17650) };
      if (url.startsWith('/payroll/advances/')) return { data: ADVANCES };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('₹17,650')).toBeInTheDocument();

    act(() => switchShop('ZZ-STORE-B'));
    expect(await screen.findByRole('option', { name: 'ZZ Other Shop' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'ZZ Priya Sheet' })).not.toBeInTheDocument();
    expect(picker).toHaveValue('');
    expect(screen.queryByText('₹17,650')).not.toBeInTheDocument();
    expect(screen.queryByText('EARNINGS')).not.toBeInTheDocument();
  });

  it('an employee picked on Advances has their payslip loaded when Payslips opens', async () => {
    renderRoute('/hr/payroll/advances', ['ADMIN']);
    const advPicker = await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(advPicker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    fireEvent.click(navButton('Payslips')!);
    expect(await screen.findByText('EARNINGS', undefined, FIND)).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(expect.stringMatching(/^\/payroll\/payslip\/EMP-1\/\d+\/\d+$/));
  });
});

// Audit L3-24, the Advances half. Advances and Payslips share ONE picked
// employee. The advances list was loaded only by the Advances picker's own
// onChange and never cleared, so after the employee (or the shop) changed
// anywhere else, one person's advances sat under another person's name.
describe('advances: the list on screen belongs to the employee in the picker', () => {
  const SECOND = { ...SHEET.salaries[0], salary_record_id: 'SR-2', employee_id: 'EMP-2', employee_name: 'ZZ Second Staff' };
  const OTHER_SHOP = { salaries: [{ ...SHEET.salaries[0], employee_id: 'EMP-9', employee_name: 'ZZ Other Shop' }] };
  const SECOND_ADVANCES = {
    advances: [{
      advance_id: 'ADV-7', employee_id: 'EMP-2', employee_name: 'ZZ Second Staff',
      amount: 7300, date_requested: '2026-09-07', status: 'approved',
    }],
  };

  /** EMP-1 has the two ADVANCES rows (Pending 1,000 and Deducted 500), EMP-2 one of 7,300, EMP-9 none. */
  function route(firstAnswer: () => unknown = () => ADVANCES) {
    get.mockImplementation(async (url: string, config?: { params?: { store_id?: string } }) => {
      if (url === '/payroll/salary-sheet') {
        return { data: config?.params?.store_id === 'ZZ-STORE-B' ? OTHER_SHOP : { salaries: [SHEET.salaries[0], SECOND] } };
      }
      if (url === '/payroll/advances/EMP-1') return { data: await firstAnswer() };
      if (url === '/payroll/advances/EMP-2') return { data: SECOND_ADVANCES };
      if (url === '/payroll/advances/EMP-9') return { data: { advances: [] } };
      if (url.startsWith('/payroll/payslip/')) return { data: PAYSLIP };
      throw new Error(`unexpected GET ${url}`);
    });
  }

  async function pickFirstOnAdvances() {
    renderRoute('/hr/payroll/advances', ['ADMIN']);
    const picker = await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(picker, { target: { value: 'EMP-1' } });
    return picker;
  }

  async function pickOnPayslipsAndComeBack(employeeId: string, optionName: string) {
    fireEvent.click(navButton('Payslips')!);
    const slipPicker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(await screen.findByRole('option', { name: optionName })).toBeInTheDocument();
    fireEvent.change(slipPicker, { target: { value: employeeId } });
    expect(await screen.findByText('EARNINGS')).toBeInTheDocument();
    fireEvent.click(navButton('Advances')!);
    return screen.findByTitle('Select employee for advances', undefined, FIND);
  }

  it('an employee picked on Payslips: Advances shows THEIR advances, not the previous employee\'s', async () => {
    route();
    await pickFirstOnAdvances();
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    expect(screen.getByText('₹1,000')).toBeInTheDocument();

    expect(await pickOnPayslipsAndComeBack('EMP-2', 'ZZ Second Staff')).toHaveValue('EMP-2');
    expect(await screen.findByText('₹7,300')).toBeInTheDocument();
    expect(screen.queryByText('₹1,000')).not.toBeInTheDocument();
    expect(screen.queryByText('Pending')).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/payroll/advances/EMP-2');
  });

  it('after a shop change, an employee of the new shop never shows the old shop\'s advances', async () => {
    route();
    const picker = await pickFirstOnAdvances();
    expect(await screen.findByText('Pending')).toBeInTheDocument();

    act(() => switchShop('ZZ-STORE-B'));
    expect(await screen.findByRole('option', { name: 'ZZ Other Shop' })).toBeInTheDocument();
    expect(picker).toHaveValue('');
    expect(screen.queryByText('Pending')).not.toBeInTheDocument();

    expect(await pickOnPayslipsAndComeBack('EMP-9', 'ZZ Other Shop')).toHaveValue('EMP-9');
    expect(await screen.findByText('No advances recorded')).toBeInTheDocument();
    expect(screen.queryByText('Pending')).not.toBeInTheDocument();
    expect(screen.queryByText('₹1,000')).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/payroll/advances/EMP-9');
  });

  it('a slow answer for the employee you left never lands under the employee you picked', async () => {
    let releaseFirst: () => void = () => {};
    route(() => new Promise((resolve) => { releaseFirst = () => resolve(ADVANCES); }));
    const picker = await pickFirstOnAdvances();
    // EMP-1's advances are still on their way when EMP-2 is picked and answers first.
    fireEvent.change(picker, { target: { value: 'EMP-2' } });
    expect(await screen.findByText('₹7,300')).toBeInTheDocument();
    releaseFirst();
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByText('₹7,300')).toBeInTheDocument();
    expect(screen.queryByText('Pending')).not.toBeInTheDocument();
    expect(screen.queryByText('₹1,000')).not.toBeInTheDocument();
  });
});

describe('the picks live in PayrollLayout, so they survive moving between sections', () => {
  it('month, year and employee picked on one section are still picked on the next', async () => {
    const year = new Date().getFullYear();
    renderRoute('/hr/payroll', ['ADMIN']);
    // Sheet: pick a month and year.
    fireEvent.change(await screen.findByTitle('Select payroll month', undefined, FIND), { target: { value: '3' } });
    fireEvent.change(screen.getByTitle('Select payroll year'), { target: { value: String(year - 1) } });
    // Advances: pick the employee.
    fireEvent.click(navButton('Advances')!);
    const advPicker = await screen.findByTitle('Select employee for advances', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(advPicker, { target: { value: 'EMP-1' } });
    expect(await screen.findByText('Pending')).toBeInTheDocument();
    // Payslips: all three picks are still there.
    fireEvent.click(navButton('Payslips')!);
    const slipPicker = await screen.findByTitle('Select employee for payslip', undefined, FIND);
    expect(slipPicker).toHaveValue('EMP-1');
    expect(screen.getByTitle('Select payslip month')).toHaveValue('3');
    expect(screen.getByTitle('Select payslip year')).toHaveValue(String(year - 1));
    // And back on the sheet the month/year are unchanged too.
    fireEvent.click(navButton('Salary Sheet')!);
    expect(await screen.findByTitle('Select payroll month', undefined, FIND)).toHaveValue('3');
    expect(screen.getByTitle('Select payroll year')).toHaveValue(String(year - 1));
  });
});

describe('the salary gate is unchanged: SUPERADMIN + ADMIN only, at every payroll address', () => {
  it('SALARY_ROLES is exactly the two roles (owner ruling 2026-08-10 - never widen)', () => {
    expect(SALARY_ROLES).toEqual(['SUPERADMIN', 'ADMIN']);
  });

  const PAYROLL_URLS = ['/hr/payroll', '/hr/payroll/advances', '/hr/payroll/payslips'];
  // Every other HR-module role: they can open /hr/today, so the refusal below
  // is the payroll gate's own, not the module's.
  const REFUSED = ['ACCOUNTANT', 'STORE_MANAGER', 'AREA_MANAGER']
    .flatMap((role) => PAYROLL_URLS.map((url) => [role, url] as const));

  it.each(REFUSED)('%s is refused %s, and no salary data is even requested', async (role, url) => {
    renderRoute(url, [role]);
    expect(await screen.findByText('ZZ-DENIED', undefined, FIND)).toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });

  it('SUPERADMIN opens the sheet', async () => {
    renderRoute('/hr/payroll', ['SUPERADMIN']);
    expect(await screen.findByText('ZZ Priya Sheet', undefined, FIND)).toBeInTheDocument();
  });
});

describe('HRLayout offers the payroll sections only to the salary roles', () => {
  it('ACCOUNTANT sees the HR sections but no payroll row', async () => {
    renderRoute('/hr/today', ['ACCOUNTANT']);
    expect(await screen.findByRole('button', { name: /^Leave Requests/ }, FIND)).toBeInTheDocument();
    for (const label of PAYROLL_LABELS) expect(navButton(label)).not.toBeInTheDocument();
  });

  it('ADMIN sees all three payroll rows next to the HR sections', async () => {
    renderRoute('/hr/today', ['ADMIN']);
    expect(await screen.findByRole('button', { name: /^Leave Requests/ }, FIND)).toBeInTheDocument();
    for (const label of PAYROLL_LABELS) expect(navButton(label)).toBeInTheDocument();
  });
});

// Codex round 2 on PR #1410 (L3-24): the ONE salary-sheet load feeds the
// sheet table, its export and both employee pickers. An older month's answer
// that arrived after the selected month's replaced the list, so the picker
// under "January" offered November's (empty) staff list. The selected month's
// list must survive any later answer (or failure) for a month already left.
describe('salary sheet: the list and the pickers it feeds belong to the selected month', () => {
  const thisMonth = new Date().getMonth() + 1;
  const picked = thisMonth === 1 ? 2 : 1;
  const PICKED = { salaries: [{ ...SHEET.salaries[0], employee_id: 'EMP-7', employee_name: 'ZZ Picked Month' }] };

  async function pickWhileOldMonthIsHeld(oldAnswer: 'empty' | 'error') {
    let releaseOld: () => void = () => {};
    get.mockImplementation(async (url: string, config?: { params?: { month?: number } }) => {
      if (url === '/payroll/salary-sheet') {
        if (config?.params?.month === thisMonth) {
          // The month the screen opened on: its answer is held, then arrives LAST.
          return new Promise((resolve, reject) => {
            releaseOld = () => (oldAnswer === 'empty'
              ? resolve({ data: { salaries: [] } })
              : reject(new Error('network')));
          });
        }
        return { data: PICKED };
      }
      if (url.startsWith('/payroll/payslip/')) return { data: { payslip: null } };
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    fireEvent.change(await screen.findByTitle('Select payslip month', undefined, FIND), { target: { value: String(picked) } });
    expect(await screen.findByRole('option', { name: 'ZZ Picked Month' })).toBeInTheDocument();
    await act(async () => {
      releaseOld();
      await new Promise((r) => setTimeout(r, 50));
    });
  }

  it("an older month's empty answer arriving last does not empty the picked month's employee list", async () => {
    await pickWhileOldMonthIsHeld('empty');
    expect(screen.getByTitle('Select payslip month')).toHaveValue(String(picked));
    expect(screen.getByRole('option', { name: 'ZZ Picked Month' })).toBeInTheDocument();
    fireEvent.change(screen.getByTitle('Select employee for payslip'), { target: { value: 'EMP-7' } });
    expect(get).toHaveBeenCalledWith(`/payroll/payslip/EMP-7/${picked}/${new Date().getFullYear()}`);
  });

  it("an older month's failure arriving last neither empties the list nor shows an error", async () => {
    await pickWhileOldMonthIsHeld('error');
    expect(screen.getByRole('option', { name: 'ZZ Picked Month' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be loaded|Failed to load/)).not.toBeInTheDocument();
  });

  it("changing the month takes the old month's list off the screen before the new one answers", async () => {
    let releasePicked: () => void = () => {};
    get.mockImplementation(async (url: string, config?: { params?: { month?: number } }) => {
      if (url === '/payroll/salary-sheet') {
        if (config?.params?.month === thisMonth) return { data: SHEET };
        return new Promise((resolve) => { releasePicked = () => resolve({ data: PICKED }); });
      }
      throw new Error(`unexpected GET ${url}`);
    });
    renderRoute('/hr/payroll/payslips', ['ADMIN']);
    const monthPicker = await screen.findByTitle('Select payslip month', undefined, FIND);
    expect(await screen.findByRole('option', { name: 'ZZ Priya Sheet' })).toBeInTheDocument();
    fireEvent.change(monthPicker, { target: { value: String(picked) } });
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(screen.queryByRole('option', { name: 'ZZ Priya Sheet' })).not.toBeInTheDocument();
    await act(async () => { releasePicked(); await new Promise((r) => setTimeout(r, 20)); });
    expect(await screen.findByRole('option', { name: 'ZZ Picked Month' })).toBeInTheDocument();
  });
});
