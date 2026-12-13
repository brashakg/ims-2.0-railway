// UXP-28 (residual p3f1, measured on the loopback stack): the till's
// "No customers found" and every toast (wizard validation errors, payment
// saves) were plain divs -- nothing told assistive technology a message had
// appeared. The search's empty message is now role=status, and the toast
// container is a polite live region that exists before any toast lands.
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => ({ user: { activeStoreId: 'S1' } }) }));
import { AutoSearch } from '../AutoSearch';
import { ToastProvider, useToast } from '../../../context/ToastContext';

describe('UXP-28 status announcements', () => {
  it('AutoSearch no-match message is exposed as a status', async () => {
    render(
      <AutoSearch<{ id: string }>
        fetchResults={async () => []}
        renderItem={() => null}
        onSelect={() => {}}
        getKey={(x) => x.id}
        placeholder="Search customer"
        emptyMessage="No customers found"
        debounceMs={0}
      />,
    );
    fireEvent.change(screen.getByRole('textbox', { name: 'Search customer' }), { target: { value: 'NOMATCH' } });
    const msg = await screen.findByText('No customers found');
    expect(msg.closest('[role="status"]')).not.toBeNull();
  });

  it('the toast container is a live region before any toast, and the close button is named', async () => {
    let api: ReturnType<typeof useToast> | null = null;
    function Grab() { api = useToast(); return null; }
    const { container } = render(<ToastProvider><Grab /></ToastProvider>);
    const region = container.querySelector('[aria-live="polite"]');
    expect(region).not.toBeNull();
    expect(region!.children.length).toBe(0);
    act(() => { api!.error("Enter the employee's full name."); });
    expect(region!.textContent).toContain("Enter the employee's full name.");
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeInTheDocument();
  });
});
