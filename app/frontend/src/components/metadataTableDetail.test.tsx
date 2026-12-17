import { describe, it, expect } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { createElement } from 'react';
import DrillDownModal from './DrillDownModal';
import PillarDetail from './PillarDetail';
import type { AppConfig, DrillDown, PillarScore } from '../types';

// Per-table metadata detail (#201): beneath the schema-level comment-coverage
// percentages, a second drill-down lists the specific tables (and how many of their
// columns) that lack a description, column comments, or governed tags, so a user can
// identify exactly which tables make up the uncovered portion.

const tableDetail: DrillDown = {
  title: 'Per-table metadata (worst first)',
  columns: [
    { key: 'catalog', label: 'Catalog' },
    { key: 'schema', label: 'Schema' },
    { key: 'table', label: 'Table' },
    { key: 'description', label: 'Description' },
    { key: 'columns', label: 'Columns' },
    { key: 'column_comment_pct', label: 'Columns commented', unit: '%' },
    { key: 'tags', label: 'Tags' },
  ],
  dimensions: ['catalog', 'schema'],
  rows: [
    { catalog: 'sales', schema: 'ops', table: 'events', description: 'No', columns: 2, column_comment_pct: 0, tags: 'No' },
    { catalog: 'sales', schema: 'public', table: 'orders', description: 'No', columns: 4, column_comment_pct: 25, tags: 'No' },
    { catalog: 'sales', schema: 'public', table: 'customers', description: 'Yes', columns: 5, column_comment_pct: 100, tags: 'Yes' },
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

describe('DrillDownModal — per-table metadata detail (#201)', () => {
  it('renders one row per table with description, column coverage and tag status', () => {
    const html = renderToStaticMarkup(
      createElement(DrillDownModal, {
        pillarName: 'Metadata Richness',
        pillarKey: 'metadata-tables',
        drill: tableDetail,
        queries: [],
        onClose: () => {},
      }),
    );
    expect(html).toContain('Per-table metadata (worst first)');
    for (const t of ['events', 'orders', 'customers']) expect(html).toContain(t);
    // The uncovered tables are clearly flagged as missing a description, and column
    // coverage is shown per table so the user sees which columns lack comments.
    expect(html).toContain('No');
    expect(html).toContain('25%');
    expect(html).toContain('100%');
    // Slice-by filters for catalog and schema let the user focus on one schema.
    expect(html).toContain('Catalog');
    expect(html).toContain('Schema');
  });
});

describe('PillarDetail — per-table detail entry point (#201)', () => {
  it('offers a per-table drill-down button alongside the preserved schema-level one', () => {
    const html = renderToStaticMarkup(
      createElement(PillarDetail, { pillar: metadataPillar(), config }),
    );
    // The schema-level summary is preserved as the entry point...
    expect(html).toContain('Drill down (1)');
    // ...and a per-table breakdown is offered as the next level down.
    expect(html).toContain('Per-table detail (3)');
  });

  it('shows no per-table button when the detail is absent (other pillars / older snapshots)', () => {
    const html = renderToStaticMarkup(
      createElement(PillarDetail, { pillar: metadataPillar({ table_detail: null }), config }),
    );
    expect(html).toContain('Drill down (1)');
    expect(html).not.toContain('Per-table detail');
  });
});
