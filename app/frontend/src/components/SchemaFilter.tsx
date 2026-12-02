import { useCallback, useMemo, useState } from 'react';
import { Layers, ChevronDown, Loader2, Info } from 'lucide-react';
import VirtualMultiSelectModal from './VirtualMultiSelectModal';

const WHY_SINGLE_CATALOG =
  'To select individual schemas, first pick a single catalog. Schema scope is only available when exactly one catalog is selected.';

const SCHEMAS_UNAVAILABLE_NOTE =
  "Couldn't list schemas in this catalog. The assessment will cover every schema it can read.";

// Always visible next to the catalog picker. An empty value means every schema in
// the selected catalog; one or more schema names narrow the metadata pillars (the
// backend accepts a schema list when exactly one catalog is selected). The list is
// opened in a dedicated, virtualized overlay (#175) so a metastore with thousands
// of schemas stays smooth. Locked (no single catalog yet) greys the control out and
// explains why via the info button — the picker stays on screen so it's discoverable.
export default function SchemaFilter({
  schemas,
  available,
  loading,
  value,
  onChange,
  disabled,
  locked,
}: {
  schemas: { name: string }[];
  available: boolean;
  loading?: boolean;
  value: string[];
  onChange: (v: string[]) => void;
  disabled?: boolean;
  locked?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  const pickerDisabled = Boolean(disabled || locked);
  const names = useMemo(() => schemas.map((s) => s.name), [schemas]);
  const closeModal = useCallback(() => setOpen(false), []);

  const allSelected = schemas.length > 0 && value.length === schemas.length;
  const summary = locked
    ? 'All schemas'
    : schemas.length === 0
    ? loading
      ? 'Loading…'
      : 'All schemas'
    : value.length === 0 || allSelected
    ? `All ${schemas.length} schemas`
    : value.length === 1
    ? value[0]
    : `${value.length} of ${schemas.length} schemas`;

  return (
    <div className="relative flex items-center gap-1">
      <button
        type="button"
        disabled={pickerDisabled || (schemas.length === 0 && !loading && !locked)}
        onClick={() => {
          setInfoOpen(false);
          setOpen(true);
        }}
        className="btn-secondary py-1.5 px-3 flex items-center gap-1.5 text-xs disabled:opacity-50"
        title={
          locked ? WHY_SINGLE_CATALOG : 'Optionally assess specific schemas inside the selected catalog'
        }
      >
        <Layers size={14} />
        <span className="text-ink-500">Schema:</span>
        <span className="font-semibold text-ink-800 max-w-[160px] truncate">{summary}</span>
        {loading && !locked ? (
          <Loader2 size={13} className="animate-spin" />
        ) : (
          <ChevronDown size={14} />
        )}
      </button>

      <button
        type="button"
        className="inline-flex items-center justify-center w-6 h-6 rounded-full text-ink-400 hover:text-databricks-600 hover:bg-databricks-50"
        aria-label="Why schema selection needs one catalog"
        title={WHY_SINGLE_CATALOG}
        onClick={() => {
          setOpen(false);
          setInfoOpen((o) => !o);
        }}
      >
        <Info size={13} />
      </button>

      {infoOpen && (
        <div className="absolute z-30 top-full left-0 mt-1 w-72 rounded-lg border border-gray-200 bg-white shadow-lg p-3 text-[11px] text-ink-600 leading-relaxed">
          {WHY_SINGLE_CATALOG}
        </div>
      )}

      {open && !pickerDisabled && (
        <VirtualMultiSelectModal
          title="Choose schemas to assess"
          icon={Layers}
          items={names}
          value={value}
          onChange={onChange}
          onClose={closeModal}
          available={available}
          unavailableNote={SCHEMAS_UNAVAILABLE_NOTE}
          searchPlaceholder="Search schemas…"
          emptyText="No schemas."
        />
      )}
    </div>
  );
}
