"""combine_stacks blends mosaic panels: overlap normalization and feathering.

Siril is not available in CI, so a stand-in records the commands and writes a
solved result. The seam itself was checked on real data (IC 1805, four panels,
13 nights): whole-image normalization left a step at every panel edge,
overlap normalization removed it.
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


def _night(path: Path) -> Path:
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = [10.0, 40.0]
    w.wcs.crpix = [20, 15]
    w.wcs.cd = [[-0.001, 0.0], [0.0, 0.001]]
    fits.PrimaryHDU(np.full((3, 30, 40), 0.02, np.float32), header=w.to_header()).writeto(path)
    return path


class _FakeSiril:
    """Records each script. A stack that asks for overlap normalization fails
    while `refuse_overlap` is set, as Siril does for panels that share no sky."""

    scripts: list[list[str]] = []
    refuse_overlap = False

    def run(self, lines, working_dir, **_kw):
        _FakeSiril.scripts.append(lines)
        stack = next(line for line in lines if line.startswith("stack "))
        if _FakeSiril.refuse_overlap and "-overlap_norm" in stack:
            return SimpleNamespace(returncode=1, stdout="log: no overlap")
        out = re.search(r"-out=(\S+)", stack).group(1).strip("'\"")
        Path(out).unlink(missing_ok=True)
        _night(Path(out))
        return SimpleNamespace(returncode=0, stdout="log: stacked")


def _combine(tmp_path, monkeypatch, **params):
    _FakeSiril.scripts = []
    monkeypatch.setattr(combine_stacks, "SirilRuntime", _FakeSiril)
    out = tmp_path / "combined"
    out.mkdir()
    (tmp_path / "tmp").mkdir(exist_ok=True)
    ctx = RunContext(tmpdir=tmp_path / "tmp", progress=lambda p, m: None, log=logging.getLogger("t"))
    refs = [
        Ref(node_hash=f"t{i}", port="image", path=_night(tmp_path / f"n{i}.fit"), type=PortType.IMAGE_FITS)
        for i in range(2)
    ]
    CombineStacksNode().run({"images": refs}, CombineStacksParams(**params), ctx, out)
    return [next(line for line in s if line.startswith("stack ")) for s in _FakeSiril.scripts]


def test_panels_are_matched_on_their_overlap_and_feathered(tmp_path, monkeypatch) -> None:
    stacks = _combine(tmp_path, monkeypatch)
    assert len(stacks) == 1
    assert "-maximize" in stacks[0]
    assert "-overlap_norm" in stacks[0]
    assert "-feather=200" in stacks[0]


def test_switching_both_off_is_the_old_command(tmp_path, monkeypatch) -> None:
    (stack,) = _combine(tmp_path, monkeypatch, overlap_norm=False, feather=0)
    assert "-maximize" not in stack and "-overlap_norm" not in stack and "-feather" not in stack


def test_feather_alone_does_not_ask_for_overlap_norm(tmp_path, monkeypatch) -> None:
    (stack,) = _combine(tmp_path, monkeypatch, overlap_norm=False, feather=50)
    assert "-feather=50" in stack and "-overlap_norm" not in stack


def test_panels_with_no_shared_sky_fall_back_to_a_plain_combine(tmp_path, monkeypatch) -> None:
    """Siril refuses overlap normalization when nothing overlaps; a plain
    combine still beats no combine, and it keeps plate solving, not star matching."""
    monkeypatch.setattr(_FakeSiril, "refuse_overlap", True)
    try:
        stacks = _combine(tmp_path, monkeypatch)
    finally:
        _FakeSiril.refuse_overlap = False
    assert len(stacks) == 2
    assert "-overlap_norm" in stacks[0] and "-overlap_norm" not in stacks[1]
    assert all("seqplatesolve" in " ".join(s) for s in _FakeSiril.scripts)


def test_when_every_attempt_fails_the_errors_say_which(tmp_path, monkeypatch) -> None:
    class _Fails(_FakeSiril):
        def run(self, lines, working_dir, **_kw):
            return SimpleNamespace(returncode=1, stdout="log: nope")

    monkeypatch.setattr(combine_stacks, "SirilRuntime", _Fails)
    out = tmp_path / "combined"
    out.mkdir()
    (tmp_path / "tmp").mkdir()
    ctx = RunContext(tmpdir=tmp_path / "tmp", progress=lambda p, m: None, log=logging.getLogger("t"))
    refs = [
        Ref(node_hash=f"t{i}", port="image", path=_night(tmp_path / f"n{i}.fit"), type=PortType.IMAGE_FITS)
        for i in range(2)
    ]
    with pytest.raises(RuntimeError, match=r"(?s)plate solving, mosaic blending.*star matching, plain"):
        CombineStacksNode().run({"images": refs}, CombineStacksParams(), ctx, out)
