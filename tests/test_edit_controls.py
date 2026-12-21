"""The slider port: same list and scales as the web editor, and drafts it can round-trip."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import nodes.basic  # noqa: F401  registers nodes
from server import edit_controls as ec
from server.templates import load_template

CONTROLS_TS = Path(__file__).resolve().parent.parent / "ui/src/lib/editor/controls.ts"
DUO = load_template("stack_per_night_duo")
BROADBAND = load_template("stack_per_night")


def test_same_controls_as_the_web_editor() -> None:
    source = CONTROLS_TS.read_text().split("export const CONTROLS")[1]
    source = source.split("export function defaultOf")[0]
    ours = {c.id: c for c in ec.CONTROLS}
    seen = []
    for block in source.split("kind: '")[1:]:
        kind = block.split("'")[0]
        cid, label = (re.search(rf"\b{k}: '([^']*)'", block).group(1) for k in ("id", "label"))
        hint = re.search(r"hint:\s*'([^']*)'", block).group(1)
        live = "live: true" in block
        c = ours[cid]
        assert (c.label, c.hint, c.live) == (label, hint, live), cid
        assert c.is_switch == (kind == "toggle"), cid
        if kind == "slider":
            low, high = (float(re.search(rf"\b{k}: (-?\d+)", block).group(1))
                         for k in ("min", "max"))
            assert (c.min, c.max) == (low, high), cid
        seen.append(cid)
    assert seen == [c.id for c in ec.CONTROLS]


@pytest.mark.parametrize("template", [DUO, BROADBAND], ids=["duo", "broadband"])
def test_every_control_reads_back_what_was_written(template) -> None:
    ctx = ec.Ctx(template, {})
    for c in ec.shown(ctx):
        value = (not c.read(ctx)) if c.is_switch else (c.min + 3 * c.max) / 4
        moved = ec.apply(ctx, {c.id: value})
        assert moved.draft, c.id
        assert c.read(moved) == pytest.approx(value, abs=0.6), c.id
        back = ec.apply(moved, {c.id: None})
        assert c.read(back) == pytest.approx(c.read(ctx)), c.id
        if c.id != "denoise":  # keeps its strength while off, as in the editor
            assert back.draft == {}, c.id


def test_colors_show_only_with_narrowband_mapping() -> None:
    assert "ha_hue" in {c.id for c in ec.shown(ec.Ctx(DUO, {}))}
    ids = {c.id for c in ec.shown(ec.Ctx(BROADBAND, {}))}
    assert "ha_hue" not in ids and "green" in ids


def test_bad_settings_are_refused_with_what_is_allowed() -> None:
    ctx = ec.Ctx(BROADBAND, {})
    with pytest.raises(ValueError, match="no control ha_hue.*brightness"):
        ec.apply(ctx, {"ha_hue": 4})
    with pytest.raises(ValueError, match="-100 to 100"):
        ec.apply(ctx, {"contrast": 140})
    with pytest.raises(ValueError, match="true or false"):
        ec.apply(ctx, {"green": 3})


def test_patch_turns_one_draft_into_the_other() -> None:
    old = {"stretch": {"target_bg": 0.1, "saturation": 1.4}, "crop": {"x": 3}}
    new = {"stretch": {"target_bg": 0.2}, "crop": {"x": 3}, "channel_map": {"ha_hue": 4}}
    assert ec.patch_between(old, new) == {
        "stretch": {"target_bg": 0.2, "saturation": None},
        "channel_map": {"ha_hue": 4},
    }
    assert ec.patch_between(new, new) == {}
