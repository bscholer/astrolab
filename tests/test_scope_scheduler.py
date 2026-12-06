"""Scheduler decisions: start, keep, leave on failure, wait outside the night."""

from __future__ import annotations

import time
from datetime import UTC, datetime

from astropy.time import Time

from server import sky
from server.coverage import TargetTime
from server.scope_plan import Candidate
from server.scope_scheduler import Scheduler
from server.scope_service import ScopeServiceError

LOC = sky.observer_location(37.0, -122.0, 100.0)
NIGHT = datetime(2026, 11, 7, 6, 0, tzinfo=UTC)
DAY = datetime(2026, 11, 7, 20, 0, tzinfo=UTC)


def _target(name: str) -> Candidate:
    lst = Time(NIGHT, scale="utc").sidereal_time("apparent", longitude=LOC.lon).deg
    return Candidate(name, float(lst), 37.0)


class FakeClient:
    def __init__(self, job=None):
        self.job = job or {}
        self.calls: list[str] = []

    def call(self, op, payload=None, timeout=None):
        self.calls.append(op)
        return {"job": self.job} if op == "getStatus" else {}


class FakeObserver:
    def __init__(self, state=None):
        self.state = state or {"state": "idle"}
        self.started: list[str] = []

    def snapshot(self):
        return dict(self.state)

    def start(self, client, name, *args):
        self.started.append(name)
        self.args = args


def _sched(client, observer, now, targets):
    s = Scheduler(lambda: client, lambda: LOC, lambda: targets, observer, clock=lambda: now)
    s.enabled = True
    return s


def test_streak_counts_rejections_since_the_last_accepted_frame():
    s = _sched(FakeClient(), FakeObserver(), NIGHT, [_target("a")])
    assert s._account("a", {"captured": 6, "failed": 6}) == 6
    assert s._account("a", {"captured": 10, "failed": 10}) == 10
    assert s._account("a", {"captured": 12, "failed": 10}) == 0
    assert s._account("b", {"captured": 3, "failed": 3}) == 3


def test_accepted_frames_add_integration_time_at_the_target_exposure():
    saved = []
    s = Scheduler(
        lambda: FakeClient(),
        lambda: LOC,
        lambda: [Candidate("a", 0, 0, exposure_s=30)],
        FakeObserver(),
        save_progress=saved.append,
    )
    s._account("a", {"captured": 6, "failed": 2})
    s._account("a", {"captured": 10, "failed": 2})
    assert s._integrated["a"] == 8 * 30 and saved[-1] == {"a": 240}


def test_target_at_its_goal_is_stopped_and_not_picked_again():
    client = FakeClient({"state": "running", "captured": 4, "failed": 0})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    a = Candidate(_target("a").name, _target("a").ra_deg, _target("a").dec_deg, goal_hours=0.01)
    s = _sched(client, obs, NIGHT, [a, _target("b")])
    s.tick()
    assert "stopCapture" in client.calls
    client.job = {}
    s.tick()
    assert obs.started == ["b"]


def test_nebula_defaults_to_duo_and_overrides_win():
    from server.scope_plan import capture_settings

    assert capture_settings(Candidate("m42", 0, 0, "Emission Nebula")).filter == "duo"
    assert capture_settings(Candidate("m31", 0, 0, "Galaxy")).filter == "astro"
    assert capture_settings(Candidate("m31", 0, 0)).gain == 60
    c = Candidate("x", 0, 0, "Emission Nebula", "astro", 30, 80)
    assert (c.filter, capture_settings(c).exposure_s, capture_settings(c).gain) == ("astro", 30, 80)


def test_idle_scope_starts_a_target():
    obs = FakeObserver()
    _sched(FakeClient(), obs, NIGHT, [_target("a")]).tick()
    assert obs.started == ["a"]


def test_daytime_stops_capture_and_starts_nothing():
    client, obs = FakeClient({"state": "running"}), FakeObserver()
    _sched(client, obs, DAY, [_target("a")]).tick()
    assert "stopCapture" in client.calls and not obs.started


