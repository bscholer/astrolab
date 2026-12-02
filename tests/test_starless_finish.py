"""The starless finishing chain (stack_per_night_duo_starless): GHS, curves,
selective color, star stretch, linear StarNet and deconvolution."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import tifffile
from astropy.io import fits

import nodes.basic  # noqa: F401  registers
from nodes.basic.curves import CurvesNode, CurvesParams
from nodes.basic.deconvolve import DeconvolveNode, DeconvolveParams
from nodes.basic.selective_color import SelectiveColorNode, SelectiveColorParams
from nodes.basic.star_stretch import StarStretchNode, StarStretchParams
from nodes.basic.starnet_extract import StarnetExtractNode, StarnetExtractParams
from nodes.basic.stretch import StretchNode, StretchParams
from server import finish_math as fm
from server.canonical import canonical_json
from server.models import Ref, RunContext
from server.ports import PortType
from server.siril import SirilBinary, SirilResult
from server.subproc import StreamedResult
from server.templates import load_template

# ---- helpers -----------------------------------------------------------------


def _ctx(tmp_path: Path, warnings: list | None = None) -> RunContext:
    return RunContext(
        tmpdir=tmp_path / "tmp",
        progress=lambda f, m: None,
        log=logging.getLogger("test"),
        warn=(lambda *a, **k: warnings.append(a)) if warnings is not None else (lambda *a, **k: None),
    )


def _ref(path: Path, port: str = "image") -> Ref:
    return Ref(node_hash="ext", port=port, path=path, type=PortType.IMAGE_FITS)


def _write(path: Path, data: np.ndarray) -> Path:
    fits.PrimaryHDU(data.astype(np.float32)).writeto(path, overwrite=True)
    return path


def _sky_with_nebula(seed: int = 1) -> np.ndarray:
    """(3, 200, 200) linear: pedestal sky, noise, and a faint round nebula."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:200, 0:200]
    neb = 0.002 * np.exp(-((x - 100) ** 2 + (y - 100) ** 2) / (2 * 30.0**2))
    base = 0.017 + neb + rng.normal(0, 0.0003, (200, 200))
    return np.stack([base, base * 0.98, base * 0.97]).astype(np.float32)


# ---- GHS ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "xs", "siril"),
    [
        # Siril 1.4.5 `ght -independent` on a 1001-step ramp.
        ((3, 2, 0.1, 0.02, 0.9), [0.01, 0.05, 0.1, 0.5], [0.01691105, 0.09867474, 0.39781022, 0.94168675]),
        ((2, 0, 0.05, 0, 1), [0.01, 0.05, 0.1, 0.5], [0.03770977, 0.21512431, 0.43024868, 0.95743984]),
        ((5, 6, 0.02, 0, 1), [0.01, 0.05, 0.1, 0.5], [0.06515187, 0.7630949, 0.8430233, 0.9615662]),
    ],
)
def test_ghs_matches_siril(args, xs, siril) -> None:
    np.testing.assert_allclose(fm.ghs_curve(np.array(xs), *args), siril, atol=1e-6)


def test_ghs_keeps_the_ends_and_rises() -> None:
    x = np.linspace(0, 1, 501)
    y = fm.ghs_curve(x, 4.0, 6.0, 0.05, 0.01, 0.8)
    assert y[0] == 0.0 and y[-1] == pytest.approx(1.0)
    assert np.all(np.diff(y) >= -1e-7)


def test_ghs_zero_strength_is_identity() -> None:
    x = np.linspace(0, 1, 11)
    np.testing.assert_allclose(fm.ghs_curve(x, 0.0, 6.0, 0.1), x, atol=1e-6)


