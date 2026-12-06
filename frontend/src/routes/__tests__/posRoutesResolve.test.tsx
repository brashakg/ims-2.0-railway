// ============================================================================
// POS route-resolution guard (legacy-till retirement, 2026-09-03/04)
// ============================================================================
// Four shops bill on /pos. The owner called "retire old pos" on 2026-09-03.
// The salvage audit found three capabilities only the legacy wizard till had
// (ring a prescription_order, take a deposit, clear a picked customer); all
// three landed on BillingSurface (pages/pos/next/__tests__/
// billingSurfaceRetirementGaps.test.tsx pins each), so /pos now REDIRECTS to
// /pos/new. The address must keep working forever: staff have it bookmarked,
// and walkouts/ResultPanel deep-links it with ?customer_id&walkout_id&
// return_to -- nothing reads those yet, but the redirect must not drop them.
//
// What each failure means:
//  - "/pos redirects" fails if the route is dropped (staff bookmarks 404), if
//    /pos renders a surface IN PLACE instead of redirecting (two addresses for
//    one till), or if the redirect loses the query string (the walkout
//    hand-off silently loses its ids).
//  - the /pos/new | /pos/counter | /pos/delivery cases fail if a replacement
//    address stops resolving.
//  - the "REPLACED capabilities" cases fail if a capability the audit marked
//    REPLACED (customer create, hold/recall, walk-in/walkout, bill note,
//    delivery date, counter handover) stops being reachable on the surface
//    that replaced it -- i.e. the retirement's own precondition regresses.

import { Suspense } from 'react';
import { render, screen, act, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, beforeEach, vi } from 'vitest';

// jsdom in this repo ships a partial localStorage; posStore's persist
// middleware needs the full surface (same stub the other POS suites use).
(() => {
  const m = new Map<string, string>();
  const ls = {
    getItem: (k: string) => (m.has(k) ? m.get(k)! : null),
    setItem: (k: string, v: string) => { m.set(k, String(v)); },
    removeItem: (k: string) => { m.delete(k); },
    clear: () => { m.clear(); },
    key: (i: number) => Array.from(m.keys())[i] ?? null,
    get length() { return m.size; },
  };
  Object.defineProperty(globalThis, 'localStorage', { value: ls, configurable: true, writable: true });
})();

// --- Mocks (before importing the routes) ------------------------------------

// Authenticated SUPERADMIN with NO active store on the USER. The surfaces fall
// back to posStore.store_id, which the reachability cases set -- so they mount
// the full register without a network (every fetch a customer-less mount
// makes is mocked below); with it empty they render their cheap no-store
// guard branch. Stable reference so no [user] effect loops.
const MOCK_USER = {
  id: 'u1',
  name: 'Guard User',
  roles: ['SUPERADMIN'],
  activeRole: 'SUPERADMIN',
  activeStoreId: '',
  storeIds: [],
  discountCap: 20,
};
const MOCK_AUTH = {
  user: MOCK_USER,
  isAuthenticated: true,
  isLoading: false,
  hasRole: () => true,
  hasPermission: () => true,
  hasModuleAccess: () => true,
};
vi.mock('../../context/AuthContext', () => ({
  useAuth: () => MOCK_AUTH,
}));

// react-query POS hooks -> inert (also feeds useIsOnlineStore's store list).
vi.mock('../../hooks/usePOSQueries', () => ({
  useProducts: () => ({ data: [], isLoading: false }),
  useSellableStock: () => ({ data: undefined }),
  useCustomerSearch: () => ({ data: [], isLoading: false }),
  useCustomer: () => ({ data: null }),
  useStores: () => ({ data: [], isLoading: false }),
}));

