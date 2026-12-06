// UXP-31: each customer-report figure says which population it counts, so
// New 54, Returning 1 and Total 59 are not read as parts of one sum, and
// the retention denominator (1 of 55 buyers) is on screen. No metric change.
import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

vi.mock('../ReportCardsGrid', () => ({ ReportCardsGrid: () => null }));
vi.mock('../sections/FootfallAuditCard', () => ({ FootfallAuditCard: () => null }));
vi.mock('../ReportsLayout', () => ({ useReportsContext: () => ({ storeId: 'S1', startDate: '2026-11-01', endDate: '2026-11-30' }) }));
vi.mock('../reportsQueries', () => ({
  useCustomerAcquisition: () => ({
    isPending: false,
    data: { new_customers: 54, returning_customers: 1, total_customers: 59, retention_percent: 1.82, period_buyers: 55 },
  }),
}));

import { ReportsCustomersPage } from '../ReportsCustomersPage';

describe('customer report cohort labels', () => {
  it('defines each cohort and shows the retention denominator, figures unchanged', () => {
    render(<ReportsCustomersPage />);
    expect(screen.getByText('54')).toBeInTheDocument();
    expect(screen.getByText('59')).toBeInTheDocument();
    expect(screen.getByText('1.82%')).toBeInTheDocument();
    expect(screen.getByText('Customer records created in this period.')).toBeInTheDocument();
    expect(screen.getByText('Buyers with more than one order in this period.')).toBeInTheDocument();
    expect(screen.getByText(/Returning as a share of everyone who bought in this period \(1 of 55 buyers\)\./)).toBeInTheDocument();
    expect(screen.getByText('Every customer record, whenever created. Not New plus Returning.')).toBeInTheDocument();
  });
});