def test_ghs_auto_lands_sky_and_nebula_on_their_targets() -> None:
    data = _sky_with_nebula()
    bp, sp, d = fm.ghs_auto(data, target_bg=0.1, target_object=0.4, b=6.0)
    out = fm.ghs(fm.black_point(data, bp), d, 6.0, sp)
    sky, _ = fm.sky_level(out)
    assert sky == pytest.approx(0.1, abs=0.02)
    assert fm.extended_signal(out) == pytest.approx(0.4, abs=0.03)
    assert 0 < bp < 0.017


def test_ghs_auto_on_empty_canvas_does_nothing() -> None:
    assert fm.ghs_auto(np.zeros((3, 32, 32), np.float32), 0.1, 0.4, 6.0) == (0.0, 0.0, 0.0)


def test_stretch_node_ghs_runs_without_siril(tmp_path: Path) -> None:
    src = _write(tmp_path / "in.fit", _sky_with_nebula())
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    refs = StretchNode().run(
        {"image": _ref(src)}, StretchParams(method="ghs", target_bg=0.1), _ctx(tmp_path), out_dir,
    )
    out = fits.getdata(refs["image"].path)
    assert fm.sky_level(out)[0] == pytest.approx(0.1, abs=0.02)
    assert refs["image"].display_ready


def test_new_params_leave_existing_cache_keys_alone() -> None:
    """ghs_* on stretch and linear on starnet_extract are hash_omit_default:
    every project rendered before them keeps its stretch and StarNet entries."""
    assert b"ghs" not in canonical_json(StretchParams())
    assert b"linear" not in canonical_json(StarnetExtractParams())
    assert b"ghs_b" in canonical_json(StretchParams(method="ghs", ghs_b=2.0))
    assert b"linear" in canonical_json(StarnetExtractParams(linear=True))


# ---- curves, selective color, star stretch -----------------------------------


def test_curves_black_point_darkens_and_keeps_white() -> None:
    img = np.stack([np.linspace(0, 1, 11)] * 3).astype(np.float32)
    out = fm.curves(img, black=0.1)
    assert out[0, 1] == 0.0
    assert out[0, -1] == pytest.approx(1.0)


def test_selective_color_at_ones_is_identity_and_greys_stay_grey() -> None:
    rng = np.random.default_rng(0)
    img = rng.uniform(0, 1, (3, 8, 8)).astype(np.float32)
    np.testing.assert_allclose(fm.selective_color(img, {}), img, atol=1e-6)
    grey = np.full((3, 4, 4), 0.4, np.float32)
    np.testing.assert_allclose(fm.selective_color(grey, {"reds": 3.0, "blues": 0.0}), grey)


def test_selective_color_moves_only_its_band() -> None:
    img = np.zeros((3, 1, 2), np.float32)
    img[:, 0, 0] = (0.2, 0.3, 0.6)  # azure (OIII)
    img[:, 0, 1] = (0.6, 0.35, 0.2)  # gold (H-alpha)
    out = fm.selective_color(img, {"blues": 1.5})
    chroma = lambda a: a.max(axis=0) - a.min(axis=0)  # noqa: E731
    assert chroma(out)[0, 0] > chroma(img)[0, 0] * 1.3
    assert chroma(out)[0, 1] == pytest.approx(chroma(img)[0, 1], rel=1e-5)


def test_star_stretch_gain_and_range() -> None:
    x = np.array([[[1e-5, 0.01, 0.5, 1.0]]] * 3, np.float32).reshape(3, 1, 4)
    out = fm.star_stretch(x, 5.0)
    assert out[0, 0, 0] / 1e-5 == pytest.approx(243, rel=0.01)
    assert out.max() <= 1.0
    assert out[0, 0, -1] == pytest.approx(1.0)
    colorful = np.stack([np.full((1, 2), 0.01), np.full((1, 2), 0.02), np.full((1, 2), 0.03)])
    white = fm.star_stretch(colorful.astype(np.float32), 5.0, saturation=0.0)
    np.testing.assert_allclose(white[0], white[2])


