import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Radar,
  RadarChart,
  PolarGrid,
  PolarAngleAxis,
  PolarRadiusAxis,
  ResponsiveContainer,
  LineChart,
  Line,
  XAxis,
  YAxis,
  Tooltip,
} from 'recharts';
import { ChevronDown, RefreshCw, AlertTriangle, TrendingUp, Play, Gauge as GaugeIcon, Loader2, Sparkles, ListChecks, History, Plus, Server, Download, FileDown, GitCompareArrows, Square } from 'lucide-react';
import { ApiError, apiDelete, apiGet } from '../hooks/useApi';
import { useCopy } from '../hooks/useCopy';
import {
  AssessRunError,
  RUN_ALREADY_ENDED,
  RUN_JUST_FINISHED,
  RUN_STOPPED_EARLIER,
  RUN_STOPPED_NOTICE,
  STOP_CONFIRM,
  STOP_CONFLICT_CONFIRM,
  conflictingRunId,
  createFollowGate,
  followFailure,
  forgetRun,
  isUserStop,
  LAST_RUN_UNSAVED_NOTICE,
  FINISHED_WHILE_AWAY_NOTICE,
  completionEffects,
  findFinishedWhileAway,
  RUN_LOST_MESSAGE,
  rememberRun,
  rememberedRun,
  type RememberedRun,
  reattachActive,
  unsavedRunNotice,
  runAssessment,
  serverErrorDetails,
  stopWithConfirm,
} from '../utils/assessRun';
import type { ActiveRunResponse, PendingPillar } from '../utils/assessRun';
import type {
  AppConfig,
  Scorecard as ScorecardType,
  ScorecardOverall,
  PillarScore,
  SignalIdentity,
  TopGap,
  HistoryResponse,
  HistorySnapshot,
  SnapshotResponse,
  WorkspaceInfo,
  WorkspaceFilterValue,
  WorkspacesResponse,
  CatalogInfo,
  CatalogsResponse,
  SchemaInfo,
  SchemasResponse,
} from '../types';
import { levelStyle, scoreColor } from '../theme/levels';
import { downloadAllZip } from '../utils/exportAll';
import { defaultTrendScope, resolveTrendScope, scopeDetail, scopeLabel, scopeOptions, trendRuns } from '../utils/scope';
import { intersectNames } from '../utils/prefill';
import { buildAssessBody } from '../utils/assessBody';
import PillarDetail from './PillarDetail';
import { ExcludedPillarsNote, NOT_SCORED_EXPLAINER } from './NotScored';
import { historyStatus } from '../utils/history';
import { HISTORY_OFF, HistoryOffNotice } from './HistoryOffNotice';
import CatalogFilter from './CatalogFilter';
import SchemaFilter from './SchemaFilter';
import CompareModal from './CompareModal';
import { buildLines } from './BuildWatermark';

/** Error line plus optional expandable detail lines (with a copy button). */
function ErrorNotice({ message, details, centered }: { message: string; details?: string[]; centered?: boolean }) {
  const [copied, copyText] = useCopy();
  const hasDetails = !!details && details.length > 0;
  const copy = () => copyText([message, ...(details || [])].join('\n'));
  return (
    <div className={`mt-4 text-sm text-red-600 ${centered ? 'mx-auto max-w-2xl' : ''}`} role="alert">
      <p className={`flex items-center gap-1.5 ${centered ? 'justify-center' : ''}`}>
        <AlertTriangle size={14} className="shrink-0" /> {message}
      </p>
      {hasDetails && (
        <details className="mt-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-left text-xs text-red-800">
          <summary className="cursor-pointer select-none font-medium">Details</summary>
          <ul className="mt-2 space-y-1 break-words">
            {details!.map((d, i) => (
              <li key={i}>{d}</li>
            ))}
          </ul>
          <button type="button" onClick={copy} className="mt-2 underline hover:no-underline">
            {copied ? 'Copied' : 'Copy details'}
          </button>
        </details>
      )}
    </div>
  );
}

function Gauge({ score, color }: { score: number; color: string }) {
  const radius = 52;
  const circ = 2 * Math.PI * radius;
  const offset = circ * (1 - score / 100);
  return (
    <div className="relative w-32 h-32 shrink-0">
      <svg viewBox="0 0 120 120" className="w-32 h-32 -rotate-90">
        <circle cx="60" cy="60" r={radius} fill="none" stroke="#e5e7eb" strokeWidth="10" />
        <circle
          cx="60" cy="60" r={radius} fill="none" stroke={color} strokeWidth="10"
          strokeLinecap="round" strokeDasharray={circ} strokeDashoffset={offset}
          style={{ transition: 'stroke-dashoffset 0.8s ease' }}
        />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <span className="text-3xl font-bold text-ink-900 tabular-nums">{Math.round(score)}</span>
        <span className="text-[10px] uppercase tracking-wider text-ink-400">/ 100</span>
      </div>
    </div>
  );
}

