// ============================================================================
// IMS 2.0 - Eye Test Types & Constants
// ============================================================================

import { Eye, Glasses, Camera, FileText, Upload, Stethoscope } from 'lucide-react';
// Types
export interface PatientInfo {
  id: string;
  name: string;
  phone: string;
  age?: number;
  customerId: string;
}

// Form Data Types
export interface PowerReading {
  sphere: string;
  cylinder: string;
  axis: string;
  add: string;
  pd: string;
  va: string;
}

export interface LensometerData {
  rightEye: PowerReading;
  leftEye: PowerReading;
  remarks: string;
}

export interface SlitLampEye {
  lids: string;
  conjunctiva: string;
  cornea: string;
  ac: string;
  iris: string;
  pupil: string;
  lens: string;
  fundus: string;
  iop: string;
}

export interface SlitLampData {
  rightEye: SlitLampEye;
  leftEye: SlitLampEye;
  remarks: string;
}

export interface AutoRefEye extends PowerReading {
  k1: string;
  k1Axis: string;
  k2: string;
  k2Axis: string;
}

export interface AutoRefData {
  rightEye: AutoRefEye;
  leftEye: AutoRefEye;
  remarks: string;
}

export interface SubjectiveRxData {
  rightEye: PowerReading;
  leftEye: PowerReading;
  remarks: string;
}

export interface FinalRxEye extends PowerReading {
  prism: string;
  base: string;
}

export interface FinalRxData {
  rightEye: FinalRxEye;
  leftEye: FinalRxEye;
  rightAdd: string;
  leftAdd: string;
  ipd: string;
  lensType: string;
  nextCheckup: string;
  remarks: string;
}

// C6-B: full optometric-exam findings beyond refraction. INTERNAL ONLY — these
// are stored on the test record (clinical_findings) but deliberately NOT printed
// on the customer's Rx card. All optional; a refraction-only test leaves them
// blank. Field names match the backend ClinicalFindings camelCase aliases.
export interface ClinicalFindingsData {
  iopRight: string;        // intra-ocular pressure (eye pressure), mmHg
  iopLeft: string;
  diagnosis: string;
  colourVision: string;    // e.g. "Normal", "Ishihara 14/14"
  coverTest: string;       // squint / phoria check
  dominantEye: '' | 'RIGHT' | 'LEFT';
}

export interface UploadedFile {
  id: string;
  name: string;
  type: string;
  size: number;
  url?: string;
}

export interface EyeTestData {
  patientId: string;
  examDate: string;
  optometristName: string;
  chiefComplaint: string;
  vduUsage: string;
  lensometer: LensometerData;
  slitLamp: SlitLampData;
  autoRef: AutoRefData;
  subjectiveRx: SubjectiveRxData;
  finalRx: FinalRxData;
  // C6-B internal-only exam findings (IOP / diagnosis / colour vision / cover
  // test / dominant eye). Optional — blank for a refraction-only test.
  clinicalFindings: ClinicalFindingsData;
  // CLI-11: structured SOAP exam note. Optional — blank for a refraction-only
  // test. Submitted as soapNote to the backend; can also be saved/updated via
  // the standalone POST /tests/{id}/soap-note endpoint.
  soapNote: SoapNoteData;
  uploads: UploadedFile[];
  // STAFF-ONLY. Stored on the eye-test document and nowhere else -- never on
  // the Rx card print, the invoice, the customer portal or a WhatsApp send
  // (all of which read the mirrored prescription, which never carries it).
  internalNote?: string;
  // The examination step the optometrist is on, persisted by "Save & pause"
  // so "Continue" from the queue reopens the exam where it was left.
  examStep?: ExamStepId;
}

// CLI-11: Structured SOAP exam note types.
// Each section is a flat set of optional strings/booleans; Dx codes are a
// separate list. All fields mirror the backend SoapNote Pydantic model
// (camelCase aliases).

export interface SoapDxCodeData {
  code: string;
  description: string;
  system: string;  // "ICD-10" by default
}

