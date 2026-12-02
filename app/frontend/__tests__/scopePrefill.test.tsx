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
// the prefill is seeded as each list resolves and guarded against stale / out-of-order
// responses. These tests drive the real effects (no virtualization library involved).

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

const VIEWER = 'me@x';

type Deferred = { path: string; resolve: (v: unknown) => void; reject: (e: unknown) => void; promise: Promise<unknown> };
function defer(path: string): Deferred {
  let resolve!: (v: unknown) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<unknown>((res, rej) => { resolve = res; reject = rej; });
  return { path, resolve, reject, promise };
}

// Test-controlled data + optional manual (deferred) fetch mode for /catalogs & /schemas.
let catalogData: { catalogs: { name: string; access: string }[]; available: boolean };
let schemaData: Record<string, { schemas: { name: string }[]; available: boolean }>;
let manual: boolean;
let catalogCalls: Deferred[];
let schemaCalls: Deferred[];
let snaps: Record<string, unknown>[];
let snapshotBodies: Record<string, unknown>;

function schemasFor(path: string) {
  const cat = new URLSearchParams(path.split('?')[1] ?? '').get('catalog') ?? '';
  return schemaData[cat] ?? { schemas: [], available: true };
}

function routeGet(path: string): unknown {
  if (path.startsWith('/workspaces')) return { workspaces: [{ id: '1', name: 'ws', is_current: true }], current_workspace_id: '1' };
  if (path.startsWith('/catalogs')) {
    if (!manual) return catalogData;
    const d = defer(path); catalogCalls.push(d); return d.promise;
  }
  if (path.startsWith('/schemas')) {
    if (!manual) return schemasFor(path);
    const d = defer(path); schemaCalls.push(d); return d.promise;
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

function snapshot(id: number, scope: unknown) {
  return { id, created_at: '2026-11-23T10:00:00Z', created_by: VIEWER, overall_score: 80, overall_level: 2, scope, scope_hash: `h${id}`, run_id: `r${id}` };
}

beforeEach(() => {
  catalogData = { catalogs: [{ name: 'sales', access: 'ALL' }, { name: 'main', access: 'ALL' }], available: true };
  schemaData = {
    sales: { schemas: [{ name: 'orders' }, { name: 'customers' }], available: true },
    main: { schemas: [], available: true },
  };
  manual = false;
  catalogCalls = [];
  schemaCalls = [];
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
const runButton = () => screen.getByRole('button', { name: /run assessment/i }) as HTMLButtonElement;
const newButtons = () => screen.getAllByRole('button', { name: /new assessment/i });

function mount(snapshots: Record<string, unknown>[], bodies: Record<string, unknown> = {}) {
  snaps = snapshots;
  snapshotBodies = { ...Object.fromEntries(snapshots.map((s: any) => [String(s.id), scorecardBody])), ...bodies };
  render(createElement(Scorecard, { config: config(), scorecard: null, setScorecard: vi.fn() }));
}

async function loadSnapshotRow(id: number) {
  // The sidebar lists one row per snapshot; click the row for this id, then wait for
  // the results view (Export PDF only renders once the snapshot has loaded).
  const row = screen.getAllByTestId('history-scope').map((el) => el.closest('button')!).find(Boolean)!;
  fireEvent.click(row);
  await waitFor(() => expect(screen.getByRole('button', { name: /export pdf/i })).toBeTruthy());
  void id;
}

describe('New-assessment scope prefill (auto responses)', () => {
  it("preselects the run's single catalog and its schemas", async () => {
    mount([snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/));
    await waitFor(() => expect(schemaTrigger().textContent).toMatch(/orders/));
  });

  it('matches case-insensitively and drops a catalog that no longer exists', async () => {
    mount([snapshot(9, { catalogs: ['SALES', 'gone'], schemas: [], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/));
  });

  it('prefills "all catalogs" when the recorded scope had none', async () => {
    mount([snapshot(9, { catalogs: [], schemas: [], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
    expect(schemaTrigger().textContent).toMatch(/All schemas/);
  });

  it('does not prefill when the run predates recorded scopes (scope null)', async () => {
    mount([snapshot(9, null)]);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
  });

  it('re-seeds schemas on same-catalog restoration (prefilled catalog equals prior)', async () => {
    mount([
      snapshot(10, { catalogs: ['sales'], schemas: ['customers'], workspace_mode: 'include', workspace_ids: ['1'] }),
      snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] }),
    ]);
    await waitFor(() => expect(screen.getAllByTestId('history-scope').length).toBe(2));
    // snaps order: index 0 = run 10 (sales/customers), index 1 = run 9 (sales/orders).
    // First restore run 9: catalog = sales, schema = orders.
    fireEvent.click(screen.getAllByTestId('history-scope')[1].closest('button')!);
    await waitFor(() => expect(screen.getByRole('button', { name: /export pdf/i })).toBeTruthy());
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(schemaTrigger().textContent).toMatch(/orders/));
    // Now restore run 10 (same catalog, different schema): schema must become customers.
    await waitFor(() => expect(screen.getAllByTestId('history-scope').length).toBe(2));
    fireEvent.click(screen.getAllByTestId('history-scope')[0].closest('button')!);
    await waitFor(() => expect(screen.getByRole('button', { name: /export pdf/i })).toBeTruthy());
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(schemaTrigger().textContent).toMatch(/customers/));
    expect(schemaTrigger().textContent).not.toMatch(/orders/);
    expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/);
  });
});

describe('New-assessment scope prefill (Run gating)', () => {
  it('disables Run until the scope restore completes, then enables it', async () => {
    manual = true;
    mount([snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] })]);
    // Resolve the mount /catalogs load so the snapshot can be loaded.
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    catalogCalls[0].resolve(catalogData);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);

    fireEvent.click(newButtons()[0]);
    // Restore in flight: Run is disabled and the restoring note is shown.
    await waitFor(() => expect(screen.getByTestId('prefill-restoring')).toBeTruthy());
    expect(runButton().disabled).toBe(true);

    // Resolve catalogs, then schemas; only then is Run enabled again.
    await waitFor(() => expect(catalogCalls.length).toBe(2));
    catalogCalls[1].resolve(catalogData);
    await waitFor(() => expect(schemaCalls.length).toBe(1));
    schemaCalls[0].resolve(schemaData.sales);
    await waitFor(() => expect(runButton().disabled).toBe(false));
    expect(screen.queryByTestId('prefill-restoring')).toBeNull();
    expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/);
    expect(schemaTrigger().textContent).toMatch(/orders/);
  });
});

