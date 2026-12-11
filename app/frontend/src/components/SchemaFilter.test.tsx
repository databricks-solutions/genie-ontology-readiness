import { useState } from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import SchemaFilter from './SchemaFilter';

const SCHEMAS = [{ name: 'gold' }, { name: 'silver' }, { name: 'bronze' }, { name: 'raw' }];

function Harness({ initial = [], locked = false }: { initial?: string[]; locked?: boolean }) {
  const [value, setValue] = useState<string[]>(initial);
  return (
    <div>
      <div data-testid="value">{JSON.stringify(value)}</div>
      <SchemaFilter schemas={SCHEMAS} available={true} value={value} onChange={setValue} locked={locked} />
    </div>
  );
}

function rowNames(): string[] {
  // Scope to the listbox so native <select> <option>s (also role="option") don't leak in.
  return within(screen.getByRole('listbox'))
    .getAllByRole('option')
    .map((el) => el.querySelector('span.flex-1')?.textContent || '');
}

function openPicker() {
  fireEvent.click(screen.getByRole('button', { name: /Schema:/ }));
}

describe('SchemaFilter (shared modal, no access badges — #193)', () => {
  it('opens the shared modal picker with sort and selection filter, but no access filter', () => {
    render(<Harness />);
    openPicker();
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(screen.getByLabelText('Sort')).toBeTruthy();
    expect(screen.getByLabelText('Filter by selection')).toBeTruthy();
    // No badges for schemas → the access filter never renders.
    expect(screen.queryByLabelText('Filter by access')).toBeNull();
  });

  it('filters to selected rows only when the selection filter is set to "Selected"', () => {
    render(<Harness initial={['gold', 'bronze']} />);
    openPicker();
    expect(rowNames()).toHaveLength(4);
    fireEvent.change(screen.getByLabelText('Filter by selection'), { target: { value: 'selected' } });
    expect(rowNames().sort()).toEqual(['bronze', 'gold']);
  });

  it('is disabled (locked) until exactly one catalog is chosen', () => {
    render(<Harness locked />);
    const btn = screen.getByRole('button', { name: /Schema:/ });
    expect((btn as HTMLButtonElement).disabled).toBe(true);
  });
});