@pytest.mark.parametrize(
    ("node", "params"),
    [
        (CurvesNode(), CurvesParams(contrast=0.2)),
        (SelectiveColorNode(), SelectiveColorParams(blues=1.3)),
        (StarStretchNode(), StarStretchParams(remove_green=True)),
    ],
)
def test_numpy_nodes_write_display_ready_fits(tmp_path: Path, node, params) -> None:
    rng = np.random.default_rng(3)
    src = _write(tmp_path / "in.fit", rng.uniform(0, 0.8, (3, 16, 16)))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    refs = node.run({"image": _ref(src)}, params, _ctx(tmp_path), out_dir)
    out = fits.getdata(refs["image"].path)
    assert out.shape == (3, 16, 16)
    assert out.min() >= 0.0 and out.max() <= 1.0
    assert refs["image"].display_ready


# ---- linear StarNet ----------------------------------------------------------


def test_invertible_prestretch_round_trips() -> None:
    data = _sky_with_nebula()
    m = fm.invertible_prestretch(data, 0.2)
    assert float(fm.mtf(fm.sky_level(data)[0], m)) == pytest.approx(0.2, abs=1e-3)
    x = np.linspace(0, 1, 101)
    np.testing.assert_allclose(fm.mtf(fm.mtf(x, m), 1 - m), x, atol=1e-9)


def test_linear_starnet_returns_linear_layers(tmp_path: Path, monkeypatch) -> None:
    """A stand-in StarNet that removes one star: the starless layer comes back
    in the input's linear units and the star is in the stars layer."""
    data = _sky_with_nebula()
    data[:, 50, 50] += 0.3  # the star
    src = _write(tmp_path / "in.fit", data)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    seen: dict[str, Any] = {}

    def fake_starnet(cmd, **kwargs) -> StreamedResult:
        img = tifffile.imread(cmd[1])
        seen["sky"] = float(np.median(img)) / 65535
        img[50, 50] = img[49, 50]
        tifffile.imwrite(cmd[2], img)
        return StreamedResult(returncode=0, stdout="")

    monkeypatch.setattr("nodes.basic.starnet_extract._locate_binary", lambda: Path("/x/starnet++"))
    monkeypatch.setattr("nodes.basic.starnet_extract.run_streamed", fake_starnet)
    refs = StarnetExtractNode().run(
        {"image": _ref(src)}, StarnetExtractParams(enabled=True, linear=True),
        _ctx(tmp_path), out_dir,
    )
    starless = fits.getdata(refs["starless"].path)
    stars = fits.getdata(refs["stars"].path)
    assert seen["sky"] == pytest.approx(0.2, abs=0.01)  # StarNet saw a stretched image
    keep = np.ones(data.shape[1:], bool)
    keep[50, 50] = False
    assert np.abs(starless[:, keep] - data[:, keep]).max() < 2e-5
    assert stars[0, 50, 50] == pytest.approx(0.3, abs=0.002)


# ---- deconvolve --------------------------------------------------------------


class FakeSiril:
    def __init__(self, returncode: int = 0, write: Path | None = None) -> None:
        self.binary = SirilBinary(path=Path("/fake/siril"), source="env")
        self.returncode = returncode
        self.write = write
        self.commands: list[str] = []

    def run(self, commands, **kwargs) -> SirilResult:
        self.commands = list(commands)
        if self.write is not None:
            self.write.write_bytes(b"FAKE")
        return SirilResult(returncode=self.returncode, stdout="no stars", stderr="", ssf="")


