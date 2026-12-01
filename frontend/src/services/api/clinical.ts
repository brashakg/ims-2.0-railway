// ============================================================================
// IMS 2.0 - Clinical / Eye Test API
// ============================================================================

import api from './client';

// CLI-11: single Dx code entry on a SOAP exam note.
export interface SoapDxCode {
  code: string;
  description?: string;
  system?: string;
}

// CLI-11: structured SOAP exam note shape sent to/received from the backend.
// All fields are optional; send undefined (or omit the whole block) for a
// refraction-only test — the backend treats absence as "no SOAP note".
export interface SoapNotePayload {
  // Subjective
  chiefComplaint?: string;
  historyPresentIllness?: string;
  ocularHistory?: string;
  systemicHistory?: string;
  familyHistory?: string;
  medications?: string;
  allergies?: string;
  vduUsage?: string;
  // Objective
  vaRightUnaided?: string;
  vaLeftUnaided?: string;
  vaRightAided?: string;
  vaLeftAided?: string;
  vaBinocular?: string;
  iopRight?: number;
  iopLeft?: number;
  colourVision?: string;
  coverTest?: string;
  dominantEye?: 'RIGHT' | 'LEFT';
  pupils?: string;
  ocularMotility?: string;
  slitLampSummary?: string;
  fundusSummary?: string;
  // Assessment
  assessment?: string;
  dxCodes?: SoapDxCode[];
  // Plan
  plan?: string;
  planReferral?: boolean;
  planReferralTo?: string;
  planFollowUp?: boolean;
  planFollowUpWeeks?: number;
  patientInstructions?: string;
}

// C6-B: full optometric-exam findings beyond refraction. Mirrors the backend
// ClinicalFindings model (camelCase aliases). All optional — a refraction-only
// test omits the whole block.
export interface ClinicalFindings {
  vaRightUnaided?: string;
  vaLeftUnaided?: string;
  vaRightAided?: string;
  vaLeftAided?: string;
  vaBinocular?: string;
  iopRight?: number;
  iopLeft?: number;
  chiefComplaint?: string;
  history?: string;
  diagnosis?: string;
  colourVision?: string;
  coverTest?: string;
  dominantEye?: 'RIGHT' | 'LEFT';
  additionalNotes?: string;
}

// ---------------------------------------------------------------------------
// The four exam tabs (lensometer / auto-ref / subjective refraction / slit
// lamp). Mirrors the backend ExamRefraction / AutoRefExam / SlitLampExam models
// in routers/clinical.py.
//
// Every power is a SIGNED STRING, never a number. `parseFloat("+4.00")` is the
// number 4, and `String(4)` is "4" -- the explicit plus a positive power must
// carry is destroyed the moment a value is coerced to a number, and no
// downstream formatter can put it back with certainty. Strings also let a
// deliberate blank stay blank instead of becoming 0.
// ---------------------------------------------------------------------------
export interface ExamEyeReadingPayload {
  sphere?: string | null;
  cylinder?: string | null;
  axis?: string | null;
  add?: string | null;
  /** PER-EYE (monocular) PD in mm. */
  pd?: string | null;
  va?: string | null;
}

export interface AutoRefEyeReadingPayload extends ExamEyeReadingPayload {
  k1?: string | null;
  k1Axis?: string | null;
  k2?: string | null;
  k2Axis?: string | null;
}

export interface ExamRefractionPayload {
  rightEye?: ExamEyeReadingPayload;
  leftEye?: ExamEyeReadingPayload;
  remarks?: string | null;
}

export interface AutoRefPayload {
  rightEye?: AutoRefEyeReadingPayload;
  leftEye?: AutoRefEyeReadingPayload;
  remarks?: string | null;
}

export interface SlitLampEyePayload {
  lids?: string | null;
  conjunctiva?: string | null;
  cornea?: string | null;
  ac?: string | null;
  iris?: string | null;
  pupil?: string | null;
  lens?: string | null;
  fundus?: string | null;
  /** Intra-ocular pressure, mmHg (0-80). */
  iop?: number | null;
}

export interface SlitLampPayload {
  rightEye?: SlitLampEyePayload;
  leftEye?: SlitLampEyePayload;
  remarks?: string | null;
}

// Shape returned by GET /clinical/abuse-detection. Mirrors the backend
// _build_abuse_alerts() output and the AbuseDetection component's renderer.
export interface AbuseAlert {
  id: string;
  type: 'high-redo-rate' | 'exact-copy' | 'suspicious-speed';
  severity: 'warning' | 'critical';
  optometristName: string;
  optometristId: string;
  details: string;
  timestamp: string;
  prescriptionIds?: string[];
  redoRate?: number;
}

// F24 - one converted order in an optometrist's conversion detail row. `amount`
// is null when the caller (OPTOMETRIST) is not permitted to see revenue.
export interface ConversionOrder {
  order_number: string | null;
  amount: number | null;
  days_after_test: number;
}

