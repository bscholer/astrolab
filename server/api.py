"""FastAPI application for the astrolab control plane.

Endpoints:
- GET  /api/health                       liveness ping
- GET  /api/targets                      target list with frame counts
- GET  /api/targets/{id}                 target detail: sessions + calibration
- GET  /api/sessions/{id}                session detail: frames summary + cal
- PATCH /api/sessions/{id}               reassign a session to another target
- GET  /api/sessions/{id}/reassign_candidates  nearby targets + catalog suggestions
- POST /api/scan                         trigger a rescan (synchronous)
- GET  /api/masters                      indexed calibration masters
- POST /api/jobs                         submit a Template+Job to run
- POST /api/nodes/{kind}/run             run a single node in isolation (QA / param sweep)
- GET  /api/jobs                         list known jobs
- GET  /api/jobs/{id}                    job detail (status, outputs, error)
- GET  /api/jobs/{id}/events             buffered events as JSON list
- WS   /api/jobs/{id}/events             live event stream (after replay)
- POST /api/projects                     create a project from Template+Job
- POST /api/projects/from_session        create a project from a catalog session
- GET  /api/projects                     list projects (newest first)
- GET  /api/projects/{id}                project detail (state + history)
- PATCH /api/projects/{id}               apply param overrides / draft toggle
- POST /api/projects/{id}/revert/{seq}   move history pointer
- DELETE /api/projects/{id}              delete project + owned cache
- DELETE /api/projects/{id}/cache        purge owned cache (keep_outputs?)
- GET  /api/storage                      cache size + per-project breakdown
- GET  /api/system                       host telemetry (CPU/mem/disk/GPU + jobs)
- POST /api/storage/cleanup              run eviction sweep
- GET  /api/nodes                        node catalog (kinds, params, agent_hints)
- GET  /api/settings                     read system settings
- PATCH /api/settings                    update settings (cache_max_bytes)

Phase 2 keeps job state in memory; persistence + worker scaling come later.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import cv2
import numpy as np
from fastapi import (
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

import nodes.basic  # noqa: F401  registers nodes for job execution
import server.catalog.adapters  # noqa: F401  registers ingest adapters
import server.mcp_tools  # noqa: F401  registers MCP tools
import server.scan_state as scan_state
import server.sky as sky
from server import (
    coverage,
    pano_sky,
    quick_preview,
    scope_live,
    scope_plan,
    sky_thumbs,
    telemetry,
    weather,
)
from server.archive import archived_names
from server.capture_loop import advise, measure_cached, needs_more_time, noise_drop, queue_more
from server.catalog import showpieces
from server.catalog.common_names import lookup as lookup_common_name
from server.catalog.db import default_db_path, keep_open, open_db
from server.catalog.fits_reader import normalize_target
from server.catalog.matching import match_bundle_darks
from server.catalog.openngc import CatalogEntry
from server.catalog.openngc import all_entries as openngc_all_entries
from server.catalog.openngc import enrich as openngc_enrich
from server.catalog.openngc import warm as openngc_warm
from server.catalog.scanner import resolve_target as resolve_target_row
from server.catalog.scanner import scan as run_scan
from server.catalog.sky_match import (
    nearby_matches,
    suggest_tolerance_deg,
    target_centroid,
    target_envelope,
)
from server.catalog.triage import live_rescue_share
from server.curator import Curator, purged_names
from server.demo import DEMO_WEATHER, ReadOnlyDemoMiddleware, is_demo, look, showcase
from server.endpoints import (
    StatusHint,
    ToolAnnotations,
    http_endpoint,
    mcp_tool,
    mount_endpoints,
)
from server.gaia import ensure_link as ensure_gaia_link
from server.gaia import gaia
from server.job_builder import (
    CalibrationMissing,
    IncompatibleSessions,
    JobBuildError,
    SessionNotFound,
    TooFewFrames,
    build_from_session,
    build_from_sessions,
    canon_instrument,
)
from server.jobs import JobManager
from server.local_usage import LocalUsage
from server.masters import MasterKeeper, master_projects, stackable_session_ids, will_join
from server.metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from server.metrics import render_metrics
from server.models import CalibrationSpec, Job, Template
from server.morning import morning
from server.nas_backup import SETTING_NAS_ROOT, NasBackup, nas_root
from server.nas_usage import NasUsage
from server.paths import astrolab_home
from server.preview import PreviewError, jpeg_copy, render_output, render_preview
from server.projects import ProjectManager, ProjectNotFound
from server.quality import (
    compute_quality_for_record,
)
from server.registry import _REGISTRY, all_kinds
from server.registry import lookup as registry_lookup
from server.scope_alerts import make_notifier
from server.scope_cleanup import Cleaner
from server.scope_compass import CompassRefused, CompassRun
from server.scope_control import ACTIONS as CONTROL_ACTIONS
from server.scope_control import ControlBusy, ScopeControl
from server.scope_mirror import Mirror
from server.scope_observe import ObserveBusy, Observer
from server.scope_pano import PanoRefused, PanoScanner
from server.scope_plan import Candidate, capture_options, capture_settings, service_info
from server.scope_preview import stack_preview
from server.scope_scheduler import Scheduler
from server.scope_service import ScopeServiceClient, ScopeServiceError
from server.scope_skymap import SkyMap, skymap_svg
from server.scope_skymap import verdict as skymap_verdict
from server.scope_trace import HorizonTrace, TraceRefused
from server.storage import (
    MIN_CACHE_MAX_BYTES,
    SETTING_CACHE_MAX_BYTES,
    SETTING_CACHE_ROOT_OVERRIDE,
    SETTING_CAPTURE_ROOT,
    SETTING_LAST_SCAN,
    SETTING_LOCAL_USAGE,
    SETTING_NAS_USAGE,
    SETTING_SCOPE_ALERT_URL,
    SETTING_SCOPE_AUTO,
    SETTING_SCOPE_AUTO_STACK,
    SETTING_SCOPE_MIRROR_BASELINE,
    SETTING_SCOPE_POINTING,
    SETTING_SCOPE_PROGRESS,
    SETTING_SCOPE_SKYMAP,
    SETTING_SCOPE_TARGETS,
    SETTING_SCOPE_TOKEN,
    SETTING_SCOPE_URL,
    SETTING_SCRAP_PURGE,
    SETTING_SITE_ELEVATION_M,
    SETTING_SITE_LATITUDE,
    SETTING_SITE_LONGITUDE,
    default_cache_max_bytes_for,
    delete_project,
    get_setting,
    purge_project_cache,
    run_cleanup,
    set_setting,
    system_storage,
)
from server.system_metrics import collect_system_metrics
from server.templates import TemplateNotFound, list_templates, load_template

logging.basicConfig(
    level=os.environ.get("ASTROLAB_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("astrolab.api")

job_manager = JobManager()
project_manager = ProjectManager(job_manager)


from contextlib import asynccontextmanager  # noqa: E402  (used by app() below)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # One idle connection for the process: see keep_open().
    try:
        keep_open(job_manager.db_path)
    except Exception:  # pragma: no cover
        log.exception("could not hold the catalog open")
    # Pull persisted jobs and projects into memory so the UI lists them
    # and detail pages can replay events even after a server restart.
    try:
        job_manager.rehydrate()
    except Exception:  # pragma: no cover  (defensive: server starts even if DB is wedged)
        log.exception("job rehydrate failed; continuing with empty state")
    try:
        project_manager.rehydrate()
    except Exception:  # pragma: no cover
        log.exception("project rehydrate failed; continuing with empty state")
    if is_demo():
        # Read-only demo: no scope, NAS, scheduler or network workers, only the warm-up.
        threading.Thread(target=_warm_caches, name="warm-caches", daemon=True).start()
        yield
        job_manager.shutdown(wait=False)
        return
    _bootstrap_capture_root()
    _bootstrap_scope_settings()
    if os.environ.get("ASTROLAB_SCOPE_MIRROR", "1") == "1":
        scope_mirror.start()
        scope_scheduler.enabled = bool(
            get_setting(SETTING_SCOPE_AUTO, False, db_path=job_manager.db_path)
        )
        scope_scheduler.start()
        master_keeper.start()
        scope_cleaner.start()
    curator.start()
    nas_backup.start()
    nas_usage.start()
    ensure_gaia_link()
    local_usage.start()
    threading.Thread(target=_warm_caches, name="warm-caches", daemon=True).start()
    yield
    job_manager.shutdown(wait=False)


def _warm_caches() -> None:
    """Load the lookups the list pages need in the background at startup,
    so the first visit after a restart or dev push isn't the one that pays
    for them."""
    try:
        openngc_warm()
        list_templates()
    except Exception:  # pragma: no cover
        log.exception("warming caches failed; they load on first use instead")


def _make_progress_callback() -> Any:
    """Return a progress callback that forwards updates to scan_state."""

    def _cb(seen: int, _total: int, path: str) -> None:
        scan_state.update(seen, path)

    return _cb


def _bootstrap_scope_settings() -> None:
    """Seed the scope URL and site from the environment on a fresh database.

    ASTROLAB_SCOPE_URL_DEFAULT is the scope service, such as a fake scope in staging.
    ASTROLAB_SITE_DEFAULT is "lat,lon" or "lat,lon,elevation_m". A value already saved,
    such as one set in Settings, always wins.
    """
    url = os.environ.get("ASTROLAB_SCOPE_URL_DEFAULT", "").strip()
    if url and not get_setting(SETTING_SCOPE_URL, None, db_path=job_manager.db_path):
        set_setting(SETTING_SCOPE_URL, url, db_path=job_manager.db_path)
        log.info("seeded the scope URL from ASTROLAB_SCOPE_URL_DEFAULT: %s", url)
    site = os.environ.get("ASTROLAB_SITE_DEFAULT", "").strip()
    if site and get_setting(SETTING_SITE_LATITUDE, None, db_path=job_manager.db_path) is None:
        try:
            parts = [float(p) for p in site.split(",")]
            lat, lon, elev = (parts + [0.0])[:3]
        except ValueError:
            log.warning("ASTROLAB_SITE_DEFAULT=%r is not lat,lon[,elevation_m]", site)
            return
        set_setting(SETTING_SITE_LATITUDE, lat, db_path=job_manager.db_path)
        set_setting(SETTING_SITE_LONGITUDE, lon, db_path=job_manager.db_path)
        set_setting(SETTING_SITE_ELEVATION_M, elev, db_path=job_manager.db_path)
        log.info("seeded the site from ASTROLAB_SITE_DEFAULT: %s", site)


def _bootstrap_capture_root() -> None:
    """First-run convenience for the Docker image: if no capture root has
    been configured and `ASTROLAB_CAPTURE_ROOT_DEFAULT` points at a real,
    readable directory, seed the setting and kick off an initial scan in
    a background thread.

    Set by the Dockerfile to `/captures` so a user who follows the README
    quick start (`-v ~/Pictures/Siril:/captures:ro`) gets their library
    populated without having to click into Settings first."""
    default = os.environ.get("ASTROLAB_CAPTURE_ROOT_DEFAULT", "").strip()
    if not default:
        return
    existing = get_setting(SETTING_CAPTURE_ROOT, None, db_path=job_manager.db_path)
    if existing:
        return
    root = Path(default)
    if not (root.is_absolute() and root.is_dir() and os.access(root, os.R_OK)):
        log.info("ASTROLAB_CAPTURE_ROOT_DEFAULT=%s is not a readable directory; skipping", root)
        return
    set_setting(SETTING_CAPTURE_ROOT, str(root), db_path=job_manager.db_path)
    log.info("seeded capture_root from ASTROLAB_CAPTURE_ROOT_DEFAULT: %s", root)

    if not scan_state.start():
        log.info("first-run scan skipped: a scan is already running")
        return
    log.info("first-run scan: %s", root)
    _launch_scan(root)


telemetry.setup("astrolab")
app = FastAPI(title="astrolab", version="0.1.0", lifespan=lifespan)
telemetry.instrument_app(app)
if is_demo():
    app.add_middleware(ReadOnlyDemoMiddleware)

# Phase 1 dev: SvelteKit dev server runs on a different port. Allow it through
# CORS. Tighten or drop once the static build is mounted under the same origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["*"],
    allow_credentials=False,
)


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    with open_db() as conn:
        yield conn


def db_dep() -> Iterator[sqlite3.Connection]:
    with _db() as conn:
        yield conn


DBDep = Annotated[sqlite3.Connection, Depends(db_dep)]


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class SkyInfo(BaseModel):
    """Sub-payload bundled into target responses when we recognize the
    catalog id. Pulled from the OpenNGC vendored CSVs at boot time;
    units are decimal degrees (J2000), V-band magnitude preferred."""

    model_config = ConfigDict(extra="forbid")

    ra_deg: float | None = None
    dec_deg: float | None = None
    magnitude: float | None = None
    constellation: str | None = None
    object_type: str | None = None


def _resolve_target_meta(name: str) -> tuple[str | None, SkyInfo | None]:
    """Look the target's catalog id up in OpenNGC. Falls back to the
    curated common_names.json for any custom entries OpenNGC doesn't
    cover. Returns (common_name, sky_info)."""
    entry = openngc_enrich(name)
    if entry is not None:
        sky = SkyInfo(
            ra_deg=entry.ra_deg,
            dec_deg=entry.dec_deg,
            magnitude=entry.magnitude,
            constellation=entry.constellation,
            object_type=entry.object_type,
        )
        # If OpenNGC has no friendly name for this row, fall back to the
        # curated table (e.g. local nicknames or names we patched in).
        return entry.common_name or lookup_common_name(name), sky
    return lookup_common_name(name), None


class ResolvedAs(BaseModel):
    """Catalog resolution for a target.

    Only present on responses when the source is 'position'. Name-resolved
    targets ('source' == 'name' internally) deliberately surface as
    `resolved_as = None` so the UI doesn't render a redundant caption
    next to a name the user already typed in the obvious form
    (i.e. "M 31" -> "NGC 224" is implicit and the library should read
    quietly).
    """

    model_config = ConfigDict(extra="forbid")

    canonical: str
    common_name: str | None = None
    object_type: str | None = None
    separation_arcmin: float | None = None
    source: Literal["position"]


class TargetSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    common_name: str | None = None
    sky: SkyInfo | None = None
    resolved_as: ResolvedAs | None = None
    session_count: int
    frame_count: int
    failed_count: int
    last_session_at: str | None = None
    # Useful integration time across all the target's sessions:
    # sum((frame_count - failed_count) * exptime). Null when no session
    # has both a frame count and an exposure time on file.
    integration_seconds: float | None = None
    # Total bytes the target's frames occupy on disk. Computed from the
    # frames table's `size` column, joined via session_frames so we don't
    # double-count when frames are shared across sessions.
    bytes_on_disk: int = 0
    mosaic: str | None = None
    """For a mosaic panel ('IC 1805 panel 3 of 4'), the mosaic's name."""
    panel: int | None = None
    """For a mosaic panel, its number in the grid."""


class CalibrationStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    quality: str
    master_id: int | None = None
    reason: str | None = None
    """Matcher's explanation, surfaced to the UI so users see why a session
    has no calibration before they try to Run it. Sourced from
    calibration_matches.details (JSON blob); we extract the 'reason' key when
    present and ignore the rest."""


class SessionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    target_name: str | None = None
    instrument: str | None = None
    camera: str | None = None
    filter: str | None = None
    exptime: float | None = None
    gain: int | None = None
    binning: int | None = None
    started_at: str | None = None
    ended_at: str | None = None
    frame_count: int
    failed_count: int
    # Useful integration time = (frame_count - failed_count) * exptime.
    # Null when exptime isn't known.
    integration_seconds: float | None = None
    # SUM(frames.size) for frames linked to this session via session_frames.
    bytes_on_disk: int = 0
    calibration: list[CalibrationStatus]
    # User-attached free-text notes. None when no note has been saved.
    description: str | None = None


class TargetDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    common_name: str | None = None
    sky: SkyInfo | None = None
    resolved_as: ResolvedAs | None = None
    sessions: list[SessionSummary]
    mosaic: str | None = None
    panel: int | None = None


class MasterRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    kind: str
    instrument: str | None
    camera: str | None
    filter: str | None
    exptime: float | None
    gain: int | None
    binning: int | None
    ccd_temp: float | None
    stack_count: int | None
    source: str | None
    path: str


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str


class ScanResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    discovered: int
    inserted: int
    updated: int
    removed: int
    skipped_unchanged: int
    skipped_unknown: int
    failed: int
    masters_inserted: int
    masters_updated: int
    masters_removed: int
    masters_skipped: int
    scope_breakdown: dict[str, int]
    """Frames ingested per detected scope_id. Only Dwarf 3 is validated
    end-to-end through processing today; the UI uses this to warn when
    captures from another scope land in the library."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolved_as_from_row(row: sqlite3.Row) -> ResolvedAs | None:
    """Build the public ResolvedAs payload from a `targets` row.

    Returns None when the target's resolution came from its name
    (source='name') OR when there's no resolution at all. Name-resolved
    targets deliberately surface as None so the library doesn't paint a
    caption next to a name that already conveys the catalog mapping.
    """
    source = row["resolved_source"]
    if source != "position":
        # 'name' and unresolved both surface as None: we don't want
        # the UI showing a caption for the redundant case.
        return None
    canonical = row["resolved_canonical"]
    if not canonical:
        return None
    entry = openngc_enrich(canonical)
    sep = row["resolved_separation_arcmin"]
    return ResolvedAs(
        canonical=canonical,
        common_name=entry.common_name if entry is not None else None,
        object_type=entry.object_type if entry is not None else None,
        separation_arcmin=float(sep) if sep is not None else None,
        source="position",
    )


def _calibration_for_session(conn: sqlite3.Connection, session_id: int) -> list[CalibrationStatus]:
    rows = conn.execute(
        "SELECT kind, master_id, match_quality, details FROM calibration_matches "
        "WHERE session_id = ? ORDER BY kind",
        (session_id,),
    ).fetchall()
    out: list[CalibrationStatus] = []
    for r in rows:
        reason: str | None = None
        if r["details"]:
            try:
                import json as _json

                payload = _json.loads(r["details"])
                if isinstance(payload, dict):
                    reason = payload.get("reason") or None
            except (ValueError, TypeError):
                pass
        out.append(
            CalibrationStatus(
                kind=r["kind"],
                quality=r["match_quality"],
                master_id=r["master_id"],
                reason=reason,
            )
        )
    return out


def _row_to_session_summary(
    conn: sqlite3.Connection, row: sqlite3.Row, target_name: str | None
) -> SessionSummary:
    # Bytes are the on-disk size of all frames linked to this session via
    # session_frames. Cheap one-row scalar; the session list pages don't
    # fan out wide enough for this to be a problem (typical user has
    # dozens of sessions, not thousands).
    size_row = conn.execute(
        """
        SELECT IFNULL(SUM(f.size), 0) AS bytes
        FROM frames f
        JOIN session_frames sf ON sf.frame_id = f.id
        WHERE sf.session_id = ?
        """,
        (row["id"],),
    ).fetchone()
    bytes_on_disk = int(size_row["bytes"] if size_row else 0)
    frame_count = row["frame_count"] or 0
    failed_count = row["failed_count"] or 0
    exptime = row["exptime"]
    integration: float | None = None
    if exptime is not None:
        usable = max(0, frame_count - failed_count)
        integration = float(exptime) * usable if usable > 0 else None
    # `description` is post-migration; row may predate v10 and not carry
    # the column at all. Guard with row.keys() membership so old rows
    # surface as the "no note" None default.
    description: str | None = (
        row["description"]
        if "description" in row.keys()  # noqa: SIM118
        else None
    )
    return SessionSummary(
        id=row["id"],
        target_name=target_name,
        instrument=row["instrument"],
        camera=row["camera"],
        filter=row["filter"],
        exptime=exptime,
        gain=row["gain"],
        binning=row["binning"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        frame_count=frame_count,
        failed_count=failed_count,
        integration_seconds=integration,
        bytes_on_disk=bytes_on_disk,
        calibration=_calibration_for_session(conn, row["id"]),
        description=description,
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/targets", response_model=list[TargetSummary])
def list_targets(conn: DBDep) -> list[TargetSummary]:
    # Integration time is summed at the session level so a session
    # without exptime contributes 0 instead of NULL-poisoning the
    # whole row. Bytes are computed in a separate scalar query so the
    # frame join doesn't blow up the per-target session count.
    rows = conn.execute(
        """
        SELECT t.id, t.name,
               t.resolved_canonical, t.resolved_separation_arcmin,
               t.resolved_at, t.resolved_source,
               COUNT(DISTINCT s.id)        AS session_count,
               IFNULL(SUM(s.frame_count), 0) AS frame_count,
               IFNULL(SUM(s.failed_count), 0) AS failed_count,
               MAX(s.started_at)             AS last_session_at,
               IFNULL(SUM(
                 CASE WHEN s.exptime IS NOT NULL
                      THEN MAX(0, IFNULL(s.frame_count,0) - IFNULL(s.failed_count,0))
                           * s.exptime
                      ELSE 0 END
               ), 0) AS integration_seconds,
               (
                 SELECT IFNULL(SUM(f.size), 0)
                 FROM frames f
                 JOIN session_frames sf ON sf.frame_id = f.id
                 JOIN sessions s2 ON s2.id = sf.session_id
                 JOIN session_verdicts v2 ON v2.session_id = s2.id AND v2.verdict = 'keep'
                 WHERE s2.target_id = t.id
               ) AS bytes_on_disk
        FROM targets t
        JOIN sessions s ON s.target_id = t.id
        -- The library shows kept sessions only: new ones appear once the
        -- curator has judged them, scrap never (server/curator.py).
        JOIN session_verdicts v ON v.session_id = s.id AND v.verdict = 'keep'
        GROUP BY t.id, t.name
        ORDER BY t.name
        """
    ).fetchall()
    summaries: list[TargetSummary] = []
    for r in rows:
        panel = coverage.parse_panel(r["name"])
        # A panel goes by its mosaic's catalog object (the Heart for 'IC 1805 panel 3 of 4').
        common, sky = _resolve_target_meta(panel[0] if panel else r["name"])
        # 0 from the query means "nothing to integrate" — surface as None
        # so the UI can show '-' instead of '0s'.
        integ = float(r["integration_seconds"]) or None
        summaries.append(
            TargetSummary(
                id=r["id"],
                name=r["name"],
                common_name=common,
                sky=sky,
                resolved_as=_resolved_as_from_row(r),
                session_count=r["session_count"],
                frame_count=r["frame_count"],
                failed_count=r["failed_count"],
                last_session_at=r["last_session_at"],
                integration_seconds=integ,
                bytes_on_disk=int(r["bytes_on_disk"] or 0),
                mosaic=panel[0] if panel else None,
                panel=panel[1] if panel else None,
            )
        )
    return summaries


@app.get("/api/targets/{target_id}", response_model=TargetDetail)
def get_target(target_id: int, conn: DBDep) -> TargetDetail:
    target = conn.execute(
        "SELECT id, name, resolved_canonical, resolved_separation_arcmin, "
        "resolved_at, resolved_source "
        "FROM targets WHERE id = ?",
        (target_id,),
    ).fetchone()
    if target is None:
        raise HTTPException(status_code=404, detail=f"target {target_id} not found")

    sessions = conn.execute(
        """
        SELECT * FROM sessions
        WHERE target_id = ?
          AND id IN (SELECT session_id FROM session_verdicts WHERE verdict = 'keep')
        ORDER BY started_at
        """,
        (target_id,),
    ).fetchall()
    panel = coverage.parse_panel(target["name"])
    common, sky = _resolve_target_meta(panel[0] if panel else target["name"])
    return TargetDetail(
        id=target["id"],
        name=target["name"],
        common_name=common,
        sky=sky,
        resolved_as=_resolved_as_from_row(target),
        sessions=[_row_to_session_summary(conn, s, target_name=target["name"]) for s in sessions],
        mosaic=panel[0] if panel else None,
        panel=panel[1] if panel else None,
    )


class DarkBinPreview(BaseModel):
    """One row in the bundle dark-preview breakdown."""

    exptime: float
    gain: int | None = None
    binning: int | None = None
    temp_bin_c: float | None = None
    frame_count: int
    master_id: int | None = None
    master_path: str | None = None
    master_name: str | None = None
    quality: str
    delta_c: float | None = None
    fallback: bool = False


class DarkPreviewSummary(BaseModel):
    total_frames: int
    matched_frames: int
    unmatched_frames: int
    fallback_frames: int
    darks_used: int


class DarkPreviewResponse(BaseModel):
    bins: list[DarkBinPreview]
    summary: DarkPreviewSummary


@app.get(
    "/api/sessions/dark-preview",
    response_model=DarkPreviewResponse,
    # Static path before the dynamic `/{session_id}` route below so the
    # literal segment 'dark-preview' isn't captured as an id.
)
def get_dark_preview(
    session_id: list[int] = Query(default_factory=list),  # noqa: B008
    conn: DBDep = None,  # type: ignore[assignment]
) -> DarkPreviewResponse:
    """Return the per-(exptime, gain, temp_bin) breakdown of a bundle's
    light frames and the master dark each bin would receive at job-
    build time.

    Used by the project page's manage-sessions modal so the user sees
    what calibration coverage they'll actually get BEFORE submitting a
    render. Mirrors what build_from_sessions feeds the calibrate node
    via dark_bins, just shaped for the UI.
    """
    if not session_id:
        return DarkPreviewResponse(
            bins=[],
            summary=DarkPreviewSummary(
                total_frames=0,
                matched_frames=0,
                unmatched_frames=0,
                fallback_frames=0,
                darks_used=0,
            ),
        )
    assert conn is not None
    bins = match_bundle_darks(conn, list(session_id))
    out_bins: list[DarkBinPreview] = []
    unique_masters: set[int] = set()
    matched = 0
    unmatched = 0
    fallback = 0
    total = 0
    for b in bins:
        total += b.frame_count
        if b.master_id is None:
            unmatched += b.frame_count
        else:
            matched += b.frame_count
            unique_masters.add(b.master_id)
            if b.fallback:
                fallback += b.frame_count
        out_bins.append(
            DarkBinPreview(
                exptime=b.exptime,
                gain=b.gain,
                binning=b.binning,
                temp_bin_c=b.temp_bin_c,
                frame_count=b.frame_count,
                master_id=b.master_id,
                master_path=str(b.master_path) if b.master_path else None,
                master_name=b.master_path.name if b.master_path else None,
                quality=b.quality,
                delta_c=b.delta_c,
                fallback=b.fallback,
            )
        )
    # Group by (exptime asc, temp_bin asc) so the UI's row order is
    # stable and reads left-to-right from coolest to warmest.
    out_bins.sort(
        key=lambda r: (r.exptime, r.gain or 0, r.temp_bin_c or 0.0)
    )
    return DarkPreviewResponse(
        bins=out_bins,
        summary=DarkPreviewSummary(
            total_frames=total,
            matched_frames=matched,
            unmatched_frames=unmatched,
            fallback_frames=fallback,
            darks_used=len(unique_masters),
        ),
    )


@app.get("/api/sessions/{session_id}", response_model=SessionSummary)
def get_session(session_id: int, conn: DBDep) -> SessionSummary:
    row = conn.execute(
        """
        SELECT s.*, t.name AS target_name
        FROM sessions s LEFT JOIN targets t ON s.target_id = t.id
        WHERE s.id = ?
        """,
        (session_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"session {session_id} not found")
    return _row_to_session_summary(conn, row, target_name=row["target_name"])


# ---------------------------------------------------------------------------
# Session reassign (per-session "change target" action)
# ---------------------------------------------------------------------------


class SessionPatchRequest(BaseModel):
    """Body for PATCH /api/sessions/{id}.

    Three independent operations the user may pass:
    - reassign to an existing target via `target_id`
    - reassign to a (new or reused) target via `new_target_name`
    - update freeform `description`

    Reassign uses exactly-one-of semantics across `target_id` and
    `new_target_name`. If both are unset, the request is a metadata-only
    update (description). If neither is set and description is also
    omitted, the call is a no-op; we return the current session row
    rather than 400 since "no-op succeeds" is cheaper for clients.

    `description=None` after model parse means "field omitted" if it
    wasn't in `model_fields_set`, or "explicit clear" if it was. The
    handler discriminates via `model_fields_set`.
    """

    model_config = ConfigDict(extra="forbid")

    target_id: int | None = None
    new_target_name: str | None = None
    description: str | None = None

    @model_validator(mode="after")
    def _validate_reassign(self) -> SessionPatchRequest:
        # Either side of the reassign pair may be unset (then no reassign
        # happens). What's NOT allowed is both set at once: that would
        # make the operation ambiguous.
        has_id = self.target_id is not None
        has_name = bool(self.new_target_name is not None and self.new_target_name.strip())
        if has_id and has_name:
            raise ValueError("set exactly one of target_id or new_target_name, not both")
        return self


class SessionPatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session: SessionSummary
    # Target ids that were deleted as a result of a reassign (because
    # they're now empty). Empty when the patch was description-only.
    deleted_target_ids: list[int]


def _maybe_delete_empty_target(conn: sqlite3.Connection, target_id: int) -> bool:
    """Drop the target if no sessions reference it. Returns True when deleted."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE target_id = ?",
        (target_id,),
    ).fetchone()
    if row is not None and row["n"] == 0:
        conn.execute("DELETE FROM targets WHERE id = ?", (target_id,))
        return True
    return False


