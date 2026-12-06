"""color_calibrate: SPCC with the DWARF 3 curves, PCC on the local catalog,
and a pass-through (never a failed render) when neither can run.

Siril is not in CI; a stand-in records the scripts and writes the output.
The real runs were checked on the pod (M 33, M 31: PCC in under a second)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

from nodes.basic import color_calibrate as cc
from nodes.basic.color_calibrate import ColorCalibrateNode, ColorCalibrateParams
from server.models import Ref, RunContext
from server.ports import PortType

SPCC = Path(__file__).resolve().parents[1] / "catalogs" / "spcc"


def _image(path: Path, solved: bool = True, color: bool = True) -> Path:
    data = np.full((3, 20, 30) if color else (20, 30), 0.02, np.float32)
    header = None
    if solved:
        w = WCS(naxis=2)
        w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        w.wcs.crval = [23.46, 30.66]
        w.wcs.crpix = [15, 10]
        w.wcs.cd = [[-0.0003, 0.0], [0.0, 0.0003]]
        header = w.to_header()
    fits.PrimaryHDU(data, header=header).writeto(path)
    return path


class _Siril:
    scripts: list[list[str]] = []
    fail: set[str] = set()

    def run(self, lines, working_dir, **_kw):
        _Siril.scripts.append(lines)
        step = next(ln.split()[0] for ln in lines if ln.startswith(("spcc", "pcc")))
        if step in _Siril.fail:
            return SimpleNamespace(returncode=1, stdout="log: Catalog error, no stars identified!")
        _image(Path(working_dir) / "image.fit")
        return SimpleNamespace(returncode=0, stdout="log: K0: 1.000\nlog: K1: 0.623\nlog: K2: 0.981")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cc, "SirilRuntime", _Siril)
    _Siril.scripts, _Siril.fail = [], set()
    return tmp_path / "home"


def _catalogs(home: Path, astro: bool = True, photo: bool = False) -> None:
    d = home / ".local" / "share" / "siril"
    d.mkdir(parents=True, exist_ok=True)
    if astro:
        (d / "gaia_astrometric.dat").write_bytes(b"x")
    if photo:
        (d / "gaia_photometric.dat").write_bytes(b"x")


def _run(tmp_path, src, **params):
    out = tmp_path / "out"
    out.mkdir()
    warnings: list[str] = []
    ctx = RunContext(tmpdir=tmp_path, progress=lambda f, m: None, log=logging.getLogger("t"),
                     warn=lambda kind, msg, details=None: warnings.append(msg))
    ref = Ref(node_hash="t", port="image", path=src, type=PortType.IMAGE_FITS)
    res = ColorCalibrateNode().run({"image": ref}, ColorCalibrateParams(**params), ctx, out)
    assert res["image"].path.exists()
    return warnings


def test_local_catalog_only_runs_pcc_offline(tmp_path, home) -> None:
    _catalogs(home)
    assert _run(tmp_path, _image(tmp_path / "in.fit")) == []
    (script,) = _Siril.scripts
    assert "pcc -catalog=localgaia" in script


def test_spectra_catalog_runs_spcc_with_the_dwarf_3_curves(tmp_path, home) -> None:
    _catalogs(home, photo=True)
    _run(tmp_path, _image(tmp_path / "in.fit"))
    (script,) = _Siril.scripts
    spcc = next(ln for ln in script if ln.startswith("spcc"))
    assert '"-oscsensor=Sony IMX678"' in spcc and '"-oscfilter=DWARF 3 Astro"' in spcc
    assert "-catalog=localgaia" in spcc
    assert (home / ".local" / "share" / "siril-spcc-database").resolve() == SPCC.resolve()


def test_spcc_failing_falls_back_to_pcc(tmp_path, home) -> None:
    _catalogs(home, photo=True)
    _Siril.fail = {"spcc"}
    assert _run(tmp_path, _image(tmp_path / "in.fit")) == []
    assert [next(ln.split()[0] for ln in s if ln.startswith(("spcc", "pcc"))) for s in _Siril.scripts] == [
        "spcc", "pcc"]


def test_every_failure_passes_the_image_through_with_a_warning(tmp_path, home) -> None:
    _catalogs(home)
    _Siril.fail = {"pcc"}
    src = _image(tmp_path / "in.fit")
    (warning,) = _run(tmp_path, src)
    assert "PCC failed" in warning and "no stars identified" in warning


@pytest.mark.parametrize(
    ("solved", "color", "catalog", "reason"),
    [
        (False, True, True, "not plate-solved"),
        (True, False, True, "not color"),
        (True, True, False, "no local Gaia catalog"),
    ],
)
def test_what_cannot_be_calibrated_passes_through(tmp_path, home, solved, color, catalog, reason) -> None:
    _catalogs(home, astro=catalog)
    (warning,) = _run(tmp_path, _image(tmp_path / "in.fit", solved=solved, color=color))
    assert reason in warning
    assert _Siril.scripts == []


def test_disabled_passes_through_quietly(tmp_path, home) -> None:
    _catalogs(home)
    assert _run(tmp_path, _image(tmp_path / "in.fit"), enabled=False) == []
    assert _Siril.scripts == []


def test_a_database_someone_installed_is_left_alone(tmp_path, home) -> None:
    _catalogs(home, photo=True)
    (home / ".local" / "share" / "siril-spcc-database").mkdir(parents=True)
    _run(tmp_path, _image(tmp_path / "in.fit"))
    assert [next(ln.split()[0] for ln in s if ln.startswith(("spcc", "pcc"))) for s in _Siril.scripts] == ["pcc"]


def test_factors_are_read_from_sirils_log() -> None:
    assert cc.factors("log: K0: 1.000\t(deviation: 13.0)\nlog: K1: 0.623\nlog: K2: 0.981") == [1.0, 0.623, 0.981]
    assert cc.factors("log: nothing") == []


def test_the_dwarf_3_astro_curve_matches_dwarflabs_stated_band() -> None:
    """Siril only loads a file whose top level is an array. DWARFLAB states
    about 430-690 nm for the Astro filter."""
    (entry,) = json.loads((SPCC / "osc_filters" / "DWARFLAB_DWARF_3_Astro.json").read_text())
    assert entry["name"] == "DWARF 3 Astro" and entry["type"] == "OSC_FILTER"
    w = np.array(entry["wavelength"]["value"], float)
    t = np.array(entry["values"]["value"], float)
    half = w[t >= 0.5]
    assert 425 <= half.min() <= 435 and 688 <= half.max() <= 698
    assert t[(w >= 450) & (w <= 670)].min() > 0.9
    assert t[w >= 720].max() < 0.02 and t[w <= 400].max() < 0.02
