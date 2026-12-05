// ============================================================================
// Owner D162: written-off stock is a 'Stock loss / shrinkage' line inside
// cost of goods (RUN-04 / F-1423-F). The statement names it under COGS.
// ============================================================================

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import FinanceSummary from '../FinanceSummary';
import { mapPnl } from '../FinanceDashboard';

// The /finance/pnl response as the accounts roles get it, and as a manager
// does (cost_mask strips every cost-only field, stock_loss among them).
const pnl = (over: Record<string, unknown> = {}) => ({
  revenue: 1000, cogs: 2500, stock_loss: 2500, gross_profit: -1500,
  total_expenses: 0, net_profit: -1500, net_margin: -150, ...over,
});

const shown = (body: Record<string, unknown>) =>
  render(<FinanceSummary revenueData={[]} plStatement={mapPnl(body, '2026-11-01', '2026-11-30')} />);

describe('the stock loss line inside cost of goods', () => {
  it('names the written-off stock under COGS, from the /pnl response', () => {
    expect(mapPnl(pnl(), '2026-11-01', '2026-11-30')?.stock_loss).toBe(2500);
    shown(pnl());
    expect(screen.getByText(/incl\. Stock loss \/ shrinkage/).textContent).toMatch(/2,500/);
  });

  it('shows nothing when there is no write-off or the reader cannot see cost', () => {
    const { unmount } = shown(pnl({ stock_loss: 0 }));
    expect(screen.queryByText(/Stock loss/)).toBeNull();
    unmount();
    const masked: Record<string, unknown> = pnl();
    for (const k of ['cogs', 'stock_loss', 'gross_profit', 'net_profit', 'net_margin']) delete masked[k];
    expect(mapPnl(masked, '2026-11-01', '2026-11-30')?.stock_loss).toBeNull();
    shown(masked);
    expect(screen.queryByText(/Stock loss/)).toBeNull();
  });
});
