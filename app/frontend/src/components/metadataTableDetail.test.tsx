import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import DrillDownModal from './DrillDownModal';
import PillarDetail from './PillarDetail';
import type { AppConfig, DrillDown, PillarScore } from '../types';

// Per-table metadata detail (#201): beneath the schema-level comment-coverage
// percentages, a second drill-down lists the specific tables, the NAMES of the
// uncommented columns, and tag status, plus a "results limited" disclosure when
// schemas/tables are left out.

const tableDetail: DrillDown = {
  title: 'Per-table metadata (worst first)',
  columns: [
    { key: 'catalog', label: 'Catalog' },
    { key: 'schema', label: 'Schema' },
    { key: 'table', label: 'Table' },
    { key: 'description', label: 'Description' },
    { key: 'columns', label: 'Columns' },
    { key: 'column_comment_pct', label: 'Columns commented', unit: '%' },
    { key: 'uncommented_columns', label: 'Uncommented columns' },
    { key: 'tags', label: 'Tags' },
  ],
  dimensions: ['catalog', 'schema'],
  total_rows: 9,
  note: 'Showing the 3 lowest-coverage table(s) across the 2 least-covered schema(s) in scope. '
    + '6 further table(s) in those schemas are not listed. '
    + '48 more schema(s) are not shown — narrow the catalog/schema scope to inspect them.',
  rows: [
    { catalog: 'sales', schema: 'ops', table: 'events', description: 'No', columns: 2, column_comment_pct: 0, uncommented_columns: 'event_type, ts', tags: 'No' },
    { catalog: 'sales', schema: 'public', table: 'orders', description: 'No', columns: 4, column_comment_pct: 25, uncommented_columns: 'total_amount, ship_date, status', tags: 'No' },
    { catalog: 'sales', schema: 'public', table: 'customers', description: 'Yes', columns: 5, column_comment_pct: 100, uncommented_columns: '—', tags: 'Yes' },
  ],
};

const schemaDrill: DrillDown = {
  title: 'Comment coverage by schema (worst first)',
  columns: [
    { key: 'catalog', label: 'Catalog' },
    { key: 'schema', label: 'Schema' },
    { key: 'tables', label: 'Tables' },
    { key: 'table_comment_pct', label: 'Tables commented', unit: '%' },
    { key: 'column_comment_pct', label: 'Columns commented', unit: '%' },
  ],
  dimensions: ['catalog', 'schema'],
  rows: [{ catalog: 'sales', schema: 'ops', tables: 1, table_comment_pct: 0, column_comment_pct: 0 }],
};

const config: AppConfig = {
  app_name: 'gor',
  brand_name: 'Databricks',
  workspace_id: '1',
  level_labels: [],
  pillars: [],
  ai_models: [],
  default_model: '',
  lakebase_enabled: false,
  genie_space_configured: false,
  assess_catalogs: [],
};

function metadataPillar(overrides: Partial<PillarScore> = {}): PillarScore {
  return {
    key: 'metadata',
    name: 'Metadata Richness',
    short: '',
    capability: 'metadata',
    weight: 16,
    score: 40,
    technical_score: 40,
    level: 2,
    level_label: '',
    available: true,
    note: null,
    signals: [],
    gaps: [],
    best_practices: [],
    summary: '',
    metrics: {},
    identity: null,
    drill_down: schemaDrill,
    table_detail: tableDetail,
    source_queries: [],
    unavailable_reason: null,
    ...overrides,
  };
}

// Find the table row whose first cell (the catalog column) belongs to `table`, by
// locating the row that contains the table name, then asserting within it.
function rowFor(table: string): HTMLElement {
  const cell = screen.getByText(table);
  const tr = cell.closest('tr');
  if (!tr) throw new Error(`no row for ${table}`);
  return tr as HTMLElement;
}

describe('DrillDownModal — per-table metadata detail (#201)', () => {
  it('names the uncommented columns on the correct table row (row-specific)', () => {
    render(
      <DrillDownModal
        pillarName="Metadata Richness"
        pillarKey="metadata-tables"
        drill={tableDetail}
        queries={[]}
        onClose={() => {}}
      />,
    );
    expect(screen.getByText(/Per-table metadata \(worst first\)/)).toBeTruthy();
    // The specific missing column NAMES appear on the row for THAT table, not merely
    // somewhere in the markup (finding 1 + the non-blocking row-specific ask).
    expect(within(rowFor('orders')).getByText('total_amount, ship_date, status')).toBeTruthy();
    expect(within(rowFor('orders')).getByText('25%')).toBeTruthy();
    expect(within(rowFor('events')).getByText('event_type, ts')).toBeTruthy();
    // The fully-covered table lists no uncommented columns (—) and is both described
    // and tagged (two "Yes" cells: Description and Tags).
    expect(within(rowFor('customers')).getByText('—')).toBeTruthy();
    expect(within(rowFor('customers')).getAllByText('Yes').length).toBe(2);
  });

  it('surfaces the "results limited" disclosure for omitted schemas/tables (#201)', () => {
    render(
      <DrillDownModal
        pillarName="Metadata Richness"
        pillarKey="metadata-tables"
        drill={tableDetail}
        queries={[]}
        onClose={() => {}}
      />,
    );
    expect(screen.getByText(/48 more schema\(s\) are not shown/)).toBeTruthy();
    expect(screen.getByText(/6 further table\(s\) in those schemas are not listed/)).toBeTruthy();
    // The generic capped-rows banner also reports the true total.
    expect(screen.getByText(/of 9/)).toBeTruthy();
  });
});

