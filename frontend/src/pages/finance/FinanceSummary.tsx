// ============================================================================
// IMS 2.0 - Revenue & P&L Tab
// ============================================================================

import { BarChart3, TrendingUp, TrendingDown, FileText } from 'lucide-react';
import type { RevenueData, ProfitLossStatement } from './financeTypes';
import { formatCurrency } from './financeUtils';

interface FinanceSummaryProps {
  revenueData: RevenueData[];
  plStatement: ProfitLossStatement | null;
}

export default function FinanceSummary({ revenueData, plStatement }: FinanceSummaryProps) {
  // The four KPI cards bind to the real P&L statement (finance.py /pnl). When no
  // P&L has loaded for the selected period we show an honest dash rather than a
  // fabricated number (SYSTEM_INTENT: never display invented money). Sub-labels
  // are derived from the same real figures (margin %, % of revenue).
  const revenue = plStatement?.revenue ?? null;
  const grossProfit = plStatement?.gross_profit ?? null;
  const netProfit = plStatement?.net_profit ?? null;
  const operatingExpenses = plStatement?.operating_expenses ?? null;
  const dash = '—';
  const money = (v: number | null) => (v === null ? dash : formatCurrency(v));
  const grossMarginPct =
    revenue && revenue > 0 && grossProfit !== null
      ? `${((grossProfit / revenue) * 100).toFixed(1)}% margin`
      : 'Gross profit';
  // A withheld net profit (non-admin) says so; an absent P&L keeps the old
  // generic sub-label. The two look identical on screen otherwise, and "no data
  // yet" and "you may not see this" are different facts.
  const netMarginPct =
    revenue && revenue > 0 && netProfit !== null
      ? `${((netProfit / revenue) * 100).toFixed(1)}% margin`
      : plStatement && netProfit === null
        ? 'Administrators only (includes salaries)'
        : 'After tax & opex';
  // A loss is red, a profit green, in the statement as in the store table
  // (audit L3-11: a -Rs 40,226.72 net profit was shown in green).
  const loss = (v: number | null) => v !== null && v < 0;
  const opexPct =
    revenue && revenue > 0 && operatingExpenses !== null
      ? `${((operatingExpenses / revenue) * 100).toFixed(1)}% of revenue`
      : 'Operating costs';

  return (
    <div className="space-y-6">
      {/* Revenue Summary Cards */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="bg-green-50 border border-green-200 rounded-lg p-6 text-gray-900">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-green-700 text-sm font-medium">Total Revenue (excl. GST)</p>
              <p className="text-2xl font-bold mt-2">{money(revenue)}</p>
              <p className="text-xs text-green-700 mt-2">Selected period</p>
            </div>
            <TrendingUp className="w-10 h-10 text-green-600 opacity-50" />
          </div>
        </div>

        <div className="bg-blue-50 border border-blue-200 rounded-lg p-6 text-gray-900">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-blue-700 text-sm font-medium">Gross Profit</p>
              <p className="text-2xl font-bold mt-2">{money(grossProfit)}</p>
              <p className="text-xs text-blue-700 mt-2">{grossMarginPct}</p>
            </div>
            <BarChart3 className="w-10 h-10 text-blue-600 opacity-50" />
          </div>
        </div>

        <div className="bg-purple-50 border border-purple-200 rounded-lg p-6 text-gray-900">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-purple-700 text-sm font-medium">Net Profit</p>
              <p className="text-2xl font-bold mt-2">{money(netProfit)}</p>
              <p className="text-xs text-purple-700 mt-2">{netMarginPct}</p>
            </div>
            <TrendingUp className="w-10 h-10 text-purple-600 opacity-50" />
          </div>
        </div>

        <div className="bg-orange-50 border border-orange-200 rounded-lg p-6 text-gray-900">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-orange-700 text-sm font-medium">Operating Expense</p>
              <p className="text-2xl font-bold mt-2">{money(operatingExpenses)}</p>
              <p className="text-xs text-orange-700 mt-2">{opexPct}</p>
            </div>
            <TrendingDown className="w-10 h-10 text-orange-600 opacity-50" />
          </div>
        </div>
      </div>

      {/* P&L Statement Detail */}
      {plStatement && (
        <div className="bg-white border border-gray-200 rounded-lg overflow-hidden">
          <div className="bg-slate-50 px-6 py-4 border-b border-gray-200">
            <h3 className="text-gray-900 font-semibold flex items-center gap-2">
              <FileText className="w-5 h-5 text-blue-600" />
              Profit & Loss Statement
            </h3>
          </div>
          <div className="p-6 space-y-4">
            <div className="grid grid-cols-2 gap-4">
              <div className="bg-slate-50 p-4 rounded border border-gray-200">
                <p className="text-slate-600 text-sm">Revenue (excl. GST)</p>
                <p className="text-gray-900 text-lg font-semibold mt-1">
                  {formatCurrency(plStatement.revenue)}
                </p>
              </div>
              <div className="bg-slate-50 p-4 rounded border border-gray-200">
                <p className="text-slate-600 text-sm">Cost of Goods Sold</p>
                <p className="text-red-600 text-lg font-semibold mt-1">
                  {money(plStatement.cost_of_goods)}
                </p>
                {!!plStatement.stock_loss && (
                  <p className="text-slate-600 text-xs mt-1">
                    incl. Stock loss / shrinkage {formatCurrency(plStatement.stock_loss)}
                  </p>
                )}
              </div>

              <div className="col-span-2 bg-gray-100 p-4 rounded border border-gray-200">
                <p className="text-slate-700 text-sm">Gross Profit</p>
                <p className={`${loss(plStatement.gross_profit) ? 'text-red-600' : 'text-green-600'} text-xl font-semibold mt-1`}>
                  {money(plStatement.gross_profit)}
                </p>
              </div>

              <div className="bg-slate-50 p-4 rounded border border-gray-200">
                <p className="text-slate-600 text-sm">Operating Expenses</p>
                <p className="text-red-600 text-lg font-semibold mt-1">
                  {formatCurrency(plStatement.operating_expenses)}
                </p>
              </div>
              <div className="bg-slate-50 p-4 rounded border border-gray-200">
                <p className="text-slate-600 text-sm">Tax Expense</p>
                <p className="text-red-600 text-lg font-semibold mt-1">
                  {formatCurrency(plStatement.tax_expense)}
                </p>
              </div>

              {/* Net profit is revenue - COGS - expenses - PAYROLL, so it is a
                  payroll-derived figure and the backend withholds it below
                  ADMIN (owner ruling 2026-08-09). Say so in plain English
                  rather than rendering a zero or a payroll-free stand-in. */}
              <div
                className={`col-span-2 p-4 rounded border ${
                  loss(plStatement.net_profit) ? 'bg-red-50 border-red-200' : 'bg-green-50 border-green-200'
                }`}
              >
                <p className={`${loss(plStatement.net_profit) ? 'text-red-700' : 'text-green-700'} text-sm font-medium`}>
                  {loss(plStatement.net_profit) ? 'Net Loss' : 'Net Profit'}
                </p>
                <p className={`${loss(plStatement.net_profit) ? 'text-red-700' : 'text-green-700'} text-2xl font-bold mt-1`}>
                  {plStatement.net_profit === null
                    ? dash
                    : formatCurrency(plStatement.net_profit)}
                </p>
                <p className={`${loss(plStatement.net_profit) ? 'text-red-600' : 'text-green-600'} text-xs mt-2`}>
                  {plStatement.net_profit === null
                    ? 'Net profit is after salaries, so it is shown to administrators only.'
                    : `Profit Margin: ${(plStatement.profit_margin ?? 0).toFixed(2)}%`}
                </p>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Monthly Revenue Breakdown */}
      <div className="bg-white border border-gray-200 rounded-lg overflow-hidden">
        <div className="bg-slate-50 px-6 py-4 border-b border-gray-200">
          <h3 className="text-gray-900 font-semibold">Monthly Revenue Breakdown</h3>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm text-slate-700">
            <thead className="bg-slate-50 border-b border-gray-200">
              <tr>
                <th className="px-6 py-3 text-left text-slate-600">Period</th>
                <th className="px-6 py-3 text-right text-slate-600">Gross Sales (incl. GST)</th>
                <th className="px-6 py-3 text-right text-slate-600">Discounts</th>
                <th className="px-6 py-3 text-right text-slate-600">GST Collected</th>
                <th className="px-6 py-3 text-right text-slate-600">Net Revenue (excl. GST)</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-700">
              {revenueData.map((row) => (
                <tr key={row.period} className="hover:bg-gray-100/50 transition-colors">
                  <td className="px-6 py-4">{row.period}</td>
                  <td className="px-6 py-4 text-right font-medium">
                    {formatCurrency(row.gross_sales)}
                  </td>
                  <td className="px-6 py-4 text-right text-red-600">
                    -{formatCurrency(row.deductions)}
                  </td>
                  <td className="px-6 py-4 text-right font-medium text-blue-600">
                    {formatCurrency(row.gst_collected)}
                  </td>
                  <td className="px-6 py-4 text-right font-medium text-green-600">
                    {formatCurrency(row.net_revenue)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