@app.patch("/api/sessions/{session_id}", response_model=SessionPatchResponse)
def patch_session(session_id: int, req: SessionPatchRequest, conn: DBDep) -> SessionPatchResponse:
    """Update session metadata and / or reassign to a different target.

    Three independent fields the caller may set:
      - `target_id` or `new_target_name`: reassign (mutually exclusive).
      - `description`: free-text notes; empty string clears.

    Reassign math: the session's `frames` rows are linked through
    `session_frames` (not target_id directly), so flipping
    `sessions.target_id` is all that's needed. Any source target left
    without sessions gets deleted; the response carries the deleted ids
    so the UI can drop them locally.

    For `new_target_name` the input is normalized first; a normalized
    name that matches an existing target reuses that row rather than
    creating a duplicate (the user asked for "straight up change it",
    so collisions merge instead of raising).
    """
    description_supplied = "description" in req.model_fields_set
    reassign_requested = req.target_id is not None or bool((req.new_target_name or "").strip())

    session_row = conn.execute(
        "SELECT id, target_id FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if session_row is None:
        raise HTTPException(status_code=404, detail=f"session {session_id} not found")
    source_target_id = session_row["target_id"]

    deleted: list[int] = []
    new_target_id: int = -1
    dest_name: str = ""
    with conn:
        if description_supplied:
            # Normalize empty/whitespace to NULL so the "no note" sentinel
            # is unambiguous in DB + DTO.
            if req.description is None:
                new_value: str | None = None
            else:
                stripped = req.description.strip()
                new_value = stripped if stripped else None
            conn.execute(
                "UPDATE sessions SET description = ? WHERE id = ?",
                (new_value, session_id),
            )
        if reassign_requested and req.target_id is not None:
            dest_row = conn.execute(
                "SELECT id, name FROM targets WHERE id = ?", (req.target_id,)
            ).fetchone()
            if dest_row is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"target {req.target_id} not found",
                )
            new_target_id = int(dest_row["id"])
            dest_name = dest_row["name"]
        elif reassign_requested:
            raw_name = req.new_target_name or ""
            normalized = normalize_target(raw_name)
            if not normalized:
                raise HTTPException(
                    status_code=400,
                    detail="new_target_name must be non-empty after normalization",
                )
            existing = conn.execute(
                "SELECT id, name FROM targets WHERE name = ?", (normalized,)
            ).fetchone()
            if existing is not None:
                new_target_id = int(existing["id"])
                dest_name = existing["name"]
            else:
                cur = conn.execute("INSERT INTO targets (name) VALUES (?)", (normalized,))
                new_target_id = int(cur.lastrowid or -1)
                dest_name = normalized

        # No-op when the user picks the session's current target, or when
        # the patch was metadata-only (description). Still return a fresh
        # response so the client gets a current snapshot.
        if reassign_requested and new_target_id != source_target_id:
            conn.execute(
                "UPDATE sessions SET target_id = ? WHERE id = ?",
                (new_target_id, session_id),
            )
            # Re-run resolution on the destination target; a newly
            # created target with no resolved_canonical yet may now pick
            # one up if its frames have position data.
            resolve_target_row(conn, new_target_id, dest_name)
            # Source target may now be empty -> drop it.
            if source_target_id is not None and _maybe_delete_empty_target(conn, source_target_id):
                deleted.append(int(source_target_id))

    # Refetch a fresh SessionSummary; the join needs the destination
    # target's name so the UI's session card updates without a full
    # library reload.
    fresh = conn.execute(
        """
        SELECT s.*, t.name AS target_name
        FROM sessions s LEFT JOIN targets t ON s.target_id = t.id
        WHERE s.id = ?
        """,
        (session_id,),
    ).fetchone()
    if fresh is None:  # pragma: no cover  (we just updated it)
        raise HTTPException(status_code=500, detail="session vanished mid-reassign")
    summary = _row_to_session_summary(conn, fresh, target_name=fresh["target_name"])
    return SessionPatchResponse(session=summary, deleted_target_ids=deleted)


class ReassignCandidateTarget(BaseModel):
    """Existing target near the session's centroid; the UI offers these
    as one-click "move this session to <existing target>" options."""

    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    common_name: str | None = None
    separation_arcmin: float


class ReassignCandidateCatalog(BaseModel):
    """OpenNGC entry near the session's centroid; the UI offers these as
    "create a new target named X and move" options."""

    model_config = ConfigDict(extra="forbid")

    canonical: str
    common_name: str | None = None
    object_type: str | None = None
    separation_arcmin: float


class ReassignCandidatesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets: list[ReassignCandidateTarget]
    catalog: list[ReassignCandidateCatalog]


def _session_centroid(
    conn: sqlite3.Connection, session_id: int
) -> tuple[float, float, float | None] | None:
    """Compute the session's centroid + envelope from its frames.

    Returns (ra_deg, dec_deg, envelope_deg or None) when at least the
    centroid is computable, else None. The envelope drives the suggestion
    tolerance; falling back to None means we use the fallback tol.
    """
    from server.catalog.sky_match import frames_to_sky

    rows = conn.execute(
        """
        SELECT f.ra AS ra, f.dec AS dec, f.fits_headers AS hdr
        FROM frames f
        JOIN session_frames sf ON sf.frame_id = f.id
        WHERE sf.session_id = ?
        """,
        (session_id,),
    ).fetchall()
    # Lift the dict-rows into FrameSky records the way the scanner does.
    import json as _json

    dicts: list[dict[str, Any]] = []
    for r in rows:
        hdr: dict[str, Any] = {}
        blob = r["hdr"]
        if blob is not None:
            try:
                hdr = _json.loads(bytes(blob).decode("utf-8"))
            except (UnicodeDecodeError, _json.JSONDecodeError, TypeError):
                hdr = {}
        dicts.append(
            {
                "ra": r["ra"],
                "dec": r["dec"],
                "focallen": hdr.get("FOCALLEN"),
                "xpixsz": hdr.get("XPIXSZ"),
                "ypixsz": hdr.get("YPIXSZ"),
                "naxis1": hdr.get("NAXIS1"),
                "naxis2": hdr.get("NAXIS2"),
            }
        )
    frames = frames_to_sky(dicts)
    envelope = target_envelope(frames)
    if envelope is not None:
        ra_c, dec_c, env_deg = envelope
        return ra_c, dec_c, env_deg
    centroid = target_centroid(frames)
    if centroid is None:
        return None
    return centroid[0], centroid[1], None


@app.get(
    "/api/sessions/{session_id}/reassign_candidates",
    response_model=ReassignCandidatesResponse,
)
def get_session_reassign_candidates(session_id: int, conn: DBDep) -> ReassignCandidatesResponse:
    """Suggest reassign targets for a session.

    Returns two parallel lists:
    - `targets`: existing target rows within the suggestion tolerance of
      the session's centroid, sorted by ascending separation, capped at
      10. Excludes the session's current target.
    - `catalog`: OpenNGC entries within the same tolerance, capped at 15.

    Both lists are empty when the session has no usable centroid (no
    RA/Dec on its frames). The UI falls back to a free-text picker in
    that case.
    """
    session_row = conn.execute(
        "SELECT id, target_id FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if session_row is None:
        raise HTTPException(status_code=404, detail=f"session {session_id} not found")
    current_target_id = session_row["target_id"]

    # Figure out what canonical (if any) the session is currently pinned to,
    # so we can drop it from both candidate lists below. Listing the user's
    # current pick as a "suggestion" looks like a bug.
    current_canonical: str | None = None
    if current_target_id is not None:
        current_row = conn.execute(
            "SELECT name, resolved_canonical FROM targets WHERE id = ?",
            (current_target_id,),
        ).fetchone()
        if current_row is not None:
            # resolved_canonical when set is the OpenNGC catalog id; fall
            # back to the stored name (some user-named targets resolve via
            # name lookup but were never resolved by the scanner).
            current_canonical = current_row["resolved_canonical"] or current_row["name"]

    centroid_info = _session_centroid(conn, session_id)
    if centroid_info is None:
        return ReassignCandidatesResponse(targets=[], catalog=[])
    ra_c, dec_c, env_deg = centroid_info
    tol = suggest_tolerance_deg(env_deg)

    # Catalog: reuse the suggestion list the old override editor fed off.
    catalog_matches = nearby_matches(ra_c, dec_c, tol, limit=15)
    catalog_out = [
        ReassignCandidateCatalog(
            canonical=m.canonical,
            common_name=m.common_name,
            object_type=m.object_type,
            separation_arcmin=m.separation_deg * 60.0,
        )
        for m in catalog_matches
        if m.canonical != current_canonical
    ]

    # Existing targets: walk every target with a resolved canonical
    # position (via OpenNGC enrichment of resolved_canonical or its name)
    # and keep the ones whose catalog position lands within tolerance.
    # We don't need to compute per-target centroids here: the resolution
    # pass already mapped each target to a catalog row when possible.
    target_rows = conn.execute("SELECT id, name, resolved_canonical FROM targets").fetchall()
    from server.catalog.sky_match import angular_separation_deg

    target_out: list[ReassignCandidateTarget] = []
    for t in target_rows:
        if current_target_id is not None and t["id"] == current_target_id:
            continue
        # Prefer the persisted canonical, fall back to enriching the
        # stored name (covers targets the scanner couldn't resolve but
        # whose name still maps in OpenNGC at API-call time).
        canonical = t["resolved_canonical"]
        entry = openngc_enrich(canonical) if canonical else openngc_enrich(t["name"])
        if entry is None or entry.ra_deg is None or entry.dec_deg is None:
            continue
        sep = angular_separation_deg(ra_c, dec_c, entry.ra_deg, entry.dec_deg)
        if sep > tol:
            continue
        target_out.append(
            ReassignCandidateTarget(
                id=int(t["id"]),
                name=t["name"],
                common_name=entry.common_name,
                separation_arcmin=sep * 60.0,
            )
        )
    target_out.sort(key=lambda c: c.separation_arcmin)
    target_out = target_out[:10]
    return ReassignCandidatesResponse(targets=target_out, catalog=catalog_out)


@app.get("/api/masters", response_model=list[MasterRow])
def list_masters(conn: DBDep) -> list[MasterRow]:
    rows = conn.execute(
        "SELECT id, kind, instrument, camera, filter, exptime, gain, binning, "
        "ccd_temp, stack_count, source, path "
        "FROM masters ORDER BY kind, exptime, ccd_temp"
    ).fetchall()
    return [MasterRow(**dict(r)) for r in rows]


class RootNotFoundError(Exception):
    pass


class ScanAlreadyRunningError(Exception):
    pass


class ScanStarted(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["started"]


class ScanStatusResponse(BaseModel):
    running: bool
    started_at: float | None
    finished_at: float | None
    current_path: str | None
    discovered: int
    inserted: int
    updated: int
    skipped: int
    removed: int
    failed: int
    error: str | None
    last_stats: dict[str, Any] | None


_scan_again = threading.Event()
"""Set when new captures land while a scan is running; that scan then runs once more."""


def _launch_scan(root: Path) -> None:
    """Scan in a thread. The caller has already won scan_state.start()."""

    def _scan() -> None:
        target = root
        while True:
            _scan_again.clear()
            try:
                stats = run_scan(target, progress=_make_progress_callback())
                scan_state.finish(stats=stats)
                log.info("scan done: %r", stats)
            except Exception as exc:
                scan_state.finish(error=str(exc))
                log.exception("scan failed")
            _remember_scan()
            if not _scan_again.is_set() or not scan_state.start():
                return
            target = _mirror_root() or target
            log.info("captures landed during the scan; scanning %s again", target)

    threading.Thread(target=_scan, name="astrolab-scan", daemon=True).start()


def _remember_scan() -> None:
    snap = scan_state.snapshot()
    try:
        set_setting(
            SETTING_LAST_SCAN,
            {k: snap[k] for k in ("started_at", "finished_at", "error", "last_stats")},
            db_path=job_manager.db_path,
        )
    except Exception:
        log.warning("could not store the last scan", exc_info=True)


@http_endpoint(
    path="/api/scan",
    operation_id="triggerScan",
    method="POST",
    status_code=202,
    payload_model=ScanRequest,
    response_model=ScanStarted,
    description="Start a scan in a background thread. Poll /api/scan/status to track progress.",
    tags=["Scan"],
    error_map={
        RootNotFoundError: StatusHint(400, "root_not_found"),
        ScanAlreadyRunningError: StatusHint(409, "already_running"),
    },
)
def trigger_scan(req: ScanRequest) -> ScanStarted:
    root = Path(req.root).expanduser()
    if not root.exists():
        raise RootNotFoundError(f"root does not exist: {root}")
    if not scan_state.start():
        raise ScanAlreadyRunningError("already_running")

    log.info("scan triggered: root=%s", root)
    _launch_scan(root)
    return ScanStarted(status="started")


@mcp_tool(
    name="scan_status",
    title="Check scan progress",
    description="Return the state of the current or most recent capture folder scan.",
    annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
)
@http_endpoint(
    path="/api/scan/status",
    operation_id="getScanStatus",
    method="GET",
    response_model=ScanStatusResponse,
    description="Return the current scan progress state.",
    tags=["Scan"],
)
def scan_status() -> ScanStatusResponse:
    snap = scan_state.snapshot()
    if not snap["running"] and snap["finished_at"] is None:
        # Nothing scanned since this process started; report the last scan on record.
        last = get_setting(SETTING_LAST_SCAN, None, db_path=job_manager.db_path) or {}
        snap.update({k: last.get(k) for k in ("started_at", "finished_at", "error", "last_stats")})
    return ScanStatusResponse(**snap)


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


class SubmitJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template: Template
    job: Job


class SubmitJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str


@app.post("/api/jobs", response_model=SubmitJobResponse)
def submit_job(req: SubmitJobRequest) -> SubmitJobResponse:
    job_id = job_manager.submit(req.template, req.job)
    log.info("job submitted: %s template=%s", job_id, req.template.id)
    return SubmitJobResponse(job_id=job_id)


# ---------------------------------------------------------------------------
# Single-node runner
# ---------------------------------------------------------------------------


class RefInput(BaseModel):
    """Caller-supplied Ref pointing at an existing cache entry."""

    model_config = ConfigDict(extra="forbid")

    node_hash: str
    port: str
    path: str
    type: str


class RunNodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, RefInput] = {}
    params: dict[str, Any] = {}


class RunNodeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str | None
    node_hash: str
    cache_hit: bool
    outputs: dict[str, Any] | None = None


@app.post("/api/nodes/{kind}/run", status_code=202)
def run_single_node(kind: str, req: RunNodeRequest) -> RunNodeResponse:
    """Run a single registered node in isolation given explicit input Refs + params.

    Designed for LLM QA agents doing tight parameter sweeps on one node
    (e.g. graxpert or stretch) without re-running the whole template's
    upstream chain.

    Returns 200 with cache_hit=true when the result is already cached.
    Returns 202 with job_id when a new job was submitted.
    """
    from server.canonical import node_hash as compute_node_hash
    from server.models import NodeSpec
    from server.ports import PortType
    from server.siril import get_siril_version

    # 1. Look up the node class; 404 if unknown.
    try:
        node_cls = registry_lookup(kind)
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail=f"no node registered for kind={kind!r}"
        ) from exc

    # 2. Validate params against the node's params_schema; 400 on error.
    try:
        validated_params = node_cls.params_schema.model_validate(req.params)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid params: {exc}") from exc

    # 3. Validate each input Ref: path must exist and type must match the node's declared input.
    from server.models import Ref as RefModel

    resolved_inputs: dict[str, RefModel] = {}
    for port, ref_in in req.inputs.items():
        if port not in node_cls.inputs:
            raise HTTPException(
                status_code=400,
                detail=f"unknown input port {port!r} for node {kind!r}; "
                       f"declared inputs: {sorted(node_cls.inputs)}",
            )
        try:
            port_type = PortType(ref_in.type)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"unknown port type {ref_in.type!r} for input {port!r}",
            ) from exc
        expected_type = node_cls.inputs[port]
        if port_type != expected_type:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"input port {port!r} type mismatch: "
                    f"got {ref_in.type!r}, expected {str(expected_type)!r}"
                ),
            )
        ref_path = Path(ref_in.path)
        if not ref_path.exists():
            raise HTTPException(
                status_code=400,
                detail=f"input {port!r} path does not exist: {ref_in.path}",
            )
        resolved_inputs[port] = RefModel(
            node_hash=ref_in.node_hash,
            port=ref_in.port,
            path=ref_path,
            type=port_type,
        )

    # 4. Compute the node_hash the same way the template-driven path does.
    extra: dict[str, str] | None = None
    if node_cls.uses_siril:
        extra = {"siril_version": get_siril_version()}
    h = compute_node_hash(
        node_id=node_cls.id,
        node_version=node_cls.version,
        inputs=resolved_inputs,
        params=validated_params,
        extra_keys=extra,
    )

    # 5. Cache hit: return outputs immediately.
    cache = job_manager.cache
    if cache.is_committed(h):
        outputs_refs = cache.load_outputs(h)
        outputs_payload: dict[str, Any] | None = None
        if outputs_refs is not None:
            outputs_payload = {
                port: {
                    "path": str(ref.path),
                    "type": str(ref.type),
                    "node_hash": ref.node_hash,
                }
                for port, ref in outputs_refs.items()
            }
        return RunNodeResponse(
            job_id=None,
            node_hash=h,
            cache_hit=True,
            outputs=outputs_payload,
        )

    # 6. Cache miss: build a one-node template and submit through JobManager.
    #    The node id in the template must be "node" so the single spec
    #    wires up cleanly; the external inputs use the "<node_id>.<port>" key
    #    convention that run_job() expects.
    node_id_in_tpl = "node"
    tpl_inputs_map: dict[str, str] = {}  # no explicit edges; all come from job.inputs
    node_spec = NodeSpec(
        id=node_id_in_tpl,
        kind=kind,
        variant=None,
        params=req.params,
        inputs=tpl_inputs_map,
    )
    # Wire each declared input port through to the terminal output so the
    # template output map is non-empty (run_job requires at least one output).
    tpl_outputs: dict[str, str] = {
        port: f"{node_id_in_tpl}.{port}" for port in node_cls.outputs
    }
    template = Template(
        id=f"_single_node_{kind}",
        version=1,
        description=f"single-node runner: {kind}",
        nodes=[node_spec],
        outputs=tpl_outputs,
    )

    # job.inputs keys are "<node_id>.<port>"; job.param_overrides is empty
    # because params are already baked into the node spec.
    from server.models import Job as JobModel

    job_inputs: dict[str, RefModel] = {
        f"{node_id_in_tpl}.{port}": ref
        for port, ref in resolved_inputs.items()
    }
    job = JobModel(
        template_id=template.id,
        template_version=template.version,
        inputs=job_inputs,
    )

    job_id = job_manager.submit(template, job)
    log.info("single-node job submitted: %s kind=%s hash=%s", job_id, kind, h[:12])
    return RunNodeResponse(job_id=job_id, node_hash=h, cache_hit=False)


