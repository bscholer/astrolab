import { version as appVersion } from '$app/environment';
/**
 * Tiny typed wrapper around fetch. Every call goes through `/api/...`,
 * which the Vite dev server proxies to the FastAPI control plane on :8000;
 * in production the static UI gets mounted under the same origin so no
 * proxy is needed.
 */

export type CalibrationKind = 'dark' | 'flat' | 'bias';
export type MatchQuality = 'exact' | 'approx' | 'none' | 'not_needed';
/**
 * 'not_needed' means the scope subtracts darks and flats on-device (Seestar)
 * and the matcher deliberately did not look. Distinct from 'none' (matcher
 * looked and found nothing), and the UI should render it as a benign state
 * rather than a missing-calibration warning.
 */

export interface CalibrationStatus {
  kind: CalibrationKind;
  quality: MatchQuality;
  master_id: number | null;
  reason?: string | null;
}

export interface SessionSummary {
  id: number;
  session_key: string;
  target_name: string | null;
  instrument: string | null;
  camera: string | null;
  filter: string | null;
  exptime: number | null;
  gain: number | null;
  binning: number | null;
  started_at: string | null;
  ended_at: string | null;
  frame_count: number;
  failed_count: number;
  // Useful integration time (frame_count - failed_count) * exptime.
  // Null when exptime is unknown.
  integration_seconds: number | null;
  // Total bytes on disk for frames belonging to this session.
  bytes_on_disk: number;
  calibration: CalibrationStatus[];
  // User-attached free-text notes. Null when no note has been saved;
  // the UI suppresses the label entirely in that case.
  description: string | null;
}


export interface SkyInfo {
  ra_deg: number | null;
  dec_deg: number | null;
  magnitude: number | null;
  constellation: string | null;
  object_type: string | null;
}

/**
 * Catalog resolution annotation for a target. Set when the scanner's
 * position-fallback claimed a catalog row.
 *
 * Deliberately null on responses when the target resolved via its name
 * (source='name' internally). The library reads quieter that way: the
 * stored name already conveys the catalog mapping.
 */
export interface ResolvedAs {
  canonical: string;
  common_name: string | null;
  object_type: string | null;
  separation_arcmin: number | null;
  source: 'position';
}

export interface TargetSummary {
  id: number;
  name: string;
  common_name: string | null;
  sky: SkyInfo | null;
  resolved_as: ResolvedAs | null;
  session_count: number;
  frame_count: number;
  failed_count: number;
  last_session_at: string | null;
  // Total useful integration across all the target's sessions.
  integration_seconds: number | null;
  // Total bytes on disk for all of the target's frames.
  bytes_on_disk: number;
  // For a mosaic panel ('IC 1805 panel 3 of 4'): the mosaic's name and the panel's number.
  mosaic?: string | null;
  panel?: number | null;
}

export interface TargetDetail {
  id: number;
  name: string;
  common_name: string | null;
  sky: SkyInfo | null;
  resolved_as: ResolvedAs | null;
  sessions: SessionSummary[];
  mosaic?: string | null;
  panel?: number | null;
}

// ----- session patch (reassign + metadata) -------------------------------

export interface SessionPatchRequest {
  // Reassign: exactly one of target_id / new_target_name (or neither, when
  // patching description only). Empty string for description clears.
  target_id?: number;
  new_target_name?: string;
  description?: string | null;
}

export interface SessionPatchResponse {
  session: SessionSummary;
  // Target ids deleted as a side effect (source target emptied on reassign).
  // Empty when the patch was description-only.
  deleted_target_ids: number[];
}

export interface ReassignCandidateTarget {
  id: number;
  name: string;
  common_name: string | null;
  separation_arcmin: number;
}

export interface ReassignCandidateCatalog {
  canonical: string;
  common_name: string | null;
  object_type: string | null;
  separation_arcmin: number;
}

export interface ReassignCandidatesResponse {
  targets: ReassignCandidateTarget[];
  catalog: ReassignCandidateCatalog[];
}

export interface ScanStartResponse {
  status: 'started' | 'already_running';
}

export interface ScanLastStats {
  discovered: number;
  inserted: number;
  updated: number;
  skipped_unchanged: number;
  /** FITS files we couldn't classify (unknown scope, unsupported IMAGETYP). */
  skipped_unknown: number;
  removed: number;
  failed: number;
  masters_inserted: number;
  masters_updated: number;
  masters_removed: number;
  masters_skipped: number;
  /**
   * Frames ingested per detected scope_id. Only `dwarf3` is validated
   * end-to-end through processing today; the UI surfaces a banner when
   * any other scope's count is nonzero.
   */
  scope_breakdown: Record<string, number>;
}

export interface ScanStatusResponse {
  running: boolean;
  started_at: number | null;
  finished_at: number | null;
  current_path: string | null;
  discovered: number;
  inserted: number;
  updated: number;
  skipped: number;
  removed: number;
  failed: number;
  error: string | null;
  last_stats: ScanLastStats | null;
}

/**
 * Custom error subclass that carries the HTTP status and the parsed
 * `detail` field from a FastAPI error response. UI code can pull `.detail`
 * straight into a toast without scrubbing JSON.
 */
export class ApiError extends Error {
  status: number;
  detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

// Preview URLs carry the UI build. A node hash fixes the picture's input
// but not the renderer, which changes with the code; the server lets the
// browser keep a picture for a day, and a new build asks again.
const PREVIEW_CACHE_KEY = encodeURIComponent(appVersion);

async function _readErrorDetail(r: Response): Promise<string> {
  // FastAPI errors come back as { detail: "..." }; non-JSON bodies fall
  // through to the raw text. Either way we never want to dump the raw
  // braces to the user.
  const text = await r.text();
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === 'object' && typeof parsed.detail === 'string') {
      return parsed.detail;
    }
  } catch {
    // not JSON; fall through
  }
  return text || `${r.status} ${r.statusText}`;
}

/** A crop box on the displayed canvas, in full-size image pixels; angle is
 *  degrees clockwise. */
export type FramingBox = { cx: number; cy: number; width: number; height: number; angle: number };

export type FramingInfo = {
  width: number;
  height: number;
  solved: boolean;
  /** Where north points on the display, degrees clockwise from up. */
  north_angle: number | null;
  arcsec_per_px: number | null;
  box: FramingBox | null;
};