def test_failing_target_is_stopped_then_skipped_for_the_next_pick():
    client = FakeClient({"state": "running", "captured": 10, "failed": 10})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    s = _sched(client, obs, NIGHT, [_target("a"), _target("b")])
    s.tick()
    assert "stopCapture" in client.calls
    client.job = {}
    s.tick()
    assert obs.started == ["b"]


def test_healthy_capture_is_left_alone():
    client = FakeClient({"state": "running", "captured": 10, "failed": 1})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    _sched(client, obs, NIGHT, [_target("a")]).tick()
    assert client.calls == ["getStatus"] and not obs.started


def test_off_by_default_does_nothing():
    client, obs = FakeClient(), FakeObserver()
    s = _sched(client, obs, NIGHT, [_target("a")])
    s.enabled = False
    s.tick()
    assert not client.calls


def test_calibration_failure_waits_for_the_sky_instead_of_trying_every_target():
    client = FakeClient()
    obs = FakeObserver(
        {"state": "failed", "step": "calibrating", "target": "a", "error": "code -11504"}
    )
    s = _sched(client, obs, NIGHT, [_target("a"), _target("b")])
    s.tick()
    s.tick()
    assert not obs.started
    assert s.snapshot()["state"] == "waiting"


def test_barrel_closes_once_when_the_night_ends():
    client, obs = FakeClient(), FakeObserver()
    s = _sched(client, obs, DAY, [_target("a")])
    s.tick()
    s.tick()
    assert client.calls.count("closeBarrel") == 1


def test_barrel_closes_again_after_the_next_night():
    client, obs = FakeClient(), FakeObserver()
    now = {"t": DAY}
    s = Scheduler(lambda: client, lambda: LOC, lambda: [_target("a")], obs, clock=lambda: now["t"])
    s.enabled = True
    s.tick()
    now["t"] = NIGHT
    s.tick()
    now["t"] = DAY
    s.tick()
    assert client.calls.count("closeBarrel") == 2


def test_stalled_capture_is_stopped_and_the_target_skipped():
    client = FakeClient({"state": "running", "captured": 10, "failed": 0})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    clock = {"t": 0.0}
    s = _sched(client, obs, NIGHT, [_target("a"), _target("b")])
    s.mono = lambda: clock["t"]
    s.tick()
    assert "stopCapture" not in client.calls
    clock["t"] = 11 * 60
    s.tick()
    assert "stopCapture" in client.calls
    assert "a" in s.snapshot()["skipped"]


def test_progress_resets_the_stall_timer():
    client = FakeClient({"state": "running", "captured": 10, "failed": 0})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    clock = {"t": 0.0}
    s = _sched(client, obs, NIGHT, [_target("a")])
    s.mono = lambda: clock["t"]
    s.tick()
    clock["t"] = 9 * 60
    client.job = {"state": "running", "captured": 11, "failed": 0}
    s.tick()
    clock["t"] = 18 * 60
    s.tick()
    assert "stopCapture" not in client.calls


def test_alerts_fire_on_new_target_and_failing_target_only_once_per_change():
    msgs = []
    client = FakeClient()
    obs = FakeObserver()
    s = Scheduler(
        lambda: client,
        lambda: LOC,
        lambda: [_target("a"), _target("b")],
        obs,
        clock=lambda: NIGHT,
        notify=lambda t, m: msgs.append(m),
    )
    s.enabled = True
    s.tick()
    assert len(msgs) == 1 and msgs[0].startswith("Now shooting")
    obs.state = {"state": "done", "step": "capturing", "target": msgs[0].split()[-1]}
    client.job = {"state": "running", "captured": 10, "failed": 10}
    s.tick()
    assert any(m.startswith("Leaving") for m in msgs)


def test_rain_alert_fires_once_while_open_and_never_closes_the_barrel():
    msgs = []
    client = FakeClient()
    client.call = lambda op, payload=None, timeout=None: (
        client.calls.append(op) or ({"pitch": 140.0} if op == "getStatus" else {})
    )
    clock = {"t": 0.0}
    s = Scheduler(
        lambda: client,
        lambda: LOC,
        lambda: [],
        FakeObserver(),
        clock=lambda: NIGHT,
        notify=lambda t, m: msgs.append(m),
        get_warning=lambda: "rain forecast (3.0 mm)",
    )
    s.mono = lambda: clock["t"]
    s.enabled = True
    s.tick()
    clock["t"] = 3600
    s.tick()
    assert [m for m in msgs if "Bring the scope in" in m] == [
        "rain forecast (3.0 mm). Bring the scope in."
    ]
    assert "closeBarrel" not in client.calls