// Long uncommented-column lists used to wrap to many lines and make each table row
// very tall (#201 review feedback). They now render as one compact row: the first few
// names inline with a "+N more" affordance that expands to the full list.
const longDetail: DrillDown = {
  title: 'Per-table metadata (worst first)',
  columns: [
    { key: 'table', label: 'Table' },
    { key: 'uncommented_columns', label: 'Uncommented columns' },
  ],
  rows: [
    // 7 names, no server marker: shows the first 3 + "+4 more".
    { table: 'wide', uncommented_columns: 'c1, c2, c3, c4, c5, c6, c7' },
    // 4 names the server already capped with its own "(+6 more)": the two markers must
    // fold into a single "+7 more" — 1 name hidden inline (4 shown minus the 3 cap) + 6
    // the server already dropped = 7.
    { table: 'server_capped', uncommented_columns: 'a, b, c, d (+6 more)' },
    // Short list and the two sentinels (fully covered "—", and "N uncommented" when the
    // column names could not be read) render verbatim with no affordance.
    { table: 'short', uncommented_columns: 'x, y' },
    { table: 'none', uncommented_columns: '—' },
    { table: 'unread', uncommented_columns: '5 uncommented' },
  ],
};

describe('DrillDownModal — long uncommented-column list truncation (#201 feedback)', () => {
  function renderLong() {
    render(
      <DrillDownModal
        pillarName="Metadata Richness"
        pillarKey="metadata-tables"
        drill={longDetail}
        queries={[]}
        onClose={() => {}}
      />,
    );
  }

  it('truncates a long list to the first few names with a "+N more" affordance', () => {
    renderLong();
    const row = within(rowFor('wide'));
    // Only the first 3 names are shown inline; the 4th-7th are hidden until expanded.
    expect(row.getByText('c1, c2, c3')).toBeTruthy();
    expect(row.queryByText('c1, c2, c3, c4, c5, c6, c7')).toBeNull();
    expect(row.getByText('+4 more')).toBeTruthy();
  });

  it('folds the server-side "(+N more)" marker into the inline count (correct N)', () => {
    renderLong();
    const row = within(rowFor('server_capped'));
    expect(row.getByText('a, b, c')).toBeTruthy();
    // 1 name hidden inline + 6 the server already dropped = 7, not two stacked markers.
    expect(row.getByText('+7 more')).toBeTruthy();
    expect(row.queryByText(/\+6 more/)).toBeNull();
  });

  it('shows a short list and the "—" / "N uncommented" sentinels in full with no "+N more"', () => {
    renderLong();
    const shortRow = within(rowFor('short'));
    expect(shortRow.getByText('x, y')).toBeTruthy();
    expect(shortRow.queryByRole('button', { name: /more/i })).toBeNull();
    const noneRow = within(rowFor('none'));
    expect(noneRow.getByText('—')).toBeTruthy();
    expect(noneRow.queryByRole('button', { name: /more/i })).toBeNull();
    // "N uncommented" (column names unavailable) is a passthrough sentinel, not a list.
    const unreadRow = within(rowFor('unread'));
    expect(unreadRow.getByText('5 uncommented')).toBeTruthy();
    expect(unreadRow.queryByRole('button', { name: /more/i })).toBeNull();
  });

  it('expands to the full list when "+N more" is clicked, then collapses again', () => {
    renderLong();
    fireEvent.click(within(rowFor('wide')).getByText('+4 more'));
    // The complete name list is now visible, with a "Show less" control to re-collapse.
    expect(within(rowFor('wide')).getByText('c1, c2, c3, c4, c5, c6, c7')).toBeTruthy();
    fireEvent.click(within(rowFor('wide')).getByText('Show less'));
    expect(within(rowFor('wide')).getByText('+4 more')).toBeTruthy();
    expect(within(rowFor('wide')).queryByText('c1, c2, c3, c4, c5, c6, c7')).toBeNull();
  });
});

describe('PillarDetail — per-table detail entry point (#201)', () => {
  it('opens the per-table detail modal when its button is clicked (interaction)', () => {
    render(<PillarDetail pillar={metadataPillar()} config={config} />);
    // Before clicking, the per-table rows are not mounted.
    expect(screen.queryByText('total_amount, ship_date, status')).toBeNull();
    // The schema-level entry point is preserved alongside the new per-table button.
    expect(screen.getByRole('button', { name: /Drill down \(1\)/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Per-table detail \(3\)/ }));
    // The per-table drill-down (not the schema one) is now open with the column names.
    expect(screen.getByText(/Per-table metadata \(worst first\)/)).toBeTruthy();
    expect(within(rowFor('orders')).getByText('total_amount, ship_date, status')).toBeTruthy();
  });

  it('shows no per-table button when the detail is absent (other pillars / older snapshots)', () => {
    render(<PillarDetail pillar={metadataPillar({ table_detail: null })} config={config} />);
    expect(screen.getByRole('button', { name: /Drill down \(1\)/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Per-table detail/ })).toBeNull();
  });
});