// API barrel -> every call resolves empty (SalespersonPicker fetches staff on
// mount; StepPayment reads the store's EMI rate; nothing else fires without a
// customer on the bill).
vi.mock('../../services/api', () => {
  const noop = () => Promise.resolve([]);
  return {
    customerApi: { search: noop, getCustomer: noop, getCustomers: noop },
    orderApi: {
      quoteBill: async () => {
        // POST /orders/quote stand-in: the server bills the till's own value here.
        const v = (await import('../../stores/posStore')).usePOSStore.getState().getBillValue();
        return { subtotal: v, taxable: v, tax: 0, total_discount: 0, grand_total: v, round_off: 0 };
      },
      createOrder: noop, addPayment: noop, getOrders: noop,
    },
    prescriptionApi: { getPrescriptions: () => Promise.resolve({ prescriptions: [] }) },
    workshopApi: { createJob: noop, updateFittingDetails: noop },
    adminStoreApi: { listStores: noop, getStoreUsers: () => Promise.resolve([]), getStaff: () => Promise.resolve([]) },
    inventoryApi: { searchByBarcode: noop },
    loyaltyApi: { redeem: noop, getBalance: noop },
    storeApi: { getStore: () => Promise.resolve({}) },
  };
});
// The customer search reads this module directly (not the barrel). Inert
// unless a STORE-UX-04 case points it at a no-match / error / pending answer.
const customersSearch = vi.hoisted(() => ({ getCustomers: vi.fn(() => Promise.resolve({ customers: [] })) }));
vi.mock('../../services/api/customers', () => ({
  customerApi: { getCustomers: customersSearch.getCustomers, createCustomer: () => Promise.resolve({}) },
}));
vi.mock('../../services/api/walkouts', () => ({
  walkoutsApi: { walkinsPosIncrement: () => Promise.resolve({ total: 1 }) },
}));

import { MemoryRouter, Routes, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { posRoutes } from '../posRoutes';
import { usePOSStore } from '../../stores/posStore';
import { ToastProvider } from '../../context/ToastContext';

// Lazy route chunks compile on demand under vitest; the heavier surfaces can
// take more than the 1s default query timeout on a loaded machine.
const FIND = { timeout: 20000 };

/** Where the router actually ended up -- pathname + search, as one string. */
function LocationProbe() {
  const { pathname, search } = useLocation();
  return <div data-testid="location">{pathname + search}</div>;
}

function renderAt(path: string) {
  // The app mounts one QueryClientProvider at its root (App.tsx); the POS
  // widget tiles + customer panel read through react-query, so the harness
  // supplies the same provider the real shell does.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <ToastProvider>
          <LocationProbe />
          <Suspense fallback={<div data-testid="lazy-loading" />}>
            <Routes>{posRoutes}</Routes>
          </Suspense>
        </ToastProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  act(() => {
    usePOSStore.getState().resetTransaction('discard');
    // The surfaces fall back to store.store_id when the user has no active
    // store -- force it empty so every surface takes its no-store guard branch.
    usePOSStore.getState().setStoreId('');
  });
});

describe('POS routes keep resolving (retirement gate)', () => {
  it('/pos redirects to /pos/new with the query string intact', async () => {
    // The exact deep-link walkouts/ResultPanel builds.
    const query = '?customer_id=c1&walkout_id=w1&return_to=%2Fwalkouts%2Fw1';
    renderAt(`/pos${query}`);
    // This copy exists ONLY in BillingSurface's / GeneralCounterSurface's
    // no-store panel, so the redirect LANDED on the new till rather than
    // rendering something in place.
    expect(
      await screen.findByText(/Pick one from the header before billing/, undefined, FIND),
    ).toBeInTheDocument();
    // ...at the new address, with every query parameter still attached.
    expect(screen.getByTestId('location').textContent).toBe(`/pos/new${query}`);
  }, 30000);

  it('/pos/new resolves (BillingSurface)', async () => {
    renderAt('/pos/new');
    expect(
      await screen.findByText(/Pick one from the header before billing/, undefined, FIND),
    ).toBeInTheDocument();
    expect(screen.getByTestId('location').textContent).toBe('/pos/new');
  }, 30000);

  it('/pos/counter resolves (GeneralCounterSurface)', async () => {
    renderAt('/pos/counter');
    expect(
      await screen.findByText(/Pick one from the header before billing/, undefined, FIND),
    ).toBeInTheDocument();
  }, 30000);

  it('/pos/delivery resolves (DeliverySurface)', async () => {
    renderAt('/pos/delivery');
    expect(
      await screen.findByPlaceholderText(/Scan job card/, undefined, FIND),
    ).toBeInTheDocument();
  }, 30000);
});

