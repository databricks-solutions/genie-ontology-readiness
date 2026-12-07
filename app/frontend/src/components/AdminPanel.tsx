import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, Check, Lock, ShieldAlert, Info } from 'lucide-react';
import { apiGet, apiPut } from '../hooks/useApi';
import type { AdminSettings, RuntimeSetting, SettingValue } from '../types';
import Spinner from './Spinner';

// The Admin panel (issue #192): view and change the runtime-adjustable assessment
// behavior settings without a redeploy. Precedence is explicit — a saved override
// wins over the deployed default; deploy-time infra settings are read-only.

function valuesEqual(a: SettingValue, b: SettingValue): boolean {
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((v, i) => v === b[i]);
  }
  return a === b;
}

/** The editable value as the control's string/bool/array representation. */
function displayValue(s: RuntimeSetting, edited: SettingValue | undefined): SettingValue {
  return edited === undefined ? s.value : edited;
}

export function SourceBadge({ source }: { source: 'override' | 'default' }) {
  const overridden = source === 'override';
  return (
    <span
      data-testid={`source-${source}`}
      className={`inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium ${
        overridden
          ? 'bg-databricks-50 text-databricks-700 border border-databricks-200'
          : 'bg-ink-100 text-ink-600 border border-ink-200'
      }`}
    >
      {overridden ? 'Overridden' : 'Deployed default'}
    </span>
  );
}

function parseCatalogs(text: string): string[] {
  return text
    .split(',')
    .map((c) => c.trim())
    .filter(Boolean);
}

// A comma-separated catalog editor that keeps the RAW draft text while typing, so a
// comma mid-entry isn't eaten by splitting/trimming on every keystroke. The parsed
// array is reported up on each change (for change-detection/save); the draft is only
// normalized on blur. Resyncs when the committed value changes externally (reload).
function CatalogsInput({
  id,
  value,
  disabled,
  className,
  onChange,
}: {
  id: string;
  value: string[];
  disabled: boolean;
  className: string;
  onChange: (v: string[]) => void;
}) {
  const joined = value.join(', ');
  const [draft, setDraft] = useState(joined);
  const lastJoined = useRef(joined);
  useEffect(() => {
    if (joined !== lastJoined.current) {
      setDraft(joined);
      lastJoined.current = joined;
    }
  }, [joined]);
  return (
    <input
      id={id}
      data-testid={id}
      type="text"
      disabled={disabled}
      value={draft}
      placeholder="comma-separated, empty = all"
      onChange={(e) => {
        setDraft(e.target.value);
        onChange(parseCatalogs(e.target.value));
      }}
      onBlur={(e) => setDraft(parseCatalogs(e.target.value).join(', '))}
      className={className}
    />
  );
}

