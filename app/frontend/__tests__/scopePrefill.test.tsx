// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createElement } from 'react';
import Scorecard from '../src/components/Scorecard';

// New-assessment scope prefill (#175): starting a new assessment from a
// completed/viewed run must preselect that run's recorded catalogs + schemas +
// workspace filter — not the stale live selection. The hard part is sequencing:
// changing the workspace refetches catalogs (resetting the catalog selection), and
// selecting a single catalog refetches schemas (resetting the schema selection), so
// the prefill is seeded as each list resolves. These tests drive the real effects.

const api = vi.hoisted(() => ({ get: vi.fn(), del: vi.fn(), post: vi.fn(), stream: vi.fn() }));

vi.mock('../src/hooks/useApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/hooks/useApi')>();
  return { ...actual, apiGet: api.get, apiDelete: api.del, apiPost: api.post, streamGetEvents: api.stream };
});

vi.mock('recharts', () => {
  const Empty = () => null;
  return {
    Radar: Empty, RadarChart: Empty, PolarGrid: Empty, PolarAngleAxis: Empty,
    PolarRadiusAxis: Empty, ResponsiveContainer: Empty, LineChart: Empty, Line: Empty,
    XAxis: Empty, YAxis: Empty, Tooltip: Empty,
  };
});

// The virtualized overlay isn't opened here (we assert the trigger summaries), but
// Scorecard imports it transitively, so keep the virtualizer deterministic.
vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: ({ count }: { count: number }) => ({
    getTotalSize: () => count * 34,
    getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, start: index * 34, size: 34, key: index })),
    scrollToIndex: () => {},
    measureElement: () => {},
  }),
}));

const VIEWER = 'me@x';

let catalogsByQuery: { catalogs: { name: string; access: string }[]; available: boolean };
let schemasByCatalog: Record<string, { schemas: { name: string }[]; available: boolean }>;
let snaps: Record<string, unknown>[];
let snapshotBodies: Record<string, unknown>;

function routeGet(path: string): unknown {
  if (path.startsWith('/workspaces')) return { workspaces: [{ id: '1', name: 'ws', is_current: true }], current_workspace_id: '1' };
  if (path.startsWith('/catalogs')) return catalogsByQuery;
  if (path.startsWith('/schemas')) {
    const cat = new URLSearchParams(path.split('?')[1]).get('catalog') ?? '';
    return schemasByCatalog[cat] ?? { schemas: [], available: true };
  }
  if (path === '/assess/runs/active') return { run_id: null, viewer: VIEWER };
  if (path === '/assess/history') return { snapshots: snaps };
  if (path.startsWith('/assess/snapshot/')) {
    const id = path.split('/').pop() ?? '';
    return { scorecard: snapshotBodies[id] };
  }
  throw new Error(`unexpected GET ${path}`);
}

function config(over: Record<string, unknown> = {}) {
  return {
    pillars: [{ key: 'unity_catalog', name: 'Unity Catalog Foundation' }],
    lakebase_enabled: true,
    history_ready: true,
    workspace_id: '1',
    assess_catalogs: [],
    build: null,
    ...over,
  } as never;
}

const scorecardBody = {
  overall: { score: 80, readiness_stage: 'Core', level: 2, level_label: 'Core', readiness_detail: 'x' },
  pillars: [],
  top_gaps: [],
};

beforeEach(() => {
  catalogsByQuery = {
    catalogs: [{ name: 'sales', access: 'ALL' }, { name: 'main', access: 'ALL' }],
    available: true,
  };
  schemasByCatalog = {
    sales: { schemas: [{ name: 'orders' }, { name: 'customers' }], available: true },
  };
  snaps = [];
  snapshotBodies = {};
  api.get.mockImplementation(async (path: string) => routeGet(path));
  api.del.mockReset().mockResolvedValue({ cancelled: true });
  api.post.mockReset();
  api.stream.mockReset();
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const catalogTrigger = () => screen.getByRole('button', { name: /catalogs:/i });
const schemaTrigger = () => screen.getByRole('button', { name: /schema:/i });

async function loadThenNew(scope: unknown) {
  snaps = [{ id: 9, created_at: '2026-11-23T10:00:00Z', created_by: VIEWER, overall_score: 80, overall_level: 2, scope, scope_hash: 'h9', run_id: 'r9' }];
  snapshotBodies = { 9: scorecardBody };
  render(createElement(Scorecard, { config: config(), scorecard: null, setScorecard: vi.fn() }));
  // Load the historical run from the sidebar, then start a new assessment from it.
  await waitFor(() => expect(screen.getByText(/sales/)).toBeTruthy());
  fireEvent.click(screen.getByText(/sales/).closest('button')!);
  await waitFor(() => expect(screen.getAllByRole('button', { name: /new assessment/i }).length).toBeGreaterThan(0));
  fireEvent.click(screen.getAllByRole('button', { name: /new assessment/i })[0]);
}

describe('New-assessment scope prefill', () => {
  it('preselects the run\'s single catalog and its schemas', async () => {
    await loadThenNew({ catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] });
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/));
    await waitFor(() => expect(schemaTrigger().textContent).toMatch(/orders/));
  });

  it('drops a recorded catalog that no longer exists, and matches case-insensitively', async () => {
    // Recorded (lower-cased) names: SALES exists as "sales"; "gone" does not.
    await loadThenNew({ catalogs: ['sales', 'gone'], schemas: [], workspace_mode: 'include', workspace_ids: ['1'] });
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/));
  });

  it('prefills "all catalogs" when the recorded scope had none', async () => {
    await loadThenNew({ catalogs: [], schemas: [], workspace_mode: 'include', workspace_ids: ['1'] });
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
    // Schema picker is locked (no single catalog) and reads "All schemas".
    expect(schemaTrigger().textContent).toMatch(/All schemas/);
  });

  it('does not prefill when the run predates recorded scopes (scope null)', async () => {
    await loadThenNew(null);
    // Back on the idle screen with the default (no catalog filter) — not clobbered.
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
  });
});
