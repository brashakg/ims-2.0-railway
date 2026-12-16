// ============================================================================
// IMS 2.0 - Imported product: what the import tool noticed + Approve
// ============================================================================
// A product the import door (POST /products/import, the TechCherry catalogue
// migration) brought in is switched off and waits in Needs review. Here the
// reviewer sees where it came from and the tool's notes ("brand spelled
// BRUBERRY", "model may be BE234"), fixes the product in the form below,
// dismisses the notes they have dealt with, and presses Approve -- the one
// door that switches an import on (product_master.approve_import: refused to
// the login that imported it, and while a field other than the cost is
// missing). Approve waits for unsaved edits to be saved, so nothing typed is
// lost behind it.

import { useState } from 'react';
import { AlertTriangle, CheckCircle2, Info, Loader2, PackageCheck, X } from 'lucide-react';
import { productApi } from '../../../services/api/products';
import { useToast } from '../../../context/ToastContext';
import type { ImportReviewNote, ImportSourceInfo } from './shared';

const SEVERITY_STYLE: Record<NonNullable<ImportReviewNote['severity']>, string> = {
  problem: 'border-red-200 bg-red-50 text-red-900',
  warning: 'border-amber-200 bg-amber-50 text-amber-900',
  info: 'border-gray-200 bg-white text-gray-800',
};

export function ImportReviewPanel({
  productId,
  initialNotes,
  source,
  dirty,
  onApproved,
}: {
  productId: string;
  initialNotes: ImportReviewNote[];
  source?: ImportSourceInfo;
  /** The form holds unsaved edits: they are saved before Approve. */
  dirty: boolean;
  onApproved: () => void;
}) {
  const toast = useToast();
  const [notes, setNotes] = useState<ImportReviewNote[]>(initialNotes);
  const [busy, setBusy] = useState<string | null>(null);

  const dismiss = async (index: number) => {
    const remaining = notes.filter((_, i) => i !== index);
    setBusy(`note-${index}`);
    try {
      await productApi.updateProduct(productId, { review_notes: remaining });
      setNotes(remaining);
    } catch (e: unknown) {
      toast.error(e instanceof Error ? e.message : 'Could not dismiss the note.');
    } finally {
      setBusy(null);
    }
  };

  const approve = async () => {
    setBusy('approve');
    try {
      await productApi.approveImport(productId);
      toast.success('Approved: the product is switched on.');
      onApproved();
    } catch (e: unknown) {
      toast.error(e instanceof Error ? e.message : 'Could not approve the product.');
    } finally {
      setBusy(null);
    }
  };

  const system = source?.system ? source.system.charAt(0) + source.system.slice(1).toLowerCase() : 'an import';

  return (
    <div
      className="mb-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3"
      data-testid="import-review-panel"
    >
      <div className="flex flex-wrap items-start gap-3">
        <PackageCheck className="mt-0.5 h-5 w-5 shrink-0 text-amber-700" />
        <div className="min-w-[220px] flex-1 text-sm text-amber-900">
          <p className="font-semibold">Imported from {system} — waiting for your approval</p>
          <p className="mt-0.5 text-xs text-amber-800">
            It is switched off: not at the till, not on the website. Check the details below, save,
            then approve it.
          </p>
          {source && (source.label || source.group || (source.barcodes || []).length > 0) && (
            <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-xs text-amber-900">
              {source.label && (
                <>
                  <dt className="text-amber-700">Was</dt>
                  <dd className="font-medium break-all">{source.label}</dd>
                </>
              )}
              {source.group && (
                <>
                  <dt className="text-amber-700">Group</dt>
                  <dd>{source.group}</dd>
                </>
              )}
              {(source.barcodes || []).length > 0 && (
                <>
                  <dt className="text-amber-700">Old barcodes</dt>
                  <dd className="break-all">{(source.barcodes || []).join(', ')}</dd>
                </>
              )}
            </dl>
          )}
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1">
          <button
            type="button"
            onClick={() => void approve()}
            disabled={busy !== null || dirty}
            className="btn-primary inline-flex items-center gap-1.5 text-sm disabled:opacity-60"
            data-testid="import-approve"
          >
            {busy === 'approve' ? (
              <Loader2 className="h-4 w-4 animate-spin" />
            ) : (
              <CheckCircle2 className="h-4 w-4" />
            )}
            Approve
          </button>
          {dirty && <span className="text-xs text-amber-800">Save your changes first</span>}
        </div>
      </div>

      {notes.length > 0 && (
        <ul className="mt-3 space-y-2" aria-label="What the import noticed">
          {notes.map((n, i) => (
            <li
              key={`${n.code}-${i}`}
              className={`flex flex-wrap items-start gap-3 rounded-lg border px-3 py-2 text-sm ${SEVERITY_STYLE[n.severity || 'warning']}`}
            >
              {n.severity === 'info' ? (
                <Info className="mt-0.5 h-4 w-4 shrink-0 text-gray-500" />
              ) : (
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              )}
              <div className="min-w-[180px] flex-1">
                <p>{n.message}</p>
                {n.suggestion && (
                  <p className="mt-0.5 text-xs">
                    Suggested: <span className="font-semibold">{n.suggestion}</span>
                  </p>
                )}
              </div>
              <button
                type="button"
                onClick={() => void dismiss(i)}
                disabled={busy !== null}
                className="inline-flex h-9 items-center gap-1 rounded-lg border border-gray-300 bg-white px-3 text-xs font-medium text-gray-900 hover:bg-gray-50 disabled:opacity-60"
                title="Dealt with: remove this note"
              >
                {busy === `note-${i}` ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <X className="h-3.5 w-3.5" />}
                Dismiss
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
