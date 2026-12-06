"""Mosaics end to end, and which filter's time counts where.

The case behind these: an IC 1805 mosaic planned on duo-band, with an older
astro-filter night of the Heart sitting under panel 2. The plan showed that
panel at 6.6 h although none of it could go in a duo-band stack.
"""

from __future__ import annotations

from pathlib import Path

from server import coverage
from server.api import _plan_rows_for, _plan_status
from server.catalog.db import open_db
from server.catalog.scanner import merge_duplicate_targets, resolve_target
from server.masters import will_join
from tests.test_sky_masters import shoot
from tests.test_target_masters import add_session

# Panel centres of a 2 x 2 IC 1805 grid, as plan_mosaic lays them out.
P1, P2, P3, P4 = (43.47, 61.75), (38.48, 61.75), (43.36, 60.42), (38.58, 60.42)


def test_filter_kind_names_one_filter_one_way() -> None:
    assert {coverage.filter_kind(f) for f in ("duo", "Duo", "HaOIII", "Duo-Band")} == {"duo"}
    assert {coverage.filter_kind(f) for f in ("astro", "Astro")} == {"astro"}
    assert coverage.filter_kind("VIS") == "vis"
    assert coverage.filter_kind(None) is None


def test_only_the_same_filter_counts_over_a_panel(tmp_path: Path) -> None:
    with open_db(tmp_path / "c.sqlite") as db:
        # Last year's Heart through the astro filter, right under panel 2.
        shoot(db, 1, "IC 1805", 38.19, 61.45, "2025-10-07T22:00:00", frames=793, filt="Astro")
        # This year's duo-band panel 4, a row below.
        shoot(db, 2, "IC 1805 panel 4 of 4", *P4, "2026-12-01T21:00:00", frames=252, exptime=15.0)
        sessions = coverage.shot_sessions(db)
    assert coverage.shot_at(sessions, *P2) == 793 * 30
    assert coverage.shot_at(sessions, *P2, skip_target="IC 1805 panel 2 of 4", filter_name="duo") == 0
    assert coverage.shot_at(sessions, *P2, filter_name="astro") == 793 * 30
    assert coverage.shot_at(sessions, *P4, filter_name="duo") == 252 * 15


def test_the_library_counts_good_and_rescued_frames_not_scrap(tmp_path: Path) -> None:
    """One rule for usable time, the curator's: good frames plus rescued ones.
    A session not judged yet counts; a scrapped one is gone."""
    with open_db(tmp_path / "c.sqlite") as db:
        shoot(db, 1, "IC 1805 panel 4 of 4", *P4, "2026-12-01T19:00:00", frames=60, exptime=15.0,
              end_mtime=1000.0)
        shoot(db, 2, "IC 1805 panel 4 of 4", *P4, "2026-12-02T19:00:00", frames=40, exptime=15.0,
              verdict=None, end_mtime=5000.0)
        shoot(db, 3, "IC 1805 panel 4 of 4", *P4, "2026-12-03T19:00:00", frames=40, exptime=15.0,
              verdict="scrap")
        with db:
            ids = [r[0] for r in db.execute(
                "SELECT frame_id FROM session_frames WHERE session_id = 1 ORDER BY frame_id")]
            # The scope failed 20 frames; triage rescued 5 of them.
            db.execute(f"UPDATE frames SET quality = 'failed' WHERE id IN ({','.join(map(str, ids[:20]))})")
            db.execute(f"UPDATE frames SET rescued = 1 WHERE id IN ({','.join(map(str, ids[:5]))})")
        sessions = coverage.shot_sessions(db, since=2000.0)
    t = coverage.target_time(sessions, "IC 1805 panel 4 of 4", *P4, "duo")
    assert t.usable_s == (45 + 40) * 15
    assert t.rejected_s == 15 * 15
    # Only session 2's frames reached disk after `since`.
    assert t.usable_since_s == 40 * 15
    # Through another filter, nothing.
    assert coverage.target_time(sessions, "IC 1805 panel 4 of 4", *P4, "astro").usable_s == 0


def test_a_panel_resolves_to_its_mosaic_and_never_merges(tmp_path: Path) -> None:
    """Panel 3 centres 17' from the Soul. By position it resolved to IC 1848 and
    would have been folded into a Soul target the day one was shot."""
    with open_db(tmp_path / "c.sqlite") as db:
        shoot(db, 1, "IC 1805 panel 3 of 4", 42.8, 60.4, "2026-11-25T21:00:00")
        shoot(db, 2, "IC 1848", 42.8, 60.4, "2026-11-26T21:00:00")
        shoot(db, 3, "IC 1805", 38.2, 61.45, "2026-11-27T21:00:00")
        with db:
            for tid, name in db.execute("SELECT id, name FROM targets").fetchall():
                resolve_target(db, tid, name)
        row = db.execute(
            "SELECT resolved_canonical, resolved_source FROM targets WHERE name = ?",
            ("IC 1805 panel 3 of 4",),
        ).fetchone()
        assert tuple(row) == ("IC 1805", "mosaic")
        with db:
            assert merge_duplicate_targets(db) == []
        names = {r[0] for r in db.execute("SELECT name FROM targets")}
    assert names == {"IC 1805 panel 3 of 4", "IC 1848", "IC 1805"}