// ----------------------------------------------------------------------------
// REPLACED capabilities are reachable on the surface that replaced them.
// ----------------------------------------------------------------------------
// The salvage audit may only retire a legacy capability once the new surface
// actually offers it. These mount the FULL register (store set on posStore,
// no customer on the bill) and look for the real controls by their visible
// label / accessible name -- the thing a cashier taps -- not for a component
// name. Removing HeldBillsControls, the "+ New customer" door, the walk-in /
// walkout pair, the bill note or the counter's handover choice from a surface
// fails here BY NAME.
describe('REPLACED capabilities are reachable on the new surfaces', () => {
  beforeEach(() => {
    act(() => {
      usePOSStore.getState().setStoreId('S1');
    });
  });

  it('/pos/new offers customer create, hold/recall, walk-in/walkout, delivery date and bill note', async () => {
    renderAt('/pos/new');
    // The register is up (not the no-store panel) once the scanner row paints.
    expect(await screen.findByPlaceholderText(/Scan barcode/, undefined, FIND)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /\+ New customer/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Hold bill$/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Held/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /\+1 walk-in/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Walkout$/ })).toBeInTheDocument();
    expect(screen.getByLabelText('Delivery or collection date')).toBeInTheDocument();
    expect(screen.getByLabelText('Note for this bill')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Complete sale/ })).toBeInTheDocument();
  }, 30000);

  it('/pos/counter offers customer create, hold/recall, walk-in/walkout, handover choice and bill note', async () => {
    renderAt('/pos/counter');
    expect(await screen.findByPlaceholderText(/Scan barcode/, undefined, FIND)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /\+ New customer/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Hold bill$/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Held/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /\+1 walk-in/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Walkout$/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Take away now/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Home delivery/ })).toBeInTheDocument();
    expect(screen.getByLabelText('Note for this bill')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Complete sale/ })).toBeInTheDocument();
  }, 30000);
});

