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
import { getErrorMessage } from '../../utils/errorHandler';
import { canConfirmFitting } from './handoverRoles';

export function OrderFittingAction({ jobId }: { jobId?: string | null }) {
  const { user } = useAuth();
  const toast = useToast();
  const allowed = canConfirmFitting(user);
  const [needed, setNeeded] = useState(false);
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setNeeded(false);
    if (!jobId || !allowed) return;
    let live = true;
    workshopApi
      .getJob(jobId)
      .then((job: { status?: string; fitting_details?: { confirmed_by_sales?: boolean } | null }) => {
        if (live) setNeeded(job?.status === 'PENDING' && !job?.fitting_details?.confirmed_by_sales);
      })
      .catch(() => undefined); // fail-soft: the Workshop screen's own action still exists
    return () => {
      live = false;
    };
  }, [jobId, allowed]);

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
