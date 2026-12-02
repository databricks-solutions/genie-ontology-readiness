import { useEffect, useMemo, useRef, useState, type ComponentType, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import { X, Search, Check, AlertTriangle } from 'lucide-react';
import { selectedFirst } from '../utils/pickerOrder';

type IconComponent = ComponentType<{ size?: number | string; className?: string }>;

// A dedicated overlay for choosing many items from a potentially huge list
// (#175): metastores can have thousands of schemas, so the list is VIRTUALIZED —
// only the rows in view are in the DOM, keeping it smooth at any size. Client-side
// only: the full list is passed in and filtered/searched here. Multi-select with
// Select-all / Clear, search, and keyboard navigation (↑/↓ to move, Enter/Space to
// toggle, Esc to close). Selection applies live via `onChange`; the footer button
// just closes. Reused by the schema picker and available to any name-list picker.
const ROW_HEIGHT = 34;

export default function VirtualMultiSelectModal({
  title,
  icon: Icon,
  items,
  value,
  onChange,
  onClose,
  available = true,
  unavailableNote,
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
  searchPlaceholder?: string;
  emptyText?: string;
}) {
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const parentRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  const selectedSet = useMemo(() => new Set(value), [value]);
  // Snapshot the selection when the list opens or the search changes, so ticking a
  // box never reorders the row under the cursor (mirrors CatalogFilter / #65).
  const [pinned, setPinned] = useState<Set<string>>(() => new Set(value));

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    const matches = q ? items.filter((n) => n.toLowerCase().includes(q)) : items;
    return selectedFirst(matches, (n) => pinned.has(n));
  }, [query, items, pinned]);

  const rowVirtualizer = useVirtualizer({
    count: shown.length,
    getScrollElement: () => parentRef.current,
    estimateSize: () => ROW_HEIGHT,
    overscan: 12,
  });

  // Keep the active row in range as the filtered list shrinks/grows.
  useEffect(() => {
    setActiveIndex((i) => Math.min(i, Math.max(0, shown.length - 1)));
  }, [shown.length]);

  // Focus the search box on open; Esc closes; Tab is trapped inside the dialog.
  useEffect(() => {
    searchRef.current?.focus();
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onClose();
        return;
      }
      if (e.key === 'Tab') {
        const root = dialogRef.current;
        if (!root) return;
        const focusable = root.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input, [tabindex]:not([tabindex="-1"])',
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
    return () => document.removeEventListener('keydown', onKey, true);
  }, [onClose]);

  function toggle(name: string) {
    onChange(selectedSet.has(name) ? value.filter((n) => n !== name) : [...value, name]);
  }

  const allShownSelected = shown.length > 0 && shown.every((n) => selectedSet.has(n));
  function selectAllOrClear() {
    if (allShownSelected) {
      const drop = new Set(shown);
      onChange(value.filter((n) => !drop.has(n)));
    } else {
      const next = new Set(value);
      for (const n of shown) next.add(n);
      onChange([...next]);
    }
    setPinned(new Set(value));
  }

  // Arrow-key navigation from the search box over the visible (filtered) list,
  // scrolling the virtualizer so the active row is rendered before it is toggled.
  // Only bound to the search input: the option rows are buttons that activate
  // natively, so a container handler would double-toggle on Enter/Space.
  function onSearchKeyDown(e: ReactKeyboardEvent) {
    if (shown.length === 0) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      const next = Math.min(activeIndex + 1, shown.length - 1);
      setActiveIndex(next);
      rowVirtualizer.scrollToIndex(next, { align: 'auto' });
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      const next = Math.max(activeIndex - 1, 0);
      setActiveIndex(next);
      rowVirtualizer.scrollToIndex(next, { align: 'auto' });
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      const name = shown[activeIndex];
      if (name) toggle(name);
    }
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
                setPinned(new Set(value));
                setActiveIndex(0);
              }}
              onKeyDown={onSearchKeyDown}
              placeholder={searchPlaceholder}
              className="w-full text-sm outline-hidden bg-transparent"
              aria-label={searchPlaceholder}
            />
          </div>
          <div className="flex items-center justify-between gap-2 text-[11px]">
            <button
              type="button"
              className="text-databricks-600 hover:underline font-medium disabled:opacity-50 disabled:no-underline"
              disabled={shown.length === 0}
              onClick={selectAllOrClear}
            >
              {allShownSelected ? 'Clear' : `Select all${query.trim() ? ' matching' : ''} ${shown.length}`}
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
          className="flex-1 overflow-y-auto px-2 py-2 focus:outline-hidden"
          style={{ minHeight: 120 }}
        >
          {shown.length === 0 ? (
            <p className="text-xs text-ink-400 px-2 py-4 text-center">{emptyText}</p>
          ) : (
            <div style={{ height: rowVirtualizer.getTotalSize(), position: 'relative', width: '100%' }}>
              {rowVirtualizer.getVirtualItems().map((vi) => {
                const name = shown[vi.index];
                const on = selectedSet.has(name);
                const active = vi.index === activeIndex;
                return (
                  <button
                    key={vi.key}
                    type="button"
                    role="option"
                    aria-selected={on}
                    onClick={() => {
                      setActiveIndex(vi.index);
                      toggle(name);
                    }}
                    className={`absolute left-0 top-0 w-full flex items-center gap-2 rounded-md px-2 text-left text-sm hover:bg-gray-50 ${
                      active ? 'bg-databricks-50' : ''
                    }`}
                    style={{ height: vi.size, transform: `translateY(${vi.start}px)` }}
                  >
                    <span
                      className={`w-4 h-4 rounded-sm border flex items-center justify-center shrink-0 ${
                        on ? 'bg-databricks-500 border-databricks-500' : 'border-gray-300'
                      }`}
                    >
                      {on && <Check size={11} className="text-white" />}
                    </span>
                    <span className="flex-1 min-w-0 truncate text-ink-800">{name}</span>
                  </button>
                );
              })}
            </div>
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