def test_no_rain_alert_when_barrel_is_closed():
    msgs = []
    client = FakeClient()
    client.call = lambda op, payload=None, timeout=None: (
        client.calls.append(op) or ({"pitch": 12.5} if op == "getStatus" else {})
    )
    s = Scheduler(
        lambda: client,
        lambda: LOC,
        lambda: [],
        FakeObserver(),
        clock=lambda: NIGHT,
        notify=lambda t, m: msgs.append(m),
        get_warning=lambda: "snow forecast (1.0 cm)",
    )
    s.enabled = True
    s.tick()
    assert not any("Bring" in m for m in msgs)


class BusyClient(FakeClient):
    def __init__(self, status, fail_capture=False):
        super().__init__()
        self.status = status
        self.fail_capture = fail_capture

    def call(self, op, payload=None, timeout=None):
        self.calls.append(op)
        if op == "getStatus":
            return self.status
        if op == "startCapture" and self.fail_capture:
            raise ScopeServiceError("capture failed, code -11501")
        return {}


def test_scope_busy_elsewhere_means_no_motor_commands_and_no_park():
    client = BusyClient({"busy_elsewhere": True, "pitch": 140.0})
    obs = FakeObserver()
    s = _sched(client, obs, DAY, [_target("a")])
    s.tick()
    assert client.calls == ["getStatus"]
    assert not obs.started
    assert "busy" in s.snapshot()["reason"]


def _failed(step, error, target="a"):
    return {"state": "failed", "step": step, "target": target, "error": error}


def test_cloud_calibration_waits_then_retries_the_full_observation():
    obs = FakeObserver(_failed("calibrating", "calibrate failed, code -11504"))
    s = _sched(FakeClient(), obs, NIGHT, [_target("a")])
    s.tick()
    assert "sky not clear" in s.snapshot()["reason"]
    assert not obs.started
    s._sky_wait_until = time.time() - 1
    obs.state = {"state": "idle"}
    s.tick()
    assert obs.started == ["a"]


def test_calibration_that_never_solves_counts_as_cloud_not_as_a_fault():
    obs = FakeObserver(_failed("calibrating", "calibrating: calibration timed out"))
    s = _sched(FakeClient(), obs, NIGHT, [_target("a")])
    s.tick()
    assert "sky not clear" in s.snapshot()["reason"]


def test_other_calibration_errors_are_a_fault_alerted_once_and_retried_sooner_than_cloud():
    msgs = []
    obs = FakeObserver(_failed("calibrating", "scope closed the connection"))
    s = _sched(FakeClient(), obs, NIGHT, [_target("a")])
    s._notify = lambda t, m: msgs.append(m)
    s.tick()
    s.tick()
    assert s.snapshot()["reason"].startswith("scope fault")
    assert len([m for m in msgs if "not cloud" in m]) == 1
    assert 60 < s._sky_wait_until - time.time() <= 2 * 60


def test_failed_capture_job_stops_the_scope_and_pauses_one_tick_before_a_new_target():
    client = FakeClient({"id": "j1", "state": "done"})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    s = _sched(client, obs, NIGHT, [_target("a")])
    s.tick()
    obs.started.clear()
    client.job = {"id": "j2", "state": "failed", "error": "scope closed the connection"}
    s.tick()
    assert client.calls.count("stopCapture") == 1
    assert not obs.started
    assert "capture job failed" in s.snapshot()["reason"]
    s.tick()
    assert client.calls.count("stopCapture") == 1
    assert obs.started == ["a"]


