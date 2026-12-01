// ============================================================================
// IMS 2.0 - Customers Page
// ============================================================================
// NO MOCK DATA - All data from API

import { useState, useEffect, useCallback, useRef } from 'react';
import { useSearchParams, useNavigate } from 'react-router-dom';
import {
  Plus,
  Users,
  Phone,
  Mail,
  MapPin,
  Eye,
  FileText,
  ChevronRight,
  X,
  User,
  Calendar,
  Edit2,
  Building2,
  Loader2,
  AlertCircle,
  ShoppingCart,
  Bell,
  Award,
  MessageCircle,
  PhoneCall,
  Copy,
} from 'lucide-react';
import type { Customer, Patient, Prescription } from '../../types';
import { customerApi, prescriptionApi, orderApi } from '../../services/api';
import {
  CUSTOMER_SPEND_LABEL,
  CUSTOMER_SPEND_NOTE,
  CUSTOMER_SPEND_CAPPED_NOTE,
  CUSTOMER_SPEND_ORDER_LIMIT,
  summariseCustomerSpend,
  type CustomerSpend,
} from '../../utils/customerSpend';
import { loyaltyApi, type LoyaltyAccount } from '../../services/api/loyalty';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import {
  applyCustomerToPatient,
  hasCopyableCustomerFields,
  copyWouldOverwrite,
} from '../../utils/patientFromCustomer';
import { AddCustomerModal } from '../../components/customers/AddCustomerModal';
import { EditCustomerModal, CUSTOMER_EDIT_ROLES } from '../../components/customers/EditCustomerModal';
import { FamilyMemberConflictModal } from '../../components/customers/FamilyMemberConflictModal';
import {
  householdConflictFrom,
  ownAccountConflictFrom,
  type HouseholdConflict,
  type OwnAccountConflict,
} from '../../services/api/customers';
import { buildCustomerCreatePayload, type CustomerFormData } from '../../utils/customerPayload';
import { CustomerPurchaseHistory } from '../../components/crm/CustomerPurchaseHistory';
import { PrescriptionQRCode } from '../../components/crm/PrescriptionQRCode';
import { PrescriptionForm } from '../../components/pos/PrescriptionForm';
import { AutoSearch } from '../../components/common/AutoSearch';
import { buildCustomerSearchHits, type CustomerSearchHit } from '../../utils/customerSearchHits';
import { Pagination } from '../../components/common/Pagination';
import clsx from 'clsx';
import { calculateRFMScore, type CustomerRFMData } from '../../utils/rfmSegmentation';
import { getErrorMessage } from '../../utils/errorHandler';
import { SettingsLoadError } from '../../components/settings/SettingsLoadError';

type ViewMode = 'list' | 'detail';

// Address lives in two shapes on a customer record: flat top-level fields
// (address/city/state/pincode) and a structured `billing_address` object.
// Customers created before the sync fix carry ONLY the structured object, so
// resolve from the flat field first and fall back to billing_address — that way
// every existing customer's address shows on the detail + edit screens.
function resolveAddress(c: any): { address: string; city: string; state: string; pincode: string } {
  const ba = (c?.billing_address && typeof c.billing_address === 'object') ? c.billing_address : {};
  return {
    address: c?.address ?? ba.address ?? '',
    city: c?.city ?? ba.city ?? '',
    state: c?.state ?? ba.state ?? '',
    pincode: c?.pincode ?? ba.pincode ?? '',
  };
}