/** Crop params that place the box; a new box replaces all of them. */
export const FRAMING_KEYS = ['x', 'y', 'width', 'height', 'rotation', 'ra', 'dec', 'sky_width', 'sky_height', 'angle'];

async function getJSON<T>(path: string): Promise<T> {
  const r = await fetch(path);
  if (!r.ok) {
    throw new ApiError(r.status, await _readErrorDetail(r));
  }
  return (await r.json()) as T;
}

async function postJSON<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!r.ok) {
    throw new ApiError(r.status, await _readErrorDetail(r));
  }
  return (await r.json()) as T;
}

async function patchJSON<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch(path, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!r.ok) {
    throw new ApiError(r.status, await _readErrorDetail(r));
  }
  return (await r.json()) as T;
}

async function putJSON<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch(path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!r.ok) {
    throw new ApiError(r.status, await _readErrorDetail(r));
  }
  return (await r.json()) as T;
}

// ----- jobs --------------------------------------------------------------

export type JobStatus = 'queued' | 'running' | 'completed' | 'failed';

export interface JobOutputRef {
  path: string;
  type: string;
  node_hash: string;
}

export interface NodeSpec {
  id: string;
  kind: string;
  variant: string | null;
  params: Record<string, unknown>;
  inputs: Record<string, string>;
  // Map of output port name -> PortType string ('image/fits', 'sequence/fits',
  // 'image/png', etc.). Server-derived from the Node class; absent when the
  // template payload was built before this field existed (defensive: the UI
  // falls back to 'image' if missing).
  outputs?: Record<string, string>;
  // Optional: hide this node in the pipeline view when the named
  // upstream node has enabled=false. Walks transitively through chained
  // declarations.
  ui_depends_on?: string | null;
}

export interface Template {
  id: string;
  version: number;
  description: string;
  profile: string | null;
  nodes: NodeSpec[];
  outputs: Record<string, string>;
}

export interface JobCaptureSummary {
  target_name: string | null;
  frame_count: number;
  failed_count: number;
  session_count: number;
  exptime: number | null;
  gain: number | null;
  binning: number | null;
  camera: string | null;
  filter: string | null;
}

export interface JobQualityChannel {
  name: string;
  mean: number;
  median: number;
  stdev: number;
  p01: number;
  p50: number;
  p99: number;
  clipped_low_pct: number;
  clipped_high_pct: number;
}

export interface JobQuality {
  dimensions: { width: number; height: number; channels: number; dtype: string };
  channels: JobQualityChannel[];
  background: { estimated_level: number; pct_below_threshold: number; sigma: number };
  color_balance: { r_g_ratio?: number; b_g_ratio?: number; warning?: string | null };
  sharpness: { laplacian_variance: number; fwhm_px: number | null; roundness: number | null; star_count: number | null };
  siril_warnings: string[];
}

export interface GaiaCatalogStatus {
  installed: boolean;
  path: string;
  size_bytes: number;
  linked: boolean;
  download_bytes: number;
  disk_bytes: number;
  free_bytes: number | null;
  source: string;
  install: { phase: 'downloading' | 'unpacking'; done_bytes: number; total_bytes: number } | null;
  error: string | null;
}

export interface JobSummary {
  id: string;
  status: JobStatus;
  template_id: string;
  template_version: number;
  submitted_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  outputs: Record<string, JobOutputRef> | null;
  // Nodes the job runs (a per-night step counts once per night) and how many nights.
  node_total?: number;
  nights?: number;
  // Per-night steps: how many nights each runs (a step for one kind of night has fewer
  // copies than the job has nights).
  node_copies?: Record<string, number>;
  // Only populated when the job was built from catalog session(s).
  capture?: JobCaptureSummary;
  // Only populated by GET /api/jobs/{id}, not the list endpoint.
  template?: Template;
  // Image quality metrics. Present only on completed jobs with image output.
  quality?: JobQuality | null;
}

export type JobEventType =
  | 'job_queued'
  | 'job_started'
  | 'node_started'
  | 'node_progress'
  | 'node_cached'
  | 'node_skipped'
  | 'node_completed'
  | 'node_failed'
  | 'node_warning'
  | 'job_completed'
  | 'job_failed';

export interface JobEvent {
  type: JobEventType;
  timestamp: string;
  node_id?: string;
  fraction?: number;
  message?: string;
  error?: string;
  hash?: string;
  // `kind` is reused: on `node_*` events it's the registry kind (calibrate /
  // seq_stack / ...). On `node_warning` it's the warning category
  // (`fallback` / `partial` / `info` / ...) — same field, two consumers.
  kind?: string;
  // Optional structured details on `node_warning` events. Free-form so the
  // backend can attach counts / paths / temp deltas without the UI needing
  // a per-warning-type schema.
  details?: Record<string, unknown>;
}

export interface NodeWarning {
  kind: string;
  message: string;
  details?: Record<string, unknown>;
}

// ---------------------------------------------------------------------------
// Dark preview
//
// Per-bin breakdown returned by GET /api/sessions/dark-preview for a bundle
// of session IDs. Mirrors what build_from_sessions feeds the calibrate node
// at job-build time — surfaced in the manage-sessions modal so the user
// sees the calibration plan BEFORE submitting a render.
// ---------------------------------------------------------------------------

export interface DarkBinPreview {
  exptime: number;
  gain: number | null;
  binning: number | null;
  temp_bin_c: number | null;
  frame_count: number;
  master_id: number | null;
  master_path: string | null;
  master_name: string | null;
  quality: string;
  delta_c: number | null;
  fallback: boolean;
}

export interface DarkPreviewSummary {
  total_frames: number;
  matched_frames: number;
  unmatched_frames: number;
  fallback_frames: number;
  darks_used: number;
}

export interface DarkPreviewResponse {
  bins: DarkBinPreview[];
  summary: DarkPreviewSummary;
}

export type CalibrationMode = 'auto' | 'explicit' | 'none';
export interface CalibrationSpec {
  mode: CalibrationMode;
  master_ids?: Record<string, number>;
}

// PATCH semantics for the project endpoint: a value of null in the
// overrides map clears the corresponding key (per-node or per-param).
export type OverrideValue = unknown;

export interface SubmitFromSessionRequest {
  session_id: number;
  template_id: string;
  calibration?: CalibrationSpec;
}