export interface SoapNoteData {
  // Subjective
  chiefComplaint: string;
  historyPresentIllness: string;
  ocularHistory: string;
  systemicHistory: string;
  familyHistory: string;
  medications: string;
  allergies: string;
  vduUsage: string;
  // Objective
  vaRightUnaided: string;
  vaLeftUnaided: string;
  vaRightAided: string;
  vaLeftAided: string;
  vaBinocular: string;
  iopRight: string;
  iopLeft: string;
  colourVision: string;
  coverTest: string;
  dominantEye: '' | 'RIGHT' | 'LEFT';
  pupils: string;
  ocularMotility: string;
  slitLampSummary: string;
  fundusSummary: string;
  // Assessment
  assessment: string;
  dxCodes: SoapDxCodeData[];
  // Plan
  plan: string;
  planReferral: boolean;
  planReferralTo: string;
  planFollowUp: boolean;
  planFollowUpWeeks: number | undefined;
  patientInstructions: string;
}

export const createEmptySoapNote = (): SoapNoteData => ({
  chiefComplaint: '',
  historyPresentIllness: '',
  ocularHistory: '',
  systemicHistory: '',
  familyHistory: '',
  medications: '',
  allergies: '',
  vduUsage: '',
  vaRightUnaided: '',
  vaLeftUnaided: '',
  vaRightAided: '',
  vaLeftAided: '',
  vaBinocular: '',
  iopRight: '',
  iopLeft: '',
  colourVision: '',
  coverTest: '',
  dominantEye: '',
  pupils: '',
  ocularMotility: '',
  slitLampSummary: '',
  fundusSummary: '',
  assessment: '',
  dxCodes: [],
  plan: '',
  planReferral: false,
  planReferralTo: '',
  planFollowUp: false,
  planFollowUpWeeks: undefined,
  patientInstructions: '',
});

export type ExamStepId = 'lensometer' | 'slitlamp' | 'autoref' | 'subjective' | 'final' | 'uploads' | 'soap';

/**
 * THE EXAMINATION, in clinical order. Lensometer -> slit lamp -> auto-ref ->
 * subjective -> final is the exam itself, not a set of tabs; the page shows
 * it as a rail with state so the optometrist sees the whole test at a glance.
 * `title` heads the step body; `short` is the lowercase form the footer uses
 * ("Continue to slit lamp").
 */
export const EXAM_STEPS: ReadonlyArray<{
  id: ExamStepId;
  label: string;
  short: string;
  title: string;
  hint?: string;
  icon: React.ComponentType<{ className?: string }>;
}> = [
  { id: 'lensometer', label: 'Lensometer', short: 'lensometer', title: 'Lensometer', hint: 'old Rx', icon: Glasses },
  { id: 'slitlamp', label: 'Slit lamp', short: 'slit lamp', title: 'Slit lamp', icon: Eye },
  { id: 'autoref', label: 'Auto-refraction', short: 'auto-ref', title: 'Auto-refraction', icon: Camera },
  { id: 'subjective', label: 'Subjective Rx', short: 'subjective Rx', title: 'Subjective refraction', icon: Eye },
  { id: 'final', label: 'Final Rx', short: 'final Rx', title: 'Final prescription', icon: FileText },
  { id: 'uploads', label: 'Uploads', short: 'uploads', title: 'Uploads', icon: Upload },
  // CLI-11: structured SOAP exam note.
  { id: 'soap', label: 'Clinical note', short: 'clinical note', title: 'Clinical note', icon: Stethoscope },
];

export function isExamStepId(v: unknown): v is ExamStepId {
  return EXAM_STEPS.some((s) => s.id === v);
}

export const VDU_OPTIONS = ['None', '< 2 hours', '2-4 hours', '4-6 hours', '6-8 hours', '> 8 hours'];

export const LENS_TYPES = [
  'Single Vision',
  'Bifocal',
  'Progressive',
  'Office Lens',
  'Anti-Fatigue',
];

