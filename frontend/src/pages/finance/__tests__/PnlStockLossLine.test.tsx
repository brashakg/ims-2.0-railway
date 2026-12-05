// ============================================================================
// Owner D162: written-off stock is a 'Stock loss / shrinkage' line inside
// cost of goods (RUN-04 / F-1423-F). The statement names it under COGS.
// ============================================================================

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import FinanceSummary from '../FinanceSummary';
import type { ProfitLossStatement } from '../financeTypes';

const statement = (stockLoss?: number | null): ProfitLossStatement =>
  ({
    revenue: 1000,
    cost_of_goods: 2500,
    stock_loss: stockLoss,
    gross_profit: -1500,
    operating_expenses: 0,
    tax_expense: 0,
    net_profit: -1500,
    profit_margin: -150,
  }) as unknown as ProfitLossStatement;

describe('the stock loss line inside cost of goods', () => {
  it('names the written-off stock under COGS', () => {
    render(<FinanceSummary revenueData={[]} plStatement={statement(2500)} />);
    expect(screen.getByText(/incl\. Stock loss \/ shrinkage/).textContent).toMatch(/2,500/);
  });

  it('shows nothing when there is no write-off or the reader cannot see cost', () => {
    const { unmount } = render(<FinanceSummary revenueData={[]} plStatement={statement(0)} />);
    expect(screen.queryByText(/Stock loss/)).toBeNull();
    unmount();
    render(<FinanceSummary revenueData={[]} plStatement={statement(undefined)} />);
    expect(screen.queryByText(/Stock loss/)).toBeNull();
  });
});
