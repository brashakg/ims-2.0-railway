// ============================================================================
// IMS 2.0 - HR module layout
// ============================================================================
// Wave 2 split: HRPage held seven tabs in useState, so only ?tab=leave was
// linkable and every tab paid for both requests. Each surviving tab is now a
// real page with its own URL (/hr/today, /hr/leave, ...).
//
// This layout keeps what was ALWAYS on screen - the editorial header, the
// check-in / check-out / refresh buttons, the four stat cards and the section
// nav - and each section page owns its own widgets.
//
// TWO tabs did NOT survive (see hrRoutes.tsx): "Monthly Summary" was a teaser
// card whose own body links to /attendance, and "My Dashboard" was an older
// second implementation of /my-work. Both now redirect to the real screen
// instead of becoming a bookmarkable dead end.
//
// The old page's load-error banner is gone because it could never fire: both
// reads had their own .catch(() => empty), so the outer try/catch was dead
// code. A failed load shows an empty table, exactly as it did before. The
// LIVE error path - a failed approve/reject - keeps its banner, on /hr/leave.
//
// Wave 6 B14: the payroll page (three tabs in useState behind /hr/payroll,
// outside this layout) is three more sections here - /hr/payroll (Salary
// Sheet), /hr/payroll/advances, /hr/payroll/payslips - offered to SALARY_ROLES
// only, the same list routes/hrRoutes.tsx gates the subtree with.

import { useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import {
  Clock,
  Calendar,
  CheckCircle,
  XCircle,
  FileText,
  Loader2,
  RefreshCw,
  Settings,
  CalendarSync,
  Trophy,
  DollarSign,
  TrendingDown,
} from 'lucide-react';
import clsx from 'clsx';
import { hrApi } from '../../services/api';
import { getErrorMessage } from '../../utils/errorHandler';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { useAttendance, useLeaveRequests } from './hrQueries';
import { SALARY_ROLES } from './payroll/payrollShared';

const SECTIONS = [
  { path: '/hr/today', label: "Today's Attendance", icon: Clock, managerOnly: false, badge: false },
  { path: '/hr/leave', label: 'Leave Requests', icon: Calendar, managerOnly: false, badge: true },
  { path: '/hr/week-off-swaps', label: 'Week-off Swaps', icon: CalendarSync, managerOnly: false, badge: false },
  { path: '/hr/shifts', label: 'Shifts', icon: Settings, managerOnly: true, badge: false },
  { path: '/hr/leaderboard', label: 'Leaderboard', icon: Trophy, managerOnly: false, badge: false },
  // Payroll: the old PayrollDashboard's three tabs, same labels and icons.
  { path: '/hr/payroll', label: 'Salary Sheet', icon: DollarSign, managerOnly: false, salaryOnly: true, badge: false },
  { path: '/hr/payroll/advances', label: 'Advances', icon: TrendingDown, managerOnly: false, salaryOnly: true, badge: false },
  { path: '/hr/payroll/payslips', label: 'Payslips', icon: FileText, managerOnly: false, salaryOnly: true, badge: false },
];

export function HRLayout() {
  const { user, hasRole } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const queryClient = useQueryClient();

  const storeId = user?.activeStoreId;
  const attendanceQ = useAttendance(storeId);
  const leavesQ = useLeaveRequests(storeId);
  const attendance = attendanceQ.data ?? [];
  const leaveRequests = leavesQ.data ?? [];
  const isLoading = attendanceQ.isPending || leavesQ.isPending;

  // Shift config is manager-tier (matches the backend require_roles gate).
  const canConfigureShifts = hasRole(['SUPERADMIN', 'ADMIN', 'AREA_MANAGER', 'STORE_MANAGER']);
  // Salary data is SUPERADMIN + ADMIN only (owner ruling 2026-08-10): the ONE
  // list the /hr/payroll route gate reads, so the nav can never offer a
  // payroll section the router would refuse.
  const canSeeSalary = hasRole(SALARY_ROLES);

  // Stats (unchanged)
  const presentCount = attendance.filter(a => ['PRESENT', 'LATE'].includes(a.status)).length;
  const absentCount = attendance.filter(a => a.status === 'ABSENT').length;
  const onLeaveCount = attendance.filter(a => a.status === 'LEAVE').length;
  const pendingLeaves = leaveRequests.filter(l => l.status === 'PENDING').length;
  // A failed roster read with nothing cached: the counts are unknown, not 0.
  const attendanceUnknown = attendanceQ.isError && !attendanceQ.data;

  // One refresh for the whole module: invalidating 'hr' refetches every ACTIVE
  // query, so the section on screen reloads and nothing it has not mounted does.
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['hr'] });

  // Warm the sibling section chunks once the browser is idle, so the FIRST
  // click on any section renders without the lazy-chunk spinner (Wave 1
  // template). Vite dedupes these against the route-level lazy() imports.
  useEffect(() => {
    const idle: (cb: () => void) => void =
      'requestIdleCallback' in window
        ? (cb) => (window as Window & { requestIdleCallback: (cb: () => void) => void }).requestIdleCallback(cb)
        : (cb) => { setTimeout(cb, 1500); };
    idle(() => {
      void import('./HRTodayPage');
      void import('./HRLeavePage');
      void import('../../components/hr/WeekOffSwap');
      void import('../../components/hr/ShiftSetup');
      void import('./HRLeaderboardPage');
      void import('./payroll/PayrollLayout');
      void import('./payroll/SalarySheetSection');
      void import('./payroll/SalaryAdvancesSection');
      void import('./payroll/PayslipsSection');
    });
  }, []);

  return (
    <div className="inv-body">
      {/* Editorial header */}
      <div className="inv-head">
        <div>
          <div className="eyebrow mb-1.5">HR &amp; Attendance</div>
          <h1>Who's on the floor.</h1>
          <div className="hint">Geo-fenced check-in, leave management, shift roster, payroll prep. Late marks auto-calculated from shift start.</div>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          <button
            onClick={async () => {
              // R01: same rule as the Attendance card -- the server is the only
              // geo-fence (no second client copy), and its reason is shown.
              const pos = await new Promise<GeolocationPosition | null>((resolve) => {
                if (!navigator.geolocation) { resolve(null); return; }
                navigator.geolocation.getCurrentPosition(resolve, () => resolve(null), { timeout: 10000, enableHighAccuracy: true });
              });
              try {
                await hrApi.checkIn(storeId || '', pos?.coords.latitude, pos?.coords.longitude);
                toast.success('Checked in successfully');
                await refresh();
              } catch (err) {
                toast.error(getErrorMessage(err, 'Check-in was not saved. Please try again.'));
              }
            }}
            className="btn-primary flex items-center gap-2 text-sm"
          >
            <Clock className="w-4 h-4" /> Check In
          </button>
          <button
            onClick={async () => {
              // R01: today's own row is found server-side; no row -> a clear 400.
              try {
                await hrApi.checkOut(storeId || '');
                toast.success('Checked out successfully');
                await refresh();
              } catch (err) {
                toast.error(getErrorMessage(err, 'Check-out was not saved. Please try again.'));
              }
            }}
            className="btn-outline flex items-center gap-2 text-sm"
          >
            <Clock className="w-4 h-4" /> Check Out
          </button>
          <button
            onClick={refresh}
            disabled={isLoading}
            className="btn-outline flex items-center gap-2"
          >
            {isLoading ? (
              <Loader2 className="w-4 h-4 animate-spin" />
            ) : (
              <RefreshCw className="w-4 h-4" />
            )}
            Refresh
          </button>
        </div>
      </div>

      {/* Stats Cards */}
      <div className="grid grid-cols-2 tablet:grid-cols-4 gap-4">
        <div className="card">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 bg-green-50 rounded-lg flex items-center justify-center">
              <CheckCircle className="w-5 h-5 text-green-600" />
            </div>
            <div>
              <p className="text-sm text-gray-500">Present Today</p>
              <p className="text-2xl font-bold text-green-700">{attendanceUnknown ? '—' : presentCount}</p>
            </div>
          </div>
        </div>
        <div className="card">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 bg-red-50 rounded-lg flex items-center justify-center">
              <XCircle className="w-5 h-5 text-red-600" />
            </div>
            <div>
              <p className="text-sm text-gray-500">Absent</p>
              <p className="text-2xl font-bold text-red-700">{attendanceUnknown ? '—' : absentCount}</p>
            </div>
          </div>
        </div>
        <div className="card">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 bg-blue-50 rounded-lg flex items-center justify-center">
              <Calendar className="w-5 h-5 text-blue-600" />
            </div>
            <div>
              <p className="text-sm text-gray-500">On Leave</p>
              <p className="text-2xl font-bold text-blue-700">{attendanceUnknown ? '—' : onLeaveCount}</p>
            </div>
          </div>
        </div>
        <div className="card">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 bg-amber-50 rounded-lg flex items-center justify-center">
              <FileText className="w-5 h-5 text-amber-600" />
            </div>
            <div>
              <p className="text-sm text-gray-500">Pending Leaves</p>
              <p className="text-2xl font-bold text-amber-700">{leavesQ.isError && !leavesQ.data ? '—' : pendingLeaves}</p>
            </div>
          </div>
        </div>
      </div>

      {/* Section nav - same underline tabs, but each now navigates to a real
          URL instead of flipping a useState, so every section is linkable. */}
      <div className="flex border-b border-gray-200 overflow-x-auto">
        {SECTIONS.filter(s => (!s.managerOnly || canConfigureShifts) && (!s.salaryOnly || canSeeSalary)).map(({ path, label, icon: TabIcon, badge }) => (
          <button
            key={path}
            onClick={() => navigate(path)}
            className={clsx(
              'flex items-center gap-2 px-4 py-3 text-sm font-medium border-b-2 transition-colors whitespace-nowrap',
              pathname === path
                ? 'border-bv-red-600 text-bv-red-600'
                : 'border-transparent text-gray-500 hover:text-gray-700'
            )}
          >
            <TabIcon className="w-4 h-4" />
            {label}
            {badge && pendingLeaves > 0 && (
              <span className="ml-1 px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 text-xs">
                {pendingLeaves}
              </span>
            )}
          </button>
        ))}
      </div>

      <Outlet />
    </div>
  );
}

export default HRLayout;
