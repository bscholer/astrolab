<!--
  The editor: one screen, no page scroll. The picture fills what the tools
  don't; one tool's few controls sit beside it (desktop, tablet landscape) or
  under it (phone, tablet portrait), with the tools in a tab bar.

  Edits happen on a local draft of the project's overrides. While a slider
  moves, the instant preview (server/quick_preview.py) re-renders a small
  copy of the picture; a second and a half after the last change the draft
  is committed to the pipeline as this editing session's version (one
  version per session, server/projects.py), and the full-size render
  follows in the background. Undo and redo walk the draft.
-->
<script lang="ts">
  import { onDestroy, onMount, untrack, type Snippet } from 'svelte';
  import { api, ApiError, FRAMING_KEYS, type Project } from '$lib/api';
  import { toast } from '$lib/toast.svelte';
  import CropEditor from '$lib/CropEditor.svelte';
  import Icon from './Icon.svelte';
  import Control from './Control.svelte';
  import {
    CONTROLS, defaultOf, has, needsRender, templateParams,
    type ControlDef, type Ctx, type Draft, type Tab,
  } from './controls';
  import { PALETTES, STYLES, type Look } from './looks';
  import {
    FIT, MAX_ZOOM, actualSize, clampView, fitSize, viewStyle, zoomAt, type Size, type ZoomView,
  } from './zoom';

  type View = 'edit' | 'pipeline' | 'details';
  type Props = {
    project: Project;
    title: string;
    subtitle?: string;
    /** The current version's full-size render, when there is one. */
    resultSrc: string | null;
    /** A pipeline job for this project is running. */
    rendering: boolean;
    /** Per-step state of the current job, from the page's pipeline view. */
    nodeStatus?: Record<string, string>;
    /** Share of the whole job done, 0 to 1. */
    jobProgress?: number;
    cropNode: string;
    cropInput: { hash?: string; port?: string };
    cropPreviewUrl: string | null;
    onProjectUpdated: (p: Project) => void;
    onView: (v: View) => void;
    onReprocess?: () => void;
    upgradeLabel?: string | null;
    onUpgrade?: () => void;
    /** The Versions tab. Compare puts a version on the picture's Before side. */
    versions: Snippet<[{ comparing: number | null; onCompare: (seq: number) => void }]>;
  };
  let {
    project, title, subtitle = '', resultSrc, rendering, nodeStatus = {}, jobProgress = 0,
    cropNode, cropInput, cropPreviewUrl,
    onProjectUpdated, onView, onReprocess, upgradeLabel = null, onUpgrade, versions,
  }: Props = $props();

  const TABS: { id: Tab; label: string; icon: string }[] = [
    { id: 'looks', label: 'Looks', icon: 'looks' },
    { id: 'crop', label: 'Crop', icon: 'crop' },
    { id: 'light', label: 'Light', icon: 'light' },
    { id: 'color', label: 'Color', icon: 'color' },
    { id: 'detail', label: 'Detail', icon: 'detail' },
    { id: 'versions', label: 'Versions', icon: 'versions' },
  ];
  let tab = $state<Tab>('looks');

  // ---- draft, undo, commit ---------------------------------------------------
  const clone = (d: Draft): Draft => JSON.parse(JSON.stringify(d ?? {}));
  const norm = (d: Draft) => JSON.stringify(
    Object.fromEntries(Object.entries(d).sort(([a], [b]) => a.localeCompare(b))
      .map(([k, v]) => [k, Object.fromEntries(Object.entries(v).sort(([a], [b]) => a.localeCompare(b)))]))
  );

  let session = newSession();
  // svelte-ignore state_referenced_locally
  let draft = $state<Draft>(clone(project.current_overrides as Draft));
  // svelte-ignore state_referenced_locally
  let startDraft = $state<Draft>(clone(project.current_overrides as Draft));
  let undoStack = $state<Draft[]>([]);
  let redoStack = $state<Draft[]>([]);
  let committing = $state(false);
  let commitTimer: ReturnType<typeof setTimeout> | null = null;
  // What the server had last time we looked, to tell our own commits from
  // changes made elsewhere (a revert, an upgrade, a new night).
  // svelte-ignore state_referenced_locally
  let serverSeen = norm(project.current_overrides as Draft);

  const ctx = $derived<Ctx>({ project, draft });
  const serverDraft = $derived(project.current_overrides as Draft);
  const dirty = $derived(norm(draft) !== norm(serverDraft));

  function newSession(): string {
    return typeof crypto !== 'undefined' && 'randomUUID' in crypto
      ? crypto.randomUUID()
      : `s${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
  }

  $effect(() => {
    const now = norm(serverDraft);
    if (now === serverSeen) return;
    serverSeen = now;
    // Changed elsewhere: adopt it unless the user is mid-edit.
    if (!dirty || committing) return;
    draft = clone(serverDraft);
  });

  // The preview is made from the output of the step before the finishing
  // chain. An edit to a step at or before that one makes the preview stale
  // until the step is re-made; an edit to the finishing chain (color, light,
  // stretch, stars) does not, since the preview runs those itself. Only the
  // first kind should ever show the "rendering" state on the picture. Starts
  // true: a render already running when the editor opens is of unknown kind.
  let baseDirty = $state(true);
  $effect(() => {
    if (!rendering) baseDirty = false;
  });
  const markBase = (a: Draft, b: Draft) => {
    if (needsRender(a, b)) baseDirty = true;
  };

  /** Live change while a control moves: preview only. */
  function live(next: Draft) {
    draft = next;
    if (commitTimer) clearTimeout(commitTimer);
  }

  /** A finished change: one undo step, commit after a pause. */
  let preEdit: Draft | null = null;
  function begin() {
    if (preEdit === null) preEdit = clone(draft);
  }
  function settle(next: Draft) {
    const before = preEdit ?? clone(draft);
    preEdit = null;
    draft = next;
    if (norm(before) !== norm(next)) {
      undoStack = [...undoStack.slice(-79), before];
      redoStack = [];
    }
    markBase(before, next);
    scheduleCommit(needsRender(before, next) ? 300 : 1500);
  }

  function scheduleCommit(ms: number) {
    if (commitTimer) clearTimeout(commitTimer);
    commitTimer = setTimeout(commit, ms);
  }

  async function commit(): Promise<void> {
    commitTimer = null;
    if (!dirty || committing) return;
    const server = serverDraft;
    const overrides: Record<string, Record<string, unknown> | null> = {};
    for (const node of new Set([...Object.keys(server), ...Object.keys(draft)])) {
      const prev = server[node] ?? {};
      const next = draft[node] ?? {};
      const diff: Record<string, unknown> = {};
      for (const k of Object.keys(prev)) if (!(k in next)) diff[k] = null;
      for (const [k, v] of Object.entries(next)) if (JSON.stringify(prev[k]) !== JSON.stringify(v)) diff[k] = v;
      if (Object.keys(diff).length) overrides[node] = diff;
    }
    if (!Object.keys(overrides).length) return;
    committing = true;
    const sent = norm(draft);
    try {
      const updated = await api.patchProject(project.id, { overrides, session });
      serverSeen = norm(updated.current_overrides as Draft);
      onProjectUpdated(updated);
    } catch (e) {
      toast.error(`Couldn't save the edit: ${(e as Error).message}`);
    } finally {
      committing = false;
      if (norm(draft) !== sent) scheduleCommit(800);
    }
  }

  function undo() {
    const prev = undoStack.at(-1);
    if (!prev) return;
    undoStack = undoStack.slice(0, -1);
    redoStack = [...redoStack, clone(draft)];
    markBase(draft, prev);
    draft = prev;
    scheduleCommit(needsRender(prev, serverDraft) ? 300 : 1500);
  }
  function redo() {
    const next = redoStack.at(-1);
    if (!next) return;
    redoStack = redoStack.slice(0, -1);
    undoStack = [...undoStack, clone(draft)];
    markBase(draft, next);
    draft = next;
    scheduleCommit(needsRender(next, serverDraft) ? 300 : 1500);
  }

  /** Later edits go into a new version rather than amending this one. */
  async function saveVersion() {
    await commit();
    session = newSession();
    startDraft = clone(draft);
    toast.success('Saved. New edits start a new version.');
  }

  // ---- instant preview -------------------------------------------------------
  let previewUrl = $state<string | null>(null);
  let beforeUrl = $state<string | null>(null);
  let previewOk = $state(true);
  let previewBusy = $state(false);
  let queued = false;
  // Zoom and pan of the picture (see zoom.ts); `art` is the shown picture's own size.
  let view = $state<ZoomView>({ ...FIT });
  let art = $state<Size | null>(null);
  let baseEdge = 1280;
  // Zoomed in, the preview is rendered as large as the server allows, so
  // there is detail to look at.
  const previewEdge = $derived(view.s > 1.3 ? 2048 : baseEdge);
  // The pipeline output the preview starts from changes when a render
  // finishes; refetch then.
  // ---- render progress --------------------------------------------------------
  // The preview starts from the step before the finishing chain. While a
  // render is re-making that step (after a crop, gradient or noise change)
  // the preview still shows the old one: "cooking".
  const FINISH_KINDS = new Set([
    'channel_map', 'color_balance', 'auto_bp_shift', 'stretch',
    'starnet_extract', 'starnet_replace', 'starnet_recombine', 'save_image',
  ]);
  const DONE = new Set(['completed', 'cached', 'skipped']);
  const baseNode = $derived.by(() => {
    const nodes = project.template.nodes;
    let i = nodes.length;
    while (i > 0 && FINISH_KINDS.has(nodes[i - 1].kind)) i--;
    const src = (nodes[i]?.inputs as Record<string, string> | undefined)?.image;
    return src ? src.split('.')[0] : null;
  });
  const cooking = $derived(
    rendering && baseDirty && !!baseNode && !!nodeStatus[baseNode] && !DONE.has(nodeStatus[baseNode])
  );
  /** Share of the job done, from the page's pipeline view (same number the Projects card shows). */
  const jobPct = $derived(Math.round(100 * jobProgress));
  const STEP_LABEL: Record<string, string> = {
    convert: 'Reading frames', calibrate: 'Calibrating', register: 'Aligning', offset: 'Leveling frames',
    resample: 'Resampling', bg_extract: 'Flattening frames', extract: 'Splitting H-alpha and OIII',
    pack: 'Packing channels', narrowband_extract: 'Splitting channels', narrowband_compose: 'Composing channels',
    stack: 'Stacking', combine: 'Combining nights', blend: 'Blending broadband and duo-band', crop: 'Cropping', frame: 'Cropping',
    graxpert_bg: 'Removing gradient', graxpert_denoise: 'Reducing noise',
    channel_map: 'Coloring', color_balance: 'Balancing color', auto_bp_shift: 'Setting black point',
    stretch: 'Stretching', starnet_extract: 'Finding stars', starnet_replace: 'Rebuilding stars',
    starnet_recombine: 'Finishing', save: 'Saving',
    star_split: 'Taking out the stars', deconvolve: 'Sharpening', curves: 'Applying curves',
    selective_color: 'Adjusting colors', curves_finish: 'Applying curves', star_stretch: 'Stretching stars',
  };
  const runningLabel = $derived.by(() => {
    const id = Object.keys(nodeStatus).find((k) => nodeStatus[k] === 'running');
    // 'convert_bb@12' is the broadband night's 'convert', 'combine_nb' the duo-band 'combine'.
    return id ? (STEP_LABEL[id.split('@')[0].replace(/_(bb|nb)$/, '')] ?? 'Rendering') : 'Rendering';
  });

  const baseKey = $derived(`${project.current_job_id}:${cooking ? 'c' : 'b'}:${rendering ? 'r' : 'd'}`);

  async function fetchPreview() {
    if (previewBusy) {
      queued = true;
      return;
    }
    previewBusy = true;
    const want = norm(draft);
    try {
      const blob = await api.quickPreview(project.id, JSON.parse(want), previewEdge);
      const url = URL.createObjectURL(blob);
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = url;
      previewOk = true;
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) previewOk = false;
      else if (!(e instanceof DOMException)) console.warn('preview failed', e);
    } finally {
      previewBusy = false;
      if (queued || norm(draft) !== want) {
        queued = false;
        fetchPreview();
      }
    }
  }

  async function fetchBefore() {
    try {
      const blob = await api.quickPreview(project.id, JSON.parse(norm(startDraft)), previewEdge);
      if (beforeUrl) URL.revokeObjectURL(beforeUrl);
      beforeUrl = URL.createObjectURL(blob);
    } catch {
      beforeUrl = null;
    }
  }

  // untrack: the fetches read and replace the URLs they render, which must
  // not re-run the effect that started them.
  $effect(() => {
    void norm(draft);
    void baseKey;
    void previewEdge;
    untrack(fetchPreview);
  });
  $effect(() => {
    void norm(startDraft);
    void baseKey;
    void previewEdge;
    untrack(fetchBefore);
  });

  // ---- full-size tile ----------------------------------------------------------
  // The preview is a small copy of the picture. Zoomed in on an edit that is not
  // rendered yet, the part of the picture in view is also rendered at full size and
  // laid over it, so the detail is there while the real render catches up.
  type Tile = { url: string; x0: number; y0: number; x1: number; y1: number };
  let tile = $state<Tile | null>(null);
  let tileBusy = false;
  let tileQueued = false;
  let tileTimer: ReturnType<typeof setTimeout> | null = null;

  /** The part of the picture in view, padded, as fractions of it (y down). */
  function visibleRegion(): [number, number, number, number] | null {
    if (!art) return null;
    const st = stageSize();
    const fit = fitSize(st, art);
    const q = (n: number) => Math.round(n * 64) / 64;
    const x0 = (-st.w / 2 - view.x) / view.s, x1 = (st.w / 2 - view.x) / view.s;
    const y0 = (-st.h / 2 - view.y) / view.s, y1 = (st.h / 2 - view.y) / view.s;
    const px = (x1 - x0) * 0.2, py = (y1 - y0) * 0.2;
    const f = (v: number, size: number) => Math.min(1, Math.max(0, (v + size / 2) / size));
    return [
      Math.floor(f(x0 - px, fit.w) * 64) / 64, Math.floor(f(y0 - py, fit.h) * 64) / 64,
      Math.ceil(f(x1 + px, fit.w) * 64) / 64, Math.ceil(f(y1 + py, fit.h) * 64) / 64
    ].map(q) as [number, number, number, number];
  }

  function dropTile() {
    if (tileTimer) clearTimeout(tileTimer);
    tileTimer = null;
    if (tile) URL.revokeObjectURL(tile.url);
    tile = null;
  }

  async function fetchTile() {
    if (tileBusy) {
      tileQueued = true;
      return;
    }
    const region = visibleRegion();
    if (!region || !tileWanted) return;
    tileBusy = true;
    const want = norm(draft);
    try {
      const blob = await api.quickPreview(project.id, JSON.parse(want), 3072, undefined, region);
      if (!tileWanted) return;
      const url = URL.createObjectURL(blob);
      if (tile) URL.revokeObjectURL(tile.url);
      tile = { url, x0: region[0], y0: region[1], x1: region[2], y1: region[3] };
    } catch (e) {
      if (!(e instanceof DOMException) && !(e instanceof ApiError)) console.warn('tile failed', e);
    } finally {
      tileBusy = false;
      if (tileQueued || norm(draft) !== want) {
        tileQueued = false;
        if (tileWanted) fetchTile();
      }
    }
  }

  $effect(() => {
    void norm(draft);
    void baseKey;
    void view.s; void view.x; void view.y;
    if (!tileWanted) {
      untrack(dropTile);
      return;
    }
    if (tileTimer) clearTimeout(tileTimer);
    tileTimer = setTimeout(() => untrack(fetchTile), 140);
  });

  // ---- looks thumbnails ------------------------------------------------------
  let thumbs = $state<Record<string, string>>({});
  let thumbsFor = '';
  let thumbTimer: ReturnType<typeof setTimeout> | null = null;
  const lookList = $derived([...PALETTES, ...STYLES].filter((l) => l.show(ctx)));

  $effect(() => {
    if (tab !== 'looks' || !previewOk) return;
    const key = `${norm(draft)}|${baseKey}`;
    if (key === thumbsFor) return;
    if (thumbTimer) clearTimeout(thumbTimer);
    thumbTimer = setTimeout(() => untrack(() => loadThumbs(key)), 500);
  });

  async function loadThumbs(key: string) {
      thumbsFor = key;
      for (const look of lookList) {
        if (thumbsFor !== key) return;
        try {
          const d = look.apply(ctx);
          const blob = await api.quickPreview(project.id, JSON.parse(norm(d)), 360);
          if (thumbs[look.id]) URL.revokeObjectURL(thumbs[look.id]);
          thumbs = { ...thumbs, [look.id]: URL.createObjectURL(blob) };
        } catch {
          return;
        }
      }
  }

  function applyLook(look: Look) {
    begin();
    settle(look.apply(ctx));
  }
  const lookActive = (l: Look) => (l.active ? l.active(ctx) : false);

  // ---- compare and zoom ------------------------------------------------------
  // One compare for the whole editor: the picture's Before side is how this
  // edit started, or any earlier version picked in the Versions tab.
  let compare = $state<'after' | 'split'>('after');
  let compareSeq = $state<number | null>(null);
  let holding = $state(false);
  let splitPos = $state(50);
  let stage = $state<HTMLDivElement | null>(null);
  // A version's finished picture, by job: a URL, or null when it is gone from the cache.
  let versionPics = $state<Record<string, string | null>>({});

  async function versionPic(seq: number): Promise<string | null> {
    const entry = project.history.find((h) => h.seq === seq);
    if (!entry) return null;
    if (entry.job_id in versionPics) return versionPics[entry.job_id];
    let url: string | null = null;
    try {
      const job = await api.getJob(entry.job_id);
      const port = job.outputs && ('image' in job.outputs ? 'image' : Object.keys(job.outputs)[0]);
      const ref = port && job.outputs ? job.outputs[port] : null;
      url = ref ? api.previewUrl(ref.node_hash, port as string) : null;
    } catch {
      url = null;
    }
    versionPics = { ...versionPics, [entry.job_id]: url };
    return url;
  }

  /** Compare against a version (or stop, when it is already the one). */
  async function compareVersion(seq: number) {
    if (compareSeq === seq) {
      compareSeq = null;
      return;
    }
    if (!(await versionPic(seq))) {
      toast.error(`v${seq + 1}'s picture is no longer cached, so it can't be compared.`);
      return;
    }
    compareSeq = seq;
    compare = 'split';
  }
  const versionUrl = $derived.by(() => {
    const entry = compareSeq === null ? null : project.history.find((h) => h.seq === compareSeq);
    return entry ? (versionPics[entry.job_id] ?? null) : null;
  });
  const beforeLabel = $derived(
    versionUrl && compareSeq !== null ? `v${compareSeq + 1}` : 'Before'
  );

  const stageSize = (): Size => {
    const r = stage?.getBoundingClientRect();
    return { w: r?.width ?? 1, h: r?.height ?? 1 };
  };
  /** A pointer's position in pixels from the stage's centre. */
  const fromCentre = (x: number, y: number) => {
    const r = stage!.getBoundingClientRect();
    return { x: x - (r.left + r.width / 2), y: y - (r.top + r.height / 2) };
  };
  const zoomed = $derived(view.s > 1.001);
  function zoomBy(factor: number, at?: { x: number; y: number }) {
    const c = at ?? { x: 0, y: 0 };
    view = zoomAt(view, view.s * factor, c.x, c.y, stageSize(), art);
  }
  const fitView = () => (view = { ...FIT });
  function toggleZoom(at: { x: number; y: number }) {
    if (zoomed) fitView();
    else view = zoomAt(view, actualSize(stageSize(), art, window.devicePixelRatio || 1), at.x, at.y, stageSize(), art);
  }

  // One pointer on the picture does one thing, chosen when it goes down:
  // move the split, pan (zoomed in), or hold to peek at Before. Two pointers pinch.
  type Gesture = 'none' | 'split' | 'pan' | 'peek' | 'pinch';
  let gesture: Gesture = 'none';
  const pointers = new Map<number, { x: number; y: number }>();
  let holdTimer: ReturnType<typeof setTimeout> | null = null;
  let downAt = { x: 0, y: 0, t: 0 };
  let lastTap = { x: 0, y: 0, t: 0 };
  let moved = false;

  const nearDivider = (clientX: number) => {
    const r = stage!.getBoundingClientRect();
    return Math.abs(clientX - (r.left + (r.width * splitPos) / 100)) < 28;
  };
  function setSplit(clientX: number) {
    const r = stage!.getBoundingClientRect();
    splitPos = Math.min(100, Math.max(0, ((clientX - r.left) / r.width) * 100));
  }
  function stopHold() {
    if (holdTimer) clearTimeout(holdTimer);
    holdTimer = null;
    holding = false;
  }

  function onStageDown(e: PointerEvent) {
    if (!stage) return;
    stage.setPointerCapture?.(e.pointerId);
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers.size === 2) {
      stopHold();
      gesture = 'pinch';
      return;
    }
    moved = false;
    downAt = { x: e.clientX, y: e.clientY, t: performance.now() };
    if (compare === 'split' && (!zoomed || nearDivider(e.clientX))) {
      gesture = 'split';
      setSplit(e.clientX);
    } else if (zoomed) {
      gesture = 'pan';
    } else {
      gesture = 'peek';
    }
    // Holding still shows Before; moving to pan (zoomed in) cancels it.
    if (compare !== 'split') holdTimer = setTimeout(() => (holding = true), 220);
  }

  function onStageMove(e: PointerEvent) {
    const prev = pointers.get(e.pointerId);
    if (!prev || !stage) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (gesture === 'split') {
      setSplit(e.clientX);
    } else if (gesture === 'pinch' && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      // The other finger's position is unchanged, so the previous pair is
      // this pointer's old spot and that one.
      const other = a === pointers.get(e.pointerId) ? b : a;
      const d0 = Math.hypot(prev.x - other.x, prev.y - other.y) || 1;
      const d1 = Math.hypot(e.clientX - other.x, e.clientY - other.y) || 1;
      const c0 = fromCentre((prev.x + other.x) / 2, (prev.y + other.y) / 2);
      const c1 = fromCentre((e.clientX + other.x) / 2, (e.clientY + other.y) / 2);
      const z = zoomAt(view, view.s * (d1 / d0), c0.x, c0.y, stageSize(), art);
      view = clampView({ ...z, x: z.x + (c1.x - c0.x), y: z.y + (c1.y - c0.y) }, stageSize(), art);
    } else if (gesture === 'pan' || gesture === 'peek') {
      if (!moved && Math.hypot(e.clientX - downAt.x, e.clientY - downAt.y) > 5) {
        moved = true;
        if (zoomed) stopHold();
      }
      if (zoomed && moved) {
        view = clampView({ ...view, x: view.x + (e.clientX - prev.x), y: view.y + (e.clientY - prev.y) }, stageSize(), art);
      }
    }
  }

  function onStageUp(e: PointerEvent) {
    pointers.delete(e.pointerId);
    const wasTap = !moved && gesture !== 'pinch' && gesture !== 'split' && performance.now() - downAt.t < 250;
    stopHold();
    if (pointers.size === 0) {
      if (wasTap && stage) {
        // Two quick taps in one place: fit <-> pixel for pixel.
        if (performance.now() - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 30) {
          toggleZoom(fromCentre(e.clientX, e.clientY));
          lastTap = { x: 0, y: 0, t: 0 };
        } else {
          lastTap = { x: e.clientX, y: e.clientY, t: performance.now() };
        }
      }
      gesture = 'none';
    } else {
      gesture = 'none'; // the finger left on the glass does nothing until lifted
    }
  }

  function onWheel(e: WheelEvent) {
    if (tab === 'crop' || !shown) return;
    e.preventDefault();
    zoomBy(Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0015)), fromCentre(e.clientX, e.clientY));
  }
  // A wheel listener has to be non-passive to stop the page scrolling.
  $effect(() => {
    const el = stage;
    if (!el) return;
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  });

  const before = $derived(
    versionUrl ?? (previewOk && beforeUrl ? beforeUrl : resultSrc)
  );
  const picStyle = $derived(viewStyle(view));
  function onPicLoad(e: Event) {
    const img = e.currentTarget as HTMLImageElement;
    if (img.naturalWidth) {
      art = { w: img.naturalWidth, h: img.naturalHeight };
      view = clampView(view, stageSize(), art);
    }
  }

  // ---- crop ------------------------------------------------------------------
  const cropParams = $derived({ ...templateParams(project, cropNode), ...(draft[cropNode] ?? {}) });
  function setCrop(next: Record<string, number> | null) {
    begin();
    const o = { ...(draft[cropNode] ?? {}) };
    for (const key of [...FRAMING_KEYS, 'enabled']) delete o[key];
    const values = Object.fromEntries(Object.entries(next ?? {}).filter(([, v]) => v !== 0));
    const on = cropNode === 'frame' && next ? { enabled: true } : {};
    const node = { ...o, ...values, ...on };
    const d = { ...draft };
    if (Object.keys(node).length) d[cropNode] = node;
    else delete d[cropNode];
    settle(d);
  }
  const customCrop = $derived(
    Number(cropParams.width ?? 0) > 0 || Number(cropParams.sky_width ?? 0) > 0
  );

  // ---- controls --------------------------------------------------------------
  const tabControls = $derived(CONTROLS.filter((c) => c.tab === tab && c.show(ctx)));
  const pendingRender = $derived(needsRender(draft, serverDraft) || (rendering && needsRender(startDraft, draft)));
  // Nothing edited and nothing rendering: the finished render is the picture, at its full
  // size. (The instant preview is at most 2048 px wide, a soft copy once zoomed in.)
  const settled = $derived(!dirty && !committing && !rendering && !pendingRender && !!resultSrc);
  const tileWanted = $derived(!settled && previewOk && view.s > 1.3 && tab !== 'crop' && !!art);
  const shown = $derived(settled ? resultSrc : previewOk && previewUrl ? previewUrl : resultSrc);

  function controlInput(def: ControlDef, v: number | boolean) {
    begin();
    if (def.kind === 'slider') live(def.write(ctx, v as number));
    else settle(def.write(ctx, v as boolean));
  }
  function controlChange(def: ControlDef, v: number | boolean) {
    begin();
    settle(def.kind === 'slider' ? def.write(ctx, v as number) : def.write(ctx, v as boolean));
  }

  // ---- export, menu, keys ----------------------------------------------------
  let menuOpen = $state(false);
  async function exportPng() {
    if (commitTimer || dirty) await commit();
    if (rendering || committing) {
      toast.info('The full-size picture is still rendering. Export again when it is done.');
      return;
    }
    const a = document.createElement('a');
    a.href = `/api/projects/${project.id}/export`;
    a.download = '';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function onKey(e: KeyboardEvent) {
    const t = e.target as HTMLElement | null;
    if (t && ['INPUT', 'TEXTAREA'].includes(t.tagName) && (t as HTMLInputElement).type !== 'range') return;
    const meta = e.metaKey || e.ctrlKey;
    if (meta && e.key === 'z' && !e.shiftKey) {
      e.preventDefault();
      undo();
    } else if (meta && ((e.key === 'z' && e.shiftKey) || e.key === 'y')) {
      e.preventDefault();
      redo();
    } else if (!meta && e.key === '\\') {
      compare = compare === 'split' ? 'after' : 'split';
    } else if (!meta && tab !== 'crop' && (e.key === '+' || e.key === '=')) {
      zoomBy(1.5);
    } else if (!meta && tab !== 'crop' && (e.key === '-' || e.key === '_')) {
      zoomBy(1 / 1.5);
    } else if (!meta && tab !== 'crop' && e.key === '0') {
      fitView();
    } else if (e.key === 'Escape') {
      menuOpen = false;
    }
  }

  // The editor sits under the site header and fills the rest of the
  // window, so it needs to know where it starts.
  let root = $state<HTMLDivElement | undefined>();
  let top = $state(0);
  function measure() {
    if (root) top = Math.round(root.getBoundingClientRect().top + window.scrollY);
    if (stage && view.s > 1) view = clampView(view, stageSize(), art);
  }

  onMount(() => {
    measure();
    window.addEventListener('resize', measure);
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    baseEdge = Math.round(Math.min(1600, Math.max(900, Math.max(window.innerWidth, window.innerHeight) * dpr * 0.7)));
    document.body.classList.add('editor-open');
    const flush = () => { if (dirty) commit(); };
    window.addEventListener('pagehide', flush);
    return () => {
      window.removeEventListener('pagehide', flush);
      window.removeEventListener('resize', measure);
    };
  });
  onDestroy(() => {
    document.body.classList.remove('editor-open');
    if (commitTimer) {
      clearTimeout(commitTimer);
      if (dirty) commit();
    }
    for (const u of [previewUrl, beforeUrl, ...Object.values(thumbs)]) if (u) URL.revokeObjectURL(u);
  });

  const status = $derived(
    committing ? 'Saving…'
      : dirty ? 'Edited'
      : rendering ? `${runningLabel}… ${jobPct}%`
      : `v${project.current_seq + 1}`
  );
</script>

<svelte:window onkeydown={onKey} />

<div class="editor" bind:this={root} style="--ed-top: {top}px">
  <header class="top">
    <h1 class="t">{title}{#if subtitle}<span class="canon">{subtitle}</span>{/if}</h1>
    <span class="s">{status}</span>
    <button class="icon-btn wide-only" onclick={undo} disabled={!undoStack.length} aria-label="Undo" title="Undo (Cmd-Z)"><Icon name="undo" size={18} /></button>
    <button class="icon-btn wide-only" onclick={redo} disabled={!redoStack.length} aria-label="Redo" title="Redo (Cmd-Shift-Z)"><Icon name="redo" size={18} /></button>
    <div class="menu-wrap">
      <button class="icon-btn" onclick={() => (menuOpen = !menuOpen)} aria-label="More" aria-expanded={menuOpen}><Icon name="more" /></button>
      {#if menuOpen}
        <div class="menu" role="menu">
          <a role="menuitem" href="/api/projects/{project.id}/export?kind=stacked" download>Download linear stack (FITS)</a>
          {#if resultSrc}<a role="menuitem" href={resultSrc} target="_blank" rel="noopener">Open full size</a>{/if}
          {#if upgradeLabel && onUpgrade}
            <button role="menuitem" onclick={() => { menuOpen = false; onUpgrade?.(); }}>{upgradeLabel}</button>
          {/if}
          {#if onReprocess}
            <button role="menuitem" onclick={() => { menuOpen = false; onReprocess?.(); }}>Reprocess from scratch</button>
          {/if}
        </div>
      {/if}
    </div>
    <button class="export" onclick={exportPng} class:busy={rendering || committing}
      title={rendering ? `Rendering the full-size picture, ${jobPct}%` : 'Download the full-size PNG'}>
      {#if rendering || committing}<span class="spin"></span>{:else}<Icon name="download" size={16} />{/if} Export
    </button>
  </header>
  <div class="views" role="tablist" aria-label="Project views">
    <button role="tab" class="on" aria-selected="true">Edit</button>
    <button role="tab" aria-selected="false" onclick={() => onView('pipeline')}>Pipeline</button>
    <button role="tab" aria-selected="false" onclick={() => onView('details')}>Details</button>
  </div>

  <div
    class="stage"
    class:cropping={tab === 'crop'}
    class:stale={cooking && tab !== 'crop'}
    bind:this={stage}
    onpointerdown={tab === 'crop' ? undefined : onStageDown}
    onpointermove={tab === 'crop' ? undefined : onStageMove}
    onpointerup={onStageUp}
    onpointercancel={onStageUp}
    oncontextmenu={(e) => e.preventDefault()}
    role="img"
    aria-label="Picture of {title}"
  >
    {#if tab === 'crop'}
      <div class="crop-wrap">
        <CropEditor
          previewUrl={cropPreviewUrl}
          hash={cropInput.hash}
          port={cropInput.port ?? 'image'}
          params={cropParams}
          onparams={setCrop}
          maxHeight="calc(100cqh - 6.5rem)"
        />
      </div>
    {:else if shown}
      {#if before && (compare === 'split' || holding)}
        <div class="layer" style={compare === 'split' ? `clip-path: inset(0 ${100 - splitPos}% 0 0)` : ''}>
          <img class="pic" class:zoomed src={before} alt="" draggable="false" style={picStyle} />
        </div>
      {/if}
      {#if !holding}
        <div class="layer" style={compare === 'split' ? `clip-path: inset(0 0 0 ${splitPos}%)` : ''}>
          <img class="pic" class:zoomed src={shown} alt="Your edit" draggable="false" style={picStyle} onload={onPicLoad} />
          {#if tile && tileWanted}
            {@const fit = fitSize(stageSize(), art)}
            <div class="tilebox" style={picStyle}>
              <img class="tile" src={tile.url} alt="" draggable="false"
                style="left: calc(50% - {fit.w / 2}px + {tile.x0 * fit.w}px); top: calc(50% - {fit.h / 2}px + {tile.y0 * fit.h}px); width: {(tile.x1 - tile.x0) * fit.w}px; height: {(tile.y1 - tile.y0) * fit.h}px;" />
            </div>
          {/if}
        </div>
      {/if}
      {#if compare === 'split' && !holding}
        <div class="divider" style="left: {splitPos}%"><span class="knob"><Icon name="split" size={16} /></span></div>
        <span class="tag l">{beforeLabel}</span><span class="tag r">After</span>
      {/if}
      {#if holding}<span class="tag l">{beforeLabel}</span>{/if}
    {:else}
      <div class="empty">{rendering ? 'Rendering…' : 'No render yet'}</div>
    {/if}
    {#if tab !== 'crop' && cooking}
      <div class="cooking" role="status" aria-live="polite">
        <span class="cook-chip"><span class="spin"></span>{runningLabel}… {jobPct}%</span>
      </div>
    {/if}
    {#if rendering}
      <div class="jobbar" aria-hidden="true"><span style="width: {Math.max(jobPct, 3)}%"></span></div>
    {/if}
    {#if tab !== 'crop' && shown}
      <div class="zoombar" role="group" aria-label="Zoom" onpointerdown={(e) => e.stopPropagation()}>
        <button class="zb" onclick={(e) => { e.stopPropagation(); zoomBy(1 / 1.5); }} disabled={!zoomed} aria-label="Zoom out">−</button>
        <button class="zb mid" onclick={(e) => { e.stopPropagation(); zoomed ? fitView() : toggleZoom({ x: 0, y: 0 }); }}
          title={zoomed ? 'Fit the whole picture' : 'Zoom in to pixels (double-tap)'}>{zoomed ? `${view.s.toFixed(1)}× · Fit` : 'Fit'}</button>
        <button class="zb" onclick={(e) => { e.stopPropagation(); zoomBy(1.5); }} disabled={view.s >= MAX_ZOOM} aria-label="Zoom in">+</button>
      </div>
    {/if}
    {#if tab !== 'crop'}
      <div class="overlay">
        <button class="pill" class:on={compare === 'split'} onclick={(e) => { e.stopPropagation(); compare = compare === 'split' ? 'after' : 'split'; }}
          onpointerdown={(e) => e.stopPropagation()} title="Compare with how this edit started (\)">
          <Icon name="split" size={15} /> Compare
        </button>
        {#if compareSeq !== null && versionUrl}
          <button class="pill on-soft" onclick={(e) => { e.stopPropagation(); compareSeq = null; }}
            onpointerdown={(e) => e.stopPropagation()} title="Compare with how this edit started instead">
            vs v{compareSeq + 1} <span aria-hidden="true">✕</span>
          </button>
        {/if}
        {#if rendering && !cooking}<span class="pill quiet" title="The full-size picture is rendering; the preview is up to date"><span class="spin"></span>Full size {jobPct}%</span>
        {:else if pendingRender && !rendering}<span class="pill quiet"><span class="spin"></span>Saving</span>
        {:else if !previewOk && !rendering}<span class="pill quiet">Full render</span>{/if}
        <span class="narrow-only undo-pills">
          <button class="pill round" onclick={(e) => { e.stopPropagation(); undo(); }} onpointerdown={(e) => e.stopPropagation()}
            disabled={!undoStack.length} aria-label="Undo"><Icon name="undo" size={16} /></button>
          <button class="pill round" onclick={(e) => { e.stopPropagation(); redo(); }} onpointerdown={(e) => e.stopPropagation()}
            disabled={!redoStack.length} aria-label="Redo"><Icon name="redo" size={16} /></button>
        </span>
      </div>
    {/if}
  </div>

  <section class="panel" aria-label={TABS.find((t) => t.id === tab)?.label}>
    {#if tab === 'looks'}
      {#if PALETTES.some((l) => l.show(ctx))}
        <h3>Palette</h3>
        <div class="cards">
          {#each PALETTES.filter((l) => l.show(ctx)) as look (look.id)}
            <button class="card" class:on={lookActive(look)} onclick={() => applyLook(look)}>
              <span class="thumb" class:loading={cooking || !thumbs[look.id]}>{#if thumbs[look.id]}<img src={thumbs[look.id]} alt="" />{/if}<span class="spin"></span></span>
              <span class="cn">{look.name}</span><span class="cs">{look.sub}</span>
            </button>
          {/each}
        </div>
      {/if}
      <h3>Style</h3>
      <div class="cards">
        {#each STYLES.filter((l) => l.show(ctx)) as look (look.id)}
          <button class="card" onclick={() => applyLook(look)}>
            <span class="thumb" class:loading={cooking || !thumbs[look.id]}>{#if thumbs[look.id]}<img src={thumbs[look.id]} alt="" />{/if}<span class="spin"></span></span>
            <span class="cn">{look.name}</span><span class="cs">{look.sub}</span>
          </button>
        {/each}
      </div>
    {:else if tab === 'crop'}
      <p class="note"><b>{customCrop ? 'Custom framing.' : 'Whole frame, empty edges trimmed.'}</b>
        Drag a box on the picture and turn it by the knob above it. The framing stays on the same patch of sky as new nights are added.</p>
      <p class="note muted">Cropping re-renders the steps after it, so the other tools catch up after a short wait.</p>
    {:else if tab === 'versions'}
      <div class="crop-actions">
        <span class="muted">Edits in one sitting make one version.</span>
        <button class="ghost" onclick={saveVersion} disabled={!dirty && undoStack.length === 0}>Keep as a version</button>
      </div>
      <div class="versions">{@render versions({ comparing: compareSeq, onCompare: compareVersion })}</div>
    {:else}
      <div class="controls">
        {#each tabControls as def (def.id)}
          <Control
            {def}
            value={def.read(ctx)}
            dflt={defaultOf(def, ctx)}
            oninput={(v) => controlInput(def, v)}
            onchange={(v) => controlChange(def, v)}
          />
        {:else}
          <p class="note muted">Nothing to adjust here for this recipe.</p>
        {/each}
      </div>
      {#if tab === 'color' && has(project, 'channel_map')}
        <p class="note muted">Palettes are under Looks.</p>
      {/if}
    {/if}
  </section>

  <nav class="tools" aria-label="Tools">
    {#each TABS as t (t.id)}
      <button class:on={tab === t.id} onclick={() => (tab = t.id)} aria-current={tab === t.id ? 'page' : undefined}>
        <Icon name={t.icon} size={20} /><span>{t.label}</span>
      </button>
    {/each}
  </nav>
</div>

<style>
  .editor {
    --ed-track: rgba(233, 241, 255, 0.12);
    --ed-surface: var(--bg-elev);
    color: var(--fg);
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: auto auto minmax(0, 1fr) auto auto;
    grid-template-areas: 'top' 'views' 'stage' 'panel' 'tools';
    height: calc(100dvh - var(--ed-top, 64px) - 0.75rem);
    min-height: 420px;
  }

  /* ---- title row and view tabs, laid out like the Pipeline and Details views */
  .top {
    grid-area: top;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    margin-bottom: 0.15rem;
  }
  .t {
    flex: 1;
    min-width: 0;
    margin: 0;
    font-size: 1.5rem;
    line-height: 1.15;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .canon {
    margin-left: 0.5rem;
    color: var(--fg-mute);
    font-size: 0.85em;
  }
  .s {
    font-size: 0.85rem;
    color: var(--fg-mute);
    white-space: nowrap;
    margin-right: 0.25rem;
  }
  .icon-btn {
    appearance: none;
    flex: none;
    width: 38px;
    height: 38px;
    min-height: 0;
    padding: 0;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--bg-elev);
    color: var(--fg);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
  }
  .icon-btn:disabled {
    opacity: 0.35;
    cursor: default;
  }
  .export {
    appearance: none;
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    height: 38px;
    min-height: 0;
    padding: 0 0.95rem;
    border-radius: 999px;
    border: 0;
    background: #f4f7fb;
    color: #08101f;
    font: inherit;
    font-weight: 600;
    font-size: 0.9rem;
    cursor: pointer;
    flex: none;
  }
  .views {
    grid-area: views;
    justify-self: start;
    display: inline-flex;
    gap: 0.2rem;
    padding: 0.2rem;
    margin: 0 0 1rem;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--bg-elev);
  }
  .views button {
    appearance: none;
    border: 0;
    background: none;
    color: var(--fg-mute);
    font: inherit;
    font-size: 0.88rem;
    padding: 0.35rem 1rem;
    min-height: 0;
    border-radius: 999px;
    cursor: pointer;
  }
  .views button.on {
    background: var(--accent-soft);
    color: var(--accent);
    font-weight: 600;
  }
  .menu-wrap {
    position: relative;
  }
  .menu {
    position: absolute;
    right: 0;
    top: calc(100% + 6px);
    z-index: 5;
    min-width: 230px;
    padding: 0.35rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--ed-surface);
    box-shadow: 0 12px 40px rgba(0, 0, 0, 0.6);
    display: flex;
    flex-direction: column;
  }
  .menu > * {
    appearance: none;
    text-align: left;
    border: 0;
    background: none;
    color: var(--fg);
    font: inherit;
    font-size: 0.9rem;
    padding: 0.6rem 0.75rem;
    min-height: 0;
    border-radius: 9px;
    text-decoration: none;
    cursor: pointer;
  }
  .menu > *:hover {
    background: rgba(255, 255, 255, 0.05);
  }

  /* ---- picture */
  .stage {
    grid-area: stage;
    position: relative;
    border-radius: 16px;
    overflow: hidden;
    background: #000;
    border: 1px solid var(--border);
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
    -webkit-touch-callout: none;
  }
  /* The picture stays sharp: it is the last good render, and the edit is
     already in it wherever the preview can show it. Only a light dim and
     the chip say a step before it is being re-made. */
  .stage.stale .pic {
    opacity: 0.82;
    transition: opacity 200ms ease;
  }
  .cooking {
    position: absolute;
    top: 3.4rem;
    left: 0;
    right: 0;
    display: flex;
    justify-content: center;
    pointer-events: none;
    z-index: 2;
  }
  .cook-chip {
    display: inline-flex;
    align-items: center;
    gap: 0.55rem;
    padding: 0.3rem 0.8rem;
    border-radius: 999px;
    background: rgba(8, 12, 24, 0.85);
    border: 1px solid rgba(255, 255, 255, 0.15);
    font-size: 0.8rem;
    font-variant-numeric: tabular-nums;
  }
  .jobbar {
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    height: 3px;
    background: rgba(94, 234, 212, 0.12);
    z-index: 3;
    pointer-events: none;
  }
  .jobbar span {
    display: block;
    height: 100%;
    background: var(--accent);
    transition: width 500ms ease-out;
  }
  .thumb {
    position: relative;
  }
  .thumb .spin {
    position: absolute;
    top: 50%;
    left: 50%;
    margin: -7px 0 0 -7px;
    width: 14px;
    height: 14px;
    color: var(--fg);
    display: none;
  }
  .thumb.loading .spin {
    display: block;
  }
  .thumb.loading img {
    opacity: 0.4;
  }
  .export.busy {
    background: rgba(244, 247, 251, 0.85);
    font-variant-numeric: tabular-nums;
    min-width: 5.2rem;
    justify-content: center;
  }
  /* Each side of the split is a stage-sized layer, clipped in screen space so
     the divider stays put while the picture inside it is zoomed and panned. */
  .layer {
    position: absolute;
    inset: 0;
    overflow: hidden;
  }
  .pic {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: contain;
    pointer-events: none;
    transform-origin: 50% 50%;
  }
  .tilebox {
    position: absolute;
    inset: 0;
    transform-origin: 50% 50%;
    pointer-events: none;
  }
  .tile {
    position: absolute;
    pointer-events: none;
  }
  .stage:has(.pic.zoomed) {
    cursor: grab;
  }
  .zoombar {
    position: absolute;
    left: 50%;
    bottom: 0.7rem;
    transform: translateX(-50%);
    display: inline-flex;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.15);
    background: rgba(8, 12, 24, 0.72);
    backdrop-filter: blur(6px);
    -webkit-backdrop-filter: blur(6px);
    z-index: 3;
  }
  .zb {
    appearance: none;
    border: 0;
    background: none;
    color: var(--fg);
    font: inherit;
    font-size: 0.85rem;
    min-height: 0;
    min-width: 2.1rem;
    padding: 0.3rem 0.55rem;
    cursor: pointer;
    font-variant-numeric: tabular-nums;
  }
  .zb.mid {
    min-width: 3.6rem;
    border-inline: 1px solid rgba(255, 255, 255, 0.1);
  }
  .zb:disabled {
    opacity: 0.35;
    cursor: default;
  }
  .pill.on-soft {
    background: var(--accent-soft);
    color: var(--accent);
    border-color: var(--accent);
  }
  .stage.cropping {
    touch-action: auto;
    background: #05070d;
  }
  .crop-wrap {
    position: absolute;
    inset: 0;
    padding: 0.75rem;
    overflow: auto;
    container-type: size;
    display: flex;
    flex-direction: column;
    justify-content: center;
  }
  .empty {
    position: absolute;
    inset: 0;
    display: grid;
    place-items: center;
    color: var(--fg-mute);
  }
  .divider {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 2px;
    margin-left: -1px;
    background: rgba(255, 255, 255, 0.85);
    pointer-events: none;
  }
  .knob {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    width: 34px;
    height: 48px;
    border-radius: 999px;
    background: rgba(8, 12, 24, 0.85);
    border: 1px solid rgba(255, 255, 255, 0.5);
    display: grid;
    place-items: center;
    color: #fff;
  }
  .tag {
    position: absolute;
    bottom: 0.7rem;
    padding: 0.25rem 0.7rem;
    border-radius: 999px;
    background: rgba(8, 12, 24, 0.75);
    border: 1px solid rgba(255, 255, 255, 0.15);
    font-size: 0.8rem;
    pointer-events: none;
  }
  .tag.l { left: 0.7rem; }
  .tag.r { right: 0.7rem; }
  .overlay {
    position: absolute;
    top: 0.6rem;
    left: 0.6rem;
    right: 0.6rem;
    display: flex;
    gap: 0.4rem;
    pointer-events: none;
  }
  .pill {
    pointer-events: auto;
    appearance: none;
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding: 0.3rem 0.7rem;
    min-height: 0;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.15);
    background: rgba(8, 12, 24, 0.72);
    backdrop-filter: blur(6px);
    -webkit-backdrop-filter: blur(6px);
    color: var(--fg);
    font: inherit;
    font-size: 0.78rem;
    cursor: pointer;
  }
  .pill.on {
    background: #f4f7fb;
    color: #08101f;
  }
  .pill.round {
    width: 34px;
    height: 34px;
    padding: 0;
    justify-content: center;
  }
  .pill:disabled {
    opacity: 0.4;
    cursor: default;
  }
  .undo-pills {
    display: inline-flex;
    gap: 0.35rem;
    margin-left: auto;
  }
  .pill.quiet + .undo-pills {
    margin-left: 0;
  }
  .pill.quiet {
    margin-left: auto;
    cursor: default;
    color: var(--fg-mute);
    pointer-events: none;
  }
  .spin {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    border: 2px solid currentColor;
    border-top-color: transparent;
    animation: spin 0.8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* ---- tool panel */
  .panel {
    grid-area: panel;
    margin: 0.6rem 0 0;
    padding: 0.4rem 0.85rem;
    border-radius: 16px;
    background: var(--ed-surface);
    border: 1px solid var(--border);
    max-height: 42dvh;
    overflow-y: auto;
    overscroll-behavior: contain;
  }
  .controls {
    display: grid;
    grid-template-columns: 1fr;
  }
  .controls > :global(*:not(:last-child)) {
    border-bottom: 1px solid rgba(233, 241, 255, 0.05);
  }
  h3 {
    margin: 0.45rem 0 0.45rem;
    font-size: 0.7rem;
    font-weight: 600;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: var(--fg-mute);
  }
  .cards {
    display: flex;
    gap: 0.6rem;
    overflow-x: auto;
    padding-bottom: 0.5rem;
    scroll-snap-type: x proximity;
    scrollbar-width: none;
  }
  .card {
    appearance: none;
    flex: none;
    width: 122px;
    padding: 0.35rem;
    min-height: 0;
    border-radius: 14px;
    border: 1px solid rgba(233, 241, 255, 0.08);
    background: rgba(255, 255, 255, 0.02);
    color: var(--fg);
    font: inherit;
    text-align: left;
    display: flex;
    flex-direction: column;
    cursor: pointer;
    scroll-snap-align: start;
  }
  .card.on {
    border-color: var(--accent);
    box-shadow: 0 0 0 1px var(--accent);
  }
  .thumb {
    display: block;
    aspect-ratio: 4 / 3;
    border-radius: 10px;
    overflow: hidden;
    background: #05070d;
    margin-bottom: 0.4rem;
  }
  .thumb img {
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }
  .cn {
    font-size: 0.85rem;
    font-weight: 600;
    padding: 0 0.2rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .cs {
    font-size: 0.72rem;
    color: var(--fg-mute);
    padding: 0 0.2rem 0.15rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .note {
    font-size: 0.85rem;
    line-height: 1.45;
    margin: 0.5rem 0.2rem;
  }
  .muted {
    color: var(--fg-mute);
  }
  .crop-actions {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem;
    margin: 0.4rem 0.2rem;
    font-size: 0.85rem;
  }
  .ghost {
    appearance: none;
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding: 0.4rem 0.85rem;
    min-height: 0;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: none;
    color: var(--fg);
    font: inherit;
    font-size: 0.85rem;
    cursor: pointer;
    flex: none;
  }
  .ghost:disabled {
    opacity: 0.4;
    cursor: default;
  }
  .versions {
    margin: 0.2rem 0;
  }

  /* ---- tool tabs */
  .tools {
    grid-area: tools;
    display: flex;
    gap: 0.2rem;
    margin: 0.6rem 0 0;
    padding: 0.3rem;
    border-radius: 20px;
    background: var(--ed-surface);
    border: 1px solid var(--border);
  }
  .tools button {
    appearance: none;
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 0.2rem;
    padding: 0.5rem 0.1rem 0.4rem;
    min-height: 0;
    border: 0;
    border-radius: 15px;
    background: none;
    color: var(--fg-mute);
    font: inherit;
    font-size: 0.7rem;
    font-weight: 500;
    cursor: pointer;
  }
  .tools button.on {
    background: #f4f7fb;
    color: #08101f;
  }

  .wide-only { display: none; }
  /* Phones: tighter chrome. */
  @media (max-width: 819px) {
    .export { padding: 0 0.8rem; }
    .t { font-size: 1.25rem; }
    .views { margin: 0.35rem 0 0.5rem; }
    .canon { display: none; }
    .s { display: none; }
  }
  @media (max-width: 380px) {
    .export :global(svg) { display: none; }
    .tools button span { font-size: 0.62rem; }
  }

  /* Tablet landscape and desktop: picture left, tools in a column right. */
  @media (min-width: 820px) and (min-aspect-ratio: 1/1), (min-width: 1100px) {
    .editor {
      grid-template-columns: minmax(0, 1fr) clamp(320px, 30vw, 400px);
      grid-template-rows: auto auto minmax(0, 1fr) auto;
      grid-template-areas: 'top top' 'views views' 'stage panel' 'stage tools';
    }
    .wide-only { display: inline-flex; }
    .narrow-only { display: none; }
    .panel {
      margin: 0 0 0 1rem;
      max-height: none;
      align-self: stretch;
    }
    .tools {
      margin: 0.75rem 0 0 1rem;
    }
    .cards {
      flex-wrap: wrap;
      overflow: visible;
    }
    .card {
      width: calc(50% - 0.3rem);
    }
  }
  /* Tablet portrait: more room for the panel, two columns of controls. */
  @media (min-width: 600px) and (max-aspect-ratio: 1/1) {
    .panel { max-height: 36dvh; }
    .controls { grid-template-columns: 1fr 1fr; column-gap: 1.4rem; }
    .controls > :global(*:not(:last-child)) { border-bottom: 0; }
  }
  @media (hover: hover) {
    .tools button:not(.on):hover,
    .card:hover { background: rgba(255, 255, 255, 0.05); }
  }
</style>