def test_deconvolve_measures_psf_on_psf_source(tmp_path: Path, monkeypatch) -> None:
    starless = _write(tmp_path / "starless.fit", np.zeros((3, 8, 8)))
    with_stars = _write(tmp_path / "crop.fit", np.zeros((3, 8, 8)))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = FakeSiril(write=out_dir / "image.fit")
    monkeypatch.setattr("nodes.basic.deconvolve.SirilRuntime", lambda *a, **k: fake)
    DeconvolveNode().run(
        {"image": _ref(starless), "psf_source": _ref(with_stars)},
        DeconvolveParams(enabled=True, iterations=12), _ctx(tmp_path), out_dir,
    )
    loads = [c for c in fake.commands if c.startswith("load")]
    assert "crop.fit" in loads[0] and "starless.fit" in loads[1]
    assert "makepsf stars -savepsf=psf.fit" in fake.commands
    rl = next(c for c in fake.commands if c.startswith("rl "))
    assert "-loadpsf=psf.fit" in rl and "-mul" in rl and "-iters=12" in rl


def test_deconvolve_failure_passes_through_with_a_warning(tmp_path: Path, monkeypatch) -> None:
    data = np.full((3, 8, 8), 0.25)
    src = _write(tmp_path / "in.fit", data)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr("nodes.basic.deconvolve.SirilRuntime", lambda *a, **k: FakeSiril(returncode=1))
    warnings: list = []
    refs = DeconvolveNode().run(
        {"image": _ref(src)}, DeconvolveParams(enabled=True), _ctx(tmp_path, warnings), out_dir,
    )
    np.testing.assert_array_equal(fits.getdata(refs["image"].path), data.astype(np.float32))
    assert warnings and warnings[0][0] == "fallback"


# ---- the template ------------------------------------------------------------


def test_front_half_matches_duo_so_nightly_stacks_are_shared() -> None:
    duo = {n.id: n for n in load_template("stack_per_night_duo").nodes}
    starless = {n.id: n for n in load_template("stack_per_night_duo_starless").nodes}
    for node_id in ("convert", "calibrate", "offset", "extract", "pack", "combine", "crop"):
        a, b = duo[node_id], starless[node_id]
        assert (a.kind, a.params, a.inputs, a.per_session) == (b.kind, b.params, b.inputs, b.per_session)


def test_starless_template_wiring() -> None:
    t = load_template("stack_per_night_duo_starless")
    by_id = {n.id: n for n in t.nodes}
    for n in t.nodes:
        for src in n.inputs.values():
            assert src.split(".", 1)[0] in by_id, (n.id, src)
    # StarNet must stay on: the editor's Stars slider only shows (and turns
    # StarNet off) for a node with id starnet_extract.
    assert "starnet_extract" not in by_id
    assert by_id["star_split"].params["linear"] is True
    assert by_id["star_split"].params["heal"] > 0
    assert by_id["deconvolve"].inputs == {"image": "star_split.starless", "psf_source": "crop.image"}
    assert by_id["star_stretch"].inputs["image"] == "star_split.stars"
    assert by_id["starnet_recombine"].params["blend"] == "screen"
    assert by_id["stretch"].params["method"] == "ghs"


def test_heal_fills_star_spots_with_background_and_keeps_the_rest() -> None:
    rng = np.random.default_rng(5)
    sky = (0.01 + rng.normal(0, 0.0003, (3, 120, 120))).astype(np.float32)
    starless = sky.copy()
    starless[:, 58:62, 64:67] += 0.004  # StarNet's leftover crescent
    original = starless.copy()
    original[:, 57:63, 57:63] += 0.2  # the star it took out
    healed = fm.heal_star_spots(starless, original, grow=5)
    assert abs(float(healed[:, 58:62, 64:67].mean()) - 0.01) < 0.0005
    far = np.ones((120, 120), bool)
    far[45:75, 45:75] = False
    np.testing.assert_array_equal(healed[:, far], starless[:, far])
    # The fill carries grain, not a flat disc.
    assert float(healed[0, 57:63, 57:63].std()) > 0.0001
    np.testing.assert_array_equal(healed, fm.heal_star_spots(starless, original, grow=5))


def test_heal_param_leaves_existing_cache_keys_alone() -> None:
    assert b"heal" not in canonical_json(StarnetExtractParams(linear=True))