@app.post("/api/jobs/{job_id}/rerun", response_model=SubmitJobResponse)
def rerun_job(job_id: str) -> SubmitJobResponse:
    """Reprocess: submit a fresh copy of an existing job with cache bypass.

    The original job stays in the list as history; the new job runs every
    node from scratch, then commits results back so subsequent non-force
    runs against the same inputs will hit the rebuilt cache.
    """
    record = job_manager.get(job_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    new_id = job_manager.submit(record.template, record.job, force=True)
    log.info("job rerun: %s -> %s template=%s", job_id, new_id, record.template.id)
    return SubmitJobResponse(job_id=new_id)


@app.get("/api/templates")
def list_templates_endpoint() -> list[dict]:
    return [t.model_dump(mode="json") for t in list_templates()]


@app.get("/api/nodes")
def list_nodes_endpoint() -> dict[str, Any]:
    """Return a catalog of every registered node with its metadata and params schema.

    Keys are node kind strings (variant appended as '/variant' when set).
    Param entries include type, default, constraints (ge/le/gt/lt/Literal),
    description, agent_hint, ui_section, and ui_hidden from json_schema_extra.
    """
    catalog: dict[str, Any] = {}
    for kind, variant in all_kinds():
        node_cls = _REGISTRY[(kind, variant)]
        key = kind if variant is None else f"{kind}/{variant}"
        catalog[key] = _describe_node(node_cls)
    return catalog


def _describe_node(node_cls: type) -> dict[str, Any]:
    """Build the catalog entry for a single node class."""
    inputs = {port: pt.value for port, pt in node_cls.inputs.items()}
    outputs = {port: pt.value for port, pt in node_cls.outputs.items()}

    params_schema = node_cls.params_schema
    schema = params_schema.model_json_schema()
    properties = schema.get("properties", {})
    params: dict[str, Any] = {}
    for field_name, field_info in params_schema.model_fields.items():
        prop = properties.get(field_name, {})
        params[field_name] = _describe_param(field_name, field_info, prop)

    return {
        "version": node_cls.version,
        "tier": node_cls.tier,
        "uses_siril": node_cls.uses_siril,
        "inputs": inputs,
        "outputs": outputs,
        "params": params,
    }


def _describe_param(field_name: str, field_info: Any, prop: dict) -> dict[str, Any]:
    """Serialize a single param field into the catalog schema."""
    from pydantic.fields import FieldInfo

    extra: dict = {}
    if isinstance(field_info, FieldInfo) and field_info.json_schema_extra:
        if callable(field_info.json_schema_extra):
            pass  # schema modifier functions are not dicts; skip
        else:
            extra = dict(field_info.json_schema_extra)

    # Resolve the Python type name from the JSON schema 'type' or 'anyOf'.
    raw_type = prop.get("type")
    if raw_type is None:
        # anyOf is used for Optional[...]; pick the non-null branch.
        any_of = prop.get("anyOf", [])
        non_null = [t.get("type") for t in any_of if t.get("type") != "null"]
        raw_type = non_null[0] if non_null else None
    # Translate JSON Schema type names to friendlier ones.
    type_map = {"number": "float", "integer": "int", "string": "str", "boolean": "bool"}
    param_type = type_map.get(raw_type or "", raw_type or "unknown")

    # Detect Literal[...] from JSON Schema 'enum'.
    enum_values = prop.get("enum")
    if enum_values is not None:
        param_type = f"Literal{enum_values!r}"

    # Constraint extraction.
    constraints: dict[str, Any] = {}
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in prop:
            alias = {
                "minimum": "ge",
                "maximum": "le",
                "exclusiveMinimum": "gt",
                "exclusiveMaximum": "lt",
            }[key]
            constraints[alias] = prop[key]

    # JSON Schema draft 2020 also puts constraints directly in anyOf branches.
    for branch in prop.get("anyOf", []):
        for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if key in branch:
                alias = {
                    "minimum": "ge",
                    "maximum": "le",
                    "exclusiveMinimum": "gt",
                    "exclusiveMaximum": "lt",
                }[key]
                constraints[alias] = branch[key]

    # Fields with default_factory have field_info.default == PydanticUndefined.
    # Call the factory at catalog-build time so callers always get a concrete
    # default value (e.g. graxpert.use_gpu auto-detects from /dev/nvidia0).
    from pydantic_core import PydanticUndefined  # type: ignore[attr-defined]

    if isinstance(field_info, FieldInfo):
        default = field_info.default
        if default is PydanticUndefined:
            if field_info.default_factory is not None:
                try:
                    default = field_info.default_factory()  # type: ignore[call-arg]
                except Exception:
                    default = None
            else:
                default = None
    else:
        default = prop.get("default")
    description = (
        prop.get("description")
        or (field_info.description if isinstance(field_info, FieldInfo) else None)
        or ""
    )
    # agent_hint may be a concatenated string (tuple in source); resolve it.
    raw_hint = extra.get("agent_hint", "")
    agent_hint = raw_hint if isinstance(raw_hint, str) else " ".join(raw_hint)

    entry: dict[str, Any] = {
        "type": param_type,
        "default": default,
        "constraints": constraints,
        "description": description,
        "agent_hint": agent_hint,
        "ui_section": extra.get("ui_section", ""),
        "ui_hidden": extra.get("ui_hidden", False),
    }
    return entry


class SubmitFromSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: int
    template_id: str
    calibration: CalibrationSpec | None = None


@app.post("/api/jobs/from_session", response_model=SubmitJobResponse)
def submit_from_session(req: SubmitFromSessionRequest, conn: DBDep) -> SubmitJobResponse:
    """Build a Job from a catalog session and submit it.

    Resolves the session's lights folder + matched master (per calibration
    spec) into the template's external inputs. Surfaces 404 when session or
    template is unknown, 400 when calibration can't be resolved.
    """
    try:
        template = load_template(req.template_id)
    except TemplateNotFound as exc:
        log.warning("from_session rejected: unknown template %r", req.template_id)
        raise HTTPException(status_code=404, detail=f"template {exc} not found") from exc
    try:
        job = build_from_session(conn, req.session_id, template, req.calibration)
    except SessionNotFound as exc:
        log.warning("from_session rejected (session=%s): %s", req.session_id, exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (CalibrationMissing, TooFewFrames) as exc:
        log.warning("from_session rejected (session=%s): %s", req.session_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except JobBuildError as exc:
        log.warning("from_session rejected (session=%s): %s", req.session_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    job_id = job_manager.submit(template, job)
    log.info(
        "job submitted from session: %s session=%s template=%s",
        job_id,
        req.session_id,
        req.template_id,
    )
    return SubmitJobResponse(job_id=job_id)


def _job_capture_summary(conn: sqlite3.Connection, session_ids: list[str]) -> dict:
    """Pull target / frame_count / exptime / gain / camera / filter for the
    sessions a job ran against, for header display in the UI.

    Jobs not built via from_session (eg the smoke pipeline) have empty
    session_ids; those return {} so the UI falls back to template metadata.
    """
    if not session_ids:
        return {}
    try:
        ids = [int(sid) for sid in session_ids]
    except (ValueError, TypeError):
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT s.id, s.frame_count, s.failed_count, s.exptime, s.gain, s.binning,
               s.camera, s.filter, t.name AS target_name
        FROM sessions s
        LEFT JOIN targets t ON t.id = s.target_id
        WHERE s.id IN ({placeholders})
        """,  # noqa: S608  (placeholders are ints)
        ids,
    ).fetchall()
    if not rows:
        return {}
    target_names = sorted({r["target_name"] for r in rows if r["target_name"]})
    frame_count = sum((r["frame_count"] or 0) for r in rows)
    failed_count = sum((r["failed_count"] or 0) for r in rows)
    # Sessions a single job spans usually share these; show the first.
    first = rows[0]
    return {
        "target_name": ", ".join(target_names) or None,
        "frame_count": frame_count,
        "failed_count": failed_count,
        "session_count": len(rows),
        "exptime": first["exptime"],
        "gain": first["gain"],
        "binning": first["binning"],
        "camera": first["camera"],
        "filter": first["filter"],
    }


def _enriched_job_dict(record, conn: sqlite3.Connection, *, include_template: bool = False) -> dict:
    d = record.public_dict(include_template=include_template)
    summary = _job_capture_summary(conn, record.job.session_ids)
    if summary:
        d["capture"] = summary
    return d


@app.get("/api/jobs")
def list_jobs(conn: DBDep) -> list[dict]:
    # Newest-first; in-memory for now so a quick list is fine.
    return [
        _enriched_job_dict(r, conn)
        for r in sorted(job_manager.list_jobs(), key=lambda r: r.submitted_at, reverse=True)
    ]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, conn: DBDep) -> dict:
    record = job_manager.get(job_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    # Detail view includes the template so the UI can render the DAG.
    return _enriched_job_dict(record, conn, include_template=True)


@app.get("/api/jobs/{job_id}/events")
def get_job_events(job_id: str) -> list[dict]:
    """Return the persisted event history for a job (snapshot, not live)."""
    if job_manager.get(job_id) is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    return [ev.to_dict() for ev in job_manager.get_events(job_id)]


# ---------------------------------------------------------------------------
# Job quality metrics
# ---------------------------------------------------------------------------
# Helpers (_channel_stats, _background_stats, etc.) live in server/quality.py
# and are imported at the top of this file. They're also re-exported here so
# any existing test that imports them from server.api continues to work.


@app.get("/api/jobs/{job_id}/quality")
def get_job_quality(job_id: str) -> dict[str, Any]:
    """Per-image quality metrics for a completed job whose primary output is an image.

    Returns the persisted quality blob when available (written by the worker
    at completion). Falls back to computing fresh from disk when the blob is
    missing, which is useful on macOS dev boxes where Siril isn't installed
    and the worker ran without Siril.

    - 404 if the job doesn't exist
    - 409 if the job hasn't finished yet
    - 400 if the primary output isn't an image port
    """
    record = job_manager.get(job_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    if record.status not in ("completed",):
        raise HTTPException(
            status_code=409,
            detail=f"job {job_id} has not completed (status={record.status!r})",
        )
    if not record.outputs:
        raise HTTPException(status_code=400, detail=f"job {job_id} has no outputs")

    # Return the pre-computed blob when the worker wrote one.
    if record.quality is not None:
        return record.quality

    # Fall through to on-demand computation (macOS dev, pre-migration rows, etc.)
    events = job_manager.get_events(job_id)
    result = compute_quality_for_record(record, events=events)
    if result is None:
        # compute_quality_for_record returns None only when there's no image output.
        raise HTTPException(
            status_code=400,
            detail=f"job {job_id} has no image output (found: "
            + ", ".join(str(r.type) for r in record.outputs.values())
            + ")",
        )
    return result


_EVENT_POLL_SECONDS = 0.25


@app.websocket("/api/jobs/{job_id}/events")
async def stream_job_events(ws: WebSocket, job_id: str) -> None:
    """Live event stream for a job. With the worker in a separate process,
    we tail job_events by seq cursor instead of sharing an asyncio.Queue."""
    await ws.accept()
    if job_manager.get(job_id) is None:
        await ws.close(code=4404, reason=f"job {job_id} not found")
        return
    last_seq = -1
    try:
        while True:
            events = await asyncio.to_thread(job_manager.get_events, job_id, after_seq=last_seq)
            for ev in events:
                await ws.send_json(ev.to_dict())
                last_seq += 1
                if ev.type in ("job_completed", "job_failed", "job_interrupted"):
                    return
            await asyncio.sleep(_EVENT_POLL_SECONDS)
    except WebSocketDisconnect:
        pass
    finally:
        with contextlib.suppress(RuntimeError):
            await ws.close()


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------


class CreateProjectRequest(BaseModel):
    """Generic 'project from an explicit Template + Job' creator.

    Mirrors POST /api/jobs; used by smoke scripts and tests that don't want
    to go through the catalog. Production UI uses /api/projects/from_session.
    """

    model_config = ConfigDict(extra="forbid")
    template: Template
    job: Job
    name: str = "untitled"
    source_session_ids: list[str] = []


class CreateProjectFromSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: int
    template_id: str
    name: str | None = None
    """Human-friendly title; defaults to the session's target name."""
    calibration: CalibrationSpec | None = None


class CreateProjectFromSessionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_ids: list[int]
    """One or more catalog sessions, all sharing target/gain/exptime/filter.
    Order is normalized server-side; the bundle hits the same cache lineage
    regardless of selection order."""
    template_id: str
    name: str | None = None
    calibration: CalibrationSpec | None = None


@app.post("/api/projects")
def create_project(req: CreateProjectRequest, conn: DBDep) -> dict:
    project = project_manager.create(
        name=req.name,
        template=req.template,
        base_job=req.job,
        source_session_ids=req.source_session_ids,
    )
    return _project_to_response(project, conn)


class PatchProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overrides: dict[str, dict[str, Any] | None] | None = None
    """Partial overrides keyed by node_id. Pass {node_id: None} to clear a
    node entirely; {node_id: {param: None}} to reset a single param."""
    draft_mode: bool | None = None
    label: str | None = None
    """Optional explicit label for this history entry; auto-generated from
    the diff when omitted."""
    force: bool = False
    """Bypass the cache for this submission (debug rerun)."""
    session: str | None = Field(default=None, max_length=64)
    """Editing session id. Patches from the same session replace the latest
    version instead of adding one while it is still the newest."""
    description: str | None = None
    """User-attached free-text notes. Pass an empty string to clear.
    Updating description does NOT submit a new job; it's metadata,
    not pipeline input. We use model_fields_set on the request to
    distinguish 'description was supplied' from 'omitted'."""
    name: str | None = Field(default=None, min_length=1, max_length=120)
    """Rename the project. Metadata like `description`: no new job. A name
    given here wins over the catalog's common name in the UI."""


@app.post("/api/projects/from_session")
def create_project_from_session(req: CreateProjectFromSessionRequest, conn: DBDep) -> dict:
    """Create a Project from a catalog session and submit its initial job."""
    try:
        template = load_template(req.template_id)
    except TemplateNotFound as exc:
        log.warning("project create rejected: unknown template %r", req.template_id)
        raise HTTPException(status_code=404, detail=f"template {exc} not found") from exc
    try:
        job = build_from_session(conn, req.session_id, template, req.calibration)
    except SessionNotFound as exc:
        log.warning("project create rejected (session=%s): %s", req.session_id, exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (CalibrationMissing, TooFewFrames) as exc:
        log.warning("project create rejected (session=%s): %s", req.session_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except JobBuildError as exc:
        log.warning("project create rejected (session=%s): %s", req.session_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    name = req.name
    if not name:
        # Default to the session's target name so the project shows up in
        # the list with a meaningful title.
        row = conn.execute(
            "SELECT t.name FROM sessions s LEFT JOIN targets t ON t.id = s.target_id "
            "WHERE s.id = ?",
            (req.session_id,),
        ).fetchone()
        name = row["name"] if row and row["name"] else f"session {req.session_id}"

    project = project_manager.create(
        name=name,
        template=template,
        base_job=job,
        source_session_ids=[str(req.session_id)],
    )
    return _project_to_response(project, conn)


@app.post("/api/projects/from_sessions")
def create_project_from_sessions(req: CreateProjectFromSessionsRequest, conn: DBDep) -> dict:
    """Create a Project that stacks multiple compatible catalog sessions.

    Compatibility rule: every session must resolve to the same canonical
    target group (so manually-retargeted sessions match) AND share
    instrument/camera/filter/gain/binning (the fields the stacker treats
    as identical). exptime is no longer required to match — the calibrate
    node picks the right dark per-frame for mixed-exposure bundles.
    Sessions are de-duplicated and order-normalized so [3,1] and [1,3]
    hit the same cache lineage.
    """
    if not req.session_ids:
        raise HTTPException(status_code=400, detail="session_ids must not be empty")
    # build_from_sessions normalizes order and de-dupes internally; we just
    # mirror that here so the project record stores the canonical list.
    sids = sorted(set(req.session_ids))

    # Confirm every session exists before the canonical-group check so
    # an unknown id surfaces as 404, not a 400 from a None canonical
    # mismatching a real one.
    for sid in sids:
        row = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"session {sid} not found")

    # Same-target gate (canonical-group aware). Doing this BEFORE
    # build_from_sessions keeps the IncompatibleSessions error from the
    # builder focused on stacking-relevant mismatches.
    _assert_sessions_share_sky(conn, sids)

    try:
        template = load_template(req.template_id)
    except TemplateNotFound as exc:
        log.warning("project create rejected: unknown template %r", req.template_id)
        raise HTTPException(status_code=404, detail=f"template {exc} not found") from exc
    try:
        job = build_from_sessions(conn, sids, template, req.calibration)
    except SessionNotFound as exc:
        log.warning("project create rejected (sessions=%s): %s", sids, exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (CalibrationMissing, TooFewFrames, IncompatibleSessions) as exc:
        log.warning("project create rejected (sessions=%s): %s", sids, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except JobBuildError as exc:
        log.warning("project create rejected (sessions=%s): %s", sids, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    name = req.name
    if not name:
        row = conn.execute(
            "SELECT t.name FROM sessions s LEFT JOIN targets t ON t.id = s.target_id "
            "WHERE s.id = ?",
            (sids[0],),
        ).fetchone()
        target_name = row["name"] if row and row["name"] else None
        if target_name:
            # Multi-session project name reads naturally with the count, so a
            # single-target project named "M 33 (3 sessions)" is unambiguous.
            name = f"{target_name} ({len(sids)} sessions)" if len(sids) > 1 else target_name
        else:
            name = f"sessions {sids}"

    project = project_manager.create(
        name=name,
        template=template,
        base_job=job,
        source_session_ids=[str(s) for s in sids],
    )
    return _project_to_response(project, conn)


class ProjectDisplay(BaseModel):
    """Catalog-resolved display info for the project's prominent header.

    Set when the project's source sessions agree on a single catalog
    target (single-session projects, or multi-session bundles where every
    session resolves to the same canonical). The UI promotes `name` to
    the page header and surfaces `canonical` as the muted sub-label.

    None when no single target can be inferred (multi-target bundles)
    OR when the target's canonical lookup turned up empty. The UI falls
    back to `project.name` in those cases.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    """Friendly common name, e.g. 'Triangulum Galaxy'."""
    canonical: str
    """Canonical catalog id, e.g. 'NGC 598'."""


class ProjectCapture(BaseModel):
    """Aggregate of the source sessions a project was built from. Surfaced
    on /api/projects so each row in the Projects list can show frame
    counts, exposure, gain, filter, and date range without the UI having
    to fan out per-session lookups."""

    model_config = ConfigDict(extra="forbid")

    session_count: int = 0
    frame_count: int = 0
    failed_count: int = 0
    exptime: float | None = None
    gain: int | None = None
    filter: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    target_name: str | None = None
    target_common_name: str | None = None
    # Useful integration time across the project's sessions:
    # sum((frame_count - failed_count) * exptime) per session. Null when
    # no source session has both a frame count and an exposure.
    integration_seconds: float | None = None
    # Total bytes of all frames belonging to source sessions.
    bytes_on_disk: int = 0


def _capture_for_project(conn: sqlite3.Connection, session_ids: list[str]) -> ProjectCapture:
    """Aggregate the project's source sessions into a single capture
    line. exptime/gain/filter are taken from the first session — typical
    projects are built from one session, so the simple read is right
    almost always; multi-session aggregations would need richer UI to
    render mixed values anyway."""
    if not session_ids:
        return ProjectCapture()
    try:
        ids = [int(s) for s in session_ids]
    except ValueError:
        return ProjectCapture()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT s.id, s.exptime, s.gain, s.filter,
               s.frame_count, s.failed_count,
               s.started_at, s.ended_at, t.name AS target_name
        FROM sessions s
        LEFT JOIN targets t ON t.id = s.target_id
        WHERE s.id IN ({placeholders})
        ORDER BY s.started_at
        """,
        ids,
    ).fetchall()
    if not rows:
        return ProjectCapture()
    head = rows[0]
    target_name = head["target_name"]
    common_name, _ = _resolve_target_meta(target_name) if target_name else (None, None)

    integration_total = 0.0
    integration_seen = False
    for r in rows:
        if r["exptime"] is None:
            continue
        usable = max(0, (r["frame_count"] or 0) - (r["failed_count"] or 0))
        if usable <= 0:
            continue
        integration_total += float(r["exptime"]) * usable
        integration_seen = True

    session_ids_for_bytes = [r["id"] for r in rows]
    bytes_on_disk = 0
    if session_ids_for_bytes:
        ph = ",".join("?" for _ in session_ids_for_bytes)
        size_row = conn.execute(
            f"""
            SELECT IFNULL(SUM(f.size), 0) AS bytes
            FROM frames f
            JOIN session_frames sf ON sf.frame_id = f.id
            WHERE sf.session_id IN ({ph})
            """,
            session_ids_for_bytes,
        ).fetchone()
        bytes_on_disk = int(size_row["bytes"] if size_row else 0)

    return ProjectCapture(
        session_count=len(rows),
        frame_count=sum((r["frame_count"] or 0) for r in rows),
        failed_count=sum((r["failed_count"] or 0) for r in rows),
        exptime=head["exptime"],
        gain=head["gain"],
        filter=head["filter"],
        started_at=min((r["started_at"] for r in rows if r["started_at"]), default=None),
        ended_at=max((r["ended_at"] for r in rows if r["ended_at"]), default=None),
        target_name=target_name,
        target_common_name=common_name,
        integration_seconds=integration_total if integration_seen else None,
        bytes_on_disk=bytes_on_disk,
    )


def _canonical_group_for_target_row(
    target_id: int | None, name: str | None, resolved_canonical: str | None
) -> str | None:
    """Resolve a target row to its canonical bucket key, or None when nothing
    canonical can be inferred. Mirrors the inline logic in
    `_display_for_project`; factored out so the suggestions / swap-sessions
    paths (`_session_canonicals`) can share it without duplicating the precedence rules.

    Precedence: prefer the scanner's auto-resolved canonical, then enrich the
    stored name through OpenNGC. No user-override column post-rip.
    """
    if not target_id:
        return None
    if resolved_canonical:
        return resolved_canonical
    if not name:
        return None
    hit = openngc_enrich(name)
    return hit.canonical if hit is not None else None


def _session_canonicals(conn: sqlite3.Connection) -> dict[int, str | None]:
    """Every session's canonical group (None when it has no target or the
    target can't be resolved), by the same rules as
    `_canonical_group_for_target_row`."""
    out: dict[int, str | None] = {}
    for r in conn.execute(
        """
        SELECT s.id AS session_id, t.id AS target_id, t.name AS name,
               t.resolved_canonical AS resolved_canonical
        FROM sessions s LEFT JOIN targets t ON t.id = s.target_id
        """
    ):
        out[int(r["session_id"])] = _canonical_group_for_target_row(
            r["target_id"], r["name"], r["resolved_canonical"]
        )
    return out


def _same_sky(
    a: int,
    b: int,
    canon: dict[int, str | None],
    feet: dict[int, coverage.Footprint],
    *,
    unplaced_match: bool = False,
) -> bool:
    """Two sessions belong in one stack when they resolve to the same catalog
    object or their frames overlap on the sky (server/coverage.py). Overlap is
    what lets mosaic panels join each other and the target they cover, the way
    masters group them (server/masters.py), whatever name each was shot under.

    With `unplaced_match`, two sessions neither of which can be placed by name
    match each other unless both have footprints that don't overlap; the
    create and swap gates keep that rule so untargeted captures still stack."""
    ca, cb = canon.get(a), canon.get(b)
    if ca is not None and ca == cb:
        return True
    fa, fb = feet.get(a), feet.get(b)
    if fa is not None and fb is not None:
        return coverage.overlaps(fa, fb)
    return unplaced_match and ca is None and cb is None


def _sky_region(
    start: set[int],
    pool: set[int],
    canon: dict[int, str | None],
    feet: dict[int, coverage.Footprint],
    *,
    unplaced_match: bool = False,
) -> set[int]:
    """`start` plus every session of `pool` reachable from it through
    `_same_sky` links, so a chain of mosaic panels comes in whole."""
    region = set(start)
    rest = set(pool) - region
    frontier = list(region)
    while frontier and rest:
        a = frontier.pop()
        hits = {
            b for b in rest if _same_sky(a, b, canon, feet, unplaced_match=unplaced_match)
        }
        rest -= hits
        region |= hits
        frontier.extend(hits)
    return region


def _assert_sessions_share_sky(
    conn: sqlite3.Connection,
    session_ids: list[int],
    *,
    project_session_ids: list[int] | None = None,
) -> None:
    """Raise HTTPException(400) unless the sessions form one patch of sky.

    Sessions belong together when they resolve to the same catalog object or
    their frames overlap (`_same_sky`), directly or through a chain of other
    sessions in the set: panels 1-2-3 of a mosaic pass even though panels 1
    and 3 don't touch. Used by POST /api/projects/from_sessions and, with
    `project_session_ids`, by PATCH /api/projects/{id}/sessions, where the new
    set must also reach the project's current sessions so a swap can't turn a
    project into a different object.
    """
    if not session_ids:
        return
    canon = _session_canonicals(conn)
    feet = coverage.footprints(conn)
    ids = set(session_ids)

    def _name(sid: int) -> str:
        row = conn.execute(
            "SELECT t.name AS target_name FROM sessions s "
            "LEFT JOIN targets t ON t.id = s.target_id WHERE s.id = ?",
            (sid,),
        ).fetchone()
        name = row["target_name"] if row and row["target_name"] else "unknown"
        c = canon.get(sid)
        return f"{name}, {c}" if c and c != name else name

    first = min(ids)
    region = _sky_region({first}, ids, canon, feet, unplaced_match=True)
    stray = sorted(ids - region)
    if stray:
        sid = stray[0]
        raise HTTPException(
            status_code=400,
            detail=(
                f"session {sid} ({_name(sid)}) is on a different target than "
                f"session {first} ({_name(first)}) and their frames don't overlap on the sky"
            ),
        )
    if project_session_ids:
        old = set(project_session_ids)
        if not ids & old and not _sky_region(
            old, ids | old, canon, feet, unplaced_match=True
        ) & ids:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"session {first} ({_name(first)}) is on a different target than "
                    "this project and its frames don't overlap the project's on the sky"
                ),
            )


def _display_for_project(conn: sqlite3.Connection, session_ids: list[str]) -> ProjectDisplay | None:
    """Resolve a single (common_name, canonical) pair for the project.

    Rule:
      - Single target across all source sessions: try to coalesce its
        resolved canonical (override -> auto -> name lookup); if that
        yields an OpenNGC entry with a common_name, return it.
      - Multiple distinct targets: bail with None; the UI keeps the
        user's own project name as the header.

    Returning None is the "no friendly display" signal; the UI renders
    `project.name` in that case so we never invent a header.
    """
    if not session_ids:
        return None
    try:
        ids = [int(s) for s in session_ids]
    except (ValueError, TypeError):
        return None
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT DISTINCT t.id AS target_id, t.name AS name,
               t.resolved_canonical AS resolved_canonical
        FROM sessions s
        LEFT JOIN targets t ON t.id = s.target_id
        WHERE s.id IN ({placeholders})
          AND t.id IS NOT NULL
        """,  # noqa: S608  (placeholders are ints)
        ids,
    ).fetchall()
    if not rows:
        return None

    # Resolve every target row to its canonical bucket; if they all agree,
    # we have a single-target project. Two sessions of the same target
    # share a row here (DISTINCT on target id), so the typical single-
    # target project is exactly one row.
    canonicals: set[str] = set()
    sample: sqlite3.Row | None = None
    for r in rows:
        # Canonical bucket lookup, inlined: prefer the scanner's auto-
        # resolved canonical, else try enrich(name). No user-override
        # column post-rip; this is purely metadata.
        c = r["resolved_canonical"]
        if not c:
            hit = openngc_enrich(r["name"])
            c = hit.canonical if hit is not None else None
        if c is None:
            # An unresolved target sinks the whole project to "no
            # display"; we don't want to silently drop one target's
            # contribution to a multi-target bundle.
            return None
        canonicals.add(c)
        sample = r
    if len(canonicals) != 1 or sample is None:
        return None
    canonical = next(iter(canonicals))
    entry = openngc_enrich(canonical)
    if entry is None:
        # The bucket key isn't in OpenNGC (e.g. a freeform user-pinned
        # value). Fall back to the curated common-names table for a
        # friendly label; if even that's empty, surface None so the UI
        # keeps the project name visible.
        common = lookup_common_name(canonical)
        if not common:
            return None
        return ProjectDisplay(name=common, canonical=canonical)
    # OpenNGC ships a `Common names` column but it's sparsely populated;
    # most NGC/IC rows have nothing useful there. Fall back to the curated
    # common_names.json (catalogs/data/common_names.json) which fills in
    # the popular names OpenNGC doesn't carry (Wizard Nebula, Heart
    # Nebula, etc.). Same precedence as `_resolve_target_meta`.
    common = entry.common_name or lookup_common_name(entry.canonical)
    if not common:
        # No friendly name at all -> show no display block so the UI
        # falls back to the user's stored target name.
        return None
    return ProjectDisplay(name=common, canonical=entry.canonical)


class SuggestedAdditions(BaseModel):
    """Sessions on the same patch of sky as the project (same catalog object,
    or frames that overlap, so other mosaic panels count) that aren't yet
    bound to it. Surfaced inline on the project-detail response so the
    "+ Add N more sessions?" banner renders on first paint without a second
    roundtrip.

    Empty lists when there are no such sessions. `suggestions_token` is a
    stable hash of the sorted session_ids so the UI can scope a dismissal to
    the current set: capture a new session and the token changes, the banner
    reappears."""

    model_config = ConfigDict(extra="forbid")

    session_ids: list[int]
    session_count: int
    frame_count: int
    integration_seconds: float
    suggestions_token: str
    joining_automatically: list[int] = Field(default_factory=list)
    """For a target master with the keeper on: the suggested sessions it will
    add on its own once their night has settled (server/masters.py)."""


def _suggestions_for_project(
    conn: sqlite3.Connection,
    existing_session_ids: list[str],
    feet: dict[int, coverage.Footprint] | None = None,
) -> SuggestedAdditions:
    """Find sessions that could stack with the project and aren't in it yet:
    those reachable from the project's sessions through `_same_sky` links
    (same catalog object, or overlapping frames, chained), among sessions
    with the project's stacking fields. `feet` lets a caller building many
    projects compute the footprints once.
    """
    empty = SuggestedAdditions(
        session_ids=[],
        session_count=0,
        frame_count=0,
        integration_seconds=0.0,
        suggestions_token="",
    )
    existing: set[int] = set()
    for sid in existing_session_ids:
        try:
            existing.add(int(sid))
        except (ValueError, TypeError):
            continue
    if not existing:
        return empty

    # Reference session: any of the project's existing sessions defines the
    # stacking fields (instrument, camera, filter, gain, binning) that PATCH
    # would later enforce. We suggest only sessions that match all of them, so
    # the user never sees a "+ Add 3 sessions" banner that would 400. Keep in
    # sync with job_builder.COMPAT_FIELDS; `exptime` is deliberately absent
    # because the calibrate node handles mixed exposures via per-bin darks.
    placeholders = ",".join("?" for _ in existing)
    compat_reference = conn.execute(
        f"""
        SELECT instrument, camera, filter, gain, binning
        FROM sessions WHERE id IN ({placeholders})
        LIMIT 1
        """,  # noqa: S608  (ids are ints)
        list(existing),
    ).fetchone()
    if compat_reference is None:
        return empty
    fields = ("instrument", "camera", "filter", "gain", "binning")
    rows = {
        int(r["id"]): r
        for r in conn.execute(
            "SELECT id, instrument, camera, filter, gain, binning, exptime, "
            "frame_count, failed_count FROM sessions"
        )
    }
    def same(f: str, a, b) -> bool:
        # 'DWARFIII' and 'DWARF 3' are one scope (the firmware renamed it).
        if f == "instrument" and a and b:
            return canon_instrument(a) == canon_instrument(b)
        return a == b

    # Same bar as masters: a short or mostly failed session isn't offered.
    stackable = stackable_session_ids(conn)
    pool = {
        sid
        for sid, r in rows.items()
        if sid in stackable
        and sid not in existing
        and all(same(f, r[f], compat_reference[f]) for f in fields)
    }
    if not pool:
        return empty
    canon = _session_canonicals(conn)
    feet = coverage.footprints(conn) if feet is None else feet
    out_ids = sorted(_sky_region(existing, pool, canon, feet) - existing)
    if not out_ids:
        return empty
    frames = 0
    integration = 0.0
    for sid in out_ids:
        r = rows[sid]
        usable = max(0, (r["frame_count"] or 0) - (r["failed_count"] or 0))
        frames += r["frame_count"] or 0
        if r["exptime"] is not None and usable > 0:
            integration += float(r["exptime"]) * usable
    # Stable hash over the sorted id list: a new captured session changes
    # the token, banner reappears even if the user previously dismissed.
    import hashlib as _hashlib

    token = _hashlib.sha1(",".join(str(i) for i in out_ids).encode("utf-8")).hexdigest()[:16]
    return SuggestedAdditions(
        session_ids=out_ids,
        session_count=len(out_ids),
        frame_count=frames,
        integration_seconds=integration,
        suggestions_token=token,
    )


def _attach_preview(project_dict: dict) -> dict:
    """Resolve a (preview_hash, preview_port) pair for the project so
    the UI can render a thumbnail without a second roundtrip.

    Walks history newest-to-oldest, starting at current_seq, and picks
    the first job with outputs. This means a failed retweak still
    shows the last good render — important because the projects list
    is the user's at-a-glance "what does each of my stacks look like"
    view, not a status board.

    Picks the same output the project detail page uses: the port
    named 'image' if present, otherwise the first output. Leaves the
    fields off when nothing in history has outputs yet — UI falls
    back to an inline version chip in that case.
    """
    history = project_dict.get("history") or []
    current_seq = project_dict.get("current_seq", 0)
    cover_seq = project_dict.get("cover_seq")
    # If the user pinned a cover, try it first. Then fall back through
    # the auto-pick chain (current pointer, then earlier history, then
    # later) so a stale cover (e.g. its cache was evicted) still
    # produces a thumbnail instead of an empty slot.
    seq_order: list[int] = []
    if cover_seq is not None:
        seq_order.append(cover_seq)
    seq_order.extend(
        [current_seq]
        + list(range(current_seq - 1, -1, -1))
        + list(range(current_seq + 1, len(history)))
    )
    by_seq = {h["seq"]: h for h in history}
    for seq in seq_order:
        entry = by_seq.get(seq)
        if entry is None:
            continue
        record = job_manager.get(entry["job_id"])
        if record is None or not record.outputs:
            continue
        outputs = record.outputs
        port = "image" if "image" in outputs else next(iter(outputs))
        ref = outputs.get(port)
        # An evicted picture is a dead link; fall back to an older version.
        if ref is None or not job_manager.cache.is_committed(ref.node_hash):
            continue
        project_dict["preview_hash"] = ref.node_hash
        project_dict["preview_port"] = port
        return project_dict
    return project_dict


def _attach_history_status(project_dict: dict) -> None:
    """Mark history entries whose underlying job ended in `failed` so the
    UI can outline them. Successful, queued, and running entries get no
    flag; the strip only needs to highlight the bad ones."""
    for entry in project_dict.get("history") or []:
        record = job_manager.get(entry["job_id"])
        if record is not None and record.status == "failed":
            entry["failed"] = True


def _integration_seconds_for_sessions(
    conn: sqlite3.Connection, session_ids: list[str]
) -> float | None:
    """Sum usable integration time for `session_ids`.

    Returns None when total is 0 (no sessions, no exptime, no usable frames).
    """
    if not session_ids:
        return None
    try:
        ids = [int(s) for s in session_ids]
    except (ValueError, TypeError):
        return None
    if not ids:
        return None
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT exptime, frame_count, failed_count FROM sessions WHERE id IN ({placeholders})",
        ids,
    ).fetchall()
    total = 0.0
    for r in rows:
        if r["exptime"] is None:
            continue
        usable = max(0, (r["frame_count"] or 0) - (r["failed_count"] or 0))
        total += float(r["exptime"]) * usable
    return total if total > 0 else None


def _attach_history_quality(project_dict: dict, conn: sqlite3.Connection) -> None:
    """Attach a quality_summary to each history entry.

    Looks up the job's quality blob (written at completion) and builds a
    small summary dict with the metrics the history strip needs to rank
    versions against each other. Missing or non-image jobs get None.
    """
    for entry in project_dict.get("history") or []:
        record = job_manager.get(entry["job_id"])
        quality = record.quality if record is not None else None

        if quality is None:
            entry["quality_summary"] = None
            continue

        bg = quality.get("background") or {}
        sharpness = quality.get("sharpness") or {}

        # Resolve session_ids for this history entry's job. The job stores
        # session_ids in the embedded Job payload.
        session_ids: list[str] = []
        if record is not None:
            session_ids = record.job.session_ids or []
        integration = _integration_seconds_for_sessions(conn, session_ids)

        entry["quality_summary"] = {
            "noise": bg.get("sigma"),
            "sharpness": sharpness.get("laplacian_variance"),
            "fwhm_px": sharpness.get("fwhm_px"),
            "integration_s": integration,
        }


def _suggestions_payload(
    conn: sqlite3.Connection,
    session_ids: list[str],
    master: dict | None,
    feet: dict[int, coverage.Footprint] | None = None,
) -> dict | None:
    """Suggestions for the project response; null when there are none, so the
    UI's "render the banner" check is a single null guard."""
    suggestions = _suggestions_for_project(conn, session_ids, feet)
    if not suggestions.session_ids:
        return None
    if master is not None and get_setting(
        SETTING_SCOPE_AUTO_STACK, False, db_path=job_manager.db_path
    ):
        suggestions.joining_automatically = will_join(
            conn, master["key"], suggestions.session_ids
        )
    return suggestions.model_dump(mode="json")


def _project_to_response(
    project, conn: sqlite3.Connection, feet: dict[int, coverage.Footprint] | None = None
) -> dict:
    payload = project.to_public_dict()
    _attach_preview(payload)
    _attach_history_status(payload)
    _attach_history_quality(payload, conn)
    session_ids = payload.get("source_session_ids") or []
    payload["capture"] = _capture_for_project(conn, session_ids).model_dump(mode="json")
    # Target masters (server/masters.py) are kept up to date by the server.
    payload["master"] = master_projects(conn).get(project.id)
    display = _display_for_project(conn, session_ids)
    payload["display"] = display.model_dump(mode="json") if display else None
    # Suggestions are sessions on the same patch of sky (same object or
    # overlapping frames).
    payload["suggested_additions"] = _suggestions_payload(
        conn, session_ids, payload["master"], feet
    )
    # Surface latest available template version so the UI can show / enable
    # the "Upgrade template" button only when there's something to move to.
    try:
        latest = load_template(project.template.id)
        payload["latest_template_version"] = latest.version
    except TemplateNotFound:
        payload["latest_template_version"] = project.template.version
    return payload


# Fields the list leaves out: the template, base job and overrides are
# only for the editor, and the history is most of the payload (a long
# project has hundreds of versions). GET /api/projects/{id} has them all.
_LIST_OMIT = ("template", "base_job", "current_overrides", "history")


def _project_list_entry(
    project,
    conn: sqlite3.Connection,
    feet: dict[int, coverage.Footprint],
    masters: dict,
) -> dict:
    payload = project.to_public_dict()
    _attach_preview(payload)
    record = job_manager.get(payload["current_job_id"])
    payload["current_failed"] = record is not None and record.status == "failed"
    payload["version_count"] = len(payload["history"])
    for key in _LIST_OMIT:
        payload.pop(key, None)
    session_ids = payload.get("source_session_ids") or []
    payload["capture"] = _capture_for_project(conn, session_ids).model_dump(mode="json")
    payload["master"] = masters.get(project.id)
    display = _display_for_project(conn, session_ids)
    payload["display"] = display.model_dump(mode="json") if display else None
    payload["suggested_additions"] = _suggestions_payload(
        conn, session_ids, payload["master"], feet
    )
    return payload


@app.get("/api/projects")
def list_projects(conn: DBDep) -> list[dict]:
    """Every project, newest first, without the editor-only fields
    (template, base job, overrides, version history). Open one project
    for those."""
    feet = coverage.footprints(conn)
    masters = master_projects(conn)
    out = [_project_list_entry(p, conn, feet, masters) for p in project_manager.list()]
    out.sort(key=lambda p: p["updated_at"], reverse=True)
    return out


@app.get("/api/projects/{project_id}")
def get_project(project_id: str, conn: DBDep) -> dict:
    project = project_manager.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    return _project_to_response(project, conn)


def _record_target_image(
    conn: sqlite3.Connection, canonical: str, project_id: str | None, seq: int | None
) -> None:
    conn.execute(
        """
        INSERT INTO target_images (canonical, project_id, seq, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (canonical) DO UPDATE SET
            project_id = excluded.project_id,
            seq = excluded.seq,
            updated_at = excluded.updated_at
        """,
        (canonical, project_id, seq, datetime.now(UTC).isoformat()),
    )
    conn.commit()


def _delete_target_image(conn: sqlite3.Connection, canonical: str) -> None:
    _target_image_path(canonical).unlink(missing_ok=True)
    conn.execute("DELETE FROM target_images WHERE canonical = ?", (canonical,))
    conn.commit()


def _target_image_root() -> Path:
    return astrolab_home() / "target_images"


def _target_image_path(canonical: str) -> Path:
    return sky_thumbs.custom_image_path(_target_image_root(), canonical)


@app.patch(
    "/api/projects/{project_id}",
    responses={400: {"description": "the name is empty"}},
)
def patch_project(project_id: str, req: PatchProjectRequest, conn: DBDep) -> dict:
    """Apply param overrides (and optionally toggle draft_mode), submit a new
    job, and append a history entry. Returns the updated project.

    Description is metadata: it's persisted without submitting a new
    job. We honor "description supplied" vs "omitted" via the request's
    `model_fields_set` so descriptionless PATCHes are still idempotent.

    A description-only PATCH (no overrides, no draft_mode toggle) skips
    the override-merge / job-submit path entirely so the autosave-on-blur
    UX doesn't kick the pipeline.
    """
    description_supplied = "description" in req.model_fields_set
    name_supplied = req.name is not None
    overrides_supplied = "overrides" in req.model_fields_set
    draft_supplied = "draft_mode" in req.model_fields_set
    force_supplied = "force" in req.model_fields_set and req.force

    try:
        if name_supplied:
            project_manager.rename(project_id, req.name)
        # Metadata-only patch (description, name): skip overrides/job
        # submission entirely. Without this, autosave-on-blur would tear
        # down the in-flight job and queue a redundant new one.
        metadata_only = not (overrides_supplied or draft_supplied or force_supplied)
        if metadata_only and (description_supplied or name_supplied):
            if description_supplied:
                project = project_manager.set_description(project_id, req.description)
            else:
                project = project_manager.get(project_id)
                if project is None:
                    raise ProjectNotFound(project_id)
        else:
            project = project_manager.patch(
                project_id,
                overrides=req.overrides,
                draft_mode=req.draft_mode,
                label=req.label,
                force=req.force,
                session=req.session,
            )
            if description_supplied:
                # Combined edit: persist the note alongside the override.
                project = project_manager.set_description(project_id, req.description)
    except ProjectNotFound as exc:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _project_to_response(project, conn)


class QuickPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """The project's full overrides as the editor has them now (not a diff)."""
    max_edge: int = Field(default=quick_preview.DEFAULT_EDGE, ge=96, le=4096)
    region: tuple[float, float, float, float] | None = None
    """Render only this part of the picture, (x0, y0, x1, y1) as fractions of its width and
    height with y down, at full size unless it is wider than max_edge. For zoomed-in views."""


def _preview_base(project) -> tuple[Path, str]:
    """The cached starting image for the quick preview: the current version's
    if its job got that far, else the newest older version's."""
    split = quick_preview.finishing_split(project.template)
    if split is None:
        raise quick_preview.NoBase("this template has no finishing steps to preview")
    _, node_id, port = split
    entries = sorted(
        project.history, key=lambda h: (h.seq != project.current_seq, -h.seq)
    )
    for entry in entries:
        record = job_manager.get(entry.job_id)
        node_hash = record.node_hashes.get(node_id) if record else None
        if not node_hash:
            continue
        manifest = job_manager.cache.load_outputs(node_hash)
        if manifest and port in manifest and manifest[port].path.exists():
            return manifest[port].path, node_hash
    raise quick_preview.NoBase("no version has been rendered far enough yet")


def _final_image(project) -> Path | None:
    """The newest version's finished picture, when it is still in the cache."""
    for entry in sorted(project.history, key=lambda h: h.seq, reverse=True):
        record = job_manager.get(entry.job_id)
        ref = (record.outputs or {}).get("image") if record else None
        if ref is not None and Path(ref.path).is_file():
            return Path(ref.path)
    return None


@app.post(
    "/api/projects/{project_id}/quick-preview",
    response_class=Response,
    responses={
        200: {"content": {"image/jpeg": {}}, "description": "the preview"},
        404: {"description": "unknown project"},
        409: {"description": "nothing rendered far enough to preview yet"},
    },
)
def quick_preview_image(project_id: str, req: QuickPreviewRequest) -> Response:
    """Render the finishing steps with these overrides on a small copy of the
    image, in well under a second (server/quick_preview.py)."""
    project = project_manager.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    try:
        path, node_hash = _preview_base(project)
        jpeg = quick_preview.render(
            path, node_hash, project.template, req.overrides, req.max_edge, req.region
        )
    except quick_preview.NoBase as exc:
        final = _final_image(project) if is_demo() else None
        if final is None:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        jpeg = look(final, req.overrides, req.max_edge)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class SetCoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seq: int | None = None


@app.put("/api/projects/{project_id}/cover")
def set_project_cover(project_id: str, req: SetCoverRequest, conn: DBDep) -> dict:
    """Pin the history seq used as this project's cover image. Pass
    seq=null to clear (the Projects list falls back to the auto pick:
    the latest entry with outputs)."""
    try:
        project = project_manager.set_cover(project_id, req.seq)
    except ProjectNotFound as exc:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _project_to_response(project, conn)


@app.post("/api/projects/{project_id}/upgrade_template")
def upgrade_project_template(project_id: str, conn: DBDep) -> dict:
    """Move the project to the latest version of its current template.

    The on-disk template YAML may have advanced past what's frozen on the
    project row; this endpoint reloads the YAML, validates the version
    moves forward, runs `migrate_param_overrides` to carry user overrides
    forward where possible, and submits a fresh render against the new
    template.

    Per-node cache keys do not include `template_version`, so nodes whose
    identity (id, kind, version, params, input edges) is unchanged will
    cache-hit on the next render. Only inserted, removed, or rewired
    nodes recompute.

    Returns the updated project plus a `dropped_overrides` field listing
    any overrides that didn't survive the migration (removed node /
    removed param).
    """
    project = project_manager.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    try:
        latest = load_template(project.template.id)
    except TemplateNotFound as exc:
        raise HTTPException(
            status_code=404,
            detail=f"template {project.template.id!r} not found on disk",
        ) from exc
    if latest.version <= project.template.version:
        raise HTTPException(
            status_code=409,
            detail=(
                f"project is already on the latest template version "
                f"(v{project.template.version}); on-disk template is "
                f"v{latest.version}"
            ),
        )
    try:
        updated, new_job_id, dropped = project_manager.upgrade_template(
            project_id, new_template=latest
        )
    except ProjectNotFound as exc:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.info(
        "project template upgraded: %s v%d job=%s dropped=%d",
        project_id,
        updated.template.version,
        new_job_id,
        len(dropped),
    )
    response = _project_to_response(updated, conn)
    response["dropped_overrides"] = dropped
    response["new_job_id"] = new_job_id
    return response


@app.post("/api/projects/{project_id}/revert/{seq}")
def revert_project(project_id: str, seq: int, conn: DBDep) -> dict:
    """Move the current pointer to history seq `seq`. No new job; the prior
    history entry's job_id is what the UI displays."""
    try:
        project = project_manager.revert(project_id, seq)
    except ProjectNotFound as exc:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _project_to_response(project, conn)


@app.delete("/api/projects/{project_id}")
def delete_project_endpoint(project_id: str) -> dict:
    """Remove a project and any cache entries it owns alone. Shared entries
    are left in place — purging them would invalidate other projects."""
    if project_manager.get(project_id) is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    # Cancel any in-flight job before pulling state out from under it.
    rec = project_manager.get(project_id)
    if rec is not None:
        for entry in rec.history:
            job_manager.cancel(entry.job_id)
    evicted, freed = delete_project(project_id, job_manager.cache, db_path=job_manager.db_path)
    project_manager.forget(project_id)
    log.info(
        "project deleted: %s evicted=%d freed=%d",
        project_id,
        evicted,
        freed,
    )
    return {"evicted_count": evicted, "bytes_freed": freed}


@app.delete("/api/projects/{project_id}/cache")
def purge_project_cache_endpoint(project_id: str, keep_outputs: bool = False) -> dict:
    """Evict the project's owned cache entries without deleting the
    project itself. With keep_outputs=true, terminal-output hashes
    survive (the user keeps the saved final image, loses the
    intermediates)."""
    if project_manager.get(project_id) is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    evicted, freed = purge_project_cache(
        job_manager.cache,
        project_id,
        keep_outputs=keep_outputs,
        db_path=job_manager.db_path,
    )
    return {"evicted_count": evicted, "bytes_freed": freed}


@app.get("/api/projects/{project_id}/cache")
def project_cache_dry_run(project_id: str, keep_outputs: bool = False) -> dict:
    """Preview the eviction the matching DELETE would perform, without
    actually evicting. Used by the Manage Sessions modal's live diff so
    the user sees `~X GB will be evicted` while toggling sessions.

    Reuses the same reachability scan as the real purge path; the only
    difference is we tally bytes instead of calling cache.evict().
    """
    if project_manager.get(project_id) is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    from server.storage import (
        _conn as _storage_conn,
    )
    from server.storage import (
        _terminal_output_hashes,
        build_reachability,
    )

    with _storage_conn(job_manager.db_path) as conn:
        entries, _ = build_reachability(conn, job_manager.cache)
        keep_hashes = _terminal_output_hashes(conn, project_id) if keep_outputs else set()
    evicted = 0
    bytes_to_free = 0
    for h, e in entries.items():
        if e.owners != {project_id}:
            continue
        if h in keep_hashes:
            continue
        evicted += 1
        bytes_to_free += e.bytes
    return {"evicted_count": evicted, "bytes_to_free": bytes_to_free}


@app.get("/api/projects/{project_id}/suggestions")
def get_project_suggestions(project_id: str, conn: DBDep) -> dict:
    """Return sessions on the project's patch of sky (same object, or frames
    that overlap) that aren't yet bound to it.

    Mirrors the `suggested_additions` block carried on the main project
    DTO; exposed separately so the UI can re-fetch after a swap without
    a full project reload.
    """
    project = project_manager.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    return _suggestions_for_project(conn, project.source_session_ids).model_dump(mode="json")


class PatchProjectSessionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_ids: list[int]
    """Full new id list, replace semantics. Empty is rejected with 400."""
    auto_render: bool = True
    """Kick off a render right after the swap. Set False to defer; the
    project's history pointer still advances so the swap is visible
    immediately, the user just doesn't pay for a pipeline run yet."""


@app.patch("/api/projects/{project_id}/sessions")
def patch_project_sessions(project_id: str, req: PatchProjectSessionsRequest, conn: DBDep) -> dict:
    """Replace the project's source-session set.

    Gates in order: same-target (every session shares the project's
    canonical_group), calibration-compat (build_from_sessions enforces
    this), non-empty.

    On success: build a fresh Job pinned to the project's current
    template_id+template_version (no silent template upgrade, that's
    issue #61's slice), evict the project's owned cache, append a
    `swap_sessions` history entry with the new id list + frame count +
    integration time, optionally kick a render. Response carries the
    evicted bytes/count so the UI can confirm what happened.
    """
    project = project_manager.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    if not req.session_ids:
        # A project with zero sessions is nonsense; bail out clearly
        # rather than building an empty Job that would crash deep in
        # the pipeline.
        raise HTTPException(status_code=400, detail="session_ids must not be empty")

    new_ids = sorted(set(req.session_ids))
    # Verify every proposed session exists, then enforce the same-target
    # gate against the project's canonical_group. The shared helper
    # handles the canonical-vs-canonical comparison so the POST and
    # PATCH endpoints (and the suggestions filter) all agree on what
    # "same target" means.
    for sid in new_ids:
        row = conn.execute(
            "SELECT 1 FROM sessions WHERE id = ?", (sid,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"session {sid} not found")
    _assert_sessions_share_sky(
        conn,
        new_ids,
        project_session_ids=[int(x) for x in project.source_session_ids if str(x).isdigit()],
    )

    # Pin template id+version: a swap must NOT silently upgrade the
    # template even if a newer version is on disk. The granularity-rip
    # work in #61 will introduce explicit template upgrades.
    template = project.template
    calibration = project.base_job.calibration

    try:
        new_base_job = build_from_sessions(conn, new_ids, template, calibration)
    except (CalibrationMissing, TooFewFrames, IncompatibleSessions) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except JobBuildError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Capture the eviction stats BEFORE the swap so we can report what
    # the cache nuke freed; purge then runs against the current owner
    # set (the project's prior session bundle still owns the entries
    # at this point).
    from server.storage import (
        _conn as _storage_conn,
    )
    from server.storage import (
        _terminal_output_hashes,
        build_reachability,
    )

    with _storage_conn(job_manager.db_path) as scan:
        entries, _ = build_reachability(scan, job_manager.cache)
        keep_hashes = _terminal_output_hashes(scan, project_id)
    pre_evict_count = 0
    pre_evict_bytes = 0
    for h, e in entries.items():
        if e.owners != {project_id}:
            continue
        if h in keep_hashes:
            continue
        pre_evict_count += 1
        pre_evict_bytes += e.bytes

    # Aggregate frame count + integration time for the new bundle so
    # the swap_sessions history snapshot carries everything a future
    # revert / audit might want without re-querying the catalog.
    ph = ",".join("?" for _ in new_ids)
    agg_row = conn.execute(
        f"""
        SELECT
          SUM(frame_count) AS frames,
          SUM(failed_count) AS failed,
          MIN(started_at) AS started_at,
          MAX(ended_at) AS ended_at
        FROM sessions WHERE id IN ({ph})
        """,
        new_ids,
    ).fetchone()
    integration_total = 0.0
    int_rows = conn.execute(
        f"""
        SELECT exptime, frame_count, failed_count
        FROM sessions WHERE id IN ({ph})
        """,
        new_ids,
    ).fetchall()
    for r in int_rows:
        usable = max(0, (r["frame_count"] or 0) - (r["failed_count"] or 0))
        if r["exptime"] is not None and usable > 0:
            integration_total += float(r["exptime"]) * usable

    snapshot = {
        "session_ids": new_ids,
        "frame_count": int(agg_row["frames"] or 0),
        "failed_count": int(agg_row["failed"] or 0),
        "integration_seconds": integration_total,
    }

    try:
        project, new_job_id = project_manager.swap_sessions(
            project_id,
            new_base_job=new_base_job,
            new_session_ids=[str(s) for s in new_ids],
            snapshot=snapshot,
            auto_render=req.auto_render,
        )
    except ProjectNotFound as exc:  # pragma: no cover - guarded above
        raise HTTPException(status_code=404, detail=f"project {project_id} not found") from exc

    # Free the project's intermediates (the per-night stacks of the old
    # session set dominate), but keep every version's saved outputs: they
    # are the pictures the Projects list and the version strip show, and
    # the new render may fail or take a while. Purging them too left a
    # project with no picture at all while its re-render ran (or failed).
    evicted, freed = purge_project_cache(
        job_manager.cache,
        project_id,
        keep_outputs=True,
        db_path=job_manager.db_path,
    )
    log.info(
        "project sessions swapped: %s sessions=%s evicted=%d freed=%d job=%s",
        project_id,
        new_ids,
        evicted,
        freed,
        new_job_id,
    )

    response = _project_to_response(project, conn)
    response["evicted_count"] = evicted
    response["evicted_bytes"] = freed
    response["new_job_id"] = new_job_id
    return response


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


@app.get("/api/storage")
def get_storage() -> dict:
    """System-wide storage snapshot: total cache bytes and a
    per-project breakdown of owned vs shared bytes."""
    snap = system_storage(job_manager.cache, db_path=job_manager.db_path)
    return {
        "total_bytes": snap.total_bytes,
        "entry_count": snap.entry_count,
        "cache_root": snap.cache_root,
        "cache_disk": {
            "total_bytes": snap.cache_disk.total_bytes,
            "used_bytes": snap.cache_disk.used_bytes,
            "free_bytes": snap.cache_disk.free_bytes,
        },
        "per_project": [
            {
                "project_id": p.project_id,
                "name": p.name,
                "updated_at": p.updated_at,
                "owned_bytes": p.owned_bytes,
                "shared_bytes": p.shared_bytes,
                "entry_count": p.entry_count,
            }
            for p in snap.per_project
        ],
    }


@app.get("/api/storage/nas")
def get_nas_storage() -> dict:
    """What takes up space on the NAS, by kind, from the last background walk.
    `last` is null until the first walk finishes; `measuring` is true while one runs."""
    return nas_usage.snapshot()


@app.post("/api/storage/nas/refresh", status_code=202)
def refresh_nas_storage() -> dict:
    """Start a new walk of the NAS. It takes a minute or more on a large share."""
    return {"started": nas_usage.refresh(), **nas_usage.snapshot()}


@app.get("/api/settings/gaia")
def get_gaia_catalog() -> dict:
    """The local Gaia catalogue Siril plate solves against: installed or not, its size
    on disk, where it is, and the progress of an install under way."""
    return gaia.status()


@app.post("/api/settings/gaia/install", status_code=202)
def install_gaia_catalog() -> dict:
    """Download and unpack the catalogue (1.1 GB down, about 3 GB on disk) in the
    background. Poll GET /api/settings/gaia for progress. Siril runs started afterwards
    use it; no restart needed."""
    started = gaia.start_install()
    return {"started": started, **gaia.status()}


@app.post("/api/settings/gaia/cancel")
def cancel_gaia_install() -> dict:
    """Stop an install under way and discard the partial download."""
    return {"cancelled": gaia.cancel(), **gaia.status()}


@app.delete("/api/settings/gaia")
def remove_gaia_catalog() -> dict:
    """Delete the installed catalogue. Plate solves go back to the slow online service."""
    if gaia.installing:
        raise HTTPException(status_code=409, detail="An install is running; cancel it first.")
    return {"removed": gaia.remove(), **gaia.status()}


@app.get("/api/storage/local")
def get_local_storage() -> dict:
    """What takes up the disk the cache lives on, by kind, from the last
    background walk (server/local_usage.py). `last` is null until it finishes."""
    return local_usage.snapshot()


@app.post("/api/storage/local/refresh", status_code=202)
def refresh_local_storage() -> dict:
    """Start a new walk of the local disk. It takes a few seconds."""
    return {"started": local_usage.refresh(), **local_usage.snapshot()}


@app.get("/metrics", include_in_schema=False)
def get_metrics() -> Response:
    """Prometheus scrape endpoint."""
    return Response(render_metrics(job_manager), media_type=METRICS_CONTENT_TYPE)


@app.get("/api/system")
def get_system() -> dict:
    """Host telemetry for the dashboard: CPU/mem/disk/GPU and job stats."""
    return collect_system_metrics(job_manager, project_lookup=project_manager.project_for_job)


class CleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_bytes: int | None = None
    """Override the configured budget for this run. Defaults to whatever's
    in settings (or DEFAULT_CACHE_MAX_BYTES if unset)."""


@app.post("/api/storage/cleanup")
def storage_cleanup(req: CleanupRequest | None = None) -> dict:
    """Run an eviction pass against the configured (or override) budget."""
    if req and req.max_bytes is not None:
        max_bytes = req.max_bytes
    else:
        max_bytes = int(
            get_setting(
                SETTING_CACHE_MAX_BYTES,
                default_cache_max_bytes_for(job_manager.cache.root),
                db_path=job_manager.db_path,
            )
        )
    result = run_cleanup(job_manager.cache, max_bytes=max_bytes, db_path=job_manager.db_path)
    log.info(
        "storage cleanup: evicted=%d freed=%d remaining=%d over_budget=%s skipped_in_use=%d",
        result.evicted_count,
        result.bytes_freed,
        result.bytes_remaining,
        result.over_budget,
        result.skipped_in_use_count,
    )
    return {
        "evicted_count": result.evicted_count,
        "bytes_freed": result.bytes_freed,
        "bytes_remaining": result.bytes_remaining,
        "over_budget": result.over_budget,
        "skipped_in_use_count": result.skipped_in_use_count,
        "max_bytes": max_bytes,
    }


@app.get("/api/settings")
def get_settings() -> dict:
    # cache_root_override is what's persisted; cache_root_active is what
    # the running process is actually using. They differ when the user
    # changed the override since the last server restart — the UI uses
    # the gap to render a 'restart required' hint.
    persisted_root = get_setting(SETTING_CACHE_ROOT_OVERRIDE, None, db_path=job_manager.db_path)
    capture_root = get_setting(SETTING_CAPTURE_ROOT, None, db_path=job_manager.db_path)
    site_lat = get_setting(SETTING_SITE_LATITUDE, None, db_path=job_manager.db_path)
    site_lon = get_setting(SETTING_SITE_LONGITUDE, None, db_path=job_manager.db_path)
    site_elev = get_setting(SETTING_SITE_ELEVATION_M, None, db_path=job_manager.db_path)
    return {
        SETTING_CACHE_MAX_BYTES: int(
            get_setting(
                SETTING_CACHE_MAX_BYTES,
                default_cache_max_bytes_for(job_manager.cache.root),
                db_path=job_manager.db_path,
            )
        ),
        SETTING_CACHE_ROOT_OVERRIDE: persisted_root,
        "cache_root_active": str(job_manager.cache.root),
        SETTING_CAPTURE_ROOT: capture_root,
        **_nas_settings(),
        SETTING_SITE_LATITUDE: (float(site_lat) if site_lat is not None else None),
        SETTING_SITE_LONGITUDE: (float(site_lon) if site_lon is not None else None),
        SETTING_SITE_ELEVATION_M: (float(site_elev) if site_elev is not None else None),
    }


def _nas_settings() -> dict:
    """The NAS folder in effect, where it comes from, and whether it is mounted."""
    configured = get_setting(SETTING_NAS_ROOT, None, db_path=job_manager.db_path)
    root = nas_root(job_manager.db_path)
    if configured is not None:
        source = "setting" if str(configured).strip() else "off"
    else:
        source = "environment" if root is not None else None
    return {
        SETTING_NAS_ROOT: str(root) if root is not None else None,
        "nas_root_source": source,
        "nas_reachable": bool(root is not None and root.is_dir()),
    }


class ScopeConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    token: str | None = None
    """None keeps the stored token. '' clears it."""


def _scope_client() -> ScopeServiceClient | None:
    url = get_setting(SETTING_SCOPE_URL, None, db_path=job_manager.db_path)
    if not url:
        return None
    token = get_setting(SETTING_SCOPE_TOKEN, None, db_path=job_manager.db_path)
    return ScopeServiceClient(url, token or None)


def _mirror_root() -> Path | None:
    root = get_setting(SETTING_CAPTURE_ROOT, None, db_path=job_manager.db_path)
    return Path(root) if root else None


def _scan_after_copy() -> None:
    root = _mirror_root()
    if root is None:
        return
    # Set first: a running scan checks it as it ends, so these files are not missed.
    _scan_again.set()
    if scan_state.start():
        _launch_scan(root)


POINTING_PAIRS_MAX = 500


def _store_pointing(pair: dict) -> None:
    """Keep each slew's motor angles with its target, to learn the scope's compass mapping."""
    pairs = get_setting(SETTING_SCOPE_POINTING, [], db_path=job_manager.db_path) or []
    pairs.append(pair)
    set_setting(SETTING_SCOPE_POINTING, pairs[-POINTING_PAIRS_MAX:], db_path=job_manager.db_path)


scope_observer = Observer(on_pointed=_store_pointing)


@app.get("/api/scope/pointing")
def get_scope_pointing() -> list[dict]:
    return get_setting(SETTING_SCOPE_POINTING, [], db_path=job_manager.db_path) or []


master_keeper = MasterKeeper(
    job_manager.db_path or default_db_path(),
    project_manager,
    lambda: bool(get_setting(SETTING_SCOPE_AUTO_STACK, False, db_path=job_manager.db_path)),
)


@app.get("/api/target-masters")
def get_masters() -> dict:
    """Target masters: what the keeper would do now (a dry run) and its last pass."""
    return {
        "enabled": bool(
            get_setting(SETTING_SCOPE_AUTO_STACK, False, db_path=job_manager.db_path)
        ),
        "last": master_keeper.last,
        "plan": [a.as_dict() for a in master_keeper.plan()],
    }


@app.post("/api/target-masters/run")
def run_masters() -> dict:
    """Create and extend target masters now instead of waiting for the next pass."""
    return master_keeper.run()


@app.get("/api/morning")
def get_morning(conn: DBDep, night: str | None = None) -> dict:
    """Last night (or `night`, YYYY-MM-DD): targets shot, what was kept, what each master gained."""
    payload = morning(conn, project_manager.get, job_manager.get, night)
    for t in payload["targets"]:
        for m in t["masters"]:
            project = project_manager.get(m["project_id"])
            advice = _master_advice(conn, project) if project else None
            m["advice"] = advice["advice"] if advice else None
    return payload


def _stacked_output(project) -> tuple[str, Path] | None:
    """The newest linear stack among the project's renders."""
    for entry in sorted(project.history, key=lambda h: h.seq, reverse=True):
        record = job_manager.get(entry.job_id)
        ref = (record.outputs or {}).get("stacked") if record else None
        if ref is not None:
            return ref.node_hash, Path(ref.path)
    return None


def _plan_filter_kind(t: dict) -> str | None:
    """The filter a plan row shoots with, as coverage.filter_kind names it."""
    cand = Candidate(
        t.get("name") or "", 0.0, 0.0, t.get("object_type"), t.get("filter"),
        t.get("exposure_s"), t.get("gain"), t.get("goal_hours"),
    )
    return coverage.filter_kind(scope_plan.capture_settings(cand).filter)


def _plan_rows_for(
    plan_targets: list[dict], name: str, canonical: str | None, filter_name: str | None
) -> list[dict]:
    """The plan rows that shoot a master's target: the row of that name or catalog
    object, or every panel of its mosaic, through the master's filter."""

    def same_object(t: dict) -> bool:
        if t.get("name") == name:
            return True
        hit = openngc_enrich(t.get("name"))
        return bool(canonical and hit and hit.canonical == canonical)

    kind = coverage.filter_kind(filter_name)
    rows = [
        t for t in plan_targets
        if same_object(t) and (kind is None or _plan_filter_kind(t) == kind)
    ]
    if not rows:
        return []
    mosaic = rows[0].get("mosaic")
    if mosaic:
        return [t for t in plan_targets if t.get("mosaic") == mosaic]
    return rows[:1]


def _master_advice(conn: sqlite3.Connection, project) -> dict | None:
    """Noise, SNR and what more hours would buy for one target master."""
    info = master_projects(conn).get(project.id)
    if info is None:
        return None
    ids = [int(s) for s in project.source_session_ids]
    marks = ",".join("?" * len(ids)) or "NULL"
    total_s = conn.execute(
        "SELECT COALESCE(SUM(usable_s), 0) FROM session_verdicts"  # noqa: S608
        f" WHERE session_id IN ({marks})",
        ids,
    ).fetchone()[0]
    stacked = _stacked_output(project)
    quality = None
    if stacked is not None:
        try:
            quality = measure_cached(*stacked)
        except Exception:
            log.warning("could not measure %s", stacked[1], exc_info=True)
    target = conn.execute(
        "SELECT name, resolved_canonical FROM targets WHERE id = ?", (info["target_id"],)
    ).fetchone()
    name = target["name"] if target else project.name
    canonical = target["resolved_canonical"] if target else None
    filter_name = info["key"].split("|")[3] or None
    plan_targets = get_setting(SETTING_SCOPE_TARGETS, [], db_path=job_manager.db_path) or []
    rows = _plan_rows_for(plan_targets, name, canonical, filter_name)
    snap = scope_scheduler.snapshot()
    time_on = snap.get("time_on_s") or snap.get("integrated_s", {})
    entry = openngc_enrich(canonical or coverage.base_name(name))
    # More time on a mosaic goes to every panel, so what it buys depends on a
    # panel's depth, not the whole mosaic's.
    panels = len(rows) if len(rows) > 1 else 1
    depth_s = total_s / panels
    return {
        "project_id": project.id,
        "name": project.name,
        "target": name,
        "common_name": (entry.common_name if entry else None) or lookup_common_name(name),
        "filter": filter_name,
        "panels": panels,
        "advice": advise(depth_s, quality).as_dict(),
        "plan": _plan_status(rows, time_on, depth_s) if rows else None,
    }


def _plan_status(rows: list[dict], time_on: dict, total_s: float) -> dict:
    """Where a master's target stands in the scheduler, and what the rest of its
    goal buys. A mosaic is as far along as its thinnest panel."""
    shot_h = min(time_on.get(t["name"], 0.0) for t in rows) / 3600
    goals = [t.get("goal_hours") for t in rows]
    goal = None if any(g is None for g in goals) else min(goals)
    remaining_h = max(0.0, goal - shot_h) if goal else None
    mosaic = rows[0].get("mosaic") if len(rows) > 1 else None
    return {
        "name": mosaic or rows[0]["name"],
        "names": [t["name"] for t in rows],
        "mosaic": mosaic,
        "goal_hours": goal,
        "shot_hours": shot_h,
        "remaining_hours": remaining_h,
        "remaining_noise_drop": (
            noise_drop(total_s, remaining_h * 3600) if remaining_h else None
        ),
    }


@app.get("/api/projects/{project_id}/export")
def export_project(project_id: str, kind: Literal["image", "stacked"] = "image") -> FileResponse:
    """Download the current render at full resolution (PNG), or its linear stack (FITS)."""
    project = project_manager.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    by_seq = {h.seq: h for h in project.history}
    order = [project.current_seq] + sorted((s for s in by_seq if s != project.current_seq),
                                           reverse=True)
    for seq in order:
        record = job_manager.get(by_seq[seq].job_id)
        ref = (record.outputs or {}).get(kind) if record else None
        if ref is not None and Path(ref.path).exists():
            path = Path(ref.path)
            stem = re.sub(r"[^\w .()-]+", "", project.name).strip() or "astrolab"
            date = (record.finished_at or "")[:10]
            name = f"{stem} v{seq + 1}{' ' + date if date else ''}{path.suffix}"
            return FileResponse(path, filename=name)
    raise HTTPException(status_code=404, detail=f"no {kind} output in cache for {project_id}")


@app.get("/api/target-masters/advice")
def get_master_advice(conn: DBDep, needs_time: bool = False) -> list[dict]:
    """Every target master with its noise and what more hours would buy, best gains first.

    needs_time: only masters worth more time that don't already have an hour
    or more planned in the scheduler (Tonight's list).
    """
    out = []
    for project in project_manager.list():
        a = _master_advice(conn, project)
        if a is not None:
            out.append(a)
    out.sort(key=lambda a: -a["advice"]["options"][1]["noise_drop"])
    if needs_time:
        # Already planned for a good while (no goal counts as open-ended):
        # suggesting more would only repeat the plan.
        out = [a for a in out if needs_more_time(a["advice"]["verdict"], a["plan"])]
    return out


class MoreDataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: float = Field(gt=0, le=50)


@app.post("/api/target-masters/{project_id}/more")
def queue_more_data(project_id: str, req: MoreDataRequest, conn: DBDep) -> dict:
    """Ask the scheduler for `hours` more of this master's target: raise its goal, or add it."""
    project = project_manager.get(project_id)
    advice = _master_advice(conn, project) if project else None
    if advice is None:
        raise HTTPException(status_code=404, detail=f"no target master {project_id}")
    names = advice["plan"]["names"] if advice["plan"] else [advice["target"]]
    entry = openngc_enrich(names[0])
    ids = [int(s) for s in project.source_session_ids]
    marks = ",".join("?" * len(ids)) or "NULL"
    exposures = conn.execute(
        f"SELECT exptime, COUNT(*) n FROM sessions WHERE id IN ({marks})"  # noqa: S608
        " GROUP BY exptime ORDER BY n DESC",
        ids,
    ).fetchall()
    # Goals count the time the plan shows (shot under the name, plus same-filter
    # sessions over it), so the new goal starts from that. A mosaic's panels
    # each get the hours.
    snap = scope_scheduler.snapshot()
    time_on = snap.get("time_on_s") or snap.get("integrated_s", {})
    target = None

    def raise_goals(targets: list[dict]) -> list[dict]:
        nonlocal target
        for name in names:
            targets, queued = queue_more(
                targets,
                time_on,
                name=name,
                more_h=req.hours,
                ra_deg=entry.ra_deg if entry else None,
                dec_deg=entry.dec_deg if entry else None,
                object_type=entry.object_type if entry else None,
                filter_name=advice["filter"],
                exposure_s=int(exposures[0]["exptime"]) if exposures else 30,
                common_name=entry.common_name if entry else None,
            )
            target = target or queued
        return targets

    try:
        _edit_plan(raise_goals)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"target": target, "advice": _master_advice(conn, project)}


def _purged_folders() -> set[str]:
    """Sessions the mirror must not copy again and the scope cleaner may free:
    scrap the curator deleted, and folders whose reference copy is on the NAS."""
    with _db() as conn:
        return purged_names(conn) | archived_names(conn)


curator = Curator(
    job_manager.db_path or default_db_path(),
    _mirror_root,
    nas_root,
    lambda: bool(get_setting(SETTING_SCRAP_PURGE, False, db_path=job_manager.db_path)),
)


class ScrapPurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@app.get("/api/curator")
def get_curator() -> dict:
    """The curator's last pass and a dry run: the scrap folders a purge would delete."""
    plan = curator.plan()
    return {
        "purge_enabled": bool(get_setting(SETTING_SCRAP_PURGE, False, db_path=job_manager.db_path)),
        "last": curator.last,
        "scrap": [p.as_dict() for p in plan],
        "scrap_bytes": sum(p.bytes for p in plan),
        "scrap_nas_bytes": sum(p.nas_bytes for p in plan),
    }


@app.put("/api/curator/purge")
def set_scrap_purge(req: ScrapPurgeRequest) -> dict:
    """Turn automatic deletion of scrap capture folders on or off."""
    set_setting(SETTING_SCRAP_PURGE, req.enabled, db_path=job_manager.db_path)
    return {"purge_enabled": req.enabled}


nas_backup = NasBackup(
    nas_root,
    _mirror_root,
    job_manager.db_path or default_db_path(),
    lambda: job_manager.cache.root,
)
nas_usage = NasUsage(
    nas_root,
    load=lambda: get_setting(SETTING_NAS_USAGE, None, db_path=job_manager.db_path),
    save=lambda v: set_setting(SETTING_NAS_USAGE, v, db_path=job_manager.db_path),
)
local_usage = LocalUsage(
    lambda: job_manager.cache.root,
    _mirror_root,
    load=lambda: get_setting(SETTING_LOCAL_USAGE, None, db_path=job_manager.db_path),
    save=lambda v: set_setting(SETTING_LOCAL_USAGE, v, db_path=job_manager.db_path),
)
scope_mirror = Mirror(
    get_client=_scope_client,
    get_root=_mirror_root,
    load_baseline=lambda: get_setting(
        SETTING_SCOPE_MIRROR_BASELINE, None, db_path=job_manager.db_path
    ),
    save_baseline=lambda names: set_setting(
        SETTING_SCOPE_MIRROR_BASELINE, names, db_path=job_manager.db_path
    ),
    on_copied=_scan_after_copy,
    get_purged=lambda: _purged_folders(),
)


scope_cleaner = Cleaner(
    _scope_client,
    _mirror_root,
    notify=make_notifier(
        lambda: get_setting(SETTING_SCOPE_ALERT_URL, None, db_path=job_manager.db_path)
    ),
    get_purged=lambda: _purged_folders(),
)


def _scope_site():
    vals = [
        get_setting(k, None, db_path=job_manager.db_path)
        for k in (SETTING_SITE_LATITUDE, SETTING_SITE_LONGITUDE, SETTING_SITE_ELEVATION_M)
    ]
    if vals[0] is None or vals[1] is None:
        return None
    return sky.observer_location(float(vals[0]), float(vals[1]), float(vals[2] or 0))


def _scope_targets() -> list[Candidate]:
    rows = get_setting(SETTING_SCOPE_TARGETS, [], db_path=job_manager.db_path) or []
    return [
        Candidate(
            r["name"],
            r["ra_deg"],
            r["dec_deg"],
            r.get("object_type"),
            r.get("filter"),
            r.get("exposure_s"),
            r.get("gain"),
            r.get("goal_hours"),
        )
        for r in rows
    ]


_weather_cache: dict = {"at": 0.0, "outlook": None}


def _scope_outlook() -> weather.Outlook | None:
    loc = _scope_site()
    if loc is None:
        return None
    if time.time() - _weather_cache["at"] > 900 or _weather_cache["outlook"] is None:
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M")
        _weather_cache["outlook"] = weather.outlook(
            float(loc.lat.deg), float(loc.lon.deg), now_iso
        )
        _weather_cache["at"] = time.time()
    return _weather_cache["outlook"]


def _scope_warning() -> str | None:
    o = _scope_outlook()
    return o.reason if o and o.warn else None


@app.get("/api/scope/weather")
def scope_weather() -> dict:
    if is_demo():
        return DEMO_WEATHER
    try:
        o = _scope_outlook()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"forecast failed: {exc}") from exc
    if o is None:
        raise HTTPException(status_code=400, detail="site location not set")
    return dataclasses.asdict(o)


scope_skymap = SkyMap(
    lambda: get_setting(SETTING_SCOPE_SKYMAP, {}, db_path=job_manager.db_path),
    lambda cells: set_setting(SETTING_SCOPE_SKYMAP, cells, db_path=job_manager.db_path),
)

def _skyline():
    """Houses and trees from the panorama, when its scan has a compass."""
    return pano_sky.load_skyline(scope_pano.folder())


scope_scheduler = Scheduler(
    _scope_client,
    _scope_site,
    _scope_targets,
    scope_observer,
    get_warning=_scope_warning,
    notify=make_notifier(
        lambda: get_setting(SETTING_SCOPE_ALERT_URL, None, db_path=job_manager.db_path)
    ),
    load_progress=lambda: get_setting(SETTING_SCOPE_PROGRESS, {}, db_path=job_manager.db_path),
    save_progress=lambda p: set_setting(SETTING_SCOPE_PROGRESS, p, db_path=job_manager.db_path),
    skymap=scope_skymap,
    skyline=lambda: _skyline(),
    rescue_share=lambda target: _live_rescue_share(target),
    library=lambda c, filt, since: _library_time(c, filt, since),
)

_LIBRARY_TTL_S = 120
_library_cache: dict[str, Any] = {"at": -_LIBRARY_TTL_S, "since": None, "sessions": []}


def _library_time(
    c: Candidate, filter_name: str | None, since: float | None
) -> coverage.TargetTime:
    """A plan target's time in the library through its filter: its own
    sessions and others covering it. Read every couple of minutes; the
    scheduler's tally of tonight covers the gap."""
    cache = _library_cache
    if time.monotonic() - cache["at"] > _LIBRARY_TTL_S or cache["since"] != since:
        with _db() as conn:
            cache["sessions"] = coverage.shot_sessions(conn, since)
        cache["at"], cache["since"] = time.monotonic(), since
    return coverage.target_time(cache["sessions"], c.name, c.ra_deg, c.dec_deg, filter_name)


def _live_rescue_share(target: str) -> float | None:
    with _db() as conn:
        return live_rescue_share(conn, target)


class ScopeAlertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str


@app.put("/api/scope/alerts")
def put_scope_alerts(req: ScopeAlertRequest) -> dict:
    """Set the webhook for scheduler alerts. An empty url turns alerts off."""
    url = req.url.strip()
    if url and not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url must start with http:// or https://")
    set_setting(SETTING_SCOPE_ALERT_URL, url or None, db_path=job_manager.db_path)
    return {"alert_url_set": bool(url)}



class ScopeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    ra_deg: float = Field(ge=0, lt=360)
    dec_deg: float = Field(ge=-90, le=90)
    object_type: str | None = None
    # Every filter name a DWARF model uses. The scheduler swaps in the nearest one the scope has.
    filter: Literal["vis", "astro", "duo"] | None = None
    exposure_s: int | None = Field(None, ge=1, le=600)
    gain: int | None = Field(None, ge=0)
    goal_hours: float | None = Field(None, gt=0)
    display_name: str | None = None
    common_name: str | None = None
    mosaic: str | None = None
    """Name of the mosaic this target is a panel of."""


_plan_lock = threading.RLock()
"""Held while the plan (SETTING_SCOPE_TARGETS) is read, changed and written back."""


def _edit_plan(change: Callable[[list[dict]], list[dict]]) -> list[dict]:
    """Change the stored plan in one step, so two edits at once both count."""
    with _plan_lock:
        rows = get_setting(SETTING_SCOPE_TARGETS, [], db_path=job_manager.db_path) or []
        rows = change(rows)
        set_setting(SETTING_SCOPE_TARGETS, rows, db_path=job_manager.db_path)
        return rows


class PlanChanges(BaseModel):
    """Settings of a plan target. A field left out stays; null goes back to automatic."""

    model_config = ConfigDict(extra="forbid")
    filter: Literal["vis", "astro", "duo"] | None = None
    exposure_s: int | None = Field(None, ge=1, le=600)
    gain: int | None = Field(None, ge=0)
    goal_hours: float | None = Field(None, gt=0)


class PlanPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: list[str] = Field(min_length=1)
    changes: PlanChanges


@app.post("/api/scope/plan")
def add_plan_target(req: ScopeTarget) -> dict:
    """Put one target at the end of the plan. One that is already there stays as it is."""

    def add(rows: list[dict]) -> list[dict]:
        if any(r["name"] == req.name for r in rows):
            return rows
        return [*rows, req.model_dump()]

    return {"targets": _edit_plan(add)}


@app.patch("/api/scope/plan", responses={404: {"description": "a name is not in the plan"}})
def patch_plan_targets(req: PlanPatchRequest) -> dict:
    """Change settings of the named plan targets (every panel, for a mosaic)."""
    changes = req.changes.model_dump(exclude_unset=True)

    def patch(rows: list[dict]) -> list[dict]:
        missing = set(req.names) - {r["name"] for r in rows}
        if missing:
            raise HTTPException(
                status_code=404, detail=f"not in the plan: {', '.join(sorted(missing))}"
            )
        return [{**r, **changes} if r["name"] in req.names else r for r in rows]

    return {"targets": _edit_plan(patch)}


@app.delete("/api/scope/plan")
def delete_plan_targets(name: Annotated[list[str], Query(min_length=1)]) -> dict:
    """Take the named targets off the plan. Frames already shot stay."""
    return {"targets": _edit_plan(lambda rows: [r for r in rows if r["name"] not in name])}


class ScopeAutoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    targets: list[ScopeTarget] | None = None
    auto_stack: bool | None = None


@app.put("/api/scope/auto")
def put_scope_auto(req: ScopeAutoRequest) -> dict:
    """Turn the all-night scheduler on or off. Optionally replace the target list."""
    if req.targets is not None:
        rows = [t.model_dump() for t in req.targets]
        _edit_plan(lambda _: rows)
    set_setting(SETTING_SCOPE_AUTO, req.enabled, db_path=job_manager.db_path)
    if req.auto_stack is not None:
        set_setting(SETTING_SCOPE_AUTO_STACK, req.auto_stack, db_path=job_manager.db_path)
    scope_scheduler.enabled = req.enabled
    return {
        "scheduler": scope_scheduler.snapshot(),
        "auto_stack": bool(
            get_setting(SETTING_SCOPE_AUTO_STACK, False, db_path=job_manager.db_path)
        ),
        "alert_url_set": bool(
            get_setting(SETTING_SCOPE_ALERT_URL, None, db_path=job_manager.db_path)
        ),
        "targets": get_setting(SETTING_SCOPE_TARGETS, [], db_path=job_manager.db_path),
    }


class MosaicPanel(BaseModel):
    index: int
    ra_deg: float
    dec_deg: float


class MosaicPlan(BaseModel):
    panels: list[MosaicPanel]
    width_deg: float
    """East-west extent of the whole mosaic."""
    height_deg: float
    frame_width_deg: float
    frame_height_deg: float


_MAX_PANELS_PER_SIDE = 6


def _mosaic_plan(ra_deg: float, dec_deg: float, cols: int, rows: int, overlap: float) -> MosaicPlan:
    try:
        panels = coverage.plan_mosaic(ra_deg, dec_deg, cols, rows, overlap)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    w, h = coverage.TELE_W_DEG, coverage.TELE_H_DEG
    return MosaicPlan(
        panels=[MosaicPanel(index=p.index, ra_deg=p.ra_deg, dec_deg=p.dec_deg) for p in panels],
        width_deg=w + (cols - 1) * w * (1 - overlap),
        height_deg=h + (rows - 1) * h * (1 - overlap),
        frame_width_deg=w,
        frame_height_deg=h,
    )


class MosaicRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    """The mosaic's name; panels are named '<name> · panel i/n'."""
    ra_deg: float = Field(ge=0, lt=360)
    dec_deg: float = Field(ge=-90, le=90)
    cols: int = Field(ge=1, le=_MAX_PANELS_PER_SIDE)
    rows: int = Field(ge=1, le=_MAX_PANELS_PER_SIDE)
    overlap: float = Field(0.2, ge=0.1, le=0.5)
    object_type: str | None = None
    """Picks the filter, as for a single target: a nebula's panels shoot duo-band."""
    common_name: str | None = None


def _without_mosaic(rows: list[dict], name: str) -> list[dict]:
    return [r for r in rows if r.get("mosaic") != name]


@app.put("/api/scope/mosaic", responses={400: {"description": "the grid does not fit"}})
def put_scope_mosaic(req: MosaicRequest) -> dict:
    """Put a mosaic's panels on the auto list, replacing an earlier grid of the
    same name. The scheduler shoots them like any target, so panels with the
    least time come first. Their nights stack with every other session that
    overlaps them (server/masters.py)."""
    if req.cols * req.rows < 2:
        raise HTTPException(status_code=400, detail="a mosaic needs at least two panels")
    name = coverage.safe_name(req.name)
    if not name:
        raise HTTPException(status_code=400, detail="the mosaic needs a name in plain letters")
    plan = _mosaic_plan(req.ra_deg, req.dec_deg, req.cols, req.rows, req.overlap)
    n = len(plan.panels)
    panels = [
        ScopeTarget(
            name=coverage.panel_name(name, p.index, n),
            ra_deg=p.ra_deg,
            dec_deg=p.dec_deg,
            object_type=req.object_type,
            display_name=coverage.panel_name(name, p.index, n),
            common_name=req.common_name,
            mosaic=name,
        ).model_dump()
        for p in plan.panels
    ]
    rows = _edit_plan(lambda rows: _without_mosaic(rows, name) + panels)
    return {"targets": rows, "plan": plan.model_dump()}


@app.delete("/api/scope/mosaic")
def delete_scope_mosaic(name: str) -> dict:
    """Take a mosaic's panels off the auto list. Frames already shot stay."""
    removed = 0

    def drop(rows: list[dict]) -> list[dict]:
        nonlocal removed
        kept = _without_mosaic(rows, name)
        removed = len(rows) - len(kept)
        return kept

    return {"targets": _edit_plan(drop), "removed": removed}


class CoverageEntry(BaseModel):
    session_id: int
    target: str
    filter: str | None
    night: str
    ra_deg: float
    dec_deg: float
    width_deg: float
    height_deg: float
    usable_s: float
    """Kept exposure time; 0 until the curator has judged the session."""


@app.get("/api/sky/coverage", response_model=list[CoverageEntry])
def get_sky_coverage(conn: DBDep) -> list[CoverageEntry]:
    """Where every session's frames landed on the sky, for the atlas."""
    feet = coverage.footprints(conn)
    if not feet:
        return []
    usable = {
        r[0]: r[1] or 0.0
        for r in conn.execute(
            "SELECT session_id, usable_s FROM session_verdicts WHERE verdict = 'keep'"
        )
    }
    out = []
    for r in conn.execute(
        "SELECT s.id, t.name, s.filter, s.started_at"
        " FROM sessions s JOIN targets t ON t.id = s.target_id"
    ):
        f = feet.get(r[0])
        if f is None:
            continue
        out.append(
            CoverageEntry(
                session_id=r[0],
                target=r[1],
                filter=r[2],
                night=(r[3] or "")[:10],
                ra_deg=f.ra_deg,
                dec_deg=f.dec_deg,
                width_deg=f.width_deg,
                height_deg=f.height_deg,
                usable_s=usable.get(r[0], 0.0),
            )
        )
    return out


def _scope_state() -> dict:
    client = _scope_client()
    if client is None:
        return {"configured": False, "reachable": False}
    state = {
        "mirror": scope_mirror.snapshot(),
        "observe": scope_observer.snapshot(),
        "scheduler": scope_scheduler.snapshot(),
        "targets": get_setting(SETTING_SCOPE_TARGETS, [], db_path=job_manager.db_path),
        "auto_stack": bool(
            get_setting(SETTING_SCOPE_AUTO_STACK, False, db_path=job_manager.db_path)
        ),
        "alert_url_set": bool(
            get_setting(SETTING_SCOPE_ALERT_URL, None, db_path=job_manager.db_path)
        ),
        "configured": True,
        "url": client.base_url,
        "has_token": bool(client.token),
        "reachable": False,
    }
    try:
        info = client.info()
        state.update(
            reachable=True,
            service=info.get("service"),
            spec_version=info.get("spec_version"),
            capabilities=info.get("capabilities", []),
            capture=capture_options(info),
        )
        if client.has("status"):
            state["status"] = client.call("getStatus")
    except ScopeServiceError as exc:
        state.update(error=str(exc), error_code=exc.code)
    return state


@app.get("/api/scope")
def get_scope() -> dict:
    return _scope_state()


@app.put("/api/scope")
def put_scope(req: ScopeConfigRequest) -> dict:
    url = req.url.strip()
    if url and not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url must start with http:// or https://")
    set_setting(SETTING_SCOPE_URL, url or None, db_path=job_manager.db_path)
    if req.token is not None:
        set_setting(SETTING_SCOPE_TOKEN, req.token.strip() or None, db_path=job_manager.db_path)
    return _scope_state()


class ObserveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    ra_deg: float = Field(ge=0, lt=360)
    dec_deg: float = Field(ge=-90, le=90)
    frames: int = Field(30, ge=1, le=500)
    exposure_s: int = Field(15, ge=1, le=600)
    gain: int = Field(60, ge=0)
    filter: Literal["vis", "astro", "duo"] | None = None
    object_type: str | None = None


@app.post("/api/scope/observe", status_code=202)
def observe(req: ObserveRequest) -> dict:
    """Start prepare, calibrate, slew, and capture in the background."""
    client = _scope_client()
    if client is None:
        raise HTTPException(status_code=400, detail="no scope service configured")
    try:
        missing = [c for c in ("goto", "capture") if not client.has(c)]
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if missing:
        detail = f"service lacks capability: {', '.join(missing)}"
        raise HTTPException(status_code=400, detail=detail)
    try:
        candidate = Candidate(
            req.name, req.ra_deg, req.dec_deg, req.object_type,
            filter=req.filter, exposure_s=req.exposure_s,
        )
        cs = capture_settings(candidate, capture_options(service_info(client)))
        scope_observer.start(
            client, req.name, req.ra_deg, req.dec_deg, req.frames, cs.exposure_s, req.gain,
            cs.filter,
        )
    except ObserveBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"target": req.name}


@app.get("/api/scope/preview")
def scope_preview() -> Response:
    if is_demo():
        return showcase("stack.jpg", {"X-Scope-Session": "demo"})
    client = _scope_client()
    if client is None:
        raise HTTPException(status_code=400, detail="no scope service configured")
    try:
        found = stack_preview(client)
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if found is None:
        raise HTTPException(status_code=404, detail="no stack yet")
    session, jpeg = found
    return Response(jpeg, media_type="image/jpeg", headers={"X-Scope-Session": session})


scope_pano = PanoScanner(astrolab_home() / "pano")


def _require_dwarf3_angles(client: ScopeServiceClient) -> None:
    """The panorama and the horizon trace send motor angles measured on a DWARF 3 (172.5 is up)."""
    model = str(((service_info(client) or {}).get("service") or {}).get("model") or "")
    if model and not model.startswith("DWARF 3"):
        raise HTTPException(
            status_code=400,
            detail=f"this needs the DWARF 3's motor angles, and the scope is a {model}",
        )


@app.post("/api/scope/pano", status_code=202)
def start_scope_pano(tele_covered: bool = False) -> dict:
    """Scan with the wide camera. Needs the Sun down or the tele lens covered."""
    client = _scope_client()
    loc = _scope_site()
    if client is None or loc is None:
        raise HTTPException(status_code=400, detail="scope service and site location are needed")
    try:
        missing = [c for c in ("pointing", "preview") if not client.has(c)]
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if missing:
        detail = f"service lacks capability: {', '.join(missing)}"
        raise HTTPException(status_code=400, detail=detail)
    _require_dwarf3_angles(client)
    if scope_scheduler.enabled:
        raise HTTPException(status_code=409, detail="turn off Run all night before a scan")
    if scope_trace.busy():
        raise HTTPException(status_code=409, detail="the scope is tracing the horizon")
    try:
        scan = scope_pano.start(client, loc, latitude=float(loc.lat.deg), tele_covered=tele_covered)
    except PanoRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": scan}


@app.get("/api/scope/pano")
def get_scope_pano() -> dict:
    """The scan: running (with progress), stitching, done (with how the stitch went), failed.

    image_version changes whenever the panorama is written again, so a page asks for the new
    one instead of reusing the picture it already holds for the same scan.
    """
    snap = scope_pano.snapshot()
    path = scope_pano.pano_path()
    if path is not None:
        snap["image_version"] = int(path.stat().st_mtime_ns // 1_000_000)
    return snap


scope_trace = HorizonTrace()


@app.post("/api/scope/pano/trace", status_code=202)
def start_scope_trace(tele_covered: bool = False) -> dict:
    """Walk the tele along the panorama's skyline, pausing at each point, to watch live.

    A rough end-to-end check: if the tele frame follows the rooflines and treetops, the
    panorama, its compass and the horizon agree with the scope. Needs the Sun down or the
    tele covered; points near the Sun are skipped either way.
    """
    client = _scope_client()
    loc = _scope_site()
    folder = scope_pano.folder()
    if client is None or loc is None:
        raise HTTPException(status_code=400, detail="scope service and site location are needed")
    if folder is None or not (folder / "fit.json").is_file():
        raise HTTPException(status_code=404, detail="no panorama to trace")
    _require_dwarf3_angles(client)
    if scope_scheduler.enabled:
        raise HTTPException(status_code=409, detail="turn off Run all night first")
    if scope_pano.snapshot()["state"] == "running":
        raise HTTPException(status_code=409, detail="the scope is scanning")
    try:
        status = client.call("getStatus") or {}
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if status.get("busy_elsewhere") or (status.get("job") or {}).get("state") == "running":
        raise HTTPException(status_code=409, detail="the scope is capturing, stop it first")
    try:
        points = scope_trace.start(client, folder, loc, tele_covered=tele_covered)
    except TraceRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"points": points}


@app.get("/api/scope/pano/trace")
def get_scope_trace() -> dict:
    """The trace: running (point done/total, and where it is), done, stopped, failed."""
    return scope_trace.snapshot()


@app.post("/api/scope/pano/trace/stop")
def stop_scope_trace() -> dict:
    """Stop after the current point."""
    scope_trace.stop()
    return scope_trace.snapshot()


@app.post("/api/scope/pano/stitch", status_code=202)
def restitch_scope_pano() -> dict:
    """Stitch the last scan again without moving the scope."""
    loc = _scope_site()
    try:
        scan = scope_pano.restitch(float(loc.lat.deg) if loc is not None else None)
    except PanoRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": scan}


def _pano_folder_done():
    folder = scope_pano.folder()
    if folder is None or not (folder / "pano.jpg").is_file():
        raise HTTPException(status_code=404, detail="no panorama yet")
    return folder


@app.get("/api/scope/pano/image")
def get_scope_pano_image() -> FileResponse:
    """The panorama, equirectangular, cropped to the altitudes the scan saw."""
    path = _pano_folder_done() / "pano.jpg"
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.get("/api/scope/pano/sky")
def get_scope_pano_sky(layer: str = "auto") -> Response:
    """The sky mask over the whole sphere, as a grayscale PNG.

    layer=auto is what the sky test found (255 sky, 0 not, 128 not seen); layer=edits is the
    hand fixes (0 none, 1 sky, 2 not sky).
    """
    folder = _pano_folder_done()
    if layer not in ("auto", "edits"):
        raise HTTPException(status_code=400, detail="layer is auto or edits")
    try:
        auto = pano_sky.load_auto(folder)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    img = auto if layer == "auto" else pano_sky.load_edits(folder, auto.shape)
    ok, png = cv2.imencode(".png", img)
    return Response(png.tobytes(), media_type="image/png", headers={"Cache-Control": "no-cache"})


@app.put("/api/scope/pano/sky")
async def put_scope_pano_sky(request: Request) -> dict:
    """Save the hand fixes (a PNG like layer=edits) and trace the horizon again."""
    folder = _pano_folder_done()
    data = np.frombuffer(await request.body(), np.uint8)
    edits = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE) if data.size else None
    try:
        auto = pano_sky.load_auto(folder)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if edits is None or edits.shape != auto.shape:
        raise HTTPException(status_code=400, detail=f"send a {auto.shape[1]}x{auto.shape[0]} PNG")
    pano_sky.save_edits(folder, edits)
    result = pano_sky.save_horizon(folder, scope_pano.snapshot().get("result") or {})
    return {"horizon": result}


@app.post("/api/scope/pano/sky/detect")
def detect_scope_pano_sky() -> dict:
    """Find the sky in the panorama again. Hand fixes are kept."""
    folder = _pano_folder_done()
    result = scope_pano.snapshot().get("result") or {}
    pano_sky.detect(folder, float(result.get("alt_top", 90.0)))
    return {"horizon": pano_sky.save_horizon(folder, result)}


@app.get("/api/scope/horizon")
def get_scope_horizon(compass_only: bool = True) -> dict:
    """What blocks the sky, from the panorama: altitude per degree of azimuth.

    The sky atlas needs true azimuths, so by default this needs a scan with a compass (the
    mount polar aligned). alt is null where the scan did not reach.
    """
    folder = scope_pano.folder()
    data = pano_sky.load_horizon(folder) if folder else None
    if data is None or (compass_only and not data.get("compass")):
        raise HTTPException(status_code=404, detail="no horizon with a compass yet")
    return data


scope_compass = CompassRun(_store_pointing)


@app.post("/api/scope/compass", status_code=202)
def start_scope_compass() -> dict:
    """Slew to a few sky points to learn the motor-to-compass mapping. Needs full dark."""
    client = _scope_client()
    loc = _scope_site()
    if client is None or loc is None:
        raise HTTPException(status_code=400, detail="scope service and site location are needed")
    try:
        missing = [c for c in ("setup", "goto") if not client.has(c)]
        status = client.call("getStatus") or {}
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if missing:
        detail = f"service lacks capability: {', '.join(missing)}"
        raise HTTPException(status_code=400, detail=detail)
    if scope_scheduler.enabled:
        raise HTTPException(status_code=409, detail="turn off Run all night first")
    if status.get("busy_elsewhere"):
        raise HTTPException(status_code=409, detail="the scope is busy with another capture")
    try:
        scope_compass.start(client, loc)
    except CompassRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return scope_compass.snapshot()


@app.get("/api/scope/compass")
def get_scope_compass() -> dict:
    return scope_compass.snapshot()


@app.get("/api/scope/skymap")
def get_scope_skymap() -> dict:
    """What the scheduler has learned about which parts of the sky the scope can see."""
    cells = scope_skymap.cells()
    patches = {k: {**v, "verdict": skymap_verdict(v)} for k, v in cells.items()}
    return {**scope_skymap.summary(), "patches": patches}


@app.delete("/api/scope/skymap")
def delete_scope_skymap() -> dict:
    """Forget what was learned, such as after moving the scope."""
    scope_skymap.clear()
    return scope_skymap.summary()


@app.get("/api/scope/skymap.svg")
def get_scope_skymap_svg() -> Response:
    """The learned patches on a sky map."""
    svg = skymap_svg(scope_skymap.cells(), scope_plan.MIN_ALT_DEG)
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})


scope_control = ScopeControl()


class ControlIn(BaseModel):
    action: str


@app.post("/api/scope/control", status_code=202)
def start_scope_control(req: ControlIn) -> dict:
    """Run a manual action: prepare, calibrate, autofocus, or close the barrel."""
    if req.action not in CONTROL_ACTIONS:
        raise HTTPException(status_code=400, detail=f"unknown action: {req.action}")
    client = _scope_client()
    if client is None:
        raise HTTPException(status_code=400, detail="no scope service configured")
    if scope_scheduler.enabled:
        raise HTTPException(status_code=409, detail="turn off Run all night first")
    busy = scope_observer.snapshot().get("state") == "running"
    busy = busy or scope_pano.snapshot()["state"] == "running" or scope_trace.busy()
    busy = busy or scope_compass.snapshot()["state"] == "running"
    if busy:
        raise HTTPException(status_code=409, detail="the scope is working on something else")
    try:
        status = client.call("getStatus") or {}
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if status.get("busy_elsewhere") or (status.get("job") or {}).get("state") == "running":
        raise HTTPException(status_code=409, detail="the scope is capturing, stop it first")
    try:
        scope_control.start(client, req.action)
    except ControlBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return scope_control.snapshot()


@app.get("/api/scope/control")
def get_scope_control() -> dict:
    return scope_control.snapshot()


@app.get("/api/scope/live/{camera}.mjpg")
async def get_scope_live(camera: str, request: Request) -> StreamingResponse:
    """Live video from a camera as MJPEG, for an <img>. Every viewer shares one reader.

    503 when the scope's video does not start (not prepared, or no RTSP, as on the fake
    scope); the page then falls back to stills from /api/scope/frame.
    """
    cam = scope_live.cameras.get(camera)
    if cam is None:
        raise HTTPException(status_code=404, detail="camera is wide or tele")
    if is_demo():
        raise HTTPException(status_code=503, detail="the demo has stills only")
    service = get_setting(SETTING_SCOPE_URL, None, db_path=job_manager.db_path)
    url = scope_live.rtsp_url(service, camera)
    if url is None:
        raise HTTPException(status_code=400, detail="no scope service configured")
    cam.watch(url)
    if not await scope_live.first_frame(cam, scope_live.FIRST_FRAME_S[camera]):
        cam.leave()
        raise HTTPException(status_code=503, detail=cam.error or "no picture from the scope yet")
    return StreamingResponse(
        scope_live.mjpeg(cam, request.is_disconnected),
        media_type=f"multipart/x-mixed-replace; boundary={scope_live.BOUNDARY}",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )


FRAME_FRESH_S = 5.0
_frame_locks = {"tele": threading.Lock(), "wide": threading.Lock()}
_frame_last: dict[str, tuple[float, bytes | str]] = {}


@app.get("/api/scope/frame")
def scope_frame(camera: str = Query("wide", pattern="^(tele|wide)$")) -> Response:
    """One live frame from the scope camera, for a quick look at the sky.

    Each grab opens the scope's video stream and waits for a keyframe, up to 70 seconds for
    the tele. Requests for the same camera share one grab, and a frame or failure from the
    last few seconds is reused, so open tabs and retries do not pile streams up on the scope.
    """
    if is_demo():
        return showcase(f"{camera}.jpg")
    with _frame_locks[camera]:
        last = _frame_last.get(camera)
        if last and time.monotonic() - last[0] < FRAME_FRESH_S:
            if isinstance(last[1], str):
                raise HTTPException(status_code=502, detail=last[1])
            return Response(last[1], media_type="image/jpeg")
        client = _scope_client()
        if client is None:
            raise HTTPException(status_code=400, detail="no scope service configured")
        try:
            if not client.has("preview"):
                raise HTTPException(status_code=400, detail="service lacks capability: preview")
            data = base64.b64decode(client.call("getFrame", {"camera": camera}, timeout=80)["data"])
        except ScopeServiceError as exc:
            _frame_last[camera] = (time.monotonic(), str(exc))
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        _frame_last[camera] = (time.monotonic(), data)
    return Response(data, media_type="image/jpeg")


@app.post("/api/scope/stop")
def stop_scope_capture() -> dict:
    client = _scope_client()
    if client is None:
        raise HTTPException(status_code=400, detail="no scope service configured")
    try:
        return client.call("stopCapture")
    except ScopeServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class PatchSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cache_max_bytes: int | None = None
    cache_root: str | None = None
    """A path on disk where the cache should live. Pass '' (empty string) to
    clear the override and fall back to the env-var / platform default. Takes
    effect on the next server restart — the running ContentCache won't move
    files from the old location."""
    capture_root: str | None = None
    """Where the user's raw captures live (Dwarf 3 SD copy, etc.). Pass ''
    to clear. Validated as: absolute, exists, readable. Effect is immediate
    — the next /api/scan call uses this path."""
    nas_root: str | None = None
    """The mounted NAS folder (server/nas_backup.py, server/archive.py). Pass ''
    to run without a NAS. Validated as: absolute, an existing writable folder.
    Unset, ASTROLAB_NAS_ROOT applies."""
    site_latitude: float | None = None
    """Observer latitude in decimal degrees, north positive. Range
    -90..90. Stored alongside longitude/elevation; the Tonight planner
    needs all three before it will compute alt/az."""
    site_longitude: float | None = None
    """Observer longitude in decimal degrees, east positive. Range
    -180..180."""
    site_elevation_m: float | None = None
    """Observer elevation in meters above sea level. Used for refraction
    correction in alt/az; non-negative. We don't enforce a hard upper
    bound, the highest plausible amateur site is Mauna Kea-ish at 4200m
    so anything past 9000m almost certainly indicates a unit confusion
    and we reject it."""


@app.patch("/api/settings")
def patch_settings(req: PatchSettingsRequest) -> dict:
    if req.cache_max_bytes is not None:
        if req.cache_max_bytes < MIN_CACHE_MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail="cache_max_bytes must be at least 1 GiB",
            )
        set_setting(SETTING_CACHE_MAX_BYTES, req.cache_max_bytes, db_path=job_manager.db_path)
    if req.cache_root is not None:
        new_root = req.cache_root.strip()
        if new_root == "":
            # Empty string = clear the override (restart -> default location).
            set_setting(SETTING_CACHE_ROOT_OVERRIDE, None, db_path=job_manager.db_path)
        else:
            # Validate: path must be absolute, must exist (or be createable),
            # must be writeable. Catch the typo cases at PATCH time so the
            # next restart doesn't fail.
            from pathlib import Path as _Path

            p = _Path(new_root).expanduser()
            if not p.is_absolute():
                raise HTTPException(
                    status_code=400,
                    detail=f"cache_root must be an absolute path, got {new_root!r}",
                )
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"cache_root path can't be created: {exc}",
                ) from exc
            if not os.access(p, os.W_OK):
                raise HTTPException(
                    status_code=400,
                    detail=f"cache_root {p} exists but isn't writable",
                )
            set_setting(
                SETTING_CACHE_ROOT_OVERRIDE,
                str(p.resolve()),
                db_path=job_manager.db_path,
            )
    if req.capture_root is not None:
        new_capture = req.capture_root.strip()
        if new_capture == "":
            set_setting(SETTING_CAPTURE_ROOT, None, db_path=job_manager.db_path)
        else:
            from pathlib import Path as _Path

            cp = _Path(new_capture).expanduser()
            if not cp.is_absolute():
                raise HTTPException(
                    status_code=400,
                    detail=f"capture_root must be an absolute path, got {new_capture!r}",
                )
            # Captures are read-only from astrolab's perspective; we don't
            # mkdir on the user's behalf — the directory must already exist
            # so a typo doesn't silently create an empty folder the rescan
            # then walks for nothing.
            if not cp.is_dir():
                raise HTTPException(
                    status_code=400,
                    detail=f"capture_root {cp} does not exist or isn't a directory",
                )
            if not os.access(cp, os.R_OK):
                raise HTTPException(
                    status_code=400,
                    detail=f"capture_root {cp} isn't readable",
                )
            set_setting(
                SETTING_CAPTURE_ROOT,
                str(cp.resolve()),
                db_path=job_manager.db_path,
            )
    if req.nas_root is not None:
        new_nas = req.nas_root.strip()
        if new_nas:
            np_ = Path(new_nas).expanduser()
            if not np_.is_absolute():
                raise HTTPException(
                    status_code=400, detail=f"nas_root must be an absolute path, got {new_nas!r}"
                )
            if not np_.is_dir():
                raise HTTPException(
                    status_code=400, detail=f"nas_root {np_} does not exist or isn't a folder"
                )
            if not os.access(np_, os.W_OK):
                raise HTTPException(status_code=400, detail=f"nas_root {np_} isn't writable")
            new_nas = str(np_.resolve())
        set_setting(SETTING_NAS_ROOT, new_nas, db_path=job_manager.db_path)
    if req.site_latitude is not None:
        if not -90.0 <= req.site_latitude <= 90.0:
            raise HTTPException(
                status_code=400,
                detail=f"site_latitude must be in [-90, 90], got {req.site_latitude}",
            )
        set_setting(
            SETTING_SITE_LATITUDE,
            float(req.site_latitude),
            db_path=job_manager.db_path,
        )
    if req.site_longitude is not None:
        if not -180.0 <= req.site_longitude <= 180.0:
            raise HTTPException(
                status_code=400,
                detail=f"site_longitude must be in [-180, 180], got {req.site_longitude}",
            )
        set_setting(
            SETTING_SITE_LONGITUDE,
            float(req.site_longitude),
            db_path=job_manager.db_path,
        )
    if req.site_elevation_m is not None:
        # Below sea level is fine (Dead Sea, etc.); past 9000m is almost
        # certainly a unit-confusion bug.
        if not -500.0 <= req.site_elevation_m <= 9000.0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"site_elevation_m must be in [-500, 9000] meters, got {req.site_elevation_m}"
                ),
            )
        set_setting(
            SETTING_SITE_ELEVATION_M,
            float(req.site_elevation_m),
            db_path=job_manager.db_path,
        )
    return get_settings()


