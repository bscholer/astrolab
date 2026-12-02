"""The public demo is read-only: every route that can change something is refused."""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from server.api import app
from server.demo import READ_ONLY_POSTS, ReadOnlyDemoMiddleware, is_demo


@pytest.fixture()
def guarded():
    return TestClient(ReadOnlyDemoMiddleware(app), raise_server_exceptions=False)


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def test_every_write_route_is_refused(guarded):
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods - {"GET", "HEAD", "OPTIONS"}:
            path = _fill(route.path)
            if method == "POST" and READ_ONLY_POSTS.match(path):
                continue
            resp = guarded.request(method, path, json={})
            assert resp.status_code == 403, f"{method} {route.path} got through"
            checked += 1
    assert checked > 20


def test_the_quick_preview_post_gets_through(guarded):
    resp = guarded.post("/api/projects/nope/quick-preview", json={})
    assert resp.status_code != 403
    assert guarded.put("/api/projects/nope/quick-preview", json={}).status_code == 403
    assert guarded.post("/api/projects/nope/quick-preview/extra", json={}).status_code == 403
    assert guarded.post("/api/framing/abc/image", json={"params": {}}).status_code != 403
    assert guarded.post("/api/framing/abc/image/box", json={}).status_code != 403
    assert guarded.post("/api/framing/abc", json={}).status_code == 403


def test_unknown_methods_and_paths_are_refused(guarded):
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert guarded.request(method, "/anything/at/all").status_code == 403


def test_reads_still_work(guarded):
    assert guarded.get("/openapi.json").status_code == 200
    assert guarded.get("/api/projects").status_code != 403


def test_is_demo_reads_the_environment(monkeypatch):
    monkeypatch.delenv("ASTROLAB_DEMO", raising=False)
    assert not is_demo()
    monkeypatch.setenv("ASTROLAB_DEMO", "1")
    assert is_demo()
    monkeypatch.setenv("ASTROLAB_DEMO", "0")
    assert not is_demo()


def test_the_scope_page_shows_the_seed_pictures_without_a_scope(guarded, tmp_path, monkeypatch):
    shots = tmp_path / "showcase"
    shots.mkdir()
    for name in ("stack", "wide", "tele"):
        (shots / f"{name}.jpg").write_bytes(b"\xff\xd8jpeg")
    monkeypatch.setenv("ASTROLAB_HOME", str(tmp_path))
    monkeypatch.setenv("ASTROLAB_DEMO", "1")
    assert guarded.get("/api/scope/preview").headers["content-type"] == "image/jpeg"
    for camera in ("wide", "tele"):
        assert guarded.get(f"/api/scope/frame?camera={camera}").status_code == 200
        assert guarded.get(f"/api/scope/live/{camera}.mjpg").status_code == 503
    assert guarded.get("/api/scope/weather").json()["warn"] is False
    (shots / "wide.jpg").unlink()
    assert guarded.get("/api/scope/frame?camera=wide").status_code == 404


def test_a_style_tile_for_an_unpreviewable_project_differs_by_overrides(tmp_path):
    import io

    from PIL import Image

    from server.demo import look

    png = tmp_path / "final.png"
    Image.new("RGB", (300, 200), (180, 90, 60)).save(png)
    a = look(png, {"channel_map": {"palette": "hoo"}}, 120)
    b = look(png, {"channel_map": {"palette": "sho"}}, 120)
    assert a != b
    assert max(Image.open(io.BytesIO(a)).size) == 120
