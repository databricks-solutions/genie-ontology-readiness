import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ComponentType,
  type KeyboardEvent as ReactKeyboardEvent,
  type UIEvent,
} from 'react';
import { X, Search, Check, AlertTriangle, ArrowUpDown, ListFilter } from 'lucide-react';
import { selectedFirst } from '../utils/pickerOrder';

type IconComponent = ComponentType<{ size?: number | string; className?: string }>;

// A small badge shown on a row and used to sort/filter by access level. `access` is the
// raw level key (e.g. READ_WRITE); `label` is the short text in the row (RW / R / open);
// `className` is the Tailwind token set for the badge chip. Catalogs provide one per row;
// schemas have none (getBadge omitted), so the access controls simply don't appear.
export interface RowBadge {
  access: string;
  label: string;
  className: string;
}

// Higher = more access. Drives "Access high→low" sorting and leaves anything unknown last.
const ACCESS_RANK: Record<string, number> = { READ_WRITE: 3, READ: 2, OPEN: 1 };
const ACCESS_LABEL: Record<string, string> = {
  READ_WRITE: 'Read/write',
  READ: 'Read',
  OPEN: 'Open',
};

type SortMode = 'name-asc' | 'name-desc' | 'access-desc' | 'access-asc';
type StatusFilter = 'all' | 'selected' | 'unselected';

// A dedicated overlay for choosing many items from a potentially huge list
// (#175): metastores can have thousands of schemas, so the list is WINDOWED —
// only the rows in the visible scroll range (plus a small overscan) are in the DOM,
// with a full-height spacer so the scrollbar still reflects the whole count. This is
// a dependency-free, hand-rolled virtualization (fixed row height): the repo pins
// the public npm registry and the build can't regenerate the lockfile, so no new
// package may be added. Client-side only: the full list is passed in and
// filtered/searched here. Multi-select with Select-all / Clear, search, sort (by name,
// and by access badge when provided), filter (by selection state, and by access level),
// and keyboard navigation (↑/↓ to move, Enter to toggle the active row from the search
// box; rows toggle natively with Enter/Space). Selection applies live via `onChange`; the
// footer button just closes. Reused by the catalog and schema pickers (#193) and any
// name-list picker. Centered fixed overlay (never a below-fold dropdown), so opening it
// near the bottom of a long page never forces the page itself to scroll.
const ROW_HEIGHT = 34;
const OVERSCAN = 8;

