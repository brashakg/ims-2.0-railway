import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

// D156: the clip-on lists are fixed in the app (the server refuses edits), so
// the Settings screen shows them read-only - no Save, no Add, no Remove.
vi.mock('../../../services/api/products', () => ({
  productApi: {
    getCategoryRegistry: vi.fn(async () => ({
      categories: [{ code: 'FRAME', sku_prefix: 'FR', name: 'Frame',
        fields: [{ name: 'clip_1', label: 'Clip 1', required: false }] }],
    })),
  },
}));
vi.mock('../../../services/api/catalogDictionary', () => ({
  catalogDictionaryApi: {
    list: vi.fn(async () => ({ fields: { clip_1: ['Clear', 'Grey polarised'] }, by_category: {},
      brand_managed_fields: [], fixed_fields: ['clip_1'] })),
    save: vi.fn(),
  },
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));
import { CatalogDictionarySection } from '../SettingsCatalogDictionary';

describe('fixed dictionary lists', () => {
  it('shows a fixed list read-only', async () => {
    render(<CatalogDictionarySection />);
    fireEvent.click(await screen.findByRole('button', { name: /Clip 1/ }));
    expect(screen.getByText('Clear')).toBeTruthy();
    expect(screen.getByText(/fixed in the app/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save list' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add' })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Remove / })).toBeNull();
  });
});
