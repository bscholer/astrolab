"""Side-by-side crops on the held-out sessions: input, model, GraXpert, deep reference.

Each held-out session's k-frame input is denoised by the model; GraXpert's output comes
from eval_graxpert.py. Every panel of a row shares one stretch, set from the reference,
so differences are the methods', not the display's. Duo-band shows as HOO.

    python -m ml.denoise.compare /cache/ml/denoise v1 [k] [graxpert strength]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageDraw

from ml.denoise.model import UNet, denoise_channel

CROP = 480


def stretch(x: np.ndarray, bg: float, top: float) -> np.ndarray:
    v = np.clip((x - bg) / max(top - bg, 1e-12), 0, None)
    return np.clip(np.arcsinh(12 * v) / np.arcsinh(12), 0, 1)


def to_rgb(planes: list[np.ndarray], template: str) -> np.ndarray:
    if template == "duo":  # HOO: H-alpha red, OIII green and blue
        planes = [planes[0], planes[1], planes[1]]
    return (np.stack(planes, -1) * 255).astype(np.uint8)


def block_median(x: np.ndarray, b: int = 16) -> np.ndarray:
    """Median over b x b blocks: keeps galaxies and nebulae, drops stars."""
    h, w = (x.shape[0] // b) * b, (x.shape[1] // b) * b
    return np.median(x[:h, :w].reshape(h // b, b, w // b, b).swapaxes(1, 2).reshape(
        h // b, w // b, b * b), -1)


def best_crop(target: np.ndarray, cover: np.ndarray) -> tuple[int, int]:
    """The covered crop with the most extended signal (galaxy or nebula, not stars)."""
    b = 16
    ext = block_median(target.mean(0), b)
    h, w = cover.shape
    best, at = -np.inf, (0, 0)
    for y in range(0, h - CROP, CROP // 4):
        for x in range(0, w - CROP, CROP // 4):
            # Mostly covered: a few scattered pixels (clipped star cores) always miss.
            if cover[y:y + CROP:4, x:x + CROP:4].mean() < 0.99:
                continue
            v = ext[y // b:(y + CROP) // b, x // b:(x + CROP) // b].mean()
            if v > best:
                best, at = v, (y, x)
    return at


def main() -> None:
    root, run = Path(sys.argv[1]), sys.argv[2]
    k = int(sys.argv[3]) if len(sys.argv) > 3 else 16
    gx = sys.argv[4] if len(sys.argv) > 4 else "0.5"
    device = "cuda" if torch.cuda.is_available() else "cpu"
    net = UNet()
    net.load_state_dict(torch.load(root / "runs" / run / "last.pt", map_location=device))
    net.to(device).eval()
    out_dir = root / "runs" / run / f"compare_k{k:03d}_gx{gx}"
    out_dir.mkdir(parents=True, exist_ok=True)
    index = []
    for done in sorted((root / "pairs").glob("*/done.json")):
        meta = json.loads(done.read_text())
        pair = next((p for p in meta["pairs"] if p["k"] == k), None)
        if meta["split"] != "holdout" or pair is None:
            continue
        d = done.parent / pair["dir"]
        a = np.load(d / "input.npy").astype(np.float32)
        b = np.load(d / "target.npy").astype(np.float32)
        cover = np.load(d / "cover.npy")
        y, x = best_crop(b, cover)
        win = (slice(None), slice(y, y + CROP), slice(x, x + CROP))
        # Denoise the full frame (as the pipeline would), then crop.
        ours = np.stack([denoise_channel(net, a[c], device) for c in range(a.shape[0])])
        gxp = []
        for c in range(a.shape[0]):
            f = root / "graxpert_out" / f"{meta['id']}_k{k:03d}_c{c}_s{gx}.npy"
            gxp.append(np.load(f).astype(np.float32) if f.exists() else np.zeros_like(a[c]))
        gxp = np.stack(gxp)
        panels = {"input": a[win], "ours": ours[win], f"GraXpert {gx}": gxp[win],
                  f"reference ({pair['n_target']} frames)": b[win]}
        ref = b[win]
        rows = []
        for name, img in panels.items():
            planes = []
            for c in range(img.shape[0]):
                # Stretch on the starless reference so the faint structure fills the
                # range and stars saturate, as a nebula stretch would.
                smooth = block_median(ref[c], 8)
                bg = float(np.percentile(smooth, 2))
                top = float(np.percentile(smooth, 99.5))
                planes.append(stretch(img[c], bg, top))
            rgb = Image.fromarray(to_rgb(planes, meta["template"]))
            ImageDraw.Draw(rgb).text((8, 8), name, fill=(255, 255, 0))
            rows.append(rgb)
        sheet = Image.new("RGB", (CROP * len(rows) + 8 * (len(rows) - 1), CROP), (0, 0, 0))
        for i, im in enumerate(rows):
            sheet.paste(im, (i * (CROP + 8), 0))
        name = f"{meta['id']}_{meta['object'].replace(' ', '')}_{meta['template']}.png"
        sheet.save(out_dir / name)
        index.append({"file": name, "session": meta["id"], "object": meta["object"],
                      "template": meta["template"], "k": k, "n_target": pair["n_target"],
                      "crop": [y, x]})
        print(name, flush=True)
    (out_dir / "index.json").write_text(json.dumps(index, indent=1))


if __name__ == "__main__":
    main()
