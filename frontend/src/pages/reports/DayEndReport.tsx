// ============================================================================
// IMS 2.0 — Day-End Shift Closing Report
// ============================================================================
import { useState, useEffect, useMemo } from 'react';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { useStorePrintInfo } from '../../hooks/useStorePrintInfo';
import { useIsOnlineStore } from '../../hooks/useIsOnlineStore';
import { orderApi, reportsApi } from '../../services/api';
import type { DayEndClose } from '../../services/api/reports';
import { formatDateTimeIST, istDayString } from '../../utils/datetime';
import {
  IndianRupee, CreditCard, Phone, FileText,
  TrendingUp, Package, Printer,
  AlertTriangle, CheckCircle, ChevronDown, ChevronUp, Globe, EyeOff,
} from 'lucide-react';
import clsx from 'clsx';
import DenominationGrid from '../../components/cash/DenominationGrid';
import TillDrawerList from '../../components/cash/TillDrawerList';
import {
  blankDenoms,
  denomTotal,
  setPieces as setRowPieces,
  hasCount,
  toCountInput,
  type DenomRow,
} from '../../utils/denominations';

interface DaySummary {
  totalSales: number;
  totalOrders: number;
  totalItems: number;
  cashCollected: number;
  upiCollected: number;
  cardCollected: number;
  bankTransfer: number;
  totalCollected: number;
  outstandingBalance: number;
  discountsGiven: number;
  taxCollected: number;
  avgBillValue: number;
  topProducts: Array<{ name: string; qty: number; revenue: number }>;
  staffSales: Array<{ name: string; orders: number; revenue: number }>;
  cancelledOrders: number;
  refundsProcessed: number;
}

