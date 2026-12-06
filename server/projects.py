"""Project layer: a live, editable view of a stack pipeline.

A Project is the user-facing unit of work in the UI. It owns:
  - a source (one or more catalog sessions),
  - a Template (the chain of nodes, fixed at creation time),
  - a base Job (external inputs + calibration choice),
  - a linear history of (param_overrides snapshot, job_id, label) tuples,
  - a `current_seq` pointer indicating which history entry the UI is looking
    at right now.

Editing a slider in the UI maps to ProjectManager.patch(): the new param
overrides are merged into the current state, a fresh Job is submitted, and a
history entry is appended at the new tail. The content-addressed cache makes
upstream nodes (calibrate / register / stack) skip immediately when only a
downstream param changed, so re-renders feel cheap.

Undo/redo simply moves `current_seq`; the corresponding history entry's
job_id is the artifact to display. We do NOT truncate forward history on edit
from a reverted state — older entries become unreachable through normal
undo/redo but remain in the DB for "compare" or "branch" affordances later.

This module owns persistence to the catalog DB; it does NOT own job execution
(that's JobManager's job). ProjectManager calls JobManager.submit and records
the resulting job id.

(Originally called "Rendering"; renamed to "Project" since users think in
terms of "my Wizard Nebula edit" not "this single output".)
"""

from __future__ import annotations

import functools
import json
import logging
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog.db import connect as open_catalog_db
from .catalog.db import is_locked_error, retry_on_locked
from .jobs import JobManager
from .models import Job, Template