// ----- projects ----------------------------------------------------------

export interface HistoryQualitySummary {
  noise: number;
  sharpness: number;
  fwhm_px: number | null;
  integration_s: number | null;
}

export interface ProjectHistoryEntry {
  seq: number;
  job_id: string;
  overrides: Record<string, Record<string, unknown>>;
  label: string | null;
  created_at: string;
  // Discriminator: 'edit' for ordinary override changes, 'swap_sessions'
  // for entries created by the PATCH /sessions endpoint. Older entries
  // predating the column come back as 'edit' by default.
  kind?: string;
  // Free-form blob attached to non-edit kinds. For swap_sessions: carries
  // the new session_ids list, frame count, and integration time at the
  // time of the swap so a future revert / audit can navigate back through
  // it without re-querying the catalog.
  snapshot?: Record<string, unknown> | null;
  // True when this entry's job ended in a `failed` state. Omitted for
  // queued / running / completed entries; the strip uses it to outline
  // failed versions the same way the pipeline marks failed node cards.
  failed?: boolean;
  // Quality snapshot for this history entry. Absent on older entries or
  // jobs that have no image output.
  quality_summary?: HistoryQualitySummary | null;
}

export interface SuggestedAdditions {
  session_ids: number[];
  session_count: number;
  frame_count: number;
  integration_seconds: number;
  // Stable hash of session_ids. The UI keys a 'dismissed' localStorage
  // flag on this token so capturing a new session re-shows the banner
  // even after the user previously dismissed it.
  suggestions_token: string;
  // For a target master with the keeper on: the suggested sessions it adds
  // on its own once their night has settled.
  joining_automatically?: number[];
}

export interface ProjectCapture {
  session_count: number;
  frame_count: number;
  failed_count: number;
  exptime: number | null;
  gain: number | null;
  filter: string | null;
  started_at: string | null;
  ended_at: string | null;
  target_name: string | null;
  target_common_name: string | null;
  // Total useful integration across the project's source sessions.
  integration_seconds: number | null;
  // Total bytes on disk for all source-session frames.
  bytes_on_disk: number;
}

/**
 * Catalog-resolved display info for the project header.
 *
 * Present when every source session points at the same canonical target
 * AND OpenNGC has a friendly common_name for it. The UI promotes `name`
 * (e.g. "Triangulum Galaxy") to the page header and surfaces `canonical`
 * (e.g. "NGC 598") as a muted sub-label.
 *
 * Null for multi-target projects, unresolved targets, or when OpenNGC
 * has no common name; the UI falls back to `project.name` in that case.
 */
export interface ProjectDisplay {
  name: string;
  canonical: string;
}

export interface Project {
  id: string;
  name: string;
  template_id: string;
  template_version: number;
  template: Template;
  base_job: Record<string, unknown>;
  current_seq: number;
  draft_mode: boolean;
  source_session_ids: string[];
  history: ProjectHistoryEntry[];
  current_job_id: string;
  current_overrides: Record<string, Record<string, unknown>>;
  created_at: string;
  updated_at: string;
  // Preview pointer: present when the project's current job has finished
  // and its outputs are still in cache. The UI feeds these to
  // api.previewUrl() to render a row thumbnail.
  preview_hash?: string;
  preview_port?: string;
  // Aggregated capture summary (frames + exposure + filter + dates) for
  // the project's source sessions. Optional for older API responses.
  capture?: ProjectCapture;
  // Pinned cover seq. null/undefined = auto-pick the latest entry with
  // outputs (the v6 default behavior).
  cover_seq?: number | null;
  // User-attached free-text notes. Null when no note has been saved;
  // the UI suppresses the label entirely in that case.
  description: string | null;
  // True once the user has named the project: `name` then wins over `display`.
  named?: boolean;
  // Catalog-resolved display info for the page header. Null for
  // multi-target / unresolved projects; UI falls back to `name`.
  display: ProjectDisplay | null;
  // Inline suggestion payload: orphan sessions on the same canonical
  // target. Null when there are no candidates or when the project is
  // multi-target. The UI renders the suggestion banner off this.
  suggested_additions: SuggestedAdditions | null;
  // Latest version of this project's template available on disk. Equal
  // to template_version when the project is on the latest; greater when
  // a template bump is available to upgrade into.
  latest_template_version?: number;
  // Set when the server keeps this project up to date as a target master.
  master?: { key: string; target_id: number; recipe: string | null } | null;
}

// A row of GET /api/projects: a project without the editor-only fields.
// GET /api/projects/{id} has them.
export type ProjectSummary = Omit<
  Project,
  'template' | 'base_job' | 'current_overrides' | 'history' | 'latest_template_version'
> & {
  // The current version's job failed.
  current_failed: boolean;
  version_count: number;
};

export interface PreviewRef {
  hash: string;
  port: string;
}

export interface MasterAdvice {
  hours: number;
  snr: number | null;
  options: { hours: number; noise_drop: number; snr: number | null }[];
  verdict: 'worth_it' | 'slowing' | 'diminishing';
  headline: string;
  third_h: number;
}

export interface MasterAdviceRow {
  project_id: string;
  name: string;
  target: string;
  common_name: string | null;
  filter: string | null;
  // Panels of the mosaic the plan shoots this master as; 1 otherwise. For a
  // mosaic, advice is per panel and more time goes to every panel.
  panels?: number;
  advice: MasterAdvice;
  plan: {
    // The mosaic's name when the plan shoots this target as a mosaic.
    name: string;
    names: string[];
    mosaic: string | null;
    // Per panel for a mosaic; shot_hours is then the thinnest panel's.
    goal_hours: number | null;
    shot_hours: number;
    remaining_hours: number | null;
    remaining_noise_drop: number | null;
  } | null;
}

export interface MorningMasterUpdate {
  project_id: string;
  name: string;
  seq: number;
  label: string | null;
  status: string;
  after: PreviewRef | null;
  before: PreviewRef | null;
  before_seq: number | null;
  recipe: string | null;
  added_s: number;
  total_s: number;
  noise_drop: number | null;
  advice?: MasterAdvice | null;
}

