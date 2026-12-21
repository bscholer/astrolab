"""The MCP tools: what an assistant can see and change in astrolab.

Each tool calls the same function the web UI's route does and trims the answer.
The routes return everything a page needs (Tonight is over 600 KB); a chat needs
the few fields it will talk about, and clients cut off long results.

Reading needs no token, like the rest of the API. Anything that changes something
takes the bearer token (ASTROLAB_API_TOKEN). Nothing here deletes data or moves
the scope: the relay has its own MCP server for that.

server.api imports this module to register the tools, so it is imported here only
when a tool runs.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import ModuleType
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from server import edit_controls
from server.catalog.openngc import CatalogEntry, all_entries, enrich
from server.endpoints import AuthMode, ToolAnnotations, ToolImage, mcp_tool

READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
ERRORS = {HTTPException: lambda e: str(e.detail), ValueError: str}

MAX_IMAGE_BYTES = 100_000
"""Base64 adds a third, and claude.ai cuts a tool result at about 150,000 characters."""
ERROR_CHARS = 2000


def _api() -> ModuleType:
    import server.api

    return server.api


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


Region = Annotated[
    tuple[float, float, float, float] | None,
    Field(
        description="Zoom in: the part to show as [x0, y0, x1, y1], fractions of the "
        "width and height from the top left. Leave out for the whole picture."
    ),
]
Limit = Annotated[int, Field(ge=1, le=100)]


def _hours(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds / 3600, 2)


def _pick(source: dict[str, Any] | None, *keys: str) -> dict[str, Any]:
    """These keys of a dict, without the ones that are missing or null."""
    source = source or {}
    return {k: source[k] for k in keys if source.get(k) is not None}


def _check_region(region: tuple[float, float, float, float] | None) -> None:
    if region is None:
        return
    x0, y0, x1, y1 = region
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError("region is [x0, y0, x1, y1] with 0 <= x0 < x1 <= 1, and the same for y")


def _jpeg(
    img: Image.Image, max_edge: int, region: tuple[float, float, float, float] | None = None
) -> bytes:
    """The picture as a JPEG that fits in a tool result."""
    if region is not None:
        w, h = img.size
        x0, y0, x1, y1 = region
        left, top = int(x0 * w), int(y0 * h)
        img = img.crop((left, top, max(int(x1 * w), left + 1), max(int(y1 * h), top + 1)))
    if img.mode.startswith("I"):  # 16-bit grey; convert("RGB") would clip it to white
        img = img.convert("I").point(lambda v: v / 257).convert("L")
    img = img.convert("RGB")
    while True:
        img.thumbnail((max_edge, max_edge))
        for quality in (88, 78, 65):
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=quality)
            if buf.tell() <= MAX_IMAGE_BYTES:
                return buf.getvalue()
        max_edge = int(max(img.size) * 0.8)


def _project(project_id: str) -> Any:
    project = _api().project_manager.get(project_id)
    if project is None:
        raise ValueError(f"no project {project_id}; list_projects has the ids")
    return project


# ---- tonight and the scope -----------------------------------------------------


class TonightIn(ToolInput):
    object_type: str | None = Field(
        None, description="Only types containing this, such as 'nebula' or 'galaxy'."
    )
    min_hours_up: float = Field(1.0, ge=0, description="Hours it must be up tonight.")
    max_hours_shot: float | None = Field(
        None, ge=0, description="Only targets with at most this much time already on them."
    )
    max_magnitude: float = 12.0
    limit: Limit = 15


@mcp_tool(
    name="tonight",
    title="What is worth shooting tonight",
    description=(
        "Deep-sky targets up tonight from the user's site, best first, with the hours each is "
        "above the horizon and any houses and trees, and the time already shot on it."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def tonight(req: TonightIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        sky = api.get_tonight(conn, max_mag=req.max_magnitude)
    kind = (req.object_type or "").lower()
    found = [
        e
        for e in sky.entries
        if kind in (e.object_type or "").lower()
        and e.hours_above_min_alt >= req.min_hours_up
        and (req.max_hours_shot is None or e.shot_s <= req.max_hours_shot * 3600)
    ]
    planned = {t.name for t in api._scope_targets()}
    return {
        "dusk_utc": sky.dusk_utc,
        "dawn_utc": sky.dawn_utc,
        "matching": len(found),
        "targets": [
            _pick(
                e.model_dump(),
                "name", "common_name", "object_type", "constellation", "magnitude",
                "size_arcmin", "transit_utc",
            )
            | {
                "score": round(e.score, 2),
                "hours_up": round(e.hours_above_min_alt, 1),
                "hours_shot": _hours(e.shot_s),
                "in_plan": e.name in planned,
            }
            for e in found[: req.limit]
        ],
    }


def _plan_rows(api: ModuleType, rows: list[dict], scheduler: dict) -> list[dict[str, Any]]:
    time_on = scheduler.get("time_on_s") or {}
    return [
        _pick(
            r, "name", "common_name", "object_type", "mosaic", "filter", "exposure_s", "gain",
            "goal_hours",
        )
        | {"hours_shot": _hours(time_on.get(r["name"], 0.0))}
        for r in rows
    ]


@mcp_tool(
    name="scope_status",
    title="Scope, scheduler and plan",
    description=(
        "Whether the scope is reachable, its battery, storage and temperatures, what the "
        "all-night scheduler is doing and why, and the plan it works through."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def scope_status() -> dict[str, Any]:
    api = _api()
    state = api._scope_state()
    scheduler = state.get("scheduler") or {}
    status = state.get("status") or {}
    return {
        "configured": state["configured"],
        "reachable": state["reachable"],
        **_pick(state, "error"),
        "scope": _pick(
            status,
            "scope_reachable", "app_connected", "busy_elsewhere", "battery_percent",
            "sd_free_gb", "sd_total_gb", "device_temperature_c", "tele_sensor_temperature_c",
            "job",
        ),
        "scheduler": _pick(scheduler, "enabled", "state", "reason", "target", "skipped"),
        "last_observation": _pick(state.get("observe"), "state", "step", "target", "error"),
        "copying_frames": _pick(state.get("mirror"), "state", "error"),
        "plan": _plan_rows(api, state.get("targets") or [], scheduler),
    }


@mcp_tool(
    name="scope_weather",
    title="Weather for the next 12 hours",
    description="Cloud, rain and snow at the user's site over the next 12 hours.",
    annotations=READ.model_copy(update={"open_world_hint": True}),
    error_map=ERRORS,
)
def scope_weather() -> dict[str, Any]:
    return _api().scope_weather()


class ScopeImageIn(ToolInput):
    source: Literal["wide", "tele", "stack"] = Field(
        "wide",
        description=(
            "wide or tele: a live frame from that camera; tele can take over a minute. "
            "stack: the scope's own live stack of what it is shooting."
        ),
    )


@mcp_tool(
    name="scope_image",
    title="See through the scope",
    description="A picture from the scope right now. Does not move it.",
    annotations=READ,
    error_map=ERRORS,
)
def scope_image(req: ScopeImageIn) -> ToolImage:
    api = _api()
    caption: dict[str, Any] = {"source": req.source}
    if req.source == "stack":
        response = api.scope_preview()
        caption["session"] = response.headers.get("X-Scope-Session")
    else:
        response = api.scope_frame(req.source)
    return ToolImage(_jpeg(Image.open(io.BytesIO(response.body)), 1280), caption)


# ---- the library ---------------------------------------------------------------


class LastNightIn(ToolInput):
    night: str | None = Field(None, description="YYYY-MM-DD. Leave out for the latest night.")


@mcp_tool(
    name="last_night",
    title="What last night brought",
    description=(
        "For the latest night with captures (or a given one): the targets shot, how much was "
        "kept or thrown out, and what each target's master stack gained."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def last_night(req: LastNightIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        night = api.get_morning(conn, req.night)
    if req.night and night["night"] != req.night:
        raise ValueError(f"nothing was shot on {req.night}; nights: {', '.join(night['nights'])}")
    spans = ("shot", "good", "rescued", "junk", "untriaged", "kept", "scrap")

    def hours(t: dict) -> dict[str, float | None]:
        return {f"{k}_hours": _hours(t[f"{k}_s"]) for k in spans if t.get(f"{k}_s")}

    return {
        "night": night["night"],
        "other_nights": night["nights"],
        "totals": hours(night.get("totals", {})),
        "targets": [
            _pick(t, "name", "common_name", "frames", "state")
            | hours(t)
            | {
                "masters": [
                    _pick(m, "project_id", "name", "status", "noise_drop")
                    | {
                        "added_hours": _hours(m["added_s"]),
                        "total_hours": _hours(m["total_s"]),
                        "advice": (m.get("advice") or {}).get("headline"),
                    }
                    for m in t["masters"]
                ]
            }
            for t in night["targets"]
        ],
    }


class ListTargetsIn(ToolInput):
    search: str | None = Field(None, description="Part of a name, common name or catalog id.")
    sort: Literal["recent", "hours", "name"] = "recent"
    limit: Limit = 30


def _target_row(t: Any) -> dict[str, Any]:
    return _pick(t.model_dump(), "id", "name", "common_name", "mosaic", "session_count",
                 "frame_count", "failed_count", "last_session_at") | {
        "hours": _hours(t.integration_seconds)
    }


@mcp_tool(
    name="list_targets",
    title="Targets in the library",
    description="Everything captured so far: sessions, frames, failed frames and usable hours.",
    annotations=READ,
    error_map=ERRORS,
)
def list_targets(req: ListTargetsIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        rows = api.list_targets(conn)
    needle = (req.search or "").lower()
    entry = enrich(req.search)
    found = [
        t
        for t in rows
        if any(needle in (n or "").lower() for n in (t.name, t.common_name))
        or (entry and (own := enrich(t.name)) and own.canonical == entry.canonical)
    ]
    if req.sort == "recent":
        found.sort(key=lambda t: t.last_session_at or "", reverse=True)
    elif req.sort == "hours":
        found.sort(key=lambda t: t.integration_seconds or 0, reverse=True)
    return {"matching": len(found), "targets": [_target_row(t) for t in found[: req.limit]]}


class GetTargetIn(ToolInput):
    target_id: int = Field(description="The id from list_targets.")
    limit: Limit = 30


@mcp_tool(
    name="get_target",
    title="One target's sessions",
    description="A target's sessions, newest first, with filter, exposure and failed frames.",
    annotations=READ,
    error_map=ERRORS,
)
def get_target(req: GetTargetIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        t = api.get_target(req.target_id, conn)
    newest = sorted(t.sessions, key=lambda s: s.started_at or "", reverse=True)
    return {
        **_pick(t.model_dump(), "id", "name", "common_name", "mosaic"),
        "session_count": len(newest),
        "sessions": [
            _pick(
                s.model_dump(), "id", "started_at", "camera", "filter", "exptime", "gain",
                "frame_count", "failed_count", "description",
            )
            | {"hours": _hours(s.integration_seconds)}
            for s in newest[: req.limit]
        ],
    }


# ---- projects and pictures -----------------------------------------------------


class ListProjectsIn(ToolInput):
    search: str | None = Field(None, description="Part of a project or target name.")
    limit: Limit = 20


@mcp_tool(
    name="list_projects",
    title="Projects and masters",
    description=(
        "Processing projects, last changed first. A master is a project astrolab keeps up to "
        "date with every kept night of a target."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def list_projects(req: ListProjectsIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        rows = api.list_projects(conn)
    needle = (req.search or "").lower()

    def names(p: dict) -> list[str | None]:
        capture, display = p["capture"], p["display"] or {}
        return [p["name"], capture["target_name"], capture["target_common_name"],
                display.get("name"), display.get("canonical")]

    found = [p for p in rows if any(needle in (n or "").lower() for n in names(p))]
    return {
        "matching": len(found),
        "projects": [
            _pick(p, "id", "name", "description", "version_count", "updated_at")
            | {
                "target": (p["display"] or {}).get("name") or p["capture"]["target_name"],
                "is_master": p["master"] is not None,
                "last_render_failed": p["current_failed"],
                "filter": p["capture"]["filter"],
                "sessions": p["capture"]["session_count"],
                "hours": _hours(p["capture"]["integration_seconds"]),
            }
            for p in found[: req.limit]
        ],
    }


def _rendered(project: Any, version: int | None) -> tuple[int, Path]:
    """(version, picture file) for a version, or the newest one still in the cache."""
    api = _api()
    entries = sorted(project.history, key=lambda h: (h.seq != project.current_seq, -h.seq))
    if version is not None:
        entries = [h for h in entries if h.seq == version]
        if not entries:
            raise ValueError(f"no version {version}; edit_controls lists the versions")
    cache = api.job_manager.cache
    for entry in entries:
        record = api.job_manager.get(entry.job_id)
        if record is None or not record.outputs:
            continue
        ref = record.outputs.get("image") or next(iter(record.outputs.values()))
        node_hash, port = ref.node_hash, ref.port
        manifest = cache.load_outputs(node_hash)
        if manifest is None or port not in manifest:
            continue
        ready = manifest[port].display_ready
        try:
            return entry.seq, api.render_output(cache, node_hash, port, display_ready=ready)
        except api.PreviewError:
            continue
    raise ValueError(
        "that version has no picture yet, or it was cleared from the cache"
        if version is not None
        else "this project has no finished picture yet"
    )


class ProjectImageIn(ToolInput):
    project_id: str
    version: int | None = Field(
        None, description="A version number from edit_controls. Leave out for the current one."
    )
    region: Region = None
    max_edge: int = Field(1280, ge=256, le=2048, description="Longest side in pixels.")


@mcp_tool(
    name="project_image",
    title="See a project's picture",
    description=(
        "The finished picture of a project, from the full-size render. Use region to look at "
        "detail such as stars or noise."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def project_image(req: ProjectImageIn) -> ToolImage:
    _check_region(req.region)
    project = _project(req.project_id)
    seq, path = _rendered(project, req.version)
    with Image.open(path) as img:
        full = list(img.size)
        data = _jpeg(img, req.max_edge, req.region)
    return ToolImage(
        data,
        {
            "project": project.name,
            "version": seq,
            "is_current": seq == project.current_seq,
            "full_size": full,
        },
    )


class AdviceIn(ToolInput):
    only_needing_time: bool = Field(
        True, description="Leave out masters that gain little or already have time planned."
    )
    limit: Limit = 15


@mcp_tool(
    name="more_time_advice",
    title="Which masters need more time",
    description=(
        "For each master stack: its hours, and how much noise more hours would remove, "
        "biggest gain first."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def more_time_advice(req: AdviceIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        rows = api.get_master_advice(conn, needs_time=req.only_needing_time)
    return {
        "matching": len(rows),
        "masters": [
            _pick(a, "project_id", "name", "target", "common_name", "filter", "panels")
            | {
                "hours": round(a["advice"]["hours"], 2),
                "verdict": a["advice"]["verdict"],
                "headline": a["advice"]["headline"],
                "noise_drop_by_hours_added": {
                    f"{o['hours']:g}": round(o["noise_drop"], 2) for o in a["advice"]["options"]
                },
                "plan": _pick(a["plan"], "goal_hours", "shot_hours", "remaining_hours"),
            }
            for a in rows[: req.limit]
        ],
    }


class ListJobsIn(ToolInput):
    status: Literal["queued", "running", "completed", "failed", "interrupted"] | None = None
    job_id: str | None = Field(
        None, description="One job in detail, with its quality numbers and last events."
    )
    limit: Limit = 15


def _job_row(api: ModuleType, record: Any, conn: Any) -> dict[str, Any]:
    project = api.project_manager.project_for_job(record.id)
    capture = api._job_capture_summary(conn, record.job.session_ids)
    row = _pick(
        vars(record), "id", "status", "submitted_at", "started_at", "finished_at"
    ) | {"template": record.template.id, **_pick(capture, "target_name", "session_count")}
    if project is not None:
        row |= {"project_id": project.id, "project": project.name}
    if record.error:
        # The end of a tool's output is where it says what went wrong.
        row["error"] = record.error[-ERROR_CHARS:]
    return row


@mcp_tool(
    name="list_jobs",
    title="Processing jobs",
    description="Pipeline jobs, newest first, with the error of any that failed.",
    annotations=READ,
    error_map=ERRORS,
)
def list_jobs(req: ListJobsIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        if req.job_id is not None:
            record = api.job_manager.get(req.job_id)
            if record is None:
                raise ValueError(f"no job {req.job_id}")
            events = [e.to_dict() for e in api.job_manager.get_events(req.job_id)]
            for event in events:
                for key in ("message", "error"):
                    if event.get(key):
                        event[key] = event[key][-ERROR_CHARS // 4 :]
            keep = [e for e in events if e["type"] != "node_progress"][-12:]
            return _job_row(api, record, conn) | {
                "quality": record.quality,
                "last_events": [
                    _pick(e, "type", "timestamp", "node_id", "message", "error") for e in keep
                ],
            }
        records = [r for r in api.job_manager.list_jobs() if req.status in (None, r.status)]
        records.sort(key=lambda r: r.submitted_at, reverse=True)
        return {
            "matching": len(records),
            "jobs": [_job_row(api, r, conn) for r in records[: req.limit]],
        }


# ---- the sliders ---------------------------------------------------------------


class ProjectIn(ToolInput):
    project_id: str = Field(description="The id from list_projects.")


Settings = Annotated[
    dict[str, bool | float | None],
    Field(
        description=(
            "Control id to value, only the ones to change, such as {'contrast': 25, "
            "'green': true}. null puts a control back to the recipe's value."
        )
    ),
]


def _controls(ctx: edit_controls.Ctx) -> list[dict[str, Any]]:
    plain = edit_controls.Ctx(ctx.template, {})
    out = []
    for c in edit_controls.shown(ctx):
        value, default = c.read(ctx), c.read(plain)
        if not c.is_switch:
            value, default = round(value, 1), round(default, 1)
        row: dict[str, Any] = {"id": c.id, "label": c.label, "value": value, "default": default}
        if not c.is_switch:
            row |= {"min": c.min, "max": c.max}
        row["hint"] = c.hint
        if not c.live:
            row["needs_full_render"] = True
        out.append(row)
    return out


@mcp_tool(
    name="edit_controls",
    title="A picture's sliders",
    description=(
        "The editor's sliders and switches for a project, with their current values, ranges "
        "and defaults, and the project's latest versions."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def edit_controls_tool(req: ProjectIn) -> dict[str, Any]:
    api = _api()
    project = _project(req.project_id)
    newest = sorted(project.history, key=lambda h: h.seq, reverse=True)[:10]
    versions = []
    for h in newest:
        record = api.job_manager.get(h.job_id)
        versions.append(
            {
                "version": h.seq,
                "label": h.label,
                "created_at": h.created_at,
                "render": record.status if record else "unknown",
            }
        )
    return {
        "project": project.name,
        "current_version": project.current_seq,
        "controls": _controls(edit_controls.Ctx(project.template, project.current_overrides())),
        "versions": versions,
    }


class PreviewEditIn(ProjectIn):
    settings: Settings = Field(default_factory=dict)
    region: Region = None
    max_edge: int = Field(1280, ge=256, le=2048, description="Longest side in pixels.")


@mcp_tool(
    name="preview_edit",
    title="Try slider settings",
    description=(
        "Show the picture with these slider settings on top of the saved ones, in a second or "
        "two. Saves nothing. Star size is approximate, and controls marked needs_full_render "
        "do not show here."
    ),
    annotations=READ,
    error_map=ERRORS,
)
def preview_edit(req: PreviewEditIn) -> ToolImage:
    api = _api()
    _check_region(req.region)
    project = _project(req.project_id)
    ctx = edit_controls.Ctx(project.template, project.current_overrides())
    new = edit_controls.apply(ctx, req.settings)
    response = api.quick_preview_image(
        project.id,
        api.QuickPreviewRequest(overrides=new.draft, max_edge=req.max_edge, region=req.region),
    )
    caption: dict[str, Any] = {"project": project.name, "settings": req.settings, "saved": False}
    hidden = [k for k in req.settings if not edit_controls.BY_ID[k].live]
    if hidden:
        caption["not_shown_until_saved"] = hidden
    return ToolImage(_jpeg(Image.open(io.BytesIO(response.body)), req.max_edge), caption)


class SaveEditIn(ProjectIn):
    settings: Settings = Field(min_length=1)
    label: str | None = Field(None, max_length=120, description="A short name for the version.")


@mcp_tool(
    name="save_edit",
    title="Save slider settings",
    description=(
        "Save slider settings as a new version of the project and start its full-size render. "
        "Earlier versions stay, and restore_version goes back to one."
    ),
    annotations=CHANGE,
    error_map=ERRORS,
    authentication=AuthMode.TOKEN,
)
def save_edit(req: SaveEditIn) -> dict[str, Any]:
    api = _api()
    project = _project(req.project_id)
    # Saving cancels the current render and takes its place in the history. In the
    # editor that is the user's own last tweak; here it could be a night being stacked.
    current = api.job_manager.get(project.current_entry().job_id)
    if current is not None and current.status in ("queued", "running"):
        raise ValueError("a render of this project is still running; save once it is done")
    ctx = edit_controls.Ctx(project.template, project.current_overrides())
    new = edit_controls.apply(ctx, req.settings)
    patch = edit_controls.patch_between(ctx.draft, new.draft)
    if not patch:
        raise ValueError("those settings are already saved")
    before = project.current_seq
    project = api.project_manager.patch(project.id, overrides=patch, label=req.label)
    entry = project.current_entry()
    return {
        "project": project.name,
        "version": entry.seq,
        "previous_version": before,
        "label": entry.label,
        "job_id": entry.job_id,
    }


class RestoreIn(ProjectIn):
    version: int = Field(description="A version number from edit_controls.")


@mcp_tool(
    name="restore_version",
    title="Go back to a version",
    description="Make an earlier or later version of a project the current one. Deletes nothing.",
    annotations=CHANGE.model_copy(update={"idempotent_hint": True}),
    error_map=ERRORS,
    authentication=AuthMode.TOKEN,
)
def restore_version(req: RestoreIn) -> dict[str, Any]:
    project = _project(req.project_id)
    before = project.current_seq
    project = _api().project_manager.revert(project.id, req.version)
    return {
        "project": project.name,
        "current_version": project.current_seq,
        "previous_version": before,
    }


# ---- the plan ------------------------------------------------------------------


class QueueMoreIn(ToolInput):
    project_id: str = Field(description="A master's id, from more_time_advice or list_projects.")
    hours: float = Field(gt=0, le=50, description="Hours to add on top of what is shot so far.")


def _plan_now(api: ModuleType) -> list[dict[str, Any]]:
    rows = api.get_setting(api.SETTING_SCOPE_TARGETS, [], db_path=api.job_manager.db_path) or []
    return _plan_rows(api, rows, api.scope_scheduler.snapshot())


@mcp_tool(
    name="queue_more_time",
    title="Plan more time on a master",
    description=(
        "Raise the scheduler's goal for a master's target by some hours, adding the target to "
        "the plan if needed. A mosaic gets the hours on every panel."
    ),
    annotations=CHANGE,
    error_map=ERRORS,
    authentication=AuthMode.TOKEN,
)
def queue_more_time(req: QueueMoreIn) -> dict[str, Any]:
    api = _api()
    with api._db() as conn:
        done = api.queue_more_data(req.project_id, api.MoreDataRequest(hours=req.hours), conn)
    return {"changed": _pick(done["target"], "name", "goal_hours"), "plan": _plan_now(api)}


def _find_in_catalog(name: str) -> CatalogEntry:
    """A catalog object by any id ('M 31', 'NGC 224') or by its common name."""
    entry = enrich(name)
    if entry is None:
        wanted = " ".join(name.lower().split())
        named = [
            e for e in all_entries()
            if wanted in ((_common_name(e) or "").lower(), (e.common_name or "").lower())
        ]
        if len(named) > 1:
            raise ValueError(f"{name} could be {', '.join(e.canonical for e in named[:8])}")
        entry = named[0] if named else None
    if entry is None or entry.ra_deg is None or entry.dec_deg is None:
        raise ValueError(f"{name} is not in the catalog; try its NGC, IC or Messier number")
    return entry


def _common_name(entry: CatalogEntry) -> str | None:
    return _api()._display_common_name(entry)


class AddTargetIn(ToolInput):
    name: str = Field(
        min_length=1,
        description="A catalog id or common name: 'NGC 7000', 'M 31', 'Heart Nebula'.",
    )
    goal_hours: float | None = Field(
        None, gt=0, le=200,
        description="Stop at this many hours in total, counting what is already shot. "
        "Leave out for no limit.",
    )
    filter: Literal["vis", "astro", "duo"] | None = Field(
        None, description="Leave out to pick by object type (duo-band for emission nebulae)."
    )


@mcp_tool(
    name="add_plan_target",
    title="Add a target to the plan",
    description=(
        "Add a catalog object to the plan the all-night scheduler works through. If Run all "
        "night is on, the scope may shoot it tonight."
    ),
    annotations=CHANGE.model_copy(update={"idempotent_hint": True}),
    error_map=ERRORS,
    authentication=AuthMode.TOKEN,
)
def add_plan_target(req: AddTargetIn) -> dict[str, Any]:
    api = _api()
    entry = _find_in_catalog(req.name)
    for t in api._scope_targets():
        own = enrich(t.name)
        if t.name == entry.canonical or (own and own.canonical == entry.canonical):
            raise ValueError(f"{t.name} is already in the plan")
    common = _common_name(entry)
    api.add_plan_target(
        api.ScopeTarget(
            name=entry.canonical,
            ra_deg=entry.ra_deg,
            dec_deg=entry.dec_deg,
            object_type=entry.object_type,
            filter=req.filter,
            goal_hours=req.goal_hours,
            display_name=common or entry.canonical,
            common_name=common,
        )
    )
    return {"added": entry.canonical, "common_name": common, "plan": _plan_now(api)}


class RemoveTargetIn(ToolInput):
    name: str = Field(description="A name from the plan in scope_status, or a mosaic's name.")


@mcp_tool(
    name="remove_plan_target",
    title="Take a target off the plan",
    description=(
        "Take a target, or every panel of a mosaic, off the scheduler's plan. Frames already "
        "shot stay in the library."
    ),
    annotations=CHANGE,
    error_map=ERRORS,
    authentication=AuthMode.TOKEN,
)
def remove_plan_target(req: RemoveTargetIn) -> dict[str, Any]:
    api = _api()
    rows = api.get_setting(api.SETTING_SCOPE_TARGETS, [], db_path=api.job_manager.db_path) or []
    names = [r["name"] for r in rows if req.name in (r["name"], r.get("mosaic"))]
    if not names:
        entry = enrich(req.name)
        names = [
            r["name"]
            for r in rows
            if entry and (own := enrich(r["name"])) and own.canonical == entry.canonical
        ]
    if not names:
        raise ValueError(f"{req.name} is not in the plan")
    api.delete_plan_targets(names)
    return {"removed": names, "plan": _plan_now(api)}


@mcp_tool(
    name="trigger_scan",
    title="Scan the capture folder for new frames",
    description=(
        "Start a background scan of the capture folder so new frames appear in the library. "
        "Returns at once; scan_status has the progress."
    ),
    annotations=CHANGE.model_copy(update={"idempotent_hint": True}),
    error_map=ERRORS,
    authentication=AuthMode.TOKEN,
)
def trigger_scan() -> dict[str, Any]:
    api = _api()
    root = api._mirror_root()
    if root is None:
        raise ValueError("no capture folder is set; choose one in Settings")
    try:
        api.trigger_scan(api.ScanRequest(root=str(root)))
    except api.RootNotFoundError:
        raise ValueError("the capture folder does not exist") from None
    except api.ScanAlreadyRunningError:
        raise ValueError("a scan is already running; see scan_status") from None
    return {"status": "started"}
