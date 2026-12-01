// ============================================================================
// IMS 2.0 - Test History Page
// ============================================================================
// View all completed eye tests with search and filters

import { useState, useEffect } from 'react';
import {
  Eye,
  Search,
  User,
  FileText,
  RefreshCw,
  Loader2,
  AlertCircle,
  Stethoscope,
  ChevronDown,
  ChevronUp,
  RotateCcw,
} from 'lucide-react';
import { clinicalApi } from '../../services/api';
import type { SoapNotePayload } from '../../services/api/clinical';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { readEyePower } from '../../utils/rxEye';
import { getErrorMessage, getErrorStatus } from '../../utils/errorHandler';

interface CompletedTest {
  id: string;
  patientName: string;
  customerPhone: string;
  completedAt: string;
  // The Rx auto-created on completion (looked up server-side by eye_test_id).
  // Drives the "Print" button -> A5 Rx card. Absent for legacy/not-yet-created.
  prescriptionId?: string;
  rightEye: {
    sphere: number | null;
    cylinder: number | null;
    axis: number | null;
    add: number | null;
  };
  leftEye: {
    sphere: number | null;
    cylinder: number | null;
    axis: number | null;
    add: number | null;
  };
  pd?: number;
  notes?: string;
}

export function TestHistoryPage() {
  const { user } = useAuth();
  const toast = useToast();

  const [tests, setTests] = useState<CompletedTest[]>([]);
  const [searchQuery, setSearchQuery] = useState('');
  const [dateFilter, setDateFilter] = useState<'today' | 'week' | 'month' | 'all'>('all');
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedTest, setSelectedTest] = useState<CompletedTest | null>(null);
  // CLI-11: SOAP note for the selected test (loaded on demand).
  const [soapNote, setSoapNote] = useState<SoapNotePayload | null>(null);
  const [soapNoteLoading, setSoapNoteLoading] = useState(false);
  const [showSoap, setShowSoap] = useState(false);

  // user?.activeStoreId in deps so topbar store-switch triggers re-fetch
  // (loadTests reads user.activeStoreId for the per-store eye-test list).
  useEffect(() => {
    loadTests();
  }, [dateFilter, user?.activeStoreId]);

  const loadTests = async () => {
    setIsLoading(true);
    setError(null);
    try {
      // Query the date window on the SERVER (range keyword), instead of pulling
      // only today's tests and filtering Week / Month / All-Time in the browser.
      const response = await clinicalApi.getTests(user?.activeStoreId || '', {
        range: dateFilter,
      });
      const testsData = response?.tests || response || [];
      const allTests = Array.isArray(testsData) ? testsData : [];
      setTests(allTests);
    } catch {
      setError('Failed to load test history');
      setTests([]);
    } finally {
      setIsLoading(false);
    }
  };

  const filteredTests = tests.filter(test => {
    const matchesSearch = !searchQuery ||
      test.patientName?.toLowerCase().includes(searchQuery.toLowerCase()) ||
      test.customerPhone?.includes(searchQuery);
    return matchesSearch;
  });

  // Print the A5 Rx card for a completed test, via the prescription that was
  // auto-created on completion (prescriptionId surfaced by GET /clinical/tests).
  // Fetched through the authenticated client (window.open(url) would not carry
  // the Bearer token), then written into a blank window which self-prints —
  // mirrors PrescriptionsPage's Print Rx (A5) flow.
  const handlePrint = async (test: CompletedTest) => {
    const rxId = test.prescriptionId;
    if (!rxId) {
      toast.error(
        'No prescription is linked to this test yet, so there is nothing to print.',
      );
      return;
    }
    try {
      const html = await clinicalApi.getPrescriptionPrintHtml(rxId);
      const w = window.open('', '_blank');
      if (w) {
        w.document.write(html);
        w.document.close();
        w.focus();
      } else {
        toast.error('Pop-up blocked. Please allow pop-ups to print.');
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to print prescription.');
    }
  };

  // Flag a redo (lens remake / re-dispense) against the Rx behind this test.
  // Prompts for a reason; server gates this to optometry + manager roles.
  //
  // Re-homed here from the DELETED standalone /prescriptions page (Wave 2 door
  // consolidation) — this was the ONLY caller of clinicalApi.recordRedo, and
  // redo records feed clinical abuse detection, so the door must stay open.
  // A remake is flagged when the customer comes back, and staff find that
  // visit by name right on this page.
  const handleMarkRedo = async (test: CompletedTest) => {
    const rxId = test.prescriptionId;
    if (!rxId) {
      toast.error('No prescription is linked to this test, so a redo cannot be recorded.');
      return;
    }
    // F-1430-R (D147): a press whose answer never came (5xx / network) is kept
    // with its Idempotency-Key and reason. The next press on this Rx resends
    // THAT press (same key, same reason), so the server stores one redo even
    // when the first one did land; only a definite answer drops it.
    const slot = `ims.rxRedoPending.${rxId}`;
    let kept: { key: string; reason: string } | null = null;
    try {
      kept = JSON.parse(sessionStorage.getItem(slot) || 'null');
    } catch {
      kept = null;
    }
    let reason: string;
    let key: string;
    if (kept?.key && kept.reason) {
      if (!window.confirm(
        `An earlier redo for this prescription was not confirmed (reason: ${kept.reason}). ` +
        'Send that same redo again? It will not be recorded twice.',
      )) return;
      reason = kept.reason;
      key = kept.key;
    } else {
      const typed = window.prompt('Reason for redo (e.g. wrong axis, coating defect):');
      if (typed === null) return; // user cancelled
      if (!typed.trim()) {
        toast.error('A reason is required to mark a redo.');
        return;
      }
      reason = typed.trim();
      key = typeof crypto !== 'undefined' && 'randomUUID' in crypto
        ? crypto.randomUUID() : `redo-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    }
    try {
      const res = await clinicalApi.recordRedo(rxId, reason, key);
      try { sessionStorage.removeItem(slot); } catch { /* storage unavailable */ }
      toast.success(res?.replayed ? 'Redo already recorded.' : 'Redo recorded.');
    } catch (e) {
      const status = getErrorStatus(e);
      if (status !== undefined && status < 500) {
        // A definite answer: nothing more can land under this key.
        try { sessionStorage.removeItem(slot); } catch { /* storage unavailable */ }
      } else {
        try { sessionStorage.setItem(slot, JSON.stringify({ key, reason })); } catch { /* storage unavailable */ }
      }
      toast.error(getErrorMessage(e, 'Failed to record redo.'));
    }
  };

  const formatDate = (dateStr: string) => {
    return new Date(dateStr).toLocaleDateString('en-IN', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
    });
  };

  const formatTime = (dateStr: string) => {
    return new Date(dateStr).toLocaleTimeString('en-IN', {
      hour: '2-digit',
      minute: '2-digit',
    });
  };

  const formatPower = (value: number | null) => {
    if (value === null || value === undefined) return '-';
    return value >= 0 ? `+${value.toFixed(2)}` : value.toFixed(2);
  };

  // CLI-11: load the SOAP note for a test on-demand when the detail modal opens.
  const handleSelectTest = async (test: CompletedTest) => {
    setSelectedTest(test);
    setSoapNote(null);
    setShowSoap(false);
    if (!test.id) return;
    setSoapNoteLoading(true);
    try {
      const result = await clinicalApi.getSoapNote(test.id);
      setSoapNote(result.soapNote);
    } catch {
      // Fail-soft: a missing SOAP note is fine (refraction-only test).
      setSoapNote(null);
    } finally {
      setSoapNoteLoading(false);
    }
  };

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Test History</h1>
          <p className="text-gray-500">View all completed eye tests</p>
        </div>
        <button
          onClick={loadTests}
          disabled={isLoading}
          className="btn-outline flex items-center gap-2"
        >
          {isLoading ? (
            <Loader2 className="w-4 h-4 animate-spin" />
          ) : (
            <RefreshCw className="w-4 h-4" />
          )}
          Refresh
        </button>
      </div>

      {/* Search and Filters */}
      <div className="card">
        <div className="flex flex-col tablet:flex-row gap-4">
          <div className="relative flex-1">
            <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-5 h-5 text-gray-500" />
            <input
              type="text"
              value={searchQuery}
              onChange={e => setSearchQuery(e.target.value)}
              className="input-field pl-10"
              placeholder="Search by patient name or phone..."
              list="test-search-suggestions"
            />
            {searchQuery.length >= 1 && (
              <datalist id="test-search-suggestions">
                {tests.filter(t =>
                  t.patientName?.toLowerCase().includes(searchQuery.toLowerCase()) ||
                  t.customerPhone?.includes(searchQuery)
                ).slice(0, 8).map((t: any, i: number) => (
                  <option key={t.id || i} value={t.patientName}>{t.customerPhone} · {t.completedAt ? new Date(t.completedAt).toLocaleDateString('en-IN') : ''}</option>
                ))}
              </datalist>
            )}
          </div>
          <select
            value={dateFilter}
            onChange={e => setDateFilter(e.target.value as 'today' | 'week' | 'month' | 'all')}
            className="input-field"
            title="Filter by date range"
            aria-label="Filter by date range"
          >
            <option value="today">Today</option>
            <option value="week">This Week</option>
            <option value="month">This Month</option>
            <option value="all">All Time</option>
          </select>
        </div>
      </div>

      {/* Error State */}
      {error && (
        <div className="card bg-red-50 border-red-200">
          <div className="flex items-center gap-3 text-red-600">
            <AlertCircle className="w-5 h-5" />
            <p>{error}</p>
            <button onClick={loadTests} className="ml-auto text-sm underline">
              Retry
            </button>
          </div>
        </div>
      )}

      {/* Tests List */}
      <div className="card overflow-hidden">
        {isLoading ? (
          <div className="flex items-center justify-center py-12">
            <Loader2 className="w-8 h-8 animate-spin text-teal-600" />
          </div>
        ) : filteredTests.length === 0 ? (
          <div className="text-center py-12 text-gray-500">
            <Eye className="w-12 h-12 mx-auto mb-2 opacity-50" />
            <p>{searchQuery ? 'No tests found matching your search' : 'No tests found'}</p>
          </div>
        ) : (
          <div className="divide-y divide-gray-200">
            {filteredTests.map(test => (
              <div
                key={test.id}
                className="p-4 hover:bg-gray-50 transition-colors cursor-pointer"
                onClick={() => handleSelectTest(test)}
              >
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-4">
                    <div className="w-10 h-10 bg-teal-100 rounded-full flex items-center justify-center">
                      <User className="w-5 h-5 text-teal-600" />
                    </div>
                    <div>
                      <p className="font-medium text-gray-900">{test.patientName}</p>
                      <p className="text-sm text-gray-500">
                        {formatDate(test.completedAt)} at {formatTime(test.completedAt)}
                      </p>
                    </div>
                  </div>

                  {/* Quick Rx Preview */}
                  <div className="text-sm text-right">
                    <p className="text-gray-600">
                      <span className="font-medium">R:</span> {formatPower(readEyePower(test, 'right', 'sphere'))} /{' '}
                      {formatPower(readEyePower(test, 'right', 'cylinder'))}
                    </p>
                    <p className="text-gray-600">
                      <span className="font-medium">L:</span> {formatPower(readEyePower(test, 'left', 'sphere'))} /{' '}
                      {formatPower(readEyePower(test, 'left', 'cylinder'))}
                    </p>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Test Detail Modal */}
      {selectedTest && (
        <div className="scrim modal-overlay">
          <div className="dialog modal max-w-2xl w-full max-h-[90dvh] overflow-y-auto">
            <div className="p-6">
              <div className="flex items-center justify-between mb-6">
                <h2 className="text-xl font-bold text-gray-900">Prescription Details</h2>
                <button
                  onClick={() => setSelectedTest(null)}
                  className="p-2 hover:bg-gray-100 rounded-lg"
                >
                  ×
                </button>
              </div>

              <div className="space-y-6">
                {/* Patient Info */}
                <div>
                  <h3 className="font-medium text-gray-900 mb-2">Patient Information</h3>
                  <div className="bg-gray-50 rounded-lg p-4 space-y-2">
                    <div className="flex justify-between">
                      <span className="text-gray-600">Name:</span>
                      <span className="font-medium">{selectedTest.patientName}</span>
                    </div>
                    <div className="flex justify-between">
                      <span className="text-gray-600">Phone:</span>
                      <span className="font-medium">{selectedTest.customerPhone}</span>
                    </div>
                    <div className="flex justify-between">
                      <span className="text-gray-600">Test Date:</span>
                      <span className="font-medium">
                        {formatDate(selectedTest.completedAt)} at {formatTime(selectedTest.completedAt)}
                      </span>
                    </div>
                  </div>
                </div>

                {/* Prescription */}
                <div>
                  <h3 className="font-medium text-gray-900 mb-2">Prescription</h3>
                  <div className="overflow-x-auto">
                    <table className="w-full border-collapse">
                      <thead>
                        <tr className="bg-gray-100">
                          <th className="border border-gray-200 px-4 py-2 text-left">Eye</th>
                          <th className="border border-gray-200 px-4 py-2 text-center">SPH</th>
                          <th className="border border-gray-200 px-4 py-2 text-center">CYL</th>
                          <th className="border border-gray-200 px-4 py-2 text-center">AXIS</th>
                          <th className="border border-gray-200 px-4 py-2 text-center">ADD</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr>
                          <td className="border border-gray-200 px-4 py-2 font-medium">Right (OD)</td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {formatPower(readEyePower(selectedTest, 'right', 'sphere'))}
                          </td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {formatPower(readEyePower(selectedTest, 'right', 'cylinder'))}
                          </td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {readEyePower(selectedTest, 'right', 'axis') ?? '-'}
                          </td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {formatPower(readEyePower(selectedTest, 'right', 'add'))}
                          </td>
                        </tr>
                        <tr>
                          <td className="border border-gray-200 px-4 py-2 font-medium">Left (OS)</td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {formatPower(readEyePower(selectedTest, 'left', 'sphere'))}
                          </td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {formatPower(readEyePower(selectedTest, 'left', 'cylinder'))}
                          </td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {readEyePower(selectedTest, 'left', 'axis') ?? '-'}
                          </td>
                          <td className="border border-gray-200 px-4 py-2 text-center">
                            {formatPower(readEyePower(selectedTest, 'left', 'add'))}
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                  {selectedTest.pd && (
                    <div className="mt-4 bg-gray-50 rounded-lg p-3">
                      <span className="text-gray-600">PD (Pupillary Distance):</span>{' '}
                      <span className="font-medium">{selectedTest.pd} mm</span>
                    </div>
                  )}
                </div>

                {/* Notes */}
                {selectedTest.notes && (
                  <div>
                    <h3 className="font-medium text-gray-900 mb-2">Notes</h3>
                    <div className="bg-gray-50 rounded-lg p-4">
                      <p className="text-gray-700">{selectedTest.notes}</p>
                    </div>
                  </div>
                )}

                {/* CLI-11: SOAP exam note (collapsible) */}
                <div className="border border-gray-200 rounded-lg overflow-hidden">
                  <button
                    type="button"
                    onClick={() => setShowSoap(v => !v)}
                    className="w-full flex items-center justify-between px-4 py-3 bg-gray-50 hover:bg-gray-100 transition-colors text-left"
                  >
                    <span className="flex items-center gap-2 font-medium text-gray-800">
                      <Stethoscope className="w-4 h-4 text-teal-600" />
                      SOAP Exam Note
                      {soapNote && (
                        <span className="text-xs bg-teal-100 text-teal-700 px-2 py-0.5 rounded-full">
                          Recorded
                        </span>
                      )}
                    </span>
                    {soapNoteLoading ? (
                      <Loader2 className="w-4 h-4 animate-spin text-gray-400" />
                    ) : showSoap ? (
                      <ChevronUp className="w-4 h-4 text-gray-400" />
                    ) : (
                      <ChevronDown className="w-4 h-4 text-gray-400" />
                    )}
                  </button>

                  {showSoap && (
                    <div className="p-4 text-sm space-y-4">
                      {!soapNote ? (
                        <p className="text-gray-400 italic text-center py-4">
                          No SOAP note was recorded for this test.
                        </p>
                      ) : (
                        <>
                          {/* S: Subjective */}
                          {(soapNote.chiefComplaint || soapNote.historyPresentIllness || soapNote.ocularHistory || soapNote.systemicHistory) && (
                            <div>
                              <h4 className="font-semibold text-gray-700 mb-2 uppercase tracking-wide text-xs">S — Subjective</h4>
                              <div className="space-y-1 text-gray-700">
                                {soapNote.chiefComplaint && <p><span className="text-gray-500">CC:</span> {soapNote.chiefComplaint}</p>}
                                {soapNote.historyPresentIllness && <p><span className="text-gray-500">HPI:</span> {soapNote.historyPresentIllness}</p>}
                                {soapNote.ocularHistory && <p><span className="text-gray-500">Ocular Hx:</span> {soapNote.ocularHistory}</p>}
                                {soapNote.systemicHistory && <p><span className="text-gray-500">Systemic Hx:</span> {soapNote.systemicHistory}</p>}
                                {soapNote.familyHistory && <p><span className="text-gray-500">Family Hx:</span> {soapNote.familyHistory}</p>}
                                {soapNote.medications && <p><span className="text-gray-500">Medications:</span> {soapNote.medications}</p>}
                              </div>
                            </div>
                          )}

                          {/* O: Objective */}
                          {(soapNote.vaRightUnaided || soapNote.iopRight || soapNote.colourVision || soapNote.coverTest || soapNote.slitLampSummary) && (
                            <div>
                              <h4 className="font-semibold text-gray-700 mb-2 uppercase tracking-wide text-xs">O — Objective</h4>
                              <div className="space-y-1 text-gray-700">
                                {(soapNote.vaRightUnaided || soapNote.vaLeftUnaided) && (
                                  <p><span className="text-gray-500">VA (unaided):</span> R {soapNote.vaRightUnaided || '—'} / L {soapNote.vaLeftUnaided || '—'}</p>
                                )}
                                {(soapNote.vaRightAided || soapNote.vaLeftAided) && (
                                  <p><span className="text-gray-500">VA (aided):</span> R {soapNote.vaRightAided || '—'} / L {soapNote.vaLeftAided || '—'}</p>
                                )}
                                {(soapNote.iopRight || soapNote.iopLeft) && (
                                  <p><span className="text-gray-500">IOP:</span> R {soapNote.iopRight ?? '—'} / L {soapNote.iopLeft ?? '—'} mmHg</p>
                                )}
                                {soapNote.colourVision && <p><span className="text-gray-500">Colour vision:</span> {soapNote.colourVision}</p>}
                                {soapNote.coverTest && <p><span className="text-gray-500">Cover test:</span> {soapNote.coverTest}</p>}
                                {soapNote.pupils && <p><span className="text-gray-500">Pupils:</span> {soapNote.pupils}</p>}
                                {soapNote.slitLampSummary && <p><span className="text-gray-500">Slit lamp:</span> {soapNote.slitLampSummary}</p>}
                                {soapNote.fundusSummary && <p><span className="text-gray-500">Fundus:</span> {soapNote.fundusSummary}</p>}
                              </div>
                            </div>
                          )}

                          {/* A: Assessment */}
                          {(soapNote.assessment || (soapNote.dxCodes && soapNote.dxCodes.length > 0)) && (
                            <div>
                              <h4 className="font-semibold text-gray-700 mb-2 uppercase tracking-wide text-xs">A — Assessment</h4>
                              {soapNote.assessment && <p className="text-gray-700 mb-2">{soapNote.assessment}</p>}
                              {soapNote.dxCodes && soapNote.dxCodes.length > 0 && (
                                <div className="flex flex-wrap gap-1.5">
                                  {soapNote.dxCodes.map((dx, i) => (
                                    <span key={i} className="inline-flex items-center gap-1 px-2 py-0.5 bg-teal-50 text-teal-800 border border-teal-200 rounded text-xs font-mono">
                                      {dx.code}
                                      {dx.description && <span className="font-sans font-normal text-teal-600">— {dx.description}</span>}
                                    </span>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}

                          {/* P: Plan */}
                          {(soapNote.plan || soapNote.planReferral || soapNote.planFollowUp || soapNote.patientInstructions) && (
                            <div>
                              <h4 className="font-semibold text-gray-700 mb-2 uppercase tracking-wide text-xs">P — Plan</h4>
                              <div className="space-y-1 text-gray-700">
                                {soapNote.plan && <p>{soapNote.plan}</p>}
                                {soapNote.planReferral && <p className="text-orange-700">Referred to: {soapNote.planReferralTo || 'specialist'}</p>}
                                {soapNote.planFollowUp && (
                                  <p>Follow-up: {soapNote.planFollowUpWeeks ? `in ${soapNote.planFollowUpWeeks} weeks` : 'required'}</p>
                                )}
                                {soapNote.patientInstructions && (
                                  <p><span className="text-gray-500">Patient instructions:</span> {soapNote.patientInstructions}</p>
                                )}
                              </div>
                            </div>
                          )}
                        </>
                      )}
                    </div>
                  )}
                </div>

                <div className="flex gap-2">
                  <button
                    onClick={() => handlePrint(selectedTest)}
                    className="btn-primary flex-1 flex items-center justify-center"
                  >
                    <FileText className="w-4 h-4 mr-2" />
                    Print Prescription
                  </button>
                  <button
                    onClick={() => handleMarkRedo(selectedTest)}
                    className="btn-outline flex items-center justify-center"
                  >
                    <RotateCcw className="w-4 h-4 mr-2" />
                    Mark redo
                  </button>
                  <button
                    onClick={() => setSelectedTest(null)}
                    className="btn-outline"
                  >
                    Close
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default TestHistoryPage;