export const createEmptyPowerReading = (): PowerReading => ({
  sphere: '',
  cylinder: '',
  axis: '',
  add: '',
  pd: '',
  va: '',
});

// D159 (owner 2026-12-05): a finding nobody looked at is "Not assessed", never
// "Normal". Normal/Clear is recorded only when the optometrist types it or
// presses "All normal" (SLIT_LAMP_ALL_NORMAL). Stored exams are never rewritten.
export const NOT_ASSESSED = 'Not assessed';

export const SLIT_LAMP_ALL_NORMAL = {
  lids: 'Normal',
  conjunctiva: 'Normal',
  cornea: 'Clear',
  ac: 'Normal',
  iris: 'Normal',
  pupil: 'Normal',
  lens: 'Clear',
  fundus: 'Normal',
} as const;

// D159: the optometrist's explicit "All normal". Fills only findings still Not
// assessed (or blank, as an older exam without slit lamp hydrates) in BOTH eyes;
// typed findings are kept and IOP, a measurement, is never defaulted.
export function markSlitLampAllNormal(data: SlitLampData): SlitLampData {
  const fill = (e: SlitLampEye): SlitLampEye => {
    const next = { ...e };
    for (const [k, v] of Object.entries(SLIT_LAMP_ALL_NORMAL) as [keyof typeof SLIT_LAMP_ALL_NORMAL, string][]) {
      const cur = (next[k] ?? '').trim();
      if (cur === '' || cur === NOT_ASSESSED) next[k] = v;
    }
    return next;
  };
  return { ...data, rightEye: fill(data.rightEye), leftEye: fill(data.leftEye) };
}

// D159: typing into a "Not assessed" box replaces the seed. Select-on-focus does
// this in most browsers, but a click's mouseup can drop that selection (WebKit)
// and leave the caret wherever the click landed - start, middle or end.
// Rule: ONLY a pure insertion into the untouched seed is treated as typing over
// it. The box must hold exactly the seed, the new text must be longer, and the
// whole seed must still be there around the insertion (common prefix + common
// suffix = the seed); then only the inserted text is kept, wherever the caret was.
// Everything else is the optometrist's own edit and is returned exactly as typed:
// any shorter text (a delete, or "assessed" selected and retyped as "Not clear"),
// any edit that changes the seed's characters, and every keystroke once the box
// is no longer exactly the seed. This never empties the box, never keeps a
// fragment of a shortened seed, and can never write Normal/Clear - only the
// All normal button does that.
// Known choice: text added after End is a pure insertion too, so it replaces the
// seed ("Not assessed" + " - undilated" leaves " - undilated" on screen, where the
// optometrist sees it). To keep the words, type them again or edit inside them.
export function typedOverSeed(prev: string, next: string): string {
  const seed = NOT_ASSESSED.length;
  if (prev !== NOT_ASSESSED || next.length <= seed) return next;
  let p = 0;
  while (p < seed && next[p] === prev[p]) p++;
  let s = 0; // capped at seed - p so prefix and suffix never count a character twice
  while (s < seed - p && next[next.length - 1 - s] === prev[seed - 1 - s]) s++;
  return p + s === seed ? next.slice(p, next.length - s) : next;
}

export const createEmptySlitLampEye = (): SlitLampEye => ({
  lids: NOT_ASSESSED,
  conjunctiva: NOT_ASSESSED,
  cornea: NOT_ASSESSED,
  ac: NOT_ASSESSED,
  iris: NOT_ASSESSED,
  pupil: NOT_ASSESSED,
  lens: NOT_ASSESSED,
  fundus: NOT_ASSESSED,
  iop: '',
});

export const createEmptyClinicalFindings = (): ClinicalFindingsData => ({
  iopRight: '',
  iopLeft: '',
  diagnosis: '',
  colourVision: '',
  coverTest: '',
  dominantEye: '',
});

// Common colour-vision results for the pick-list (free-text still allowed via "Other").
export const COLOUR_VISION_OPTIONS = ['Normal', 'Deficient', 'Ishihara 14/14', 'Not tested'];
