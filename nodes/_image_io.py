"""FITS in and out for the numpy-only finishing nodes."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from astropy.io import fits


def read_fits(src: Path, who: str) -> tuple[np.ndarray, fits.Header]:
    """The first HDU with data, as float32, with its header."""
    if not src.exists():
        raise RuntimeError(f"{who}: input does not exist: {src}")
    with fits.open(src, memmap=False) as hdul:
        for hdu in hdul:
            if hdu.data is not None:
                return hdu.data.astype(np.float32), hdu.header.copy()
    raise RuntimeError(f"{who}: no image data in {src}")


def write_fits(dst: Path, data: np.ndarray, header: fits.Header) -> None:
    fits.PrimaryHDU(data=data.astype(np.float32), header=header).writeto(dst, overwrite=True)