// STORE-UX-04 (Codex 2026-12-05): with a no-match customer query the
// "No customers found" dropdown (absolute, z-50, opens DOWN from the search)
// sat on top of "+ New customer", which was rendered BELOW the search: the
// pointer hit the overlay and the operator had to clear the query first. The
// door now sits ABOVE the search, before it in document and tab order, so the
// dropdown cannot cover it in any search state. jsdom has no layout, so the
// pointer hit-test itself is browser evidence (evidence/STORE-UX-04); here:
// every state is really reached, the door is reached by keyboard (Shift+Tab
// from the search, Enter) and by pointer, it OPENS the New customer modal,
// the typed query survives, and picking an existing customer still works.
describe('STORE-UX-04: + New customer is never under the customer dropdown', () => {
  beforeEach(() => {
    customersSearch.getCustomers.mockReset();
    act(() => {
      usePOSStore.getState().setStoreId('S1');
      usePOSStore.getState().setCustomer(null);
    });
  });

  const STATES: Array<[string, () => void, (() => Promise<unknown>) | null]> = [
    ['no match', () => customersSearch.getCustomers.mockResolvedValue({ customers: [] }),
      () => screen.findByText('No customers found', undefined, FIND)],
    ['error', () => customersSearch.getCustomers.mockRejectedValue(new Error('503')),
      () => screen.findByText(/Could not search just now/, undefined, FIND)],
    // Never answers: the search is still loading when the door is used.
    ['loading', () => customersSearch.getCustomers.mockReturnValue(new Promise(() => {})), null],
  ];

  describe.each(['/pos/new', '/pos/counter'])('%s', (url) => {
    it.each(STATES)('%s state: Shift+Tab from the search reaches the door, Enter opens New customer', async (_s, arrange, reached) => {
      arrange();
      const user = userEvent.setup();
      renderAt(url);
      await screen.findByPlaceholderText(/Scan barcode/, undefined, FIND);
      const search = screen.getByRole('textbox', { name: 'Search customer by phone or name' });
      const door = screen.getByRole('button', { name: /\+ New customer/ });
      expect(door.compareDocumentPosition(search) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      await user.type(search, 'AUDITNOMATCH');
      await waitFor(() => expect(customersSearch.getCustomers).toHaveBeenCalled(), FIND);
      if (reached) await reached();
      // The open dropdown never contains the door.
      expect(door.closest('.absolute.z-50')).toBeNull();
      await user.tab({ shift: true });
      expect(door).toHaveFocus();
      expect(screen.queryByText('Add New Customer')).toBeNull();
      await user.keyboard('{Enter}');
      expect(await screen.findByText('Add New Customer', undefined, FIND)).toBeInTheDocument();
      expect((search as HTMLInputElement).value).toBe('AUDITNOMATCH');
    }, 60000);

    it('no match: a pointer click on the door opens New customer and keeps the query', async () => {
      customersSearch.getCustomers.mockResolvedValue({ customers: [] });
      const user = userEvent.setup();
      renderAt(url);
      await screen.findByPlaceholderText(/Scan barcode/, undefined, FIND);
      const search = screen.getByRole('textbox', { name: 'Search customer by phone or name' });
      await user.type(search, 'AUDITNOMATCH');
      await screen.findByText('No customers found', undefined, FIND);
      await user.click(screen.getByRole('button', { name: /\+ New customer/ }));
      expect(await screen.findByText('Add New Customer', undefined, FIND)).toBeInTheDocument();
      expect((search as HTMLInputElement).value).toBe('AUDITNOMATCH');
    }, 60000);

    it('results: picking an existing customer from the overlay still puts them on the bill', async () => {
      customersSearch.getCustomers.mockResolvedValue({
        customers: [{ customer_id: 'C-ASHA', name: 'Asha Synthetic', phone: '9000000001', patients: [] }],
      });
      const user = userEvent.setup();
      renderAt(url);
      await screen.findByPlaceholderText(/Scan barcode/, undefined, FIND);
      await user.type(screen.getByRole('textbox', { name: 'Search customer by phone or name' }), 'Asha');
      await user.click(await screen.findByText('Asha Synthetic', undefined, FIND));
      await waitFor(() => expect(usePOSStore.getState().customer?.id).toBe('C-ASHA'));
      expect(screen.queryByText('Add New Customer')).toBeNull();
    }, 60000);
  });

  // Round 2 (ec4c23a1): on /pos/new the customer card's height cap + scroller
  // clipped the search dropdown to a sliver. They belong to the PICKED card only.
  it('/pos/new: the empty customer card is not a scroller; the picked card is', async () => {
    customersSearch.getCustomers.mockResolvedValue({
      customers: [{ customer_id: 'C-ASHA', name: 'Asha Synthetic', phone: '9000000001', patients: [] }],
    });
    const user = userEvent.setup();
    renderAt('/pos/new');
    await screen.findByPlaceholderText(/Scan barcode/, undefined, FIND);
    const search = screen.getByRole('textbox', { name: 'Search customer by phone or name' });
    const card = search.closest('.rounded-xl.shrink-0') as HTMLElement;
    expect(card).not.toBeNull();
    const scrolls = () => /overflow-y-auto|max-h-/.test(card.className);
    expect(scrolls()).toBe(false);
    await user.type(search, 'Asha');
    await screen.findByText('Asha Synthetic', undefined, FIND);
    // The open dropdown sits inside the card, which must not clip it.
    expect(scrolls()).toBe(false);
    await user.click(screen.getByText('Asha Synthetic'));
    await waitFor(() => expect(usePOSStore.getState().customer?.id).toBe('C-ASHA'));
    expect(card.isConnected).toBe(true);
    expect(card.className).toContain('lg:overflow-y-auto');
    expect(card.className).toContain('lg:max-h-[45%]');
  }, 60000);
});