# ---------------------------------------------------------------------------
# Tonight planner
# ---------------------------------------------------------------------------


class TonightEntry(BaseModel):
    """One row in the Tonight table.

    Sky positions are J2000/ICRS-aligned; alt/az are evaluated at the
    `at` query timestamp. `transit_local_iso` is the target's upper
    culmination during the night window in the site's wall-clock time
    (we encode the offset implied by the longitude so the UI doesn't
    have to redo the timezone math). `null` transit means the target
    doesn't culminate inside dusk-to-dawn at this site, in which case
    the UI just shows alt_now and lets the user decide."""

    model_config = ConfigDict(extra="forbid")

    name: str
    common_name: str | None = None
    object_type: str | None = None
    constellation: str | None = None
    ra_deg: float
    dec_deg: float
    magnitude: float | None = None
    messier: str | None = None
    size_arcmin: float | None = None
    """Major axis of the object, from OpenNGC."""
    minor_arcmin: float | None = None
    """Minor axis of the object, from OpenNGC."""
    pa_deg: float | None = None
    """Position angle of the major axis in degrees, north through east."""
    shot_s: float = 0.0
    """Kept exposure of every session whose frames cover the object's centre,
    whatever target they were shot under (mosaic panels included)."""
    score: float = 0.0
    """Rank in 0..1. Entries arrive sorted by this, highest first."""
    image_version: str | None = None
    """Set when the user chose an image for this target. It changes with
    each new image, so the UI adds it to the thumbnail URL."""
    alt_now_deg: float
    az_now_deg: float
    transit_utc: str | None = None
    """ISO 8601 UTC instant of the target's upper culmination during the
    night window, or null when it doesn't transit between dusk and dawn."""
    hours_above_min_alt: float
    session_count: int = 0
    """How many times the user has captured this target. Joined from the
    targets table by canonical name."""
    last_session_at: str | None = None
    alt_curve_deg: list[float] | None = None
    """Altitude samples in degrees, evenly spaced from `dusk_utc` to
    `dawn_utc` at `alt_curve_step_min` cadence (top-level field). Null
    when the night window is degenerate (polar day with no usable
    twilight). The UI renders this as a per-row sparkline."""
    skyline_curve_deg: list[float] | None = None
    """At the same samples, the altitude the target must clear where it
    stands then: the houses and trees the scope's panorama found, plus a
    margin for the tele frame (-90 where the scan did not reach). Null
    without a panorama with a compass. Hours up count only time above it."""


class TonightResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at_utc: str
    """The query timestamp echoed back, normalized to UTC ISO 8601."""
    site_latitude: float
    site_longitude: float
    site_elevation_m: float
    min_alt_deg: float
    max_magnitude: float
    dusk_utc: str | None
    """Astronomical (or nautical / civil fallback) twilight start, UTC.
    Null when the site is in 24h daylight (high-latitude polar summer)."""
    dawn_utc: str | None
    alt_curve_step_min: int
    """Spacing in minutes between consecutive samples in each entry's
    `alt_curve_deg` array. Constant within a response so the UI can
    reconstruct the time axis as dusk_utc + i * step."""
    skyline_scan: str | None = None
    """The panorama scan whose skyline was applied, or null."""
    entries: list[TonightEntry]


# The UI puts image_version in the URL, so a changed image gets a new URL.
_THUMB_HEADERS = {"Cache-Control": "public, max-age=2592000, immutable"}
_MAX_IMAGE_BYTES = 64 * 1024 * 1024


def _display_common_name(entry: CatalogEntry) -> str | None:
    """Curated name first, because OpenNGC lists odd ones first on some
    rows: 'Edward Young Star' for M 110."""
    return lookup_common_name(entry.messier or entry.canonical) or entry.common_name


@app.get(
    "/api/tonight/thumb",
    responses={
        404: {"description": "unknown target"},
        502: {"description": "imagery unavailable"},
    },
)
def get_tonight_thumb(name: str) -> Response:
    """JPEG thumbnail for a catalog target: the user's own image when one
    is set, or else a cutout of the DSS color survey."""
    entry = openngc_enrich(name)
    if entry is None or entry.ra_deg is None or entry.dec_deg is None:
        raise HTTPException(status_code=404, detail=f"unknown target {name!r}")
    custom = _target_image_path(entry.canonical)
    if custom.exists():
        return FileResponse(custom, media_type="image/jpeg", headers=_THUMB_HEADERS)
    try:
        jpeg = sky_thumbs.get_thumb(
            astrolab_home() / "sky_thumbs",
            entry.canonical,
            entry.ra_deg,
            entry.dec_deg,
            entry.size_arcmin,
        )
    except sky_thumbs.ThumbUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(jpeg, media_type="image/jpeg", headers=_THUMB_HEADERS)


