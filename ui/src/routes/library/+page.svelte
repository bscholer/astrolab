<script lang="ts">
  import { goto, replaceState } from '$app/navigation';
  import { page } from '$app/stores';
  import { fade, fly, slide } from 'svelte/transition';
  import { flip } from 'svelte/animate';
  import { cubicOut } from 'svelte/easing';
  import {
    api,
    type CalibrationMode,
    type CalibrationStatus,
    type ProjectSummary,
    type ReassignCandidatesResponse,
    type ScanStatusResponse,
    type SessionSummary,
    type Template,
    type TargetDetail,
    type TargetSummary
  } from '$lib/api';
  import { toast } from '$lib/toast.svelte';
  import { shortAgo, formatBytes, formatIntegrationTime, projectTitle, templateShortName } from '$lib/format';
  import SessionRow from '$lib/SessionRow.svelte';
  import LocalStorage from '$lib/LocalStorage.svelte';
  import NasStorage from '$lib/NasStorage.svelte';

  // Tabs, like Tonight's. ?view= keeps the tab across reloads and links.
  // Last night moved to the Projects page; old ?view=night links land on
  // Targets.
  type View = 'library' | 'storage';
  const urlView = $page.url.searchParams.get('view');
  let view = $state<View>(urlView === 'storage' ? 'storage' : 'library');

  function setView(v: View) {
    view = v;
    const url = new URL(window.location.href);
    url.searchParams.set('view', v);
    try {
      replaceState(url, {});
    } catch {
      // Not ready during hydration; the tab still switches.
    }
  }

  let targets = $state<TargetSummary[] | null>(null);
  // Gates the cascading rise-in animation. The stagger looks great on
  // first paint but is noisy when the list re-renders for any other
  // reason (sort change, post-scan refresh), so we play it once.
  let cascadeOnLoad = $state(true);
  let openTargetId = $state<number | null>(null);
  // Detail-per-target, populated in parallel after the targets list lands.
  // Keeping every target's sessions in hand makes expand/collapse feel
  // free: no spinner, no API roundtrip when the user clicks.
  let targetDetails = $state<Map<number, TargetDetail>>(new Map());
  // Projects, for each target's project count and the links in its sheet.
  let projects = $state<ProjectSummary[]>([]);

  /** Projects made from each target's sessions, newest edit first. */
  const projectsFor = $derived.by(() => {
    const out = new Map<number, ProjectSummary[]>();
    const sessionTarget = new Map<string, number>();
    for (const [tid, d] of targetDetails) for (const s of d.sessions) sessionTarget.set(String(s.id), tid);
    for (const p of projects) {
      const tids = new Set<number>();
      if (p.master?.target_id != null) tids.add(p.master.target_id);
      for (const sid of p.source_session_ids) {
        const tid = sessionTarget.get(String(sid));
        if (tid != null) tids.add(tid);
      }
      for (const tid of tids) out.set(tid, [...(out.get(tid) ?? []), p]);
    }
    for (const list of out.values()) list.sort((a, b) => b.updated_at.localeCompare(a.updated_at));
    return out;
  });

  /** A tile: one target, or every panel of one mosaic, which the scope
   *  files as a target per panel ('IC 1805 panel 3 of 4'). `id` is the
   *  smallest member's, so a tile keeps its id as panels arrive. */
  type LibEntry = TargetSummary & { ids: number[]; panels: number[] };

  const entries = $derived.by(() => {
    if (!targets) return null;
    const out: LibEntry[] = [];
    const byMosaic = new Map<string, LibEntry>();
    for (const t of targets) {
      if (!t.mosaic) {
        out.push({ ...t, ids: [t.id], panels: [] });
        continue;
      }
      const e = byMosaic.get(t.mosaic);
      if (!e) {
        const first: LibEntry = {
          ...t,
          name: `${t.mosaic} mosaic`,
          resolved_as: null,
          ids: [t.id],
          panels: t.panel != null ? [t.panel] : [],
        };
        byMosaic.set(t.mosaic, first);
        out.push(first);
        continue;
      }
      e.id = Math.min(e.id, t.id);
      e.ids.push(t.id);
      if (t.panel != null) e.panels.push(t.panel);
      e.session_count += t.session_count;
      e.frame_count += t.frame_count;
      e.failed_count += t.failed_count;
      e.bytes_on_disk += t.bytes_on_disk;
      e.integration_seconds = (e.integration_seconds ?? 0) + (t.integration_seconds ?? 0) || null;
      if (t.last_session_at && (!e.last_session_at || t.last_session_at > e.last_session_at)) {
        e.last_session_at = t.last_session_at;
      }
    }
    for (const e of byMosaic.values()) e.panels.sort((a, b) => a - b);
    return out;
  });

  const openTarget = $derived(entries?.find((t) => t.id === openTargetId) ?? null);

  /** Projects made from any of the entry's targets, newest edit first. */
  function entryProjects(e: LibEntry): ProjectSummary[] {
    const seen = new Map<string, ProjectSummary>();
    for (const id of e.ids) for (const p of projectsFor.get(id) ?? []) seen.set(p.id, p);
    return [...seen.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
  }

  /** The entry's sessions, every panel's for a mosaic, oldest first. Undefined
   *  until the details have loaded. */
  function entryDetail(e: LibEntry): TargetDetail | undefined {
    const parts = e.ids.map((id) => targetDetails.get(id));
    if (parts.some((d) => d === undefined)) return undefined;
    if (parts.length === 1) return parts[0];
    const sessions = parts
      .flatMap((d) => d!.sessions)
      .sort((a, b) => (a.started_at ?? '').localeCompare(b.started_at ?? ''));
    return { ...parts[0]!, name: e.name, sessions };
  }

  /** 'Panel 3' for a session of a mosaic panel. */
  function panelTag(s: SessionSummary): string | undefined {
    const m = / panel (\d+) of \d+$/.exec(s.target_name ?? '');
    return m ? `Panel ${m[1]}` : undefined;
  }

  function panelList(e: LibEntry): string {
    return e.panels.length === 1 ? `panel ${e.panels[0]}` : `panels ${e.panels.join(', ')}`;
  }

  function keptPct(t: TargetSummary): number | null {
    return t.frame_count > 0 ? Math.round(((t.frame_count - t.failed_count) / t.frame_count) * 100) : null;
  }

  function shortDay(iso: string): string {
    const d = new Date(iso.length <= 10 ? `${iso}T12:00:00` : iso);
    const opts: Intl.DateTimeFormatOptions = { month: 'short', day: 'numeric' };
    if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
    return d.toLocaleDateString(undefined, opts);
  }

  /** The recipe a new project should start from, by the sessions' filter:
   *  duo-band data gets the duo recipe (with its palettes), the rest the
   *  per-night one. */
  function recipeFor(filter: string | null | undefined): string {
    const want = isDuoBand(filter) ? 'stack_per_night_duo' : 'stack_per_night';
    return !templates || templates.some((t) => t.id === want) ? want : runTemplateId;
  }
  /** 'DWARFIII' and 'DWARF 3' are one scope: the firmware renamed it. Same rule as the server's
   *  job_builder.canon_instrument. */
  function canonInstrument(name: string | null | undefined): string {
    return (name ?? '').replace(/ /g, '').toUpperCase().replace('III', '3');
  }
  /** Duo-band (H-alpha + OIII) or similar narrowband filter; anything else is broadband. */
  function isDuoBand(filter: string | null | undefined): boolean {
    return /ha|oiii|duo|dual|nb|narrow|enhance|extreme/i.test(filter ?? '');
  }
  let scanning = $state(false);
  let scanStatus = $state<ScanStatusResponse | null>(null);
  // When the last scan finished, from the server, so scans it ran on its
  // own (after the scope mirror copies frames) show here too.
  let lastScanAt = $state<string | null>(null);
  // Only scans started from this page toast their results; the mirror's
  // scans run every few minutes through a night and would be noise.
  let userScan = false;
  let nowTick = $state(Date.now());

  // Polling handles: status poll (1.5s) and library reload (4s during scan).
  let _statusPollHandle: ReturnType<typeof setInterval> | null = null;
  let _libraryPollHandle: ReturnType<typeof setInterval> | null = null;

  // Capture root lives in the server-side settings KV; the Library just
  // calls /api/scan against whatever's saved there.
  let captureRoot = $state<string | null>(null);

  // Runs UI: which session's Run panel is open, plus its in-progress form state.
  let templates = $state<Template[] | null>(null);
  let runOpenSessionId = $state<number | null>(null);
  let runTemplateId = $state<string>('calibrate_register_stack');
  let runCalibrationMode = $state<CalibrationMode>('auto');
  let running = $state(false);

  // Reassign popup state. Keyed by session id; only one open at a time.
  // - reassignSessionId: which session row's popup is currently visible.
  // - reassignCandidates: lazy-loaded {targets, catalog} for the open session.
  // - reassignNewNameDraft: free-text input contents for "totally custom name".
  // - reassignSaving: true while the PATCH is in flight.
  let reassignSessionId = $state<number | null>(null);
  let reassignCandidates = $state<ReassignCandidatesResponse | null>(null);
  let reassignLoading = $state(false);
  let reassignNewNameDraft = $state('');
  let reassignSaving = $state(false);

  // Sort selector for the target list. Persisted per-browser so the
  // user's preferred view sticks across reloads. Defaults to 'name'
  // (alphabetical) which matches what /api/targets used to return.
  type SortMode = 'name' | 'integration' | 'recency';
  const SORT_KEY = 'astrolab.library.sort';
  const SORT_MODES: ReadonlySet<SortMode> = new Set(['name', 'integration', 'recency']);
  let sortMode = $state<SortMode>('name');

  function targetSortKey(t: TargetSummary, mode: SortMode): string | number | null {
    if (mode === 'name') {
      // Prefer the common name (Andromeda) over the catalog id; lowercase
      // so the comparator is case-insensitive.
      const display = t.common_name ?? t.name;
      return display ? display.toLowerCase() : null;
    }
    if (mode === 'integration') {
      // Zero integration shouldn't sort above "unknown"; both go to the
      // bottom on descending sort.
      return t.integration_seconds && t.integration_seconds > 0
        ? t.integration_seconds
        : null;
    }
    return t.last_session_at;
  }

  function cmpSortKeys(
    a: string | number | null,
    b: string | number | null,
    descending: boolean,
  ): number {
    // Nulls always sink, regardless of direction, so an unknown row
    // doesn't pretend to be zero or empty string.
    if (a == null && b == null) return 0;
    if (a == null) return 1;
    if (b == null) return -1;
    if (a < b) return descending ? 1 : -1;
    if (a > b) return descending ? -1 : 1;
    return 0;
  }

  const sortedTargets = $derived.by(() => {
    if (!entries) return null;
    // Name ascending (A->Z), the quantitative modes descending
    // (most-integrated / most-recent first).
    const descending = sortMode !== 'name';
    return [...entries].sort((a, b) =>
      cmpSortKeys(targetSortKey(a, sortMode), targetSortKey(b, sortMode), descending),
    );
  });

  function setSort(mode: SortMode) {
    sortMode = mode;
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(SORT_KEY, mode);
    }
  }

  async function load() {
    try {
      const list = await api.listTargets();
      api.listProjects().then((p) => (projects = p), () => {});
      // Schedule the cascade flag to flip off once the staggered intro
      // has had time to play. Length-aware so a big library still gets
      // its full animation, then later refreshes render without it.
      if (cascadeOnLoad && targets === null) {
        const duration = 360 + list.length * 60 + 80 + 50;
        setTimeout(() => {
          cascadeOnLoad = false;
        }, duration);
      }
      targets = list;
      // Fan out detail fetches in parallel so the expand animation
      // never has to wait on the network. Settled-not-rejected so one
      // bad row doesn't poison the others.
      const results = await Promise.allSettled(
        list.map((t) => api.getTarget(t.id))
      );
      const next = new Map<number, TargetDetail>();
      results.forEach((r, i) => {
        if (r.status === 'fulfilled') next.set(list[i].id, r.value);
      });
      targetDetails = next;
    } catch (e) {
      toast.error(`Failed to load targets: ${(e as Error).message}`);
    }
  }

  function openTarget_(id: number) {
    const next = openTargetId === id ? null : id;
    if (next !== openTargetId) {
      // Clear selection across target switches: bundling sessions from
      // different targets is never something we'd want to do silently.
      selectedSessionIds = new Set();
      runOpenSessionId = null;
      // Close any open reassign popup too; it's anchored to a session
      // row inside the previous target's expansion.
      closeReassign();
    }
    openTargetId = next;
  }

  function closeReassign() {
    reassignSessionId = null;
    reassignCandidates = null;
    reassignNewNameDraft = '';
  }

  async function openReassign(session: SessionSummary) {
    if (reassignSessionId === session.id) {
      closeReassign();
      return;
    }
    reassignSessionId = session.id;
    reassignCandidates = null;
    reassignNewNameDraft = '';
    reassignLoading = true;
    try {
      reassignCandidates = await api.getSessionReassignCandidates(session.id);
    } catch (e) {
      toast.error(`Couldn't load reassign options: ${(e as Error).message}`);
      reassignCandidates = { targets: [], catalog: [] };
    } finally {
      reassignLoading = false;
    }
  }

  async function applyReassign(
    body: { target_id?: number; new_target_name?: string }
  ) {
    if (reassignSessionId == null) return;
    reassignSaving = true;
    try {
      await api.patchSession(reassignSessionId, body);
      // Simplest correct refresh: re-pull the whole library. Re-syncs
      // session counts, drops emptied targets, picks up the new target
      // row if one was created.
      await load();
      closeReassign();
      toast.success('Session reassigned');
    } catch (e) {
      toast.error(`Reassign failed: ${(e as Error).message}`);
    } finally {
      reassignSaving = false;
    }
  }

  function handleReassignKey(e: KeyboardEvent) {
    if (e.key !== 'Escape') return;
    if (reassignSessionId != null) closeReassign();
    else if (openTargetId != null) openTarget_(openTargetId);
  }

  // Multi-select state: a set of session ids the user has checked in the
  // currently-open target. Reset whenever the open target changes: bundling
  // sessions across targets is nonsense, and we'd rather have the user
  // re-pick than silently drop selections.
  let selectedSessionIds = $state<Set<number>>(new Set());
  // Track multi-mode submission so we can disable both buttons during it.
  let runningMulti = $state(false);
  // The first checked session 'anchors' the bundle: every other session must
  // share its target/gain/filter/instrument/binning. The anchor is the
  // lowest-id session in the set so the rule is stable as the user toggles
  // checkboxes around. `exptime` is intentionally NOT in this list — the
  // calibrate node picks the right dark per (exptime, temp) bin so mixed-
  // exposure bundles are valid. Keep this list in sync with backend
  // job_builder.COMPAT_FIELDS.
  function getAnchor(detail: TargetDetail | undefined): SessionSummary | null {
    if (!detail || selectedSessionIds.size === 0) return null;
    const id = Math.min(...selectedSessionIds);
    return detail.sessions.find((s) => s.id === id) ?? null;
  }
  const COMPAT_KEYS = [
    'instrument',
    'camera',
    'filter',
    'gain',
    'binning'
  ] as const;
  const COMPAT_LABEL: Record<(typeof COMPAT_KEYS)[number], string> = {
    instrument: 'instrument',
    camera: 'camera',
    filter: 'filter',
    gain: 'gain',
    binning: 'binning'
  };
  /** Returns null when `s` could be added to the selection anchored on
   * `anchor`, or a short reason string when it can't. */
  function incompatibleReason(
    s: SessionSummary,
    anchor: SessionSummary | null
  ): string | null {
    if (!anchor || s.id === anchor.id) return null;
    const mismatches: string[] = [];
    for (const k of COMPAT_KEYS) {
      const same =
        k === 'instrument'
          ? canonInstrument(s[k]) === canonInstrument(anchor[k])
          : s[k] === anchor[k];
      if (same) continue;
      // A broadband night and a duo-band night can be merged (the mixed recipe), so they
      // may differ in filter; two of the same kind may not.
      if (k === 'filter' && isDuoBand(s.filter) !== isDuoBand(anchor.filter)) continue;
      mismatches.push(COMPAT_LABEL[k]);
    }
    // ...and every other picked night of the same kind has to be on the same filter.
    if (!mismatches.includes('filter')) {
      for (const id of selectedSessionIds) {
        const t = sessionById(id);
        if (t && t.id !== s.id && isDuoBand(t.filter) === isDuoBand(s.filter) && t.filter !== s.filter) {
          mismatches.push('filter');
          break;
        }
      }
    }
    if (mismatches.length === 0) return null;
    return `different ${mismatches.join(', ')}`;
  }

  function toggleSelected(s: SessionSummary) {
    const next = new Set(selectedSessionIds);
    if (next.has(s.id)) next.delete(s.id);
    else next.add(s.id);
    if (selectedSessionIds.size === 0 && next.size === 1) runTemplateId = recipeFor(s.filter);
    selectedSessionIds = next;
    // Broadband and duo-band nights together: the recipe that merges them. Back to the
    // single-filter recipe when only one kind is left.
    const picked = [...next].map(sessionById).filter((x): x is SessionSummary => !!x);
    const kinds = new Set(picked.map((x) => isDuoBand(x.filter)));
    if (kinds.size === 2 && (!templates || templates.some((t) => t.id === 'stack_mixed'))) {
      runTemplateId = 'stack_mixed';
    } else if (kinds.size === 1 && runTemplateId === 'stack_mixed') {
      runTemplateId = recipeFor(picked[0].filter);
    }
    // Hide any open per-session run panel; multi-mode owns the run
    // affordance once anything is checked.
    if (next.size > 0) runOpenSessionId = null;
  }

  async function submitMultiRun() {
    if (selectedSessionIds.size === 0) return;
    runningMulti = true;
    try {
      const ids = Array.from(selectedSessionIds).sort((a, b) => a - b);
      const r = await api.createProjectFromSessions({
        session_ids: ids,
        template_id: runTemplateId,
        calibration: { mode: runCalibrationMode }
      });
      goto(`/projects/${r.id}`);
    } catch (e) {
      toast.error(`Couldn't start project: ${(e as Error).message}`);
    } finally {
      runningMulti = false;
    }
  }

  function _stopPolling() {
    if (_statusPollHandle !== null) {
      clearInterval(_statusPollHandle);
      _statusPollHandle = null;
    }
    if (_libraryPollHandle !== null) {
      clearInterval(_libraryPollHandle);
      _libraryPollHandle = null;
    }
  }

  function noteScan(s: ScanStatusResponse) {
    if (s.finished_at != null) lastScanAt = new Date(s.finished_at * 1000).toISOString();
  }

  // Every 30 s: notice scans the server started, and ones that finished
  // between checks, so new sessions appear without a reload.
  async function _checkBackgroundScan() {
    if (scanning) return;
    try {
      const s = await api.scanStatus();
      const before = lastScanAt;
      scanStatus = s;
      noteScan(s);
      if (s.running) _startPolling();
      else if (before !== null && lastScanAt !== before) await load();
    } catch {
      // Try again on the next tick.
    }
  }

  async function _pollStatus() {
    try {
      const s = await api.scanStatus();
      scanStatus = s;
      if (!s.running) {
        // Scan finished (or was never running).
        _stopPolling();
        scanning = false;
        noteScan(s);
        await load();
        const announce = userScan;
        userScan = false;
        if (!announce) return;
        if (s.error) {
          toast.error(`Scan failed: ${s.error}`);
        } else if (s.last_stats) {
          const st = s.last_stats;
          toast.success(
            `Scanned: +${st.inserted} frames, +${st.masters_inserted} masters, -${st.removed} orphans`
          );
          // Only Dwarf 3 is end-to-end validated through processing today.
          // Warn (once) when any frames from another scope landed in the
          // library so the user knows calibration/processing may misbehave.
          const breakdown = st.scope_breakdown ?? {};
          const otherScopes = Object.entries(breakdown)
            .filter(([scope, n]) => scope !== 'dwarf3' && n > 0)
            .map(([scope, n]) => `${scope} (${n})`);
          if (otherScopes.length > 0) {
            toast.info(
              `Detected non-Dwarf-3 captures: ${otherScopes.join(', ')}. ` +
                `Metadata is best-effort; calibration and processing are validated only for Dwarf 3.`,
              15_000
            );
          }
        }
      }
    } catch {
      // Network hiccup — keep polling.
    }
  }

  function _startPolling() {
    scanning = true;
    _stopPolling(); // Clear any pre-existing handles.
    _statusPollHandle = setInterval(_pollStatus, 1500);
    // Reload library every 4s so new sessions appear incrementally.
    _libraryPollHandle = setInterval(load, 4000);
  }

  async function rescan() {
    if (!captureRoot || !captureRoot.trim()) {
      toast.error('No capture root set: open Settings and add one.');
      return;
    }
    userScan = true;
    try {
      await api.scan(captureRoot.trim());
    } catch (e: unknown) {
      // 409 means already running — enter polling mode anyway.
      const status = (e as { status?: number }).status;
      if (status !== 409) {
        toast.error(`Scan failed: ${(e as Error).message}`);
        userScan = false;
        return;
      }
    }
    _startPolling();
  }

  $effect(() => {
    load();
    // Templates rarely change; one fetch at mount is plenty.
    api.listTemplates()
      .then((t) => (templates = t))
      .catch((e) => toast.error(`listTemplates failed: ${(e as Error).message}`));
    // Hydrate the captures path + last-scan timestamp. The path is the
    // load-bearing one (drives whether Refresh works); a transient settings
    // fetch failure shouldn't block the targets list.
    api.getSettings()
      .then((s) => (captureRoot = s.capture_root))
      .catch(() => (captureRoot = null));
    if (typeof localStorage !== 'undefined') {
      const saved = localStorage.getItem(SORT_KEY);
      if (saved && SORT_MODES.has(saved as SortMode)) {
        sortMode = saved as SortMode;
      }
    }
    // If the bootstrap scan is already running when the page loads,
    // enter polling mode without firing a new scan.
    api.scanStatus()
      .then((s) => {
        scanStatus = s;
        noteScan(s);
        if (s.running) _startPolling();
      })
      .catch(() => {});
    // Tick the clock so the muted "scanned 3m ago" line stays fresh
    // without the user reloading, and watch for the server's own scans.
    const handle = setInterval(() => {
      nowTick = Date.now();
      _checkBackgroundScan();
    }, 30_000);
    return () => {
      clearInterval(handle);
      _stopPolling();
    };
  });

  // Read of nowTick keeps this derived reactive to the 30s ticker.
  const lastScanLabel = $derived.by(() => {
    void nowTick;
    if (!lastScanAt) return null;
    return shortAgo(lastScanAt);
  });

  function sessionById(id: number): SessionSummary | undefined {
    for (const d of targetDetails.values()) {
      const s = d.sessions.find((x) => x.id === id);
      if (s) return s;
    }
    return undefined;
  }

  function toggleRun(sessionId: number) {
    runOpenSessionId = runOpenSessionId === sessionId ? null : sessionId;
    if (runOpenSessionId !== null) runTemplateId = recipeFor(sessionById(sessionId)?.filter);
  }

  async function submitRun(sessionId: number) {
    running = true;
    try {
      // Projects are the editable wrapper around jobs: each tweak appends
      // a fresh job to the project's history, with cache hits keeping
      // upstream cheap. The standalone job page still exists for debugging.
      const r = await api.createProjectFromSession({
        session_id: sessionId,
        template_id: runTemplateId,
        calibration: { mode: runCalibrationMode },
      });
      goto(`/projects/${r.id}`);
    } catch (e) {
      toast.error(`Couldn't start project: ${(e as Error).message}`);
    } finally {
      running = false;
    }
  }

  /** Keep only the last 2 path segments for display (e.g. foo/bar.fits). */
  function shortPath(p: string | null): string {
    if (!p) return '';
    const parts = p.replace(/\\/g, '/').split('/').filter(Boolean);
    return parts.slice(-2).join('/');
  }

  function shortDate(iso: string | null): string {
    if (!iso) return '';
    return iso.slice(0, 10);
  }

  function calLabel(kind: string): string {
    return kind[0].toUpperCase();
  }

  const KIND_NAME: Record<string, string> = {
    dark: 'Dark',
    flat: 'Flat',
    bias: 'Bias'
  };

  const QUALITY_HELP: Record<string, string> = {
    exact: 'exact match',
    approx: 'approximate match (within tolerance)',
    none: 'no match found',
    not_needed: 'not needed (scope subtracts on device)'
  };

  function calTitle(c: CalibrationStatus): string {
    const base = `${KIND_NAME[c.kind] ?? c.kind} · ${QUALITY_HELP[c.quality] ?? c.quality}`;
    // Only append the matcher's reason when it adds real info beyond the
    // quality label (it's redundant for 'exact', sometimes useful for
    // 'approx', always useful for 'none' and 'not_needed').
    return c.reason && c.quality !== 'exact' ? `${base}\n${c.reason}` : base;
  }

  // ---- Session notes (light-touch affordance) ------------------------
  // The Library is already dense, so the notes UI here is intentionally
  // minimal: a "Notes" toggle reveals an inline textarea, autosaves on
  // blur via PATCH /api/sessions/{id}. We keep open state and draft
  // values keyed by session id so flipping between sessions works.
  let notesOpenId = $state<number | null>(null);
  let notesDraftById = $state<Map<number, string>>(new Map());
  let notesSavingId = $state<number | null>(null);

  function toggleNotes(s: SessionSummary) {
    if (notesOpenId === s.id) {
      notesOpenId = null;
      return;
    }
    // Initialize the draft from the server snapshot on first open so
    // late-arriving target detail edits don't surprise the user.
    if (!notesDraftById.has(s.id)) {
      const next = new Map(notesDraftById);
      next.set(s.id, s.description ?? '');
      notesDraftById = next;
    }
    notesOpenId = s.id;
  }

  function setNotesDraft(sessionId: number, value: string) {
    const next = new Map(notesDraftById);
    next.set(sessionId, value);
    notesDraftById = next;
  }

  async function saveNotesOnBlur(s: SessionSummary) {
    const draft = notesDraftById.get(s.id) ?? '';
    const server = s.description ?? '';
    if (draft === server) return;
    notesSavingId = s.id;
    try {
      const resp = await api.patchSession(s.id, { description: draft });
      const updated = resp.session;
      // Re-thread the server's normalized value into the in-memory
      // target detail map so subsequent reads see the saved state.
      const detail = [...targetDetails.values()].find((d) => d.sessions.some((x) => x.id === s.id));
      if (detail) {
        const nextSessions = detail.sessions.map((existing) =>
          existing.id === s.id ? updated : existing
        );
        const cloned = new Map(targetDetails);
        cloned.set(detail.id, { ...detail, sessions: nextSessions });
        targetDetails = cloned;
      }
      const draftNext = new Map(notesDraftById);
      draftNext.set(s.id, updated.description ?? '');
      notesDraftById = draftNext;
    } catch (e) {
      toast.error(`Couldn't save notes: ${(e as Error).message}`);
    } finally {
      notesSavingId = null;
    }
  }