log = logging.getLogger("astrolab.projects")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _retry_persist_on_locked(fn):
    """Retry a `_persist_*` write while the catalog DB is locked.

    The `_persist_*` methods log and drop DB errors, so callers never see
    one. They re-raise only the locked/busy errors, which this retries
    with `retry_on_locked`. If the DB is still locked after the last
    attempt, the write is logged and dropped as before, so callers still
    never see an exception from it.
    """
    retried = retry_on_locked(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return retried(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if not is_locked_error(exc):
                raise
            log.exception("catalog DB still locked after retries in %s", fn.__name__)
            return None

    return wrapper


def _deep_merge_overrides(
    base: dict[str, dict[str, Any]],
    patch: dict[str, dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    """Merge `patch` into `base` at the (node_id, param) granularity.

    A None value in patch[node_id][param] resets that param to the template
    default (we drop the key from the merged result). A None for a whole node
    drops that node's overrides entirely.
    """
    out: dict[str, dict[str, Any]] = {nid: dict(p) for nid, p in base.items()}
    for nid, partial in patch.items():
        if partial is None:
            out.pop(nid, None)
            continue
        cur = out.setdefault(nid, {})
        for k, v in partial.items():
            if v is None:
                cur.pop(k, None)
            else:
                cur[k] = v
        if not cur:
            out.pop(nid, None)
    return out


def _diff_label(
    prev: dict[str, dict[str, Any]],
    curr: dict[str, dict[str, Any]],
    *,
    max_changes: int = 3,
) -> str:
    """Auto-generate a short label describing what changed from prev to curr."""
    changes: list[str] = []
    nodes = set(prev) | set(curr)
    for nid in sorted(nodes):
        p = prev.get(nid, {})
        c = curr.get(nid, {})
        keys = set(p) | set(c)
        for k in sorted(keys):
            pv = p.get(k, "<default>")
            cv = c.get(k, "<default>")
            if pv != cv:
                changes.append(f"{nid}.{k} {_fmt(pv)} → {_fmt(cv)}")
    if not changes:
        return "no changes"
    if len(changes) <= max_changes:
        return ", ".join(changes)
    return f"{', '.join(changes[:max_changes])}, +{len(changes) - max_changes} more"


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, str):
        return v
    return str(v)


@dataclass
class HistoryEntry:
    seq: int
    job_id: str
    overrides: dict[str, dict[str, Any]]
    label: str | None
    created_at: str
    kind: str = "edit"
    """Discriminates an override edit (`edit`) from a session-set swap
    (`swap_sessions`). Revert flow keys off this to know whether moving
    to a prior entry should also rebuild the source_session_ids state."""
    snapshot: dict[str, Any] | None = None
    """Free-form payload for entry kinds that carry extra state beyond
    overrides. Currently session swaps stash the new session_ids list +
    frame/integration totals here so a future revert can re-bind the
    project to that session set without re-querying the catalog at
    revert time."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "job_id": self.job_id,
            "overrides": self.overrides,
            "label": self.label,
            "created_at": self.created_at,
            "kind": self.kind,
            "snapshot": self.snapshot,
        }


@dataclass
class Project:
    id: str
    name: str
    template: Template
    base_job: Job
    current_seq: int
    draft_mode: bool
    source_session_ids: list[str]
    created_at: str
    updated_at: str
    history: list[HistoryEntry] = field(default_factory=list)
    cover_seq: int | None = None
    """User-pinned history seq to render as the project's cover.
    None = auto-pick the latest entry with outputs."""
    description: str | None = None
    """Free-text notes the user attaches to the project. None when no
    note has been saved; the UI suppresses empty labels."""
    named: bool = False
    """True once the user has named the project: their name wins over the
    catalog's common name in the UI."""

    def current_entry(self) -> HistoryEntry:
        # current_seq is always a valid index into history; we never let it drift.
        return next(e for e in self.history if e.seq == self.current_seq)

    def current_overrides(self) -> dict[str, dict[str, Any]]:
        return self.current_entry().overrides

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "template_id": self.template.id,
            "template_version": self.template.version,
            "template": self.template.model_dump(mode="json"),
            "base_job": self.base_job.model_dump(mode="json"),
            "current_seq": self.current_seq,
            "draft_mode": self.draft_mode,
            "source_session_ids": self.source_session_ids,
            "history": [h.to_dict() for h in self.history],
            "current_job_id": self.current_entry().job_id,
            "current_overrides": self.current_overrides(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cover_seq": self.cover_seq,
            "description": self.description,
            "named": self.named,
        }


class ProjectNotFound(LookupError):
    pass


class ProjectManager:
    """Owns Project persistence and routes edits through JobManager.

    Threading: every public method takes a coarse lock for in-memory map
    consistency, then drops it before submitting jobs (which can take a
    millisecond or two for the queue write). Readers see a consistent
    snapshot via `to_public_dict()`.
    """

    def __init__(self, jobs: JobManager, *, db_path: Path | None = None) -> None:
        self._jobs = jobs
        self._db_path = db_path
        self._records: dict[str, Project] = {}
        self._lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------

    def rehydrate(self) -> None:
        """Load persisted projects from the DB. Idempotent."""
        try:
            conn = self._conn()
        except Exception:  # pragma: no cover  (defensive: DB might not exist yet)
            log.exception("could not open catalog DB for project rehydration")
            return
        try:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY updated_at DESC"
            ).fetchall()
        except sqlite3.Error:
            log.exception("DB read failed during project rehydration")
            conn.close()
            return

        with self._lock:
            self._records.clear()
            for row in rows:
                try:
                    project = self._row_to_project(conn, row)
                except Exception:
                    log.exception("could not rehydrate project %s; skipping", row["id"])
                    continue
                self._records[project.id] = project
        conn.close()
        if rows:
            log.info("rehydrated %d project(s) from catalog DB", len(rows))

    def reset_for_tests(self, *, db_path: Path | None = None) -> None:
        with self._lock:
            self._records.clear()
        if db_path is not None:
            self._db_path = db_path

    # -- API ---------------------------------------------------------------

    def create(
        self,
        *,
        name: str,
        template: Template,
        base_job: Job,
        source_session_ids: list[str],
        label: str = "initial render",
        snapshot: dict[str, Any] | None = None,
    ) -> Project:
        """Create a Project and submit its initial job.

        `base_job` should carry external inputs and calibration but no
        param_overrides; the initial history entry uses an empty override
        dict so the template defaults are what runs first.
        """
        if base_job.param_overrides:
            initial_overrides = dict(base_job.param_overrides)
            base_job = base_job.model_copy(update={"param_overrides": {}})
        else:
            initial_overrides = {}

        pid = str(uuid.uuid4())
        now = _now()
        project = Project(
            id=pid,
            name=name,
            template=template,
            base_job=base_job,
            current_seq=0,
            draft_mode=False,
            source_session_ids=source_session_ids,
            created_at=now,
            updated_at=now,
        )

        job_id = self._submit_with_overrides(project, initial_overrides)
        entry = HistoryEntry(
            seq=0,
            job_id=job_id,
            overrides=initial_overrides,
            label=label,
            created_at=now,
            snapshot=snapshot,
        )
        project.history.append(entry)

        with self._lock:
            self._records[pid] = project
        self._persist_project(project, kind="insert")
        self._persist_history_entry(pid, entry)
        log.info("project created: %s name=%r template=%s", pid, name, template.id)
        return project

    def get(self, project_id: str) -> Project | None:
        with self._lock:
            return self._records.get(project_id)

    def list(self) -> list[Project]:
        with self._lock:
            return list(self._records.values())

    def project_for_job(self, job_id: str) -> Project | None:
        """Find the project whose history contains `job_id`.

        Linear scan over (projects x history); the typical library has a
        handful of projects each with a short history so this stays cheap.
        Callers (e.g. /api/system) hit this once per active job per poll, so
        a per-call lookup beats maintaining a parallel index that has to
        stay in sync with every history mutation.
        """
        with self._lock:
            for project in self._records.values():
                for entry in project.history:
                    if entry.job_id == job_id:
                        return project
        return None

    def patch(
        self,
        project_id: str,
        *,
        overrides: dict[str, dict[str, Any] | None] | None = None,
        draft_mode: bool | None = None,
        label: str | None = None,
        force: bool = False,
        session: str | None = None,
    ) -> Project:
        """Apply param overrides (and optionally toggle draft_mode), submit a
        new job, and append the resulting state to history.

        `session` names an editing session (the editor makes one each time it
        opens). While the latest version belongs to the same session, a new
        patch replaces it instead of adding one, so a session of tweaks leaves
        one version, not one per slider.

        Cancels the project's currently-active job before submitting the new
        one so an in-flight pipeline that's about to be superseded by fresh
        edits doesn't waste cycles. The cancelled job lands in history with
        status 'interrupted'; the user can resume it by re-submitting its
        overrides.

        Collapse rule: when the current history entry's job is interrupted
        (or we just cancelled a still-live job that will become interrupted),
        overwrite that row instead of appending. A debounced slider drag fires
        many PATCHes in quick succession; without the collapse each one leaves
        a 'cancelled at node X' tombstone the user has to mash through with
        Cmd-Z. Only the immediate-previous entry collapses; we never walk
        backwards through a chain of older non-interrupted entries.

        Raises ProjectNotFound if the id is unknown.
        """
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)

        prev_entry = project.current_entry()
        prev_overrides = prev_entry.overrides
        new_overrides = (
            _deep_merge_overrides(prev_overrides, overrides)
            if overrides is not None
            else dict(prev_overrides)
        )

        if draft_mode is not None:
            project.draft_mode = draft_mode

        # Decide whether to collapse before signalling cancel: the prior job
        # may already have transitioned to 'interrupted' (worker beat us to
        # it from an earlier PATCH in the same drag) OR cancel() will return
        # True now because the job is still live and we're tombstoning it.
        # Either way the prior entry is a transient drag-step the user will
        # never revert to, so we overwrite it instead of appending.
        prev_job_id = prev_entry.job_id
        prev_record = self._jobs.get(prev_job_id)
        prev_status = prev_record.status if prev_record is not None else None
        cancelled_live = self._jobs.cancel(prev_job_id)
        same_session = (
            session is not None
            and prev_entry.kind == "edit"
            and (prev_entry.snapshot or {}).get("edit_session") == session
            and prev_entry.seq == max(h.seq for h in project.history)
            and prev_entry.seq > 0
        )
        collapse = prev_status == "interrupted" or cancelled_live or same_session
        snapshot = {"edit_session": session} if session is not None else None

        # When collapsing, compare against the entry BEFORE the one being
        # replaced so the auto-label reads "64 -> 8" across a drag, not the
        # last intermediate step's "16 -> 8".
        if collapse:
            baseline_overrides = self._overrides_before(project, prev_entry.seq)
        else:
            baseline_overrides = prev_overrides

        job_id = self._submit_with_overrides(project, new_overrides, force=force)

        derived_label = label
        if derived_label is None:
            if force and new_overrides == baseline_overrides:
                derived_label = "Reprocess (cache bypass)"
            else:
                derived_label = _diff_label(baseline_overrides, new_overrides)

        if collapse:
            seq = prev_entry.seq
            entry = HistoryEntry(
                seq=seq,
                job_id=job_id,
                overrides=new_overrides,
                label=derived_label,
                created_at=_now(),
                snapshot=snapshot or prev_entry.snapshot,
            )
            # Replace in place; current_seq already points at this seq so
            # undo/redo continues to walk the same numeric range.
            idx = next(i for i, h in enumerate(project.history) if h.seq == seq)
            project.history[idx] = entry
            project.updated_at = _now()

            self._persist_project(project, kind="update")
            self._persist_history_entry_replace(project_id, entry)
            log.info(
                "project patched (collapsed): %s seq=%d job=%s label=%r prev_job=%s",
                project_id, seq, job_id, derived_label, prev_job_id,
            )
            return project

        next_seq = max((h.seq for h in project.history), default=-1) + 1
        entry = HistoryEntry(
            seq=next_seq,
            job_id=job_id,
            overrides=new_overrides,
            label=derived_label,
            created_at=_now(),
            snapshot=snapshot,
        )
        project.history.append(entry)
        project.current_seq = next_seq
        project.updated_at = _now()

        self._persist_project(project, kind="update")
        self._persist_history_entry(project_id, entry)
        log.info(
            "project patched: %s seq=%d job=%s label=%r",
            project_id, next_seq, job_id, derived_label,
        )
        return project

    @staticmethod
    def _overrides_before(project: Project, seq: int) -> dict[str, dict[str, Any]]:
        """Return the overrides snapshot of the history entry immediately
        before `seq`, or empty if `seq` is the first entry. Used by the
        collapse path to compute auto-labels against a stable baseline."""
        prior = [h for h in project.history if h.seq < seq]
        if not prior:
            return {}
        prior.sort(key=lambda h: h.seq)
        return prior[-1].overrides

    def forget(self, project_id: str) -> bool:
        """Drop a project from the in-memory map. Used by the API after the
        storage layer has already deleted the DB row + cache entries."""
        with self._lock:
            return self._records.pop(project_id, None) is not None

    def set_cover(self, project_id: str, seq: int | None) -> Project:
        """Pin a specific history seq as the project's cover, or pass
        None to clear (the projects list then auto-picks the latest entry
        that has outputs)."""
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)
        if seq is not None:
            seqs = {h.seq for h in project.history}
            if seq not in seqs:
                raise ValueError(f"project {project_id} has no history seq {seq}")
        project.cover_seq = seq
        project.updated_at = _now()
        self._persist_project(project, kind="update")
        log.info("project cover set: %s -> seq=%s", project_id, seq)
        return project

    def set_description(self, project_id: str, description: str | None) -> Project:
        """Update the project's free-text notes. Does NOT submit a new
        job (description is metadata, not pipeline-affecting input).

        Empty/whitespace-only strings normalize to None so the "no note"
        state is unambiguous in DTO + UI.
        """
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)
        normalized: str | None
        if description is None:
            normalized = None
        else:
            stripped = description.strip()
            normalized = stripped if stripped else None
        project.description = normalized
        project.updated_at = _now()
        self._persist_project(project, kind="update")
        log.info(
            "project description set: %s (len=%s)",
            project_id, len(normalized) if normalized else 0,
        )
        return project

    def rename(self, project_id: str, name: str) -> Project:
        """Give the project the user's own name. Metadata: no new job."""
        stripped = " ".join(name.split())
        if not stripped:
            raise ValueError("a project needs a name")
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)
        project.name = stripped
        project.named = True
        project.updated_at = _now()
        self._persist_project(project, kind="update")
        log.info("project renamed: %s -> %r", project_id, stripped)
        return project

    def swap_sessions(
        self,
        project_id: str,
        *,
        new_base_job: Job,
        new_session_ids: list[str],
        snapshot: dict[str, Any],
        auto_render: bool = True,
        label: str | None = None,
    ) -> tuple[Project, str | None]:
        """Replace the project's source session set with a fresh Job.

        The caller is responsible for upstream validation (compat,
        same-target gate, calibration). Any framework-level overrides
        the rebuild attaches to `new_base_job.param_overrides` (e.g.
        the calibrate node's `dark_bins` metadata sourced from the
        catalog) are merged into the revision's overrides so they
        actually reach the runtime; the stored base_job's
        param_overrides are then cleared, mirroring the contract that
        `create()` enforces.

        Cancels the project's currently-active job before swapping so an
        in-flight pipeline that's about to be superseded by the new
        session set doesn't waste cycles. With `auto_render=False` we
        still cancel + bump history but skip the job submit; the entry
        carries the prior current_seq's job_id so the UI has something
        to attach to until the user kicks a render manually.

        Returns (project, new_job_id). new_job_id is None when
        auto_render=False.
        """
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)

        prev_overrides = project.current_overrides()
        prev_job_id = project.current_entry().job_id
        self._jobs.cancel(prev_job_id)

        # If the rebuild attached framework-level overrides, merge them
        # in (prev wins per-key so user-tuned sliders survive) and
        # strip them from the stored base_job. Same lift-and-clear
        # pattern `create()` uses; without it base_job.param_overrides
        # gets silently dropped because _submit_with_overrides replaces
        # rather than merges.
        if new_base_job.param_overrides:
            prev_overrides = _deep_merge_overrides(
                new_base_job.param_overrides, prev_overrides
            )
            new_base_job = new_base_job.model_copy(
                update={"param_overrides": {}}
            )

        # Swap the underlying base_job + session id list before submitting
        # so the submitted job carries the new external inputs.
        project.base_job = new_base_job
        project.source_session_ids = list(new_session_ids)

        new_job_id: str | None
        if auto_render:
            new_job_id = self._submit_with_overrides(project, prev_overrides)
            entry_job_id = new_job_id
        else:
            new_job_id = None
            # When the user opts out of auto_render the history entry still
            # needs a job_id to point at, so reuse the prior entry's job so
            # the UI can stay attached to it until the user kicks a render.
            entry_job_id = prev_job_id

        next_seq = max((h.seq for h in project.history), default=-1) + 1
        n = len(new_session_ids)
        label = label or f"swap sessions ({n} session{'s' if n != 1 else ''})"
        entry = HistoryEntry(
            seq=next_seq,
            job_id=entry_job_id,
            overrides=prev_overrides,
            label=label,
            created_at=_now(),
            kind="swap_sessions",
            snapshot=snapshot,
        )
        project.history.append(entry)
        project.current_seq = next_seq
        project.updated_at = _now()

        # Reuse the insert path: the project row needs base_job_json +
        # source_session_ids refreshed, which the existing update SQL
        # doesn't touch. We rewrite the row fully via an INSERT OR
        # REPLACE-shaped update below.
        self._persist_project_full(project)
        self._persist_history_entry(project_id, entry)
        log.info(
            "project sessions swapped: %s seq=%d new_sessions=%s job=%s",
            project_id, next_seq, new_session_ids, new_job_id,
        )
        return project, new_job_id

    def upgrade_template(
        self,
        project_id: str,
        *,
        new_template: Template,
    ) -> tuple[Project, str, list[str]]:
        """Move the project from its current template version to `new_template`.

        Per-node cache keys do not include `template_version` (see
        `server/canonical.py:node_hash`), so any node whose identity (id,
        kind, version, params, input edges) is unchanged across the bump will
        cache-hit on the next render. Only the inserted, removed, or
        rewired-input nodes recompute.

        Carries forward the project's current param overrides via
        `migrate_param_overrides` so user-tuned sliders survive the upgrade
        when their nodes still exist in the new template. Overrides for
        removed nodes or removed params are dropped (returned as the third
        element of the tuple for the caller to surface).

        Returns `(project, new_job_id, dropped_overrides)`.

        Raises ProjectNotFound, or ValueError if `new_template.id` does not
        match the project's current template_id or the version does not move
        strictly forward.
        """
        from .template_migrations import migrate_param_overrides

        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)

        if new_template.id != project.template.id:
            raise ValueError(
                f"template id mismatch: project on {project.template.id!r}, "
                f"upgrade target {new_template.id!r}"
            )
        if new_template.version <= project.template.version:
            raise ValueError(
                f"upgrade must move forward: project on v{project.template.version}, "
                f"target v{new_template.version}"
            )

        prev_entry = project.current_entry()
        prev_overrides = prev_entry.overrides
        prev_version = project.template.version
        new_overrides, dropped = migrate_param_overrides(
            new_template, prev_version, prev_overrides
        )

        # Cancel any in-flight render against the old template before we
        # swap. Same pattern as swap_sessions.
        self._jobs.cancel(prev_entry.job_id)

        project.template = new_template
        project.base_job = project.base_job.model_copy(
            update={"template_version": new_template.version}
        )

        new_job_id = self._submit_with_overrides(project, new_overrides)

        next_seq = max((h.seq for h in project.history), default=-1) + 1
        label = f"upgrade template (v{prev_version} -> v{new_template.version})"
        entry = HistoryEntry(
            seq=next_seq,
            job_id=new_job_id,
            overrides=new_overrides,
            label=label,
            created_at=_now(),
            kind="template_upgrade",
            snapshot={
                "from_version": prev_version,
                "to_version": new_template.version,
                "dropped_overrides": dropped,
            },
        )
        project.history.append(entry)
        project.current_seq = next_seq
        project.updated_at = _now()

        self._persist_project_template(project)
        self._persist_history_entry(project_id, entry)
        log.info(
            "project template upgraded: %s v%d -> v%d job=%s dropped=%d",
            project_id, prev_version, new_template.version, new_job_id, len(dropped),
        )
        return project, new_job_id, dropped

    def switch_template(
        self,
        project_id: str,
        *,
        new_template: Template,
        new_base_job: Job,
        label: str,
        reset_nodes: tuple[str, ...] = (),
    ) -> tuple[Project, str]:
        """Move the project onto a different template, keeping its history.

        For target masters changing pipeline family (duo-band data moving to
        the template that splits H-alpha and OIII before debayering). The
        finishing edits carry over for every node id the new template still
        has; `reset_nodes` drop theirs so the new template's defaults apply.
        `new_base_job` must be built for `new_template` from the project's
        sessions; its framework overrides (darks) are lifted as in create().
        """
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)
        ids = {n.id for n in new_template.nodes}
        prev_entry = project.current_entry()
        kept = {
            k: v
            for k, v in prev_entry.overrides.items()
            if k.split("@", 1)[0] in ids and k.split("@", 1)[0] not in reset_nodes
        }
        overrides = _deep_merge_overrides(new_base_job.param_overrides or {}, kept)
        self._jobs.cancel(prev_entry.job_id)
        prev_id = project.template.id
        project.template = new_template
        project.base_job = new_base_job.model_copy(update={"param_overrides": {}})
        new_job_id = self._submit_with_overrides(project, overrides)
        next_seq = max((h.seq for h in project.history), default=-1) + 1
        entry = HistoryEntry(
            seq=next_seq,
            job_id=new_job_id,
            overrides=overrides,
            label=label,
            created_at=_now(),
            kind="template_upgrade",
            snapshot={"from_template": prev_id, "to_template": new_template.id},
        )
        project.history.append(entry)
        project.current_seq = next_seq
        project.updated_at = _now()
        try:
            conn = self._conn()
        except Exception:
            log.exception("could not open catalog DB for project persistence")
        else:
            try:
                with conn:
                    conn.execute(
                        "UPDATE projects SET template_id=?, template_json=?, template_version=?,"
                        " base_job_json=?, current_seq=?, updated_at=? WHERE id=?",
                        (
                            new_template.id,
                            json.dumps(new_template.model_dump(mode="json")),
                            new_template.version,
                            json.dumps(project.base_job.model_dump(mode="json")),
                            project.current_seq,
                            project.updated_at,
                            project.id,
                        ),
                    )
            except sqlite3.Error:
                log.exception("DB write failed during template switch for %s", project.id)
            finally:
                conn.close()
        self._persist_history_entry(project_id, entry)
        log.info(
            "project %s switched %s -> %s job=%s", project_id, prev_id, new_template.id, new_job_id
        )
        return project, new_job_id

    def revert(self, project_id: str, seq: int) -> Project:
        """Move the current pointer to `seq`. Does not submit a new job; the
        prior history entry's job_id is what the UI displays.
        """
        with self._lock:
            project = self._records.get(project_id)
        if project is None:
            raise ProjectNotFound(project_id)
        seqs = {h.seq for h in project.history}
        if seq not in seqs:
            raise ValueError(f"project {project_id} has no history seq {seq}")
        project.current_seq = seq
        project.updated_at = _now()
        self._persist_project(project, kind="update")
        log.info("project reverted: %s -> seq %d", project_id, seq)
        return project

    # -- internals ---------------------------------------------------------

    def _submit_with_overrides(
        self,
        project: Project,
        overrides: dict[str, dict[str, Any]],
        *,
        force: bool = False,
    ) -> str:
        job = project.base_job.model_copy(
            update={"param_overrides": overrides}
        )
        return self._jobs.submit(project.template, job, force=force)

    def _conn(self) -> sqlite3.Connection:
        return open_catalog_db(self._db_path)

    @_retry_persist_on_locked
    def _persist_project(self, project: Project, *, kind: str) -> None:
        try:
            conn = self._conn()
        except Exception as exc:
            if is_locked_error(exc):
                raise
            log.exception("could not open catalog DB for project persistence")
            return
        try:
            with conn:
                if kind == "insert":
                    conn.execute(
                        """
                        INSERT INTO projects
                        (id, name, template_id, template_version, template_json,
                         base_job_json, current_seq, draft_mode, source_session_ids,
                         created_at, updated_at, description, named)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            project.id,
                            project.name,
                            project.template.id,
                            project.template.version,
                            json.dumps(project.template.model_dump(mode="json")),
                            json.dumps(project.base_job.model_dump(mode="json")),
                            project.current_seq,
                            int(project.draft_mode),
                            json.dumps(project.source_session_ids),
                            project.created_at,
                            project.updated_at,
                            project.description,
                            int(project.named),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE projects
                        SET name=?, current_seq=?, draft_mode=?, cover_seq=?,
                            updated_at=?, description=?, named=?
                        WHERE id=?
                        """,
                        (
                            project.name,
                            project.current_seq,
                            int(project.draft_mode),
                            project.cover_seq,
                            project.updated_at,
                            project.description,
                            int(project.named),
                            project.id,
                        ),
                    )
        except sqlite3.Error as exc:
            if is_locked_error(exc):
                raise
            log.exception("DB write failed for project %s", project.id)
        finally:
            conn.close()

    @_retry_persist_on_locked
    def _persist_project_full(self, project: Project) -> None:
        """Rewrite the project row's base_job_json + source_session_ids
        alongside the usual mutable columns. Used by swap_sessions, which
        changes the external-input wiring that the regular update path
        intentionally treats as immutable.
        """
        try:
            conn = self._conn()
        except Exception as exc:
            if is_locked_error(exc):
                raise
            log.exception("could not open catalog DB for project persistence")
            return
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE projects
                    SET name=?, base_job_json=?, current_seq=?, draft_mode=?,
                        source_session_ids=?, cover_seq=?, updated_at=?,
                        description=?, named=?
                    WHERE id=?
                    """,
                    (
                        project.name,
                        json.dumps(project.base_job.model_dump(mode="json")),
                        project.current_seq,
                        int(project.draft_mode),
                        json.dumps(project.source_session_ids),
                        project.cover_seq,
                        project.updated_at,
                        project.description,
                        int(project.named),
                        project.id,
                    ),
                )
        except sqlite3.Error as exc:
            if is_locked_error(exc):
                raise
            log.exception("DB write failed for project %s", project.id)
        finally:
            conn.close()

    @_retry_persist_on_locked
    def _persist_project_template(self, project: Project) -> None:
        """Rewrite the project row's `template_json` + `template_version`
        alongside `base_job_json` (which carries the new template_version).
        Used only by `upgrade_template`; the regular update path treats
        these columns as immutable to keep accidental rewrites from
        invalidating frozen-template assumptions.
        """
        try:
            conn = self._conn()
        except Exception as exc:
            if is_locked_error(exc):
                raise
            log.exception("could not open catalog DB for project persistence")
            return
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE projects
                    SET template_json=?, template_version=?, base_job_json=?,
                        current_seq=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        json.dumps(project.template.model_dump(mode="json")),
                        project.template.version,
                        json.dumps(project.base_job.model_dump(mode="json")),
                        project.current_seq,
                        project.updated_at,
                        project.id,
                    ),
                )
        except sqlite3.Error as exc:
            if is_locked_error(exc):
                raise
            log.exception("DB write failed during template upgrade for %s", project.id)
        finally:
            conn.close()

    @_retry_persist_on_locked
    def _persist_history_entry(self, project_id: str, entry: HistoryEntry) -> None:
        try:
            conn = self._conn()
        except Exception as exc:
            if is_locked_error(exc):
                raise
            return
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO project_history
                    (project_id, seq, job_id, overrides_json, label, created_at,
                     kind, snapshot_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        entry.seq,
                        entry.job_id,
                        json.dumps(entry.overrides),
                        entry.label,
                        entry.created_at,
                        entry.kind,
                        json.dumps(entry.snapshot) if entry.snapshot is not None else None,
                    ),
                )
        except sqlite3.Error as exc:
            if is_locked_error(exc):
                raise
            log.exception("DB write failed for history on project %s", project_id)
        finally:
            conn.close()

    @_retry_persist_on_locked
    def _persist_history_entry_replace(
        self, project_id: str, entry: HistoryEntry
    ) -> None:
        """Overwrite an existing history row's mutable fields. Used by the
        collapse path in patch(); leaves seq/project_id untouched so the
        UNIQUE (project_id, seq) constraint isn't disturbed."""
        try:
            conn = self._conn()
        except Exception as exc:
            if is_locked_error(exc):
                raise
            return
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE project_history
                    SET job_id=?, overrides_json=?, label=?, created_at=?,
                        snapshot_json=?
                    WHERE project_id=? AND seq=?
                    """,
                    (
                        entry.job_id,
                        json.dumps(entry.overrides),
                        entry.label,
                        entry.created_at,
                        json.dumps(entry.snapshot) if entry.snapshot is not None else None,
                        project_id,
                        entry.seq,
                    ),
                )
        except sqlite3.Error as exc:
            if is_locked_error(exc):
                raise
            log.exception(
                "DB write failed replacing history on project %s seq=%d",
                project_id, entry.seq,
            )
        finally:
            conn.close()

    def _row_to_project(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> Project:
        template = Template.model_validate(json.loads(row["template_json"]))
        base_job = Job.model_validate(json.loads(row["base_job_json"]))
        sessions: list[str] = json.loads(row["source_session_ids"])
        project = Project(
            id=row["id"],
            name=row["name"],
            template=template,
            base_job=base_job,
            current_seq=row["current_seq"],
            draft_mode=bool(row["draft_mode"]),
            source_session_ids=sessions,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            # cover_seq is nullable in the DB. Older rows pre-migration
            # land as None which is exactly the 'auto-pick latest' default.
            # sqlite3.Row has no .get(); membership check via keys() is the
            # only safe shape, hence the SIM118 silence.
            cover_seq=(
                row["cover_seq"]
                if "cover_seq" in row.keys()  # noqa: SIM118
                else None
            ),
            # description is nullable; pre-migration rows have no
            # column at all, so we mirror the cover_seq guard pattern.
            description=(
                row["description"]
                if "description" in row.keys()  # noqa: SIM118
                else None
            ),
            named=bool(row["named"]) if "named" in row.keys() else False,  # noqa: SIM118
        )
        history_rows = conn.execute(
            "SELECT * FROM project_history WHERE project_id = ? ORDER BY seq ASC",
            (row["id"],),
        ).fetchall()
        for hr in history_rows:
            # `kind` / `snapshot_json` arrived in v12. Pre-v12 rows lack
            # the columns entirely; default to 'edit' (the only kind
            # that existed before) and None snapshot.
            kind = (
                hr["kind"]
                if "kind" in hr.keys()  # noqa: SIM118
                else "edit"
            ) or "edit"
            snapshot_raw = (
                hr["snapshot_json"]
                if "snapshot_json" in hr.keys()  # noqa: SIM118
                else None
            )
            snapshot: dict[str, Any] | None
            if snapshot_raw:
                try:
                    snapshot = json.loads(snapshot_raw)
                except (ValueError, TypeError):
                    snapshot = None
            else:
                snapshot = None
            project.history.append(
                HistoryEntry(
                    seq=hr["seq"],
                    job_id=hr["job_id"],
                    overrides=json.loads(hr["overrides_json"]),
                    label=hr["label"],
                    created_at=hr["created_at"],
                    kind=kind,
                    snapshot=snapshot,
                )
            )
        return project
