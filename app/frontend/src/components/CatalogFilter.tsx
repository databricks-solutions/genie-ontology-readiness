import { useCallback, useMemo, useState } from 'react';
import { Database, ChevronDown, Loader2 } from 'lucide-react';
import type { CatalogInfo } from '../types';
import VirtualMultiSelectModal, { type RowBadge } from './VirtualMultiSelectModal';

// Shown (inside the picker modal) when the catalog list came from the SQL fallback
// (available === false): the app couldn't read the UC catalogs REST API with its current
// identity, so there's no binding info — no access badges and no automatic
// workspace->catalog scoping. The filter still works as a plain manual scope control.
// Binding-aware scoping needs the UC catalog/bindings API to be read by an identity
// authorized for it; the wording here deliberately frames both paths as requirements, not
// guaranteed fixes (the app resolves bindings with the viewer OBO token when forwarded,
// else the SP, with no SP retry). See README "Permissions required" / CLAUDE.md for the
// full caveats.
export const CATALOG_FALLBACK_NOTE =
  "Manual catalog scope: the app couldn't read the workspace-to-catalog bindings, so there " +
  'are no access badges and no automatic workspace scoping — pick the catalogs to assess ' +
  'below. Binding-aware scoping needs the Unity Catalog bindings API to be read by an ' +
  "identity authorized for it: the app's service principal granted metastore read (used " +
  'when no viewer token is forwarded, or under FORCE_SP), or a forwarded user-authorization ' +
  '(OBO) token whose scope and grants cover those Unity Catalog reads.';

// Pre-run catalog filter: which catalogs the metadata pillars assess. Its options
// are the catalogs accessible to the selected workspaces (UC bindings + OPEN),
// so the parent refetches this list whenever the workspace selection changes.
// Value is the explicit list of selected catalog names; empty means NO filter —
// the assessment scans all accessible catalogs. The modal's "Select all / Clear"
// control is the select-all / clear-all lever; checking specific catalogs narrows
// the scan. The picker opens in the shared centered modal (#193) — same chrome as the
// schema picker — so it never expands below the fold and never forces the page to scroll.
const ACCESS_BADGE: Record<string, string> = {
  READ_WRITE: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  READ: 'bg-sky-50 text-sky-700 border-sky-200',
  OPEN: 'bg-gray-100 text-ink-500 border-gray-200',
  ALL: 'bg-gray-100 text-ink-500 border-gray-200',
};

export default function CatalogFilter({
  catalogs,
  available,
  loading,
  value,
  onChange,
  disabled,
}: {
  catalogs: CatalogInfo[];
  available: boolean;
  loading?: boolean;
  value: string[];
  onChange: (v: string[]) => void;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const closeModal = useCallback(() => setOpen(false), []);

  const names = useMemo(() => catalogs.map((c) => c.name), [catalogs]);
  const byName = useMemo(() => new Map(catalogs.map((c) => [c.name, c])), [catalogs]);

  // The access badge for a catalog row: RW / R / open, shown only when access is known
  // and not the catch-all ALL (matching the previous inline-dropdown behavior).
  const getBadge = useCallback(
    (name: string): RowBadge | null => {
      const c = byName.get(name);
      if (!c || !c.access || c.access === 'ALL') return null;
      return {
        access: c.access,
        label: c.access === 'READ_WRITE' ? 'RW' : c.access === 'READ' ? 'R' : 'open',
        className: ACCESS_BADGE[c.access] || ACCESS_BADGE.OPEN,
      };
    },
    [byName],
  );

  const allSelected = catalogs.length > 0 && value.length === catalogs.length;
  const summary =
    catalogs.length === 0
      ? loading
        ? 'Loading…'
        : 'No catalogs'
      : value.length === 0 || allSelected
      ? `All ${catalogs.length} catalogs` // empty = no filter = assess all
      : `${value.length} of ${catalogs.length} catalogs`;

  return (
    <div className="relative">
      <button
        type="button"
        disabled={disabled || catalogs.length === 0}
        onClick={() => setOpen(true)}
        className="btn-secondary py-1.5 px-3 flex items-center gap-1.5 text-xs disabled:opacity-50"
        title="Choose which catalogs the metadata pillars assess (from the selected workspaces)"
      >
        <Database size={14} />
        <span className="text-ink-500">Catalogs:</span>
        <span className="font-semibold text-ink-800 max-w-[160px] truncate">{summary}</span>
        {loading ? (
          <Loader2 size={13} className="animate-spin" />
        ) : (
          <ChevronDown size={14} />
        )}
      </button>

      {open && (
        <VirtualMultiSelectModal
          title="Choose catalogs to assess"
          icon={Database}
          items={names}
          value={value}
          onChange={onChange}
          onClose={closeModal}
          available={available}
          unavailableNote={CATALOG_FALLBACK_NOTE}
          getBadge={getBadge}
          searchPlaceholder="Search catalogs…"
          emptyText="No catalogs."
        />
      )}
    </div>
  );
}