function LevelBadge({ level, label }: { level: number; label: string }) {
  const s = levelStyle(level);
  return (
    <span className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-semibold ${s.bg} ${s.text}`}>
      <span className="tabular-nums">L{level}</span>
      <span className="font-medium">{label}</span>
    </span>
  );
}

// Shows which identity actually served a pillar's reads — so the viewer knows
// whether the signal reflects THEIR own grants (OBO) or the app service
// principal's. Full explanation on hover (title).
function IdentityBadge({ identity }: { identity: SignalIdentity }) {
  const short =
    identity.ran_as === 'user' ? 'You' :
    identity.ran_as === 'mixed' ? 'You + SP' : 'App SP';
  const cls =
    identity.ran_as === 'user' ? 'bg-emerald-50 text-emerald-700 border-emerald-200' :
    identity.ran_as === 'mixed' ? 'bg-violet-50 text-violet-700 border-violet-200' :
    'bg-amber-50 text-amber-700 border-amber-200';
  return (
    <span
      className={`inline-flex items-center rounded-full border px-1.5 py-0.5 text-[11px] font-medium ${cls}`}
      title={`Ran as: ${identity.label} — ${identity.detail}`}
    >
      {short}
    </span>
  );
}

function fmtWhen(iso: string): string {
  const d = new Date(iso);
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

// Wrap a pillar name to <=~16-char lines so long titles like
// "Relationships & Modeling" don't clip off the radar chart.
function wrapLabel(text: string, maxChars = 16): string[] {
  const words = text.split(' ');
  const lines: string[] = [];
  let line = '';
  for (const w of words) {
    if (!line) { line = w; }
    else if ((line + ' ' + w).length <= maxChars) { line += ' ' + w; }
    else { lines.push(line); line = w; }
  }
  if (line) lines.push(line);
  return lines;
}

// Custom PolarAngleAxis tick: multi-line, anchored by its angular position so
// left-side labels right-align and right-side labels left-align — keeps every
// line inside the chart box.
function RadarTick(props: any) {
  const { x, y, cx, cy, payload } = props;
  const lines = wrapLabel(String(payload?.value ?? ''));
  const dx = x - cx;
  const anchor = Math.abs(dx) < 12 ? 'middle' : dx > 0 ? 'start' : 'end';
  return (
    <text x={x} y={y} textAnchor={anchor} fill="#65868a" fontSize={10.5}>
      {lines.map((ln, i) => (
        <tspan key={i} x={x} dy={i === 0 ? (lines.length > 1 ? '-0.3em' : '0.32em') : '1.1em'}>
          {ln}
        </tspan>
      ))}
    </text>
  );
}

export default function Scorecard({
  config,
  scorecard,
  setScorecard,
}: {
  config: AppConfig;
  scorecard: ScorecardType | null;
  setScorecard: (s: ScorecardType) => void;
}) {
  const [phase, setPhase] = useState<'idle' | 'running' | 'done'>(scorecard ? 'done' : 'idle');
  const [progressByKey, setProgressByKey] = useState<Record<string, string>>({});
  // Intra-pillar progress ({done,total}) per pillar, from `pillar_progress` events.
  // Used to weight the running progress bar so the long Metadata scan (#175) advances
  // smoothly instead of looking stuck on one discrete step.
  const [progressFracByKey, setProgressFracByKey] = useState<Record<string, { done: number; total: number }>>({});
  const [pillarsByKey, setPillarsByKey] = useState<Record<string, PillarScore>>(() =>
    scorecard ? Object.fromEntries(scorecard.pillars.map((p) => [p.key, p])) : {}
  );
  const [overall, setOverall] = useState<ScorecardOverall | null>(scorecard?.overall ?? null);
  const [topGaps, setTopGaps] = useState<TopGap[]>(scorecard?.top_gaps ?? []);
  const [error, setError] = useState<string | null>(null);
  // Detail lines that belong to one error message (ignored once the message changes).
  const [errorDetails, setErrorDetails] = useState<{ message: string; lines: string[] } | null>(null);
  const shownDetails = error && errorDetails?.message === error ? errorDetails.lines : undefined;
  const [expanded, setExpanded] = useState<string | null>(null);
  const [history, setHistory] = useState<HistorySnapshot[]>([]);
  // Whether runs are saved here (see utils/history): drives the history list and notices.
  const historyState = historyStatus(config);
  const [currentId, setCurrentId] = useState<number | null>(null);
  const [loadingId, setLoadingId] = useState<number | null>(null);
  // The signed-in user, as the server sees it (from /assess/runs/active). Ties a remembered run to them.
  const viewerRef = useRef<string | null>(null);
  const fetchActive = () =>
    apiGet<ActiveRunResponse>('/assess/runs/active').then((r) => {
      if (r.viewer) viewerRef.current = r.viewer;
      return r;
    });
  // Following the run in this tab. Aborting it only stops following: the run goes on
  // on the server, and the page can reattach to it (see the mount effect).
  const abortRef = useRef<AbortController | null>(null);
  // Always the latest refreshHistory (a run followed from mount must not keep a stale one).
  const refreshRef = useRef<() => void>(() => {});
  refreshRef.current = refreshHistory;
  // One follower at a time. `busy` covers the gap before the first event (attaching
  // to a run that is working but has not emitted yet): Run and New are disabled then.
  const gate = useRef(createFollowGate()).current;
  const [busy, setBusy] = useState(false);
  // The run this tab is following (for Stop), and a run that a new start found already running.
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [conflictRunId, setConflictRunId] = useState<string | null>(null);
  // The blocking run is the one slot all users share (no identity forwarded): say so.
  const [conflictShared, setConflictShared] = useState(false);
  // A note about the last run (for example, that it was stopped and not saved).
  const [notice, setNotice] = useState<string | null>(null);

  // Workspace scope (#25/#10): activity-based signals count within the deployed
  // workspace only, so they're never account-wide. The scope is fixed to the
  // deployed workspace (shown as a read-only label); users scope catalogs instead.
  const [workspaces, setWorkspaces] = useState<WorkspaceInfo[]>([]);
  const [wsFilter, setWsFilter] = useState<WorkspaceFilterValue>(
    config.workspace_id ? { mode: 'include', workspace_ids: [config.workspace_id] } : { mode: 'include', workspace_ids: [] }
  );
  // Catalog filter: options depend on the selected workspaces (bindings), refetched
  // when the workspace selection changes. Value = selected catalog names ([] = all).
  const [catalogs, setCatalogs] = useState<CatalogInfo[]>([]);
  const [catalogsAvailable, setCatalogsAvailable] = useState(true);
  // True from the first render: the catalog list is fetched on mount, so the picker must
  // not read "No catalogs" before that first answer.
  const [catalogsLoading, setCatalogsLoading] = useState(true);
  const [catFilter, setCatFilter] = useState<string[]>([]);
  const [schemas, setSchemas] = useState<SchemaInfo[]>([]);
  const [schemasAvailable, setSchemasAvailable] = useState(true);
  const [schemasLoading, setSchemasLoading] = useState(false);
  const [schemaFilter, setSchemaFilter] = useState<string[]>([]);
  const singleCatalog = catFilter.length === 1 ? catFilter[0] : null;
  // New-assessment scope prefill (#175): a run's recorded scope preselects the
  // pickers. The catalog/schema option effects refetch and RESET their selection,
  // so a one-shot plan is stashed here and consumed as each list resolves (seed
  // catalogs after /catalogs answers, schemas after /schemas answers) rather than
  // set up-front where the refetch-resets would clobber it. `catalogsDone` marks the
  // catalog half consumed; `targetCatalog` records which single catalog the schema
  // half must match, so a /schemas response for a different catalog can never seed it.
  const pendingPrefillRef = useRef<
    { catalogs: string[]; schemas: string[]; catalogsDone: boolean; targetCatalog: string | null } | null
  >(null);
  // Request-generation guards: bumped at the start of each catalog/schema fetch so a
  // slow/out-of-order response from a superseded request can neither seed nor clear a
  // newer prefill (the stale-response race). Each `.then`/`.catch` captures its gen and
  // bails when it no longer matches the current one.
  const catGenRef = useRef(0);
  const schemaGenRef = useRef(0);
  // While a run's scope is being restored into the pickers, the catalog filter is
  // transiently empty (= "all"); block Run (and freeze scope editing) until the restore
  // finishes or fails so a run can't go out broader than the recorded scope (#175).
  const [prefilling, setPrefilling] = useState(false);
  // Cancel any in-flight restore: forget the plan, invalidate pending catalog/schema
  // responses (bump both generations), and ungate Run. Idempotent and a NO-OP when no
  // restore is active — otherwise it would bump the generation guards and strand the
  // ordinary in-flight /catalogs (or /schemas) option fetch, whose response would then
  // be discarded with no replacement request, leaving the picker stuck loading.
  function cancelPrefill() {
    if (!pendingPrefillRef.current && !prefilling) return;
    pendingPrefillRef.current = null;
    catGenRef.current++;
    schemaGenRef.current++;
    setPrefilling(false);
  }
  const [zipBusy, setZipBusy] = useState(false);
  const [pdfBusy, setPdfBusy] = useState(false);
  const [compareOpen, setCompareOpen] = useState(false);

  function refreshHistory() {
    // No persistence without Lakebase — nothing to fetch or list.
    if (historyState !== 'saved') return;
    apiGet<HistoryResponse>('/assess/history')
      .then((h) => setHistory(h.snapshots || []))
      .catch(() => {});
  }

  // Export every pillar at once: a ZIP with summary.csv + one CSV per pillar that
  // has drill-down rows (in canonical pillar order).
  async function handleExportAll() {
    setZipBusy(true);
    setError(null);
    try {
      await downloadAllZip(config.pillars.map((cp) => pillarsByKey[cp.key]).filter(Boolean));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setZipBusy(false);
    }
  }

  // Export the whole scorecard as a branded PDF readout (issue #15). Prefer the
  // saved snapshot (server-authoritative, smallest request); fall back to the
  // in-session scorecard when history isn't persisted. The drill-down rows and
  // per-query SQL are dropped from the inline payload — they bloat the body and
  // aren't part of the executive readout (the CSV export covers those).
  async function exportPdf() {
    if (pdfBusy || !overall) return;
    const tab = window.open('', '_blank');
    setPdfBusy(true);
    setError(null);
    try {
      let body: Record<string, unknown>;
      if (currentId != null) {
        body = { snapshot_id: currentId };
      } else {
        const pillars = config.pillars
          .map((cp) => pillarsByKey[cp.key])
          .filter(Boolean)
          .map(({ drill_down, table_detail, source_queries, ...rest }) => rest);
        body = { scorecard: { overall, pillars, top_gaps: topGaps } };
      }
      const res = await fetch('/api/assess/pdf', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        // Surface the server's specific message (JSON {error} for 400/404, plain
        // text for 503/500) instead of a generic failure, so "run an assessment
        // first" / "not found" actually reach the user.
        const raw = await res.text().catch(() => '');
        let msg = raw;
        try { msg = JSON.parse(raw)?.error || raw; } catch { /* not JSON — use raw */ }
        throw new Error(msg || 'PDF generation failed');
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      // Reuse the tab opened in the click gesture; otherwise try once more. If both
      // are blocked (pop-up blocker), tell the user rather than failing silently.
      const viewer = tab || window.open(url, '_blank');
      if (!viewer) {
        URL.revokeObjectURL(url);
        throw new Error('Your browser blocked the PDF tab — allow pop-ups for this app and try again.');
      }
      if (tab) tab.location.href = url;
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } catch (e) {
      if (tab) tab.close();
      setError((e as Error).message);
    } finally {
      setPdfBusy(false);
    }
  }

  useEffect(() => {
    refreshHistory();
    apiGet<WorkspacesResponse>('/workspaces')
      .then((r) => {
        setWorkspaces(r.workspaces || []);
        // Seed the default selection to the current workspace if the config didn't.
        if (!config.workspace_id && r.current_workspace_id) {
          setWsFilter({ mode: 'include', workspace_ids: [r.current_workspace_id] });
        }
      })
      .catch(() => {});
    // A run that is still working (this tab was closed or reloaded meanwhile): show its progress again.
    let mounted = true;
    // Busy until we know whether a run is being followed (and while it is attached).
    setBusy(true);
    void reattachActive({
      getActive: fetchActive,
      attach: (id, remembered) => follow({ attachTo: id, remembered }),
      mounted: () => mounted,
      remembered: rememberedRun,
    }).finally(() => {
      if (mounted) setBusy(false);
    });
    return () => {
      mounted = false;
      abortRef.current?.abort();
    };
  }, []);

  // Refetch the catalog options whenever the workspace selection changes, so the
  // catalog filter always reflects the catalogs bound to the chosen workspaces.
  useEffect(() => {
    const include = wsFilter.mode === 'include' && wsFilter.workspace_ids.length > 0;
    const qs = include
      ? `?workspace_ids=${encodeURIComponent(wsFilter.workspace_ids.join(','))}&mode=include`
      : `?mode=${wsFilter.mode}`;
    // A prefill is pending: clear the catalog selection first so the derived
    // `singleCatalog` passes through null, which guarantees the schema effect
    // re-fires once the prefilled catalog lands (even if it equals the prior one).
    if (pendingPrefillRef.current && !pendingPrefillRef.current.catalogsDone) setCatFilter([]);
    const gen = ++catGenRef.current;
    setCatalogsLoading(true);
    apiGet<CatalogsResponse>(`/catalogs${qs}`)
      .then((r) => {
        // Ignore a response from a superseded request: a newer workspace change
        // already took over, and acting here would seed/clear the wrong prefill.
        if (gen !== catGenRef.current) return;
        const list = r.catalogs || [];
        setCatalogs(list);
        setCatalogsAvailable(r.available);
        const pf = pendingPrefillRef.current;
        if (pf && !pf.catalogsDone) {
          // Seed from the recorded scope, dropping catalogs that no longer exist.
          const picked = intersectNames(pf.catalogs, list.map((c) => c.name));
          setCatFilter(picked);
          pf.catalogsDone = true;
          // Schemas only apply to a single catalog; record it as the schema half's
          // target so a later /schemas response for a different catalog can't seed it.
          pf.targetCatalog = picked.length === 1 ? picked[0] : null;
          // Not a single catalog → there is no schema half; the restore is finished.
          if (picked.length !== 1) { pendingPrefillRef.current = null; setPrefilling(false); }
        } else {
          setCatFilter([]); // reset to no filter (empty = assess all) for the new workspace scope
          // A fresh workspace change after the catalog half was already seeded
          // invalidates a still-pending schema half — drop it so it can't mis-apply.
          if (pf) { pendingPrefillRef.current = null; setPrefilling(false); }
        }
      })
      .catch(() => {
        if (gen !== catGenRef.current) return;
        setCatalogs([]); setCatalogsAvailable(false);
        if (pendingPrefillRef.current) { pendingPrefillRef.current = null; setPrefilling(false); }
      })
      .finally(() => { if (gen === catGenRef.current) setCatalogsLoading(false); });
  }, [wsFilter]);

  // Schema picker lists schemas only after the user picks exactly one catalog.
  useEffect(() => {
    // Bump first so a pending /schemas response is invalidated the moment the
    // selected catalog changes — including back to none — preventing a stale
    // response from seeding schemas for a catalog that is no longer selected.
    const gen = ++schemaGenRef.current;
    if (!singleCatalog) {
      setSchemas([]);
      setSchemasAvailable(true);
      setSchemaFilter([]);
      // While the catalog half is still resolving (catalogsDone === false) this null is
      // the transient clear from the catalog effect — leave the prefill alone. But once
      // the catalog half IS done, going to zero/multiple catalogs means the schema half
      // can never land: end the restore here so `prefilling` can't get stuck true.
      const pf = pendingPrefillRef.current;
      if (pf && pf.catalogsDone) { pendingPrefillRef.current = null; setPrefilling(false); }
      return;
    }
    setSchemasLoading(true);
    setSchemaFilter([]);
    apiGet<SchemasResponse>(`/schemas?catalog=${encodeURIComponent(singleCatalog)}`)
      .then((r) => {
        // Ignore a response for a catalog that is no longer the selected one.
        if (gen !== schemaGenRef.current) return;
        const list = r.schemas || [];
        setSchemas(list);
        setSchemasAvailable(r.available);
        const pf = pendingPrefillRef.current;
        if (pf && pf.catalogsDone) {
          // Only seed when this response is for the prefill's TARGET catalog; a scope
          // change to another catalog must not consume the pending schema prefill.
          // Either way the restore resolves here, so `prefilling` is always cleared.
          if (pf.targetCatalog === singleCatalog) {
            setSchemaFilter(intersectNames(pf.schemas, list.map((s) => s.name)));
          }
          pendingPrefillRef.current = null;
          setPrefilling(false);
        }
      })
      .catch(() => {
        if (gen !== schemaGenRef.current) return;
        setSchemas([]);
        setSchemasAvailable(false);
        if (pendingPrefillRef.current) { pendingPrefillRef.current = null; setPrefilling(false); }
      })
      .finally(() => { if (gen === schemaGenRef.current) setSchemasLoading(false); });
  }, [singleCatalog]);

  // The workspace the assessment is scoped to (the deployed workspace). Shown as a
  // read-only label in place of a picker.
  const scopedWorkspaceName = useMemo(() => {
    const id = wsFilter.workspace_ids[0];
    const w = workspaces.find((ws) => ws.is_current) || (id ? workspaces.find((ws) => ws.id === id) : undefined);
    // Never the bare id: until /workspaces answers (it can take a few seconds on a cold
    // warehouse), the label reads "the deployed workspace".
    return w?.name || null;
  }, [workspaces, wsFilter]);

  const scopedWorkspaceLabel = (
    <span className="inline-flex items-center gap-1.5 rounded-md border border-gray-200 bg-gray-50 px-2.5 py-1.5 text-xs text-ink-600 max-w-[240px]">
      <Server size={13} className="text-ink-400 shrink-0" />
      <span className="truncate">Scoped to <span className="font-medium text-ink-800">{scopedWorkspaceName || 'the deployed workspace'}</span></span>
    </span>
  );

  const completedCount = Object.keys(pillarsByKey).length;
  const totalPillars = config.pillars.length;

  // Progress-bar fill (#175): count completed pillars, plus the Metadata pillar's
  // own intra-pillar fraction while it is still scanning (its column-coverage pass
  // over every catalog is by far the longest step, so without this the bar can sit
  // on one notch for a long time). Presentational only; never exceeds 100%.
  const weightedComplete = useMemo(() => {
    let c = completedCount;
    if (!pillarsByKey['metadata']) {
      const f = progressFracByKey['metadata'];
      if (f && f.total > 0) c += Math.min(1, Math.max(0, f.done / f.total));
    }
    return Math.min(c, totalPillars);
  }, [completedCount, totalPillars, pillarsByKey, progressFracByKey]);

  // Fraction 0..1 for the running progress bar; guards totalPillars === 0 so an empty
  // pillar config can't produce NaN% width.
  const progressFraction = totalPillars > 0 ? Math.min(1, weightedComplete / totalPillars) : 0;

  const radarData = useMemo(
    () =>
      config.pillars
        // A not-scored pillar has no value to plot (a 0 would look measured), so it is left off.
        .filter((p) => !pillarsByKey[p.key]?.score_excluded)
        .map((p) => ({
          // Use the pillar's card title (name), not its long description, so the
          // radar labels match the pillar cards below.
          pillar: p.name,
          score: Math.round(pillarsByKey[p.key]?.score ?? 0),
        })),
    [config.pillars, pillarsByKey]
  );

  // "Readiness over time" only plots runs with the SAME scope (#89): a run on
  // catalog A next to one on A+B isn't a trend. Default to the scope of the run on
  // screen; the picker switches to another saved scope. Runs saved before scopes
  // were recorded (no scope_hash) are left out.
  const trendScopes = useMemo(() => scopeOptions(history), [history]);
  const autoTrendScope = useMemo(() => defaultTrendScope(history, currentId), [history, currentId]);
  const [pickedTrendScope, setPickedTrendScope] = useState<string | null>(null);
  // A pick lasts until a different run is shown (then follow that run's scope).
  useEffect(() => setPickedTrendScope(null), [currentId]);
  const trendScope = resolveTrendScope(pickedTrendScope, trendScopes, autoTrendScope);
  const trendData = useMemo(
    () =>
      trendRuns(history, trendScope).map((h) => ({
        date: new Date(h.created_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }),
        score: h.overall_score,
      })),
    [history, trendScope]
  );

  async function run() {
    if (phase === 'running') return;
    // Don't submit while a run's scope is still being restored into the pickers: the
    // catalog filter is transiently empty (= all catalogs), which would broaden the
    // assessment beyond the recorded scope (#175).
    if (prefilling) return;
    setConflictRunId(null);
    await follow({
      body: buildAssessBody(wsFilter, catFilter, schemaFilter),
    });
  }

  /** Follow a run (a new one, `body`, or one already working, `attachTo`) until it ends.
   * What is on screen is kept until the run is live (started, or its first event
   * arrived), so a refused start or a run that is gone leaves the page as it was. */
  async function follow({ body, attachTo, remembered = null }: { body?: unknown; attachTo?: string; remembered?: RememberedRun | null }) {
    if (!gate.tryStart()) return;
    setBusy(true);
    const controller = new AbortController();
    abortRef.current = controller;

    const collected: Record<string, PillarScore> = {};
    const progress: Record<string, string> = {};
    let completed = false;
    let began = false;
    const begin = (runId: string) => {
      began = true;
      setError(null);
      setErrorDetails(null);
      setNotice(null);
      setConflictRunId(null);
      setPillarsByKey({});
      setProgressByKey({});
      setProgressFracByKey({});
      setOverall(null);
      setTopGaps([]);
      setCurrentId(null);
      setPhase('running');
      setActiveRunId(runId);
      if (viewerRef.current) rememberRun(runId, viewerRef.current);
    };
    const pending = (): PendingPillar[] =>
      config.pillars
        .filter((cp) => !collected[cp.key])
        .map((cp) => ({ name: cp.name, progress: progress[cp.key] }));
    const showError = (message: string, lines: string[]) => {
      // The build goes into every run error, so a copied report says which deploy it came from.
      const all = [...lines, ...buildLines(config.build)];
      setError(message);
      setErrorDetails(all.length ? { message, lines: all } : null);
    };
    const idlePhase = () => setPhase(Object.keys(collected).length > 0 ? 'done' : 'idle');
    try {
      await runAssessment({
        body: body ?? {},
        runId: attachTo,
        signal: controller.signal,
        pending,
        onRunId: (id) => {
          if (!began) begin(id);
        },
        onEvent: (ev) => {
          if (ev.type === 'pillar') {
            collected[ev.pillar.key] = ev.pillar;
            setPillarsByKey({ ...collected });
          } else if (ev.type === 'pillar_progress') {
            progress[ev.key] = ev.detail;
            setProgressByKey((prev) => ({ ...prev, [ev.key]: ev.detail }));
            if (typeof ev.done === 'number' && typeof ev.total === 'number' && ev.total > 0) {
              setProgressFracByKey((prev) => ({ ...prev, [ev.key]: { done: ev.done, total: ev.total } }));
            }
          } else if (ev.type === 'complete') {
            completed = true;
            forgetRun();
            setNotice(unsavedRunNotice(ev, historyState === 'saved'));
            setOverall(ev.overall);
            setTopGaps(ev.top_gaps);
            setScorecard({ overall: ev.overall, pillars: ev.pillars, top_gaps: ev.top_gaps });
            setPhase('done');
            const done = completionEffects(ev, historyState === 'saved');
            if (done.currentId != null) setCurrentId(done.currentId);
            if (done.refreshHistory) refreshRef.current();
          } else if (isUserStop(ev)) {
            forgetRun();
            setNotice(RUN_STOPPED_NOTICE);
          } else if (ev.type === 'error') {
            forgetRun();
            showError(ev.error, serverErrorDetails(ev, pending()));
          }
        },
      });
      if (!completed && began) idlePhase();
      forgetRun();
    } catch (e) {
      // Unmount or reload: this tab stops following. The run itself is not cancelled.
      if ((e as Error).name === 'AbortError') return;
      const failure = followFailure(e, { fromRemembered: remembered !== null, began });
      if (failure === 'conflict') {
        // One run per user: the page keeps what it showed; offer to open the one working, or stop it.
        const blocking = await conflictingRunId(fetchActive);
        if (blocking) {
          setConflictShared(blocking.shared);
          setConflictRunId(blocking.runId);
        } else {
          showError(RUN_JUST_FINISHED, []);
        }
        return;
      }
      forgetRun();
      if (failure === 'last-run-gone') {
        // The remembered run is no longer on the server. If it finished while the page was
        // away, its saved result is shown; otherwise say it did not finish (or was not saved).
        const finishedId = remembered && historyState === 'saved'
          ? await findFinishedWhileAway({
              list: () => apiGet<HistoryResponse>('/assess/history').then((h) => h.snapshots || []),
              runId: remembered.runId,
            })
          : null;
        if (finishedId != null) {
          await loadSnapshot(finishedId);
          setNotice(FINISHED_WHILE_AWAY_NOTICE);
          refreshRef.current();
        } else if (historyState === 'saved') {
          showError(RUN_LOST_MESSAGE, []);
        } else {
          setNotice(LAST_RUN_UNSAVED_NOTICE);
        }
        return;
      }
      if (e instanceof AssessRunError) showError(e.message, e.details);
      else showError((e as Error).message, []);
      if (began) idlePhase();
    } finally {
      gate.end();
      setBusy(false);
      if (abortRef.current === controller) abortRef.current = null;
      setActiveRunId(null);
    }
  }

  /** Stop a run: the one this tab follows, or (`blocking`) the one that refused a new start.
   * A failed stop is shown and changes nothing else. A run that already ended is said so. */
  async function stopRunById(runId: string, blocking: boolean) {
    try {
      const outcome = await stopWithConfirm({
        runId,
        message: blocking ? STOP_CONFLICT_CONFIRM : STOP_CONFIRM,
        confirm: (m) => window.confirm(m),
        del: apiDelete,
      });
      if (outcome === 'declined') return;
      if (blocking) {
        setConflictRunId(null);
        setNotice(outcome === 'stopped' ? RUN_STOPPED_EARLIER : RUN_ALREADY_ENDED);
      } else if (outcome === 'ended') {
        setNotice(RUN_ALREADY_ENDED);
      }
      if (outcome === 'ended') refreshHistory();
    } catch (e) {
      setError(`Could not stop ${blocking ? 'the earlier assessment' : 'the assessment'}: ${(e as Error).message}. It is still running; try again.`);
    }
  }

  // "New assessment": go back to the intro page so the user can set the scope
  // (catalogs / schemas) before running. It does not start a run by itself.
  // The last completed scorecard stays in the parent, so the Plan tab keeps it.
  //
  // Scope prefill (#175): when starting from a completed/viewed run, preselect that
  // run's recorded scope so the pickers don't show a stale live selection. The
  // workspace filter is applied here (which drives the catalog refetch); the catalog
  // and schema selections are stashed and seeded as each list resolves (see the
  // option effects). Runs saved before scopes were recorded (scope == null) keep the
  // old behavior — the live selection is left untouched.
  function startNew() {
    if (phase === 'running') return;
    const scope = currentId != null ? history.find((h) => Number(h.id) === Number(currentId))?.scope : null;
    // Fully cancel any restore already in flight before starting this one, so a
    // second New can't leave a stale prefill behind or ungate Run against the
    // transiently-empty scope (bumps generations → old responses are ignored).
    cancelPrefill();
    setError(null);
    setErrorDetails(null);
    setPillarsByKey({});
    setProgressByKey({});
    setProgressFracByKey({});
    setOverall(null);
    setTopGaps([]);
    setCurrentId(null);
    setExpanded(null);
    setPhase('idle');
    if (scope) {
      pendingPrefillRef.current = {
        catalogs: scope.catalogs || [],
        schemas: scope.schemas || [],
        catalogsDone: false,
        targetCatalog: null,
      };
      // Gate Run (and freeze scope editing) until the scope is restored or the restore
      // fails, so a run can't be submitted against the transiently-empty (= "all")
      // catalog filter and the user can't change scope mid-restore.
      setPrefilling(true);
      // New object reference so the catalog-options effect refetches and the prefill
      // is consumed even when the recorded workspace equals the current selection.
      setWsFilter({
        mode: scope.workspace_mode === 'exclude' ? 'exclude' : 'include',
        workspace_ids: [...scope.workspace_ids],
      });
    }
    // No recorded scope → cancelPrefill already ungated Run; nothing more to do.
  }

  async function loadSnapshot(id: number) {
    if (loadingId) return;
    setLoadingId(id);
    setError(null);
    try {
      const res = await apiGet<SnapshotResponse>(`/assess/snapshot/${id}`);
      const sc = res.scorecard;
      setPillarsByKey(Object.fromEntries(sc.pillars.map((p) => [p.key, p])));
      setOverall(sc.overall);
      setTopGaps(sc.top_gaps);
      setScorecard(sc);
      setExpanded(null);
      setCurrentId(id);
      setPhase('done');
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setLoadingId(null);
    }
  }

  const running = phase === 'running';

  // Left sidebar: chat-history list of this user's assessments.
  const sidebar = (
    <aside className="lg:sticky lg:top-6 self-start space-y-3">
      <button
        onClick={startNew}
        disabled={running || busy || prefilling}
        className="btn-primary w-full flex items-center justify-center gap-1.5 text-sm"
      >
        <Plus size={15} /> New assessment
      </button>
      {history.length >= 2 && (
        <button
          onClick={() => setCompareOpen(true)}
          className="btn-secondary w-full flex items-center justify-center gap-1.5 text-sm"
          title="Compare two assessments and see what moved per pillar"
        >
          <GitCompareArrows size={15} /> Compare
        </button>
      )}
      <div className="card p-2">
        <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-ink-400 px-2 py-1.5">
          <History size={13} className="text-databricks-500" /> Assessments
        </h3>
        {running && (
          <div className="rounded-lg border border-databricks-200 bg-databricks-50 px-3 py-2 mb-1 flex items-center gap-2">
            <Loader2 size={14} className="animate-spin text-databricks-500" />
            <span className="text-xs text-ink-600">Running… {completedCount}/{totalPillars}</span>
          </div>
        )}
        {historyState === 'unavailable' && !running ? (
          <p className="text-xs text-amber-700 px-2 py-2" data-testid="history-off-sidebar">
            {HISTORY_OFF}
          </p>
        ) : history.length === 0 && !running ? (
          <p className="text-xs text-ink-400 px-2 py-2">No assessments yet. Run one to get started.</p>
        ) : (
          <div className="space-y-1 max-h-[calc(100vh-220px)] overflow-y-auto">
            {history.map((h) => {
              const active = currentId === h.id;
              return (
                <button
                  key={h.id}
                  onClick={() => loadSnapshot(Number(h.id))}
                  disabled={loadingId != null}
                  className={`w-full flex items-center gap-2.5 rounded-lg border px-3 py-2 text-left transition-colors ${
                    active ? 'border-databricks-400 bg-databricks-50' : 'border-transparent hover:bg-gray-50'
                  }`}
                >
                  <span className="text-base font-bold tabular-nums w-8 text-center shrink-0" style={{ color: scoreColor(h.overall_score) }}>
                    {Math.round(h.overall_score)}
                  </span>
                  <span className="flex-1 min-w-0" title={scopeDetail(h.scope)}>
                    <span className="block text-xs font-medium text-ink-700 truncate">{fmtWhen(h.created_at)}</span>
                    <span className="block text-[11px] text-ink-400 truncate" data-testid="history-scope">
                      {scopeLabel(h.scope)}
                    </span>
                  </span>
                  {loadingId === h.id && <Loader2 size={13} className="animate-spin text-ink-400 shrink-0" />}
                </button>
              );
            })}
          </div>
        )}
      </div>
    </aside>
  );

  // ---- Idle main pane: explicit start screen -------------------------------
  const idleMain = (
    <div className="card p-8">
      <div className="text-center">
        <div className="w-12 h-12 rounded-xl bg-databricks-50 flex items-center justify-center mx-auto mb-4">
          <GaugeIcon size={24} className="text-databricks-500" />
        </div>
        <h2 className="text-xl font-bold text-ink-900">Assess your Genie Ontology readiness</h2>
        <p className="text-sm text-ink-600 mt-2 leading-relaxed">
          This reads your Unity Catalog metadata (catalogs, comments, constraints, metric views,
          Genie Agents, tags) to score your readiness across seven pillars. It is read-only. It reads
          with your own access when the app can act as you, and as the app's service principal
          otherwise. A run usually takes a few minutes; fewer catalogs make it faster.
        </p>
      </div>

      {/* Business-user primer: what Genie Ontology is */}
      <div className="mt-6 rounded-lg bg-databricks-50 border border-databricks-100 p-4 text-left">
        <h3 className="flex items-center gap-1.5 text-sm font-semibold text-ink-900 mb-1.5">
          <Sparkles size={15} className="text-databricks-500" /> What is Genie Ontology?
        </h3>
        <p className="text-sm text-ink-700 leading-relaxed">
          Genie Ontology is the business-aware context layer that lets Genie answer from your
          <span className="font-medium"> authoritative </span> source instead of guessing. It combines
          the context you govern and certify — metric views, domains, and Pages — with
          context Genie learns from the assets you already have (dashboards, saved queries, Genie
          Agents), and ranks every signal by authority so answers stay accurate, governed, and
          permission-aware. Getting ready for it means maturing that governed foundation, which is
          exactly what this assessment measures.
        </p>
      </div>

      {/* What's required to run the assessment */}
      <div className="mt-4 rounded-lg bg-gray-50 border border-gray-200 p-4 text-left">
        <h3 className="flex items-center gap-1.5 text-sm font-semibold text-ink-900 mb-2">
          <ListChecks size={15} className="text-databricks-500" /> What's required to run this assessment
        </h3>
        <ul className="space-y-1.5 text-sm text-ink-700">
          <li className="flex items-start gap-2"><span className="text-ink-300 mt-0.5">•</span><span>A workspace with <span className="font-medium">Unity Catalog</span> enabled.</span></li>
          <li className="flex items-start gap-2"><span className="text-ink-300 mt-0.5">•</span><span>A <span className="font-medium">SQL warehouse</span> for the read-only metadata queries.</span></li>
          <li className="flex items-start gap-2"><span className="text-ink-300 mt-0.5">•</span><span>Read access for the app's <span className="font-medium">service principal</span>: <code className="text-xs">USE CATALOG</code> / <code className="text-xs">USE SCHEMA</code> / <code className="text-xs">SELECT</code> on <code className="text-xs">system.information_schema</code>, <code className="text-xs">system.access</code>, <code className="text-xs">system.query</code>, plus the catalogs you want assessed. Deploy applies these automatically; it falls back to each catalog's own <code className="text-xs">information_schema</code> if system tables aren't granted.</span></li>
          <li className="flex items-start gap-2"><span className="text-ink-300 mt-0.5">•</span><span><span className="font-medium">Optional:</span> <code className="text-xs">CAN_RUN</code> on your Genie Agents so the Genie pillar can count and assess them.</span></li>
          <li className="flex items-start gap-2"><span className="text-ink-300 mt-0.5">•</span><span><span className="font-medium">Optional:</span> <code className="text-xs">MANAGE DISCOVER</code> on the app&apos;s service principal (an account admin grants it in Discover → Manage Domains) so the Domains pillar can read Discover domains. Without it, that pillar is not scored and is left out of the overall score.</span></li>
          <li className="flex items-start gap-2"><span className="text-ink-300 mt-0.5">•</span><span>The <span className="font-medium">Plan</span> tab additionally uses your workspace's Foundation Model API to generate a plan against a saved assessment.</span></li>
        </ul>
        <p className="text-xs text-ink-400 mt-2.5">
          It's read-only and degrades gracefully — any pillar the service principal can't read is
          marked "not available" rather than failing the run.
          {historyState === 'saved' && ' Every run is saved to your history.'}
        </p>
        {historyState === 'not_attached' && (
          <p className="mt-2.5 flex items-start gap-1.5 rounded-md bg-amber-50 border border-amber-200 px-2.5 py-2 text-xs text-amber-800">
            <AlertTriangle size={13} className="mt-0.5 shrink-0 text-amber-500" />
            <span>
              <span className="font-medium">Assessments aren't saved on this deployment.</span> No
              Lakebase database is attached, so results and generated plans live only in this browser
              session and are lost on refresh. Lakebase is optional — add a Lakebase database to the app
              as the <code className="text-[11px]">lakebase-db</code> resource to persist history per user.
            </span>
          </p>
        )}
        {historyState === 'unavailable' && <HistoryOffNotice />}
      </div>

      <div className="mt-6 flex flex-col items-center gap-2">
        <div className="flex flex-wrap items-center justify-center gap-2">
          {scopedWorkspaceLabel}
          <CatalogFilter
            catalogs={catalogs}
            available={catalogsAvailable}
            loading={catalogsLoading}
            value={catFilter}
            onChange={setCatFilter}
            disabled={prefilling}
          />
          <SchemaFilter
            schemas={schemas}
            available={schemasAvailable}
            loading={schemasLoading}
            value={schemaFilter}
            onChange={setSchemaFilter}
            disabled={prefilling}
            locked={!singleCatalog}
          />
        </div>
      </div>

      <div className="text-center">
        {error && <ErrorNotice message={error} details={shownDetails} centered />}
        {notice && <p className="text-sm text-ink-600 mt-3" data-testid="run-notice">{notice}</p>}
        {conflictRunId && (
          <div className="mt-3 inline-flex flex-col items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900" data-testid="run-conflict">
            <p>
              {conflictShared
                ? 'Another assessment is already running in this workspace. Open it to follow its progress, or stop it.'
                : 'An assessment is already running. Open it to follow its progress, or stop it.'}
            </p>
            <div className="flex items-center gap-2">
              <button onClick={() => void follow({ attachTo: conflictRunId })} disabled={busy} className="btn-primary py-1 px-3 text-xs disabled:opacity-60">
                Open it
              </button>
              <button onClick={() => void stopRunById(conflictRunId, true)} className="btn-secondary py-1 px-3 text-xs">
                Stop it
              </button>
            </div>
          </div>
        )}
        {prefilling && (
          <p className="mt-3 flex items-center justify-center gap-1.5 text-sm text-ink-500" data-testid="prefill-restoring">
            <Loader2 size={14} className="animate-spin text-databricks-500" /> Restoring the previous assessment's scope…
          </p>
        )}
        <button
          onClick={run}
          disabled={busy || prefilling}
          title={prefilling ? "Restoring the previous assessment's scope…" : undefined}
          className="btn-primary mt-4 inline-flex items-center gap-2 disabled:opacity-60"
        >
          <Play size={16} /> Run assessment
        </button>
      </div>
    </div>
  );

  const resultsMain = (
    <div className="space-y-6">
      {/* Overall readiness (done) or progress (running) */}
      <div className="card p-6">
        {running ? (
          <div className="flex items-center gap-4">
            <Loader2 size={28} className="animate-spin text-databricks-500 shrink-0" />
            <div className="flex-1">
              <h2 className="text-base font-semibold text-ink-900">Assessing your workspace…</h2>
              <p className="text-sm text-ink-500 mt-0.5">
                {completedCount} of {totalPillars} pillars complete
              </p>
              <div className="mt-2 h-1.5 rounded-full bg-gray-100 overflow-hidden max-w-md">
                <div
                  className="h-full rounded-full bg-databricks-500 transition-all duration-500"
                  style={{ width: `${progressFraction * 100}%` }}
                />
              </div>
              {historyState === 'saved' ? (
                <p className="text-xs text-ink-500 mt-2">
                  The assessment keeps running if you close this tab. Reopen the app to see its progress or result.
                </p>
              ) : (
                <p className="text-xs text-amber-700 mt-2" data-testid="run-history-off">
                  Runs aren't saved on this deployment, so keep this tab open until the assessment finishes.
                </p>
              )}
            </div>
            {activeRunId && (
              <button
                onClick={() => void stopRunById(activeRunId, false)}
                className="btn-secondary py-1 px-3 flex items-center gap-1.5 text-xs shrink-0 self-start"
                title="Stop this assessment (it is not saved)"
              >
                <Square size={12} /> Stop
              </button>
            )}
          </div>
        ) : (
          overall && (
            <div className="flex flex-col gap-4">
              {/* Top: title + subtext + score, with the orange re-run button next to the title.
                  min-w-0 lets the text column shrink and wrap cleanly. */}
              <div className="flex flex-col sm:flex-row sm:items-start gap-6">
                <Gauge score={overall.score} color={scoreColor(overall.score)} />
                <div className="flex-1 min-w-0">
                  <div className="flex items-start justify-between gap-3 flex-wrap mb-1">
                    <div className="flex flex-col gap-0.5 min-w-0">
                      <span className="text-xs font-semibold uppercase tracking-wider text-ink-400">
                        Readiness for Genie Ontology
                      </span>
                      <div className="flex items-center gap-3 flex-wrap">
                        <h2 className="text-xl font-bold text-ink-900">{overall.readiness_stage}</h2>
                        <LevelBadge level={overall.level} label={overall.level_label} />
                      </div>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      <button
                        onClick={exportPdf}
                        disabled={pdfBusy || running}
                        className="btn-secondary py-1 px-3 flex items-center gap-1.5 text-xs disabled:opacity-60"
                        title="Export this assessment as a branded PDF readout"
                      >
                        {pdfBusy ? <Loader2 size={13} className="animate-spin" /> : <FileDown size={13} />}
                        {pdfBusy ? 'Exporting…' : 'Export PDF'}
                      </button>
                      <button
                        onClick={startNew}
                        disabled={running || busy || prefilling}
                        className="btn-primary py-1 px-3 flex items-center gap-1.5 text-xs"
                      >
                        <RefreshCw size={13} /> New assessment
                      </button>
                    </div>
                  </div>
                  <p className="text-sm text-ink-600 leading-relaxed">{overall.readiness_detail}</p>
                  {overall.readiness_framing && (
                    <p className="text-xs text-ink-500 leading-relaxed mt-2">{overall.readiness_framing}</p>
                  )}
                  <ExcludedPillarsNote excluded={overall.excluded_pillars} />
                  <div className="flex items-center gap-3 flex-wrap mt-2">
                    {config.assess_catalogs.length > 0 && (
                      <p className="text-xs text-ink-400">Assessing catalogs: {config.assess_catalogs.join(', ')}</p>
                    )}
                    {overall.assessed_at && (
                      <p className="text-xs text-ink-400">Assessed {fmtWhen(overall.assessed_at)}</p>
                    )}
                  </div>
                </div>
              </div>
              {/* Bottom: the scope controls (workspace + catalogs). */}
              <div className="flex flex-wrap items-center gap-2 border-t border-gray-100 pt-3">
                {scopedWorkspaceLabel}
                <CatalogFilter
                  catalogs={catalogs}
                  available={catalogsAvailable}
                  loading={catalogsLoading}
                  value={catFilter}
                  onChange={setCatFilter}
                  disabled={running || prefilling}
                />
                <SchemaFilter
                  schemas={schemas}
                  available={schemasAvailable}
                  loading={schemasLoading}
                  value={schemaFilter}
                  onChange={setSchemaFilter}
                  disabled={running || prefilling}
                  locked={!singleCatalog}
                />
              </div>
            </div>
          )
        )}
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 items-stretch">
        {/* Left column: pillar maturity, then readiness-over-time beneath it */}
        <div className="space-y-6">
          <div className="card p-5">
            <h3 className="text-sm font-semibold text-ink-700 mb-2">Pillar maturity</h3>
            <ResponsiveContainer width="100%" height={340}>
              <RadarChart data={radarData} outerRadius="62%" margin={{ top: 24, right: 56, bottom: 24, left: 56 }}>
                <PolarGrid stroke="#e5e7eb" />
                <PolarAngleAxis dataKey="pillar" tick={<RadarTick />} />
                {/* Place the 0–100 radius ladder in the gap BETWEEN the top two
                    spokes (~64° for 7 pillars) so it doesn't collide with the
                    top "Unity Catalog Foundation" label. */}
                <PolarRadiusAxis domain={[0, 100]} tick={{ fontSize: 9, fill: '#97afb2' }} angle={64} />
                <Radar name="Score" dataKey="score" stroke="#FF3621" fill="#FF3621" fillOpacity={0.25} strokeWidth={2} />
                <Tooltip />
              </RadarChart>
            </ResponsiveContainer>
          </div>

          {config.lakebase_enabled && trendScopes.some((o) => o.runs > 1) && (
            <div className="card p-5">
              <div className="flex items-center gap-2 mb-2">
                <TrendingUp size={15} className="text-databricks-500" />
                <h3 className="text-sm font-semibold text-ink-700">Readiness over time</h3>
                {trendScopes.length > 1 ? (
                  <select
                    value={trendScope ?? ''}
                    onChange={(e) => setPickedTrendScope(e.target.value || null)}
                    data-testid="trend-scope"
                    title="Only runs with the same scope are compared"
                    className="ml-auto max-w-[180px] rounded-md border border-gray-200 bg-white px-2 py-1 text-[11px] text-ink-600"
                  >
                    {trendScopes.map((o) => (
                      <option key={o.hash} value={o.hash}>{`${o.label} (${o.runs})`}</option>
                    ))}
                  </select>
                ) : (
                  <span className="ml-auto text-[11px] text-ink-400 truncate">
                    {scopeLabel(history.find((h) => h.scope_hash === trendScope)?.scope)}
                  </span>
                )}
              </div>
              {trendData.length > 1 ? (
                <ResponsiveContainer width="100%" height={140}>
                  <LineChart data={trendData} margin={{ top: 5, right: 10, left: -20, bottom: 0 }}>
                    <XAxis dataKey="date" tick={{ fontSize: 10, fill: '#97afb2' }} />
                    <YAxis domain={[0, 100]} tick={{ fontSize: 10, fill: '#97afb2' }} />
                    <Tooltip />
                    <Line type="monotone" dataKey="score" stroke="#FF3621" strokeWidth={2} dot={{ r: 3 }} />
                  </LineChart>
                </ResponsiveContainer>
              ) : (
                <p className="text-xs text-ink-400 py-6 text-center" data-testid="trend-single-run">
                  Only one run has this scope so far. Run again with the same catalogs to see a trend.
                </p>
              )}
            </div>
          )}
        </div>

        {/* Right column: top gaps, extended to match the left column's height */}
        <div className="card p-5 flex flex-col">
          <h3 className="text-sm font-semibold text-ink-700 mb-3">Top gaps to close</h3>
          {running ? (
            <p className="text-sm text-ink-400">Identifying gaps as pillars complete…</p>
          ) : topGaps.length === 0 ? (
            <p className="text-sm text-ink-400">No major gaps detected.</p>
          ) : (
            <ul className="space-y-2">
              {topGaps.map((g, i) => (
                <li key={i} className="flex items-start gap-2 text-sm">
                  <AlertTriangle size={15} className="mt-0.5 shrink-0 text-amber-500" />
                  <span>
                    <span className="font-medium text-ink-800">{g.pillar}:</span>{' '}
                    <span className="text-ink-600">{g.gap}</span>
                    {g.impact && (
                      <span className="block text-xs text-ink-500 mt-0.5 leading-relaxed">
                        <span className="font-medium text-ink-600">Impact for Genie Ontology: </span>
                        {g.impact}
                      </span>
                    )}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      {/* Pillar cards — all pillars in canonical order; skeleton until each arrives */}
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-3">
          <h3 className="text-sm font-semibold text-ink-700">Pillars</h3>
          {phase === 'done' && Object.values(pillarsByKey).some((p) => (p.drill_down?.rows?.length ?? 0) > 0) && (
            <button
              onClick={handleExportAll}
              disabled={zipBusy}
              className="btn-secondary py-1.5 px-3 inline-flex items-center gap-1.5 text-xs disabled:opacity-60"
              title="Download a ZIP with a summary sheet and one CSV per pillar"
            >
              {zipBusy ? <Loader2 size={13} className="animate-spin" /> : <Download size={13} />}
              Export all to CSV
            </button>
          )}
        </div>
        {config.pillars.map((cp) => {
          const p = pillarsByKey[cp.key];
          if (!p) {
            const prog = progressByKey[cp.key];
            return (
              <div key={cp.key} className="card flex items-center gap-4 px-4 py-3 opacity-70">
                <Loader2 size={16} className="animate-spin text-ink-300 shrink-0 w-12" />
                <div className="flex-1 min-w-0">
                  <span className="font-semibold text-ink-500">{cp.name}</span>
                  <p className="text-xs text-ink-400 mt-0.5 truncate" title={prog || undefined}>{prog || 'Checking…'}</p>
                </div>
              </div>
            );
          }
          const open = expanded === p.key;
          const s = levelStyle(p.level);
          return (
            <div key={p.key} className={`card overflow-hidden ${!p.available ? 'opacity-80' : ''}`}>
              <button
                onClick={() => setExpanded(open ? null : p.key)}
                className="w-full flex items-center gap-4 px-4 py-3 text-left hover:bg-gray-50 transition-colors"
              >
                <div className="w-12 text-center shrink-0">
                  {p.score_excluded ? (
                    <div className="text-lg font-bold text-ink-400" title={NOT_SCORED_EXPLAINER}>
                      —
                    </div>
                  ) : (
                    <div className="text-lg font-bold tabular-nums" style={{ color: scoreColor(p.score) }}>
                      {Math.round(p.score)}
                    </div>
                  )}
                </div>
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-semibold text-ink-900">{p.name}</span>
                    {!p.score_excluded && <LevelBadge level={p.level} label={p.level_label} />}
                    {p.score_excluded ? (
                      <span className="text-[11px] text-ink-500 italic">not scored</span>
                    ) : (
                      !p.available && <span className="text-[11px] text-ink-400 italic">not available</span>
                    )}
                    {p.identity && <IdentityBadge identity={p.identity} />}
                  </div>
                  <p className="text-xs text-ink-500 mt-0.5 truncate">
                    {p.score_excluded ? p.score_excluded_reason || NOT_SCORED_EXPLAINER : p.short}
                  </p>
                </div>
                <div className="hidden sm:block w-24 shrink-0">
                  {!p.score_excluded && (
                    <div className="h-1.5 rounded-full bg-gray-100 overflow-hidden">
                      <div className="h-full rounded-full" style={{ width: `${p.score}%`, backgroundColor: s.hex }} />
                    </div>
                  )}
                </div>
                <ChevronDown size={18} className={`shrink-0 text-ink-400 transition-transform ${open ? 'rotate-180' : ''}`} />
              </button>
              {open && <PillarDetail pillar={p} config={config} />}
            </div>
          );
        })}
      </div>

      {notice && <p className="text-sm text-ink-600" data-testid="run-notice">{notice}</p>}
      {error && <ErrorNotice message={error} details={shownDetails} />}
    </div>
  );

  // The history sidebar (assessments list + "New assessment" button) is only
  // meaningful when runs persist. Without Lakebase there is nothing to list and
  // no cross-run navigation, so drop the sidebar and go single-column.
  if (!config.lakebase_enabled) {
    return (
      <div className="min-w-0 max-w-4xl mx-auto">
        {phase === 'idle' ? idleMain : resultsMain}
      </div>
    );
  }

  return (
    <div className="grid grid-cols-1 lg:grid-cols-[260px_1fr] gap-6">
      {sidebar}
      <div className="min-w-0">
        {phase === 'idle' ? idleMain : resultsMain}
      </div>
      {compareOpen && (
        <CompareModal
          history={history}
          initialCurrentId={currentId ?? undefined}
          onClose={() => setCompareOpen(false)}
        />
      )}
    </div>
  );
}