@app.get(
    "/api/sky/hips/{path:path}",
    responses={
        404: {"description": "not a tile of the survey"},
        502: {"description": "imagery unavailable"},
    },
)
def get_sky_tile(path: str) -> Response:
    """A JPEG tile of the DSS color survey for the sky atlas, cached on disk.
    `path` is a HiPS path: `Norder3/Allsky.jpg` or `Norder5/Dir0/Npix123.jpg`."""
    if not sky_thumbs.valid_hips_path(path):
        raise HTTPException(status_code=404, detail=f"not a survey tile: {path!r}")
    try:
        jpeg = sky_thumbs.get_hips_file(astrolab_home() / "sky_hips", path)
    except sky_thumbs.ThumbUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if jpeg is None:
        raise HTTPException(status_code=404, detail=f"the survey has no {path!r}")
    return Response(jpeg, media_type="image/jpeg", headers=_THUMB_HEADERS)


@app.put(
    "/api/tonight/image",
    responses={
        400: {"description": "not a readable image"},
        404: {"description": "unknown target"},
        413: {"description": "file too large"},
    },
)
def put_tonight_image(
    name: str,
    conn: DBDep,
    data: Annotated[bytes, Body(media_type="application/octet-stream")],
) -> dict:
    """Store an uploaded image as the Tonight image of a target."""
    entry = openngc_enrich(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"unknown target {name!r}")
    if len(data) > _MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="image is larger than 64 MB")
    try:
        sky_thumbs.save_custom_image(_target_image_root(), entry.canonical, data)
    except sky_thumbs.InvalidImage as exc:
        raise HTTPException(status_code=400, detail="not a readable image") from exc
    _record_target_image(conn, entry.canonical, None, None)
    return {"target": entry.canonical}


