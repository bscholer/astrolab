"""The MCP tools end to end over /mcp: what they return, what they refuse, what they change."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import server.api as api
from server import endpoints, mcp_tools
from server.catalog.db import default_db_path, open_db
from tests.test_projects_api import _make_png, _payload, _wait_for_job
from tests.test_projects_api import client as project_client  # noqa: F401  fixture
from tests.test_quick_preview import _base
from tests.test_target_masters import add_session
from tests.test_tonight_api import _set_site, client  # noqa: F401  fixture

TOKEN = "s3cret"
CHANGES = {
    "queue_more_time", "add_plan_target", "remove_plan_target", "trigger_scan", "save_edit",
    "restore_version",
}


@pytest.fixture(autouse=True)
def token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(endpoints.TOKEN_ENV, TOKEN)


def _raw(c: TestClient, tool: str, auth: bool = True, **arguments) -> dict:
    r = c.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": arguments}},
        headers={"Authorization": f"Bearer {TOKEN}"} if auth else {},
    )
    return r.json()["result"]


def call(c: TestClient, tool: str, **arguments) -> dict:
    result = _raw(c, tool, **arguments)
    assert not result["isError"], result["content"][0]["text"]
    return json.loads(result["content"][0]["text"])


def error(c: TestClient, tool: str, **arguments) -> str:
    result = _raw(c, tool, **arguments)
    assert result["isError"]
    return result["content"][0]["text"]


def picture(result: dict) -> Image.Image:
    assert not result["isError"], result["content"][0]["text"]
    return Image.open(io.BytesIO(base64.b64decode(result["content"][1]["data"])))


def test_every_change_needs_the_token_and_says_it_is_one(client: TestClient) -> None:  # noqa: F811
    for tool in endpoints.tool_manifest():
        spec = endpoints._TOOLS[tool["name"]]
        changes = tool["name"] in CHANGES
        assert (spec.authentication is endpoints.AuthMode.TOKEN) == changes, tool["name"]
        assert tool["annotations"]["readOnlyHint"] is not changes, tool["name"]
        if changes:
            refused = _raw(client, tool["name"], auth=False)
            assert refused["isError"] and "bearer token" in refused["content"][0]["text"]


def test_tonight_is_short_and_filtered(client: TestClient) -> None:  # noqa: F811
    _set_site(client)
    text = _raw(client, "tonight", object_type="nebula")["content"][0]["text"]
    assert len(text) < 10_000
    out = json.loads(text)
    assert len(out["targets"]) == 15 < out["matching"]
    assert all("nebula" in t["object_type"].lower() for t in out["targets"])
    assert "latitude" not in text


def test_tonight_without_a_site_says_so(client: TestClient) -> None:  # noqa: F811
    assert "site location is not configured" in error(client, "tonight")


def test_status_without_a_scope(client: TestClient) -> None:  # noqa: F811
    out = call(client, "scope_status")
    assert out["configured"] is False and out["plan"] == []
    assert "no scope service" in error(client, "scope_image")


def test_plan_targets_come_and_go(client: TestClient) -> None:  # noqa: F811
    added = call(client, "add_plan_target", name="Andromeda Galaxy", goal_hours=6)
    assert added["added"] == "NGC 224"
    (row,) = added["plan"]
    assert row["goal_hours"] == 6
    assert "already in the plan" in error(client, "add_plan_target", name="M 31")
    assert "not in the catalog" in error(client, "add_plan_target", name="Nowhere Nebula")
    assert call(client, "remove_plan_target", name="M31")["plan"] == []
    assert "not in the plan" in error(client, "remove_plan_target", name="M 31")


def test_removing_a_mosaic_takes_every_panel(client: TestClient) -> None:  # noqa: F811
    client.put("/api/scope/mosaic", json={"name": "Heart", "ra_deg": 38.2, "dec_deg": 61.45,
                                          "cols": 2, "rows": 1})
    assert len(call(client, "remove_plan_target", name="Heart")["removed"]) == 2


def test_plan_routes_touch_only_the_named_targets(client: TestClient) -> None:  # noqa: F811
    for name in ("M 31", "M 33"):
        r = client.post("/api/scope/plan", json={"name": name, "ra_deg": 10, "dec_deg": 41,
                                                 "gain": 60})
    assert [t["name"] for t in r.json()["targets"]] == ["M 31", "M 33"]
    r = client.patch("/api/scope/plan",
                     json={"names": ["M 33"], "changes": {"goal_hours": 3, "gain": None}})
    first, second = r.json()["targets"]
    assert first["gain"] == 60 and first["goal_hours"] is None
    assert second["gain"] is None and second["goal_hours"] == 3
    gone = {"names": ["M 1"], "changes": {}}
    assert client.patch("/api/scope/plan", json=gone).status_code == 404
    r = client.delete("/api/scope/plan", params={"name": ["M 31", "M 33"]})
    assert r.json()["targets"] == []


def test_library_tools(client: TestClient) -> None:  # noqa: F811
    with open_db(default_db_path()) as conn:
        add_session(conn, 1, target="M 31", start="2026-10-01T04:00:00+00:00", frames=120)
    (t,) = call(client, "list_targets", search="andromeda")["targets"]
    assert t["name"] == "M 31" and t["hours"] > 0
    detail = call(client, "get_target", target_id=t["id"])
    assert detail["session_count"] == len(detail["sessions"]) == 1
    assert "not found" in error(client, "get_target", target_id=999)
    night = call(client, "last_night")
    assert [x["name"] for x in night["targets"]] == ["M 31"]
    assert "nothing was shot" in error(client, "last_night", night="2020-01-01")


def test_scan_without_a_capture_folder(client: TestClient) -> None:  # noqa: F811
    assert "no capture folder" in error(client, "trigger_scan")


def test_projects_pictures_and_jobs(project_client, tmp_path: Path) -> None:  # noqa: F811
    c = project_client
    src = _make_png(tmp_path / "in.png", (400, 200))
    p = c.post("/api/projects", json=_payload(src, target_size=300, name="veil")).json()
    _wait_for_job(c, p["current_job_id"])
    (row,) = call(c, "list_projects", search="VEIL")["projects"]
    assert row["id"] == p["id"] and row["is_master"] is False

    result = _raw(c, "project_image", project_id=p["id"])
    assert picture(result).size == (300, 150)
    zoomed = _raw(c, "project_image", project_id=p["id"], region=[0, 0, 0.5, 1])
    assert picture(zoomed).size == (150, 150)
    assert "region is" in error(c, "project_image", project_id=p["id"], region=[1, 0, 0, 1])
    assert "no version 9" in error(c, "project_image", project_id=p["id"], version=9)

    jobs = call(c, "list_jobs", status="completed")
    assert jobs["jobs"][0]["project"] == "veil"
    detail = call(c, "list_jobs", job_id=p["current_job_id"])
    assert detail["last_events"][-1]["type"] == "job_completed"
    assert "no job" in error(c, "list_jobs", job_id="nope")


def _editable(c: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A project on a real template whose starting image for the sliders is on disk."""
    template = c.get("/api/templates").json()
    template = next(t for t in template if t["id"] == "stack_per_night_duo")
    src = _make_png(tmp_path / "in.png")
    payload = _payload(src, name="heart")
    p = c.post("/api/projects", json=payload).json()
    _wait_for_job(c, p["current_job_id"])
    project = api.project_manager.get(p["id"])
    project.template = api.Template.model_validate(template)
    base = _base(tmp_path / "base.fit")
    monkeypatch.setattr(api, "_preview_base", lambda _project: (base, "h-mcp"))
    return p["id"]