export interface MorningTarget {
  target_id: number | null;
  name: string;
  common_name: string | null;
  sessions: number[];
  started_at: string;
  frames: number;
  shot_s: number;
  good_s: number;
  rescued_s: number;
  junk_s: number;
  untriaged_s: number;
  kept_s: number;
  scrap_s: number;
  judging_s: number;
  state: 'updated' | 'judging' | 'queued' | 'short' | 'kept' | 'scrap';
  masters: MorningMasterUpdate[];
}

export interface MorningTotals {
  shot_s: number;
  good_s: number;
  rescued_s: number;
  junk_s: number;
  untriaged_s: number;
  kept_s: number;
  scrap_s: number;
}

export interface MorningResponse {
  night: string | null;
  nights: string[];
  targets: MorningTarget[];
  totals?: MorningTotals;
}

export type UpgradeTemplateResponse = Project & {
  new_job_id: string;
  dropped_overrides: string[];
};

export interface CreateProjectFromSessionRequest {
  session_id: number;
  template_id: string;
  name?: string;
  calibration?: CalibrationSpec;
}

export interface CreateProjectFromSessionsRequest {
  session_ids: number[];
  template_id: string;
  name?: string;
  calibration?: CalibrationSpec;
}

export interface PatchProjectRequest {
  overrides?: Record<string, Record<string, unknown> | null> | null;
  draft_mode?: boolean;
  label?: string;
  force?: boolean;
  // Editing session id: patches from one session amend its version while it
  // is the newest (server/projects.py patch).
  session?: string;
  // Free-text notes. Empty string clears; omit to leave unchanged.
  // Updating description does NOT kick the pipeline.
  description?: string | null;
  // Rename the project. Metadata like description: no new job.
  name?: string;
}

/**
 * JSON Schema entry returned by GET /api/templates/{id}/schema. The UI uses
 * this to auto-build per-node param forms with cost-aware affordances.
 */
export interface TemplateNodeSchema {
  node_id: string;
  kind: string;
  variant: string | null;
  // Pydantic v2 JSON Schema; we don't model it deeply, just walk it.
  schema: {
    properties: Record<string, JSONSchemaField>;
    required?: string[];
    title?: string;
    type?: string;
    [k: string]: unknown;
  };
  defaults: Record<string, unknown>;
  template_params: Record<string, unknown>;
  inputs: Record<string, string>;
  // Same as NodeSpec.outputs: port name -> PortType string. Sourced from the
  // registered Node class so the UI can pick a preview port without guessing.
  outputs?: Record<string, string>;
  // Optional id of an upstream node whose `enabled` param must be true
  // for this node to render in the pipeline view. Walks transitively.
  ui_depends_on?: string | null;
  // For a per-night step that only runs for one kind of night: 'broadband' or 'duo'.
  session_kind?: 'broadband' | 'duo' | null;
  // True when this node's FITS output is already display-ready (post-stretch);
  // the preview does not apply autostretch, so it faithfully represents the output.
  preview_display_ready?: boolean;
  // True when this node's preview is intentionally suppressed in the UI: the
  // card renders progress + params without a thumbnail well. Used for the
  // pre-stack sequence ops (convert, calibrate, resample, offset, bg_extract)
  // whose per-frame previews are visually uninformative.
  preview_hidden?: boolean;
}

export interface JSONSchemaField {
  type?: string | string[];
  description?: string;
  default?: unknown;
  minimum?: number;
  maximum?: number;
  exclusiveMinimum?: number;
  exclusiveMaximum?: number;
  enum?: unknown[];
  anyOf?: JSONSchemaField[];
  // The following keys come from Pydantic Field(json_schema_extra=...).
  // hash_precision is informational; ui_hidden / ui_section drive the UI's
  // form rendering (hidden = pipeline plumbing, advanced = collapsed).
  hash_precision?: number;
  ui_hidden?: boolean;
  ui_section?: 'basic' | 'advanced';
  // Conditional visibility: a map of {paramName: expectedValue}. The field
  // is rendered only when every dependency in the map matches the current
  // effective value of that param (overrides ?? defaults). A list value
  // means "any of these"; a scalar means exact match. Useful for showing
  // method-specific knobs (mtf_* only when method=mtf, etc.).
  ui_when?: Record<string, unknown>;
  // Inline warning shown beneath a boolean field when its effective value
  // is true. Used for opt-in toggles whose enablement has a meaningful
  // cost (storage, RAM, runtime), e.g. drizzle.
  ui_warning_when_true?: string;
  [k: string]: unknown;
}

export interface TemplateSchema {
  template_id: string;
  template_version: number;
  nodes: TemplateNodeSchema[];
  outputs: Record<string, string>;
}

// ----- storage -----------------------------------------------------------

export type NasKindId =
  | 'lights'
  | 'failed'
  | 'scope_outputs'
  | 'calibration'
  | 'images'
  | 'db'
  | 'other';

export interface NasKind {
  id: NasKindId;
  label: string;
  bytes: number;
  files: number;
}

/** One walk of the NAS (server/nas_usage.py). */
export interface NasMeasurement {
  root: string;
  measured_at: string;
  seconds: number;
  kinds: NasKind[];
  disk: { total_bytes: number; used_bytes: number; free_bytes: number };
}

export interface NasUsageResponse {
  /** False when no NAS folder is set (Settings, or ASTROLAB_NAS_ROOT). */
  configured: boolean;
  measuring: boolean;
  error: string | null;
  last: NasMeasurement | null;
}

export type LocalKindId = 'captures' | 'results' | 'cache' | 'other' | 'reserved' | 'free';

export interface LocalKind {
  id: LocalKindId;
  label: string;
  bytes: number;
  files: number;
}

/** One walk of the disk the cache lives on (server/local_usage.py). */
export interface LocalMeasurement {
  cache_root: string;
  captures_root: string | null;
  /** False when captures live on another disk; they're then not in the chart. */
  captures_on_disk: boolean;
  measured_at: string;
  seconds: number;
  kinds: LocalKind[];
  disk: { total_bytes: number; used_bytes: number; free_bytes: number };
  /** Free space jobs never use, so the node keeps running. */
  floor_bytes: number;
}

export interface LocalUsageResponse {
  measuring: boolean;
  error: string | null;
  last: LocalMeasurement | null;
}

export interface ProjectStorage {
  project_id: string;
  name: string;
  updated_at: string;
  owned_bytes: number;
  shared_bytes: number;
  entry_count: number;
}