</script>

<svelte:window on:keydown={handleReassignKey} />

<div class="lib-header">
  <h1>Library</h1>
  <button
    type="button"
    class="refresh-btn"
    class:spinning={scanning}
    onclick={rescan}
    disabled={scanning}
    aria-label={scanning ? 'Scanning…' : 'Refresh library'}
    title={scanning ? 'Scanning…' : 'Refresh: re-scan the capture root'}
  >
    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M21 12a9 9 0 0 1-15.36 6.36L3 16" />
      <path d="M3 12a9 9 0 0 1 15.36-6.36L21 8" />
      <path d="M21 4v4h-4" />
      <path d="M3 20v-4h4" />
    </svg>
  </button>
  {#if lastScanLabel}
    <span class="muted small last-scan" title={lastScanAt ?? ''}>
      scanned {lastScanLabel}
    </span>
  {:else}
    <span class="muted small last-scan">never scanned</span>
  {/if}
  <div class="tabs" role="tablist" aria-label="Views of the library">
    <button type="button" role="tab" class="tab" class:active={view === 'library'} aria-selected={view === 'library'} onclick={() => setView('library')}>Targets</button>
    <button type="button" role="tab" class="tab" class:active={view === 'storage'} aria-selected={view === 'storage'} onclick={() => setView('storage')}>Storage</button>
  </div>
</div>

{#if view === 'storage'}
  <div class="storage-grid">
    <section class="storage-panel">
      <h2 class="storage-title">This server</h2>
      <LocalStorage />
    </section>
    <section class="storage-panel">
      <h2 class="storage-title">NAS</h2>
      <NasStorage />
    </section>
  </div>
{/if}

{#if scanning && scanStatus && view === 'library'}
  <div class="scan-banner" role="status" aria-live="polite">
    <span class="scan-spinner" aria-hidden="true"></span>
    <span class="scan-text">
      Scanning&hellip; {scanStatus.discovered.toLocaleString()} files
      {#if scanStatus.current_path}
        &middot; <span class="scan-path" title={scanStatus.current_path}>{shortPath(scanStatus.current_path)}</span>
      {/if}
    </span>
  </div>
{/if}

{#if view !== 'library'}
  <!-- Another tab is showing. -->
{:else if targets === null}
  <p class="muted">Loading targets…</p>
{:else if targets.length === 0}
  <p class="muted">
    No targets yet. Open <a href="/settings" class="link">Settings</a> to set
    a capture root, then come back and hit refresh.
  </p>
{:else}
  <div class="sort-row" role="radiogroup" aria-label="Sort targets">
    <span class="sort-label">Sort by</span>
    <div class="sort-chips">
      <button
        type="button"
        role="radio"
        aria-checked={sortMode === 'name'}
        class="sort-chip"
        class:active={sortMode === 'name'}
        onclick={() => setSort('name')}
      >Name</button>
      <button
        type="button"
        role="radio"
        aria-checked={sortMode === 'integration'}
        class="sort-chip"
        class:active={sortMode === 'integration'}
        onclick={() => setSort('integration')}
      >Integration</button>
      <button
        type="button"
        role="radio"
        aria-checked={sortMode === 'recency'}
        class="sort-chip"
        class:active={sortMode === 'recency'}
        onclick={() => setSort('recency')}
      >Recency</button>
    </div>
  </div>
  <ul class="grid">
    {#each sortedTargets ?? [] as t, i (t.id)}
      {@const kept = keptPct(t)}
      {@const nProj = entryProjects(t).length}
      <li
        class:cascade={cascadeOnLoad}
        style={cascadeOnLoad ? `--stagger: ${i}` : ''}
        animate:flip={{ duration: 350, easing: cubicOut }}
      >
        <button type="button" class="tile" class:on={openTargetId === t.id} onclick={() => openTarget_(t.id)}>
          <span class="tname">{t.common_name ?? t.name}</span>
          {#if t.common_name}<span class="tcat">{t.name}</span>{/if}
          {#if t.ids.length > 1 || t.panels.length}<span class="tcat">{panelList(t)}</span>{/if}
          <span class="tint num">{t.integration_seconds && t.integration_seconds > 0 ? formatIntegrationTime(t.integration_seconds) : 'No usable time'}</span>
          <span class="tmeta">
            {t.session_count} session{t.session_count === 1 ? '' : 's'}{#if t.last_session_at}&nbsp;· last {shortDay(t.last_session_at)}{/if}
          </span>
          {#if kept !== null}
            <span class="tmeta num" title="The scope registered {(t.frame_count - t.failed_count).toLocaleString()} of {t.frame_count.toLocaleString()} frames; the rest were saved as failed">{kept}% of {t.frame_count.toLocaleString()} frames kept</span>
          {/if}
          {#if nProj}<span class="tproj">{nProj} project{nProj === 1 ? '' : 's'}</span>{/if}
        </button>
      </li>
    {/each}
  </ul>
{/if}

{#if openTarget && view === 'library'}
  {@const t = openTarget}
  {@const tProjects = entryProjects(t)}
  {@const detail = entryDetail(t)}
  <button type="button" class="scrim" aria-label="Close" onclick={() => openTarget_(t.id)} transition:fade={{ duration: 150 }}></button>
  <div class="drawer" role="dialog" aria-modal="true" aria-label={t.common_name ?? t.name} transition:fly={{ x: 40, duration: 220, easing: cubicOut }}>
    <header class="drawer-head">
      <div class="drawer-title">
        <h2>{t.common_name ?? t.name}</h2>
        {#if t.common_name}<span class="cat muted">{t.name}</span>{/if}
        {#if t.panels.length}<span class="cat muted">{panelList(t)}</span>{/if}
      </div>
      <button type="button" class="close" aria-label="Close" onclick={() => openTarget_(t.id)}>&times;</button>
    </header>
    <p class="drawer-facts muted">
      {#if t.integration_seconds && t.integration_seconds > 0}<b>{formatIntegrationTime(t.integration_seconds)}</b> ·{/if}
      {t.session_count} session{t.session_count === 1 ? '' : 's'} · {t.frame_count.toLocaleString()} frames
      {#if keptPct(t) !== null}({keptPct(t)}% kept){/if} · {formatBytes(t.bytes_on_disk)}
    </p>
    {#if tProjects.length}
      <div class="drawer-projects">
        {#each tProjects as pr (pr.id)}
          <a class="proj" href="/projects/{pr.id}">
            {#if pr.preview_hash && pr.preview_port}<img src={api.previewThumbUrl(pr.preview_hash, pr.preview_port)} alt="" loading="lazy" />{/if}
            <span><b>{projectTitle(pr)}</b><span class="muted small">{templateShortName(pr.template_id)} · {pr.source_session_ids.length} session{pr.source_session_ids.length === 1 ? '' : 's'}</span></span>
          </a>
        {/each}
      </div>
    {/if}
    <p class="drawer-hint muted small">Tick sessions to start a project from them, or use Run on one.</p>
    {#if detail === undefined}
      <p class="muted">Loading…</p>
    {:else if detail.sessions.length === 0}
      <p class="muted">No sessions yet for this target.</p>
    {:else}
      {@const anchor = getAnchor(detail)}
      {@const multiMode = selectedSessionIds.size > 0}
      {#if multiMode}
        <div class="multi-bar" role="region" aria-label="Selected sessions">
          <div class="multi-bar-head">
            <span class="multi-count">
              {selectedSessionIds.size} session{selectedSessionIds.size === 1 ? '' : 's'} selected
            </span>
            <button
              type="button"
              class="multi-clear"
              onclick={() => (selectedSessionIds = new Set())}
            >
              clear
            </button>
          </div>
          <div class="multi-bar-controls">
            <label class="run-row run-row--inline">
              <span>Template</span>
              <select bind:value={runTemplateId}>
                {#if templates === null}
                  <option>loading…</option>
                {:else}
                  {#each templates as t (t.id)}
                    <option value={t.id}>{templateShortName(t.id)}</option>
                  {/each}
                {/if}
              </select>
            </label>
            <label class="run-row run-row--inline">
              <span>Calibration</span>
              <select bind:value={runCalibrationMode}>
                <option value="auto">auto (use catalog match)</option>
                <option value="none">none (skip masters)</option>
              </select>
            </label>
            <button
              type="button"
              class="run-go"
              onclick={submitMultiRun}
              disabled={runningMulti}
            >
              {runningMulti
                ? 'Submitting…'
                : selectedSessionIds.size === 1
                  ? 'Run pipeline'
                  : `Run pipeline (${selectedSessionIds.size} sessions)`}
            </button>
          </div>
        </div>
      {/if}
      <ul class="session-list">
        {#each detail.sessions as s (s.id)}
          {@const checked = selectedSessionIds.has(s.id)}
          {@const reason = incompatibleReason(s, anchor)}
          {@const blocked = !!reason && !checked}
          <SessionRow
            session={s}
            tag={t.panels.length ? panelTag(s) : undefined}
            shortDate={shortDate(s.started_at)}
            notesOpen={notesOpenId === s.id}
            notesDraft={notesDraftById.get(s.id) ?? ''}
            notesSaving={notesSavingId === s.id}
            onToggleNotes={() => toggleNotes(s)}
            onNotesInput={(v) => setNotesDraft(s.id, v)}
            onNotesBlur={() => saveNotesOnBlur(s)}
            selectable={{
              checked,
              disabled: blocked,
              reason,
              onToggle: () => toggleSelected(s),
            }}
            runAffordance={{
              open: runOpenSessionId === s.id,
              onToggle: () => toggleRun(s.id),
              hidden: multiMode,
            }}
            reassign={{
              open: reassignSessionId === s.id,
              onClick: (e) => {
                e.stopPropagation();
                openReassign(s);
              },
            }}
            notesHidden={multiMode}
            {calLabel}
            {calTitle}
          >
            {#snippet extrasAfterBody()}
              {#if reassignSessionId === s.id}
                <div
                  class="reassign-popup"
                  transition:slide={{ duration: 160, easing: cubicOut }}
                >
                  {#if reassignLoading && !reassignCandidates}
                    <p class="muted">Loading suggestions…</p>
                  {:else}
                    {@const cands = reassignCandidates}
                    {#if cands && cands.targets.length > 0}
                      <div class="reassign-section">
                        <div class="reassign-section-label">Move to existing target</div>
                        <ul class="reassign-list">
                          {#each cands.targets as cand (cand.id)}
                            <li>
                              <button
                                type="button"
                                class="reassign-option"
                                disabled={reassignSaving}
                                onclick={() => applyReassign({ target_id: cand.id })}
                              >
                                <span class="reassign-option-main">
                                  {cand.name}{cand.common_name ? ` - ${cand.common_name}` : ''}
                                </span>
                                <span class="reassign-option-sep num">
                                  {cand.separation_arcmin.toFixed(1)}'
                                </span>
                              </button>
                            </li>
                          {/each}
                        </ul>
                      </div>
                    {/if}
                    {#if cands && cands.catalog.length > 0}
                      <div class="reassign-section">
                        <div class="reassign-section-label">Create new target from catalog</div>
                        <ul class="reassign-list">
                          {#each cands.catalog as cand (cand.canonical)}
                            <li>
                              <button
                                type="button"
                                class="reassign-option"
                                disabled={reassignSaving}
                                onclick={() => applyReassign({ new_target_name: cand.canonical })}
                              >
                                <span class="reassign-option-main">
                                  {cand.canonical}{cand.common_name ? ` - ${cand.common_name}` : ''}
                                </span>
                                <span class="reassign-option-sep num">
                                  {cand.separation_arcmin.toFixed(1)}'
                                </span>
                              </button>
                            </li>
                          {/each}
                        </ul>
                      </div>
                    {/if}
                    <div class="reassign-section">
                      <div class="reassign-section-label">Or type a custom name</div>
                      <form
                        class="reassign-custom"
                        onsubmit={(e) => {
                          e.preventDefault();
                          const name = reassignNewNameDraft.trim();
                          if (!name) {
                            toast.error('Type a target name or pick a suggestion.');
                            return;
                          }
                          applyReassign({ new_target_name: name });
                        }}
                      >
                        <input
                          type="text"
                          class="reassign-input"
                          placeholder="M 31, NGC 7000, My target…"
                          bind:value={reassignNewNameDraft}
                        />
                        <button
                          type="submit"
                          class="reassign-save"
                          disabled={reassignSaving}
                        >
                          {reassignSaving ? 'Saving…' : 'Move'}
                        </button>
                        <button
                          type="button"
                          class="reassign-cancel"
                          onclick={closeReassign}
                        >
                          Cancel
                        </button>
                      </form>
                    </div>
                  {/if}
                </div>
              {/if}
            {/snippet}
            {#snippet extrasAfterNotes()}
              {#if !multiMode && runOpenSessionId === s.id}
                <div class="run-panel">
                  <label class="run-row">
                    <span>Template</span>
                    <select bind:value={runTemplateId}>
                      {#if templates === null}
                        <option>loading…</option>
                      {:else}
                        {#each templates as t (t.id)}
                          <option value={t.id}>{templateShortName(t.id)}</option>
                        {/each}
                      {/if}
                    </select>
                  </label>
                  <label class="run-row">
                    <span>Calibration</span>
                    <select bind:value={runCalibrationMode}>
                      <option value="auto">auto (use catalog match)</option>
                      <option value="none">none (skip masters)</option>
                    </select>
                  </label>
                  <div class="run-actions">
                    <button
                      type="button"
                      class="run-go"
                      onclick={() => submitRun(s.id)}
                      disabled={running}
                    >
                      {running ? 'Submitting…' : 'Run pipeline'}
                    </button>
                  </div>
                </div>
              {/if}
            {/snippet}
          </SessionRow>
        {/each}
      </ul>
    {/if}

    <details class="legend">
      <summary>
        <span class="legend-cluster" aria-hidden="true">
          <span class="cal cal-exact legend-swatch">D</span>
          <span class="cal cal-approx legend-swatch">F</span>
          <span class="cal cal-none legend-swatch">B</span>
        </span>
        <span class="legend-summary-text">Calibration legend</span>
      </summary>
      <div class="legend-body">
        <div class="legend-row">
          <span class="cal cal-exact legend-swatch">D</span>
          <span><strong>D</strong> dark, <strong>F</strong> flat, <strong>B</strong> bias</span>
        </div>
        <div class="legend-row">
          <span class="cal cal-exact legend-swatch">·</span>
          <span><strong>green</strong> exact match</span>
        </div>
        <div class="legend-row">
          <span class="cal cal-approx legend-swatch">·</span>
          <span><strong>amber</strong> approximate (within tolerance, e.g. &plusmn;3&deg;C for darks)</span>
        </div>
        <div class="legend-row">
          <span class="cal cal-none legend-swatch">·</span>
          <span><strong>red</strong> no match found</span>
        </div>
      </div>
    </details>
  </div>
{/if}

<style>
  .lib-header {
    display: flex;
    align-items: center;
    gap: 0.7rem;
    margin: 0.5rem 0 1.25rem;
  }
  .tabs {
    display: flex;
    gap: 0.25rem;
    margin-left: auto;
    padding: 0.15rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
  }
  .tab {
    appearance: none;
    border: 0;
    border-radius: 999px;
    background: none;
    padding: 0.3rem 0.85rem;
    min-height: 0;
    font: inherit;
    font-size: 0.85rem;
    color: var(--fg-mute);
    cursor: pointer;
    white-space: nowrap;
  }
  .tab.active {
    color: var(--accent);
    background: var(--accent-soft);
    font-weight: 600;
  }
  @media (max-width: 560px) {
    .lib-header {
      flex-wrap: wrap;
    }
    .tabs {
      margin-left: 0;
      order: 10;
      flex-basis: 100%;
      justify-content: space-between;
    }
    .tab {
      flex: 1;
    }
  }
  .lib-header h1 {
    margin: 0;
    font-size: 1.5rem;
    flex: 0 0 auto;
  }
  .refresh-btn {
    appearance: none;
    background: transparent;
    border: 1px solid var(--border);
    color: var(--fg-mute);
    width: 30px;
    height: 30px;
    padding: 0;
    border-radius: 999px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    transition: color 160ms ease, border-color 160ms ease;
  }
  .refresh-btn:hover:not(:disabled) {
    color: var(--accent);
    border-color: var(--accent);
  }
  .refresh-btn:disabled { opacity: 0.6; cursor: progress; }
  .refresh-btn svg { transition: transform 220ms cubic-bezier(0.2, 0.8, 0.2, 1); }
  @keyframes refresh-spin {
    to { transform: rotate(360deg); }
  }
  .refresh-btn.spinning svg { animation: refresh-spin 900ms linear infinite; }
  .last-scan { font-variant-numeric: tabular-nums; }

  .scan-banner {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    padding: 0.45rem 0.8rem;
    margin: 0 0 0.85rem;
    background: color-mix(in oklab, var(--accent) 8%, var(--bg-elev));
    border: 1px solid color-mix(in oklab, var(--accent) 30%, var(--border));
    border-radius: var(--radius);
    font-size: 0.85rem;
    color: var(--fg);
  }
  .scan-spinner {
    display: inline-block;
    width: 0.75rem;
    height: 0.75rem;
    border: 2px solid color-mix(in oklab, var(--accent) 30%, transparent);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: refresh-spin 700ms linear infinite;
    flex-shrink: 0;
  }
  .scan-text {
    font-variant-numeric: tabular-nums;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .scan-path {
    color: var(--fg-mute);
    font-family: var(--font-mono);
    font-size: 0.78rem;
  }

  .sort-row {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    margin: 0 0 0.85rem;
    flex-wrap: wrap;
  }
  .sort-label {
    color: var(--fg-mute);
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 0.06em;
  }
  .sort-chips {
    display: flex;
    gap: 0.4rem;
  }
  .sort-chip {
    appearance: none;
    background: transparent;
    border: 1px solid var(--border);
    color: var(--fg-mute);
    padding: 0.25rem 0.75rem;
    border-radius: 999px;
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
    transition: color 160ms ease, border-color 160ms ease, background 160ms ease;
  }
  .sort-chip:hover {
    color: var(--fg);
    border-color: var(--fg-mute);
  }
  .sort-chip.active {
    color: var(--accent-ink);
    background: var(--accent);
    border-color: transparent;
  }

  /* Target tiles: text only, so the Library reads as data, not pictures. */
  .grid {
    list-style: none;
    padding: 0;
    margin: 0;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(min(100%, 210px), 1fr));
    gap: 0.6rem;
  }
  .grid > li.cascade {
    animation: rise-in 360ms cubic-bezier(0.2, 0.8, 0.2, 1) both;
    animation-delay: calc(var(--stagger, 0) * 30ms + 60ms);
  }
  .tile {
    appearance: none;
    width: 100%;
    height: 100%;
    min-height: 0;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.1rem;
    padding: 0.8rem 0.95rem 0.85rem;
    text-align: left;
    font: inherit;
    color: inherit;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: 12px;
    cursor: pointer;
    transition: border-color 160ms ease, background 160ms ease;
  }
  .tile:hover {
    background: var(--bg-elev-2);
  }
  .tile.on {
    border-color: var(--accent);
  }
  .tile:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  .tname {
    font-weight: 600;
    font-size: 0.98rem;
    line-height: 1.25;
  }
  .tcat {
    font-family: var(--font-mono);
    font-size: 0.72rem;
    color: var(--fg-mute);
  }
  .tint {
    margin-top: 0.5rem;
    font-family: var(--font-mono);
    font-size: 1.15rem;
    font-weight: 600;
  }
  .tmeta {
    font-size: 0.78rem;
    color: var(--fg-mute);
  }
  .tproj {
    margin-top: 0.45rem;
    font-size: 0.72rem;
    color: var(--accent);
  }

  /* The open target: sessions in a sheet from the right (from below on phones). */
  .scrim {
    appearance: none;
    position: fixed;
    inset: 0;
    z-index: 40;
    border: 0;
    border-radius: 0;
    padding: 0;
    min-height: 0;
    background: rgba(2, 3, 10, 0.55);
    backdrop-filter: blur(2px);
    -webkit-backdrop-filter: blur(2px);
    cursor: default;
  }
  .scrim:hover {
    background: rgba(2, 3, 10, 0.55);
  }
  .drawer {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    z-index: 41;
    width: min(720px, 100vw);
    overflow-y: auto;
    overscroll-behavior: contain;
    padding: 1.1rem 1.25rem 2rem;
    padding-top: max(1.1rem, env(safe-area-inset-top));
    background: var(--bg);
    border-left: 1px solid var(--border);
    box-shadow: -20px 0 60px rgba(0, 0, 0, 0.5);
  }
  .drawer-head {
    display: flex;
    align-items: flex-start;
    gap: 0.75rem;
  }
  .drawer-title {
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0.2rem 0.6rem;
  }
  .drawer-title h2 {
    margin: 0;
    font-family: var(--font-display);
    font-weight: 500;
    font-size: 1.6rem;
    letter-spacing: -0.01em;
  }
  .drawer-title .cat {
    font-family: var(--font-mono);
    font-size: 0.8rem;
    color: var(--fg-mute);
  }
  .close {
    appearance: none;
    width: 36px;
    height: 36px;
    min-height: 0;
    padding: 0;
    border-radius: 999px;
    font-size: 1.3rem;
    line-height: 1;
    flex: none;
  }
  .drawer-facts {
    margin: 0.35rem 0 0.9rem;
    font-size: 0.88rem;
  }
  .drawer-facts b {
    color: var(--fg);
    font-weight: 600;
  }
  .drawer-projects {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
    gap: 0.5rem;
    margin: 0 0 1rem;
  }
  .proj {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    padding: 0.4rem;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--bg-elev);
    color: inherit;
    text-decoration: none;
    transition: border-color 160ms ease;
  }
  .proj:hover {
    border-color: var(--border-strong);
  }
  .proj img {
    width: 52px;
    height: 40px;
    object-fit: cover;
    border-radius: 8px;
    flex: none;
  }
  .proj > span {
    display: flex;
    flex-direction: column;
    min-width: 0;
    font-size: 0.88rem;
  }
  .proj b {
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .drawer-hint {
    margin: 0 0 0.6rem;
  }
  @media (max-width: 520px) {
    .grid {
      grid-template-columns: 1fr 1fr;
    }
    .tile { padding: 0.65rem 0.7rem 0.7rem; }
    .tint { font-size: 1rem; }
  }
  @media (max-width: 600px) {
    .drawer {
      top: 6dvh;
      width: 100vw;
      border-left: 0;
      border-top: 1px solid var(--border);
      border-radius: 18px 18px 0 0;
      padding-left: 0.9rem;
      padding-right: 0.9rem;
    }
  }

  .session-list {
    list-style: none;
    padding: 0;
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
  }

  /* .session, .session-pick, .session-content, .incompat-chip and the
     reassign pencil moved into SessionRow.svelte. The reassign-popup
     below still lives in the parent (rendered via the extrasAfterBody
     snippet) so its styles stay here. */

  /* Reassign popup: slides down under the session head, lives inside the
     session card so it inherits the card chrome. Two sections (existing
     targets, catalog candidates) plus a free-text fallback. */
  .reassign-popup {
    margin-top: 0.45rem;
    padding: 0.55rem 0.7rem;
    background: var(--bg-elev);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
    font-size: 0.85rem;
  }
  .reassign-section {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
  }
  .reassign-section-label {
    color: var(--fg-mute);
    text-transform: uppercase;
    letter-spacing: 0.04em;
    font-size: 0.7rem;
  }
  .reassign-list {
    list-style: none;
    padding: 0;
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    max-height: 12rem;
    overflow-y: auto;
  }
  .reassign-option {
    width: 100%;
    appearance: none;
    background: transparent;
    border: 1px solid transparent;
    color: var(--fg);
    text-align: left;
    padding: 0.3rem 0.55rem;
    border-radius: 6px;
    font: inherit;
    font-size: 0.85rem;
    display: flex;
    align-items: baseline;
    gap: 0.5rem;
    cursor: pointer;
    transition: background-color 140ms ease, border-color 140ms ease;
  }
  .reassign-option:hover:not(:disabled),
  .reassign-option:focus-visible {
    background: rgba(94, 234, 212, 0.06);
    border-color: var(--border);
    outline: none;
  }
  .reassign-option:disabled {
    opacity: 0.5;
    cursor: progress;
  }
  .reassign-option-main {
    flex: 1;
    min-width: 0;
  }
  .reassign-option-sep {
    color: var(--fg-mute);
    font-variant-numeric: tabular-nums;
    font-size: 0.78rem;
  }
  .reassign-custom {
    display: flex;
    gap: 0.4rem;
    align-items: center;
    flex-wrap: wrap;
  }
  .reassign-input {
    flex: 1 1 12rem;
    min-width: 0;
    padding: 0.3rem 0.55rem;
    background: var(--bg);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 6px;
    font: inherit;
    font-family: var(--font-mono);
  }
  .reassign-save {
    appearance: none;
    background: transparent;
    border: 1px solid var(--accent);
    color: var(--accent);
    padding: 0.25rem 0.85rem;
    border-radius: 999px;
    font-size: 0.8rem;
    cursor: pointer;
  }
  .reassign-save:hover:not(:disabled) {
    background: var(--accent-soft);
  }
  .reassign-save:disabled {
    opacity: 0.6;
    cursor: progress;
  }
  .reassign-cancel {
    appearance: none;
    background: transparent;
    border: 1px solid var(--border);
    color: var(--fg-mute);
    padding: 0.25rem 0.85rem;
    border-radius: 999px;
    font-size: 0.8rem;
    cursor: pointer;
  }
  .reassign-cancel:hover {
    color: var(--fg);
    border-color: var(--border-strong);
  }

  /* ---------- Multi-select action bar ---------- */
  .multi-bar {
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
    padding: 0.7rem 0.85rem;
    margin-bottom: 0.65rem;
    border-radius: var(--radius);
    background:
      linear-gradient(135deg, rgba(94, 234, 212, 0.06), rgba(122, 162, 255, 0.06)),
      var(--bg-elev);
    border: 1px solid var(--accent);
    box-shadow: 0 0 0 1px rgba(94, 234, 212, 0.15) inset, 0 0 24px -6px var(--accent-soft);
  }
  .multi-bar-head {
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }
  .multi-bar-controls {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    flex-wrap: wrap;
  }
  .multi-count {
    font-weight: 600;
    color: var(--accent);
    font-variant-numeric: tabular-nums;
    font-size: 0.95rem;
  }
  .multi-clear {
    appearance: none;
    background: transparent;
    border: none;
    color: var(--fg-mute);
    font: inherit;
    font-size: 0.78rem;
    cursor: pointer;
    padding: 0.1rem 0.5rem;
    border-radius: 999px;
    transition: background-color 140ms ease, color 140ms ease;
  }
  .multi-clear:hover {
    color: var(--fg);
    background: rgba(255, 255, 255, 0.05);
  }
  /* Inline row inside the bar: label (de-emphasized) + styled select. */
  .run-row--inline {
    font-size: 0.82rem;
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    margin: 0;
  }
  .run-row--inline > span {
    min-width: 0;
    color: var(--fg-mute);
    text-transform: uppercase;
    letter-spacing: 0.04em;
    font-size: 0.7rem;
  }
  .multi-bar select {
    appearance: none;
    -webkit-appearance: none;
    background-color: var(--bg);
    background-image: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'><path d='M2 4l4 4 4-4' stroke='%239ca3af' stroke-width='1.5' fill='none' stroke-linecap='round' stroke-linejoin='round'/></svg>");
    background-repeat: no-repeat;
    background-position: right 0.5rem center;
    background-size: 0.7rem;
    color: var(--fg);
    font: inherit;
    font-size: 0.85rem;
    border: 1px solid var(--hairline);
    border-radius: 6px;
    padding: 0.32rem 1.6rem 0.32rem 0.6rem;
    cursor: pointer;
    transition: border-color 140ms ease, background-color 140ms ease;
  }
  .multi-bar select:hover {
    border-color: var(--border-strong);
  }
  .multi-bar select:focus-visible {
    outline: none;
    border-color: var(--accent);
    box-shadow: 0 0 0 2px var(--accent-soft);
  }
  .multi-bar .run-go {
    margin-left: auto;
  }

  /* .session-head, .session-when, .session-tags, .session-body, .cal-row,
     and the .cal* family moved into SessionRow.svelte along with the rest
     of the per-row visuals. The legend below still renders its own swatches
     in the parent markup, so it keeps a local copy of the .cal styles
     (scoped here so the swatches inherit them). */
  .cal {
    appearance: none;
    -webkit-appearance: none;
    background: transparent;
    padding: 0;
    margin: 0;
    font: inherit;
    line-height: 1;
    position: relative;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1.6rem;
    height: 1.6rem;
    border-radius: 50%;
    font-size: 0.75rem;
    font-weight: 600;
    border: 1px solid var(--border);
    cursor: help;
  }
  .cal-exact {
    background: color-mix(in oklab, var(--good) 14%, transparent);
    border-color: var(--good);
    color: var(--good);
  }
  .cal-approx {
    background: color-mix(in oklab, var(--warn) 14%, transparent);
    border-color: var(--warn);
    color: var(--warn);
  }
  .cal-none {
    background: color-mix(in oklab, var(--bad) 12%, transparent);
    border-color: var(--bad);
    color: var(--bad);
  }

  .legend {
    margin: 1rem 0 0;
    padding: 0;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg-elev);
    overflow: hidden;
  }

  .legend > summary {
    list-style: none;
    cursor: pointer;
    padding: 0.55rem 0.8rem;
    display: flex;
    align-items: center;
    gap: 0.6rem;
    user-select: none;
  }

  .legend > summary::-webkit-details-marker {
    display: none;
  }

  .legend-cluster {
    display: inline-flex;
    gap: 0.25rem;
  }

  .legend-summary-text {
    font-size: 0.85rem;
    color: var(--fg-mute);
  }

  .legend[open] > summary {
    border-bottom: 1px solid var(--border);
  }

  .legend-body {
    padding: 0.6rem 0.8rem 0.8rem;
    font-size: 0.85rem;
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
  }

  .legend-row {
    display: flex;
    align-items: center;
    gap: 0.6rem;
  }

  .legend-swatch {
    /* Inline swatches inherit cal sizing; just disable cursor/tooltip. */
    cursor: default;
    width: 1.4rem;
    height: 1.4rem;
    font-size: 0.7rem;
  }

  .legend-swatch::after {
    display: none !important;
  }

  /* .run-btn, .notes-btn, .session-note, .notes-panel, .notes-label
     and .session-notes-area moved into SessionRow.svelte. The run
     panel below is still rendered here (via extrasAfterNotes), so its
     styles stay. */
  .run-panel {
    margin-top: 0.4rem;
    padding: 0.5rem 0.6rem;
    background: rgba(122, 162, 255, 0.06);
    border: 1px solid var(--border);
    border-radius: 8px;
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    font-size: 0.85rem;
  }
  .run-row {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }
  .run-row > span {
    min-width: 5.5rem;
    color: var(--fg-mute);
  }
  .run-row select {
    flex: 1;
    padding: 0.25rem 0.4rem;
    background: var(--bg);
    color: var(--fg);
    border: 1px solid var(--border);
    border-radius: 4px;
    font: inherit;
  }
  .run-actions {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }
  .run-go {
    background: linear-gradient(135deg, var(--accent), var(--good));
    color: var(--accent-ink);
    border: 1px solid transparent;
    padding: 0.32rem 0.95rem;
    border-radius: 999px;
    font-weight: 600;
    cursor: pointer;
    font-size: 0.85rem;
    box-shadow: 0 0 0 1px rgba(94, 234, 212, 0.3), 0 0 18px var(--accent-soft);
    transition: filter 160ms ease, transform 160ms ease;
  }
  .run-go:hover:not(:disabled) {
    filter: brightness(1.08);
    transform: translateY(-1px);
  }
  .run-go:disabled {
    opacity: 0.6;
    cursor: progress;
  }

  .link {
    color: var(--accent);
    text-decoration: underline;
    text-decoration-color: var(--accent-soft);
    text-underline-offset: 2px;
  }
  .link:hover {
    text-decoration-color: var(--accent);
  }

  .storage-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 30rem), 1fr));
    gap: 1.5rem 2.5rem;
    margin-top: 0.5rem;
  }
  .storage-panel {
    min-width: 0;
  }
  .storage-title {
    font-size: 0.95rem;
    font-weight: 600;
    margin: 0 0 0.25rem;
  }
</style>
