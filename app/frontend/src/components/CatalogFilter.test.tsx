import { useState } from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import CatalogFilter, { CATALOG_FALLBACK_NOTE } from './CatalogFilter';
import type { CatalogInfo } from '../types';

const CATALOGS: CatalogInfo[] = [
  { name: 'sales', access: 'READ_WRITE', isolation: 'OPEN' },
  { name: 'finance', access: 'READ', isolation: 'ISOLATED' },
  { name: 'marketing', access: 'OPEN', isolation: 'OPEN' },
  { name: 'archive', access: 'ALL', isolation: 'OPEN' },
];

// A controlled wrapper so onChange actually updates the value prop (needed to observe
// select-all / clear / toggle behavior) and exposes the current value as JSON.
function Harness({
  initial = [],
  available = true,
  catalogs = CATALOGS,
}: {
  initial?: string[];
  available?: boolean;
  catalogs?: CatalogInfo[];
}) {
  const [value, setValue] = useState<string[]>(initial);
  return (
    <div>
      <div data-testid="value">{JSON.stringify(value)}</div>
      <CatalogFilter catalogs={catalogs} available={available} value={value} onChange={setValue} />
    </div>
  );
}

function val(): string[] {
  return JSON.parse(screen.getByTestId('value').textContent || '[]');
}

function openPicker() {
  fireEvent.click(screen.getByRole('button', { name: /Catalogs:/ }));
}

// The picker rows (role="option") live inside the listbox; scope to it so the native
// <select> <option> elements (also role="option") never leak into these queries.
function rows() {
  return within(screen.getByRole('listbox')).getAllByRole('option');
}

function rowNames(): string[] {
  return rows().map((el) => el.querySelector('span.flex-1')?.textContent || '');
}

function row(name: string): HTMLElement {
  return rows().find((el) => el.querySelector('span.flex-1')?.textContent === name)!;
}

describe('CatalogFilter (modal picker — #193)', () => {
  it('opens a modal picker (not an inline dropdown) listing every catalog', () => {
    render(<Harness />);
    expect(screen.queryByRole('dialog')).toBeNull();
    openPicker();
    const dialog = screen.getByRole('dialog');
    expect(dialog).toBeTruthy();
    expect(rows()).toHaveLength(4);
  });

  it('search filters the list by name', () => {
    render(<Harness />);
    openPicker();
    fireEvent.change(screen.getByLabelText('Search catalogs…'), { target: { value: 'fin' } });
    expect(rowNames()).toEqual(['finance']);
  });

  it('sort reorders the rows (Name Z–A)', () => {
    render(<Harness />);
    openPicker();
    expect(rowNames()).toEqual(['archive', 'finance', 'marketing', 'sales']); // default Name A–Z
    fireEvent.change(screen.getByLabelText('Sort'), { target: { value: 'name-desc' } });
    expect(rowNames()).toEqual(['sales', 'marketing', 'finance', 'archive']);
  });

  it('renders access badges (RW / R / open; none for ALL)', () => {
    render(<Harness />);
    openPicker();
    expect(within(row('sales')).getByText('RW')).toBeTruthy();
    expect(within(row('finance')).getByText('R')).toBeTruthy();
    expect(within(row('marketing')).getByText('open')).toBeTruthy();
    // 'archive' has access ALL → no badge chip (only the name span).
    expect(within(row('archive')).queryByText(/^(RW|R|open)$/)).toBeNull();
  });

  it('filters by access level', () => {
    render(<Harness />);
    openPicker();
    fireEvent.change(screen.getByLabelText('Filter by access'), { target: { value: 'READ' } });
    expect(rowNames()).toEqual(['finance']);
  });

  it('Select all selects every catalog; Clear returns to [] (constraint #2)', () => {
    render(<Harness />);
    openPicker();
    fireEvent.click(screen.getByRole('button', { name: /Select all 4/ }));
    expect(val()).toHaveLength(4);
    // Button flips to Clear; clicking it must return [] (assess-all), not a sentinel.
    fireEvent.click(screen.getByRole('button', { name: /^Clear$/ }));
    expect(val()).toEqual([]);
  });

  it('Clear resets the ENTIRE selection to [] even when a filter hides selected rows', () => {
    // Repro for the filtered-Clear regression: both are selected, but only 'finance' is
    // shown under the search. Clear must return [] (assess-all), never the hidden ['sales'].
    render(<Harness initial={['finance', 'sales']} />);
    openPicker();
    fireEvent.change(screen.getByLabelText('Search catalogs…'), { target: { value: 'fin' } });
    expect(rowNames()).toEqual(['finance']);
    fireEvent.click(screen.getByRole('button', { name: /^Clear$/ }));
    expect(val()).toEqual([]);
  });

  it('filtered Select all unions matches with hidden selections (never drops them)', () => {
    render(<Harness initial={['sales']} />);
    openPicker();
    fireEvent.change(screen.getByLabelText('Search catalogs…'), { target: { value: 'fin' } });
    // 'finance' is the only shown row and is unselected → the control is "Select all …".
    fireEvent.click(screen.getByRole('button', { name: /Select all/ }));
    expect(val().sort()).toEqual(['finance', 'sales']); // hidden 'sales' preserved
  });

  it('an individual toggle selects only that catalog (never snaps to all)', () => {
    render(<Harness />);
    openPicker();
    fireEvent.click(row('finance'));
    expect(val()).toEqual(['finance']);
  });

  it('shows the manual-scope fallback note only when available is false', () => {
    const { unmount } = render(<Harness available={false} />);
    openPicker();
    expect(screen.getByTestId('vmsm-unavailable').textContent).toBe(CATALOG_FALLBACK_NOTE);
    unmount();

    render(<Harness available={true} />);
    openPicker();
    expect(screen.queryByTestId('vmsm-unavailable')).toBeNull();
  });
});
