"""Score a denoised stack against a disjoint, noisy reference stack.

The reference B has noise of its own, so the raw error against it overstates how far
the output is from the truth. With A the k-frame input and B the n-frame reference,
both stacks of the same sky:

    E|A - B|^2   = s^2/k + s^2/n          (s^2: one frame's noise variance)
    E|out - B|^2 = err^2 + s^2/n          (err^2: the output's true error)

so s^2 and err^2 both come out of the data. The headline number is the gain: how many
times deeper a plain stack would have to be to match the output, s^2/err^2 divided by k.
Blurring real detail counts as error too, so a denoiser cannot score well by smoothing.
"""

from __future__ import annotations

import numpy as np

FAINT = 5.0  # sigmas of the input; "faint" is reference signal below this


def score_pair(zin: np.ndarray, out: np.ndarray, zt: np.ndarray, cover: np.ndarray,
               k: int, n: int) -> dict:
    m = cover & np.isfinite(zin) & np.isfinite(out) & np.isfinite(zt)
    # Smooth the reference a little to pick faint pixels without picking on its noise.
    from_ref = zt.copy()
    for ax in (0, 1):
        from_ref = (np.roll(from_ref, 1, ax) + from_ref + np.roll(from_ref, -1, ax)) / 3
    res = {}
    for name, sel in (("", m), ("_faint", m & (from_ref < FAINT))):
        d_ab = np.mean((zin[sel] - zt[sel]) ** 2)
        s2 = d_ab / (1 / k + 1 / n)
        err2 = max(np.mean((out[sel] - zt[sel]) ** 2) - s2 / n, 1e-12)
        res["gain" + name] = float(s2 / err2 / k)
        res["bias" + name] = float(np.mean(out[sel] - zt[sel]))
    res["n_target"] = n
    return res


def noise_stats(x: np.ndarray) -> tuple[float, float]:
    """Background level and per-pixel noise of one channel.

    Noise comes from the MAD of neighbour differences, which ignores smooth signal.
    Stacked frames are interpolated, so their noise is correlated and this reads low;
    it reads low the same way in training and use, which is all the net needs.
    """
    v = x[::2, ::2]
    v = v[np.isfinite(v) & (v != 0)]
    bg = float(np.median(v))
    d = (x[:, 1:] - x[:, :-1]).ravel()
    d = d[np.isfinite(d) & (d != 0)]
    sigma = float(1.4826 * np.median(np.abs(d - np.median(d))) / np.sqrt(2))
    return bg, max(sigma, 1e-12)