def test_panels_never_merge_by_position_either(tmp_path: Path) -> None:
    """A mosaic named after nothing in the catalog falls back to position, and
    still keeps its panel targets."""
    with open_db(tmp_path / "c.sqlite") as db, db:
        db.execute(
            "INSERT INTO targets (id, name, resolved_canonical, resolved_source,"
            " resolved_separation_arcmin) VALUES (1, 'IC 1848', 'IC 1848', 'name', 0),"
            " (2, 'Cassiopeia wall panel 1 of 2', 'IC 1848', 'position', 12.0)"
        )
        db.execute("INSERT INTO sessions (id, target_id) VALUES (1, 1), (2, 2)")
        assert merge_duplicate_targets(db) == []


def test_will_join_names_what_the_keeper_takes_in(tmp_path: Path) -> None:
    with open_db(tmp_path / "c.sqlite") as db:
        add_session(db, 1, target="IC 1805 panel 3 of 4", start="2026-11-25T21:00:00")
        add_session(db, 2, target="IC 1805 panel 4 of 4", start="2026-12-01T19:00:00")
        add_session(db, 3, target="IC 1805 panel 1 of 4", start="2026-12-01T20:00:00",
                    verdict=None)  # the curator hasn't judged it yet
        add_session(db, 4, target="IC 1805 panel 1 of 4", start="2026-12-02T20:00:00",
                    verdict="scrap")
        add_session(db, 5, target="IC 1805 panel 4 of 4", start="2026-12-02T21:00:00",
                    frames=5)  # too short for a master
        add_session(db, 6, target="IC 1805 panel 4 of 4", start="2026-12-03T21:00:00")
        with db:
            db.execute(
                "INSERT INTO target_masters (key, target_id, project_id, seen, created_at)"
                " VALUES ('sky|k|1', 1, 'p', '[1, 6]', 0)"
            )
        # 6 was offered before and taken out by hand: it stays out.
        assert will_join(db, "sky|k|1", [2, 3, 4, 5, 6]) == [2, 3]
        assert will_join(db, "sky|other", [2, 3]) == []


PLAN = [
    {"name": "NGC 1499", "filter": "duo", "goal_hours": 8.0},
    *(
        {"name": f"IC 1805 panel {i} of 4", "filter": "duo", "goal_hours": 6.0,
         "mosaic": "IC 1805", "object_type": "Cluster with Nebula"}
        for i in range(1, 5)
    ),
    {"name": "M 33", "goal_hours": 3.0, "object_type": "Galaxy"},
]


def test_a_mosaic_master_answers_for_every_panel() -> None:
    rows = _plan_rows_for(PLAN, "IC 1805 panel 3 of 4", "IC 1805", "HaOIII")
    assert [r["name"] for r in rows] == [f"IC 1805 panel {i} of 4" for i in range(1, 5)]
    time_on = {"IC 1805 panel 1 of 4": 3825.0, "IC 1805 panel 3 of 4": 2745.0,
               "IC 1805 panel 4 of 4": 4665.0}
    status = _plan_status(rows, time_on, 11490.0 / 4)
    assert status["mosaic"] == "IC 1805"
    assert status["goal_hours"] == 6.0
    # Panel 2 has nothing through the duo-band filter yet: it sets the pace.
    assert status["shot_hours"] == 0
    assert status["remaining_hours"] == 6.0


def test_a_master_through_another_filter_is_not_the_plans() -> None:
    """An astro master of the Heart is not what the duo-band mosaic shoots."""
    assert _plan_rows_for(PLAN, "IC 1805 panel 3 of 4", "IC 1805", "Astro") == []
    # A plan row with no filter shoots by object type: a galaxy on astro.
    assert [r["name"] for r in _plan_rows_for(PLAN, "M 33", "NGC 598", "Astro")] == ["M 33"]
    assert _plan_rows_for(PLAN, "M 33", "NGC 598", "HaOIII") == []


def test_targets_carry_their_mosaic_and_panel() -> None:
    from fastapi.testclient import TestClient

    from server.api import app
    from server.catalog.db import default_db_path

    with open_db(default_db_path()) as db:
        shoot(db, 1, "IC 1805 panel 3 of 4", *P3, "2026-11-25T21:00:00")
        shoot(db, 2, "IC 1805 panel 1 of 4", *P1, "2026-12-01T19:00:00")
        shoot(db, 3, "M 33", 23.46, 30.66, "2026-12-01T23:00:00", filt="Astro")
    with TestClient(app) as client:
        body = {t["name"]: t for t in client.get("/api/targets").json()}
        assert (body["IC 1805 panel 3 of 4"]["mosaic"], body["IC 1805 panel 3 of 4"]["panel"]) == (
            "IC 1805", 3)
        # A panel goes by its mosaic's object.
        assert body["IC 1805 panel 1 of 4"]["common_name"] == "Heart Nebula"
        assert (body["M 33"]["mosaic"], body["M 33"]["panel"]) == (None, None)
        detail = client.get(f"/api/targets/{body['IC 1805 panel 1 of 4']['id']}").json()
        assert (detail["mosaic"], detail["panel"]) == ("IC 1805", 1)