def test_a_failed_job_left_from_before_a_restart_is_not_acted_on():
    client = FakeClient({"id": "old", "state": "failed", "error": "x"})
    obs = FakeObserver()
    s = _sched(client, obs, NIGHT, [_target("a")])
    s.tick()
    assert "stopCapture" not in client.calls
    assert obs.started == ["a"]


def test_stuck_alert_fires_once_after_no_frames_and_rearms_when_frames_arrive():
    msgs = []
    clock = {"t": 0.0}
    client = FakeClient({"id": "j", "state": "running", "captured": 0, "failed": 0})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    s = _sched(client, obs, NIGHT, [_target("a")])
    s.mono = lambda: clock["t"]
    s._last_frame_at = 0.0
    s._notify = lambda t, m: msgs.append(m)
    clock["t"] = 44 * 60
    s.tick()
    assert not any("No frames" in m for m in msgs)
    clock["t"] = 46 * 60
    s.tick()
    s.tick()
    assert len([m for m in msgs if "No frames" in m]) == 1
    client.job = {"id": "j", "state": "running", "captured": 3, "failed": 0}
    s.tick()
    assert s._stuck_alerted is False


def test_low_disk_alerts_once_and_rearms_after_space_is_freed():
    msgs = []
    client = BusyClient({"sd_free_gb": 0.0})
    s = _sched(client, FakeObserver(), NIGHT, [_target("a")])
    s._notify = lambda t, m: msgs.append(m)
    s.tick()
    s.tick()
    assert len([m for m in msgs if "SD card" in m]) == 1
    client.status = {"sd_free_gb": 50.0}
    s.tick()
    client.status = {"sd_free_gb": 0.5}
    s.tick()
    assert len([m for m in msgs if "SD card" in m]) == 2


def test_capture_astrolab_started_but_the_relay_lost_is_stopped_while_a_foreign_one_is_left():
    client = BusyClient({"job": {"id": "j", "state": "running"}})
    obs = FakeObserver({"state": "done", "step": "capturing", "target": "a"})
    s = _sched(client, obs, NIGHT, [_target("a")])
    s.tick()
    client.status = {"job": None, "busy_elsewhere": True}
    s.tick()
    assert client.calls.count("stopCapture") == 1
    s.tick()
    assert client.calls.count("stopCapture") == 1
    assert "busy" in s.snapshot()["reason"]


def test_frames_are_noted_on_the_sky_map_where_the_target_is():
    from server import sky
    from server.scope_skymap import SkyMap, cell_key

    store: dict = {}
    skymap = SkyMap(lambda: store.get("c", {}), lambda c: store.update(c=c))
    target = _target("a")
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [target], FakeObserver(), clock=lambda: NIGHT,
        skymap=skymap,
    )
    s._account("a", {"captured": 6, "failed": 2})
    alt, az = sky.alt_az_now(target.ra_deg, target.dec_deg, LOC, NIGHT)
    cell = skymap.cells()[cell_key(alt, az)]
    assert (cell["good"], cell["failed"]) == (4, 2)
    s._account("a", {"captured": 6, "failed": 2})
    assert skymap.cells()[cell_key(alt, az)]["good"] == 4


def test_usable_failed_frames_keep_the_target_and_count_as_time():
    saved = []
    shares = {"a": 0.9}
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [Candidate("a", 0, 0, exposure_s=30)],
        FakeObserver(), save_progress=saved.append, rescue_share=lambda t: shares.get(t),
    )
    # Twelve frames the scope calls failed, but triage finds 90% usable:
    # no streak, and the usable ones count toward the goal.
    assert s._account("a", {"captured": 12, "failed": 12}) == 0
    assert s._integrated["a"] == round(12 * 0.9) * 30
    # When triage doesn't know yet, the scope's word stands.
    shares.clear()
    s2 = Scheduler(lambda: FakeClient(), lambda: LOC, lambda: [_target("b")], FakeObserver(),
                   rescue_share=lambda t: None)
    assert s2._account("b", {"captured": 12, "failed": 12}) == 12


