"""The denoiser: a small residual U-Net on one linear channel, in noise units.

Every channel (H-alpha, OIII, R, G, B) is denoised on its own. Before the net sees it, a
channel is put in noise units, z = (x - background) / sigma, so a 16-frame and a 256-frame
stack look alike to it, and compressed with asinh so stars do not swamp the faint sky.
The net predicts a correction in linear z, which keeps the output linear.
"""

from __future__ import annotations

import numpy as np
import torch
from torch import nn

from ml.denoise.metrics import noise_stats

SOFT = 3.0  # asinh knee, in sigmas


def block(cin: int, cout: int) -> nn.Sequential:
    return nn.Sequential(
        nn.Conv2d(cin, cout, 3, padding=1), nn.GroupNorm(8, cout), nn.SiLU(),
        nn.Conv2d(cout, cout, 3, padding=1), nn.GroupNorm(8, cout), nn.SiLU(),
    )


class UNet(nn.Module):
    def __init__(self, width: int = 32, depth: int = 4) -> None:
        super().__init__()
        chans = [width * 2**i for i in range(depth)]
        self.down = nn.ModuleList()
        cin = 1
        for c in chans:
            self.down.append(block(cin, c))
            cin = c
        self.mid = block(chans[-1], chans[-1] * 2)
        self.up = nn.ModuleList()
        self.fuse = nn.ModuleList()
        cin = chans[-1] * 2
        for c in reversed(chans):
            self.up.append(nn.ConvTranspose2d(cin, c, 2, stride=2))
            self.fuse.append(block(2 * c, c))
            cin = c
        self.out = nn.Conv2d(chans[0], 1, 1)
        nn.init.zeros_(self.out.weight)
        nn.init.zeros_(self.out.bias)  # starts as the identity

    def forward(self, z: torch.Tensor) -> torch.Tensor:
        h = torch.asinh(z / SOFT)
        skips = []
        for d in self.down:
            h = d(h)
            skips.append(h)
            h = nn.functional.max_pool2d(h, 2)
        h = self.mid(h)
        for up, fuse, s in zip(self.up, self.fuse, reversed(skips), strict=True):
            h = fuse(torch.cat([up(h), s], 1))
        return z + SOFT * self.out(h)


@torch.no_grad()
def denoise_channel(net: UNet, x: np.ndarray, device: str, tile: int = 512,
                    pad: int = 32) -> np.ndarray:
    """Denoise one linear channel of any size, in overlapping tiles."""
    bg, sigma = noise_stats(x)
    z = np.nan_to_num((x - bg) / sigma).astype(np.float32)
    h, w = z.shape
    m = 2 ** (len(net.down))
    out = np.zeros_like(z)
    step = tile - 2 * pad
    for y0 in range(0, h, step):
        for x0 in range(0, w, step):
            ya, xa = max(y0 - pad, 0), max(x0 - pad, 0)
            yb, xb = min(y0 + step + pad, h), min(x0 + step + pad, w)
            t = z[ya:yb, xa:xb]
            th, tw = t.shape
            ph, pw = (-th) % m, (-tw) % m
            t = np.pad(t, ((0, ph), (0, pw)), mode="reflect")
            with torch.autocast(device.split(":")[0], dtype=torch.bfloat16,
                                enabled=device.startswith("cuda")):
                r = net(torch.from_numpy(t)[None, None].to(device)).float()
            r = r[0, 0, :th, :tw].cpu().numpy()
            ye, xe = min(y0 + step, h), min(x0 + step, w)
            out[y0:ye, x0:xe] = r[y0 - ya:ye - ya, x0 - xa:xe - xa]
    return out * sigma + bg
