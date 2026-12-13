// ============================================================================
// D159: entering a finding into an untouched "Not assessed" slit-lamp box
// ============================================================================
// The saved finding must be EXACTLY the text the optometrist entered, however
// it arrives: one key at a time, or a whole phrase in one change event (paste,
// voice typing, swipe keyboard, autocorrect), at any caret position, with or
// without the box's text selected. Probe texts deliberately start or end with
// letters of the words "Not assessed".

import { useState } from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { SlitLampTab } from '../SlitLampTab';
import { NOT_ASSESSED, createEmptySlitLampEye } from '../eyeTestTypes';
import type { SlitLampData } from '../eyeTestTypes';

let latest: SlitLampData;

const fresh = (): SlitLampData => ({ rightEye: createEmptySlitLampEye(), leftEye: createEmptySlitLampEye(), remarks: '' });

function Harness({ initial }: { initial: SlitLampData }) {
  const [data, setData] = useState(initial);
  return <SlitLampTab data={data} onChange={(d) => { latest = d; setData(d); }} />;
}

/** Render the tab on `initial` (default: a fresh exam); `latest` is the draft the page would save. */
function open(initial: SlitLampData = fresh()) {
  latest = initial;
  return render(<Harness initial={initial} />);
}

const box = (label = 'Right Eye cornea') => screen.getByLabelText(label) as HTMLInputElement;

/**
 * What a real browser sends: `text` replaces characters [start, end) of whatever
 * the box is SHOWING, in ONE change event (start === end is a caret, no selection).
 */
function insert(el: HTMLInputElement, text: string, start: number, end = start) {
  const shown = el.value;
  fireEvent.change(el, { target: { value: shown.slice(0, start) + text + shown.slice(end) } });
}

const PROBES = [
  'Normal', 'NAD', 'No abnormality detected', 'Not clear', 'scar', 'seen clearly',
  'anterior synechiae', 'd', 'Mild injection',
];
const OVER_SELECTION = ['Not able to be assessed', 'Nothing abnormal assessed', 'Not fully assessed', 'Not assessed today'];

describe('slit lamp: entering a finding into an untouched "Not assessed" box', () => {
  it('shows the untouched finding as "Not assessed" and keeps it in the draft', () => {
    open();
    expect(screen.getAllByPlaceholderText(NOT_ASSESSED)).toHaveLength(16);
    expect(latest.rightEye.cornea).toBe(NOT_ASSESSED);
    expect(box('Right Eye IOP')).not.toHaveAttribute('placeholder');
  });

  it.each(PROBES)('a whole phrase in one change event, at every caret position: %s', (text) => {
    for (let caret = 0; caret <= NOT_ASSESSED.length; caret++) {
      const { unmount } = open();
      insert(box(), text, caret);
      expect(latest.rightEye.cornea).toBe(text);
      expect(box()).toHaveValue(text);
      unmount();
    }
  });

  it.each([...OVER_SELECTION, ...PROBES])('a paste over the whole box (click, select all, paste): %s', (text) => {
    open();
    insert(box(), text, 0, NOT_ASSESSED.length);
    expect(latest.rightEye.cornea).toBe(text);
  });

  it('one key at a time, including the words "Not assessed" themselves, keeps every key', () => {
    open();
    for (const ch of 'Not assessed - undilated') insert(box(), ch, box().value.length);
    expect(latest.rightEye.cornea).toBe('Not assessed - undilated');
  });

  it('a finding typed and then cleared is blank, and the other boxes are untouched', () => {
    open();
    insert(box(), 'Mild haze', 0);
    fireEvent.change(box(), { target: { value: '' } });
    expect(latest.rightEye.cornea).toBe('');
    expect(latest.leftEye.cornea).toBe(NOT_ASSESSED);
    expect(latest.rightEye.lens).toBe(NOT_ASSESSED);
  });

  it('a recorded finding is edited in place like any text box', () => {
    const eye = { ...createEmptySlitLampEye(), cornea: 'Clear' };
    open({ ...fresh(), rightEye: eye });
    expect(box()).toHaveValue('Clear');
    insert(box(), ', old scar', 'Clear'.length);
    expect(latest.rightEye.cornea).toBe('Clear, old scar');
  });
});
