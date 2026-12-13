// UXP-08: the draft supplier return(s) an accept made for rejected pieces --
// a link to each, and the one not-a-credit wording. Shared by every accept door.
import { Link } from 'react-router-dom';
import { DRAFT_RETURN_NOT_CREDIT } from './grnAcceptToast';

export function DraftReturnNote({ returnIds }: { returnIds: string[] }) {
  return (
    <p className="text-sm" style={{ color: 'var(--ink-3)' }} data-testid="receipt-draft-return">
      {returnIds.length === 0 && (
        // A counter role's receipt read-back carries no return ids.
        <>The draft supplier return is on <Link className="underline" to="/purchase/vendor-returns">Vendor Returns</Link>.{' '}</>
      )}
      {returnIds.length > 0 && (
        <>
          Draft supplier return{returnIds.length === 1 ? '' : 's'}:{' '}
          {returnIds.map((id, i) => (
            <span key={id}>
              {i > 0 && ', '}
              <Link className="underline mono" to={`/purchase/vendor-returns?return_id=${encodeURIComponent(id)}`}>{id}</Link>
            </span>
          ))}
          .{' '}
        </>
      )}
      {DRAFT_RETURN_NOT_CREDIT}
    </p>
  );
}
