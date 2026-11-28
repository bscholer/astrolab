"""starnet_extract finds either generation of the StarNet CLI and calls it its own way."""

from __future__ import annotations

from pathlib import Path

from nodes.basic.starnet_extract import _command, _locate_binary


def _exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_old_cli_keeps_positional_arguments(tmp_path: Path) -> None:
    exe = _exe(tmp_path / "starnet++")
    assert _command(exe, Path("/a.tif"), Path("/b.tif"), 256) == [
        str(exe), "/a.tif", "/b.tif", "256",
    ]


def test_starnet2_uses_options_and_an_even_stride(tmp_path: Path) -> None:
    exe = _exe(tmp_path / "starnet2")
    cmd = _command(exe, Path("/a.tif"), Path("/b.tif"), 129)
    assert cmd[:7] == [str(exe), "--input", "/a.tif", "--output", "/b.tif", "--stride", "128"]


def test_a_pointer_at_the_old_name_finds_starnet2_beside_it(tmp_path: Path, monkeypatch) -> None:
    exe = _exe(tmp_path / "starnet2")
    monkeypatch.setenv("ASTROLAB_STARNET_BIN", str(tmp_path / "starnet++"))
    assert _locate_binary() == exe


def test_nothing_found_is_none(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ASTROLAB_STARNET_BIN", str(tmp_path / "starnet++"))
    assert _locate_binary() is None
