"""stack_mixed: broadband and duo-band nights through their own chains, then blended."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

import nodes.basic  # noqa: F401
from nodes.basic.broadband_blend import BroadbandBlendParams, blend, blend_ha_rgb, blend_hoo_rgb
from server.models import Job, Ref
from server.ports import PortType
from server.runtime import RunError, expand_per_session, node_copies
from server.templates import load_template

MIXED = load_template("stack_mixed")


def _job(tmp_path: Path, bb: list[str], nb: list[str]) -> Job:
    inputs = {}
    for node, keys in (("convert_bb", bb), ("convert_nb", nb)):
        for k in keys:
            d = tmp_path / f"{node}_{k}"
            d.mkdir(exist_ok=True)
            inputs[f"{node}@{k}.lights"] = Ref(
                node_hash="ext", port="lights", path=d, type=PortType.SEQUENCE_FITS
            )
    return Job(template_id="stack_mixed", template_version=1, inputs=inputs)


def test_each_kind_goes_through_its_own_chain_and_its_own_join(tmp_path: Path) -> None:
    out = expand_per_session(MIXED, _job(tmp_path, ["1", "2"], ["3"]))
    ids = {n.id: n for n in out.nodes}
    assert {i for i in ids if i.endswith("@1") or i.endswith("@2")} == {
        f"{n}@{k}" for k in ("1", "2")
        for n in ("convert_bb", "calibrate_bb", "resample_bb", "offset_bb", "bg_extract_bb",
                  "register_bb", "stack_bb")
    }
    assert {i for i in ids if i.endswith("@3")} == {
        f"{n}@3" for n in ("convert_nb", "calibrate_nb", "offset_nb", "extract_nb", "pack_nb")
    }
    assert ids["combine_bb"].inputs == {"images": ["stack_bb@1.image", "stack_bb@2.image"]}
    assert ids["combine_nb"].inputs == {"images": ["pack_nb@3.image"]}
    assert ids["stack_bb@2"].inputs == {"sequence": "register_bb@2.sequence"}


def test_each_step_reports_how_many_nights_it_runs(tmp_path: Path) -> None:
    """The page shows one row per step and calls it done at this many copies: a broadband
    step has copies for the broadband nights only, not for every night in the job."""
    counts = node_copies(MIXED, _job(tmp_path, ["1", "2", "4"], ["3", "5"]))
    assert counts["convert_bb"] == counts["stack_bb"] == 3
    assert counts["convert_nb"] == counts["pack_nb"] == 2
    assert "combine_bb" not in counts and "blend" not in counts


def test_a_job_without_one_of_the_kinds_cannot_run(tmp_path: Path) -> None:
    with pytest.raises(RunError, match="duo"):
        expand_per_session(MIXED, _job(tmp_path, ["1", "2"], []))


def test_per_night_steps_match_the_single_kind_templates() -> None:
    """Same settings means the same cache keys, so a night stacked by either is a cache hit."""

    def chain(template: str, suffix: str):
        return {
            n.id.removesuffix(suffix): (n.kind, n.variant, n.params)
            for n in load_template(template).nodes
            if n.per_session
        }

    mixed_bb = {
        n.id.removesuffix("_bb"): (n.kind, n.variant, n.params)
        for n in MIXED.nodes if n.session_kind == "broadband"
    }
    mixed_nb = {
        n.id.removesuffix("_nb"): (n.kind, n.variant, n.params)
        for n in MIXED.nodes if n.session_kind == "duo"
    }
    assert mixed_bb == chain("stack_per_night", "")
    assert mixed_nb == chain("stack_per_night_duo", "")


def test_finishing_steps_are_the_other_templates_with_no_hoo_color_step() -> None:
    duo = {n.id for n in load_template("stack_per_night_duo").nodes if not n.per_session}
    mixed = {n.id for n in MIXED.nodes if not n.per_session}
    assert "channel_map" not in mixed  # the blend does the coloring
    assert {"crop", "graxpert_bg", "graxpert_denoise", "color_balance", "auto_bp_shift",
            "stretch", "starnet_extract", "starnet_replace", "starnet_recombine",
            "save"} <= mixed
    assert mixed - duo == {"combine_bb", "combine_nb", "blend"}


# ---- the blends ---------------------------------------------------------------------------

H, W = 160, 160


def _stars(rng, n=14, amp=(0.2, 0.7), sigma=1.6):
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    img = np.zeros((H, W), np.float32)
    for y, x in rng.uniform(15, H - 15, (n, 2)):
        img += (rng.uniform(*amp) * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * sigma**2))
                ).astype(np.float32)
    return img


def _nebula(cx=80, cy=80, sigma=28):
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    return np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * sigma**2)).astype(np.float32)


def _pair(seed=3):
    """Broadband (3, H, W): red-ish stars, a faint nebula; narrowband: a strong H-alpha nebula
    and white-ish stars. Both noisy."""
    rng = np.random.default_rng(seed)
    st = _stars(rng)
    neb = _nebula()
    bb = np.stack([
        0.02 + 0.30 * st + 0.015 * neb, 0.02 + 0.22 * st + 0.005 * neb, 0.02 + 0.12 * st + 0.004 * neb
    ]) + rng.normal(0, 2e-4, (3, H, W)).astype(np.float32)
    nb = np.stack([
        0.02 + 0.40 * neb + 0.4 * st, 0.02 + 0.08 * neb + 0.4 * st, 0.02 + 0.08 * neb + 0.4 * st
    ]) + rng.normal(0, 2e-4, (3, H, W)).astype(np.float32)
    return bb.astype(np.float32), nb.astype(np.float32), st, neb


def test_ha_rgb_adds_the_nebula_to_red_and_leaves_the_stars_alone() -> None:
    bb, nb, st, neb = _pair()
    out = blend_ha_rgb(bb, nb, ha_strength=1.0, oiii_strength=0.0)
    core, sky = neb > 0.8, neb < 0.02
    star = st > 0.15
    sky_level = bb[0][sky].mean()

    def excess(img):  # the nebula's red above the sky
        return img[0][core].mean() - sky_level

    assert excess(out) > 1.8 * excess(bb)  # H-alpha doubles the nebula's red at strength 1
    assert abs(out[0][sky].mean() - bb[0][sky].mean()) < 0.01  # the sky stays the sky
    assert np.allclose(out[1:], bb[1:])                      # no OIII asked for
    # The narrowband's own (white-ish) stars are not added: a star pixel moves by far less than
    # the narrowband star was bright.
    assert np.abs(out[0][star] - bb[0][star]).mean() < 0.1 * nb[0][star].mean()


def test_ha_rgb_never_goes_past_one() -> None:
    bb, nb, _, _ = _pair()
    bb = np.clip(bb * 3, 0, 1)
    assert blend_ha_rgb(bb, nb, 3.0, 3.0).max() <= 1.0


def test_ha_rgb_strength_scales_what_is_added() -> None:
    bb, nb, _, neb = _pair()
    core = neb > 0.8
    lift = [blend_ha_rgb(bb, nb, s, 0.0)[0][core].mean() - bb[0][core].mean() for s in (0.5, 1.0)]
    assert lift[1] == pytest.approx(2 * lift[0], rel=0.05)


def test_ha_rgb_oiii_goes_to_green_and_blue() -> None:
    bb, nb, _, neb = _pair()
    out = blend_ha_rgb(bb, nb, 0.0, 1.0)
    core = neb > 0.8
    assert np.allclose(out[0], bb[0])
    assert out[1][core].mean() > bb[1][core].mean() and out[2][core].mean() > bb[2][core].mean()


def test_blank_borders_stay_blank() -> None:
    bb, nb, _, _ = _pair()
    bb[:, :, :30] = 0
    for mode in ("ha_rgb", "hoo_rgb"):
        out = blend(bb, nb, BroadbandBlendParams(mode=mode))
        assert not out[:, :, :30].any(), mode


def test_hoo_rgb_takes_the_nebula_color_from_the_narrowband_and_the_stars_from_the_broadband() -> None:
    bb, nb, st, neb = _pair()
    out = blend_hoo_rgb(bb, nb, oiii_strength=1.0)
    core = neb > 0.8
    # The nebula is HOO: red-dominant where it is H-alpha-rich, as the narrowband says.
    assert out[0][core].mean() > out[2][core].mean()
    # A star keeps the broadband's color (red over blue 2.5x), not the narrowband's neutral one.
    peak = np.unravel_index(int((st * (neb < 0.05)).argmax()), st.shape)
    red_over_blue = out[0][peak] / max(out[2][peak], 1e-6)
    assert red_over_blue > 1.4
    assert nb[0][peak] / nb[2][peak] < 1.1  # while the narrowband star was neutral


def test_hoo_rgb_does_not_carry_the_broadband_noise_into_the_sky() -> None:
    bb, nb, _, neb = _pair()
    sky = (neb < 0.01) & (_pair()[2] < 1e-3)  # sky with no star in it
    noisy_bb = bb + np.random.default_rng(9).normal(0, 3e-3, bb.shape).astype(np.float32)
    a = blend_hoo_rgb(bb, nb, 1.0)[:, sky]
    b = blend_hoo_rgb(noisy_bb, nb, 1.0)[:, sky]
    assert float(np.abs(b - a).mean()) < 1e-4  # 15x the noise in, the sky is the same out


def test_the_schema_tells_the_page_which_kind_each_step_is_for() -> None:
    from server.api import get_template_schema

    kinds = {n["node_id"]: n["session_kind"] for n in get_template_schema("stack_mixed")["nodes"]}
    assert kinds["convert_bb"] == kinds["stack_bb"] == "broadband"
    assert kinds["extract_nb"] == kinds["pack_nb"] == "duo"
    assert kinds["combine_bb"] is None and kinds["blend"] is None


def test_ha_rgb_adds_no_pedestal_or_tint_where_the_narrowband_has_no_nebula() -> None:
    from nodes.basic import broadband_blend as bbl

    rng = np.random.default_rng(5)
    h, w = 320, 480
    yy, xx = np.mgrid[0:h, 0:w]
    bb = (0.02 + 0.002 * rng.standard_normal((3, h, w))).astype(np.float32)
    nb = (0.02 + 0.0015 * rng.standard_normal((3, h, w))).astype(np.float32)
    # A gradient across the narrowband frame, a nebula in H-alpha only, and a star in both.
    nb += (0.01 * xx / w).astype(np.float32)
    blob = 0.03 * np.exp(-(((yy - 150) ** 2 + (xx - 240) ** 2) / (2 * 25.0**2)))
    nb[0] += blob.astype(np.float32)
    bb[0] += (0.5 * blob).astype(np.float32)
    nb[:, 60, 60] += 0.5
    out = bbl.blend_ha_rgb(bb, nb, 1.0, 1.0)
    added = out - bb
    far = (np.abs(yy - 150) > 80) | (np.abs(xx - 240) > 100)
    assert abs(float(added[0][far].mean())) < 0.0005
    assert abs(float(added[1][far].mean())) < 0.0005 and abs(float(added[2][far].mean())) < 0.0005
    assert float(added[0][145:155, 235:245].mean()) > 0.005  # the nebula comes through
    assert abs(float(added[1][145:155, 235:245].mean())) < 0.002  # and brings no OIII with it
