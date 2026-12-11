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

// Python `sorted()` / `str` comparisons order by Unicode CODE POINT. JS default string
// comparison and `.sort()` order by UTF-16 CODE UNIT, which differs for astral characters
// (e.g. an emoji's lead surrogate 0xD83D sorts before a BMP char like U+F900 under code
// units, but after it under code points). Compare by code point to match Python exactly.
function codePointCompare(a: string, b: string): number {
  const ca = [...a];
  const cb = [...b];
  const n = Math.min(ca.length, cb.length);
  for (let i = 0; i < n; i++) {
    const da = ca[i].codePointAt(0)!;
    const db = cb[i].codePointAt(0)!;
    if (da !== db) return da - db;
  }
  return ca.length - cb.length;
}

/** Mirror of server/scope.py `normalize_scope` (sorts by code point, as Python does). */
function normalizeScope(
  catalogs: string[] | null,
  schemas: string[] | null,
  wf: { mode?: string; workspace_ids?: string[] } | null,
  envCatalogs: string[] | null = null,
): NormalizedScope {
  const w = wf ?? {};
  const ids = [...new Set((w.workspace_ids ?? []).map((i) => String(i).trim()).filter(Boolean))].sort(codePointCompare);
  const mode = ids.length ? (w.mode === 'exclude' ? 'exclude' : 'include') : null;
  let requested = (catalogs ?? []).filter((c) => c && c.trim());
  if (requested.length === 0 && !(mode === 'include' && ids.length)) {
    requested = (envCatalogs ?? []).filter((c) => c && c.trim());
  }
  const cats = [...new Set(requested.map((c) => c.trim().toLowerCase()))].sort(codePointCompare);
  const schs =
    cats.length === 1
      ? [...new Set((schemas ?? []).filter((s) => s && s.trim()).map((s) => s.trim().toLowerCase()))].sort(codePointCompare)
      : [];
  return {
    catalogs: cats,
    schemas: schs,
    workspace_mode: mode,
    workspace_ids: ids,
    genie_audit_lookback_days: GENIE_AUDIT_LOOKBACK_DAYS,
  };
}

/** JSON-encode a value exactly as Python json.dumps(..., ensure_ascii=True) would: start
 *  from JSON.stringify (quotes/backslashes/control chars) then escape every non-ASCII
 *  UTF-16 code unit as \uXXXX (astral chars become a surrogate pair, matching CPython). */
function jsonAscii(v: unknown): string {
  return JSON.stringify(v).replace(/[\u0080-￿]/g, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0'));
}

/** Canonical JSON matching Python json.dumps(sort_keys=True, separators=(",",":"),
 *  ensure_ascii=True). Scope keys are ASCII, so sorting them with the default comparator
 *  matches Python's code-point key order. */
function canonicalJSON(obj: NormalizedScope): string {
  const keys = Object.keys(obj).sort();
  const rec = obj as unknown as Record<string, unknown>;
  return '{' + keys.map((k) => jsonAscii(k) + ':' + jsonAscii(rec[k])).join(',') + '}';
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

  it('is faithful to Python for non-ASCII names (ensure_ascii escaping + code-point sort)', async () => {
    // café (U+00E9), 豈 (U+F900, a BMP char above the emoji lead surrogate 0xD83D), and
    // 😀 (U+1F600, astral). Code-point order is café < 豈 < 😀; a UTF-16 code-UNIT sort
    // would wrongly place 😀 before 豈. The expected canonical form escapes every
    // non-ASCII char (é→é, 豈→豈, 😀→😀) as Python's ensure_ascii does.
    const u = normalizeScope(['café', '豈x', '\u{1F600}y'], null, {
      mode: 'include',
      workspace_ids: ['123'],
    });
    expect(u.catalogs).toEqual(['café', '豈x', '\u{1F600}y']);
    expect(canonicalJSON(u)).toBe(
      '{"catalogs":["caf\\u00e9","\\uf900x","\\ud83d\\ude00y"],"genie_audit_lookback_days":30,"schemas":[],"workspace_ids":["123"],"workspace_mode":"include"}',
    );
    // Generated by running the real app/server/scope.py on this exact input.
    expect(await scopeHash(u)).toBe('bc33cfaeff395b48');
  });

  it('adding a catalog changes the hash (a different population is not the same trend)', async () => {
    const one = normalizeScope(['finance'], [], { mode: 'include', workspace_ids: ['123'] });
    const two = normalizeScope(['finance', 'sales'], [], { mode: 'include', workspace_ids: ['123'] });
    expect(await scopeHash(one)).not.toBe(await scopeHash(two));
  });
});