export default function DayEndReport() {
  const { user } = useAuth();
  const toast = useToast();
  const [reportDate, setReportDate] = useState(() => istDayString(new Date())!);
  const [orders, setOrders] = useState<any[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [showDetails, setShowDetails] = useState(false);
  const [closingCash, setClosingCash] = useState('');
  // The notes and coins behind that figure. Untouched = nobody counted,
  // which is recorded as exactly that -- never as a drawer holding nothing.
  const [closeDenoms, setCloseDenoms] = useState<DenomRow[]>(blankDenoms());
  const [showCount, setShowCount] = useState(false);
  const [closingNotes, setClosingNotes] = useState('');
  const [isClosed, setIsClosed] = useState(false);
  const [closeInfo, setCloseInfo] = useState<DayEndClose | null>(null);
  const [isClosing, setIsClosing] = useState(false);

  const storeId = user?.activeStoreId || user?.storeIds?.[0] || '';
  // STORE-SPECIFIC: the printed Z-report header carries the issuing store's
  // name, not a hardcoded brand. Resolved from the report's store.
  const printStore = useStorePrintInfo(storeId);
  // W1.4 / OS-030: an ONLINE store has no cash drawer — hide the cash count +
  // Close Day controls (backend rejects the day-end close with 400 too).
  const onlineStore = useIsOnlineStore(storeId);

  useEffect(() => {
    loadDayOrders();
    loadCloseStatus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reportDate, storeId]);

  const loadDayOrders = async () => {
    setIsLoading(true);
    try {
      // OS-002: the backend list endpoint only understands from_date/to_date.
      // The old `date` param was silently dropped by FastAPI, so this report
      // aggregated the newest 500 orders across ALL days — wrong totals and a
      // wrong cash-close variance. Pin the window to the selected day (the
      // backend frames it as the IST business day); limit=500 so a busy day
      // isn't truncated by the default page size of 50.
      const response = await orderApi.getOrders({
        storeId,
        from_date: reportDate,
        to_date: reportDate,
        limit: 500,
      });
      const list: any[] = Array.isArray(response?.orders)
        ? response.orders
        : Array.isArray(response) ? response : [];
      // Belt-and-braces: keep only orders whose IST calendar day matches the
      // report date, so a window-boundary order can never leak into the close.
      setOrders(list.filter((o: any) => {
        const day = istDayString(o.createdAt || o.created_at);
        return day === null || day === reportDate;
      }));
    } catch {
      setOrders([]);
    } finally {
      setIsLoading(false);
    }
  };

  // Load any persisted close for this (store, date) so a refresh keeps the day
  // shown as closed instead of re-opening the close action.
  const loadCloseStatus = async () => {
    try {
      const res = await reportsApi.getDayEndClose(storeId || undefined, reportDate);
      setIsClosed(!!res.closed);
      setCloseInfo(res.close ?? null);
    } catch {
      // Fail-soft: don't block the report if the status check errors.
      setIsClosed(false);
      setCloseInfo(null);
    }
  };

  const summary: DaySummary = useMemo(() => {
    const s: DaySummary = {
      totalSales: 0, totalOrders: 0, totalItems: 0,
      cashCollected: 0, upiCollected: 0, cardCollected: 0, bankTransfer: 0,
      totalCollected: 0, outstandingBalance: 0, discountsGiven: 0,
      taxCollected: 0, avgBillValue: 0, topProducts: [], staffSales: [],
      cancelledOrders: 0, refundsProcessed: 0,
    };

    const productMap = new Map<string, { name: string; qty: number; revenue: number }>();
    const staffMap = new Map<string, { name: string; orders: number; revenue: number }>();

    for (const order of orders) {
      if (order.orderStatus === 'CANCELLED') { s.cancelledOrders++; continue; }
      
      s.totalOrders++;
      s.totalSales += Math.round(order.grandTotal || 0);
      s.totalItems += (order.items || []).reduce((sum: number, i: any) => sum + (i.quantity || 1), 0);
      s.discountsGiven += Math.round(order.totalDiscount || 0);
      s.taxCollected += Math.round(order.taxAmount || 0);
      s.outstandingBalance += Math.round(order.balanceDue || 0);

      // Payment breakdown
      for (const p of (order.payments || [])) {
        const amt = Math.round(p.amount || 0);
        const method = (p.method || p.mode || '').toUpperCase();
        if (method === 'CASH') s.cashCollected += amt;
        else if (method === 'UPI') s.upiCollected += amt;
        else if (method === 'CARD') s.cardCollected += amt;
        else if (method === 'BANK_TRANSFER') s.bankTransfer += amt;
        s.totalCollected += amt;
      }

      // Product breakdown
      for (const item of (order.items || [])) {
        const name = item.productName || item.product_name || item.name || 'Unknown';
        const existing = productMap.get(name) || { name, qty: 0, revenue: 0 };
        existing.qty += item.quantity || 1;
        existing.revenue += Math.round(item.finalPrice || item.item_total || 0);
        productMap.set(name, existing);
      }

      // Staff breakdown
      const staffName = order.salespersonName || order.createdBy || 'Unknown';
      const staffEntry = staffMap.get(staffName) || { name: staffName, orders: 0, revenue: 0 };
      staffEntry.orders++;
      staffEntry.revenue += Math.round(order.grandTotal || 0);
      staffMap.set(staffName, staffEntry);
    }

    s.avgBillValue = s.totalOrders > 0 ? Math.round(s.totalSales / s.totalOrders) : 0;
    s.topProducts = [...productMap.values()].sort((a, b) => b.revenue - a.revenue).slice(0, 10);
    s.staffSales = [...staffMap.values()].sort((a, b) => b.revenue - a.revenue);

    return s;
  }, [orders]);

  // The figure SENT as closing_cash, or null if nobody counted: the typed one
  // when there is one (kept by the server as evidence if the notes overrule
  // it), otherwise the notes -- that is what is in the drawer.
  const gridTotal = denomTotal(closeDenoms);
  const countedCash: number | null =
    closingCash !== '' && !Number.isNaN(parseFloat(closingCash))
      ? parseFloat(closingCash)
      : hasCount(closeDenoms)
        ? gridTotal
        : null;
  // WHAT WILL BE RECORDED. Both figures are sent (the typed one is kept as
  // evidence), but when the grid holds notes the till takes the notes and so
  // does this report (audit L3-12: one drawer, one count). Preview THAT, and
  // warn when the typed figure disagrees, so "Matches" never turns into a
  // shortage after Close.
  const recordedCash: number | null = hasCount(closeDenoms) ? gridTotal : countedCash;
  const typedDisagrees =
    countedCash !== null && recordedCash !== null && countedCash !== recordedCash;
  // NO COUNT -> NO VARIANCE. A variance against a drawer nobody counted is
  // a number invented out of a blank field, and it used to read as the
  // whole day's cash having walked out.
  const cashVariance =
    recordedCash === null ? null : Math.round(recordedCash - summary.cashCollected);
  // AFTER CLOSE THE CARD SHOWS THE RECORD, never what is still in the inputs
  // (D53, audit L3-12). The typed box may hold a figure the server set aside
  // (the till's count stood) or a single drawer of a several-drawer day; a
  // verdict worked out from it contradicted the close record below.
  const severalDrawers =
    !!closeInfo &&
    ((closeInfo.till_drawers_on_day ?? 1) > 1 || !!closeInfo.variance_withheld_several_drawers);
  // The close could not read the day's drawers: no variance is claimed.
  const comparisonUnavailable = !!closeInfo?.variance_comparison_unavailable;
  // The count never reached the till: that drawer is still open there and
  // has not been checked, so no per-drawer figures exist to show.
  const countNotOnTill =
    !!closeInfo && closeInfo.till_link_ok === false && closeInfo.closing_cash != null;
  const shownSystemCash =
    isClosed && closeInfo?.system_cash != null ? closeInfo.system_cash : summary.cashCollected;
  const shownCash = isClosed ? (closeInfo?.closing_cash ?? null) : recordedCash;
  const shownVariance = isClosed
    ? closeInfo?.closing_cash != null && closeInfo.variance != null && !severalDrawers
      ? Math.round(closeInfo.variance)
      : null
    : cashVariance;
  const setClosePieces = (i: number, pieces: number) => {
    setShowCount(true);
    setCloseDenoms((rows) => setRowPieces(rows, i, pieces));
  };

  const handleCloseDay = async () => {
    if (isClosing) return;
    setIsClosing(true);
    try {
      const res = await reportsApi.createDayEndClose({
        date: reportDate,
        store_id: storeId || undefined,
        // closing_cash = physically counted. OMITTED when nobody counted --
        // it used to be sent as 0, which persisted an emptied drawer and a
        // variance of minus the day's takings for a cashier who simply did
        // not type anything. Absence is now recorded as absence.
        closing_cash: countedCash ?? undefined,
        system_cash: summary.cashCollected,
        // The notes and coins. Undefined when the grid was never touched.
        closing_count: toCountInput(closeDenoms, showCount),
        notes: closingNotes || undefined,
      });
      setIsClosed(true);
      setCloseInfo(res.close ?? null);
      if (res.close?.till_link_ok === false && res.close?.closing_cash != null) {
        toast.warning(
          `Day ${reportDate} closed, but the count did not reach the till, so the drawer is still open there and has not been checked. Count it on the Blind EOD Tally (Z-Read) screen.`,
        );
      } else {
        toast.success(`Day ${reportDate} closed`);
      }
    } catch (e: any) {
      // 409 = already closed: reflect that truthfully (and surface the
      // existing close) rather than faking a fresh success.
      const status = e?.response?.status;
      const existing = e?.response?.data?.detail?.close as DayEndClose | undefined;
      if (status === 409) {
        setIsClosed(true);
        if (existing) setCloseInfo(existing);
        toast.info('This day was already closed.');
      } else {
        const msg =
          (typeof e?.response?.data?.detail === 'string' && e.response.data.detail) ||
          'Failed to close day. Please try again.';
        toast.error(msg);
      }
    } finally {
      setIsClosing(false);
    }
  };

  const handlePrint = () => {
    window.print();
  };

  const fc = (amount: number) => `₹${Math.round(amount).toLocaleString('en-IN')}`;

  // BLIND WHILE COUNTING (owner ruling 2026-08-25: blind is THE day-end).
  // Until the day is CLOSED, the system-cash figure is not shown anywhere the
  // count is entered — showing the target anchors the count. It reveals on
  // the close record. ponytail: a manager can still derive cash from the
  // other tiles by arithmetic; sealing that fully means gutting the report —
  // the anchor beside the count box is what the ruling removes.
  const cashBlind = !onlineStore && !isClosed;

  return (
    <div className="max-w-4xl mx-auto p-4 tablet:p-6 space-y-6 print:p-0">
      {/* Header */}
      <div className="flex items-center justify-between print:hidden">
        <div>
          <h1 className="text-xl font-bold text-gray-900">Day-End Closing Report</h1>
          <p className="text-sm text-gray-500 mt-1">Daily sales summary and cash reconciliation</p>
        </div>
        <div className="flex items-center gap-3">
          <input type="date" value={reportDate} onChange={e => setReportDate(e.target.value)} max={istDayString(new Date())!}
            className="px-3 py-2 border border-gray-300 rounded-lg text-sm" />
          <button onClick={handlePrint} className="flex items-center gap-1.5 px-4 py-2 text-sm border border-gray-300 rounded-lg hover:bg-gray-50">
            <Printer className="w-4 h-4" /> Print
          </button>
        </div>
      </div>

      {/* Print header */}
      <div className="hidden print:block text-center mb-6">
        <h2 className="text-lg font-bold">{printStore?.storeName ? `${printStore.storeName} — ` : ''}Day-End Report</h2>
        <p className="text-sm text-gray-600">{new Date(reportDate).toLocaleDateString('en-IN', { weekday: 'long', day: '2-digit', month: 'long', year: 'numeric' })}</p>
      </div>

      {isLoading ? (
        <div className="text-center py-12"><div className="w-8 h-8 border-2 border-gray-200 border-t-bv-red-500 rounded-full animate-spin mx-auto" /></div>
      ) : (
        <>
          {/* KPI Cards */}
          <div className="grid grid-cols-2 tablet:grid-cols-4 gap-3">
            {[
              { label: 'Total Sales', value: fc(summary.totalSales), icon: TrendingUp, color: 'text-green-600 bg-green-50' },
              { label: 'Orders', value: String(summary.totalOrders), icon: Package, color: 'text-blue-600 bg-blue-50' },
              { label: 'Items Sold', value: String(summary.totalItems), icon: Package, color: 'text-purple-600 bg-purple-50' },
              { label: 'Avg Bill Value', value: fc(summary.avgBillValue), icon: IndianRupee, color: 'text-bv-red-600 bg-bv-red-50' },
            ].map(card => (
              <div key={card.label} className="bg-white border border-gray-200 rounded-xl p-4">
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs text-gray-500">{card.label}</span>
                  <div className={clsx('w-8 h-8 rounded-lg flex items-center justify-center', card.color)}>
                    <card.icon className="w-4 h-4" />
                  </div>
                </div>
                <p className="text-xl font-bold text-gray-900">{card.value}</p>
              </div>
            ))}
          </div>

          {/* Payment Breakdown */}
          <div className="bg-white border border-gray-200 rounded-xl p-5">
            <h3 className="font-semibold text-gray-900 mb-4">Payment Collection</h3>
            <div className="grid grid-cols-2 tablet:grid-cols-5 gap-4">
              {[
                // The CASH figure is the system-cash target — hidden until the
                // day is closed so the drawer count stays blind.
                { label: 'Cash', amount: summary.cashCollected, icon: IndianRupee, color: 'text-green-600', blind: cashBlind },
                { label: 'UPI', amount: summary.upiCollected, icon: Phone, color: 'text-purple-600', blind: false },
                { label: 'Card', amount: summary.cardCollected, icon: CreditCard, color: 'text-blue-600', blind: false },
                { label: 'Bank Transfer', amount: summary.bankTransfer, icon: FileText, color: 'text-gray-600', blind: false },
                { label: 'Total Collected', amount: summary.totalCollected, icon: TrendingUp, color: 'text-bv-red-600', blind: false },
              ].map(pm => (
                <div key={pm.label} className="text-center">
                  <pm.icon className={clsx('w-5 h-5 mx-auto mb-1', pm.color)} />
                  <p className="text-xs text-gray-500">{pm.label}</p>
                  {pm.blind ? (
                    <p className="text-lg font-bold text-gray-400" title="Hidden until the day is closed — count the drawer blind.">
                      <EyeOff className="w-4 h-4 inline mr-1" />Hidden
                    </p>
                  ) : (
                    <p className="text-lg font-bold text-gray-900">{fc(pm.amount)}</p>
                  )}
                </div>
              ))}
            </div>

            {summary.outstandingBalance > 0 && (
              <div className="mt-4 pt-4 border-t border-gray-200 flex items-center justify-between">
                <span className="text-sm text-red-600 font-medium flex items-center gap-1"><AlertTriangle className="w-4 h-4" /> Outstanding Balance</span>
                <span className="text-lg font-bold text-red-600">{fc(summary.outstandingBalance)}</span>
              </div>
            )}

            <div className="mt-3 pt-3 border-t border-gray-100 flex items-center justify-between text-sm text-gray-500">
              <span>Discounts Given: {fc(summary.discountsGiven)}</span>
              <span>Tax Collected: {fc(summary.taxCollected)}</span>
            </div>
          </div>

          {/* Cash Reconciliation — hidden for ONLINE stores (no drawer). */}
          {onlineStore && (
            <div className="bg-blue-50 border border-blue-200 rounded-xl p-5 flex items-start gap-3">
              <Globe className="w-5 h-5 text-blue-600 flex-shrink-0 mt-0.5" />
              <div className="text-sm text-blue-900">
                <p className="font-semibold mb-1">Online store — no cash drawer to close.</p>
                <p className="text-blue-800">
                  Website-order payments settle via the payment gateway, so the
                  physical cash count and day closing do not apply here.
                </p>
              </div>
            </div>
          )}
          {!onlineStore && (
          <div className="bg-white border border-gray-200 rounded-xl p-5">
            <h3 className="font-semibold text-gray-900 mb-4">Cash Reconciliation</h3>
            <div className="grid grid-cols-1 tablet:grid-cols-3 gap-4 items-end">
              {/* BLIND WHILE COUNTING: the system figure and the live variance
                  used to sit right beside the count box — the anchor the
                  2026-08-25 ruling removes. Both stay hidden until the day is
                  closed; the close response reveals counted vs system. */}
              <div>
                <p className="text-xs text-gray-500 mb-1">System Cash (from POS)</p>
                {cashBlind ? (
                  <p className="text-lg font-bold text-gray-400" title="Hidden until the day is closed — count the drawer blind.">
                    <EyeOff className="w-4 h-4 inline mr-1" />Hidden
                  </p>
                ) : (
                  <p className="text-2xl font-bold text-gray-900">{fc(shownSystemCash)}</p>
                )}
              </div>
              <div>
                <label className="text-xs text-gray-500 mb-1 block">Physical Cash Count</label>
                {isClosed ? (
                  <p className="text-2xl font-bold text-gray-900" data-testid="day-end-card-counted">
                    {severalDrawers ? 'Per drawer, below' : shownCash === null ? 'Not counted' : fc(shownCash)}
                  </p>
                ) : (
                  <>
                    <input type="number" value={closingCash} onChange={e => setClosingCash(e.target.value)}
                      placeholder={hasCount(closeDenoms) ? fc(gridTotal) : 'Enter actual cash in drawer'}
                      className="w-full px-3 py-2.5 border border-gray-300 rounded-lg text-sm print:hidden" />
                    {recordedCash !== null && <p className="text-sm font-medium mt-1 print:block hidden">{fc(recordedCash)}</p>}
                  </>
                )}
                {!isClosed && typedDisagrees && (
                  <p className="text-xs text-amber-700 mt-1" data-testid="day-end-typed-vs-notes">
                    The notes and coins add up to {fc(gridTotal)}, not {fc(countedCash ?? 0)}. The notes
                    count is what will be recorded.
                  </p>
                )}
              </div>
              <div>
                {cashBlind ? (
                  <div className="p-3 rounded-lg bg-gray-50 border border-gray-200">
                    <p className="text-xs text-gray-500">Variance</p>
                    <p className="text-sm font-semibold text-gray-600 flex items-center gap-1">
                      <EyeOff className="w-4 h-4" /> Revealed when the day closes
                    </p>
                    <p className="text-xs text-gray-500 mt-0.5">
                      Count what is actually in the drawer &mdash; the system figure stays hidden until you close.
                    </p>
                  </div>
                ) : isClosed && (severalDrawers || comparisonUnavailable || !closeInfo) ? (
                  <div className="p-3 rounded-lg bg-gray-50 border border-gray-200" data-testid="day-end-card-variance">
                    <p className="text-xs text-gray-500">Variance</p>
                    <p className="text-sm font-semibold text-gray-600">
                      {countNotOnTill
                        ? 'Count the drawer on the Blind EOD Tally (Z-Read)'
                        : severalDrawers
                        ? 'Shown for each drawer below'
                        : comparisonUnavailable
                          ? 'Comparison not available'
                          : 'See the close record'}
                    </p>
                    {severalDrawers && (
                      <p className="text-xs text-gray-500 mt-0.5">
                        This day had several cash drawers. No whole-day variance is worked out.
                      </p>
                    )}
                    {comparisonUnavailable && !severalDrawers && (
                      <p className="text-xs text-gray-500 mt-0.5">
                        The day&apos;s cash drawers could not be read at close, so no variance is worked out. The drawer&apos;s own Blind EOD Tally (Z-Read) compares it.
                      </p>
                    )}
                  </div>
                ) : shownVariance === null ? (
                  <div className="p-3 rounded-lg bg-gray-50 border border-gray-200" data-testid="day-end-card-variance">
                    <p className="text-xs text-gray-500">Variance</p>
                    <p className="text-sm font-semibold text-gray-600">Not counted</p>
                    <p className="text-xs text-gray-500 mt-0.5">
                      Closing without a count records the day as never counted &mdash; not as an empty drawer.
                    </p>
                  </div>
                ) : (
                  <div className={clsx('p-3 rounded-lg', shownVariance === 0 ? 'bg-green-50' : 'bg-red-50')} data-testid="day-end-card-variance">
                    <p className="text-xs text-gray-500">Variance</p>
                    <p className={clsx('text-xl font-bold', shownVariance === 0 ? 'text-green-600' : 'text-red-600')}>
                      {shownVariance === 0 ? '✓ Matches' : `${shownVariance > 0 ? '+' : ''}${fc(shownVariance)}`}
                    </p>
                    {shownVariance !== 0 && <p className="text-xs text-red-500 mt-0.5">{shownVariance > 0 ? 'Excess cash' : 'Cash short'}</p>}
                  </div>
                )}
              </div>
            </div>

            {/* WHICH notes and coins. A drawer that balances to the rupee can
                still hide two mistakes that cancelled out; counting note by
                note is the only way anyone ever sees them. */}
            {!isClosed && (
            <div className="mt-4 pt-4 border-t border-gray-100">
              <button
                type="button"
                onClick={() => setShowCount((v) => !v)}
                className="flex items-center gap-1.5 text-sm font-medium text-gray-700 print:hidden"
              >
                {showCount ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
                Count the notes and coins
                {hasCount(closeDenoms) && (
                  <span className="text-xs text-gray-500 font-normal">({fc(gridTotal)})</span>
                )}
              </button>
              {showCount && (
                <div className="mt-3 max-w-md">
                  <DenominationGrid rows={closeDenoms} onChange={setClosePieces} showHeader />
                  <div className="flex items-center justify-between mt-3 pt-3 border-t border-gray-100">
                    <span className="text-sm text-gray-500">Counted by denomination</span>
                    <span className="text-lg font-semibold text-gray-900 tabular-nums">{fc(gridTotal)}</span>
                  </div>
                  <p className="text-xs text-gray-500 mt-2">
                    Optional. Skipping it records the day as not counted note-by-note &mdash; it never records a zero.
                  </p>
                </div>
              )}
            </div>
            )}
          </div>
          )}

          {/* Staff Performance */}
          {summary.staffSales.length > 0 && (
            <div className="bg-white border border-gray-200 rounded-xl p-5">
              <h3 className="font-semibold text-gray-900 mb-4">Staff Performance</h3>
              <div className="space-y-2">
                {summary.staffSales.map((staff, i) => (
                  <div key={staff.name} className="flex items-center justify-between py-2 px-3 rounded-lg bg-gray-50">
                    <div className="flex items-center gap-3">
                      <span className="w-6 h-6 rounded-full bg-bv-red-100 text-bv-red-700 text-xs font-bold flex items-center justify-center">{i + 1}</span>
                      <span className="font-medium text-sm">{staff.name}</span>
                    </div>
                    <div className="text-right">
                      <span className="font-bold text-sm">{fc(staff.revenue)}</span>
                      <span className="text-xs text-gray-500 ml-2">({staff.orders} orders)</span>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Top Products */}
          {summary.topProducts.length > 0 && (
            <div className="bg-white border border-gray-200 rounded-xl p-5">
              <button onClick={() => setShowDetails(!showDetails)} className="flex items-center justify-between w-full">
                <h3 className="font-semibold text-gray-900">Top Products Sold</h3>
                {showDetails ? <ChevronUp className="w-5 h-5 text-gray-500" /> : <ChevronDown className="w-5 h-5 text-gray-500" />}
              </button>
              {showDetails && (
                <div className="mt-3 space-y-1.5">
                  {summary.topProducts.map(p => (
                    <div key={p.name} className="flex items-center justify-between text-sm py-1.5 px-2 rounded hover:bg-gray-50">
                      <span className="text-gray-700 truncate flex-1 mr-4">{p.name}</span>
                      <div className="flex items-center gap-4 text-right">
                        <span className="text-gray-500 text-xs">{p.qty} pcs</span>
                        <span className="font-medium w-24 text-right">{fc(p.revenue)}</span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Closing Action — hidden for ONLINE stores (day close = drawer close). */}
          {onlineStore ? null : !isClosed ? (
            <div className="bg-white border border-gray-200 rounded-xl p-5 print:hidden">
              <h3 className="font-semibold text-gray-900 mb-3">Close Day</h3>
              <textarea value={closingNotes} onChange={e => setClosingNotes(e.target.value)}
                placeholder="Add any notes about today's shift (optional)..."
                className="w-full px-3 py-2 border border-gray-300 rounded-lg text-sm h-20 resize-none mb-3" />
              <button onClick={handleCloseDay} disabled={isClosing}
                className="w-full py-3 bg-bv-red-600 text-white rounded-lg font-semibold hover:bg-bv-red-700 flex items-center justify-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed">
                <CheckCircle className="w-5 h-5" /> {isClosing ? 'Closing...' : 'Confirm Day Closing'}
              </button>
            </div>
          ) : (
            <div className="bg-green-50 border border-green-200 rounded-xl p-5 text-center">
              <CheckCircle className="w-8 h-8 text-green-500 mx-auto mb-2" />
              <p className="font-semibold text-green-700">Day Closed</p>
              {closeInfo ? (
                <>
                  <p className="text-sm text-green-600 mt-1">
                    Closed {formatDateTimeIST(closeInfo.closed_at)}
                  </p>
                  {(closeInfo.till_drawers_on_day ?? 1) > 1 ? (
                    // D53: several drawers. No whole-day comparison: each
                    // drawer's own count and variance, never added together.
                    <div className="text-sm mt-1 text-gray-600" data-testid="day-end-several-drawers">
                      <p>
                        This day had {closeInfo.till_drawers_on_day} cash drawers. Drawers are not added
                        together and no whole-day variance is shown. System cash {fc(closeInfo.system_cash ?? 0)}.
                      </p>
                      <TillDrawerList drawers={closeInfo.till_drawers} testId="day-end-drawer-list" />
                    </div>
                  ) : (
                  <p className="text-sm mt-1 text-gray-600">
                    {closeInfo.closing_cash == null ? (
                      <>Cash was not counted. System cash {fc(closeInfo.system_cash ?? 0)}.</>
                    ) : (
                      <>
                        Counted {fc(closeInfo.closing_cash)} vs system {fc(closeInfo.system_cash ?? 0)}
                        {closeInfo.variance != null && closeInfo.variance !== 0 && (
                          <span className={clsx('font-semibold ml-1', closeInfo.variance > 0 ? 'text-amber-600' : 'text-red-600')}>
                            ({closeInfo.variance > 0 ? '+' : ''}{fc(closeInfo.variance)})
                          </span>
                        )}
                      </>
                    )}
                  </p>
                  )}
                  {countNotOnTill && (
                    <p className="text-xs text-amber-700 mt-1" data-testid="day-end-count-not-on-till">
                      This count did not reach the till, so that drawer is still open there and has not
                      been checked. Count it on the Blind EOD Tally (Z-Read) screen.
                    </p>
                  )}
                  {/* One drawer, one count: the till's blind count is the close.
                      Say so, or a figure the closer did not type appears
                      unexplained (audit L3-12). */}
                  {closeInfo.counted_from_shared_record && (
                    <p className="text-xs text-amber-700 mt-1" data-testid="day-end-count-from-till">
                      {closeInfo.till_already_counted ? (
                        <>This drawer was already counted at the till. That count stands and is the
                        one recorded for the day.</>
                      ) : (
                        <>The notes and coins you counted do not add up to the figure you typed
                        {closeInfo.entered_closing_cash != null && <> ({fc(closeInfo.entered_closing_cash)})</>}.
                        The notes count is the one recorded for the day, here and at the till.</>
                      )}
                    </p>
                  )}
                  {closeInfo.notes && <p className="text-xs text-gray-500 mt-1 italic">{closeInfo.notes}</p>}
                </>
              ) : (
                <p className="text-sm text-green-600 mt-1">This day has been reconciled and closed.</p>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