def test_switching_target_does_not_credit_the_previous_targets_job():
    """After a switch the scope still reports the last target's finished job.
    Its frames are not the new target's: retries on a cloudy night credited
    that job again and again (M 78 got an hour with no frames)."""
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC,
        lambda: [Candidate("a", 0, 0, exposure_s=30), Candidate("b", 0, 0, exposure_s=30)],
        FakeObserver(),
    )
    # The scope's job from before this process started is the baseline.
    s._account("a", {"id": "j0", "captured": 7, "failed": 0})
    s._account("a", {"id": "j1", "captured": 100, "failed": 0})
    assert s._integrated["a"] == 100 * 30
    # Calibrating "b" fails, then "a" again, then "b": still job j1 each time.
    for target in ("b", "a", "b"):
        s._account(target, {"id": "j1", "captured": 100, "failed": 0})
    assert s._integrated.get("b", 0) == 0
    assert s._integrated["a"] == 100 * 30
    # B's own job starts: its frames count from zero.
    s._account("b", {"id": "j2", "captured": 4, "failed": 0})
    assert s._integrated["b"] == 4 * 30
    # Without job ids, a count that drops still marks a new job.
    s._account("a", {"captured": 100, "failed": 0})
    s._account("b", {"captured": 100, "failed": 0})
    s._account("b", {"captured": 2, "failed": 0})
    assert s._integrated["b"] == 6 * 30


def test_time_shot_under_other_names_counts_where_it_covers():
    """Two mosaic panels at the same height: the one over the Heart, which has
    hours from earlier Heart nights, gives way to the one over the bare Soul."""
    heart, soul = _target("Heart panel 1 of 2"), _target("Heart panel 2 of 2")
    credit = {heart.name: 8 * 3600.0, soul.name: 0.0}
    obs = FakeObserver()
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [heart, soul], obs,
        clock=lambda: NIGHT, library=lambda c, _f, _s: TargetTime(credit[c.name], 0.0, 0.0),
    )
    s.enabled = True
    s.tick()
    assert obs.started == [soul.name]
    assert s._time_on([heart, soul]) == {heart.name: 8 * 3600.0, soul.name: 0.0}


def test_a_broken_sky_lookup_falls_back_to_time_by_name():
    def broken(_c, _f, _s):
        raise RuntimeError("db gone")

    obs = FakeObserver()
    s = Scheduler(lambda: FakeClient(), lambda: LOC, lambda: [_target("a")], obs,
                  clock=lambda: NIGHT, library=broken)
    s.enabled = True
    s.tick()
    assert obs.started == ["a"]


def test_time_under_other_names_counts_towards_the_goal_and_shows():
    """A panel over the Heart's earlier nights already meets its goal; the
    panel over the Soul is the one that gets shot."""
    up = _target("x")
    heart = Candidate("Heart panel 1 of 2", up.ra_deg, up.dec_deg, goal_hours=4)
    soul = Candidate("Heart panel 2 of 2", up.ra_deg, up.dec_deg, goal_hours=4)
    credit = {heart.name: 6.6 * 3600, soul.name: 0.0}
    obs = FakeObserver()
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [heart, soul], obs,
        clock=lambda: NIGHT, library=lambda c, _f, _s: TargetTime(credit[c.name], 0.0, 0.0),
    )
    s.enabled = True
    assert s._goal_reached() == {heart.name}
    s.tick()
    assert obs.started == [soul.name]
    assert s.snapshot()["time_on_s"] == {heart.name: 6.6 * 3600, soul.name: 0.0}


def test_a_restart_mid_capture_does_not_credit_the_running_job_again():
    """After a restart the scope still reports the job it was on; its frames
    so far were credited by the process before. Only new frames count."""
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [Candidate("a", 0, 0, exposure_s=15)],
        FakeObserver(), load_progress=lambda: {"a": 120 * 15.0},
    )
    s._account("a", {"id": "j1", "captured": 120, "failed": 3})
    assert s._integrated["a"] == 120 * 15
    s._account("a", {"id": "j1", "captured": 130, "failed": 3})
    assert s._integrated["a"] == 130 * 15


