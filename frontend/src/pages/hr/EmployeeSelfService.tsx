// ============================================================================
// IMS 2.0 — My Work (Employee Self-Service)
// ============================================================================
// A mobile-first, single-column dashboard ANY staff role can open to see THEIR
// OWN: this-month attendance (read-only grid + present/absent/late counts),
// latest payslip (view + download), commission/incentive to-date, and leave
// balance. Designed for floor staff on a phone (clean at <=390px, large tap
// targets) but works fine on desktop too.
//
// Data comes ONLY from the self-read endpoints under /hr/me/* (hrApi.getMy*),
// which are mounted OUTSIDE the HR finance-role gate and pinned to the
// requesting user server-side -- so a Sales Staff / Cashier / Optometrist /
// Workshop role can use this even though they cannot hit the rest of HR/Payroll.
// Every card fails soft: a failed read just shows an empty state.
//
// Light theme only. No mock data.

import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  CalendarCheck, Clock, FileText, TrendingUp, Award, Download,
  ChevronLeft, ChevronRight, Loader2, Plus, X,
} from 'lucide-react';
import { hrApi } from '../../services/api';
import type {
  MyAttendance, MyLeaves, MyPayslip, MyCommission,
} from '../../services/api/hr';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { SettingsLoadError } from '../../components/settings/SettingsLoadError';
import { PAYSLIP_STATUS_LABEL, payslipStatusBadge } from './payroll/payrollShared';

// Leave types offered in the picker. The SERVER's _VALID_LEAVE_TYPES whitelist
// (backend hr.LeaveCreate) is the authority -- it also accepts LWP/LOP, which
// are aliases of UNPAID and deliberately left out of the picker. An option
// added here that the server does not know is rejected with a 422.
export const LEAVE_TYPE_OPTIONS = [
  { value: 'CASUAL', label: 'Casual' },
  { value: 'SICK', label: 'Sick' },
  { value: 'EARNED', label: 'Earned' },
  { value: 'PRIVILEGE', label: 'Privilege' },
  { value: 'MATERNITY', label: 'Maternity' },
  { value: 'PATERNITY', label: 'Paternity' },
  { value: 'UNPAID', label: 'Unpaid' },
] as const;

/**
 * Client-side mirror of what the server rejects anyway (422): both dates
 * present and ordered, a type picked, a non-empty reason. The server stays the
 * authority for everything else (type whitelist, 1-year backdate cap, overlap
 * with an existing APPROVED/PENDING leave -> 409). Returns the exact
 * snake_case payload POST /hr/me/leaves expects.
 */
export function buildLeaveApplication(input: {
  leaveType: string;
  fromDate: string;
  toDate: string;
  reason: string;
}):
  | { ok: true; payload: { leave_type: string; from_date: string; to_date: string; reason: string } }
  | { ok: false; error: string } {
  const { leaveType, fromDate, toDate, reason } = input;
  if (!leaveType) return { ok: false, error: 'Pick a leave type.' };
  if (!fromDate || !toDate) return { ok: false, error: 'Pick both dates.' };
  // ISO 'YYYY-MM-DD' strings compare correctly as strings.
  if (toDate < fromDate) return { ok: false, error: 'End date cannot be before start date.' };
  if (!reason.trim()) return { ok: false, error: 'Please give a short reason.' };
  return {
    ok: true,
    payload: { leave_type: leaveType, from_date: fromDate, to_date: toDate, reason: reason.trim() },
  };
}

/** Only a still-undecided request can be cancelled (server 400s otherwise). */
export function canCancelLeave(status: string | undefined | null): boolean {
  return (status || '').toUpperCase() === 'PENDING';
}

function localIsoToday(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

const MONTH_NAMES = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
];