function Control({
  setting,
  value,
  disabled,
  modelOptions,
  onChange,
}: {
  setting: RuntimeSetting;
  value: SettingValue;
  disabled: boolean;
  modelOptions: string[];
  onChange: (v: SettingValue) => void;
}) {
  const id = `setting-${setting.key}`;
  const common = 'rounded-md border border-ink-200 px-2.5 py-1.5 text-sm focus:outline-hidden focus:ring-2 focus:ring-databricks-400 disabled:bg-ink-50 disabled:text-ink-400';

  if (setting.control === 'toggle') {
    return (
      <label className="inline-flex items-center gap-2 cursor-pointer">
        <input
          id={id}
          data-testid={id}
          type="checkbox"
          disabled={disabled}
          checked={Boolean(value)}
          onChange={(e) => onChange(e.target.checked)}
          className="h-4 w-4 rounded border-ink-300 text-databricks-600 focus:ring-databricks-400"
        />
        <span className="text-sm text-ink-700">{value ? 'On' : 'Off'}</span>
      </label>
    );
  }

  if (setting.control === 'model' || setting.control === 'select') {
    const options =
      setting.control === 'model' ? modelOptions : [];
    // A model override whose endpoint isn't in the live list should still be shown.
    const current = String(value ?? '');
    const all = options.includes(current) || !current ? options : [current, ...options];
    return (
      <select
        id={id}
        data-testid={id}
        disabled={disabled}
        value={current}
        onChange={(e) => onChange(e.target.value)}
        className={common}
      >
        {all.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </select>
    );
  }

  if (setting.control === 'number') {
    return (
      <input
        id={id}
        data-testid={id}
        type="number"
        min={1}
        disabled={disabled}
        value={String(value ?? '')}
        onChange={(e) => onChange(e.target.value === '' ? '' : Number(e.target.value))}
        className={`${common} w-40`}
      />
    );
  }

  if (setting.control === 'catalogs') {
    // Seed/resync from the COMMITTED value (not the edited one), so the raw draft the
    // user is typing is never overwritten by the parsed array flowing back as a prop.
    return (
      <CatalogsInput
        id={id}
        value={Array.isArray(setting.value) ? setting.value : []}
        disabled={disabled}
        className={`${common} w-full`}
        onChange={onChange}
      />
    );
  }

  // text
  return (
    <input
      id={id}
      data-testid={id}
      type="text"
      disabled={disabled}
      value={String(value ?? '')}
      onChange={(e) => onChange(e.target.value)}
      className={`${common} w-full`}
    />
  );
}

export default function AdminPanel() {
  const [data, setData] = useState<AdminSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [edits, setEdits] = useState<Record<string, SettingValue>>({});
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const d = await apiGet<AdminSettings>('/admin/settings');
      setData(d);
      setEdits({});
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load settings');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  if (loading) {
    return (
      <div data-testid="admin-loading" className="flex items-center justify-center py-16">
        <Spinner label="Loading settings…" size={24} />
      </div>
    );
  }

  if (error || !data) {
    return (
      <div data-testid="admin-error" className="card p-6 max-w-lg mx-auto text-center">
        <AlertTriangle size={24} className="mx-auto text-red-500 mb-2" />
        <h2 className="font-semibold text-ink-900">Could not load settings</h2>
        <p className="text-sm text-ink-600 mt-1">{error || 'No data.'}</p>
        <button onClick={load} className="btn-secondary mt-4">
          Retry
        </button>
      </div>
    );
  }

  const canEdit = data.can_edit;
  const persisted = data.persistence.persisted;
  const changed = data.runtime_settings.filter(
    (s) => s.key in edits && !valuesEqual(edits[s.key], s.value)
  );

  const onSave = async () => {
    if (!changed.length) return;
    setSaving(true);
    setSaveError(null);
    setNotice(null);
    try {
      const payload: Record<string, SettingValue> = {};
      for (const s of changed) payload[s.key] = edits[s.key];
      const res = await apiPut<AdminSettings>('/admin/settings', { settings: payload });
      setData(res);
      setEdits({});
      setNotice(
        res.persistence.persisted
          ? 'Saved. A subsequent assessment will use the new settings.'
          : res.persistence.lakebase_enabled
            ? 'Applied for this session, but saving failed (a connection or permission error), so it will not persist across a restart.'
            : 'Applied for this session, but durable storage is not configured (Lakebase is off), so it will not persist across a restart.'
      );
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : 'Save failed');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="max-w-3xl mx-auto space-y-6">
      <div>
        <h2 className="text-lg font-semibold text-ink-900">Admin settings</h2>
        <p className="text-sm text-ink-600 mt-1 flex items-start gap-1.5">
          <Info size={14} className="mt-0.5 shrink-0 text-ink-400" />
          <span>
            Change how an assessment behaves without a redeploy. A saved{' '}
            <span className="font-medium">override</span> wins over the{' '}
            <span className="font-medium">deployed default</span>. A subsequent assessment reflects the change.
          </span>
        </p>
      </div>

      {!canEdit && (
        <p
          data-testid="admin-readonly"
          className="flex items-start gap-1.5 rounded-md bg-ink-50 border border-ink-200 px-3 py-2 text-xs text-ink-700"
        >
          <Lock size={13} className="mt-0.5 shrink-0 text-ink-400" />
          <span>
            View only. You are not an administrator of this deployment, so settings cannot be changed here.
            An admin is set via <code className="text-[11px]">GOR_ADMIN_PRINCIPALS</code>.
          </span>
        </p>
      )}

      {!persisted && (
        <p
          data-testid="admin-degraded"
          className="flex items-start gap-1.5 rounded-md bg-amber-50 border border-amber-200 px-3 py-2 text-xs text-amber-800"
        >
          <AlertTriangle size={13} className="mt-0.5 shrink-0 text-amber-500" />
          <span>
            <span className="font-medium">Changes won&apos;t persist.</span>{' '}
            {data.persistence.lakebase_enabled
              ? 'Saving to the settings store is currently failing (a connection or permission error), so edits apply for this session only'
              : 'Durable settings storage is not configured (Lakebase is off), so edits apply for this session only'}{' '}
            and won&apos;t survive a restart or redeploy.
          </span>
        </p>
      )}

      {data.runtime_settings.length === 0 ? (
        <p data-testid="admin-empty" className="text-sm text-ink-600">
          No runtime-adjustable settings are available.
        </p>
      ) : (
        <section data-testid="runtime-settings" className="card divide-y divide-ink-100">
          {data.runtime_settings.map((s) => {
            const v = displayValue(s, edits[s.key]);
            return (
              <div key={s.key} data-testid={`row-${s.key}`} className="p-4">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <h3 className="text-sm font-medium text-ink-900">{s.label}</h3>
                    {s.sensitive && (
                      <span
                        data-testid={`sensitive-${s.key}`}
                        className="inline-flex items-center gap-1 text-[11px] text-amber-700"
                        title="Security-sensitive: changes identity/fallback behavior"
                      >
                        <ShieldAlert size={12} /> sensitive
                      </span>
                    )}
                  </div>
                  <SourceBadge source={s.source} />
                </div>
                <p className="text-xs text-ink-500 mt-1">{s.description}</p>
                <div className="mt-2.5">
                  <Control
                    setting={s}
                    value={v}
                    disabled={!canEdit}
                    modelOptions={data.model_options}
                    onChange={(nv) => setEdits((prev) => ({ ...prev, [s.key]: nv }))}
                  />
                </div>
                {s.source === 'override' && s.updated_by && (
                  <p className="text-[11px] text-ink-400 mt-1.5">
                    Overridden by {s.updated_by}
                    {s.updated_at ? ` · ${new Date(s.updated_at).toLocaleString()}` : ''}
                  </p>
                )}
              </div>
            );
          })}
        </section>
      )}

      {canEdit && data.runtime_settings.length > 0 && (
        <div className="flex items-center gap-3">
          <button
            data-testid="admin-save"
            onClick={onSave}
            disabled={saving || changed.length === 0}
            className="btn-primary disabled:opacity-50 disabled:cursor-not-allowed inline-flex items-center gap-2"
          >
            {saving ? <Spinner size={14} /> : <Check size={15} />}
            {changed.length ? `Save ${changed.length} change${changed.length > 1 ? 's' : ''}` : 'No changes'}
          </button>
          {notice && (
            <span data-testid="admin-notice" className="text-xs text-emerald-700">
              {notice}
            </span>
          )}
          {saveError && (
            <span data-testid="admin-save-error" className="text-xs text-red-600">
              {saveError}
            </span>
          )}
        </div>
      )}

      {/* Deploy-time-only (read-only) */}
      <section>
        <h3 className="text-sm font-semibold text-ink-900">Deploy-time settings (read-only)</h3>
        <p className="text-xs text-ink-500 mt-0.5">
          Infra, auth-scope and resource settings. These require a redeploy and can&apos;t be changed here.
        </p>
        <div data-testid="deploy-time-settings" className="card divide-y divide-ink-100 mt-2.5">
          {data.deploy_time_settings.map((s) => (
            <div key={s.key} data-testid={`deploy-${s.key}`} className="p-3 flex items-start justify-between gap-4">
              <div>
                <div className="text-sm text-ink-800">{s.label}</div>
                <div className="text-[11px] text-ink-500 mt-0.5">{s.rationale}</div>
              </div>
              <code className="text-[11px] text-ink-600 shrink-0 bg-ink-50 rounded px-1.5 py-0.5">{s.value}</code>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
