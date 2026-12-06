"""combine_stacks: one field goes through Siril's stack with overlap
normalization; a mosaic goes through astrolab's own blend (_mosaic.py,
tested on its own in test_mosaic_blend.py), never Siril's -feather.

Siril is not available in CI, so a stand-in records the commands and writes
what Siril would: the registered nights and their sequence file for the
align run, the result for a stack run, the solve for a platesolve run.
On real data (checked on the pod): IC 1805, four panels and 13 nights, kept
a step at every panel edge without feathering; Siril's -feather scaled star
cores 2-5x near frame borders on M 31, which StarNet turned into halos.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

from nodes.basic import combine_stacks
from nodes.basic.combine_stacks import CombineStacksNode, CombineStacksParams
from server.models import Ref, RunContext
from server.ports import PortType


def _night(path: Path, data: np.ndarray | None = None) -> Path:
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = [10.0, 40.0]
    w.wcs.crpix = [20, 15]
    w.wcs.cd = [[-0.001, 0.0], [0.0, 0.001]]
    if data is None:
        data = np.full((3, 30, 40), 0.02, np.float32)
    fits.PrimaryHDU(data, header=w.to_header()).writeto(path, overwrite=True)
    return path


def _registered(work: Path, mosaic: bool) -> None:
    """Two registered nights as Siril writes them: each at its own size, its
    shift in r_night_.seq. The same field (1 px apart), or side by side."""
    rng = np.random.default_rng(0)
    shifts = [(0, 0), (28, 0)] if mosaic else [(0, 0), (1, 1)]
    lines = []
    for i, (tx, ty) in enumerate(shifts):
        d = (0.02 + rng.normal(0, 0.001, (3, 64, 36 if mosaic else 63))).astype(np.float32)
        fits.PrimaryHDU(d).writeto(work / f"r_night_{i + 1:05d}.fit")
        lines.append(f"R1 2 2 0.9 0 0.01 100 H 1 0 {tx} 0 1 {ty} 0 0 1")
    (work / "r_night_.seq").write_text("\n".join(lines) + "\n")


class _FakeSiril:
    """Records each script. Align runs write registered nights; a stack that
    asks for overlap normalization fails while `refuse_overlap` is set, as
    Siril does for panels that share no sky."""

    scripts: list[list[str]] = []
    refuse_overlap = False
    mosaic = False

    def run(self, lines, working_dir, **_kw):
        _FakeSiril.scripts.append(lines)
        work = Path(working_dir)
        if any(line.startswith("platesolve") for line in lines):
            _night(work / "solve_outx.fit", fits.getdata(work / "solve_inx.fit"))
            return SimpleNamespace(returncode=0, stdout="log: solved")
        stack = next((line for line in lines if line.startswith("stack ")), None)
        if stack is None:
            _registered(work, _FakeSiril.mosaic)
            return SimpleNamespace(returncode=0, stdout="log: aligned")
        if _FakeSiril.refuse_overlap and "-overlap_norm" in stack:
            return SimpleNamespace(returncode=1, stdout="log: no overlap")
        out = re.search(r"-out=(\S+)", stack).group(1).strip("'\"")
        _night(Path(out))
        return SimpleNamespace(returncode=0, stdout="log: stacked")


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    _FakeSiril.scripts, _FakeSiril.refuse_overlap, _FakeSiril.mosaic = [], False, False
    monkeypatch.setattr(combine_stacks, "SirilRuntime", _FakeSiril)


def _combine(tmp_path, **params) -> list[str]:
    out = tmp_path / "combined"
    out.mkdir()
    (tmp_path / "tmp").mkdir(exist_ok=True)
    ctx = RunContext(tmpdir=tmp_path / "tmp", progress=lambda p, m: None, log=logging.getLogger("t"))
    refs = [
        Ref(node_hash=f"t{i}", port="image", path=_night(tmp_path / f"n{i}.fit"), type=PortType.IMAGE_FITS)
        for i in range(2)
    ]
    CombineStacksNode().run({"images": refs}, CombineStacksParams(**params), ctx, out)
    return [line for s in _FakeSiril.scripts for line in s if line.startswith("stack ")]


def test_one_field_goes_through_sirils_stack_matched_on_its_overlap(tmp_path) -> None:
    (stack,) = _combine(tmp_path)
    assert "-maximize" in stack and "-overlap_norm" in stack
    assert "-feather" not in stack


def test_a_mosaic_is_blended_here_and_solved(tmp_path) -> None:
    _FakeSiril.mosaic = True
    assert _combine(tmp_path) == []  # no Siril stack at all
    out = fits.getdata(tmp_path / "combined" / "image.fit")
    assert out.shape == (3, 64, 64)
    assert any(any(ln.startswith("platesolve") for ln in s) for s in _FakeSiril.scripts)


def test_feather_0_keeps_a_mosaic_in_sirils_stack(tmp_path) -> None:
    _FakeSiril.mosaic = True
    (stack,) = _combine(tmp_path, feather=0)
    assert "-overlap_norm" in stack and "-feather" not in stack


def test_alignment_and_stacking_are_separate_runs(tmp_path) -> None:
    _combine(tmp_path)
    align, stack = _FakeSiril.scripts[:2]
    assert any(line.startswith("seqapplyreg") for line in align)
    assert not any(line.startswith("stack ") for line in align)
    assert [line.split()[0] for line in stack[1:]] == ["stack"]


def test_switching_overlap_off_is_the_old_command(tmp_path) -> None:
    (stack,) = _combine(tmp_path, overlap_norm=False)
    assert "-maximize" not in stack and "-overlap_norm" not in stack and "-feather" not in stack


def test_overlap_refused_falls_back_to_a_plain_combine(tmp_path) -> None:
    """Siril refuses overlap normalization when nothing overlaps; a plain
    combine still beats no combine, and it keeps plate solving, not star
    matching, so the nights are aligned once."""
    _FakeSiril.refuse_overlap = True
    stacks = _combine(tmp_path)
    assert len(stacks) == 2
    assert "-overlap_norm" in stacks[0] and "-overlap_norm" not in stacks[1]
    aligns = [s for s in _FakeSiril.scripts if any(ln.startswith("seqapplyreg") for ln in s)]
    assert len(aligns) == 1 and any("seqplatesolve" in ln for ln in aligns[0])


def test_when_every_attempt_fails_the_errors_say_which(tmp_path, monkeypatch) -> None:
    class _Fails(_FakeSiril):
        def run(self, lines, working_dir, **_kw):
            return SimpleNamespace(returncode=1, stdout="log: nope")

    monkeypatch.setattr(combine_stacks, "SirilRuntime", _Fails)
    with pytest.raises(RuntimeError, match=r"(?s)plate solving: siril exited 1.*star matching: siril"):
        _combine(tmp_path)


def test_footprint_share(tmp_path) -> None:
    from nodes.basic import _mosaic as mosaic

    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    _registered(one, mosaic=False)
    _registered(two, mosaic=True)
    assert mosaic.share(mosaic.layout(one)) > 0.85
    assert mosaic.share(mosaic.layout(two)) == pytest.approx(36 / 64, abs=0.08)
    assert mosaic.layout(tmp_path) is None