@app.delete("/api/tonight/image", responses={404: {"description": "unknown target"}})
def delete_tonight_image(name: str, conn: DBDep) -> dict:
    """Go back to the survey image for a target."""
    entry = openngc_enrich(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"unknown target {name!r}")
    _delete_target_image(conn, entry.canonical)
    return {"target": entry.canonical}


@app.get("/api/tonight", response_model=TonightResponse)
def get_tonight(
    conn: DBDep,
    at: str | None = None,
    min_alt: float = 20.0,
    max_mag: float = 12.0,
    all_sky: bool = False,
    use_skyline: bool = True,
) -> TonightResponse:
    """List visible deep-sky targets for the configured site at time `at`.

    Site coords come from the settings KV; missing any of latitude /
    longitude / elevation is a 400 with a clear message rather than a
    silent fallback. We pick that strictness on purpose: silently
    defaulting to (0,0,0) would mean the user sees a list that's wrong
    by tens of degrees and has no idea why.

    `at` defaults to now (UTC). Targets must clear `min_alt` degrees at
    some point between dusk and dawn, or at `at` when the site has no
    night window, so the list reads the same at noon as at midnight. They
    must also be brighter than `max_mag` V-band. A named object with no
    catalog magnitude stays in, because large nebulae often lack one.
    Entries are sorted by `sky.target_score`.

    `all_sky` keeps the targets that stay below `min_alt` all night too,
    with a score of zero, for the sky atlas.

    With a panorama that has a compass, time behind the houses and trees
    it found does not count as up (`use_skyline=false` turns that off).
    """
    site_lat = get_setting(SETTING_SITE_LATITUDE, None, db_path=job_manager.db_path)
    site_lon = get_setting(SETTING_SITE_LONGITUDE, None, db_path=job_manager.db_path)
    site_elev = get_setting(SETTING_SITE_ELEVATION_M, None, db_path=job_manager.db_path)
    if site_lat is None or site_lon is None or site_elev is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "site location is not configured. Set site_latitude, "
                "site_longitude, and site_elevation_m on the Settings page "
                "before using the Tonight planner."
            ),
        )

    if at is None:
        at_utc = datetime.now(UTC)
    else:
        try:
            parsed = datetime.fromisoformat(at)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"at must be ISO 8601, got {at!r}",
            ) from exc
        at_utc = parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    loc = sky.observer_location(float(site_lat), float(site_lon), float(site_elev))
    window = sky.twilight_window(loc, at_utc)
    dusk_utc, dawn_utc = window if window is not None else (None, None)

    # Pull every target the user has captured, keyed by the OpenNGC
    # canonical id of the row it resolves to. This lets us join across
    # naming conventions: a targets-table row stored as "M 31" lights
    # up the catalog entry whose canonical is "NGC 224", because the
    # OpenNGC alias index maps both to the same row. Targets that don't
    # resolve to any catalog row are stored under their literal name as
    # a fallback (e.g. user-named regions OpenNGC doesn't cover).
    captured: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        """
        SELECT t.name AS name,
               t.resolved_canonical AS resolved_canonical,
               COUNT(s.id) AS session_count,
               MAX(s.started_at) AS last_session_at
        FROM targets t
        LEFT JOIN sessions s ON s.target_id = t.id
        GROUP BY t.id, t.name
        """
    ).fetchall():
        if row["session_count"] is None or row["session_count"] == 0:
            continue
        # Coalesce: scanner's auto canonical (may be set by either the
        # name path or the position path) -> fall back to enrich(name)
        # for callers that scanned before the resolve pass ever ran.
        # Whatever lands here is the join key for the captured-overlay
        # merge below.
        canonical: str | None = row["resolved_canonical"]
        if not canonical:
            catalog_hit = openngc_enrich(row["name"])
            canonical = catalog_hit.canonical if catalog_hit is not None else None
        key = canonical.strip().lower() if canonical else (row["name"] or "").strip().lower()
        captured[key] = {
            "session_count": row["session_count"] or 0,
            "last_session_at": row["last_session_at"],
        }

    shot = coverage.shot_sessions(conn)
    image_versions = {
        r["canonical"]: r["updated_at"]
        for r in conn.execute("SELECT canonical, updated_at FROM target_images").fetchall()
    }

    # Pre-filter the catalog to entries with usable RA/Dec/mag, then
    # batch the alt/az transform. astropy's vectorized AltAz call is
    # ~100x faster than per-entry calls on the full ~14k OpenNGC list.
    catalog_entries = openngc_all_entries()
    candidates = []
    for entry in catalog_entries:
        if entry.ra_deg is None or entry.dec_deg is None:
            continue
        if entry.magnitude is None:
            if _display_common_name(entry) is None and entry.messier is None:
                continue
        elif entry.magnitude > max_mag:
            continue
        candidates.append(entry)

    if not candidates:
        return TonightResponse(
            at_utc=at_utc.isoformat(),
            site_latitude=float(site_lat),
            site_longitude=float(site_lon),
            site_elevation_m=float(site_elev),
            min_alt_deg=float(min_alt),
            max_magnitude=float(max_mag),
            dusk_utc=dusk_utc.isoformat() if dusk_utc else None,
            dawn_utc=dawn_utc.isoformat() if dawn_utc else None,
            alt_curve_step_min=sky.SPARKLINE_STEP_MIN,
            entries=[],
        )

    ra_arr = np.asarray([e.ra_deg for e in candidates], dtype=float)
    dec_arr = np.asarray([e.dec_deg for e in candidates], dtype=float)
    alts, azs = sky.alt_az_batch(ra_arr, dec_arr, loc, at_utc)

    has_night = dusk_utc is not None and dawn_utc is not None
    transits: list[datetime | None] = [None] * len(candidates)
    hours_arr = np.zeros(len(candidates))
    alt_curves = np.zeros((len(candidates), 0))
    limit_curves = None
    skyline = _skyline() if use_skyline else None
    night_hours = 0.0
    if has_night:
        transits, hours_arr, alt_curves, limit_curves = sky.night_transits_and_hours(
            ra_arr, dec_arr, loc, dusk_utc, dawn_utc, min_alt, skyline=skyline
        )
        night_hours = (dawn_utc - dusk_utc).total_seconds() / 3600
    if all_sky:
        visible_indices = np.arange(len(candidates))
    else:
        visible_indices = np.where(hours_arr > 0 if has_night else alts >= min_alt)[0]

    out: list[TonightEntry] = []
    for idx in visible_indices:
        k = int(idx)
        entry = candidates[k]
        cap = captured.get(entry.canonical.strip().lower())
        transit = transits[k]
        transit_iso = transit.isoformat() if transit is not None else None
        # Sparkline payload: round to one decimal so the JSON stays small;
        # the UI is rendering this into ~32 vertical pixels and can't see
        # tighter precision. Drop the curve entirely when the night window
        # was degenerate (zero columns) so the UI just hides the column.
        curve = [round(float(v), 1) for v in alt_curves[k]] if alt_curves.shape[1] > 0 else None
        blocked_curve = (
            [round(float(v), 1) for v in limit_curves[k]]
            if limit_curves is not None and limit_curves.shape[1] > 0
            else None
        )
        out.append(
            TonightEntry(
                name=entry.canonical,
                common_name=_display_common_name(entry),
                object_type=entry.object_type,
                constellation=entry.constellation,
                messier=entry.messier,
                size_arcmin=entry.size_arcmin,
                minor_arcmin=entry.minor_arcmin,
                pa_deg=entry.pa_deg,
                shot_s=coverage.shot_at(shot, float(entry.ra_deg), float(entry.dec_deg)),
                score=sky.target_score(
                    entry.object_type,
                    showpieces.fraction(entry.canonical),
                    entry.messier is not None,
                    _display_common_name(entry) is not None,
                    entry.size_arcmin,
                    entry.magnitude,
                    float(hours_arr[k]),
                    night_hours,
                ),
                ra_deg=float(entry.ra_deg),
                dec_deg=float(entry.dec_deg),
                magnitude=entry.magnitude,
                alt_now_deg=float(alts[idx]),
                az_now_deg=float(azs[idx]),
                transit_utc=transit_iso,
                hours_above_min_alt=float(hours_arr[k]),
                image_version=image_versions.get(entry.canonical),
                session_count=int(cap["session_count"]) if cap else 0,
                last_session_at=cap["last_session_at"] if cap else None,
                alt_curve_deg=curve,
                skyline_curve_deg=blocked_curve,
            )
        )

    # Current altitude breaks ties, which also orders the list when the
    # site has no night window and every score is zero.
    out.sort(key=lambda e: (e.score, e.hours_above_min_alt, e.alt_now_deg), reverse=True)
    return TonightResponse(
        at_utc=at_utc.isoformat(),
        site_latitude=float(site_lat),
        site_longitude=float(site_lon),
        site_elevation_m=float(site_elev),
        min_alt_deg=float(min_alt),
        max_magnitude=float(max_mag),
        dusk_utc=dusk_utc.isoformat() if dusk_utc else None,
        dawn_utc=dawn_utc.isoformat() if dawn_utc else None,
        alt_curve_step_min=sky.SPARKLINE_STEP_MIN,
        skyline_scan=skyline.scan if skyline else None,
        entries=out,
    )


