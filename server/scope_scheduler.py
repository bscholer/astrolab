"""Keep the scope busy all night: pick a visible target, switch when the sky or target fails."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from astropy.coordinates import EarthLocation

from server import scope_plan, sky
from server.coverage import TargetTime
from server.pano_sky import Skyline
from server.scope_observe import Observer
from server.scope_plan import Candidate
from server.scope_service import ScopeServiceClient, ScopeServiceError
from server.scope_skymap import SkyMap
from server.telemetry import note, traced

log = logging.getLogger(__name__)
_UNSEEN = "<unseen>"

FRAMES_PER_RUN = 200
EXPOSURE_S = 15
FAIL_STREAK = 10
RESCUE_EVERY_S = 5 * 60
"""How often to ask triage what share of the current target's failed frames are fine."""
RESCUE_KEEPS = 0.5
"""At least this share rescued and a rejection streak doesn't make us leave."""
TALLY_NIGHT_S = 14 * 3600
"""The scheduler's own tally covers one night: frames the library doesn't have
yet. A tally older than this belongs to a night the mirror has long delivered."""
SKIP_AFTER_FAIL_S = 30 * 60
SKIP_AFTER_ERROR_S = 15 * 60
SKY_WAIT_S = 5 * 60
FAULT_WAIT_S = 2 * 60
CLOUD_CODE = "-11504"  # firmware: calibration found no stars to solve
MIN_FREE_GB = 2.0
STUCK_S = 45 * 60
STALL_S = 10 * 60
WEATHER_EVERY_S = 30 * 60
BARREL_OPEN_PITCH = 30.0
REFOCUS_COOLING_C = 2.0
"""Refocus once the tele sensor is this much cooler than at the last focus.
The focuser's best position moves as the tube cools; DWARF users refocus every 2-3 C."""