export interface CacheDisk {
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
}

export interface StorageSnapshot {
  total_bytes: number;
  entry_count: number;
  cache_root: string;
  cache_disk: CacheDisk;
  per_project: ProjectStorage[];
}

export interface CleanupResponse {
  evicted_count: number;
  bytes_freed: number;
  bytes_remaining: number;
  over_budget: boolean;
  max_bytes: number;
}

export interface ScopeAutoTarget {
  name: string;
  ra_deg: number;
  dec_deg: number;
  object_type?: string | null;
  filter?: 'vis' | 'astro' | 'duo' | null;
  exposure_s?: number | null;
  gain?: number | null;
  goal_hours?: number | null;
  display_name?: string | null;
  common_name?: string | null;
  // Name of the mosaic this target is a panel of.
  mosaic?: string | null;
}

/** The settings of a plan target that can change; null is automatic. */
export type PlanChanges = Partial<
  Pick<ScopeAutoTarget, 'filter' | 'exposure_s' | 'gain' | 'goal_hours'>
>;

export interface ScopeJob {
  id?: string;
  state: string;
  frames?: number;
  captured?: number;
  failed?: number;
  session?: string | null;
  error?: string | null;
}

export interface ScopeState {
  configured: boolean;
  reachable: boolean;
  url?: string;
  has_token?: boolean;
  service?: { name?: string; vendor?: string; model?: string };
  spec_version?: string;
  capabilities?: string[];
  /** Filters and exposures the connected scope model accepts. */
  capture?: { filters: string[]; exposures: string[] };
  status?: {
    app_connected?: boolean;
    busy_elsewhere?: boolean;
    job?: ScopeJob | null;
    pitch?: number | null;
    rotation?: number | null;
    tele_darks?: number;
    wide_darks?: number;
  };
  error?: string;
  error_code?: string;
  observe?: { state: string; step?: string; target?: string; error?: string | null };
  scheduler?: {
    enabled: boolean;
    state: string;
    target?: string;
    reason?: string;
    // The scheduler's own tally of tonight, for frames the mirror hasn't
    // copied yet. time_on_s is what to show.
    integrated_s?: Record<string, number>;
    // Usable seconds per target: the library's (its own sessions and others
    // covering it, through its filter) plus tonight's frames not copied yet.
    time_on_s?: Record<string, number>;
    // Seconds of the target's own frames the scope rejected and triage didn't rescue.
    rejected_s?: Record<string, number>;
  };
  targets?: ScopeAutoTarget[];
  alert_url_set?: boolean;
  auto_stack?: boolean;
  mirror?: { state: string; files_copied: number; last_ok: number | null; current?: string | null; error?: string | null };
}

export interface SettingsResponse {
  cache_max_bytes: number;
  // Persisted override (null when the server is using the default location).
  cache_root: string | null;
  // What the running process is actually using right now. Differs from
  // cache_root when the user changed the override since the last restart.
  cache_root_active: string;
  // Where the user's raw captures live; null when not yet configured. Used
  // by /api/scan as its scan target. Lives server-side (not localStorage)
  // so it survives across browsers and devices.
  capture_root: string | null;
  // The NAS folder in effect: from Settings ("setting"), ASTROLAB_NAS_ROOT
  // ("environment"), turned off ("off"), or none at all (null).
  nas_root: string | null;
  nas_root_source: 'setting' | 'environment' | 'off' | null;
  nas_reachable: boolean;
  // Observer site for the Tonight planner; all three null until the user
  // sets them. Tonight refuses to compute alt/az without all three.
  site_latitude: number | null;
  site_longitude: number | null;
  site_elevation_m: number | null;
}

// ----- system -----------------------------------------------------------

export interface SystemHost {
  hostname: string;
  os: string;
  kernel: string;
  cpu_model: string;
  cores: number;
  ram_total: number;
  disk_total: number;
  gpu_model: string | null;
  uptime_s: number;
}

export interface SystemCpu {
  percent: number;
  per_core: number[];
  load_avg: [number, number, number];
  temp_c: number | null;
}

export interface SystemMem {
  used: number;
  total: number;
  swap_used: number;
}

export interface SystemDisk {
  mount: string;
  used: number;
  total: number;
  read_bps: number;
  write_bps: number;
  temp_c: number | null;
}

export interface SystemGpu {
  model: string;
  util: number;
  vram_used: number;
  vram_total: number;
  temp_c: number;
}

export interface SystemActiveJob {
  id: string;
  target_name: string | null;
  template_name: string | null;
  // Project that owns this job (the active history entry on a project).
  // Null for ad-hoc submissions that aren't backed by a Project row.
  project_id: string | null;
  project_name: string | null;
  // 1-indexed version, matches the v{N} chips elsewhere in the UI.
  project_version: number | null;
  started_at: string | null;
  // Step-aware [0, 1]: (completed_nodes + current_node_fraction) / total.
  progress: number;
  // The in-flight node, or null when nothing is currently running.
  // `current_step_kind` feeds `nodeDisplayName` to render a human label.
  current_step_id: string | null;
  current_step_kind: string | null;
}

export interface SystemJobs {
  queued: number;
  running: number;
  completed_24h: number;
  failed_24h: number;
  active: SystemActiveJob[];
  // Twelve 30-min buckets, oldest first.
  throughput_6h: number[];
}

export interface SystemSnapshot {
  host: SystemHost;
  cpu: SystemCpu;
  mem: SystemMem;
  disk: SystemDisk;
  gpu: SystemGpu | null;
  jobs: SystemJobs;
  sampled_at: number;
}

// ----- sky atlas: mosaics and coverage -----------------------------------

export interface MosaicRequest {
  name: string;
  ra_deg: number;
  dec_deg: number;
  cols: number;
  rows: number;
  overlap?: number;
  object_type?: string | null;
  common_name?: string | null;
}

// Where one session's frames landed on the sky.
export interface CoverageEntry {
  session_id: number;
  target: string;
  filter: string | null;
  night: string;
  ra_deg: number;
  dec_deg: number;
  width_deg: number;
  height_deg: number;
  usable_s: number;
}

// ----- tonight ----------------------------------------------------------