function rupee(n: number | undefined | null): string {
  return `₹${Number(n || 0).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;
}

export function EmployeeSelfService() {
  const { user } = useAuth();
  const toast = useToast();
  const now = new Date();

  // Month selector shared by the attendance + commission cards.
  const [month, setMonth] = useState(now.getMonth() + 1); // 1-12
  const [year, setYear] = useState(now.getFullYear());

  const [attendance, setAttendance] = useState<MyAttendance | null>(null);
  const [commission, setCommission] = useState<MyCommission | null>(null);
  const [payslip, setPayslip] = useState<MyPayslip | null>(null);
  // A newer month whose payroll is still a draft: said plainly, no figures.
  const [payslipNotReady, setPayslipNotReady] = useState<{ month: number; year: number } | null>(null);
  // The payslip read failed: said so, never "No payslip generated yet".
  const [payslipFailed, setPayslipFailed] = useState(false);
  const [leaves, setLeaves] = useState<MyLeaves | null>(null);
  // STORE-B4-01: the leave read failed -- never "Taken 0 / No leaves".
  const [leavesFailed, setLeavesFailed] = useState(false);
  // Same rule for the month reads: a failed read is never "Present 0" or
  // "No sales recorded this month yet."
  const [attendanceFailed, setAttendanceFailed] = useState(false);
  const [commissionFailed, setCommissionFailed] = useState(false);
  const [loadingMonth, setLoadingMonth] = useState(false);
  const [loadingStatic, setLoadingStatic] = useState(true);

  // Month-scoped reads (attendance + commission) reload when the month changes.
  const loadMonth = useCallback(async () => {
    setLoadingMonth(true);
    try {
      let attFailed = false;
      let commFailed = false;
      const [att, comm] = await Promise.all([
        hrApi.getMyAttendance({ month, year }).catch(() => { attFailed = true; return null; }),
        hrApi.getMyCommission({ month, year }).catch(() => { commFailed = true; return null; }),
      ]);
      setAttendance(att);
      setCommission(comm);
      setAttendanceFailed(attFailed);
      setCommissionFailed(commFailed);
    } finally {
      setLoadingMonth(false);
    }
  }, [month, year]);

  // Year-scoped / latest reads (payslip + leave balance) load once.
  const loadStatic = useCallback(async () => {
    setLoadingStatic(true);
    try {
      let leavesReadFailed = false;
      const [slip, lv] = await Promise.all([
        hrApi.getMyPayslip().catch(() => null),
        hrApi.getMyLeaves({ year: now.getFullYear() }).catch(() => { leavesReadFailed = true; return null; }),
      ]);
      setPayslipFailed(slip === null);
      setPayslip(slip?.payslip ?? null);
      setPayslipNotReady(slip?.not_ready ?? null);
      setLeaves(lv);
      setLeavesFailed(leavesReadFailed);
    } finally {
      setLoadingStatic(false);
    }
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => { loadMonth(); }, [loadMonth]);
  useEffect(() => { loadStatic(); }, [loadStatic]);

  // --- Apply-for-leave form state ---------------------------------------
  const [showApply, setShowApply] = useState(false);
  const [leaveType, setLeaveType] = useState<string>('CASUAL');
  const [fromDate, setFromDate] = useState<string>(localIsoToday());
  const [toDate, setToDate] = useState<string>(localIsoToday());
  const [reason, setReason] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [cancellingId, setCancellingId] = useState<string | null>(null);

  const submitLeave = async () => {
    const built = buildLeaveApplication({ leaveType, fromDate, toDate, reason });
    if (!built.ok) {
      toast.error(built.error);
      return;
    }
    setSubmitting(true);
    try {
      const res = await hrApi.applyMyLeave(built.payload);
      toast.success(
        res.fast_path
          ? 'Leave request sent to your manager for quick approval.'
          : 'Leave request submitted.',
      );
      setShowApply(false);
      setReason('');
      await loadStatic(); // refresh the list + balance
    } catch (e) {
      // The server's own message (e.g. the 409 overlap explanation) is the
      // most useful thing to show.
      toast.error(e instanceof Error ? e.message : 'Could not submit leave request.');
    } finally {
      setSubmitting(false);
    }
  };

  const cancelLeave = async (leaveId: string) => {
    if (!window.confirm('Cancel this leave request?')) return;
    setCancellingId(leaveId);
    try {
      await hrApi.cancelMyLeave(leaveId);
      toast.success('Leave request cancelled.');
      await loadStatic();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Could not cancel leave request.');
    } finally {
      setCancellingId(null);
    }
  };

  const shiftMonth = (delta: number) => {
    let m = month + delta;
    let y = year;
    if (m < 1) { m = 12; y -= 1; }
    if (m > 12) { m = 1; y += 1; }
    setMonth(m);
    setYear(y);
  };
  // Can't page into the future.
  const atCurrentMonth =
    year > now.getFullYear() ||
    (year === now.getFullYear() && month >= now.getMonth() + 1);

  const att = attendance?.summary;

  // Build a compact day grid from attendance.days (date -> code).
  const dayCells = useMemo(() => {
    const daysInMonth = new Date(year, month, 0).getDate();
    const map = attendance?.days || {};
    return Array.from({ length: daysInMonth }, (_, i) => {
      const day = i + 1;
      const key = `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
      return { day, code: map[key] || '-' };
    });
  }, [attendance, month, year]);

  const payslipStatus = PAYSLIP_STATUS_LABEL[payslip?.status ?? ''];
  const notReadyNote = payslipNotReady && (
    <p className="text-sm text-gray-600" role="status">
      Your {MONTH_NAMES[payslipNotReady.month - 1]} {payslipNotReady.year} payslip is not ready yet.
      It will show here once payroll is approved.
    </p>
  );

  const downloadPayslip = () => {
    if (!payslip) return;
    const bd = (payslip.breakdown || {}) as Record<string, any>;
    const monthLabel = payslip.month
      ? `${MONTH_NAMES[(payslip.month || 1) - 1]} ${payslip.year}`
      : '';
    // No 'noopener' here: with it window.open returns null BY SPECIFICATION,
    // so this function gave up and left the staff member looking at an empty
    // about:blank tab. The tab is ours (we write the slip into it), like every
    // other print window in the app.
    const w = window.open('', '_blank');
    if (!w) {
      toast.error('Could not open the payslip. Please allow pop-ups for this site and try again.');
      return;
    }
    const esc = (v: unknown) =>
      String(v ?? '').replace(/[&<>"']/g, (ch) => `&#${ch.charCodeAt(0)};`);
    w.document.write(`<!doctype html><html><head><meta charset="utf-8">
      <title>Payslip ${monthLabel}</title>
      <style>
        body{font-family:Arial,Helvetica,sans-serif;color:#111;max-width:640px;margin:24px auto;padding:0 16px;}
        h1{font-size:18px;margin:0 0 2px;}
        .sub{color:#666;font-size:13px;margin-bottom:18px;}
        table{width:100%;border-collapse:collapse;font-size:14px;}
        td{padding:6px 0;border-bottom:1px solid #eee;}
        td.r{text-align:right;}
        .net td{font-weight:bold;border-top:2px solid #111;border-bottom:none;font-size:16px;padding-top:10px;}
        @media print{button{display:none;}}
      </style></head><body>
      <h1>${esc(payslip.employee_name) || 'Payslip'}</h1>
      <div class="sub">${monthLabel}${payslip.employee_id ? ' &middot; ' + esc(payslip.employee_id) : ''}${payslipStatus ? ' &middot; ' + payslipStatus : ''}</div>
      <table>
        <tr><td>Gross Salary</td><td class="r">${rupee(bd.gross_salary)}</td></tr>
        <tr><td>Total Deductions</td><td class="r">${rupee(bd.total_deductions)}</td></tr>
        <tr class="net"><td>Net Pay</td><td class="r">${rupee(bd.net_pay)}</td></tr>
      </table>
      <p style="margin-top:24px"><button type="button">Print / Save as PDF</button></p>
      </body></html>`);
    w.document.close();
    // Wired from HERE, not with an onclick attribute: the site's
    // Content-Security-Policy refuses inline script, the new tab inherits that
    // policy, and the button did nothing on the live site.
    w.document.querySelector('button')?.addEventListener('click', () => w.print());
  };

  const payslipBd = (payslip?.breakdown || {}) as Record<string, any>;

  return (
    // Single column, phone-comfortable width. Centered so it reads well on a
    // tablet/desktop too without spreading edge to edge.
    <div className="inv-body">
      <div className="mx-auto w-full max-w-md space-y-5 pb-8">
        {/* Header */}
        <header className="pt-1">
          <div className="eyebrow" style={{ marginBottom: 4 }}>My Work</div>
          <h1 className="text-2xl font-bold text-gray-900 leading-tight">
            {user?.name ? `Hi, ${user.name.split(' ')[0]}` : 'My Work'}
          </h1>
          <p className="text-sm text-gray-500 mt-0.5">
            Your attendance, salary, leaves and commission.
          </p>
        </header>

        {/* Month switcher (drives attendance + commission) */}
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => shiftMonth(-1)}
            className="btn-secondary inline-flex items-center justify-center w-11 h-11"
            aria-label="Previous month"
          >
            <ChevronLeft className="w-5 h-5" />
          </button>
          <div className="flex-1 text-center font-semibold text-gray-900">
            {MONTH_NAMES[month - 1]} {year}
          </div>
          <button
            type="button"
            onClick={() => shiftMonth(1)}
            disabled={atCurrentMonth}
            className="btn-secondary inline-flex items-center justify-center w-11 h-11 disabled:opacity-40"
            aria-label="Next month"
          >
            <ChevronRight className="w-5 h-5" />
          </button>
        </div>

        {/* Attendance card */}
        <section className="card p-4">
          <h2 className="text-sm font-semibold text-gray-600 uppercase tracking-wide mb-3 flex items-center gap-2">
            <CalendarCheck className="w-4 h-4" /> Attendance
          </h2>
          {loadingMonth ? (
            <CardSpinner />
          ) : (
            <>
              {/* Big tappable stat tiles — 2 cols on phone, 4 on tablet+ */}
              <div className="grid grid-cols-2 tablet:grid-cols-4 gap-2.5">
                <Stat label="Present" value={attendanceFailed ? '—' : att?.present ?? 0} tone="green" />
                <Stat label="Absent" value={attendanceFailed ? '—' : att?.absent ?? 0} tone="red" />
                <Stat label="Late" value={attendanceFailed ? '—' : att?.late ?? 0} tone="amber" />
                <Stat label="Half Day" value={attendanceFailed ? '—' : att?.half_day ?? 0} tone="yellow" />
              </div>
              <div className="grid grid-cols-2 gap-2.5 mt-2.5">
                <Stat label="On Leave" value={attendanceFailed ? '—' : att?.leave ?? 0} tone="blue" />
                <Stat label="Week Off" value={attendanceFailed ? '—' : att?.week_off ?? 0} tone="gray" />
              </div>

              {/* Read-only day grid */}
              {attendanceFailed ? (
                <div className="mt-3">
                  <SettingsLoadError
                    message="Your attendance could not be loaded. The counts are unknown until it loads."
                    onRetry={loadMonth}
                  />
                </div>
              ) : (
              <div className="mt-4">
                <p className="text-xs text-gray-400 mb-2">Daily record</p>
                <div className="grid grid-cols-7 gap-1.5">
                  {dayCells.map(({ day, code }) => (
                    <div
                      key={day}
                      className={`flex flex-col items-center justify-center rounded-md py-1.5 text-[11px] leading-none ${codeClasses(code)}`}
                      title={`Day ${day}: ${codeLabel(code)}`}
                    >
                      <span className="font-semibold">{day}</span>
                      <span className="mt-0.5 opacity-80">{code === '-' ? '' : code}</span>
                    </div>
                  ))}
                </div>
                <Legend />
              </div>
              )}
            </>
          )}
        </section>

        {/* Payslip card */}
        <section className="card p-4">
          <h2 className="text-sm font-semibold text-gray-600 uppercase tracking-wide mb-3 flex items-center gap-2">
            <FileText className="w-4 h-4" /> Latest Payslip
          </h2>
          {loadingStatic ? (
            <CardSpinner />
          ) : payslipFailed ? (
            <div role="alert" className="text-sm text-red-700">
              Your payslip could not be loaded just now.{' '}
              <button type="button" className="underline" onClick={() => loadStatic()}>
                Try again
              </button>
            </div>
          ) : payslip ? (
            <div>
              {notReadyNote && <div className="mb-3">{notReadyNote}</div>}
              <p className="text-xs text-gray-500 flex items-center gap-2">
                {payslip.month ? `${MONTH_NAMES[(payslip.month || 1) - 1]} ${payslip.year}` : 'Most recent'}
                {payslipStatus && <span className={payslipStatusBadge(payslip.status)}>{payslipStatus}</span>}
              </p>
              <p className="text-3xl font-bold text-green-700 mt-1">
                {rupee(payslipBd.net_pay)}
              </p>
              <p className="text-xs text-gray-400 mt-0.5">Net pay</p>
              <div className="grid grid-cols-2 gap-3 mt-3 text-sm">
                <div className="bg-gray-50 rounded-lg p-3">
                  <p className="text-xs text-gray-500 mb-0.5">Gross</p>
                  <p className="font-semibold text-gray-900">{rupee(payslipBd.gross_salary)}</p>
                </div>
                <div className="bg-gray-50 rounded-lg p-3">
                  <p className="text-xs text-gray-500 mb-0.5">Deductions</p>
                  <p className="font-semibold text-gray-900">{rupee(payslipBd.total_deductions)}</p>
                </div>
              </div>
              <button
                type="button"
                onClick={downloadPayslip}
                className="btn-secondary w-full mt-3 inline-flex items-center justify-center gap-2 h-11"
              >
                <Download className="w-4 h-4" /> View / Download
              </button>
            </div>
          ) : notReadyNote || (
            <p className="text-sm text-gray-400">No payslip generated yet.</p>
          )}
        </section>

        {/* Commission card */}
        <section className="card p-4">
          <h2 className="text-sm font-semibold text-gray-600 uppercase tracking-wide mb-3 flex items-center gap-2">
            <Award className="w-4 h-4" /> Commission ({MONTH_NAMES[month - 1]})
          </h2>
          {loadingMonth ? (
            <CardSpinner />
          ) : commissionFailed ? (
            <SettingsLoadError
              message="Your commission could not be loaded. Sales and commission are unknown until it loads."
              onRetry={loadMonth}
            />
          ) : commission && (commission.sales_count > 0 || commission.commission_amount > 0) ? (
            <div>
              <div className="grid grid-cols-2 gap-3">
                <div className="bg-bv-red-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Sales</p>
                  <p className="text-2xl font-bold text-gray-900">{commission.sales_count}</p>
                </div>
                <div className="bg-bv-red-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Revenue</p>
                  <p className="text-xl font-bold text-gray-900">
                    {Number(commission.revenue).toLocaleString('en-IN', { maximumFractionDigits: 0 })}
                  </p>
                </div>
              </div>
              {commission.commission_rate_percent > 0 ? (
                <div className="bg-green-50 rounded-lg p-3 text-center mt-3">
                  <p className="text-xs text-gray-500 mb-1">
                    Commission @ {commission.commission_rate_percent}%
                  </p>
                  <p className="text-3xl font-bold text-green-700">
                    {rupee(commission.commission_amount)}
                  </p>
                </div>
              ) : (
                <p className="text-xs text-gray-400 mt-3">
                  Commission rate not configured for your role.
                </p>
              )}
            </div>
          ) : (
            <p className="text-sm text-gray-400">No sales recorded this month yet.</p>
          )}
        </section>

        {/* Leave balance card */}
        <section className="card p-4">
          <h2 className="text-sm font-semibold text-gray-600 uppercase tracking-wide mb-3 flex items-center gap-2">
            <TrendingUp className="w-4 h-4" /> Leaves ({now.getFullYear()})
          </h2>
          {loadingStatic ? (
            <CardSpinner />
          ) : (
            <>
              <div className="grid grid-cols-2 gap-3">
                <div className="bg-blue-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Taken (approved)</p>
                  <p className="text-3xl font-bold text-blue-700">
                    {leavesFailed ? '—' : leaves?.summary.approved_days ?? 0}
                  </p>
                  <p className="text-[11px] text-gray-400 mt-0.5">days</p>
                </div>
                <div className="bg-amber-50 rounded-lg p-3 text-center">
                  <p className="text-xs text-gray-500 mb-1">Pending</p>
                  <p className="text-3xl font-bold text-amber-700">
                    {leavesFailed ? '—' : leaves?.summary.pending_days ?? 0}
                  </p>
                  <p className="text-[11px] text-gray-400 mt-0.5">days</p>
                </div>
              </div>
              {leaves && Object.keys(leaves.summary.by_type).length > 0 && (
                <div className="mt-3 space-y-1.5">
                  {Object.entries(leaves.summary.by_type).map(([type, days]) => (
                    <div key={type} className="flex justify-between text-sm">
                      <span className="text-gray-500 capitalize">{type.toLowerCase()}</span>
                      <span className="font-medium text-gray-900">{days} days</span>
                    </div>
                  ))}
                </div>
              )}
              {/* Apply for leave */}
              {!showApply ? (
                <button
                  type="button"
                  onClick={() => setShowApply(true)}
                  className="btn-primary w-full mt-3 inline-flex items-center justify-center gap-2 h-11"
                >
                  <Plus className="w-4 h-4" /> Apply for leave
                </button>
              ) : (
                <div className="mt-3 border border-gray-200 rounded-lg p-3 space-y-3">
                  <div className="flex items-center justify-between">
                    <p className="text-sm font-semibold text-gray-900">New leave request</p>
                    <button
                      type="button"
                      onClick={() => setShowApply(false)}
                      className="inline-flex items-center justify-center w-11 h-11 -m-2 text-gray-400"
                      aria-label="Close leave form"
                    >
                      <X className="w-5 h-5" />
                    </button>
                  </div>
                  <div>
                    <label htmlFor="essLeaveType" className="block text-xs text-gray-500 mb-1">Leave type</label>
                    <select
                      id="essLeaveType"
                      value={leaveType}
                      onChange={(e) => setLeaveType(e.target.value)}
                      className="input-field w-full h-11"
                    >
                      {LEAVE_TYPE_OPTIONS.map((o) => (
                        <option key={o.value} value={o.value}>{o.label}</option>
                      ))}
                    </select>
                  </div>
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label htmlFor="essFromDate" className="block text-xs text-gray-500 mb-1">From</label>
                      <input
                        id="essFromDate"
                        type="date"
                        value={fromDate}
                        onChange={(e) => {
                          setFromDate(e.target.value);
                          // Keep the range valid as the user moves the start.
                          if (toDate && e.target.value && toDate < e.target.value) {
                            setToDate(e.target.value);
                          }
                        }}
                        className="input-field w-full h-11"
                      />
                    </div>
                    <div>
                      <label htmlFor="essToDate" className="block text-xs text-gray-500 mb-1">To</label>
                      <input
                        id="essToDate"
                        type="date"
                        value={toDate}
                        min={fromDate || undefined}
                        onChange={(e) => setToDate(e.target.value)}
                        className="input-field w-full h-11"
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="essReason" className="block text-xs text-gray-500 mb-1">Reason</label>
                    <textarea
                      id="essReason"
                      value={reason}
                      onChange={(e) => setReason(e.target.value)}
                      rows={2}
                      placeholder="Why do you need this leave?"
                      className="input-field w-full"
                    />
                  </div>
                  <button
                    type="button"
                    onClick={submitLeave}
                    disabled={submitting}
                    className="btn-primary w-full h-11 inline-flex items-center justify-center gap-2 disabled:opacity-50"
                  >
                    {submitting && <Loader2 className="w-4 h-4 animate-spin" />}
                    Submit request
                  </button>
                </div>
              )}

              {/* This year's requests, newest start date first (server-sorted).
                  PENDING rows can be cancelled. */}
              {leaves && leaves.leaves.length > 0 && (
                <div className="mt-3 border-t border-gray-100 pt-3 space-y-2">
                  {leaves.leaves.map((l) => (
                    <div key={l.leave_id || `${l.from_date}-${l.leave_type}`} className="flex items-center justify-between gap-2 text-sm">
                      <div className="min-w-0">
                        <p className="font-medium text-gray-900 truncate capitalize">
                          {l.leave_type.toLowerCase()}
                        </p>
                        <p className="text-xs text-gray-400">
                          {l.from_date}{l.to_date && l.to_date !== l.from_date ? ` to ${l.to_date}` : ''} &middot; {l.days}d
                        </p>
                      </div>
                      <div className="shrink-0 flex items-center gap-2">
                        <span className={`px-2 py-0.5 rounded-full text-[11px] font-medium ${leaveStatusClasses(l.status)}`}>
                          {l.status}
                        </span>
                        {canCancelLeave(l.status) && (
                          <button
                            type="button"
                            onClick={() => cancelLeave(l.leave_id)}
                            disabled={cancellingId === l.leave_id}
                            className="btn-secondary h-11 px-3 text-xs inline-flex items-center disabled:opacity-50"
                          >
                            {cancellingId === l.leave_id ? (
                              <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            ) : (
                              'Cancel'
                            )}
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
              {leavesFailed ? (
                <div className="mt-3">
                  <SettingsLoadError
                    message="Your leave history could not be loaded. Taken and pending days are unknown until it loads."
                    onRetry={loadStatic}
                  />
                </div>
              ) : (!leaves || leaves.leaves.length === 0) && (
                <p className="text-sm text-gray-400 mt-3">No leaves recorded this year.</p>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Helpers + small components
// ---------------------------------------------------------------------------

function CardSpinner() {
  return (
    <div className="flex justify-center py-6">
      <Loader2 className="w-6 h-6 animate-spin text-bv-red-600" />
    </div>
  );
}

const TONES: Record<string, { bg: string; text: string }> = {
  green: { bg: 'bg-green-50', text: 'text-green-700' },
  red: { bg: 'bg-red-50', text: 'text-red-700' },
  amber: { bg: 'bg-amber-50', text: 'text-amber-700' },
  // yellow consolidated onto amber to keep the status palette muted + consistent.
  yellow: { bg: 'bg-amber-50', text: 'text-amber-700' },
  blue: { bg: 'bg-blue-50', text: 'text-blue-700' },
  gray: { bg: 'bg-gray-50', text: 'text-gray-700' },
};

function Stat({ label, value, tone }: { label: string; value: number | string; tone: keyof typeof TONES }) {
  const t = TONES[tone] || TONES.gray;
  return (
    <div className={`${t.bg} rounded-lg p-3 text-center`}>
      <p className={`text-2xl font-bold ${t.text}`}>{value}</p>
      <p className="text-[11px] text-gray-500 mt-0.5 flex items-center justify-center gap-1">
        {label === 'Late' && <Clock className="w-3 h-3" />}
        {label}
      </p>
    </div>
  );
}

function codeClasses(code: string): string {
  switch (code) {
    case 'P': return 'bg-green-50 text-green-700';
    case 'A': return 'bg-red-50 text-red-700';
    case 'HD': return 'bg-amber-50 text-amber-700';
    case 'L': return 'bg-blue-50 text-blue-700';
    case 'LWP': return 'bg-amber-50 text-amber-700';
    case 'WO': return 'bg-gray-100 text-gray-500';
    default: return 'bg-gray-50 text-gray-300';
  }
}

function codeLabel(code: string): string {
  switch (code) {
    case 'P': return 'Present';
    case 'A': return 'Absent';
    case 'HD': return 'Half Day';
    case 'L': return 'Leave';
    case 'LWP': return 'Leave w/o Pay';
    case 'WO': return 'Week Off / Holiday';
    default: return 'No record';
  }
}

function Legend() {
  const items: { code: string; label: string }[] = [
    { code: 'P', label: 'Present' },
    { code: 'A', label: 'Absent' },
    { code: 'HD', label: 'Half' },
    { code: 'L', label: 'Leave' },
    { code: 'WO', label: 'Off' },
  ];
  return (
    <div className="flex flex-wrap gap-x-3 gap-y-1 mt-2.5">
      {items.map((it) => (
        <span key={it.code} className="inline-flex items-center gap-1 text-[11px] text-gray-500">
          <span className={`inline-block w-3.5 h-3.5 rounded ${codeClasses(it.code)}`} />
          {it.label}
        </span>
      ))}
    </div>
  );
}

function leaveStatusClasses(status: string): string {
  switch ((status || '').toUpperCase()) {
    case 'APPROVED': return 'bg-green-100 text-green-700';
    case 'PENDING': return 'bg-amber-100 text-amber-700';
    case 'REJECTED': return 'bg-red-100 text-red-700';
    default: return 'bg-gray-100 text-gray-600';
  }
}

export default EmployeeSelfService;
