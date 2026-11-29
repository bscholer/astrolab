"""Score GraXpert denoise on the held-out pairs, with the same metric as the model.

Runs the real graxpert node (astrolab image, its own venv) on each held-out input
channel at several strengths. Picks the same pairs train.py evaluates on.

    python -m ml.denoise.eval_graxpert /cache/ml/denoise [strengths...]
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
from pathlib import Path

import numpy as np
from astropy.io import fits

import nodes.basic  # noqa: F401
from ml.denoise.metrics import noise_stats, score_pair
from nodes.basic.graxpert import GraxpertNode, GraxpertParams
from server.models import Ref, RunContext
from server.ports import PortType


def held_out(root: Path, ks=(16, 64)):
    """The pairs train.py scores on: each held-out session's 16- and 64-frame inputs."""
    for done in sorted((root / "pairs").glob("*/done.json")):
        meta = json.loads(done.read_text())
        if meta["split"] != "holdout":
            continue
        for p in meta["pairs"]:
            if p["k"] not in ks:
                continue
            d = done.parent / p["dir"]
            off = np.array(p["offset"], np.float32)[:, None, None]
            yield meta, p, {
                "input": np.load(d / "input.npy").astype(np.float32) + off,
                "target": np.load(d / "target.npy").astype(np.float32) + off,
                "cover": np.load(d / "cover.npy"),
            }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    root = Path(sys.argv[1])
    strengths = [float(s) for s in sys.argv[2:]] or [0.3, 0.5, 0.7, 0.9]
    work = root / "graxpert_work"
    rows = []
    for meta, p, d in held_out(root):
        for c in range(d["input"].shape[0]):
            a, b = d["input"][c], d["target"][c]
            bg, sigma = noise_stats(a)
            zin, zt = (a - bg) / sigma, (b - bg) / sigma
            for s in strengths:
                shutil.rmtree(work, ignore_errors=True)
                (work / "out").mkdir(parents=True)
                src = work / "in.fit"
                # GraXpert rescales an image with any negative pixel to 0-1. Real masters
                # sit on a pedestal; lift this one clear of zero and undo it after.
                lift = max(0.0, -float(np.nanmin(a))) + 1e-5
                fits.PrimaryHDU((a + lift).astype(np.float32)).writeto(src)
                ctx = RunContext(tmpdir=work / "tmp", progress=lambda *_: None,
                                 log=logging.getLogger("gx"))
                (work / "tmp").mkdir()
                res = GraxpertNode().run(
                    inputs={"image": Ref(node_hash="ext", port="image", path=src,
                                         type=PortType.IMAGE_FITS)},
                    params=GraxpertParams(enabled=True, mode="denoise", strength=s),
                    ctx=ctx, out_dir=work / "out",
                )
                out = fits.getdata(res["image"].path).astype(np.float32)
                out = (out[0] if out.ndim == 3 else out) - lift
                keep = root / "graxpert_out"
                keep.mkdir(exist_ok=True)
                np.save(keep / f"{meta['id']}_k{p['k']:03d}_c{c}_s{s:g}.npy",
                        (out - p["offset"][c]).astype(np.float16))  # as the pairs store it
                score = score_pair(zin, (out - bg) / sigma, zt, d["cover"], p["k"],
                                   p["n_target"])
                row = {"session": meta["id"], "object": meta["object"],
                       "template": meta["template"], "chan": c, "k": p["k"], "strength": s, **score}
                logging.info("%s", row)
                rows.append(row)
    (root / "graxpert_eval.json").write_text(json.dumps(rows, indent=1))
    for s in strengths:
        g = [r["gain"] for r in rows if r["strength"] == s]
        gf = [r["gain_faint"] for r in rows if r["strength"] == s]
        print(f"graxpert strength {s}: gain median {np.median(g):.2f} faint {np.median(gf):.2f}")


if __name__ == "__main__":
    main()