export interface TonightEntry {
  name: string;
  common_name: string | null;
  object_type: string | null;
  constellation: string | null;
  ra_deg: number;
  dec_deg: number;
  magnitude: number | null;
  messier: string | null;
  size_arcmin: number | null;
  minor_arcmin: number | null;
  // Position angle of the major axis, north through east.
  pa_deg: number | null;
  // Kept seconds of every session whose frames cover the object's centre,
  // whatever target they were shot under (mosaic panels included).
  shot_s: number;
  score: number;
  image_version: string | null;
  alt_now_deg: number;
  az_now_deg: number;
  // ISO 8601 UTC; null when the target doesn't transit during the night.
  transit_utc: string | null;
  hours_above_min_alt: number;
  // Number of capture sessions the user has on this target; 0 = never
  // captured. Joined by canonical name against the user's targets table.
  session_count: number;
  last_session_at: string | null;
  // Altitude samples in degrees, evenly spaced from dusk_utc to dawn_utc
  // at alt_curve_step_min cadence. Null when the night window is
  // degenerate (polar day with no twilight).
  alt_curve_deg: number[] | null;
  // At the same samples, the altitude the target must clear where it is
  // then (houses and trees from the scope's panorama, -90 where unseen).
  // Null without a panorama that has a compass.
  skyline_curve_deg?: number[] | null;
}

export interface TonightResponse {
  at_utc: string;
  site_latitude: number;
  site_longitude: number;
  site_elevation_m: number;
  min_alt_deg: number;
  max_magnitude: number;
  // Twilight window endpoints, both null at sites in 24h daylight.
  dusk_utc: string | null;
  dawn_utc: string | null;
  // Spacing in minutes between consecutive samples in each entry's
  // alt_curve_deg. Constant within a response so the UI reconstructs the
  // time axis as dusk_utc + i * step.
  alt_curve_step_min: number;
  // The panorama scan whose skyline was applied, or null.
  skyline_scan?: string | null;
  entries: TonightEntry[];
}

async function deleteJSON<T>(path: string): Promise<T> {
  const r = await fetch(path, { method: 'DELETE' });
  if (!r.ok) {
    throw new ApiError(r.status, await _readErrorDetail(r));
  }
  return (await r.json()) as T;
}

export type ScopeSkymap = {
  cell_deg: number;
  cells: { clear: number; blocked: number; unknown: number };
};

export type ScopeSkyPatch = {
  good: number;
  failed: number;
  nights: string[];
  verdict: 'clear' | 'blocked' | 'unknown';
};

/** How the last stitch went, from pano.json. */
export type ScopePanoResult = {
  tiles: number;
  used: number;
  blank: string[];
  pairs: number;
  matches: number;
  median_px: number;
  rms_px: number;
  focal_px: number;
  level: string;
  compass: boolean;
  alt_top: number;
  alt_bottom: number;
  width: number;
  height: number;
};

export type ScopePano = {
  state: 'idle' | 'running' | 'done' | 'failed';
  id?: string;
  step?: string | null;
  done?: number;
  total?: number;
  failed?: number;
  error?: string;
  rotation_limits?: [number, number];
  result?: ScopePanoResult | null;
  /** Changes whenever pano.jpg is written again. */
  image_version?: number;
};

/** Walking the tele along the skyline: point done of total, and where it is now. */
export type ScopeTrace = {
  state: 'idle' | 'running' | 'done' | 'stopped' | 'failed';
  done?: number;
  total?: number;
  az?: number;
  alt?: number;
  error?: string;
};

/** What blocks the sky: altitude per step of azimuth (north 0, east 90), null where unseen. */
export type ScopeHorizon = {
  step_deg: number;
  alt: (number | null)[];
  compass: boolean;
  scan: string;
};

export type ScopeCompass = {
  state: string;
  step?: string;
  done?: number;
  total?: number;
  failed?: number;
  error?: string | null;
};

export type ScopeControl = {
  state: string;
  action?: string;
  label?: string;
  error?: string | null;
};

export type ScopeControlAction = 'prepare' | 'calibrate' | 'focus' | 'close';

