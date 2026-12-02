// ============================================================================
// R16 at the till: a failed search is never shown as "no match"
// ============================================================================
// GET /products?search= and GET /customers?search= answer 503 when the read
// fails (Codex PR-1435 R2-A). The till's product strip and the POS customer
// box must say the search failed and offer Retry, not "No product matches" /
// "No customers found". Display only: no price, payment or step changes.

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

let productsFailed = false;
const refetch = vi.fn();
vi.mock('../../../../hooks/usePOSQueries', () => ({
  useProducts: () => ({
    data: productsFailed ? undefined : [],
    isLoading: false,
    isError: productsFailed,
    refetch,
  }),
  useSellableStock: () => ({ data: undefined }),
}));

const getCustomers = vi.fn();
vi.mock('../../../../services/api/customers', () => ({
  customerApi: { getCustomers: (...a: unknown[]) => getCustomers(...a) },
}));
vi.mock('../../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-1', activeStoreId: 'BV-BOK-01', roles: ['CASHIER'] } }),
}));

import { ProductResultsStrip } from '../ProductResultsStrip';
import { CustomerSearchBar } from '../../../../components/pos/CustomerSearchBar';
import { usePOSStore } from '../../../../stores/posStore';

beforeEach(() => {
  productsFailed = false;
  refetch.mockClear();
  getCustomers.mockReset();
});

describe('the till product strip', () => {
  it('a failed search says so with Retry, not "No product matches"', () => {
    productsFailed = true;
    render(<ProductResultsStrip storeId="BV-BOK-01" query="audit" />);
    expect(screen.queryByText(/No product matches/)).toBeNull();
    expect(screen.getByText(/Could not search products just now/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('a real empty answer still says "No product matches"', () => {
    render(<ProductResultsStrip storeId="BV-BOK-01" query="audit" />);
    expect(screen.getByText(/No product matches "audit"/)).toBeTruthy();
  });
});

describe('the POS customer search box', () => {
  const type = (v: string) =>
    fireEvent.change(screen.getByRole('textbox'), { target: { value: v } });

  it('a 503 says it could not search with Retry, not "No customers found"', async () => {
    getCustomers.mockRejectedValue(Object.assign(new Error('503'), { response: { status: 503 } }));
    render(<CustomerSearchBar store={usePOSStore.getState()} />);
    type('Meena');
    await waitFor(() => expect(screen.getByText(/Could not search just now/)).toBeTruthy());
    expect(screen.queryByText(/No customers found/)).toBeNull();
    getCustomers.mockResolvedValue({ customers: [] });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByText(/No customers found/)).toBeTruthy());
    expect(getCustomers).toHaveBeenCalledTimes(2);
  });
});
