// The fitting confirmation, reachable from Orders (DEC05-WORKSHOP-01).
// Workshop refuses to start a job until sales confirm its fitting, and Sales
// cannot open the Workshop screen -- so the order that owns the job offers the
// SAME form and the SAME door (PATCH /workshop/jobs/{id}/fitting-details,
// backend _FITTING_ROLES). Shown only while that job is PENDING and unconfirmed.
import { useEffect, useState } from 'react';
import { ClipboardCheck } from 'lucide-react';
import { workshopApi } from '../../services/api/sales';
import { LensFittingFormModal, type LensFittingFormValue } from '../../components/pos/LensFittingFormModal';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { getErrorMessage, getErrorStatus } from '../../utils/errorHandler';
import { canConfirmFitting } from './handoverRoles';

export function OrderFittingAction({ jobId }: { jobId?: string | null }) {
  const { user } = useAuth();
  const toast = useToast();
  const allowed = canConfirmFitting(user);
  const [needed, setNeeded] = useState(false);
  // A failed job read is SHOWN, with a retry: for Sales this is the only door
  // to the fitting (the Workshop screen is not theirs), so hiding the action
  // on a failed read would leave the workshop blocked with nothing to press.
  const [readFailed, setReadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setNeeded(false);
    setReadFailed(false);
    if (!jobId || !allowed) return;
    let live = true;
    workshopApi
      .getJob(jobId)
      .then((job: { status?: string; fitting_details?: { confirmed_by_sales?: boolean } | null }) => {
        if (live) setNeeded(job?.status === 'PENDING' && !job?.fitting_details?.confirmed_by_sales);
      })
      .catch((err: unknown) => {
        // 404: the job is gone or not this shop's - nothing to confirm here,
        // and a retry could never succeed. The server answers 503 (never 404)
        // when it could not read the job, so that shows the retry.
        if (live && getErrorStatus(err) !== 404) setReadFailed(true);
      });
    return () => {
      live = false;
    };
  }, [jobId, allowed, attempt]);

  if (jobId && readFailed) {
    return (
      <div
        role="alert"
        className="w-full flex flex-wrap items-center justify-between gap-2 text-sm text-amber-900 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2"
      >
        <span>Could not check whether the workshop is waiting for this order's fitting details.</span>
        <button
          type="button"
          onClick={() => setAttempt((n) => n + 1)}
          className="min-h-[44px] px-3 font-medium text-amber-900 bg-white border border-amber-300 rounded-lg hover:bg-amber-100"
        >
          Try again
        </button>
      </div>
    );
  }
  if (!jobId || !needed) return null;
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="w-full min-h-[44px] inline-flex items-center justify-center gap-2 text-sm font-medium text-purple-800 bg-purple-50 hover:bg-purple-100 border border-purple-200 rounded-lg px-3 py-2"
      >
        <ClipboardCheck className="w-4 h-4" />
        Confirm fitting details (workshop is waiting)
      </button>
      {open && (
        <LensFittingFormModal
          isSaving={saving}
          onBack={() => setOpen(false)}
          onSave={async (v: LensFittingFormValue) => {
            setSaving(true);
            try {
              await workshopApi.updateFittingDetails(jobId, v);
              toast.success('Fitting details confirmed - the workshop can start the job');
              setOpen(false);
              setNeeded(false);
            } catch (err) {
              toast.error(getErrorMessage(err, 'Could not save the fitting details. Try again.'));
            } finally {
              setSaving(false);
            }
          }}
        />
      )}
    </>
  );
}
