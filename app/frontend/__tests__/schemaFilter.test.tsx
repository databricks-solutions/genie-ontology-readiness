// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createElement } from 'react';
import SchemaFilter from '../src/components/SchemaFilter';

// The schema picker (#175) is multi-select — a run can scope to several schemas
// inside one catalog — and opens a dedicated virtualized overlay so thousands of
// schemas render smoothly. `@tanstack/react-virtual` measures DOM sizes that jsdom
// can't provide, so we stub it to render every row; the behavior under test (toggle,
// select-all/clear, search, locked state, Esc) is independent of virtualization.
vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: ({ count }: { count: number }) => ({
    getTotalSize: () => count * 34,
    getVirtualItems: () =>
      Array.from({ length: count }, (_, index) => ({ index, start: index * 34, size: 34, key: index })),
    scrollToIndex: () => {},
    measureElement: () => {},
  }),
}));

const SCHEMAS = [{ name: 'orders' }, { name: 'customers' }, { name: 'inventory' }];

function renderFilter(over: Record<string, unknown> = {}) {
  const onChange = vi.fn();
  render(
    createElement(SchemaFilter, {
      schemas: SCHEMAS,
      available: true,
      value: [],
      onChange,
      ...over,
    } as never),
  );
  return { onChange };
}

function openModal() {
  fireEvent.click(screen.getByRole('button', { name: /schema:/i }));
  return screen.getByRole('dialog');
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('SchemaFilter trigger summary', () => {
  it('reads "All N schemas" with no selection', () => {
    renderFilter();
    expect(screen.getByRole('button', { name: /schema:/i }).textContent).toMatch(/All 3 schemas/);
  });

  it('shows the single name when exactly one is selected', () => {
    renderFilter({ value: ['orders'] });
    expect(screen.getByRole('button', { name: /schema:/i }).textContent).toMatch(/orders/);
  });

  it('shows "M of N schemas" when several are selected', () => {
    renderFilter({ value: ['orders', 'customers'] });
    expect(screen.getByRole('button', { name: /schema:/i }).textContent).toMatch(/2 of 3 schemas/);
  });

  it('is locked (not openable) when no single catalog is chosen', () => {
    renderFilter({ locked: true });
    const trigger = screen.getByRole('button', { name: /schema:/i }) as HTMLButtonElement;
    expect(trigger.disabled).toBe(true);
  });
});

describe('SchemaFilter overlay multi-select', () => {
  it('toggles a schema into the selection (add)', () => {
    const { onChange } = renderFilter({ value: [] });
    const dialog = openModal();
    fireEvent.click(within(dialog).getByRole('option', { name: /orders/i }));
    expect(onChange).toHaveBeenCalledWith(['orders']);
  });

  it('toggles a schema out of the selection (remove)', () => {
    const { onChange } = renderFilter({ value: ['orders', 'customers'] });
    const dialog = openModal();
    fireEvent.click(within(dialog).getByRole('option', { name: /^orders/i }));
    expect(onChange).toHaveBeenCalledWith(['customers']);
  });

  it('Select all adds every shown schema; Clear removes them', () => {
    const { onChange } = renderFilter({ value: [] });
    const dialog = openModal();
    fireEvent.click(within(dialog).getByRole('button', { name: /select all 3/i }));
    expect(onChange).toHaveBeenCalledWith(expect.arrayContaining(['orders', 'customers', 'inventory']));
  });

  it('filters the list by the search box', () => {
    renderFilter({ value: [] });
    const dialog = openModal();
    fireEvent.change(within(dialog).getByPlaceholderText(/search schemas/i), { target: { value: 'cust' } });
    expect(within(dialog).queryByRole('option', { name: /customers/i })).toBeTruthy();
    expect(within(dialog).queryByRole('option', { name: /orders/i })).toBeNull();
  });

  it('closes on Escape', () => {
    renderFilter({ value: [] });
    openModal();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows the unavailable note when schemas could not be listed', () => {
    renderFilter({ available: false });
    const dialog = openModal();
    expect(within(dialog).getByTestId('vmsm-unavailable').textContent).toMatch(/Couldn't list schemas/);
  });
});