export const api = {
  listTargets: () => getJSON<TargetSummary[]>('/api/targets'),
  getTarget: (id: number) => getJSON<TargetDetail>(`/api/targets/${id}`),
  getSession: (id: number) => getJSON<SessionSummary>(`/api/sessions/${id}`),
  getDarkPreview: (sessionIds: number[]) => {
    const qs = sessionIds.map((id) => `session_id=${id}`).join('&');
    return getJSON<DarkPreviewResponse>(`/api/sessions/dark-preview${qs ? `?${qs}` : ''}`);
  },
  patchSession: (id: number, req: SessionPatchRequest) =>
    patchJSON<SessionPatchResponse>(`/api/sessions/${id}`, req),
  getSessionReassignCandidates: (id: number) =>
    getJSON<ReassignCandidatesResponse>(
      `/api/sessions/${id}/reassign_candidates`
    ),
  scan: (root: string) =>
    postJSON<ScanStartResponse>('/api/scan', { root }),
  scanStatus: () => getJSON<ScanStatusResponse>('/api/scan/status'),
  listJobs: () => getJSON<JobSummary[]>('/api/jobs'),
  getJob: (id: string) => getJSON<JobSummary>(`/api/jobs/${id}`),
  getJobEvents: (id: string) => getJSON<JobEvent[]>(`/api/jobs/${id}/events`),
  listTemplates: () => getJSON<Template[]>('/api/templates'),
  getTemplateSchema: (id: string) =>
    getJSON<TemplateSchema>(`/api/templates/${id}/schema`),
  submitFromSession: (req: SubmitFromSessionRequest) =>
    postJSON<{ job_id: string }>('/api/jobs/from_session', req),
  rerunJob: (id: string) =>
    postJSON<{ job_id: string }>(`/api/jobs/${id}/rerun`, {}),
  listProjects: () => getJSON<ProjectSummary[]>('/api/projects'),
  getMasterAdvice: (needsTime = false) =>
    getJSON<MasterAdviceRow[]>(`/api/target-masters/advice${needsTime ? '?needs_time=true' : ''}`),
  queueMoreData: (projectId: string, hours: number) =>
    postJSON<{ target: Record<string, unknown>; advice: MasterAdviceRow }>(
      `/api/target-masters/${projectId}/more`, { hours }),
  getMorning: (night?: string) =>
    getJSON<MorningResponse>(`/api/morning${night ? `?night=${encodeURIComponent(night)}` : ''}`),
  getProject: (id: string) => getJSON<Project>(`/api/projects/${id}`),
  createProjectFromSession: (req: CreateProjectFromSessionRequest) =>
    postJSON<Project>('/api/projects/from_session', req),
  createProjectFromSessions: (req: CreateProjectFromSessionsRequest) =>
    postJSON<Project>('/api/projects/from_sessions', req),
  patchProject: (id: string, req: PatchProjectRequest) =>
    patchJSON<Project>(`/api/projects/${id}`, req),
  /** The finishing steps with these overrides on a small copy, as a JPEG
   *  (server/quick_preview.py). 409 when nothing is rendered far enough. */
  quickPreview: async (
    id: string,
    overrides: Record<string, Record<string, unknown>>,
    maxEdge: number,
    signal?: AbortSignal,
    region?: [number, number, number, number]
  ): Promise<Blob> => {
    const r = await fetch(`/api/projects/${id}/quick-preview`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ overrides, max_edge: maxEdge, ...(region ? { region } : {}) }),
      signal
    });
    if (!r.ok) throw new ApiError(r.status, await _readErrorDetail(r));
    return r.blob();
  },
  revertProject: (id: string, seq: number) =>
    postJSON<Project>(`/api/projects/${id}/revert/${seq}`, {}),
  upgradeProjectTemplate: (id: string) =>
    postJSON<UpgradeTemplateResponse>(
      `/api/projects/${id}/upgrade_template`,
      {}
    ),
  setProjectCover: (id: string, seq: number | null) =>
    putJSON<Project>(`/api/projects/${id}/cover`, { seq }),
  deleteProject: (id: string) =>
    deleteJSON<{ evicted_count: number; bytes_freed: number }>(
      `/api/projects/${id}`
    ),
  purgeProjectCache: (id: string, keepOutputs = false) =>
    deleteJSON<{ evicted_count: number; bytes_freed: number }>(
      `/api/projects/${id}/cache?keep_outputs=${keepOutputs}`
    ),
  /** Preview the eviction the matching DELETE /cache would perform.
   * Used by the Manage Sessions modal's live diff. */
  projectCacheDryRun: (id: string, keepOutputs = false) =>
    getJSON<{ evicted_count: number; bytes_to_free: number }>(
      `/api/projects/${id}/cache?keep_outputs=${keepOutputs}`
    ),
  getProjectSuggestions: (id: string) =>
    getJSON<SuggestedAdditions>(`/api/projects/${id}/suggestions`),
  /** Replace the project's source-session set. Returns the updated
   * project plus what the cache nuke freed. */
  patchProjectSessions: (
    id: string,
    req: { session_ids: number[]; auto_render?: boolean }
  ) =>
    patchJSON<
      Project & {
        evicted_count: number;
        evicted_bytes: number;
        new_job_id: string | null;
      }
    >(`/api/projects/${id}/sessions`, req),
  getStorage: () => getJSON<StorageSnapshot>('/api/storage'),
  getGaiaCatalog: () => getJSON<GaiaCatalogStatus>('/api/settings/gaia'),
  installGaiaCatalog: () => postJSON<GaiaCatalogStatus>('/api/settings/gaia/install', {}),
  cancelGaiaInstall: () => postJSON<GaiaCatalogStatus>('/api/settings/gaia/cancel', {}),
  removeGaiaCatalog: () => deleteJSON<GaiaCatalogStatus>('/api/settings/gaia'),
  getNasUsage: () => getJSON<NasUsageResponse>('/api/storage/nas'),
  refreshNasUsage: () =>
    postJSON<NasUsageResponse & { started: boolean }>('/api/storage/nas/refresh', {}),
  getLocalUsage: () => getJSON<LocalUsageResponse>('/api/storage/local'),
  refreshLocalUsage: () =>
    postJSON<LocalUsageResponse & { started: boolean }>('/api/storage/local/refresh', {}),
  storageCleanup: (max_bytes?: number) =>
    postJSON<CleanupResponse>('/api/storage/cleanup', max_bytes !== undefined ? { max_bytes } : {}),
  getSettings: () => getJSON<SettingsResponse>('/api/settings'),
  patchSettings: (req: {
    cache_max_bytes?: number;
    cache_root?: string;
    capture_root?: string;
    nas_root?: string;
    site_latitude?: number | null;
    site_longitude?: number | null;
    site_elevation_m?: number | null;
  }) => patchJSON<SettingsResponse>('/api/settings', req),
  observe: (req: {
    name: string;
    ra_deg: number;
    dec_deg: number;
    frames?: number;
    object_type?: string | null;
  }) =>
    postJSON<{ target: string }>('/api/scope/observe', req),
  setScopeAuto: (req: { enabled: boolean; targets?: ScopeAutoTarget[]; auto_stack?: boolean }) =>
    putJSON<{ targets: ScopeAutoTarget[] }>('/api/scope/auto', req),
  addPlanTarget: (target: ScopeAutoTarget) =>
    postJSON<{ targets: ScopeAutoTarget[] }>('/api/scope/plan', target),
  /** Change settings of the named targets only, so edits made elsewhere survive. */
  patchPlanTargets: (names: string[], changes: PlanChanges) =>
    patchJSON<{ targets: ScopeAutoTarget[] }>('/api/scope/plan', { names, changes }),
  removePlanTargets: (names: string[]) =>
    deleteJSON<{ targets: ScopeAutoTarget[] }>(
      `/api/scope/plan?${new URLSearchParams(names.map((n) => ['name', n]))}`
    ),
  setScopeAlerts: (url: string) => putJSON<{ alert_url_set: boolean }>('/api/scope/alerts', { url }),
  stopScope: () => postJSON<{ message: string }>('/api/scope/stop', {}),
  startScopePano: (teleCovered = false) =>
    postJSON<{ id: string }>(`/api/scope/pano?tele_covered=${teleCovered}`, {}),
  runScopeControl: (action: ScopeControlAction) =>
    postJSON<ScopeControl>('/api/scope/control', { action }),
  getScopeControl: () => getJSON<ScopeControl>('/api/scope/control'),
  startScopeCompass: () => postJSON<ScopeCompass>('/api/scope/compass', {}),
  getScopeCompass: () => getJSON<ScopeCompass>('/api/scope/compass'),
  getScopeSkymap: () => getJSON<ScopeSkymap>('/api/scope/skymap'),
  getScopePano: () => getJSON<ScopePano>('/api/scope/pano'),
  restitchScopePano: () => postJSON<{ id: string }>('/api/scope/pano/stitch', {}),
  detectScopePanoSky: () => postJSON<{ horizon: ScopeHorizon }>('/api/scope/pano/sky/detect', {}),
  /** Hand fixes to the sky mask, as a PNG whose pixels are 0 none, 1 sky, 2 not sky. */
  putScopePanoSky: async (png: Blob) => {
    const r = await fetch('/api/scope/pano/sky', { method: 'PUT', body: png, headers: { 'Content-Type': 'image/png' } });
    if (!r.ok) throw new ApiError(r.status, await _readErrorDetail(r));
    return (await r.json()) as { horizon: ScopeHorizon };
  },
  startScopeTrace: (teleCovered = false) =>
    postJSON<{ points: number }>(`/api/scope/pano/trace?tele_covered=${teleCovered}`, {}),
  getScopeTrace: () => getJSON<ScopeTrace>('/api/scope/pano/trace'),
  stopScopeTrace: () => postJSON<ScopeTrace>('/api/scope/pano/trace/stop', {}),
  getScopeHorizon: (compassOnly = true) =>
    getJSON<ScopeHorizon>(`/api/scope/horizon?compass_only=${compassOnly}`),
  getScopeSkymapPatches: () =>
    getJSON<ScopeSkymap & { patches: Record<string, ScopeSkyPatch> }>('/api/scope/skymap'),
  getScopeWeather: () =>
    getJSON<{ max_cloud_pct: number; mean_cloud_pct: number; precip_mm: number; snow_cm: number; warn: boolean; reason: string | null }>('/api/scope/weather'),
  getScope: () => getJSON<ScopeState>('/api/scope'),
  putScopeMosaic: (req: MosaicRequest) =>
    putJSON<{ targets: ScopeAutoTarget[] }>('/api/scope/mosaic', req),
  deleteScopeMosaic: (name: string) =>
    deleteJSON<{ targets: ScopeAutoTarget[]; removed: number }>(
      `/api/scope/mosaic?name=${encodeURIComponent(name)}`,
    ),
  getSkyCoverage: () => getJSON<CoverageEntry[]>('/api/sky/coverage'),
  putScope: (req: { url: string; token?: string }) => putJSON<ScopeState>('/api/scope', req),
  getSystem: () => getJSON<SystemSnapshot>('/api/system'),
  tonightThumbUrl: (name: string, version: string | null) =>
    `/api/tonight/thumb?name=${encodeURIComponent(name)}` +
    (version ? `&v=${encodeURIComponent(version)}` : ''),
  uploadTonightImage: async (name: string, file: File) => {
    const r = await fetch(`/api/tonight/image?name=${encodeURIComponent(name)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: file,
    });
    if (!r.ok) throw new ApiError(r.status, await _readErrorDetail(r));
  },
  deleteTonightImage: (name: string) =>
    deleteJSON<{ target: string }>(`/api/tonight/image?name=${encodeURIComponent(name)}`),
  getTonight: (params?: {
    at?: string;
    min_alt?: number;
    max_mag?: number;
    all_sky?: boolean;
  }) => {
    const qs = new URLSearchParams();
    if (params?.all_sky) qs.set('all_sky', 'true');
    if (params?.at) qs.set('at', params.at);
    if (params?.min_alt !== undefined) qs.set('min_alt', String(params.min_alt));
    if (params?.max_mag !== undefined) qs.set('max_mag', String(params.max_mag));
    const tail = qs.toString();
    return getJSON<TonightResponse>(`/api/tonight${tail ? `?${tail}` : ''}`);
  },
  /**
   * Open a WebSocket for live event streaming. The server replays buffered
   * history and then closes when the job hits a terminal state.
   */
  subscribeJobEvents(id: string, onEvent: (ev: JobEvent) => void): WebSocket {
    const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${wsProto}//${window.location.host}/api/jobs/${id}/events`);
    ws.onmessage = (m) => {
      try {
        onEvent(JSON.parse(m.data));
      } catch (err) {
        console.error('bad event payload', err);
      }
    };
    return ws;
  },
  /** Where the crop params put the box on this canvas (see CropEditor). */
  framing(nodeHash: string, port: string, params: Record<string, unknown>): Promise<FramingInfo> {
    return postJSON(`/api/framing/${nodeHash}/${encodeURIComponent(port)}`, { params });
  },
  /** The crop params to store for a box drawn on this canvas (on the sky when solved). */
  framingParams(nodeHash: string, port: string, box: FramingBox): Promise<Record<string, number>> {
    return postJSON(`/api/framing/${nodeHash}/${encodeURIComponent(port)}/box`, box);
  },
  previewUrl(nodeHash: string, port: string): string {
    return `/api/preview/${nodeHash}/${encodeURIComponent(port)}?v=${PREVIEW_CACHE_KEY}`;
  },
  // The same picture as a JPEG, about a fifth of the size: for the
  // Projects and Library cards, which show one per card.
  previewThumbUrl(nodeHash: string, port: string): string {
    return `/api/preview/${nodeHash}/${encodeURIComponent(port)}?v=${PREVIEW_CACHE_KEY}&fmt=jpg`;
  },
  previewUrlStretched(nodeHash: string, port: string): string {
    // Like previewUrl but passes force_stretch=1 so the server ignores the
    // output manifest's display_ready flag. Used by the crop editor: the
    // upstream of the crop node may be graxpert (which marks its output as
    // display-ready linear data), which the regular preview endpoint would
    // serve unmodified -- near-black for linear astrophoto data.
    return `/api/preview/${nodeHash}/${encodeURIComponent(port)}?v=${PREVIEW_CACHE_KEY}&force_stretch=1`;
  },
  outputUrl(nodeHash: string, port: string): string {
    // Full-resolution artifact. PNG outputs are served as-is from the cache
    // (no thumbnail re-encode); FITS gets autostretched at full res and
    // cached. Use this for the "Open full" affordance on terminal nodes;
    // the in-page tiles still use previewUrl().
    return `/api/output/${nodeHash}/${encodeURIComponent(port)}?v=${PREVIEW_CACHE_KEY}`;
  }
};