// F24 - one optometrist's conversion row. Revenue fields are null (present-but-
// null) for OPTOMETRIST callers; the FE conditionally renders the columns.
export interface ConversionRow {
  optometrist_id: string;
  optometrist_name: string;
  tests_completed: number;
  converted_count: number;
  conversion_rate_pct: number;
  avg_days_to_order: number | null;
  unattributed_tests: number;
  revenue_attributed: number | null;
  avg_order_value: number | null;
  orders: ConversionOrder[];
}

export interface ConversionSummary {
  tests_completed: number;
  converted: number;
  conversion_rate_pct: number;
  unattributed_tests: number;
  revenue_attributed: number | null;
}

export interface ConversionDashboard {
  store_summary: ConversionSummary;
  rows: ConversionRow[];
}

// The body of an eye-test write. ONE contract, shared by the first save
// (completeTest) and every later correction (amendTest) -- a second copy would
// be a second place for the exam tabs to be forgotten.
export interface EyeTestWriteBody {
  // SIGNED STRINGS, not numbers. This contract used to be `number | null`,
  // and that type was where the plus sign died: the form holds "+4.00",
  // parseFloat made it 4, the server stored str(4.0) = "4.0", and the lab
  // job-card, the customer's Rx portal and the Customer-360 block all printed
  // a positive power with no sign. The backend field is Optional[str] and
  // float("+4.00") == 4.0, so the signed string round-trips untouched.
  rightEye: {
    sphere: string | null; cylinder: string | null; axis: string | null;
    add?: string | null; pd?: string | null;
    prism?: string | null; base?: string | null; va?: string | null;
  };
  leftEye: {
    sphere: string | null; cylinder: string | null; axis: string | null;
    add?: string | null; pd?: string | null;
    prism?: string | null; base?: string | null; va?: string | null;
  };
  pd?: number;
  // Parity fields mirrored into the prescriptions collection (see
  // clinical.complete_test): single IPD, lens type, next-checkup date.
  ipd?: string;
  lensRecommendation?: string;
  nextCheckup?: string;
  notes?: string;
  // C6-B: optional full-exam findings (VA / IOP / history / diagnosis / ...).
  // Omit entirely for a quick refraction-only test — the backend stores the
  // test exactly as before when this is absent.
  clinicalFindings?: ClinicalFindings;
  // CLI-11: optional structured SOAP exam note (S/O/A/P + Dx codes). Omit
  // entirely for a refraction-only test. Can also be saved/updated after
  // completion via saveSoapNote().
  soapNote?: SoapNotePayload;
  // The four exam tabs. Until 2026-08-24 these had NO field here at all --
  // they were not "dropped", they were unrepresentable, so a lensometer or
  // auto-ref reading could never leave the browser and no validator on any
  // layer ever saw one. Powers travel as SIGNED STRINGS ("+4.00") so the
  // explicit plus survives to the printed card and the lab job-card.
  lensometer?: ExamRefractionPayload;
  autoRef?: AutoRefPayload;
  subjectiveRx?: ExamRefractionPayload;
  slitLamp?: SlitLampPayload;
  // Exam header, also previously dropped.
  examDate?: string;
  optometristName?: string;
  chiefComplaint?: string;
  vduUsage?: string;
  // The exam page: a staff-only note ('' clears, absent leaves alone) and the
  // step "Save & pause" left the exam on.
  internalNote?: string;
  examStep?: string;
}

