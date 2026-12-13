// HQ-UX-02: entry screens force-refetch the category registry on mount. Only the
// newest fetch may write the cache or clear the in-flight promise, so a late
// response (or late failure) from an older fetch cannot undo a newer one.

import { describe, it, expect, vi } from 'vitest';

const getCategoryRegistry = vi.hoisted(() => vi.fn());
vi.mock('../../../../services/api/products', () => ({
  productApi: { getCategoryRegistry: () => getCategoryRegistry() },
}));

import { loadCategoryRegistry, getCategoryFields } from '../categoryFields';

const registry = (brands: string[]) => ({
  categories: [
    {
      code: 'FRAME',
      sku_prefix: 'FR',
      name: 'Frame',
      required_fields: ['brand_name'],
      optional_fields: [],
      fields: [{ name: 'brand_name', label: 'Brand Name', required: true, options: brands }],
      forced_discount_category: null,
    },
  ],
});

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const brandOptions = () => getCategoryFields('FR').find((f) => f.name === 'brand_name')?.options;

describe('loadCategoryRegistry(force) race', () => {
  it('a late older response does not overwrite the newer list', async () => {
    const older = deferred<ReturnType<typeof registry>>();
    const newer = deferred<ReturnType<typeof registry>>();
    getCategoryRegistry.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);

    const pOld = loadCategoryRegistry(true);
    const pNew = loadCategoryRegistry(true);
    newer.resolve(registry(['NewBrand']));
    await pNew;
    older.resolve(registry(['OldBrand']));
    await pOld;

    expect(brandOptions()).toEqual(['NewBrand']);
  });

  it('a late older failure does not clear the newer cached promise', async () => {
    const older = deferred<ReturnType<typeof registry>>();
    const newer = deferred<ReturnType<typeof registry>>();
    getCategoryRegistry.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);

    const pOld = loadCategoryRegistry(true);
    const pNew = loadCategoryRegistry(true);
    newer.resolve(registry(['Newest']));
    await pNew;
    older.reject(new Error('network'));
    await expect(pOld).rejects.toThrow('network');

    // Non-forced call must reuse the newer promise, not refetch.
    getCategoryRegistry.mockImplementation(() => Promise.reject(new Error('unexpected refetch')));
    await expect(loadCategoryRegistry()).resolves.toEqual(registry(['Newest']).categories);
    expect(brandOptions()).toEqual(['Newest']);
  });
});
