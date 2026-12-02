// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

const catalogTrigger = () => screen.getByRole('button', { name: /catalogs:/i }) as HTMLButtonElement;
const schemaTrigger = () => screen.getByRole('button', { name: /schema:/i }) as HTMLButtonElement;
const runButton = () => screen.getByRole('button', { name: /run assessment/i }) as HTMLButtonElement;
const newButtons = () => screen.getAllByRole('button', { name: /new assessment/i }) as HTMLButtonElement[];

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

});

describe('New-assessment scope prefill (freeze scope editing during restore)', () => {
  it('disables the catalog + schema pickers, New, and Run through both restore phases, then re-enables them', async () => {
    manual = true;
    mount([snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    catalogCalls[0].resolve(catalogData);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);

    // Catalog-restore phase: scope editing (catalog + schema) + New + Run all frozen.
    await waitFor(() => expect(screen.getByTestId('prefill-restoring')).toBeTruthy());
    expect(catalogTrigger().disabled).toBe(true);
    expect(schemaTrigger().disabled).toBe(true);
    expect(newButtons().every((b) => b.disabled)).toBe(true);
    expect(runButton().disabled).toBe(true);

    // Resolve catalogs → enter the schema-restore phase (single catalog selected):
    // the schema picker is frozen by `prefilling`, not merely locked, and stays so.
    await waitFor(() => expect(catalogCalls.length).toBe(2));
    catalogCalls[1].resolve(catalogData);
    await waitFor(() => expect(schemaCalls.length).toBe(1));
    expect(catalogTrigger().disabled).toBe(true);
    expect(schemaTrigger().disabled).toBe(true);
    expect(newButtons().every((b) => b.disabled)).toBe(true);
    expect(runButton().disabled).toBe(true);

    // Resolve schemas → restore done: everything re-enabled, nothing stuck.
    schemaCalls[0].resolve(schemaData.sales);
    await waitFor(() => expect(runButton().disabled).toBe(false));
    expect(catalogTrigger().disabled).toBe(false);
    expect(schemaTrigger().disabled).toBe(false);
    expect(newButtons().some((b) => !b.disabled)).toBe(true);
    expect(screen.queryByTestId('prefill-restoring')).toBeNull();
    expect(schemaTrigger().textContent).toMatch(/orders/);
  });

  it('prevents a second New while a restore is pending (New disabled), and never gets stuck', async () => {
    manual = true;
    mount([snapshot(9, { catalogs: ['sales'], schemas: ['orders'], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    catalogCalls[0].resolve(catalogData);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    await waitFor(() => expect(screen.getByTestId('prefill-restoring')).toBeTruthy());

    // A second New is disabled; a click is a no-op, so no second restore starts.
    expect(newButtons().every((b) => b.disabled)).toBe(true);
    fireEvent.click(newButtons()[0]);
    expect(catalogCalls.length).toBe(2); // only mount + restore #1; no third request

    // The in-flight restore completes normally and ungates Run.
    catalogCalls[1].resolve(catalogData);
    await waitFor(() => expect(schemaCalls.length).toBe(1));
    schemaCalls[0].resolve(schemaData.sales);
    await waitFor(() => expect(runButton().disabled).toBe(false));
    expect(screen.queryByTestId('prefill-restoring')).toBeNull();
  });

  it('settles with no stuck prefill when the recorded scope has multiple catalogs', async () => {
    mount([snapshot(9, { catalogs: ['sales', 'main'], schemas: [], workspace_mode: 'include', workspace_ids: ['1'] })]);
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9);
    fireEvent.click(newButtons()[0]);
    // Both catalogs selected renders as "All 2 catalogs" (every-catalog summary).
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
    await waitFor(() => expect(runButton().disabled).toBe(false));
    expect(screen.queryByTestId('prefill-restoring')).toBeNull();
    // Open the picker to confirm this is both explicitly selected (not the empty = all
    // default): the dropdown reports "2 selected", not "assessing all".
    fireEvent.click(catalogTrigger());
    expect(screen.getByText(/2 selected/)).toBeTruthy();
  });
});

describe('Schema request supersede (non-prefill catalog switching)', () => {
  it('ignores a stale /schemas response for a catalog the user has left', async () => {
    manual = true;
    mount([]); // no history needed; exercise plain catalog switching
    await waitFor(() => expect(catalogCalls.length).toBe(1));
    catalogCalls[0].resolve(catalogData); // [sales, main]
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));

    // Open the catalog dropdown and pick only 'sales' → a /schemas request for sales.
    fireEvent.click(catalogTrigger());
    fireEvent.click(screen.getByRole('button', { name: /^sales$/i }));
    await waitFor(() => expect(schemaCalls.length).toBe(1));

    // Switch to only 'main' (clear sales, then select main) → a /schemas for main.
    fireEvent.click(screen.getByRole('button', { name: /^sales$/i })); // → []
    fireEvent.click(screen.getByRole('button', { name: /^main$/i })); // → [main]
    await waitFor(() => expect(schemaCalls.length).toBe(2));

    // Resolve the CURRENT ('main') request first so 'main' schemas land, THEN let the
    // stale 'sales' response arrive late: the generation guard must drop it so it can't
    // overwrite 'main'. (Resolving stale-first would pass even without the guard.)
    schemaCalls[1].resolve({ schemas: [{ name: 'events' }], available: true }); // main: 1 schema
    await waitFor(() => expect(schemaTrigger().textContent).toMatch(/All 1 schemas/));

    // Resolve the stale 'sales' response and FULLY flush it inside act(): await the
    // mock promise's adoption, the fetch `.then` handler, and any React state update it
    // would (wrongly) trigger — so the stale handler definitely RUNS and is rejected by
    // the generation guard before we assert. A bare `await Promise.resolve()` only ticks
    // one microtask and could assert before a broken handler applied the stale data.
    await act(async () => {
      schemaCalls[0].resolve(schemaData.sales); // sales: 2 schemas — stale, must be ignored
      await schemaCalls[0].promise; // adoption of the resolved value
      // A few extra turns to let the apiGet async wrapper's `.then` chain and any
      // resulting setState settle.
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    // The generation guard dropped the stale response: 'main' schemas survive unchanged.
    expect(schemaTrigger().textContent).toMatch(/All 1 schemas/);
    expect(schemaTrigger().textContent).not.toMatch(/All 2 schemas/);
  });
});

describe('Ordinary New does not strand an in-flight option fetch', () => {
  it('(a) New from idle with a pending /catalogs still populates the picker', async () => {
    manual = true;
    mount([]); // idle, no history, no restore active
    await waitFor(() => expect(catalogCalls.length).toBe(1)); // mount /catalogs pending
    // New from idle: no restore is active, so it must neither invalidate the in-flight
    // fetch (no generation bump) nor start a replacement request.
    fireEvent.click(newButtons()[0]);
    expect(catalogCalls.length).toBe(1);
    // The original /catalogs response lands and populates the picker (no stuck loading).
    catalogCalls[0].resolve(catalogData);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
    expect(catalogTrigger().textContent).not.toMatch(/Loading/);
  });

  it('(b) New from a null-scope snapshot with a pending /catalogs still populates the picker', async () => {
    manual = true;
    mount([snapshot(9, null)]); // snapshot predates recorded scopes
    await waitFor(() => expect(catalogCalls.length).toBe(1)); // mount /catalogs pending
    await waitFor(() => expect(screen.getByTestId('history-scope')).toBeTruthy());
    await loadSnapshotRow(9); // load it (does not depend on /catalogs)
    fireEvent.click(newButtons()[0]); // null scope → no restore → cancelPrefill is a no-op
    expect(catalogCalls.length).toBe(1); // in-flight fetch not invalidated, no new request
    catalogCalls[0].resolve(catalogData);
    await waitFor(() => expect(catalogTrigger().textContent).toMatch(/All 2 catalogs/));
    expect(catalogTrigger().textContent).not.toMatch(/Loading/);
  });
});