describe('New-assessment scope prefill (stale / out-of-order responses)', () => {
  it('ignores a stale initial /catalogs response so it cannot clobber a newer prefill', async () => {
    manual = true;
    mount([snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] })]);
    // The initial (mount) /catalogs request is still pending.
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    // New triggers a second /catalogs request (the current one).
    await waitFor(() => expect(catalogCalls.length).toBe(2));
    // The STALE initial response resolves first — it must be ignored.
    catalogCalls[0].resolve(catalogData);
    // The current response resolves and seeds the prefill.
    catalogCalls[1].resolve(catalogData);
    await waitFor(() => expect(schemaCalls.length).toBe(1));
    schemaCalls[0].resolve(schemaData.sales);
    await waitFor(() => expect(schemaTrigger().textContent).toMatch(/orders/));
    expect(catalogTrigger().textContent).toMatch(/1 of 2 catalogs/);
    expect(runButton().disabled).toBe(false);
  });

  it('a failed /catalogs restore clears the gate so Run is usable again', async () => {
    manual = true;
    mount([snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    catalogCalls[0].resolve(catalogData);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogCalls.length).toBe(2));
    catalogCalls[1].reject(new Error('boom'));
    await waitFor(() => expect(runButton().disabled).toBe(false));
    expect(screen.queryByTestId('prefill-restoring')).toBeNull();
  });

  it('a superseding New (scope change mid-prefill) wins over the earlier stale restore', async () => {
    manual = true;
    mount([
      snapshot(10, { catalogs: [], schemas: [], workspace_mode: 'include', workspace_ids: ['1'] }),
      snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] }),
    ]);
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    catalogCalls[0].resolve(catalogData); // mount load
    await waitFor(() => expect(screen.getAllByTestId('history-scope').length).toBe(2));
    // Load run 9 (sales/orders) and start a New restore — but don't resolve it yet.
    fireEvent.click(screen.getAllByTestId('history-scope')[1].closest('button')!);
    await waitFor(() => expect(screen.getByRole('button', { name: /export pdf/i })).toBeTruthy());
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogCalls.length).toBe(2)); // restore #1 (sales) pending

    // Load run 10 (all catalogs) and start a second New — this supersedes restore #1.
    fireEvent.click(screen.getAllByTestId('history-scope')[0].closest('button')!);
    await waitFor(() => expect(screen.getByRole('button', { name: /export pdf/i })).toBeTruthy());
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(catalogCalls.length).toBe(3)); // restore #2 (all) pending

    // The stale restore #1 resolves first — it must NOT win.
    catalogCalls[1].resolve(catalogData);
    // The current restore #2 resolves → "all catalogs".
    catalogCalls[2].resolve(catalogData);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
    expect(catalogTrigger().textContent).not.toMatch(/1 of 2 catalogs/);
    await waitFor(() => expect(runButton().disabled).toBe(false));
  });
});
