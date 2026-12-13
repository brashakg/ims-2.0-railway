// HQ-UX-08: the summary's shopify_writes_enabled is an authoritative OFF only
// when the server actually read the gates (push_mode is an object). A null
// push_mode (push_mode_status failed) must surface as push_known=false.
import { describe, it, expect, vi } from 'vitest';

const get = vi.fn();
vi.mock('../client', () => ({ default: { get: (...a: unknown[]) => get(...a) } }));

import { onlineStoreApi } from '../onlineStore';

describe('getSummary push_known', () => {
  it('true when push_mode is an object', async () => {
    get.mockResolvedValue({ data: { shopify_writes_enabled: false, push_mode: { is_live: false } } });
    expect((await onlineStoreApi.getSummary()).push_known).toBe(true);
  });
  it.each([[null], [undefined]])('false when push_mode is %s', async (pm) => {
    get.mockResolvedValue({ data: { shopify_writes_enabled: false, push_mode: pm } });
    expect((await onlineStoreApi.getSummary()).push_known).toBe(false);
  });
  it('storefronts are null (not readable) when push_mode is null, so no reader says Dark', async () => {
    get.mockResolvedValue({ data: { push_mode: null, storefronts: [{ storefront_id: 'BV', brand: 'BV', is_live: false }] } });
    expect((await onlineStoreApi.getSummary()).storefronts).toBeNull();
  });
  it('storefronts are kept when push_mode is readable', async () => {
    get.mockResolvedValue({ data: { push_mode: { is_live: false }, storefronts: [{ storefront_id: 'BV', brand: 'BV', is_live: false }] } });
    expect((await onlineStoreApi.getSummary()).storefronts).toHaveLength(1);
  });
});
