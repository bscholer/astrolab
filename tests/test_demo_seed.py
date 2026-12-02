"""The demo's seed builder keeps only what it is told to and rebuilds settings from nothing.

This runs the builder on a freshly migrated database, so a schema change that breaks it fails
here, on the pull request that caused it, not months later when the demo is refreshed.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from scripts import build_demo_seed as seed
from server.catalog.db import open_db


def _real_db(tmp_path: Path) -> Path:
    path = tmp_path / "real.sqlite"
    with open_db(path) as conn:
        conn.execute("insert into targets(name) values ('C 20'), ('M 99')")
        for key, value in {
            "site_latitude": 44.0153,
            "site_longitude": -121.3462,
            "site_elevation_m": 1100.0,
            "scope_service_token": "secret-token-0123456789",
            "scope_horizon_points": [[0, 12.5], [90, 30.0]],
            "capture_root": "/captures",
        }.items():
            conn.execute(
                "insert into settings(key, value_json, updated_at) values (?, ?, 'x')",
                (key, json.dumps(value)),
            )
        conn.commit()
    return path


def test_settings_are_rebuilt_from_nothing(tmp_path):
    out, info = seed.build(str(_real_db(tmp_path)), ["C 20"], [])
    conn = sqlite3.connect(out)
    saved = {k: json.loads(v) for k, v in conn.execute("select key, value_json from settings")}
    assert set(saved) == {
        "site_latitude", "site_longitude", "site_elevation_m",
        "scope_service_url", "cache_root", "cache_max_bytes", "scope_skymap",
    }  # fmt: skip
    assert (saved["site_latitude"], saved["site_longitude"]) == seed.DEMO_SITE[:2]
    blob = Path(out).read_bytes()
    for secret in (b"secret-token-0123456789", b"44.0153", b"121.3462", b"horizon"):
        assert secret not in blob
    # The real values were noticed, so the leak scan has something to look for.
    assert any("secret-token" in n for n in seed.needles(info["real_site"]))


def test_only_the_asked_for_targets_are_kept(tmp_path):
    out, _ = seed.build(str(_real_db(tmp_path)), ["C 20"], [])
    names = [r[0] for r in sqlite3.connect(out).execute("select name from targets")]
    assert names == ["C 20"]


def test_the_app_starts_in_demo_mode_on_the_seed(tmp_path, monkeypatch):
    out, _ = seed.build(str(_real_db(tmp_path)), ["C 20"], [])
    home = tmp_path / "home"
    home.mkdir()
    (home / "astrolab.sqlite").write_bytes(Path(out).read_bytes())
    monkeypatch.setenv("ASTROLAB_HOME", str(home))
    monkeypatch.setenv("ASTROLAB_CACHE_ROOT_DEFAULT", str(tmp_path / "cache"))
    # Settings say /cache, which a test machine does not have; the setting is what the pod uses.
    conn = sqlite3.connect(home / "astrolab.sqlite")
    conn.execute("update settings set value_json=? where key='cache_root'",
                 (json.dumps(str(tmp_path / "cache")),))  # fmt: skip
    conn.commit()
    conn.close()
    for name, data in seed.pano_files():
        path = home / name.removeprefix("data/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    from server import api
    from server.api import app
    from server.demo import ReadOnlyDemoMiddleware
    from server.scope_pano import PanoScanner

    # Another test may have imported the app first, with a different home.
    monkeypatch.setattr(api, "scope_pano", PanoScanner(home / "pano"))

    with TestClient(ReadOnlyDemoMiddleware(app)) as client:
        assert client.get("/api/targets").status_code == 200
        assert client.post("/api/projects", json={}).status_code == 403
        horizon = client.get("/api/scope/horizon")
        assert horizon.status_code == 200
        assert len(horizon.json()["alt"]) == 360


def test_no_targets_keeps_the_whole_library(tmp_path):
    out, _ = seed.build(str(_real_db(tmp_path)), [], [])
    names = sorted(r[0] for r in sqlite3.connect(out).execute("select name from targets"))
    assert names == ["C 20", "M 99"]


def test_cache_markers_commit_the_entry(tmp_path):
    entry = tmp_path / "abc"
    entry.mkdir()
    (entry / "_outputs.json").write_text(
        '{"image": {"path": "image.png", "type": "image/png", "display_ready": true}}'
    )
    files = dict(seed.cache_markers(str(entry / "image.png")))
    root = str(entry).lstrip("/")
    assert files[f"{root}/_done"] == b""
    assert json.loads(files[f"{root}/_outputs.json"])["image"]["display_ready"] is True


def test_projects_without_a_finished_image_are_left_out(tmp_path, monkeypatch):
    real = _real_db(tmp_path)
    monkeypatch.setattr(seed.os.path, "isfile", lambda p: p == "/cache/shown.png")
    with open_db(real) as conn:
        for pid, name, out in (("p1", "C 20", "/cache/shown.png"), ("p2", "C 20 (2 sessions)", "")):
            outputs = json.dumps({"image": {"path": out}} if out else {})
            conn.execute(
                "insert into jobs(id,status,template_id,template_version,template_json,job_json,"
                "submitted_at,outputs_json) values (?,?,?,?,?,?,?,?)",
                (f"j-{pid}", "completed", "t", 1, "{}", "{}", "x", outputs),
            )
            conn.execute(
                "insert into projects(id,name,template_id,template_version,template_json,"
                "base_job_json,current_seq,source_session_ids,created_at,updated_at) "
                "values (?,?,?,?,?,?,?,?,?,?)",
                (pid, name, "t", 1, "{}", "{}", 0, "[]", "x", "x"),
            )
            conn.execute(
                "insert into project_history(project_id,seq,job_id,overrides_json,created_at) "
                "values (?,?,?,?,?)",
                (pid, 0, f"j-{pid}", "{}", "x"),
            )
        conn.commit()
    out, info = seed.build(str(real), ["C 20"], [])
    assert info["projects"] == 1
    assert [r[0] for r in sqlite3.connect(out).execute("select id from projects")] == ["p1"]


def test_the_small_base_keeps_no_site_and_fits_the_preview_size(tmp_path):
    import numpy as np
    from astropy.io import fits

    src = tmp_path / "base.fits"
    header = fits.Header({"EXPTIME": 30.0, "SITELAT": 44.0153, "OBSERVER": "someone"})
    fits.PrimaryHDU(np.random.rand(3, 2000, 3000).astype("float32"), header).writeto(src)
    out = tmp_path / "small.fits"
    out.write_bytes(seed.small_fits(str(src)))
    with fits.open(out) as hdul:
        assert max(hdul[0].data.shape[1:]) <= seed.PREVIEW_EDGE
        assert hdul[0].data.shape[0] == 3
        assert hdul[0].header["EXPTIME"] == 30.0
        assert "SITELAT" not in hdul[0].header and "OBSERVER" not in hdul[0].header


def test_the_seed_has_a_drawn_panorama(tmp_path):
    files = dict(seed.pano_files())
    jpeg = files[f"data/pano/{seed.DEMO_PANO_SCAN}/pano.jpg"]
    assert jpeg[:2] == b"\xff\xd8"


def test_the_drawn_yard_has_a_sky_mask_and_wide_view():
    files = dict(seed.pano_files())
    assert files[f"data/pano/{seed.DEMO_PANO_SCAN}/sky_auto.png"][:4] == b"\x89PNG"
    assert seed.fake_wide_jpeg(seed.fake_horizon())[:2] == b"\xff\xd8"


def test_the_made_up_sky_map_follows_the_horizon():
    from server.scope_skymap import verdict

    horizon = seed.fake_horizon()
    cells = seed.fake_skymap(horizon)
    kinds = {verdict(c) for c in cells.values()}
    assert kinds == {"clear", "blocked", "unknown"}
    assert verdict(cells["80/180"]) == "clear"


def test_a_black_step_preview_is_noticed():
    import io

    from PIL import Image

    def png(value):
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (value, value, value)).save(buf, "PNG")
        return buf.getvalue()

    assert seed.too_dark(png(0))
    assert not seed.too_dark(png(90))


def test_a_dropped_base_is_stood_in_by_the_final_picture_made_dark(tmp_path):
    import io

    from astropy.io import fits
    from PIL import Image

    png = tmp_path / "final.png"
    Image.new("RGB", (40, 30), (128, 128, 128)).save(png)
    with fits.open(io.BytesIO(seed.linearized_fits(str(png)))) as hdul:
        data = hdul[0].data
    assert data.shape == (3, 30, 40)
    assert 0.2 < float(data.mean()) < 0.3
