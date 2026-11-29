"""Train the denoiser on prep.py's pairs, scoring it on the held-out sessions as it goes.

Noise2Noise: the target is a disjoint stack of the same night, noisy but unbiased, so
an L2 loss still converges on the clean image. The loss is weighted down on bright
pixels (by the input, so the target's noise adds no bias) to keep stars from dominating.

    python -m ml.denoise.train /cache/ml/denoise [--steps N]
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch

from ml.denoise.metrics import noise_stats, score_pair
from ml.denoise.model import UNet, denoise_channel

TILE = 128
BRIGHT = 20.0  # sigmas; loss weight halves by about here


def load_pairs(root: Path, split: str, ks: tuple[int, ...] | None = None):
    """One entry per channel of each pair, memory-mapped, with its noise units.

    Arrays stay float16 on disk (sky level subtracted); tiles are put in the input's
    noise units, z = (x - bg) / sigma, as they are read.
    """
    out = []
    for done in sorted((root / "pairs").glob("*/done.json")):
        meta = json.loads(done.read_text())
        if meta["split"] != split:
            continue
        for p in meta["pairs"]:
            if ks and p["k"] not in ks:
                continue
            d = done.parent / p["dir"]
            a = np.load(d / "input.npy", mmap_mode="r")
            b = np.load(d / "target.npy", mmap_mode="r")
            cover = np.load(d / "cover.npy")
            for c in range(a.shape[0]):
                bg, sigma = noise_stats(np.asarray(a[c], np.float32))
                out.append({
                    "a": a, "b": b, "cover": cover, "chan": c, "bg": bg, "sigma": sigma,
                    "k": p["k"], "nt": p["n_target"], "session": meta["id"],
                    "object": meta["object"], "template": meta["template"],
                })
    return out


def z(p, arr, ys=slice(None), xs=slice(None)) -> np.ndarray:
    return (np.asarray(arr[p["chan"], ys, xs], np.float32) - p["bg"]) / p["sigma"]


class Tiles:
    def __init__(self, pairs, rng: np.random.Generator) -> None:
        self.pairs, self.rng = pairs, rng
        # Sample channels by usable area so big full-coverage sessions are not undersampled.
        w = np.array([p["cover"].mean() for p in pairs])
        self.p = w / w.sum()

    def one(self):
        while True:
            p = self.pairs[self.rng.choice(len(self.pairs), p=self.p)]
            h, w = p["cover"].shape
            y, x = self.rng.integers(0, h - TILE), self.rng.integers(0, w - TILE)
            if not p["cover"][y:y + TILE, x:x + TILE].all():
                continue
            ys, xs = slice(y, y + TILE), slice(x, x + TILE)
            a, b = z(p, p["a"], ys, xs), z(p, p["b"], ys, xs)
            r = int(self.rng.integers(4))
            a, b = np.rot90(a, r), np.rot90(b, r)
            if self.rng.random() < 0.5:
                a, b = a[:, ::-1], b[:, ::-1]
            return np.ascontiguousarray(a), np.ascontiguousarray(b)

    def batch(self, n: int):
        a, b = zip(*(self.one() for _ in range(n)), strict=True)
        return torch.from_numpy(np.stack(a)[:, None]), torch.from_numpy(np.stack(b)[:, None])


def evaluate(net, pairs, device) -> dict:
    net.eval()
    rows = []
    for p in pairs:
        zin = z(p, p["a"])
        out = denoise_channel(net, zin, device)  # already in noise units: bg 0, sigma 1-ish
        rows.append({**{k: p[k] for k in ("session", "object", "template", "chan", "k")},
                     **score_pair(zin, out, z(p, p["b"]), p["cover"], p["k"], p["nt"])})
    net.train()
    gains = np.array([r["gain"] for r in rows])
    faint = np.array([r["gain_faint"] for r in rows])
    return {"gain_median": float(np.median(gains)), "gain_faint_median": float(np.median(faint)),
            "rows": rows}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=Path)
    ap.add_argument("--steps", type=int, default=30000)
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--width", type=int, default=32)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--name", default="v1")
    args = ap.parse_args()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print("device", device, torch.cuda.get_device_name() if device == "cuda" else "")

    t = time.time()
    train = load_pairs(args.root, "train")
    hold = load_pairs(args.root, "holdout", ks=(16, 64))
    print(f"loaded {len(train)} train / {len(hold)} holdout channel pairs in {time.time()-t:.0f}s")

    torch.manual_seed(0)
    net = UNet(args.width).to(device)
    print("params", sum(p.numel() for p in net.parameters()))
    opt = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(
        opt, args.lr, total_steps=args.steps, pct_start=0.05)
    tiles = Tiles(train, np.random.default_rng(0))
    out_dir = args.root / "runs" / args.name
    out_dir.mkdir(parents=True, exist_ok=True)

    base = evaluate(net, hold, device)  # identity: gain 1 by construction
    print(f"step 0 holdout gain {base['gain_median']:.2f} faint {base['gain_faint_median']:.2f}")
    history, best = [], 0.0
    t, running = time.time(), 0.0
    for step in range(1, args.steps + 1):
        a, b = tiles.batch(args.batch)
        a, b = a.to(device, non_blocking=True), b.to(device, non_blocking=True)
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=device == "cuda"):
            out = net(a)
        w = 1.0 / (1.0 + torch.relu(a) / BRIGHT) ** 2
        loss = (w * (out.float() - b) ** 2).sum() / w.sum()
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
        opt.step()
        sched.step()
        running = 0.98 * running + 0.02 * loss.item() if step > 1 else loss.item()
        if step % 500 == 0:
            print(f"step {step} loss {running:.4f} {500*args.batch/(time.time()-t):.0f} tiles/s",
                  flush=True)
            t = time.time()
        if step % 5000 == 0 or step == args.steps:
            ev = evaluate(net, hold, device)
            g, gf = ev["gain_median"], ev["gain_faint_median"]
            history.append({"step": step, "gain": g, "faint": gf})
            print(f"step {step} holdout gain {g:.2f} faint {gf:.2f}", flush=True)
            torch.save(net.state_dict(), out_dir / "last.pt")
            if ev["gain_median"] > best:
                best = ev["gain_median"]
                torch.save(net.state_dict(), out_dir / "best.pt")
                (out_dir / "best_eval.json").write_text(json.dumps(ev, indent=1))
    (out_dir / "history.json").write_text(json.dumps(
        {"args": {k: str(v) for k, v in vars(args).items()}, "history": history}, indent=1))
    print("best holdout gain", best)


if __name__ == "__main__":
    main()