export const clinicalApi = {
  // Queue management
  getQueue: async (storeId: string) => {
    const response = await api.get('/clinical/queue', { params: { store_id: storeId } });
    return response.data;
  },

  addToQueue: async (data: {
    storeId: string;
    patientName: string;
    customerPhone: string;
    age?: number;
    reason?: string;
    customerId?: string;
    /** The specific family member (patient) under the account being tested, so
     *  the resulting Rx groups under them in Family Rx rather than the holder. */
    patientId?: string;
  }) => {
    const response = await api.post('/clinical/queue', data);
    return response.data;
  },

  updateQueueStatus: async (queueId: string, status: string) => {
    const response = await api.patch(`/clinical/queue/${queueId}/status`, { status });
    return response.data;
  },

  removeFromQueue: async (queueId: string) => {
    const response = await api.delete(`/clinical/queue/${queueId}`);
    return response.data;
  },

  // Eye tests
  getTodayTests: async (storeId: string) => {
    const response = await api.get('/clinical/tests', { params: { store_id: storeId, date: 'today' } });
    return response.data;
  },

  // Eye tests over a date RANGE (server-side). Pass a `range` keyword
  // (today | week | month | all) or explicit `from`/`to` (ISO YYYY-MM-DD).
  // Replaces the old getTodayTests + client-side filtering on Test History, so
  // Week / Month / All-Time actually query older rows. Each COMPLETED test row
  // carries `prescriptionId` (the auto-created Rx) so the Print button can open
  // the A5 card directly.
  getTests: async (
    storeId: string,
    opts?: { range?: 'today' | 'week' | 'month' | 'all'; from?: string; to?: string },
  ) => {
    const params: Record<string, string> = { store_id: storeId };
    if (opts?.from) params.from = opts.from;
    if (opts?.to) params.to = opts.to;
    if (opts?.range && !opts?.from && !opts?.to) params.range = opts.range;
    const response = await api.get('/clinical/tests', { params });
    return response.data;
  },

  getTest: async (testId: string) => {
    const response = await api.get(`/clinical/tests/${testId}`);
    return response.data;
  },

  startTest: async (queueId: string) => {
    const response = await api.post(`/clinical/queue/${queueId}/start-test`);
    return response.data;
  },

  completeTest: async (testId: string, data: EyeTestWriteBody) => {
    const response = await api.post(`/clinical/tests/${testId}/complete`, data);
    return response.data;
  },

  /**
   * Amend an ALREADY-COMPLETED exam -- what the clinic Edit screen saves.
   *
   * Same body as completeTest by design: the Edit screen IS the exam screen, so
   * it sends the same seven tabs. A separate endpoint because POST /complete
   * also flips status, mints the mirrored prescription and fires the
   * sales-floor handover, and refuses outright once a test is completed.
   */
  amendTest: async (testId: string, data: EyeTestWriteBody) => {
    const response = await api.put(`/clinical/tests/${testId}/exam`, data);
    return response.data;
  },
  // F50: send a COMPLETED test's Rx to the sales floor as an in-app handover.
  // Mints a CLINICAL_RX handoff (8h TTL) + an in-app bell per recipient. NO
  // outbound message. Recommendations are free-text (max 5 rows). Behind a
  // per-store feature flag (403 when off; 422 if the test is not COMPLETED).
  sendToFloor: async (
    testId: string,
    body: {
      productRecommendations?: {
        category?: string;
        brandPreference?: string;
        notes?: string;
      }[];
      clinicalSummary?: string;
    },
  ): Promise<{ handoff_id: string; recipient_count: number; already_sent: boolean }> => {
    const response = await api.post(`/clinical/tests/${testId}/send-to-floor`, {
      productRecommendations: body.productRecommendations ?? [],
      clinicalSummary: body.clinicalSummary ?? null,
    });
    return response.data;
  },

  // CLI-11: retrieve the structured SOAP exam note for a completed test.
  // Returns { soapNote: {...} } or { soapNote: null } for refraction-only tests.
  getSoapNote: async (testId: string) => {
    const response = await api.get(`/clinical/tests/${testId}/soap-note`);
    return response.data as { soapNote: SoapNotePayload | null };
  },

  // CLI-11: save (or replace) the structured SOAP exam note for a test.
  // Allows post-completion charting without re-opening the test completion flow.
  saveSoapNote: async (testId: string, note: SoapNotePayload) => {
    const response = await api.post(`/clinical/tests/${testId}/soap-note`, note);
    return response.data;
  },

  // Prescription printout (A5 card) — returns a self-contained HTML string.
  // Fetched through the authenticated client (not window.open(url)) so the
  // Bearer token is attached; the caller writes the HTML into a new window.
  // Mirrors payrollApi.getPayslipHtml.
  getPrescriptionPrintHtml: async (prescriptionId: string): Promise<string> => {
    const response = await api.get(`/clinical/prescriptions/${prescriptionId}/print`, {
      responseType: 'text',
    });
    return response.data as string;
  },

  // Redo tracking (lens remake / re-dispense) — gated server-side to optometry
  // + manager roles.
  // F-1430-R: the press's Idempotency-Key makes a resend of the same press
  // store one redo (the server answers the stored one again).
  recordRedo: async (prescriptionId: string, reason: string, idempotencyKey?: string) => {
    const response = await api.post(
      `/clinical/prescriptions/${prescriptionId}/redo`,
      { reason },
      idempotencyKey ? { headers: { 'Idempotency-Key': idempotencyKey } } : undefined,
    );
    return response.data;
  },

  getRedos: async (prescriptionId: string) => {
    const response = await api.get(`/clinical/prescriptions/${prescriptionId}/redos`);
    return response.data;
  },

  // Clinical abuse / fraud-signal detection (management view). Server-gated to
  // STORE_MANAGER / AREA_MANAGER / ADMIN / SUPERADMIN. Returns the alert list
  // computed over the last `days` for the given store.
  getAbuseAlerts: async (storeId?: string, days = 30) => {
    const params: Record<string, string | number> = { days };
    if (storeId) params.store_id = storeId;
    const response = await api.get('/clinical/abuse-detection', { params });
    return response.data as { alerts: AbuseAlert[]; generated_at: string };
  },

  // F24 - optometrist -> retail conversion dashboard. Server role-strips the
  // revenue figures for OPTOMETRIST callers (returned as null) and limits an
  // optometrist to their own row. `storeId` is honoured only for managers.
  getConversionDashboard: async (params: {
    fromDate: string;   // YYYY-MM-DD
    toDate: string;
    storeId?: string;
    conversionWindowDays?: number;
  }) => {
    const q: Record<string, string | number> = {
      from_date: params.fromDate,
      to_date: params.toDate,
    };
    if (params.storeId) q.store_id = params.storeId;
    if (params.conversionWindowDays) q.conversion_window_days = params.conversionWindowDays;
    const response = await api.get('/clinical/conversion-dashboard', { params: q });
    return response.data as ConversionDashboard;
  },
};