export function CustomersPage() {
  const { user, hasRole } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const searchInputRef = useRef<HTMLInputElement>(null);

  // Recalls and campaigns are REAL addresses now (/customers/recalls and
  // /customers/campaigns); the legacy ?tab= links forward in CustomersIndex,
  // in routes/customerRoutes.tsx, BEFORE this page mounts. That also retired
  // the hook-ordering hazard this file used to carry: the two early returns
  // had to sit below every hook or React crashed with "Rendered fewer hooks
  // than expected" whenever ?tab= flipped mid-session.

  // Auto-focus search when navigated with ?search=true
  useEffect(() => {
    if (searchParams.get('search') === 'true' && searchInputRef.current) {
      searchInputRef.current.focus();
    }
  }, [searchParams]);

  // Warm the recalls chunk once the browser is idle (Wave 1 template). Recalls
  // used to be compiled INTO this page's bundle by its static import, so the
  // Send Recall button opened it with no spinner; now that it is a route of
  // its own that chunk is separate, and this keeps the click as instant as it
  // was. Vite dedupes this against the route-level lazy() import.
  useEffect(() => {
    const idle: (cb: () => void) => void =
      'requestIdleCallback' in window
        ? (cb) => (window as Window & { requestIdleCallback: (cb: () => void) => void }).requestIdleCallback(cb)
        : (cb) => { setTimeout(cb, 1500); };
    idle(() => {
      void import('../../components/crm/RecallManager');
    });
  }, []);

  // Data state
  const [customers, setCustomers] = useState<Customer[]>([]);
  const [selectedCustomer, setSelectedCustomer] = useState<Customer | null>(null);
  const [selectedPatient, setSelectedPatient] = useState<Patient | null>(null);
  const [prescriptions, setPrescriptions] = useState<Prescription[]>([]);
  const [purchaseHistory, setPurchaseHistory] = useState<Array<{ id: string; orderNumber: string; date: string; total: number; items: number }>>([]);
  const [spend, setSpend] = useState<CustomerSpend | null>(null);
  // Real loyalty account for the selected customer (null = not enrolled / no
  // loyalty engine). Replaces the old fabricated spend/100 + rupee-band tier.
  const [loyaltyAccount, setLoyaltyAccount] = useState<LoyaltyAccount | null>(null);

  // UI state
  const [searchQuery, setSearchQuery] = useState('');
  const [viewMode, setViewMode] = useState<ViewMode>('list');
  const [filterType, setFilterType] = useState<'ALL' | 'B2C' | 'B2B'>('ALL');

  // Pagination state
  const [currentPage, setCurrentPage] = useState(1);
  const pageSize = 50;
  // The server's count of every customer in scope (audit R31). The list is
  // the server's page; it is never sliced again here.
  const [serverTotal, setServerTotal] = useState(0);

  // Loading state
  const [isLoading, setIsLoading] = useState(true);
  const [isLoadingPrescriptions, setIsLoadingPrescriptions] = useState(false);
  // F-1430-E (D115 pattern): the patient whose Rx list could not be read --
  // shown as "Could not load" + Retry, never "No prescriptions".
  const [rxLoadFailedFor, setRxLoadFailedFor] = useState<string | null>(null);
  const [isLoadingHistory, setIsLoadingHistory] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Phase 6.13 — Add Prescription modal (was stubbed "coming soon")
  const [showRxForm, setShowRxForm] = useState(false);
  const [isSavingRx, setIsSavingRx] = useState(false);

  // Modal state
  const [showAddCustomerModal, setShowAddCustomerModal] = useState(false);
  const [showEditModal, setShowEditModal] = useState(false);

  // Add patient modal state
  const [showAddPatientModal, setShowAddPatientModal] = useState(false);
  const [patientForm, setPatientForm] = useState({ name: '', mobile: '', dateOfBirth: '', relation: 'Self' });
  const [isAddingPatient, setIsAddingPatient] = useState(false);
  // Reverse split (owner ruling 2026-09-04): the add was refused because the
  // number is already someone's OWN account. A decision popup, not a toast.
  const [patientConflict, setPatientConflict] = useState<
    OwnAccountConflict | HouseholdConflict | null
  >(null);

  // Reset page when the search box changes (a type chip resets it in its
  // own click, so the chip and the page change load ONCE, together).
  useEffect(() => {
    setCurrentPage(1);
  }, [searchQuery]);

  // Load customers on mount and when page, type chip or SELECTED STORE
  // changes. user?.activeStoreId is load-bearing — without it, topbar store
  // switch updates AuthContext but the visible customer list stays pinned.
  useEffect(() => {
    loadCustomers();
  }, [currentPage, filterType, user?.activeStoreId]);

  // Only the latest request may fill the list: an older page's answer that
  // lands after a chip/page change must not overwrite it.
  const loadSeq = useRef(0);
  const loadCustomers = async () => {
    const seq = ++loadSeq.current;
    setIsLoading(true);
    setError(null);
    try {
      // The type chip filters on the SERVER, across every page, and the
      // total is the server's count of that filter (audit PR #1427, D52).
      const response = await customerApi.getCustomers({
        storeId: user?.activeStoreId,
        limit: pageSize,
        skip: (currentPage - 1) * pageSize,
        ...(filterType !== 'ALL' ? { customer_type: filterType } : {}),
      });
      if (seq !== loadSeq.current) return;
      const list = response.customers || response || [];
      setCustomers(list);
      setServerTotal(response.pagination?.total ?? list.length);
    } catch {
      if (seq !== loadSeq.current) return;
      setError('Failed to load customers. Please try again.');
      setCustomers([]);
      setServerTotal(0);
    } finally {
      if (seq === loadSeq.current) setIsLoading(false);
    }
  };

  // Load prescriptions when patient is selected
  // The patient whose Rx the panel is showing. An answer (success OR failure)
  // for any other patient is dropped, so a late read for the customer staff
  // just left never lands on -- or arms Retry for -- the one on screen.
  const rxPatientRef = useRef<string | null>(null);
  const loadPrescriptions = useCallback(async (patientId: string) => {
    rxPatientRef.current = patientId;
    setIsLoadingPrescriptions(true);
    setRxLoadFailedFor(null);
    try {
      const response = await prescriptionApi.getPrescriptions(patientId);
      if (rxPatientRef.current !== patientId) return;
      setPrescriptions(response.prescriptions || response || []);
    } catch {
      if (rxPatientRef.current !== patientId) return;
      setPrescriptions([]);
      setRxLoadFailedFor(patientId);
    } finally {
      if (rxPatientRef.current === patientId) setIsLoadingPrescriptions(false);
    }
  }, []);

  // Load purchase history when customer is selected
  const loadPurchaseHistory = useCallback(async (customerId: string) => {
    setIsLoadingHistory(true);
    try {
      // L2-CUST-F01: the cards read the same orders and spend rule as the
      // Purchase History summary and Customer 360 (utils/customerSpend); the
      // list below still shows the latest ten.
      const response = await orderApi.getOrders({ customerId, limit: CUSTOMER_SPEND_ORDER_LIMIT });
      const orders = response.orders || response || [];
      setSpend(summariseCustomerSpend(orders));
      setPurchaseHistory(orders.map((order: { id: string; orderNumber: string; createdAt: string; grandTotal: number; items: unknown[] }) => ({
        id: order.id,
        orderNumber: order.orderNumber,
        date: order.createdAt,
        total: order.grandTotal,
        items: order.items?.length || 0,
      })));
    } catch {
      setPurchaseHistory([]);
      setSpend(null);
    } finally {
      setIsLoadingHistory(false);
    }
  }, []);

  // Load the real loyalty account (engine of record) for the selected customer.
  // Honest empty state on failure: not enrolled / no loyalty engine -> null.
  const loadLoyalty = useCallback(async (customerId: string) => {
    try {
      const resp = await loyaltyApi.getAccount(customerId);
      setLoyaltyAccount(resp.account || null);
    } catch {
      setLoyaltyAccount(null);
    }
  }, []);

  // Filter customers locally.
  // DEFENSIVE: server rows occasionally have null/missing name or phone (data-import
  // residue, legacy customers without a phone, B2B-only entries). Bare
  // `customer.name.toLowerCase()` then crashes the WHOLE list page on the first
  // keystroke — the React error boundary fires and the topbar + sidebar
  // disappear. The owner reported "search bar is useless" because of this. Coerce
  // every field to '' before calling string methods.
  const filteredCustomers = customers.filter(customer => {
    const q = searchQuery.toLowerCase();
    const name = (customer.name || '').toLowerCase();
    const phone = customer.phone || '';
    const email = (customer.email || '').toLowerCase();
    const matchesSearch = !searchQuery ||
      name.includes(q) ||
      phone.includes(searchQuery) ||
      email.includes(q);

    return matchesSearch;
  });

  // The page IS the server's page (type chip applied by the server); only
  // the search box narrows what is on it.
  const paginatedCustomers = filteredCustomers;
  const narrowed = searchQuery !== '';

  const handleSelectCustomer = (customer: Customer) => {
    // API rows come back keyed by customer_id/_id, NOT `id`. Using the raw
    // `customer.id` (undefined) fired GET /loyalty/account/undefined and made
    // getOrders/getPrescriptions drop their filter -> chain-wide data leak that
    // also pulled in foreign Rx rows. Normalise to a real id (same pattern as
    // the search onSelect + Customer360Dashboard) so every loader is scoped.
    const c = customer as any;
    const cid = c.customer_id || c._id || c.id;
    const firstPatient = customer.patients?.[0];
    const pid = firstPatient ? ((firstPatient as any).patient_id || (firstPatient as any).id) : undefined;
    setSelectedCustomer({ ...customer, id: cid } as Customer);
    setSelectedPatient(firstPatient || null);
    setViewMode('detail');
    setLoyaltyAccount(null);
    if (cid) {
      loadPurchaseHistory(cid);
      loadLoyalty(cid);
    }
    setRxLoadFailedFor(null);
    if (pid) {
      loadPrescriptions(pid);
    } else {
      rxPatientRef.current = null;
      setPrescriptions([]);
      setIsLoadingPrescriptions(false);
    }
  };

  const handleSelectPatient = (patient: Patient) => {
    setSelectedPatient(patient);
    // Patient rows are keyed patient_id/_id, not `id` — same normalisation as
    // the customer selection so the Rx fetch is scoped, not chain-wide.
    const pid = (patient as any).patient_id || (patient as any).id || (patient as any)._id;
    setRxLoadFailedFor(null);
    if (pid) loadPrescriptions(pid);
    else { rxPatientRef.current = null; setPrescriptions([]); setIsLoadingPrescriptions(false); }
  };

  const handleBack = () => {
    setSelectedCustomer(null);
    setSelectedPatient(null);
    rxPatientRef.current = null;
    setPrescriptions([]);
    setIsLoadingPrescriptions(false);
    setRxLoadFailedFor(null);
    setPurchaseHistory([]);
    setLoyaltyAccount(null);
    setViewMode('list');
  };

  const formatDate = (dateStr: string) => {
    return new Date(dateStr).toLocaleDateString('en-IN', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
    });
  };

  const formatPower = (value: number | string | null | undefined) => {
    // Rx power fields ship from the backend as STRINGS ("-2.00"), not numbers
    // (see sales.ts mapEye / PrescriptionCreate). The old `value.toFixed(2)`
    // assumed a number and threw "value.toFixed is not a function" on every
    // prescription card -> tripped the app-wide error boundary. Coerce first
    // and guard NaN/empty so a string or junk value can never crash the page.
    if (value === null || value === undefined || value === '') return '-';
    const n = typeof value === 'number' ? value : Number(value);
    if (!Number.isFinite(n)) return '-';
    return n >= 0 ? `+${n.toFixed(2)}` : n.toFixed(2);
  };

  const formatCurrency = (amount: number) => {
    return new Intl.NumberFormat('en-IN', {
      style: 'currency',
      currency: 'INR',
      maximumFractionDigits: 0,
    }).format(amount);
  };

  // Check if user can add customers (role-based)
  const canAddCustomer = hasRole(['SUPERADMIN', 'ADMIN', 'STORE_MANAGER', 'CASHIER', 'SALES_STAFF']);
  // ONE list, shared with the POS tills (owner ruling 2026-09-03: CASHIER and
  // SALES_STAFF get full customer edit, phone and GSTIN included).
  const canEditCustomer = hasRole(CUSTOMER_EDIT_ROLES);

  // Handle creating new customer
  const handleCreateCustomer = async (formData: CustomerFormData) => {
    // Email validation (optional — only check format when given) so bad
    // addresses don't reach the customer record (type="email" alone doesn't
    // validate on a JS-submitted form).
    if (formData.email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(formData.email.trim())) {
      toast.error('Please enter a valid email address');
      return;
    }
    try {
      // ONE shared builder maps the form onto the canonical CustomerCreate
      // payload (same as POS, same as Clinical intake) so the doors can't drift.
      const customerData = buildCustomerCreatePayload(formData);
      await customerApi.createCustomer(customerData as any);
      toast.success('Customer created successfully');
      loadCustomers();
      setShowAddCustomerModal(false);
    } catch (e: any) {
      const detail = getErrorMessage(e, 'Failed to create customer');
      toast.error(typeof detail === 'string' ? detail : 'Failed to create customer');
      // Rethrow so the MODAL sees the refusal: on a 409 whose number belongs to
      // a family member on another account it offers promote / open-existing.
      // Swallowing here (as before) meant that popup could never show on this
      // page.
      throw e;
    }
  };

  // "Copy from customer details" for the Add-Patient modal. The parent
  // customer is `selectedCustomer` (name / phone / email; DOB lives per-patient
  // in this app, so it's copied only if the customer record happens to carry
  // one). Non-destructive by default — confirm before overwriting typed fields.
  const canCopyPatientFromCustomer = hasCopyableCustomerFields(selectedCustomer as any);

  const handleCopyPatientFromCustomer = () => {
    if (!selectedCustomer) return;
    const wouldOverwrite = copyWouldOverwrite(patientForm, selectedCustomer as any);
    const overwrite =
      wouldOverwrite &&
      window.confirm(
        'Some patient fields are already filled. Overwrite them with the customer’s details?'
      );
    setPatientForm(prev => applyCustomerToPatient(prev, selectedCustomer as any, !overwrite));
  };

  // Selecting "Self" prefills from the customer (blanks only — safe, no prompt).
  const handlePatientRelationChange = (relation: string) => {
    setPatientForm(prev => {
      const base = { ...prev, relation };
      if (relation === 'Self' && selectedCustomer) {
        return applyCustomerToPatient(base, selectedCustomer as any, true);
      }
      return base;
    });
  };

  // Handle adding a patient to the selected customer
  const handleAddPatient = async () => {
    if (!selectedCustomer || !patientForm.name.trim()) {
      toast.error('Customer name is required');
      return;
    }
    setIsAddingPatient(true);
    try {
      // Backend PatientCreate expects `mobile`/`dob` (not phone/dateOfBirth) —
      // sending the wrong keys silently dropped the patient's number + DOB.
      await customerApi.addPatient(selectedCustomer.id, {
        name: patientForm.name.trim(),
        mobile: (patientForm.mobile || '').replace(/\D/g, '').slice(-10) || undefined,
        dob: patientForm.dateOfBirth || undefined,
        relation: patientForm.relation || 'Self',
      } as any);
      toast.success('Customer added successfully');
      setShowAddPatientModal(false);
      setPatientForm({ name: '', mobile: '', dateOfBirth: '', relation: 'Self' });
      // Reload the customer to get updated patient list
      const response = await customerApi.getCustomers({ storeId: user?.activeStoreId });
      const allCustomers: Customer[] = response.customers || response || [];
      const updated = allCustomers.find((c: Customer) => c.id === selectedCustomer.id);
      if (updated) {
        setSelectedCustomer(updated);
      }
    } catch (e) {
      // The number is already this person's own account, or already a family
      // member on another household: one person, one record. Offer to open
      // that account instead of a dead-end toast.
      const own = ownAccountConflictFrom(e) ?? householdConflictFrom(e);
      if (own) {
        setPatientConflict(own);
        return;
      }
      toast.error('Failed to add customer');
    } finally {
      setIsAddingPatient(false);
    }
  };

  // Customer List View
  if (viewMode === 'list') {
    return (
      <div className="inv-body">
        {/* Editorial header */}
        <div className="inv-head">
          <div>
            <div className="eyebrow mb-1.5">Customers</div>
            <h1>Every person who walked through.</h1>
            <div className="hint">Unified profiles with patients, Rx history, loyalty tier, and follow-up reminders.</div>
          </div>
          {canAddCustomer && (
            <button
              onClick={() => setShowAddCustomerModal(true)}
              className="btn sm primary"
            >
              <Plus className="w-4 h-4" /> New customer
            </button>
          )}
        </div>

        {/* Search and Filters */}
        <div className="card">
          <div className="flex flex-col tablet:flex-row gap-4">
            <div className="flex-1">
              {/* Account -> member search. The account holder (the `customers`
                  master record) is the parent row; matched family members are
                  shown indented beneath, labelled "Customer" (only the clinical
                  module calls them "Patient"). buildCustomerSearchHits keeps the
                  shared kind/patient discriminator unchanged. */}
              <AutoSearch<CustomerSearchHit>
                fetchResults={async (q, storeId) => {
                  try {
                    const res = await customerApi.getCustomers({ search: q, storeId, limit: 8 });
                    const list = (res as any)?.customers || (res as any) || [];
                    return buildCustomerSearchHits(list, q);
                  } catch {
                    const fallback = customers.filter(c =>
                      c.name?.toLowerCase().includes(q.toLowerCase()) ||
                      c.phone?.includes(q) ||
                      c.email?.toLowerCase().includes(q.toLowerCase())
                    );
                    return buildCustomerSearchHits(fallback, q);
                  }
                }}
                renderItem={(hit) => {
                  const isMember = hit.kind === 'patient';
                  const initial = (hit.displayName || '?').charAt(0).toUpperCase();
                  return (
                    <div className={clsx('flex items-center gap-3', isMember && 'pl-5')}>
                      <div className={clsx(
                        'w-8 h-8 rounded-full flex items-center justify-center text-sm font-bold text-white',
                        isMember ? 'bg-blue-600' : 'bg-bv-red-700'
                      )}>{initial}</div>
                      <div className="flex-1 min-w-0">
                        <p className="text-sm font-medium text-gray-900 truncate">
                          {hit.displayName}
                          <span className={clsx(
                            'ml-2 align-middle text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded',
                            isMember ? 'bg-blue-100 text-blue-700' : 'bg-gray-100 text-gray-600'
                          )}>{isMember ? 'Customer' : 'Account'}</span>
                        </p>
                        <p className="text-xs text-gray-500 truncate">
                          {hit.phone || 'No phone'}
                          {isMember ? ` · under ${hit.accountName}` : (hit.customer?.email ? ` · ${hit.customer.email}` : '')}
                        </p>
                      </div>
                      {!isMember && (
                        <span className="text-[10px] px-2 py-0.5 bg-gray-100 rounded-full text-gray-500">{hit.customer?.customerType || hit.customer?.customer_type || 'B2C'}</span>
                      )}
                    </div>
                  );
                }}
                onSelect={(hit) => {
                  // Selecting an account or a member opens the same Customer 360
                  // detail (account-scoped), with the chosen member pre-selected.
                  handleSelectCustomer(hit.customer as Customer);
                  if (hit.kind === 'patient' && hit.patient) {
                    handleSelectPatient(hit.patient as Patient);
                  }
                }}
                onInputChange={(val) => setSearchQuery(val)}
                getKey={(hit) => hit.key}
                placeholder="Search by name, phone, or email..."
                emptyMessage="No customers found"
              />
            </div>
            <div className="flex gap-2">
              {(['ALL', 'B2C', 'B2B'] as const).map(type => (
                <button
                  key={type}
                  onClick={() => {
                    setFilterType(type);
                    setCurrentPage(1);
                  }}
                  className={clsx(
                    'px-4 py-2 rounded-lg text-sm font-medium transition-colors',
                    filterType === type
                      ? 'bg-bv-red-600 text-white'
                      : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                  )}
                >
                  {type}
                </button>
              ))}
            </div>
          </div>
        </div>

        {/* Error State */}
        {error && (
          <div className="card bg-red-50 border-red-200">
            <div className="flex items-center gap-3 text-red-600">
              <AlertCircle className="w-5 h-5" />
              <p>{error}</p>
              <button onClick={loadCustomers} className="ml-auto text-sm underline">
                Retry
              </button>
            </div>
          </div>
        )}

        {/* Customer List */}
        <div className="card">
          {isLoading ? (
            <div className="flex items-center justify-center py-12">
              <Loader2 className="w-8 h-8 animate-spin text-bv-red-600" />
            </div>
          ) : filteredCustomers.length === 0 ? (
            <div className="text-center py-12 text-gray-500">
              <Users className="w-12 h-12 mx-auto mb-2 opacity-50" />
              <p>
                {searchQuery
                  ? 'No customers found matching your search'
                  : filterType !== 'ALL'
                    ? `No ${filterType} customers`
                    : 'No customers yet'}
              </p>
              {canAddCustomer && !searchQuery && filterType === 'ALL' && (
                <button
                  onClick={() => setShowAddCustomerModal(true)}
                  className="mt-4 text-bv-red-600 hover:text-bv-red-700"
                >
                  Add your first customer
                </button>
              )}
            </div>
          ) : (
            <>
            {/* Account -> member hierarchy. Each `customers` master record is the
                parent ("Account"); its family members render indented beneath it
                and are labelled "Customer" (the clinical module is the only place
                they stay "Patient"). Selecting either opens the same detail view;
                a member is pre-selected when its row is clicked. */}
            <div className="divide-y divide-gray-200">
              {paginatedCustomers.map((customer, idx) => {
                const members = customer.patients || [];
                return (
                <div key={customer.id || idx}>
                <button
                  onClick={() => handleSelectCustomer(customer)}
                  className="w-full flex items-center justify-between p-4 hover:bg-gray-50 transition-colors text-left"
                >
                  <div className="flex items-center gap-4">
                    <div className={clsx(
                      'w-12 h-12 rounded-full flex items-center justify-center',
                      customer.customerType === 'B2B' ? 'bg-blue-100' : 'bg-bv-red-100'
                    )}>
                      {customer.customerType === 'B2B' ? (
                        <Building2 className="w-6 h-6 text-blue-600" />
                      ) : (
                        <User className="w-6 h-6 text-bv-red-600" />
                      )}
                    </div>
                    <div>
                      <p className="font-medium text-gray-900">
                        {customer.name}
                        <span className="ml-2 align-middle text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded bg-gray-100 text-gray-600">Account</span>
                      </p>
                      <div className="flex items-center gap-3 text-sm text-gray-500">
                        <span className="flex items-center gap-1">
                          <Phone className="w-3 h-3" />
                          {customer.phone}
                        </span>
                        {customer.email && (
                          <span className="flex items-center gap-1">
                            <Mail className="w-3 h-3" />
                            {customer.email}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-4">
                    <div className="text-right">
                      <p className="text-sm text-gray-500">
                        {members.length} member{members.length !== 1 ? 's' : ''}
                      </p>
                      {customer.customerType === 'B2B' && customer.gstNumber && (
                        <p className="text-xs text-gray-500">GST: {customer.gstNumber}</p>
                      )}
                    </div>
                    <ChevronRight className="w-5 h-5 text-gray-500" />
                  </div>
                </button>
                {/* Members (Customers), indented beneath their account */}
                {members.map((member, mIdx) => {
                  const memberKey = (member as any).patient_id || (member as any).id || (member as any)._id || mIdx;
                  return (
                    <button
                      key={`m-${memberKey}`}
                      onClick={() => { handleSelectCustomer(customer); handleSelectPatient(member); }}
                      className="w-full flex items-center justify-between py-2.5 pr-4 pl-14 hover:bg-gray-50 transition-colors text-left border-t border-gray-100"
                    >
                      <div className="flex items-center gap-3 min-w-0">
                        <div className="w-8 h-8 rounded-full bg-blue-100 flex items-center justify-center flex-shrink-0">
                          <User className="w-4 h-4 text-blue-600" />
                        </div>
                        <div className="min-w-0">
                          <p className="text-sm font-medium text-gray-900 truncate">
                            {member.name}
                            <span className="ml-2 align-middle text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded bg-blue-100 text-blue-700">Customer</span>
                          </p>
                          <p className="text-xs text-gray-500 truncate">
                            {member.relation || 'Member'}
                            {((member as any).mobile || (member as any).phone) ? ` · ${(member as any).mobile || (member as any).phone}` : ''}
                          </p>
                        </div>
                      </div>
                      <ChevronRight className="w-4 h-4 text-gray-400 flex-shrink-0" />
                    </button>
                  );
                })}
                </div>
                );
              })}
            </div>
            <Pagination
              currentPage={currentPage}
              totalItems={narrowed ? filteredCustomers.length : serverTotal}
              pageSize={pageSize}
              onPageChange={setCurrentPage}
            />
            </>
          )}
        </div>

        {/* Add Customer Modal */}
        <AddCustomerModal
          isOpen={showAddCustomerModal}
          onClose={() => setShowAddCustomerModal(false)}
          onSave={handleCreateCustomer}
        />
      </div>
    );
  }

  // ---- Customer 360 Computed Values ----
  const totalSpend = spend?.totalSpend ?? 0;
  const totalOrders = spend?.orderCount ?? 0;
  const avgOrderValue = spend?.avgOrderValue ?? 0;
  const lastVisit = spend?.lastOrderDate ?? null;
  const customerLifetimeDays = selectedCustomer?.createdAt
    ? Math.floor((Date.now() - new Date(selectedCustomer.createdAt).getTime()) / (1000 * 60 * 60 * 24))
    : 0;

  // Loyalty: values come from the real loyalty engine (loyaltyAccount), not
  // fabricated from rupee spend. null = customer not enrolled -> empty state.
  const loyaltyPoints = loyaltyAccount?.balance_points ?? 0;
  const loyaltyTier = loyaltyAccount
    ? loyaltyAccount.tier.charAt(0) + loyaltyAccount.tier.slice(1).toLowerCase()
    : null;
  const tierColors: Record<string, { bg: string; text: string; border: string }> = {
    Bronze: { bg: 'bg-amber-50', text: 'text-amber-700', border: 'border-amber-300' },
    Silver: { bg: 'bg-gray-100', text: 'text-gray-700', border: 'border-gray-300' },
    Gold: { bg: 'bg-yellow-50', text: 'text-yellow-700', border: 'border-yellow-300' },
    Platinum: { bg: 'bg-blue-50', text: 'text-blue-700', border: 'border-blue-300' },
  };

  // No communication-log API exists yet. This used to render fabricated rows
  // ("Prescription reminder sent" etc.) with now-relative dates so they always
  // looked fresh — removed. Honest empty state until a real comms log lands.
  const communicationLog: {
    id: string;
    date: string;
    type: 'SMS' | 'Visit' | 'WhatsApp' | 'Call' | 'Email';
    message: string;
  }[] = [];
  const commTypeConfig: Record<string, { icon: typeof MessageCircle; color: string; bg: string }> = {
    SMS: { icon: MessageCircle, color: 'text-green-600', bg: 'bg-green-50' },
    WhatsApp: { icon: MessageCircle, color: 'text-green-600', bg: 'bg-green-50' },
    Call: { icon: PhoneCall, color: 'text-blue-600', bg: 'bg-blue-50' },
    Visit: { icon: User, color: 'text-gray-600', bg: 'bg-gray-100' },
    Email: { icon: Mail, color: 'text-blue-600', bg: 'bg-blue-50' },
  };

  // Customer Detail View
  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex items-center gap-4">
        <button
          onClick={handleBack}
          className="p-2 hover:bg-gray-100 rounded-lg transition-colors"
          aria-label="Back to customer list"
          title="Back to customer list"
        >
          <X className="w-5 h-5" />
        </button>
        <div className="flex-1">
          <h1 className="text-2xl font-bold text-gray-900">{selectedCustomer?.name}</h1>
          <p className="text-gray-500">{selectedCustomer?.phone}</p>
        </div>
        {canEditCustomer && (
          <button
            onClick={() => {
              if (selectedCustomer) setShowEditModal(true);
            }}
            className="btn-outline flex items-center gap-2"
          >
            <Edit2 className="w-4 h-4" />
            Edit
          </button>
        )}
        {/* Quick Action Buttons */}
        <div className="flex items-center gap-2">
          <button
            onClick={() => navigate('/customers/recalls')}
            className="p-2 rounded-lg bg-amber-50 text-amber-600 hover:bg-amber-100 transition-colors"
            title="Send Recall"
            aria-label="Send Recall"
          >
            <Bell className="w-4 h-4" />
          </button>
          <button
            onClick={() => navigate('/pos/new')}
            className="p-2 rounded-lg bg-green-50 text-green-600 hover:bg-green-100 transition-colors"
            title="New Order"
            aria-label="New Order"
          >
            <ShoppingCart className="w-4 h-4" />
          </button>
          <button
            onClick={() => navigate('/clinical')}
            className="p-2 rounded-lg bg-blue-50 text-blue-600 hover:bg-blue-100 transition-colors"
            title="Book Eye Test"
            aria-label="Book Eye Test"
          >
            <Eye className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Customer Summary Stats Row */}
      <div className="grid grid-cols-2 tablet:grid-cols-5 gap-4">
        <div className="card text-center">
          <p className="text-xs text-gray-500 uppercase tracking-wide">{CUSTOMER_SPEND_LABEL}</p>
          <p className="text-xl font-bold text-gray-900 mt-1">{formatCurrency(totalSpend)}</p>
          <p className="text-[11px] text-gray-400">{CUSTOMER_SPEND_NOTE}</p>
          {spend?.capped && <p className="text-[11px] text-amber-700">{CUSTOMER_SPEND_CAPPED_NOTE}</p>}
        </div>
        <div className="card text-center">
          <p className="text-xs text-gray-500 uppercase tracking-wide">Total Orders</p>
          <p className="text-xl font-bold text-gray-900 mt-1">{totalOrders}</p>
        </div>
        <div className="card text-center">
          <p className="text-xs text-gray-500 uppercase tracking-wide">Avg Order Value</p>
          <p className="text-xl font-bold text-gray-900 mt-1">{formatCurrency(avgOrderValue)}</p>
        </div>
        <div className="card text-center">
          <p className="text-xs text-gray-500 uppercase tracking-wide">Last Visit</p>
          <p className="text-xl font-bold text-gray-900 mt-1">{lastVisit ? formatDate(lastVisit) : 'N/A'}</p>
        </div>
        <div className="card text-center">
          <p className="text-xs text-gray-500 uppercase tracking-wide">Customer Lifetime</p>
          <p className="text-xl font-bold text-gray-900 mt-1">{customerLifetimeDays} days</p>
        </div>
      </div>

      <div className="grid grid-cols-1 laptop:grid-cols-3 gap-4">
        {/* Customer Info */}
        <div className="card">
          <h2 className="font-semibold text-gray-900 mb-4">Customer Details</h2>
          <div className="space-y-3">
            <div className="flex items-center gap-2 text-sm">
              <Phone className="w-4 h-4 text-gray-500" />
              <span>{selectedCustomer?.phone}</span>
            </div>
            {selectedCustomer?.email && (
              <div className="flex items-center gap-2 text-sm">
                <Mail className="w-4 h-4 text-gray-500" />
                <span>{selectedCustomer.email}</span>
              </div>
            )}
            {(() => {
              const a = resolveAddress(selectedCustomer);
              return a.address ? (
                <div className="flex items-start gap-2 text-sm">
                  <MapPin className="w-4 h-4 text-gray-500 mt-0.5" />
                  <span>
                    {[a.address, a.city, a.state].filter(Boolean).join(', ')}
                    {a.pincode ? ` - ${a.pincode}` : ''}
                  </span>
                </div>
              ) : null;
            })()}
            <div className="flex items-center gap-2 text-sm">
              <Calendar className="w-4 h-4 text-gray-500" />
              <span>Customer since {formatDate(selectedCustomer?.createdAt || '')}</span>
            </div>

            {/* RFM Segment Badge */}
            {(() => {
              const rfmData: CustomerRFMData = {
                customerId: selectedCustomer?.id || '',
                customerName: selectedCustomer?.name || '',
                phone: selectedCustomer?.phone || '',
                lastPurchaseDate: lastVisit,
                totalOrders,
                totalSpend,
                daysSinceLastPurchase: lastVisit
                  ? Math.floor((Date.now() - new Date(lastVisit).getTime()) / (1000 * 60 * 60 * 24))
                  : 999,
              };
              const rfm = calculateRFMScore(rfmData);
              return (
                <div className="mt-3 p-3 rounded-lg border border-current">
                  <div className="flex items-center justify-between mb-1">
                    <span className={`text-sm font-semibold px-2 py-0.5 rounded-full ${rfm.bgColor} ${rfm.color}`}>
                      {rfm.label}
                    </span>
                    <span className="text-xs text-gray-500">
                      R{rfm.recency} F{rfm.frequency} M{rfm.monetary}
                    </span>
                  </div>
                  <p className="text-xs text-gray-600 mt-1">{rfm.action}</p>
                </div>
              );
            })()}

            {/* Loyalty Points — real engine values, honest empty state if not enrolled */}
            {loyaltyTier ? (
              <div className={`mt-3 p-3 rounded-lg border ${(tierColors[loyaltyTier] || tierColors.Bronze).border} ${(tierColors[loyaltyTier] || tierColors.Bronze).bg}`}>
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-1.5">
                    <Award className={`w-4 h-4 ${(tierColors[loyaltyTier] || tierColors.Bronze).text}`} />
                    <span className={`text-sm font-semibold ${(tierColors[loyaltyTier] || tierColors.Bronze).text}`}>{loyaltyTier}</span>
                  </div>
                  <span className={`text-xs font-medium px-2 py-0.5 rounded-full ${(tierColors[loyaltyTier] || tierColors.Bronze).bg} ${(tierColors[loyaltyTier] || tierColors.Bronze).text} border ${(tierColors[loyaltyTier] || tierColors.Bronze).border}`}>
                    {loyaltyPoints.toLocaleString('en-IN')} pts
                  </span>
                </div>
                {loyaltyAccount && (
                  <p className="text-xs text-gray-500 mt-1">
                    {(loyaltyAccount.lifetime_earned ?? 0).toLocaleString('en-IN')} earned · {(loyaltyAccount.lifetime_redeemed ?? 0).toLocaleString('en-IN')} redeemed
                  </p>
                )}
              </div>
            ) : (
              <div className="mt-3 p-3 rounded-lg border border-gray-200 bg-gray-50">
                <div className="flex items-center gap-1.5 text-gray-500">
                  <Award className="w-4 h-4" />
                  <span className="text-sm">Not enrolled in loyalty</span>
                </div>
              </div>
            )}

            {selectedCustomer?.customerType === 'B2B' && selectedCustomer.gstNumber && (
              <div className="flex items-center gap-2 text-sm">
                <Building2 className="w-4 h-4 text-gray-500" />
                <span>GST: {selectedCustomer.gstNumber}</span>
              </div>
            )}
          </div>
        </div>

        {/* Customers (the account's family members). Clinical screens call them
            "Patients"; here in CRM they are "Customers" under the Account. */}
        <div className="card">
          <div className="flex items-center justify-between mb-4">
            <h2 className="font-semibold text-gray-900">Customers</h2>
            {canAddCustomer && (
              <button
                onClick={() => {
                  // Pristine form defaults to relation "Self" (the account
                  // holder) — prefill from the customer on open. Blanks only,
                  // so a half-typed form (if reopened) is never clobbered.
                  if (!patientForm.name.trim() && patientForm.relation === 'Self' && selectedCustomer) {
                    setPatientForm(prev => applyCustomerToPatient(prev, selectedCustomer as any, true));
                  }
                  setShowAddPatientModal(true);
                }}
                className="text-sm text-bv-red-600 hover:text-bv-red-700 flex items-center gap-1"
              >
                <Plus className="w-4 h-4" />
                Add
              </button>
            )}
          </div>
          <div className="space-y-2">
            {selectedCustomer?.patients?.map((patient, pIdx) => {
              // Patient rows are keyed patient_id/_id (not `id`); derive a stable
              // id so the React key is unique and the "selected" highlight is
              // accurate (was undefined===undefined -> every row highlighted).
              const patientKey = (patient as any).patient_id || (patient as any).id || (patient as any)._id;
              const selectedKey = selectedPatient
                ? ((selectedPatient as any).patient_id || (selectedPatient as any).id || (selectedPatient as any)._id)
                : undefined;
              return (
              <button
                key={patientKey || pIdx}
                onClick={() => handleSelectPatient(patient)}
                className={clsx(
                  'w-full p-3 rounded-lg text-left transition-colors',
                  patientKey && selectedKey === patientKey
                    ? 'bg-bv-red-50 border border-bv-red-200'
                    : 'bg-gray-50 hover:bg-gray-100'
                )}
              >
                <p className="font-medium text-gray-900">
                  {patient.name}
                  <span className="ml-2 align-middle text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded bg-blue-100 text-blue-700">Customer</span>
                </p>
                <p className="text-sm text-gray-500">
                  {patient.relation}
                  {patient.dateOfBirth && ` • Born ${formatDate(patient.dateOfBirth)}`}
                </p>
              </button>
              );
            })}
            {(!selectedCustomer?.patients || selectedCustomer.patients.length === 0) && (
              <p className="text-sm text-gray-500 text-center py-4">No customers added</p>
            )}
          </div>
        </div>

        {/* Prescriptions */}
        <div className="card">
          <div className="flex items-center justify-between mb-4">
            <h2 className="font-semibold text-gray-900">
              Prescriptions {selectedPatient && `(${selectedPatient.name})`}
            </h2>
            <button
              onClick={() => {
                if (!selectedPatient) {
                  toast.warning('Select a patient first to add a prescription');
                  return;
                }
                setShowRxForm(true);
              }}
              disabled={!selectedPatient}
              className="text-sm text-bv-red-600 hover:text-bv-red-700 flex items-center gap-1 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <Plus className="w-4 h-4" />
              Add Prescription
            </button>
          </div>
          {selectedPatient ? (
            isLoadingPrescriptions ? (
              <div className="flex items-center justify-center py-8">
                <Loader2 className="w-6 h-6 animate-spin text-bv-red-600" />
              </div>
            ) : rxLoadFailedFor ? (
              <SettingsLoadError
                message="Could not load prescriptions"
                onRetry={() => loadPrescriptions(rxLoadFailedFor)}
              />
            ) : prescriptions.length > 0 ? (
              <div className="space-y-3">
                {prescriptions.map(rx => (
                  <div key={rx.id} className="p-3 bg-gray-50 rounded-lg space-y-3">
                    <PrescriptionQRCode prescription={rx} />
                    <div className="flex items-center justify-between mb-2">
                      <span className="text-sm font-medium">{formatDate(rx.testDate)}</span>
                      <span className="text-xs text-gray-500">by {rx.optometristName || 'Unknown'}</span>
                    </div>
                    <table className="w-full text-xs">
                      <thead>
                        <tr className="text-gray-500">
                          <th className="text-left">Eye</th>
                          <th className="text-center">SPH</th>
                          <th className="text-center">CYL</th>
                          <th className="text-center">AXIS</th>
                          <th className="text-center">PD</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr>
                          <td className="font-medium">R</td>
                          <td className="text-center">{formatPower(rx.rightEye?.sphere)}</td>
                          <td className="text-center">{formatPower(rx.rightEye?.cylinder)}</td>
                          <td className="text-center">{rx.rightEye?.axis || '-'}°</td>
                          <td className="text-center">{rx.rightEye?.pd || '-'}</td>
                        </tr>
                        <tr>
                          <td className="font-medium">L</td>
                          <td className="text-center">{formatPower(rx.leftEye?.sphere)}</td>
                          <td className="text-center">{formatPower(rx.leftEye?.cylinder)}</td>
                          <td className="text-center">{rx.leftEye?.axis || '-'}°</td>
                          <td className="text-center">{rx.leftEye?.pd || '-'}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-sm text-gray-500 text-center py-4">No prescriptions</p>
            )
          ) : (
            <p className="text-sm text-gray-500 text-center py-4">Select a patient to view prescriptions</p>
          )}
        </div>
      </div>

      {/* Purchase History Summary */}
      {selectedCustomer && (
        <div className="card">
          <CustomerPurchaseHistory customerId={selectedCustomer.id} />
        </div>
      )}

      {/* Purchase History Detail */}
      <div className="card">
        <h2 className="font-semibold text-gray-900 mb-4">Purchase History</h2>
        {isLoadingHistory ? (
          <div className="flex items-center justify-center py-8">
            <Loader2 className="w-6 h-6 animate-spin text-bv-red-600" />
          </div>
        ) : purchaseHistory.length > 0 ? (
          <div className="divide-y divide-gray-200">
            {purchaseHistory.slice(0, 10).map(order => (
              <div key={order.id} className="py-3 flex items-center justify-between">
                <div>
                  <p className="font-medium text-gray-900">{order.orderNumber}</p>
                  <p className="text-sm text-gray-500">{formatDate(order.date)} • {order.items} items</p>
                </div>
                <p className="font-bold text-gray-900">{formatCurrency(order.total)}</p>
              </div>
            ))}
          </div>
        ) : (
          <div className="text-center py-8 text-gray-500">
            <FileText className="w-12 h-12 mx-auto mb-2 opacity-50" />
            <p>No purchase history available</p>
          </div>
        )}
      </div>

      {/* Communication Log */}
      <div className="card">
        <h2 className="font-semibold text-gray-900 mb-4">Communication Log</h2>
        <div className="relative">
          {/* Timeline line */}
          <div className="absolute left-4 top-0 bottom-0 w-px bg-gray-200" />
          <div className="space-y-4">
            {communicationLog.length === 0 && (
              <p className="text-sm text-gray-500 pl-12">No communication history recorded yet.</p>
            )}
            {communicationLog.map(entry => {
              const config = commTypeConfig[entry.type];
              const IconComponent = config.icon;
              return (
                <div key={entry.id} className="flex items-start gap-3 relative">
                  <div className={`relative z-10 flex-shrink-0 w-8 h-8 rounded-full ${config.bg} flex items-center justify-center`}>
                    <IconComponent className={`w-4 h-4 ${config.color}`} />
                  </div>
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2">
                      <span className={`text-xs font-medium px-1.5 py-0.5 rounded ${config.bg} ${config.color}`}>
                        {entry.type}
                      </span>
                      <span className="text-xs text-gray-500">{formatDate(entry.date)}</span>
                    </div>
                    <p className="text-sm text-gray-700 mt-0.5">{entry.message}</p>
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* Add Patient Modal */}
      {showAddPatientModal && selectedCustomer && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
          <div className="bg-white rounded-xl shadow-xl max-w-md w-full">
            <div className="p-6">
              <div className="flex items-center justify-between mb-6">
                <h2 className="text-xl font-bold text-gray-900">Add Customer</h2>
                <button onClick={() => setShowAddPatientModal(false)} className="p-2 hover:bg-gray-100 rounded-lg" aria-label="Close" title="Close">
                  <X className="w-5 h-5" />
                </button>
              </div>
              <div className="space-y-4">
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">Customer Name *</label>
                  <input
                    type="text"
                    value={patientForm.name}
                    onChange={e => setPatientForm(f => ({ ...f, name: e.target.value }))}
                    placeholder="Full name"
                    className="input-field"
                  />
                </div>
                <div>
                  <div className="flex items-center justify-between mb-1">
                    <label className="block text-sm font-medium text-gray-700">Relation</label>
                    {canCopyPatientFromCustomer && (
                      <button
                        type="button"
                        onClick={handleCopyPatientFromCustomer}
                        className="text-xs text-bv-red-600 hover:text-bv-red-700 flex items-center gap-1"
                        title="Fill this patient from the customer's details"
                      >
                        <Copy className="w-3.5 h-3.5" />
                        Copy from customer details
                      </button>
                    )}
                  </div>
                  <select
                    value={patientForm.relation}
                    onChange={e => handlePatientRelationChange(e.target.value)}
                    className="input-field"
                    title="Patient's relation to the customer"
                  >
                    {['Self', 'Spouse', 'Child', 'Parent', 'Sibling', 'Other'].map(r => (
                      <option key={r} value={r}>{r}</option>
                    ))}
                  </select>
                  {patientForm.relation === 'Self' && canCopyPatientFromCustomer && (
                    <p className="text-xs text-gray-500 mt-1">
                      This patient is the account holder — details copied from the customer.
                    </p>
                  )}
                </div>
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">Mobile</label>
                  <input
                    type="tel"
                    value={patientForm.mobile}
                    onChange={e => setPatientForm(f => ({ ...f, mobile: e.target.value }))}
                    placeholder="10-digit mobile"
                    className="input-field"
                    maxLength={10}
                  />
                </div>
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">Date of Birth</label>
                  <input
                    type="date"
                    value={patientForm.dateOfBirth}
                    onChange={e => setPatientForm(f => ({ ...f, dateOfBirth: e.target.value }))}
                    className="input-field"
                    title="Patient's date of birth"
                    placeholder="Date of birth"
                  />
                </div>
                <button
                  onClick={handleAddPatient}
                  disabled={isAddingPatient || !patientForm.name.trim()}
                  className="btn-primary w-full flex items-center justify-center gap-2"
                >
                  {isAddingPatient ? (
                    <>
                      <Loader2 className="w-4 h-4 animate-spin" />
                      Adding...
                    </>
                  ) : (
                    'Add Patient'
                  )}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {patientConflict && (
        <FamilyMemberConflictModal
          conflict={patientConflict}
          busy={false}
          onOpenExisting={() => {
            const id = patientConflict.customer_id;
            setPatientConflict(null);
            setShowAddPatientModal(false);
            navigate(`/customers/${id}`);
          }}
          onCancel={() => setPatientConflict(null)}
        />
      )}

      {/* Edit Customer Modal — the ONE shared implementation (also opened
          from the customer card on both POS tills). It prefills itself,
          talks to PUT /customers/{id} and surfaces server refusals verbatim;
          this page only merges the saved fields back into its lists. */}
      {showEditModal && selectedCustomer && (
        <EditCustomerModal
          customer={selectedCustomer as any}
          onClose={() => setShowEditModal(false)}
          onSaved={(fields) => {
            // Merge only the fields that were actually sent — an omitted
            // (undefined) field was not changed on the server.
            const defined = Object.fromEntries(
              Object.entries(fields).filter(([, v]) => v !== undefined),
            );
            const updated = { ...selectedCustomer, ...defined } as Customer;
            setSelectedCustomer(updated);
            setCustomers(prev => prev.map(c => c.id === updated.id ? updated : c));
            toast.success('Customer updated successfully');
          }}
        />
      )}

      {/* Phase 6.13 — Add Prescription modal. Replaces the old "Eye test
          coming soon" stub. Uses the same PrescriptionForm as POS so
          the field shape + validation stay consistent. */}
      {showRxForm && selectedPatient && selectedCustomer && (
        <PrescriptionForm
          onCancel={() => setShowRxForm(false)}
          onSubmit={async (rxData) => {
            if (isSavingRx) return;
            setIsSavingRx(true);
            try {
              // Map form (sph_od/cyl_od style) → backend prescription
              // creation payload. Keys are forwarded as-is; the API
              // layer normalises them.
              await prescriptionApi.createPrescription({
                ...rxData,
                patient_id: selectedPatient.id,
                customer_id: selectedCustomer.id,
                store_id: (selectedCustomer as any).storeId
                  || (selectedCustomer as any).store_id
                  || undefined,
              } as any);
              toast.success('Prescription saved');
              setShowRxForm(false);
              await loadPrescriptions(selectedPatient.id);
            } catch (e) {
              // eslint-disable-next-line no-console
              console.error('[Customers] createPrescription failed:', e);
              const msg = getErrorMessage(e, 'Could not save prescription');
              toast.error(typeof msg === 'string' ? msg : 'Could not save prescription');
            } finally {
              setIsSavingRx(false);
            }
          }}
        />
      )}
    </div>
  );
}

export default CustomersPage;
