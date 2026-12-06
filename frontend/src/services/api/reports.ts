// ============================================================================
// IMS 2.0 - Reports API
// ============================================================================

import api from './client';

/** One line of a count sheet, as stored. */
export interface CashCountRow {
  face: number;
  kind: 'note' | 'coin';
  pieces: number;
  line_total_paisa: number;
}

/** The Cash Count Block. NOT_CAPTURED means nobody counted -- which is why
 *  `matches_amount` is null there rather than false, and why every money field
 *  on a close can be null. Absence is a state; it is never a zero. */
export interface CashCountBlock {
  state: 'COUNTED' | 'SUGGESTED' | 'NOT_CAPTURED';
  rows: CashCountRow[];
  total_paisa: number;
  amount_paisa: number;
  matches_amount: boolean | null;
  captured_by: string | null;
  captured_at: string | null;
}

/** One cash drawer of a shop-day (D53). Paisa. variance_paisa is null until a
 *  manager locks that drawer, and absent for a cashier-only reader. */
export interface TillDrawerSummary {
  session_id: string;
  status: string;
  opened_at?: string | null;
  counted_paisa: number | null;
  variance_paisa?: number | null;
  variance_status?: string | null;
  comparison_withheld_reason?: string | null;
}

export interface DayEndClose {
  store_id: string;
  date: string;
  /** null when nobody counted the drawer. NOT zero. */
  closing_cash: number | null;
  system_cash: number | null;
  /** null when there was no count to compare against. */
  variance: number | null;
  closing_count?: CashCountBlock;
  cash_counted?: boolean;
  /** The shared till session this close landed on -- the SAME record Finance >
   *  Cash Register closes onto, so the two screens cannot disagree. */
  till_session_id?: string | null;
  till_link_ok?: boolean;
  till_link_error?: string | null;
  till_already_counted?: boolean;
  /** closing_cash is the shared till's count, not the figure typed on the
   *  Day-End screen (the till was already counted, or the typed total did not
   *  match the note grid this screen sent). */
  counted_from_shared_record?: boolean;
  till_count_differs?: boolean;
  /** The typed figure that was set aside; null when it was used. */
  entered_closing_cash?: number | null;
  till_counted?: boolean;
  till_opening_float_not_recorded?: boolean;
  /** Cash drawers on this shop-day. Above 1, closing_cash is the latest
   *  drawer's count only, not the day's total (D40). */
  till_drawers_on_day?: number | null;
  /** D53: each drawer of a several-drawer day, oldest first, with its OWN
   *  count and (once a manager locked it) its own variance. Never summed. */
  till_drawers?: TillDrawerSummary[] | null;
  /** D53: the day had several drawers, so no whole-day variance was stored. */
  variance_withheld_several_drawers?: boolean;
  // The close could not read the day's drawers: no variance was worked out.
  variance_comparison_unavailable?: boolean;
  notes: string | null;
  closed_by: string | null;
  closed_at: string;
}