def test_the_library_is_asked_for_the_filter_the_target_shoots_with():
    """A duo-band panel over hours of astro nights still needs its own hours:
    the scheduler asks for time through its filter only."""
    up = _target("x")
    panel = Candidate("Heart panel 2 of 4", up.ra_deg, up.dec_deg, filter="duo", goal_hours=6)
    galaxy = Candidate("M 33", up.ra_deg, up.dec_deg, object_type="Galaxy", goal_hours=3)
    asked = {}

    def credit(c, filt, _since):
        asked[c.name] = filt
        return TargetTime(6.6 * 3600 if filt == "astro" else 0.0, 0.0, 0.0)

    s = Scheduler(lambda: FakeClient(), lambda: LOC, lambda: [panel, galaxy], FakeObserver(),
                  clock=lambda: NIGHT, library=credit)
    assert s._goal_reached() == {galaxy.name}
    assert asked == {panel.name: "duo", galaxy.name: "astro"}


def test_the_library_is_the_record_and_the_tally_only_bridges_tonight():
    """Frames shot tonight count at once; once the mirror has copied them the
    library's number takes over, and they don't count twice."""
    from datetime import timedelta

    now = [NIGHT]
    lib = {"usable": 4 * 3600.0, "since": 0.0, "rejected": 1800.0}
    asked_since = []

    def library(c, _f, since):
        asked_since.append(since)
        return TargetTime(lib["usable"], lib["since"], lib["rejected"])

    saved = {}
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [Candidate("a", 0, 0, exposure_s=30)],
        FakeObserver(), clock=lambda: now[0], library=library,
        load_progress=lambda: {"a": 99 * 3600.0},  # an old all-time tally: dropped
        save_progress=saved.update,
    )
    assert s._time_on([Candidate("a", 0, 0)]) == {"a": 4 * 3600.0}
    s._account("a", {"id": "j0", "captured": 0, "failed": 0})
    s._account("a", {"id": "j1", "captured": 100, "failed": 0})
    assert s._time_on([Candidate("a", 0, 0)]) == {"a": 4 * 3600.0 + 100 * 30}
    assert asked_since[-1] == NIGHT.timestamp()
    assert saved == {"night_start": NIGHT.timestamp(), "shot": {"a": 100 * 30.0}}
    # The mirror copies 60 of tonight's frames.
    lib.update(usable=4 * 3600.0 + 60 * 30, since=60 * 30.0)
    assert s._time_on([Candidate("a", 0, 0)]) == {"a": 4 * 3600.0 + 100 * 30}
    assert s.snapshot()["rejected_s"] == {"a": 1800.0}
    # Next day the tally is stale: the library alone counts.
    now[0] = NIGHT + timedelta(hours=15)
    lib.update(usable=4 * 3600.0 + 100 * 30, since=0.0)
    assert s._time_on([Candidate("a", 0, 0)]) == {"a": 4 * 3600.0 + 100 * 30}
    assert s._integrated == {}


def test_a_saved_tally_survives_a_restart_within_the_night():
    s = Scheduler(
        lambda: FakeClient(), lambda: LOC, lambda: [Candidate("a", 0, 0)], FakeObserver(),
        clock=lambda: NIGHT, library=lambda c, f, since: TargetTime(0.0, 0.0, 0.0),
        load_progress=lambda: {"night_start": NIGHT.timestamp() - 3600, "shot": {"a": 600.0}},
    )
    assert s._time_on([Candidate("a", 0, 0)]) == {"a": 600.0}


def test_the_skyline_and_learned_patches_both_block():
    from server.pano_sky import Skyline
    from server.scope_scheduler import Scheduler

    class Patches:
        def blocked(self, alt, az):
            return 60 <= alt < 65 and 200 <= az < 205

    wall = Skyline([40.0] * 180 + [None] * 180)
    s = Scheduler(lambda: None, lambda: None, lambda: [], None, skymap=Patches(), skyline=lambda: wall)
    blocked = s._blocked()
    assert blocked(30.0, 90.0)  # behind the wall
    assert not blocked(50.0, 90.0)
    assert blocked(62.0, 202.0)  # a learned blocked patch
    assert not blocked(30.0, 270.0)  # the scan never saw there
    assert Scheduler(lambda: None, lambda: None, lambda: [], None)._blocked() is None
