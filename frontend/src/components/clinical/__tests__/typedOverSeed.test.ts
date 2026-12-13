// ============================================================================
// D159: typedOverSeed - typing into an untouched "Not assessed" box
// ============================================================================
// The rule, edge by edge. A pure insertion into the untouched seed (wherever
// the caret landed) keeps only what was typed; every other edit is the
// optometrist's own and is kept exactly as typed. Nothing here may ever turn
// a seed into a Normal/Clear value - only the All normal button does that.

import { describe, it, expect } from 'vitest';
import { NOT_ASSESSED, typedOverSeed } from '../eyeTestTypes';

/** Type `text` one key at a time with the caret starting at `caret`, as the controlled input would. */
function typeAt(start: string, caret: number, text: string): string {
  let value = start;
  let pos = caret;
  for (const ch of text) {
    const raw = value.slice(0, pos) + ch + value.slice(pos);
    const next = typedOverSeed(value, raw);
    // React re-renders a changed value with the caret at the end; an unchanged one keeps the caret.
    pos = next === raw ? pos + 1 : next.length;
    value = next;
  }
  return value;
}

describe('typedOverSeed', () => {
  it.each([
    ['start', 0],
    ['position 6 (middle of the words)', 6],
    ['end', NOT_ASSESSED.length],
  ])('caret at %s: only the typed finding is kept', (_name, caret) => {
    expect(typeAt(NOT_ASSESSED, caret, 'M')).toBe('M');
    expect(typeAt(NOT_ASSESSED, caret, 'Mild')).toBe('Mild');
  });

  it('every caret position, including a letter the seed already has next to the caret', () => {
    for (let caret = 0; caret <= NOT_ASSESSED.length; caret++) {
      expect(typeAt(NOT_ASSESSED, caret, 'Mild injection')).toBe('Mild injection');
      expect(typeAt(NOT_ASSESSED, caret, 'scar')).toBe('scar');
      expect(typeAt(NOT_ASSESSED, caret, 'Not seen')).toBe('Not seen');
    }
  });

  it('a second keystroke works on the clean value', () => {
    expect(typedOverSeed(NOT_ASSESSED, 'Not asMsessed')).toBe('M');
    expect(typedOverSeed('M', 'Mi')).toBe('Mi');
  });

  it('"assessed" replaced by "c", then typed on to "Not clear", is kept as "Not clear"', () => {
    expect(typedOverSeed(NOT_ASSESSED, 'Not c')).toBe('Not c');
    expect(typeAt('Not c', 5, 'lear')).toBe('Not clear');
  });

  it('a delete inside the seed is kept as typed - never cleared, never cut to a fragment', () => {
    for (const shorter of ['Not assesse', 'Not ', 'ot assessed', 'Not asessed', 'N']) {
      expect(typedOverSeed(NOT_ASSESSED, shorter)).toBe(shorter);
    }
    expect(typedOverSeed(NOT_ASSESSED, '')).toBe('');
  });

  it('an edit that changes characters of the seed is kept as typed', () => {
    expect(typedOverSeed(NOT_ASSESSED, 'Not assessable today')).toBe('Not assessable today');
    expect(typedOverSeed(NOT_ASSESSED, 'Now assessed')).toBe('Now assessed');
  });

  it('a paste over the fully selected seed is the pasted text', () => {
    expect(typedOverSeed(NOT_ASSESSED, 'Mild injection')).toBe('Mild injection');
    expect(typedOverSeed(NOT_ASSESSED, 'Clear')).toBe('Clear');
  });

  it('leaves a box that is not the untouched seed alone', () => {
    expect(typedOverSeed('Normal', 'Normal, quiet')).toBe('Normal, quiet');
    expect(typedOverSeed('', 'Not assessed')).toBe('Not assessed');
    expect(typedOverSeed(NOT_ASSESSED, NOT_ASSESSED)).toBe(NOT_ASSESSED);
  });

  it('never produces a Normal/Clear value from a seed edit', () => {
    for (let caret = 0; caret <= NOT_ASSESSED.length; caret++) {
      for (let del = 0; caret + del <= NOT_ASSESSED.length; del++) {
        const raw = NOT_ASSESSED.slice(0, caret) + 'c' + NOT_ASSESSED.slice(caret + del);
        const out = typedOverSeed(NOT_ASSESSED, raw);
        // A replaced selection (del > 0) is the optometrist's edit: untouched.
        if (del > 0) expect(out).toBe(raw);
        else expect(out).toBe('c');
      }
    }
  });
});
