// Clip-on frames (D156): the form mirrors the server's clip rules
// (product_master._enforce_clip_fields), shows the HSN the server forces
// (gst_rates.forced_hsn), and "+ Variant" copies clip_on but never the clip
// colours. The server is the authority; these pin the mirror.

import { describe, it, expect } from 'vitest';
import {
  CATEGORY_FIELDS,
  CLIP_OPTIONS,
  forcedHsn,
  validateProductForm,
  variantFieldRule,
  VARIANT_COPY_FIELDS,
  type ProductFormValues,
} from '../index';

const IN_BOX = 'Clip(s) in box';
const READY = 'Clip-ready, no clip in box';

const frame = (attrs: Record<string, string>): ProductFormValues => ({
  category: 'FR',
  attributes: { brand_name: 'Ray-Ban', model_no: 'RB1', colour_code: 'J5G/UC', ...attrs },
  hsnCode: '900311',
  gstRate: '5',
  mrp: '5000',
  discountCategory: '',
});

describe('clip fields on the Frame form', () => {
  it('offers the four selects with the fixed lists', () => {
    const fr = Object.fromEntries(CATEGORY_FIELDS.FR.map((f) => [f.name, f]));
    expect(fr.clip_on.options).toEqual([IN_BOX, READY]);
    ['clip_1', 'clip_2', 'clip_3'].forEach((n) => expect(fr[n].options).toEqual(CLIP_OPTIONS));
    expect(CATEGORY_FIELDS.ACC.find((f) => f.name === 'accessory_type')?.options).toContain('Clip-On');
  });

  it('needs Clip 1 on a boxed set', () => {
    expect(validateProductForm(frame({ clip_on: IN_BOX })).clip_1).toMatch(/required/);
    expect(validateProductForm(frame({ clip_on: IN_BOX, clip_1: 'Clear' })).clip_1).toBeUndefined();
  });

  it('refuses clips on an ordinary or clip-ready frame', () => {
    expect(validateProductForm(frame({ clip_1: 'Clear' })).clip_1).toMatch(/only when/);
    expect(validateProductForm(frame({ clip_on: READY, clip_2: 'Clear' })).clip_2).toMatch(/only when/);
  });

  it('keeps the slots in order', () => {
    const errs = validateProductForm(frame({ clip_on: IN_BOX, clip_1: 'Clear', clip_3: 'Clear' }));
    expect(errs.clip_3).toMatch(/Fill Clip 2 before Clip 3/);
  });

  it('leaves an ordinary frame alone', () => {
    const errs = validateProductForm(frame({}));
    expect(Object.keys(errs).filter((k) => k.startsWith('clip'))).toEqual([]);
  });
});

describe('forcedHsn', () => {
  it('is 900410 for a boxed set or a Clip-On accessory, else nothing', () => {
    expect(forcedHsn('FR', { clip_on: IN_BOX })).toBe('900410');
    expect(forcedHsn('FR', { clip_on: READY })).toBe('');
    expect(forcedHsn('FR', {})).toBe('');
    expect(forcedHsn('ACC', { accessory_type: 'Clip-On' })).toBe('900410');
    expect(forcedHsn('ACC', { accessory_type: 'Case' })).toBe('');
    expect(forcedHsn('RG', { clip_on: IN_BOX })).toBe('');
  });
});

describe('+ Variant', () => {
  it('copies clip_on and clears the clip colours', () => {
    expect(variantFieldRule('FR', 'clip_on')).toBe('copy');
    ['clip_1', 'clip_2', 'clip_3'].forEach((n) => expect(variantFieldRule('FR', n)).toBe('never'));
    expect(VARIANT_COPY_FIELDS.FR.copy).toContain('clip_on');
    expect(VARIANT_COPY_FIELDS.FR.cleared).toEqual(expect.arrayContaining(['clip_1', 'clip_2', 'clip_3']));
  });
});