# ---------------------------------------------------------------------------
# Template + node schema
# ---------------------------------------------------------------------------


@app.get("/api/templates/{template_id}/schema")
def get_template_schema(template_id: str) -> dict:
    """Return per-node parameter JSON schemas for a template.

    The UI uses this to auto-build param forms. Each entry mirrors the
    template's NodeSpec but adds the Pydantic JSON-Schema (descriptions,
    ge/le, enums, defaults) so the UI doesn't need to read Python at
    runtime.
    """
    try:
        template = load_template(template_id)
    except TemplateNotFound as exc:
        raise HTTPException(status_code=404, detail=f"template {exc} not found") from exc

    nodes_out: list[dict] = []
    for spec in template.nodes:
        try:
            node_cls = registry_lookup(spec.kind, spec.variant)
        except KeyError as exc:
            raise HTTPException(
                status_code=500, detail=f"unknown node kind in template: {exc}"
            ) from exc
        schema = node_cls.params_schema.model_json_schema()
        defaults = node_cls.params_schema().model_dump(mode="json")
        nodes_out.append(
            {
                "node_id": spec.id,
                "kind": spec.kind,
                "variant": spec.variant,
                "schema": schema,
                "defaults": defaults,
                "template_params": spec.params,
                "inputs": spec.inputs,
                # Declared output ports + their types, so the UI can ask
                # for a preview at the right port (eg narrowband_extract has
                # `ha` / `oiii`, not `image`) without a parallel guess table.
                "outputs": {p: str(t) for p, t in node_cls.outputs.items()},
                "ui_depends_on": spec.ui_depends_on,
                "session_kind": spec.session_kind,
                "preview_display_ready": node_cls.preview_display_ready,
                "preview_hidden": node_cls.preview_hidden,
            }
        )
    return {
        "template_id": template.id,
        "template_version": template.version,
        "nodes": nodes_out,
        "outputs": template.outputs,
    }


# ---------------------------------------------------------------------------
# Previews
# ---------------------------------------------------------------------------


@app.get("/api/preview/{node_hash}/{port}")
def get_preview(
    node_hash: str,
    port: str,
    neutral: int = 1,
    force_stretch: int = 0,
    fmt: Literal["png", "jpg"] = "png",
    v: str | None = None,
) -> FileResponse:
    """Render (or return cached) thumbnail PNG for a node's output.

    The preview is cached inside the node's cache entry so subsequent loads
    are a static file read. FITS artifacts get an autostretched render;
    PNG artifacts pass through.

    `neutral=0` bypasses the per-channel rebalance (debug affordance --
    shows what Siril's linked autostretch produces, which is what you'd
    see opening the FITS in Siril directly). Default `neutral=1` runs an
    OSC-friendly per-channel stretch so pre-rgb_equal stages stop looking
    swampy green.

    `force_stretch=1` ignores the output manifest's `display_ready` flag and
    always runs autostretch. Used by the crop editor so it gets a visually
    useful preview even when the upstream node (e.g. graxpert) marks its
    output as display-ready linear data.
    `fmt=jpg` returns a JPEG copy, about a fifth of the size, for the
    pictures on the Projects and Library cards.

    `v` is the UI build. The node hash fixes the input but not the
    renderer, so the URL carries the build and a browser keeps the
    picture for a day; a new build asks again.
    """
    manifest = job_manager.cache.load_outputs(node_hash)
    display_ready = False
    if manifest is not None and port in manifest:
        display_ready = manifest[port].display_ready
    if force_stretch:
        display_ready = False
    try:
        path = render_preview(
            job_manager.cache, node_hash, port, neutral=bool(neutral), display_ready=display_ready
        )
    except PreviewError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    media_type = "image/png"
    if fmt == "jpg":
        path = jpeg_copy(path)
        media_type = "image/jpeg"
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": f"public, max-age={86400 if v else 60}"},
    )


@app.get("/api/output/{node_hash}/{port}")
def get_output(node_hash: str, port: str, neutral: int = 1) -> FileResponse:
    """Full-resolution artifact for `(node_hash, port)`.

    For PNG outputs, serves the committed file directly (no re-encode,
    no thumbnailing). For FITS, autostretches at full resolution and
    caches the result inside the entry as `_output_<port>.png`. Use this
    for the "Open full" / download affordance; /api/preview returns a
    512px thumbnail for the in-page tiles.
    """
    manifest = job_manager.cache.load_outputs(node_hash)
    display_ready = False
    if manifest is not None and port in manifest:
        display_ready = manifest[port].display_ready
    try:
        path = render_output(
            job_manager.cache, node_hash, port,
            neutral=bool(neutral), display_ready=display_ready,
        )
    except PreviewError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=60"},
    )


# ---------------------------------------------------------------------------
# Framing (the crop editor)
# ---------------------------------------------------------------------------


class FramingQuery(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)


class FramingBox(BaseModel):
    cx: float
    cy: float
    width: float = Field(gt=0)
    height: float = Field(gt=0)
    angle: float = 0.0


def _framing_canvas(node_hash: str, port: str) -> tuple[Any, int, int]:
    """Header and (height, width) of the image the crop node frames."""
    from astropy.io import fits

    from nodes.basic.crop import _spatial_shape
    from server.preview import _locate_artifact

    entry = job_manager.cache.lookup(node_hash)
    target = _locate_artifact(entry, port) if entry is not None else None
    if target is None or target.suffix.lower() not in (".fit", ".fits"):
        raise HTTPException(status_code=404, detail="no image for this node output")
    with fits.open(target, memmap=True) as hdul:
        hdu = next((h for h in hdul if h.data is not None), None)
        if hdu is None:
            raise HTTPException(status_code=404, detail="no image data")
        header = hdu.header.copy()
        height, width = _spatial_shape(hdu.data)
    return header, height, width


@app.post("/api/framing/{node_hash}/{port}")
def get_framing(node_hash: str, port: str, body: FramingQuery) -> dict[str, Any]:
    """Where the crop params in `body` put the box on this canvas.

    For the crop editor: the canvas size, whether it is plate-solved, where
    north points on the display (degrees clockwise from up), and the stored
    box in display pixels (`cx, cy, width, height, angle`), or null.
    """
    from nodes.basic.framing import canvas_info

    header, height, width = _framing_canvas(node_hash, port)
    return canvas_info(header, height, width, body.params)


@app.post("/api/framing/{node_hash}/{port}/box")
def framing_params(node_hash: str, port: str, body: FramingBox) -> dict[str, Any]:
    """The crop params to store for a box drawn on this canvas: on the sky
    when the canvas is plate-solved, else as fractions of the canvas."""
    from nodes.basic.framing import params_for_box

    header, height, width = _framing_canvas(node_hash, port)
    return params_for_box(header, height, width, body.model_dump())


# ---------------------------------------------------------------------------
# Static UI (SvelteKit static build)
# ---------------------------------------------------------------------------
# Serves the prebuilt UI from ui/build/ when present. On macOS dev we usually
# don't run `npm run build`, so the directory is missing — in that case we
# skip the mount entirely and the user keeps using `npm run dev` on :5173.
# Hosting layout on the Linux box: `npm run build` populates ui/build/, and
# astrolab-api serves the whole app on :8000 (no separate vite-dev process).

mount_endpoints(app)

_UI_BUILD_DIR = Path(__file__).resolve().parent.parent / "ui" / "build"


if _UI_BUILD_DIR.is_dir():
    # Long-cache the hashed _app/* assets — SvelteKit's static adapter
    # fingerprints them so cache busting Just Works.
    _app_assets = _UI_BUILD_DIR / "_app"
    if _app_assets.is_dir():
        app.mount(
            "/_app",
            StaticFiles(directory=_app_assets),
            name="ui-app-assets",
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_ui(full_path: str) -> FileResponse:
        """Catch-all for the UI: serve the requested file if it exists,
        otherwise fall back to index.html (SPA-style routing).

        Registered last so it doesn't shadow any /api/* route. /api/* paths
        are handled by their respective route handlers and never reach
        here; everything else either resolves to a real static file or
        the SPA shell.
        """
        if full_path == "":
            target = _UI_BUILD_DIR / "index.html"
        else:
            candidate = (_UI_BUILD_DIR / full_path).resolve()
            # Path-traversal guard: make sure the resolved file stays under
            # the UI build dir; reject paths that try to climb out.
            if not str(candidate).startswith(str(_UI_BUILD_DIR.resolve())):
                raise HTTPException(status_code=404)
            target = candidate if candidate.is_file() else _UI_BUILD_DIR / "index.html"
        if not target.is_file():
            raise HTTPException(status_code=404)
        # No long cache on index.html — the served HTML is what changes
        # when we rebuild; assets it references are content-hashed and
        # caching them is handled by the StaticFiles mount above.
        revalidate = {"index.html", "service-worker.js", "manifest.webmanifest"}
        headers = {"Cache-Control": "no-cache"} if target.name in revalidate else None
        return FileResponse(target, headers=headers)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


# Make `python -m server.api` start a dev server.
def main() -> None:  # pragma: no cover
    import uvicorn

    uvicorn.run("server.api:app", host="127.0.0.1", port=8000, reload=False)


if __name__ == "__main__":  # pragma: no cover
    main()