export const reportsApi = {
  getSalesSummary: async (storeId: string, startDate: string, endDate: string) => {
    const response = await api.get('/reports/sales/summary', {
      params: { store_id: storeId, from_date: startDate, to_date: endDate },
    });
    return response.data;
  },

  getDashboardStats: async (storeId: string) => {
    const response = await api.get('/reports/dashboard', { params: { store_id: storeId } });
    return response.data;
  },

  getInventoryReport: async (storeId: string) => {
    const response = await api.get('/reports/inventory', { params: { store_id: storeId } });
    return response.data;
  },

  getTargets: async (storeId?: string) => {
    const response = await api.get('/reports/targets', {
      params: storeId ? { store_id: storeId } : {}
    });
    return response.data;
  },

  getGSTR1Report: async (month: string, storeId?: string) => {
    const response = await api.get('/reports/gstr1', {
      params: { month, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data;
  },

  getGSTR3BReport: async (month: string, storeId?: string) => {
    const response = await api.get('/reports/gstr3b', {
      params: { month, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data;
  },

  // GSTN portal offline-tool JSON (upload format). Distinct from the IMS
  // report shape returned by getGSTR1Report/getGSTR3BReport above.
  getGSTR1GstnJson: async (month: string, storeId?: string) => {
    const response = await api.get('/reports/gstr1/gstn-json', {
      params: { month, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data as Record<string, unknown>;
  },

  getGSTR3BGstnJson: async (month: string, storeId?: string) => {
    const response = await api.get('/reports/gstr3b/gstn-json', {
      params: { month, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data as Record<string, unknown>;
  },

  // Phase 6.3 — cash-tied-up-in-shelves report
  getNonMovingStock: async (
    storeId?: string,
    days: number = 90,
    limit: number = 200,
  ) => {
    const response = await api.get('/reports/inventory/non-moving-stock', {
      params: { days, limit, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data as {
      data: Array<{
        product_id: string | null;
        sku: string | null;
        brand: string | null;
        model: string | null;
        category: string | null;
        mrp: number;
        last_sold_at: string | null;
        days_since_sold: number | null;
        never_sold: boolean;
        total_sold_all_time: number;
      }>;
      count: number;
      as_of: string;
      days_threshold: number;
      store_id: string | null;
    };
  },

  // Go-live readiness — flag products whose stored HSN / GST rate disagrees
  // with the canonical table for their category (read-only worklist).
  getTaxCodeAudit: async (storeId?: string) => {
    const response = await api.get('/reports/inventory/tax-code-audit', {
      params: { ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data as {
      data: Array<{
        product_id: string;
        sku: string;
        name: string;
        category: string | null;
        stored_hsn: string | null;
        stored_gst: number | null;
        expected_hsn: string | null;
        expected_gst: number | null;
        issues: string[];
        severity: 'CRITICAL' | 'HIGH';
      }>;
      summary: {
        total_products: number;
        flagged: number;
        ok: number;
        uncategorized: number;
        gst_mismatch: number;
        hsn_mismatch: number;
      };
    };
  },

  // Phase 6.3 — MoM / YoY growth (endpoint already existed, surfacing it)
  getSalesGrowth: async (storeId: string | undefined, year: number, month: number) => {
    const response = await api.get('/reports/sales/growth', {
      params: { year, month, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data as {
      current_month: { sales: number; orders: number };
      mom_growth: { percent: number; previous_month_sales: number };
      yoy_growth: { percent: number; previous_year_sales: number };
    };
  },

  // Phase 6.3 follow-up (May-2026) — wire the 6 reports that had backend
  // handlers but no frontend method, so the cards were always empty.

  getStaffRanking: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/staff/ranking', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      data: Array<{
        staff_id: string; staff_name: string;
        total_sales: number; order_count: number; avg_bill: number;
      }>;
    };
  },

  getStockCount: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/stock/count', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      data: Array<{ category: string; item_count: number; total_quantity: number; total_value: number | null }>;
      // uncosted_units: units with no cost, which add Rs 0 to total_value.
      summary: { total_items: number; total_quantity: number; total_value: number | null; uncosted_units?: number | null };
    };
  },

  getBrandSellthrough: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/inventory/brand-sellthrough', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      data: Array<{
        brand: string; quantity_sold: number; revenue: number;
        avg_price: number; sellthrough_percent: number;
      }>;
      summary: { total_brands: number; total_quantity_sold: number; total_revenue: number };
    };
  },

  getCustomerAcquisition: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/customers/acquisition', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      new_customers: number;
      returning_customers: number;
      total_customers: number;
      retention_percent: number;
      period_buyers?: number;
    };
  },

  // --- Day-End cash-drawer close (persisted + audited) ---
  getDayEndClose: async (storeId: string | undefined, date: string) => {
    const r = await api.get('/reports/day-end-close', {
      params: { date, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      closed: boolean;
      store_id: string | null;
      date: string;
      close: DayEndClose | null;
    };
  },

  createDayEndClose: async (body: {
    date: string;
    store_id?: string;
    /** Omit when nobody counted -- the server records NOT_CAPTURED, and a
     *  close is never refused for want of a count. */
    closing_cash?: number;
    system_cash?: number;
    closing_count?: { rows: Array<{ face: number; kind: 'note' | 'coin'; pieces: number }>; state: string };
    notes?: string;
  }) => {
    const r = await api.post('/reports/day-end-close', body);
    return r.data as {
      closed: boolean;
      store_id: string | null;
      date: string;
      close: DayEndClose;
    };
  },

  getDiscountAnalysis: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/discount/analysis', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      by_category: Array<{
        category: string; total_discount: number; total_revenue: number;
        total_items: number; avg_discount_percent: number;
      }>;
      summary: { total_discount: number; total_revenue: number; discount_percent: number };
    };
  },

  getExpenseVsRevenue: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/finance/expense-vs-revenue', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      revenue: number;
      // Absent for roles that may not see what we pay (owner ruling 2026-10-12).
      cost?: number; profit?: number; margin_percent?: number;
    };
  },

  getSalesComparison: async (storeId: string | undefined, fromDate: string, toDate: string) => {
    const r = await api.get('/reports/sales/comparison', {
      params: { from_date: fromDate, to_date: toDate, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      current_period: { sales: number; orders: number; avg_order_value: number };
      previous_period: { sales: number; orders: number; avg_order_value: number };
      comparison: { sales_change_percent: number; sales_change_amount: number; order_change: number };
    };
  },

  // TechCherry R1 — 4 net-new analytics dimensions.
  // Spec: docs/TECHCHERRY_PORT_SCOPE.md §5.

  getFootfallAudit: async (storeId?: string, monthsBack = 12) => {
    const r = await api.get('/reports/walkouts/footfall-audit', {
      params: { months_back: monthsBack, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      store_id: string;
      period_start: string;
      period_end: string;
      months: Array<{
        month: string;
        walkins_total: number;
        walkouts_total: number;
        walkouts_converted: number;
        orders_total: number;
        hidden_sales: number;
        hidden_sales_pct: number;
        staff_reported_conversion_pct: number;
        true_conversion_pct: number;
      }>;
      rolling: {
        walkins_total: number;
        walkouts_total: number;
        walkouts_converted: number;
        orders_total: number;
        hidden_sales: number;
        hidden_sales_pct: number;
        staff_reported_conversion_pct: number;
        true_conversion_pct: number;
      };
    };
  },

  getPriceBands: async (storeId?: string, fyCount = 3, trendBands = 4) => {
    const r = await api.get('/reports/sales/price-bands', {
      params: { fy_count: fyCount, trend_bands: trendBands, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      store_id: string;
      bands: string[];
      fy_count: number;
      by_fy: Array<{
        fy: string;
        invoices_by_band: number[];
        revenue_by_band: number[];
        atv_by_band: number[];
      }>;
      trend_bands: string[];
      monthly_trend_by_band: Record<string, Array<{ month: string; revenue: number; invoices: number }>>;
      movement_summary: {
        premiumized_pct: number;
        stable_pct: number;
        downgraded_pct: number;
        compared_customers: number;
      };
      total_orders: number;
    };
  },

  getLensDeepDive: async (storeId?: string, monthsBack = 12) => {
    const r = await api.get('/reports/sales/lens-deep-dive', {
      params: { months_back: monthsBack, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      store_id: string;
      period_start: string;
      period_end: string;
      totals: {
        lens_units: number;
        lens_revenue: number;
        atv: number;
        contact_lens_units: number;
        contact_lens_revenue: number;
      };
      by_brand: Array<{ brand: string; units: number; revenue: number; share: number }>;
      by_type: Array<{ type: string; units: number; revenue: number }>;
      by_coating: Array<{ coating: string; units: number; revenue: number }>;
      by_refractive_index: Array<{ index: string; units: number; revenue: number }>;
      parse_rate: number;
      metadata_pending: boolean;
    };
  },

  getSeasonality: async (storeId?: string, yearsBack = 2) => {
    const r = await api.get('/reports/sales/seasonality', {
      params: { years_back: yearsBack, ...(storeId ? { store_id: storeId } : {}) },
    });
    return r.data as {
      store_id: string;
      years_back: number;
      day_of_week: Array<{ dow: string; invoices: number; revenue: number; atv: number }>;
      month_of_year: Array<{ month: string; invoices: number; revenue: number; atv: number }>;
      peak_dow: string | null;
      trough_dow: string | null;
      peak_month: string | null;
      trough_month: string | null;
      peak_dow_lift_pct: number;
      total_orders: number;
    };
  },

  // R2 — Purchase Recommendations
  // Spec: docs/TECHCHERRY_PORT_SCOPE.md §6
  getPurchaseRecommendations: async (
    storeId?: string,
    opts?: {
      lookback_days?: number;
      min_velocity?: number;
      limit?: number;
    }
  ) => {
    const r = await api.get('/reports/purchase/recommendations', {
      params: {
        ...(opts ?? {}),
        ...(storeId ? { store_id: storeId } : {}),
      },
    });
    return r.data as {
      recommendations: Array<{
        product_id: string;
        name: string;
        brand: string;
        category: string;
        velocity_90d: number;
        daily_velocity: number;
        current_stock: number;
        reorder_point: number | null; // null = not set
        low_stock: boolean; // the server's verdict (reorder_policy)
        stock_status: 'not-set' | 'out-of-stock' | 'critical' | 'low' | 'healthy';
        /** What THE buy rule went by: the shop's level, or its 30-day sales. */
        basis: 'level' | 'sales' | null;
        suggested_order_qty: number;
        avg_selling_price: number;
        // Cost figures: absent for roles outside the product-cost rule
        // (backend services/cost_mask "product").
        cost_price?: number;
        unit_margin?: number;
        estimated_revenue_impact: number;
        estimated_purchase_cost?: number;
        estimated_margin?: number;
        confidence: 'HIGH' | 'MEDIUM' | 'LOW';
        reason: string;
      }>;
      by_category: Array<{
        category: string;
        count: number;
        suggested_units: number;
        estimated_revenue_impact: number;
      }>;
      summary: {
        total_recommendations: number;
        total_suggested_units: number;
        estimated_revenue_at_risk: number;
        estimated_purchase_cost?: number;
        estimated_margin?: number;
      };
      params: {
        store_id: string;
        lookback_days: number;
        min_velocity: number;
      };
      as_of: string;
    };
  },

  // R3 — Growth Blueprint (LLM-narrated)
  getGrowthBlueprint: async (
    storeId?: string,
    opts?: { model_id?: string; nocache?: boolean },
  ) => {
    const r = await api.get('/reports/blueprint', {
      params: {
        ...(storeId ? { store_id: storeId } : {}),
        ...(opts?.model_id ? { model_id: opts.model_id } : {}),
        ...(opts?.nocache ? { nocache: true } : {}),
      },
      // LLM call can take 30-90s — bump axios timeout
      timeout: 180_000,
    });
    return r.data as {
      narrative_markdown: string;
      sections: string[];
      model_used: string | null;
      store_id: string;
      month: string;
      generated_at: string;
      from_cache: boolean;
      cache_age_hours?: number;
      error?: string;
    };
  },

  // Workshop productivity report — per-technician scorecard (completion,
  // turnaround, QC-fail-rate, on-time, utilization) over a date range.
  getWorkshopProductivity: async (
    storeId?: string,
    fromDate?: string,
    toDate?: string,
  ) => {
    const r = await api.get('/reports/workshop/productivity', {
      params: {
        ...(storeId ? { store_id: storeId } : {}),
        ...(fromDate ? { from_date: fromDate } : {}),
        ...(toDate ? { to_date: toDate } : {}),
      },
    });
    return r.data as {
      from_date: string;
      to_date: string;
      store_id: string | null;
      technicians: Array<{
        technician_id: string | null;
        /** Display name resolved server-side; absent when the id names nobody. */
        technician_id_name?: string;
        jobs_completed: number;
        avg_turnaround_days: number | null;
        qc_fail_rate: number | null;
        qc_jobs: number;
        on_time_rate: number | null;
        remake_jobs: number;
        utilization: number | null;
      }>;
      totals: {
        jobs_completed: number;
        avg_turnaround_days: number | null;
        qc_fail_rate: number | null;
        on_time_rate: number | null;
        remake_rate: number | null;
        technicians_active: number;
      };
    };
  },
};

// ============================================================================
// Analytics API - Enterprise Dashboard
// ============================================================================

export const analyticsApi = {
  getDashboardSummary: async (period: string = 'month', storeId?: string) => {
    const response = await api.get('/analytics/dashboard-summary', {
      params: { period, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data;
  },

  getEnterpriseKpis: async (period: string = 'today', storeId?: string) => {
    const response = await api.get('/analytics/enterprise-kpis', {
      params: { period, ...(storeId ? { store_id: storeId } : {}) },
    });
    return response.data;
  },

  getRevenueTrends: async (period: string = 'daily', days: number = 30) => {
    const response = await api.get('/analytics/revenue-trends', { params: { period, days } });
    return response.data;
  },

  getStorePerformance: async (period: string = 'month') => {
    const response = await api.get('/analytics/store-performance', { params: { period } });
    return response.data;
  },

  getInventoryIntelligence: async () => {
    const response = await api.get('/analytics/inventory-intelligence');
    return response.data;
  },

  getCustomerInsights: async (period: string = 'month') => {
    const response = await api.get('/analytics/customer-insights', { params: { period } });
    return response.data;
  },
};
