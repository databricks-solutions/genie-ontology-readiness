// @vitest-environment node
import { describe, it, expect } from 'vitest';
import { buildAssessBody } from './assessBody';
import type { WorkspaceFilterValue } from '../types';

// #193 constraints #1 and #4. The UI picker rework must NOT change what a given
// selection sends, nor the scope + 16-char hash the backend derives from it. These
// tests lock both ends of that contract:
//   1. the exact POST /api/assess/runs body built from a selection (the real util), and
//   2. that an *equivalent* selection (reordered / re-cased / padded names) normalizes to
//      a byte-identical scope and the same sha256[:16] hash.
//
// The canonical scope + hash are computed on the server (app/server/scope.py). The hash
// is NOT produced in the frontend in production — the frontend sends the raw body and the
// server canonicalizes it. `normalizeScope`/`scopeHash` below faithfully mirror
// `app/server/scope.py` (GENIE_AUDIT_LOOKBACK_DAYS = 30, from server/signal_spec.py) so a
// drift in what the picker emits would move the hash and fail here. The expected hashes
// are hard-coded from the real Python implementation.

const WS: WorkspaceFilterValue = { mode: 'include', workspace_ids: ['123'] };
const GENIE_AUDIT_LOOKBACK_DAYS = 30;

interface NormalizedScope {
  catalogs: string[];
  schemas: string[];
  workspace_mode: 'include' | 'exclude' | null;
  workspace_ids: string[];
  genie_audit_lookback_days: number;
}

/** Mirror of server/scope.py `normalize_scope`. */
function normalizeScope(
  catalogs: string[] | null,
  schemas: string[] | null,
  wf: { mode?: string; workspace_ids?: string[] } | null,
  envCatalogs: string[] | null = null,
): NormalizedScope {
  const w = wf ?? {};
  const ids = [...new Set((w.workspace_ids ?? []).map((i) => String(i).trim()).filter(Boolean))].sort();
  const mode = ids.length ? (w.mode === 'exclude' ? 'exclude' : 'include') : null;
  let requested = (catalogs ?? []).filter((c) => c && c.trim());
  if (requested.length === 0 && !(mode === 'include' && ids.length)) {
    requested = (envCatalogs ?? []).filter((c) => c && c.trim());
  }
  const cats = [...new Set(requested.map((c) => c.trim().toLowerCase()))].sort();
  const schs =
    cats.length === 1
      ? [...new Set((schemas ?? []).filter((s) => s && s.trim()).map((s) => s.trim().toLowerCase()))].sort()
      : [];
  return {
    catalogs: cats,
    schemas: schs,
    workspace_mode: mode,
    workspace_ids: ids,
    genie_audit_lookback_days: GENIE_AUDIT_LOOKBACK_DAYS,
  };
}

/** Canonical JSON matching Python json.dumps(sort_keys=True, separators=(",",":")). */
function canonicalJSON(obj: NormalizedScope): string {
  const keys = Object.keys(obj).sort();
  const rec = obj as unknown as Record<string, unknown>;
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + JSON.stringify(rec[k])).join(',') + '}';
}

/** Mirror of server/scope.py `scope_hash`: sha256 of the canonical JSON, first 16 hex. */
async function scopeHash(obj: NormalizedScope): Promise<string> {
  const data = new TextEncoder().encode(canonicalJSON(obj));
  const buf = await crypto.subtle.digest('SHA-256', data);
  const hex = [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('');
  return hex.slice(0, 16);
}

describe('buildAssessBody (POST /api/assess/runs body — constraint #1)', () => {
  it('produces the exact wire shape for a representative selection', () => {
    expect(buildAssessBody(WS, ['finance', 'sales'], [])).toEqual({
      workspace_filter: { mode: 'include', workspace_ids: ['123'] },
      catalogs: ['finance', 'sales'],
      schemas: [],
    });
  });

  it('Clear → catalogs: [] means "assess all" (constraint #2), never a dropped sentinel', () => {
    expect(buildAssessBody(WS, [], [])).toEqual({
      workspace_filter: { mode: 'include', workspace_ids: ['123'] },
      catalogs: [],
      schemas: [],
    });
  });

  it('passes schemas through for a single-catalog selection (constraint #3)', () => {
    expect(buildAssessBody(WS, ['sales'], ['gold', 'silver']).schemas).toEqual(['gold', 'silver']);
  });
});

describe('scope hash invariant (constraint #4 — trend/compare must not regress)', () => {
  it('two equivalent selections normalize identically and share one hash', async () => {
    const a = normalizeScope(['Sales', 'finance'], ['gold'], { mode: 'include', workspace_ids: ['123'] });
    // Same intent, differently ordered / cased / padded; schemas ignored (2 catalogs).
    const b = normalizeScope(['finance', 'SALES'], [], { mode: 'include', workspace_ids: [' 123 '] });
    expect(a).toEqual(b);
    expect(a).toEqual({
      catalogs: ['finance', 'sales'],
      schemas: [],
      workspace_mode: 'include',
      workspace_ids: ['123'],
      genie_audit_lookback_days: 30,
    });
    expect(await scopeHash(a)).toBe(await scopeHash(b));
    // Hard-coded from the real server/scope.py implementation.
    expect(await scopeHash(a)).toBe('d9111f5c4ba8dd34');
  });

  it('a single-catalog selection with schemas has its own stable hash', async () => {
    const c = normalizeScope(['sales'], ['Silver', 'gold'], { mode: 'include', workspace_ids: ['123'] });
    expect(c).toEqual({
      catalogs: ['sales'],
      schemas: ['gold', 'silver'],
      workspace_mode: 'include',
      workspace_ids: ['123'],
      genie_audit_lookback_days: 30,
    });
    expect(await scopeHash(c)).toBe('d5b3912fdcafffb0');
  });

  it('adding a catalog changes the hash (a different population is not the same trend)', async () => {
    const one = normalizeScope(['finance'], [], { mode: 'include', workspace_ids: ['123'] });
    const two = normalizeScope(['finance', 'sales'], [], { mode: 'include', workspace_ids: ['123'] });
    expect(await scopeHash(one)).not.toBe(await scopeHash(two));
  });
});