class Scheduler:
    def __init__(
        self,
        get_client: Callable[[], ScopeServiceClient | None],
        get_site: Callable[[], EarthLocation | None],
        get_targets: Callable[[], list[Candidate]],
        observer: Observer,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        interval_s: float = 60.0,
        notify: Callable[[str, str], None] | None = None,
        get_warning: Callable[[], str | None] | None = None,
        load_progress: Callable[[], dict] | None = None,
        save_progress: Callable[[dict], None] | None = None,
        skymap: SkyMap | None = None,
        rescue_share: Callable[[str], float | None] | None = None,
        library: Callable[[Candidate, str, float | None], TargetTime] | None = None,
        skyline: Callable[[], Skyline | None] | None = None,
    ) -> None:
        """rescue_share(target) is the share of the target's recent failed frames
        our own triage finds good enough to stack (None while unknown). The scope
        flags many usable frames as failed; this corrects the rejection streak,
        the credited integration time and what the sky map learns.

        library(target, filter, since) is the target's time in the library
        (server/coverage.py target_time): its own sessions and others covering
        it, through its filter. It is the record. The scheduler's own tally only
        bridges tonight's frames the mirror hasn't copied yet: from `since`, the
        night's first credited frame, the library's own new time is taken off
        the tally. Without a library (the simulator) the tally is all there is
        and runs across nights."""
        self._get_client = get_client
        self._get_site = get_site
        self._get_targets = get_targets
        self._observer = observer
        self._skymap = skymap
        self._rescue_share = rescue_share
        self._library = library
        self._skyline = skyline or (lambda: None)
        self._capture_options: dict | None = None  # what the connected scope model accepts
        self._rescue: dict[str, tuple[float, float]] = {}
        self._clock = clock
        self.interval_s = interval_s
        self._notify = notify or (lambda *_: None)
        self._get_warning = get_warning or (lambda: None)
        self._weather_checked = -WEATHER_EVERY_S
        self._weather_alerted = False
        self._last_target: str | None = None
        self.mono: Callable[[], float] = time.monotonic
        self._progress: tuple[str | None, int, float] = (None, -1, 0.0)
        self._streak: tuple[str | None, int, int, int] = (None, 0, 0, 0)
        self._streak_job: object = None
        self._save_progress = save_progress or (lambda _p: None)
        self._load_progress = load_progress or dict
        self._loaded: dict[str, float] | None = None
        self._night_start: float | None = None
        self.enabled = False
        self._lock = threading.Lock()
        self._skip: dict[str, float] = {}
        self._sky_wait_until = 0.0
        self._handled_failure: str | None = None
        self._parked = False
        self._sensor_temp: float | None = None
        self._refocus: str | None = None
        self._handled_job: str | None = _UNSEEN
        self._owns_capture = False
        self._fault_alerted: str | None = None
        self._wait_reason = ""
        self._last_frame_at = time.monotonic()
        self._stuck_alerted = False
        self._low_disk_alerted = False
        self.state: dict = {"state": "off"}

    @property
    def _integrated(self) -> dict[str, float]:
        """Seconds credited per target: tonight's with a library, else all-time."""
        if self._loaded is None:
            raw = dict(self._load_progress() or {})
            if self._library is None:
                self._loaded = {k: v for k, v in raw.items() if isinstance(v, (int, float))}
            elif isinstance(raw.get("shot"), dict):
                self._loaded = dict(raw["shot"])
                self._night_start = raw.get("night_start")
            else:
                # An all-time tally from before the library was the record: the
                # library has all of it.
                self._loaded = {}
        if (
            self._library is not None
            and self._night_start is not None
            and self._clock().timestamp() - self._night_start > TALLY_NIGHT_S
        ):
            self._loaded.clear()
            self._night_start = None
        return self._loaded

    def _save(self) -> None:
        if self._library is None:
            self._save_progress(dict(self._integrated))
        else:
            self._save_progress({"night_start": self._night_start, "shot": dict(self._integrated)})

    def snapshot(self) -> dict:
        times = self._times(self._get_targets())
        with self._lock:
            return {
                **self.state,
                "enabled": self.enabled,
                "skipped": sorted(self._active_skips()),
                "integrated_s": dict(self._integrated),
                "time_on_s": {k: v[0] for k, v in times.items()},
                "rejected_s": {k: v[1] for k, v in times.items()},
            }

    def _set(self, **kw) -> None:
        with self._lock:
            changed = (kw.get("state"), kw.get("reason")) != (
                self.state.get("state"),
                self.state.get("reason"),
            )
            self.state = kw
        note(scheduler_state=kw.get("state"), reason=kw.get("reason"), target=kw.get("target"))
        if changed:
            log.info("scheduler %s: %s", kw.get("state"), kw.get("reason") or kw.get("target"))

    def _active_skips(self) -> set[str]:
        now = time.time()
        return {n for n, until in self._skip.items() if until > now}

    def _skip_target(self, name: str | None, seconds: float) -> None:
        if name:
            self._skip[name] = time.time() + seconds

    @traced("scope.tick")
    def tick(self) -> None:
        client, loc = self._get_client(), self._get_site()
        if not self.enabled:
            self._set(state="off")
            return
        if client is None or loc is None:
            self._set(state="waiting", reason="scope service or site not configured")
            return
        now = self._clock()
        obs = self._observer.snapshot()
        if obs.get("state") == "running" and obs.get("step") != "capturing":
            self._set(state="observing", target=obs.get("target"), reason=obs.get("step"))
            return
        try:
            status = client.call("getStatus") or {}
            job = status.get("job") or {}
            self._check_weather(status)
            self._check_disk(status)
            self._sensor_temp = status.get("tele_sensor_temperature_c")
            capturing = job.get("state") == "running"
            if capturing:
                self._owns_capture = True
            elif job.get("state") == "done":
                self._owns_capture = False
            if status.get("busy_elsewhere"):
                if self._owns_capture:
                    log.warning("scope still shoots a capture that astrolab started, stopping it")
                    self._owns_capture = False
                    client.call("stopCapture")
                    self._set(state="waiting", reason="stopping a capture the relay lost track of")
                    return
                self._set(state="waiting", reason="scope is busy with another capture")
                return
            if not scope_plan.in_window(loc, now):
                if capturing:
                    client.call("stopCapture")
                elif not self._parked:
                    self._park(client)
                self._last_frame_at = self.mono()
                self._set(state="waiting", reason="outside the night window")
                return
            self._parked = False
            self._step(client, loc, now, job, capturing)
            self._watch()
        except ScopeServiceError as exc:
            if self.state.get("state") != "error":
                self._notify("Scope error", str(exc))
            self._set(state="error", reason=str(exc))

    def _cooled(self, obs: dict, target: str | None) -> float | None:
        """Degrees the sensor cooled since the last focus on this target, once due."""
        then, now = obs.get("focus_temp_c"), self._sensor_temp
        if obs.get("target") != target or then is None or now is None:
            return None
        cooled = float(then) - float(now)
        return cooled if cooled >= REFOCUS_COOLING_C else None

    def _check_disk(self, status: dict) -> None:
        """Alert once when the scope SD card runs low. A full card refuses every capture."""
        free = status.get("sd_free_gb")
        if free is None or free >= MIN_FREE_GB:
            self._low_disk_alerted = False
        elif not self._low_disk_alerted:
            self._low_disk_alerted = True
            log.warning("scope SD card nearly full: %.1f GB free", free)
            self._notify("Scope", f"SD card nearly full ({free:.1f} GB free). Captures will fail.")

    def _watch(self) -> None:
        """Alert once when no accepted frame arrives for STUCK_S inside the night window."""
        idle = self.mono() - self._last_frame_at
        if idle > STUCK_S and not self._stuck_alerted:
            self._stuck_alerted = True
            why = self.state.get("reason") or self.state.get("state")
            log.warning("no accepted frames for %d min: %s", idle // 60, why)
            self._notify("Scope", f"No frames for {int(idle // 60)} min. Status: {why}")

    def _check_weather(self, status: dict) -> None:
        """Alert once per warning when rain is forecast and the barrel is open. Never closes it."""
        if self.mono() - self._weather_checked < WEATHER_EVERY_S:
            return
        self._weather_checked = self.mono()
        try:
            warning = self._get_warning()
        except Exception:
            log.warning("weather check failed", exc_info=True)
            return
        if warning is None:
            self._weather_alerted = False
        elif not self._weather_alerted and (status.get("pitch") or 0) > BARREL_OPEN_PITCH:
            self._weather_alerted = True
            self._notify("Scope weather", f"{warning}. Bring the scope in.")

    def _stalled(self, target: str | None, job: dict) -> bool:
        """True when the frame count has not moved for STALL_S."""
        count = job.get("captured") or 0
        name, last, since = self._progress
        if name != target or count != last:
            self._progress = (target, count, self.mono())
            return False
        return self.mono() - since > STALL_S

    def _account(self, target: str | None, job: dict) -> int:
        """Track rejected frames in a row and credit accepted frames as integration time.

        Any accepted frame since the last tick resets the streak. Returns the streak.

        Only frames of a job shot for `target` count. Right after a switch the
        scope still reports the previous target's finished job; its frames
        are the baseline, not new ones. Counting from zero there credited
        that whole job to the new target on every retry (a cloudy night of
        failed calibrations gave M 78 an hour with no frames at all).
        """
        captured, failed = job.get("captured") or 0, job.get("failed") or 0
        job_id = job.get("id")
        if job_id is not None and self._streak_job is None and self._streak == (None, 0, 0, 0):
            # First look at a job since this process started, as after a restart
            # mid-capture: its frames so far were credited before the restart, so
            # they are the baseline, not new frames.
            self._streak_job = job_id
            self._streak = (target, captured, failed, 0)
            return 0
        name, last_c, last_f, streak = self._streak
        new_job = captured < last_c or (
            job_id is not None and self._streak_job is not None and job_id != self._streak_job
        )
        if new_job:
            last_c = last_f = 0
            if name != target:
                streak = 0
        elif name is not None and name != target:
            # Same job, new target: the old target's frames.
            last_c, last_f, streak = captured, failed, 0
        self._streak_job = job_id
        new_failed = failed - last_f
        accepted = (captured - last_c) - new_failed
        share = 0.0
        if target and new_failed > 0:
            share = self._share(target, force=streak + new_failed >= FAIL_STREAK)
        rescued = round(new_failed * share)
        self._learn(target, accepted + rescued, new_failed - rescued)
        if accepted + rescued > 0:
            self._credit(target, accepted + rescued)
        if accepted > 0 or (new_failed > 0 and share >= RESCUE_KEEPS):
            streak = 0
        else:
            streak += new_failed
        self._streak = (target, captured, failed, streak)
        return streak

    def _share(self, target: str, force: bool = False) -> float:
        """The target's last known rescue share, refreshed every RESCUE_EVERY_S."""
        share, at = self._rescue.get(target, (0.0, -RESCUE_EVERY_S))
        if self._rescue_share is None or (not force and self.mono() - at < RESCUE_EVERY_S):
            return share
        try:
            fresh = self._rescue_share(target)
        except Exception:
            log.warning("rescue check for %s failed", target, exc_info=True)
            fresh = None
        if fresh is not None:
            share = fresh
            log.info("%s: triage finds %d%% of recent failed frames usable", target, fresh * 100)
        self._rescue[target] = (share, self.mono())
        return share

    def _learn(self, target: str | None, good: int, failed: int) -> None:
        """Note where in the sky these frames came out good or failed."""
        if self._skymap is None or (good <= 0 and failed <= 0):
            return
        cand = next((c for c in self._get_targets() if c.name == target), None)
        loc = self._get_site()
        if cand is None or loc is None:
            return
        now = self._clock()
        try:
            alt, az = sky.alt_az_now(cand.ra_deg, cand.dec_deg, loc, now)
            self._skymap.record(alt, az, good, failed, now, float(loc.lon.deg))
        except Exception:
            log.warning("could not note %s on the sky map", target, exc_info=True)

    def _credit(self, target: str | None, frames: int) -> None:
        cand = next((c for c in self._get_targets() if c.name == target), None)
        if cand is None:
            return
        exposure = scope_plan.capture_settings(cand, self._capture_options).exposure_s
        self._last_frame_at = self.mono()
        self._stuck_alerted = False
        tally = self._integrated
        if self._library is not None and self._night_start is None:
            self._night_start = self._clock().timestamp()
        tally[cand.name] = tally.get(cand.name, 0.0) + frames * exposure
        self._save()

    def _times(self, targets: list[Candidate]) -> dict[str, tuple[float, float]]:
        """(usable, rejected) seconds per target. Usable is the library's time
        through the target's filter, its own sessions and others covering it (a
        mosaic panel over the Heart counts for the Heart, and the other way
        round), plus tonight's frames the mirror hasn't copied yet. The night
        goes where the stack is thinnest."""
        tally = self._integrated
        out = {}
        for c in targets:
            shot = tally.get(c.name, 0.0)
            if self._library is None:
                out[c.name] = (shot, 0.0)
                continue
            try:
                # Only time through the filter the target shoots with: astro
                # nights over a duo-band panel can't go in its stack.
                filt = scope_plan.capture_settings(c, self._capture_options).filter
                lib = self._library(c, filt, self._night_start)
            except Exception:
                log.warning("could not look up %s in the library", c.name, exc_info=True)
                out[c.name] = (shot, 0.0)
                continue
            # Tonight's tally, less what of it has reached the library.
            pending = max(0.0, shot - lib.usable_since_s)
            out[c.name] = (lib.usable_s + pending, lib.rejected_s)
        return out

    def _time_on(self, targets: list[Candidate]) -> dict[str, float]:
        return {k: v[0] for k, v in self._times(targets).items()}

    def _goal_reached(self) -> set[str]:
        """Targets with their goal in hand, counting time shot under other names
        that covers them: a mosaic panel over 6 hours of Heart nights is done."""
        targets = [c for c in self._get_targets() if c.goal_hours]
        time_on = self._time_on(targets)
        return {c.name for c in targets if time_on[c.name] >= (c.goal_hours or 0) * 3600}

    def _park(self, client) -> None:
        """Close the barrel once per day. A service without the operation stays as it is."""
        try:
            client.call("closeBarrel", timeout=90)
            self._parked = True
        except ScopeServiceError as exc:
            if exc.code == "unsupported":
                self._parked = True
            else:
                raise

    def _wait(self, reason: str, seconds: float) -> None:
        self._sky_wait_until = time.time() + seconds
        self._wait_reason = reason
        log.info("waiting %d min: %s", seconds // 60, reason)

    def _handle_observe_failure(self, target: str | None, obs: dict) -> None:
        error, step = obs.get("error") or "", obs.get("step")
        log.warning("observation of %s failed while %s: %s", target, step, error)
        if step == "calibrating" and (CLOUD_CODE in error or "timed out" in error):
            self._wait("sky not clear: calibration found no stars", SKY_WAIT_S)
            self._notify("Scope", "Sky not clear: calibration failed. Waiting and retrying.")
        elif step in ("preparing", "calibrating"):
            self._wait(f"scope fault: {error}", FAULT_WAIT_S)
            if self._fault_alerted != error:
                self._fault_alerted = error
                self._notify("Scope", f"Scope fault, not cloud: {error}. Retrying soon.")
        else:
            self._skip_target(target, SKIP_AFTER_ERROR_S)

    def _blocked(self):
        """What stands in the way: patches learned from failed frames, and the skyline the
        panorama traced (houses, trees). Either one rules a direction out."""
        checks = []
        if self._skymap:
            checks.append(self._skymap.blocked)
        try:
            line = self._skyline()
        except Exception:
            log.exception("could not read the skyline")
            line = None
        if line is not None:
            checks.append(line.blocks)
        if not checks:
            return None
        return lambda alt, az: any(check(alt, az) for check in checks)

    def _step(self, client, loc, now, job, capturing) -> None:
        blocked = self._blocked()
        obs = self._observer.snapshot()
        current = obs.get("target")
        streak = self._account(current, job) if current else 0
        if obs.get("state") == "running" and obs.get("step") != "capturing":
            self._set(state="observing", target=current, reason=obs.get("step"))
            return
        if self._handled_job == _UNSEEN:
            self._handled_job = job.get("id")
        if job.get("state") == "failed" and job.get("id") != self._handled_job:
            self._handled_job = job.get("id")
            error = job.get("error") or "unknown error"
            log.warning("capture job %s failed: %s", job.get("id"), error)
            self._notify("Scope", f"Capture job failed: {error}")
            client.call("stopCapture")
            self._set(state="waiting", reason=f"capture job failed: {error}")
            return
        if obs.get("state") == "failed" and self._handled_failure != obs.get("error"):
            self._handled_failure = obs.get("error")
            self._handle_observe_failure(current, obs)
        if not capturing and time.time() < self._sky_wait_until:
            self._set(state="waiting", reason=self._wait_reason)
            return
        if capturing:
            cand = next((c for c in self._get_targets() if c.name == current), None)
            stalled = self._stalled(current, job)
            rejecting = streak >= FAIL_STREAK
            done = current in self._goal_reached()
            bad = (
                stalled
                or rejecting
                or done
                or cand is None
                or scope_plan.usable(cand, loc, now, blocked=blocked) is None
            )
            if not bad:
                cooled = self._cooled(obs, current)
                if cooled is not None:
                    # Stop now, focus on the next tick once the relay has let go of the capture.
                    log.info("%s: sensor %.1f C cooler than at focus, refocusing", current, cooled)
                    note(refocus_target=current, cooled_c=cooled)
                    client.call("stopCapture")
                    self._refocus = current
                    self._set(state="switching", target=current,
                              reason=f"refocusing: sensor {cooled:.1f} C cooler")
                    return
                self._set(state="observing", target=current, reason="capturing")
                return
            if rejecting or stalled:
                self._skip_target(current, SKIP_AFTER_FAIL_S)
                why = "stalled" if stalled else f"{FAIL_STREAK} frames in a row rejected"
                self._notify("Scope", f"Leaving {current}: {why}")
            if done:
                self._notify("Scope", f"Integration goal reached for {current}")
            client.call("stopCapture")
            self._set(state="switching", reason=f"leaving {current}")
            return
        targets = self._get_targets()
        if self._refocus is not None:
            name, self._refocus = self._refocus, None
            cand = next((c for c in targets if c.name == name), None)
            if cand is not None and scope_plan.usable(cand, loc, now, blocked=blocked) is not None:
                cs = scope_plan.capture_settings(cand, self._capture_options)
                self._observer.start(
                    client, cand.name, cand.ra_deg, cand.dec_deg, FRAMES_PER_RUN,
                    cs.exposure_s, cs.gain, cs.filter, refocus_only=True,
                )
                self._set(state="observing", target=cand.name, reason="refocusing")
                return
        pick = scope_plan.pick_target(
            targets,
            loc,
            now,
            skip=frozenset(self._active_skips() | self._goal_reached()),
            blocked=blocked,
            integrated=self._time_on(targets),
        )
        if pick is None:
            self._set(state="waiting", reason="no usable target, retrying")
            return
        c = pick.target
        self._sky_wait_until = 0.0
        info = scope_plan.service_info(client)
        if info is not None:  # else keep the last options; the start below reports a service away
            self._capture_options = scope_plan.capture_options(info)
        cs = scope_plan.capture_settings(c, self._capture_options)
        self._observer.start(
            client, c.name, c.ra_deg, c.dec_deg, FRAMES_PER_RUN, cs.exposure_s, cs.gain, cs.filter
        )
        if c.name != self._last_target:
            self._notify("Scope", f"Now shooting {c.name}")
            self._last_target = c.name
        self._set(state="observing", target=c.name, reason="starting")

    def start(self) -> None:
        def loop() -> None:
            while True:
                try:
                    self.tick()
                except Exception:
                    log.exception("scope scheduler tick failed")
                time.sleep(self.interval_s)

        threading.Thread(target=loop, name="astrolab-scope-scheduler", daemon=True).start()
