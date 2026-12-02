// New-assessment scope prefill (#175): when a new assessment is started from a
// completed/viewed run, its recorded scope (catalogs, schemas, workspace filter)
// preselects the pickers. Names are matched case-insensitively — the backend's
// `normalize_scope` lower-cases every name, so a recorded scope never carries the
// picker's original casing — and selections that no longer exist among the freshly
// fetched options are silently dropped.

/** The subset of `selected` that still exists in `options`, mapped back to each
 *  option's actual casing. Case-insensitive, de-duplicated, recorded order preserved. */
export function intersectNames(selected: readonly string[], options: readonly string[]): string[] {
  const byLower = new Map<string, string>();
  for (const o of options) {
    const k = o.toLowerCase();
    // First occurrence wins so the actual casing is stable if options repeat.
    if (!byLower.has(k)) byLower.set(k, o);
  }
  const out: string[] = [];
  const seen = new Set<string>();
  for (const s of selected) {
    const actual = byLower.get(s.toLowerCase());
    if (actual && !seen.has(actual)) {
      out.push(actual);
      seen.add(actual);
    }
  }
  return out;
}