def test_sliders_preview_save_and_restore(
    project_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    c = project_client
    pid = _editable(c, tmp_path, monkeypatch)
    before = {x["id"]: x for x in call(c, "edit_controls", project_id=pid)["controls"]}
    assert before["contrast"]["value"] == 0 and before["contrast"]["min"] == -100
    assert before["denoise"]["needs_full_render"] is True

    plain = picture(_raw(c, "preview_edit", project_id=pid))
    bright = _raw(c, "preview_edit", project_id=pid, settings={"brightness": 90, "denoise": 50})
    assert np.asarray(picture(bright)).mean() > np.asarray(plain).mean() + 5
    assert json.loads(bright["content"][0]["text"])["not_shown_until_saved"] == ["denoise"]
    assert "-100 to 100" in error(c, "preview_edit", project_id=pid, settings={"contrast": 500})
    # Trying things out saved nothing.
    assert len(call(c, "edit_controls", project_id=pid)["versions"]) == 1

    saved = call(c, "save_edit", project_id=pid, settings={"contrast": 25}, label="punchier")
    assert (saved["previous_version"], saved["version"]) == (0, 1)
    after = {x["id"]: x["value"] for x in call(c, "edit_controls", project_id=pid)["controls"]}
    assert after["contrast"] == 25
    back = call(c, "restore_version", project_id=pid, version=0)
    assert back["current_version"] == 0
    assert "no history seq" in error(c, "restore_version", project_id=pid, version=7)


def test_save_edit_leaves_a_running_render_alone(
    project_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    c = project_client
    pid = _editable(c, tmp_path, monkeypatch)
    job = api.project_manager.get(pid).current_entry().job_id
    real = api.job_manager.get

    def running(job_id: str):
        record = real(job_id)
        if job_id == job:
            record.status = "running"
        return record

    monkeypatch.setattr(api.job_manager, "get", running)
    assert "still running" in error(c, "save_edit", project_id=pid, settings={"contrast": 25})


def test_pictures_fit_in_a_tool_result() -> None:
    rng = np.random.default_rng(1)
    noise = Image.fromarray(rng.integers(0, 255, (1500, 2000, 3), dtype=np.uint8))
    data = mcp_tools._jpeg(noise, 2048)
    assert len(data) <= mcp_tools.MAX_IMAGE_BYTES
    grey = Image.fromarray(np.full((50, 50), 32768, dtype=np.uint16))
    level = np.asarray(Image.open(io.BytesIO(mcp_tools._jpeg(grey, 100)))).mean()
    assert 120 < level < 136