export default function VirtualMultiSelectModal({
  title,
  icon: Icon,
  items,
  value,
  onChange,
  onClose,
  available = true,
  unavailableNote,
  getBadge,
  searchPlaceholder = 'Search…',
  emptyText = 'Nothing to show.',
}: {
  title: string;
  icon?: IconComponent;
  items: string[];
  value: string[];
  onChange: (v: string[]) => void;
  onClose: () => void;
  available?: boolean;
  unavailableNote?: string;
  /** Per-row access badge (catalogs). Omit for a plain name list (schemas). When
   *  present, the picker also offers sort-by-access and filter-by-access-level. */
  getBadge?: (name: string) => RowBadge | null;
  searchPlaceholder?: string;
  emptyText?: string;
}) {
  const [query, setQuery] = useState('');
  const [sortMode, setSortMode] = useState<SortMode>('name-asc');
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [accessFilter, setAccessFilter] = useState<string>('all');
  const [activeIndex, setActiveIndex] = useState(0);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportH, setViewportH] = useState(0);
  const parentRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  // Latest onClose, so the keydown/focus effect can stay mounted-once (it must not
  // re-run — and re-focus the search box — on every parent re-render, which happens
  // on each selection because `onChange` updates the parent).
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const selectedSet = useMemo(() => new Set(value), [value]);
  // Snapshot the selection when the list opens or the view (search/sort/filter) changes,
  // so ticking a box never reorders — or filters out — the row under the cursor
  // (mirrors CatalogFilter / #65). Toggling only flips the checkmark + count until the
  // next view change re-snapshots.
  const [pinned, setPinned] = useState<Set<string>>(() => new Set(value));

  // The access levels actually present, most-privileged first, for the access filter.
  const accessLevels = useMemo(() => {
    if (!getBadge) return [] as string[];
    const seen = new Set<string>();
    for (const n of items) {
      const b = getBadge(n);
      if (b) seen.add(b.access);
    }
    return [...seen].sort((a, b) => (ACCESS_RANK[b] ?? 0) - (ACCESS_RANK[a] ?? 0));
  }, [items, getBadge]);

  // Re-snapshot the ordering/membership base and return the list to the top. Called
  // whenever a view control (search/sort/status/access) changes.
  function resetView() {
    setPinned(new Set(value));
    setActiveIndex(0);
    if (parentRef.current) parentRef.current.scrollTop = 0;
    setScrollTop(0);
  }

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    let list = q ? items.filter((n) => n.toLowerCase().includes(q)) : items.slice();
    if (getBadge && accessFilter !== 'all') {
      list = list.filter((n) => (getBadge(n)?.access ?? '') === accessFilter);
    }
    if (statusFilter === 'selected') list = list.filter((n) => pinned.has(n));
    else if (statusFilter === 'unselected') list = list.filter((n) => !pinned.has(n));
    list.sort((a, b) => {
      if (sortMode === 'access-desc' || sortMode === 'access-asc') {
        const ra = getBadge ? ACCESS_RANK[getBadge(a)?.access ?? ''] ?? 0 : 0;
        const rb = getBadge ? ACCESS_RANK[getBadge(b)?.access ?? ''] ?? 0 : 0;
        if (ra !== rb) return sortMode === 'access-desc' ? rb - ra : ra - rb;
        return a.localeCompare(b);
      }
      const c = a.localeCompare(b);
      return sortMode === 'name-desc' ? -c : c;
    });
    // Keep selected items first (spec/#65) so the current picks stay visible; the chosen
    // sort orders within each group.
    return selectedFirst(list, (n) => pinned.has(n));
  }, [query, items, accessFilter, statusFilter, sortMode, pinned, getBadge]);

  // Keep the active row in range as the filtered list shrinks/grows.
  useEffect(() => {
    setActiveIndex((i) => Math.min(i, Math.max(0, shown.length - 1)));
  }, [shown.length]);

  // Measure the scroll viewport so the window can be computed. Before the first
  // measurement (and in jsdom, where clientHeight is 0) viewportH stays 0 and every
  // row is rendered — correct for the first paint and keeps tests DOM-complete.
  useLayoutEffect(() => {
    const el = parentRef.current;
    if (!el) return;
    setViewportH(el.clientHeight);
    if (typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => setViewportH(el.clientHeight));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Focus the search box once on open, trap Tab inside the dialog, and close on Esc.
  // Runs exactly once (empty deps): initial focus must not depend on callback
  // identity, and the trigger is re-focused on close for keyboard users.
  useEffect(() => {
    const prevFocused = (typeof document !== 'undefined' ? document.activeElement : null) as HTMLElement | null;
    searchRef.current?.focus();
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (e.key === 'Tab') {
        const root = dialogRef.current;
        if (!root) return;
        const focusable = root.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input, select, [tabindex]:not([tabindex="-1"])',
        );
        if (focusable.length === 0) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    }
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('keydown', onKey, true);
      // Restore focus to whatever triggered the overlay (the picker button).
      prevFocused?.focus?.();
    };
  }, []);

  function toggle(name: string) {
    onChange(selectedSet.has(name) ? value.filter((n) => n !== name) : [...value, name]);
  }

  const allShownSelected = shown.length > 0 && shown.every((n) => selectedSet.has(n));
  function selectAllOrClear() {
    if (allShownSelected) {
      // Clear resets the ENTIRE selection to [] (= "assess all"), regardless of any active
      // search/access/selection filter — it must never leave hidden selections behind, or a
      // filtered Clear would send a partial scope instead of "all" (#193 constraints #2/#3).
      // A partial subset-remove, if ever wanted, would be a separate explicitly-labeled
      // control, never conflated with Clear.
      onChange([]);
    } else {
      // Filtered Select all unions the matching rows with the existing (possibly hidden)
      // selection, so it never drops previously-selected rows that the filter hides.
      const next = new Set(value);
      for (const n of shown) next.add(n);
      onChange([...next]);
    }
    setPinned(new Set(value));
  }

  // Arrow-key navigation from the search box over the visible (filtered) list,
  // scrolling the window so the active row is rendered before it is toggled. Space is
  // deliberately NOT handled here, so a space can be typed into the search box (and
  // row buttons still toggle on Space natively when a row has focus).
  function onSearchKeyDown(e: ReactKeyboardEvent) {
    if (shown.length === 0) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const next =
        e.key === 'ArrowDown'
          ? Math.min(activeIndex + 1, shown.length - 1)
          : Math.max(activeIndex - 1, 0);
      setActiveIndex(next);
      scrollIndexIntoView(next);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const name = shown[activeIndex];
      if (name) toggle(name);
    }
  }

  function scrollIndexIntoView(index: number) {
    const el = parentRef.current;
    if (!el) return;
    const top = index * ROW_HEIGHT;
    const bottom = top + ROW_HEIGHT;
    if (top < el.scrollTop) el.scrollTop = top;
    else if (bottom > el.scrollTop + el.clientHeight) el.scrollTop = bottom - el.clientHeight;
  }

  // The window of rows to actually render. viewportH === 0 (pre-measure / jsdom)
  // renders everything; otherwise only [start, end) plus overscan on each side.
  const total = shown.length;
  const windowed = viewportH > 0;
  const start = windowed ? Math.max(0, Math.floor(scrollTop / ROW_HEIGHT) - OVERSCAN) : 0;
  const end = windowed
    ? Math.min(total, Math.ceil((scrollTop + viewportH) / ROW_HEIGHT) + OVERSCAN)
    : total;

  function onScroll(e: UIEvent<HTMLDivElement>) {
    setScrollTop((e.target as HTMLDivElement).scrollTop);
  }

  const selectClass =
    'rounded-md border border-gray-200 bg-white px-1.5 py-1 text-[11px] text-ink-700 focus:outline-hidden focus:border-databricks-400';

  const rows = [];
  for (let i = start; i < end; i++) {
    const name = shown[i];
    const on = selectedSet.has(name);
    const active = i === activeIndex;
    const badge = getBadge ? getBadge(name) : null;
    rows.push(
      <button
        key={name}
        type="button"
        role="option"
        aria-selected={on}
        onClick={() => {
          setActiveIndex(i);
          toggle(name);
        }}
        className={`absolute left-0 top-0 w-full flex items-center gap-2 rounded-md px-2 text-left text-sm hover:bg-gray-50 ${
          active ? 'bg-databricks-50' : ''
        }`}
        style={{ height: ROW_HEIGHT, transform: `translateY(${i * ROW_HEIGHT}px)` }}
      >
        <span
          className={`w-4 h-4 rounded-sm border flex items-center justify-center shrink-0 ${
            on ? 'bg-databricks-500 border-databricks-500' : 'border-gray-300'
          }`}
        >
          {on && <Check size={11} className="text-white" />}
        </span>
        <span className="flex-1 min-w-0 truncate text-ink-800">{name}</span>
        {badge && (
          <span className={`rounded-sm border px-1 py-0.5 text-[10px] shrink-0 ${badge.className}`}>
            {badge.label}
          </span>
        )}
      </button>,
    );
  }

  return (
    <div
      className="fixed inset-0 z-60 flex items-center justify-center bg-black/40 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="bg-white rounded-xl shadow-xl w-full max-w-lg max-h-[85vh] flex flex-col"
      >
        <div className="flex items-center justify-between gap-2 px-5 py-3 border-b border-gray-100">
          <h3 className="flex items-center gap-2 text-sm font-semibold text-ink-900">
            {Icon && <Icon size={16} className="text-databricks-500" />}
            {title}
          </h3>
          <button onClick={onClose} aria-label="Close" className="text-ink-400 hover:text-ink-700">
            <X size={18} />
          </button>
        </div>

        <div className="px-5 py-3 border-b border-gray-100 space-y-2">
          {!available && unavailableNote && (
            <p
              data-testid="vmsm-unavailable"
              className="flex items-start gap-1.5 rounded-sm border border-amber-200 bg-amber-50 px-2 py-1.5 text-[11px] text-amber-800"
            >
              <AlertTriangle size={12} className="mt-0.5 shrink-0 text-amber-500" />
              <span>{unavailableNote}</span>
            </p>
          )}
          <div className="flex items-center gap-1.5 rounded-md border border-gray-200 px-2 py-1.5">
            <Search size={14} className="text-ink-400 shrink-0" />
            <input
              ref={searchRef}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                resetView();
              }}
              onKeyDown={onSearchKeyDown}
              placeholder={searchPlaceholder}
              className="w-full text-sm outline-hidden bg-transparent"
              aria-label={searchPlaceholder}
            />
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-1 text-[11px] text-ink-500">
              <ArrowUpDown size={12} className="text-ink-400" />
              <span className="sr-only">Sort</span>
              <select
                aria-label="Sort"
                value={sortMode}
                onChange={(e) => {
                  setSortMode(e.target.value as SortMode);
                  resetView();
                }}
                className={selectClass}
              >
                <option value="name-asc">Name A–Z</option>
                <option value="name-desc">Name Z–A</option>
                {getBadge && <option value="access-desc">Access high→low</option>}
                {getBadge && <option value="access-asc">Access low→high</option>}
              </select>
            </label>
            <label className="flex items-center gap-1 text-[11px] text-ink-500">
              <ListFilter size={12} className="text-ink-400" />
              <span className="sr-only">Filter by selection</span>
              <select
                aria-label="Filter by selection"
                value={statusFilter}
                onChange={(e) => {
                  setStatusFilter(e.target.value as StatusFilter);
                  resetView();
                }}
                className={selectClass}
              >
                <option value="all">All</option>
                <option value="selected">Selected</option>
                <option value="unselected">Unselected</option>
              </select>
            </label>
            {getBadge && accessLevels.length > 1 && (
              <label className="flex items-center gap-1 text-[11px] text-ink-500">
                <span className="sr-only">Filter by access</span>
                <select
                  aria-label="Filter by access"
                  value={accessFilter}
                  onChange={(e) => {
                    setAccessFilter(e.target.value);
                    resetView();
                  }}
                  className={selectClass}
                >
                  <option value="all">Any access</option>
                  {accessLevels.map((a) => (
                    <option key={a} value={a}>
                      {ACCESS_LABEL[a] ?? a}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>
          <div className="flex items-center justify-between gap-2 text-[11px]">
            <button
              type="button"
              className="text-databricks-600 hover:underline font-medium disabled:opacity-50 disabled:no-underline"
              disabled={shown.length === 0}
              onClick={selectAllOrClear}
            >
              {allShownSelected ? 'Clear' : `Select all${query.trim() || statusFilter !== 'all' || accessFilter !== 'all' ? ' matching' : ''} ${shown.length}`}
            </button>
            <span className="text-ink-400">
              {value.length === 0 ? 'assessing all' : `${value.length} selected`}
            </span>
          </div>
        </div>

        <div
          ref={parentRef}
          role="listbox"
          aria-multiselectable="true"
          onScroll={onScroll}
          className="flex-1 min-h-0 overflow-y-auto px-2 py-2 focus:outline-hidden"
          style={{ minHeight: 120 }}
        >
          {total === 0 ? (
            <p className="text-xs text-ink-400 px-2 py-4 text-center">{emptyText}</p>
          ) : (
            <div style={{ height: total * ROW_HEIGHT, position: 'relative', width: '100%' }}>{rows}</div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 px-5 py-3 border-t border-gray-100">
          <button type="button" onClick={onClose} className="btn-primary py-1.5 px-4 text-sm">
            Done
          </button>
        </div>
      </div>
    </div>
  );
}
