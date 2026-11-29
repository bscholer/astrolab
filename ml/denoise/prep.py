"""Build Noise2Noise training pairs from capture sessions.

For each session in the manifest:

1. Run the template's own per-night nodes (convert, calibrate, offset, ...) up to the
   point where it would stack, so the frames are calibrated and registered exactly as a
   real master's are. Duo-band runs narrowband_extract's shared registration with the
   final stack commands left out, which keeps the registered H-alpha and OIII frames.
2. Draw disjoint, interleaved subsets: an input of k frames and a target of the rest.
   Both are sigma-clipped, addscale-normalised means of the same sky, so the target is
   an unbiased (if noisy) estimate of the clean image the input should become.

Writes pairs/<session>/k<k>/{input,target,cover}.npy and a done.json listing them.
Runs in the astrolab image (Siril and the nodes are there).

    python -m ml.denoise.prep /cache/ml/denoise/manifest.json /cache/ml/denoise [ids...]
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import yaml
from astropy.io import fits

import nodes.basic  # noqa: F401  (registers the node kinds)
from nodes._seq_runner import drop_staged, stage_sequence
from nodes.basic import narrowband_extract as nbx
from nodes.basic.seq_register import quality_filters
from server.models import Ref, RunContext
from server.ports import PortType
from server.registry import lookup
from server.siril import SirilRuntime

log = logging.getLogger("prep")
TEMPLATES = {"duo": "stack_per_night_duo.yaml", "broadband": "stack_per_night.yaml"}
STOP_KINDS = {"seq_stack", "narrowband_pack"}
SIZES = (8, 16, 32, 64, 128, 256)
MAX_FRAMES = 400  # bounds disk: about 100 MB a registered frame, twice over mid-run
# astrolab stops its own jobs below 20% free on this disk (server/storage.py); stay well clear.
DISK_FLOOR_FRACTION = 0.20
DISK_MARGIN = 120e9
CLIP = 3.0
ROWS = 32  # rows per strip when stacking; bounds the n x C x ROWS x W working set


class NoStackRuntime(SirilRuntime):
    """Siril runtime for narrowband_extract that keeps the registered frames on disk.

    Skips the `stack` commands, and frames every frame on the reference's canvas: with
    -framing=max the split H-alpha and OIII frames come out at varying sizes with no WCS
    to place them by. The interpolation, and so the noise, is the same either way.
    """

    def run(self, commands, **kw):
        commands = [c.replace("-framing=max", "-framing=current") if c.startswith("seqapplyreg")
                    else c for c in commands if not c.startswith("stack ")]
        return super().run(commands, **kw)


def ctx_for(tmp: Path) -> RunContext:
    tmp.mkdir(parents=True, exist_ok=True)
    return RunContext(
        tmpdir=tmp,
        progress=lambda f, m: log.debug("%.2f %s", f, m),
        log=log,
        warn=lambda kind, msg, details=None: log.warning("%s: %s", kind, msg),
    )


def ref(path: Path, kind: PortType) -> Ref:
    return Ref(node_hash="ext", port="x", path=path, type=kind)


def register_frames(session: dict, darks: list[dict], work: Path) -> list[list[Path]]:
    """Run the template's per-night nodes; return registered frame paths per channel."""
    lights = work / "lights"
    lights.mkdir(parents=True)
    for i, f in enumerate(session["frames"]):
        (lights / f"{i:05d}_{Path(f).name}").symlink_to(f)

    tpl = yaml.safe_load((Path("/app/templates") / TEMPLATES[session["template"]]).read_text())
    outputs: dict[str, Ref] = {}
    for node in tpl["nodes"]:
        if not node.get("per_session") or node["kind"] in STOP_KINDS:
            continue
        cls = lookup(node["kind"])
        raw = dict(node.get("params") or {})
        if node["kind"] == "calibrate":
            raw["dark_bins"] = darks
        inputs: dict = {}
        for port, src in (node.get("inputs") or {}).items():
            inputs[port] = outputs[src]
        if node["kind"] == "convert_lights":
            inputs["lights"] = ref(lights, PortType.SEQUENCE_FITS)
        if node["kind"] == "calibrate":
            inputs["dark"] = [ref(Path(d["path"]), PortType.MASTER_FITS) for d in darks]
        params = cls.params_schema(**raw)
        out = work / node["id"]
        out.mkdir()
        t = time.time()
        if node["kind"] == "narrowband_extract":
            seq_in = inputs["sequence"].path
            wd = out / "_narrowband"
            wd.mkdir()
            staged = stage_sequence(seq_in, wd, params.input_basename, params.fitseq)
            res = nbx._run_shared(
                NoStackRuntime(), params.input_basename, wd, ctx_for(work / "tmp"),
                quality_filters(params.filter_fwhm, params.filter_round),
            )
            if res.returncode != 0:
                raise RuntimeError(f"narrowband registration failed:\n{res.stdout[-3000:]}")
            drop_staged(staged)
            drop_unreferenced(work, out)
            base = params.input_basename
            chans = [sorted(wd.glob(f"r_{c}_{base}_*.fit")) for c in ("Ha", "OIII")]
            log.info("%s: extract+register %.0fs", session["id"], time.time() - t)
            return chans
        res = cls().run(inputs=inputs, params=params, ctx=ctx_for(work / "tmp"), out_dir=out)
        outputs.update({f"{node['id']}.{k}": v for k, v in res.items()})
        log.info("%s: %s %.0fs", session["id"], node["id"], time.time() - t)
        drop_unreferenced(work, out)
        if node["kind"] == "seq_register":
            seq = res["sequence"].path
            return [sorted(p for p in seq.glob(f"r_{params.input_basename}_*.fit"))]
    raise RuntimeError("template has no registration step")


def drop_unreferenced(work: Path, newest: Path) -> None:
    """Delete earlier steps' outputs that the newest step's files do not link into.

    Disabled nodes pass frames through as symlinks, so a step's directory can only go
    once nothing downstream points at it. Keeps a long session's disk use to about
    two steps' worth instead of every intermediate.
    """
    live = {Path(os_path).resolve() for os_path in newest.rglob("*") if os_path.is_symlink()}
    for d in work.iterdir():
        if d in (newest, work / "lights", work / "tmp") or not d.is_dir():
            continue
        dr = d.resolve()
        if not any(dr in p.parents for p in live):
            shutil.rmtree(d, ignore_errors=True)


class Frames:
    """Registered frames on one canvas, read a strip at a time through memory maps.

    Siril writes a variable-size sequence: every frame is reprojected onto one sky
    projection (the same CRVAL and PC matrix), each on its own canvas, so a frame's place
    is just its CRPIX. Strips are cut from the area every frame covers.
    """

    def __init__(self, chans: list[list[Path]]) -> None:
        if len(chans) > 1:  # match H-alpha and OIII frames by index
            idx = [{p.name.rsplit("_", 1)[-1]: p for p in c} for c in chans]
            keys = sorted(set.intersection(*(set(i) for i in idx)))
            chans = [[i[k] for k in keys] for i in idx]
        heads = [fits.getheader(p) for p in chans[0]]
        if any("CRPIX1" in h for h in heads):
            # Plate-solved: one projection, frames placed by CRPIX.
            ref_pc = [heads[0].get(k) for k in ("PC1_1", "PC1_2", "CDELT1")]
            ok = [i for i, h in enumerate(heads)
                  if "CRPIX1" in h and all(abs((h.get(k) or 0) - (r or 0)) < 1e-7
                                           for k, r in zip(("PC1_1", "PC1_2", "CDELT1"),
                                                           ref_pc, strict=True))]
            why = "not on the shared projection"
        else:
            # Registered onto the reference frame's canvas: same size, no offsets.
            shapes = [(h["NAXIS1"], h["NAXIS2"]) for h in heads]
            common = max(set(shapes), key=shapes.count)
            ok = [i for i, sh in enumerate(shapes) if sh == common]
            why = "off the common canvas"
        if len(ok) < len(heads):
            log.warning("dropping %d of %d frames %s", len(heads) - len(ok), len(heads), why)
        if len(ok) < 2 * SIZES[0]:
            raise RuntimeError(f"only {len(ok)} usable registered frames")
        self.files = [[c[i] for c in chans] for i in ok]
        heads = [heads[i] for i in ok]
        c1 = max(h.get("CRPIX1", 0) for h in heads)
        c2 = max(h.get("CRPIX2", 0) for h in heads)
        self.dx = [round(c1 - h.get("CRPIX1", 0)) for h in heads]
        self.dy = [round(c2 - h.get("CRPIX2", 0)) for h in heads]
        self.x0 = max(self.dx)
        self.x1 = min(d + h["NAXIS1"] for d, h in zip(self.dx, heads, strict=True))
        self.y0 = max(self.dy)
        self.y1 = min(d + h["NAXIS2"] for d, h in zip(self.dy, heads, strict=True))
        if self.x1 - self.x0 < 256 or self.y1 - self.y0 < 256:
            raise RuntimeError(f"frames share too little area: {self.x1-self.x0}x{self.y1-self.y0}")
        self.hdus = [[fits.open(p, memmap=True) for p in f] for f in self.files]
        self.c = sum(1 if h[0].data.ndim == 2 else h[0].data.shape[0] for h in self.hdus[0])
        self.n = len(self.files)
        self.h, self.w = self.y1 - self.y0, self.x1 - self.x0

    def strip(self, i: int, r0: int, r1: int, step: int = 1) -> np.ndarray:
        """Frame i's rows r0:r1 of the shared area, (C, rows, W) float32."""
        ya, xa = self.y0 + r0 - self.dy[i], self.x0 - self.dx[i]
        planes = []
        for h in self.hdus[i]:
            d = h[0].data
            d = d[None] if d.ndim == 2 else d
            planes.append(d[:, ya:ya + (r1 - r0):step, xa:xa + self.w:step])
        return np.concatenate(planes).astype(np.float32)

    def close(self) -> None:
        for f in self.hdus:
            for h in f:
                h.close()


def addscale(fr: Frames) -> np.ndarray:
    """Per-frame, per-channel (scale, shift) mapping each frame onto the first."""
    stats = np.empty((fr.n, fr.c, 2), np.float32)
    for i in range(fr.n):
        v = fr.strip(i, 0, fr.h, step=6)
        for j in range(fr.c):
            x = v[j][v[j] != 0]
            med = np.median(x)
            stats[i, j] = med, 1.4826 * np.median(np.abs(x - med))
    ref_ = stats[0]
    scale = ref_[:, 1] / np.maximum(stats[:, :, 1], 1e-9)
    shift = ref_[:, 0] - stats[:, :, 0] * scale
    return np.stack([scale, shift], -1)  # x' = x*scale + shift


def draw_subsets(n: int, rng: np.random.Generator) -> list[tuple[int, np.ndarray]]:
    return [(k, rng.permutation(n)[:k]) for k in SIZES if k <= n // 2]


def build_pairs(fr: Frames, rng: np.random.Generator, out: Path) -> list[dict]:
    """Write each pair's input, target and coverage as .npy files under out."""
    n, c, h, w = fr.n, fr.c, fr.h, fr.w
    norm = addscale(fr)
    subsets = draw_subsets(n, rng)
    m = len(subsets)
    member = np.zeros((m, n), bool)
    for s, (_, idx) in enumerate(subsets):
        member[s, idx] = True
    a_sum = np.zeros((m, c, h, w), np.float32)
    a_cnt = np.zeros((m, c, h, w), np.uint16)
    tot_s = np.zeros((c, h, w), np.float32)
    tot_c = np.zeros((c, h, w), np.uint16)
    probe = np.sort(rng.permutation(n)[:64])
    for r0 in range(0, h, ROWS):
        r1 = min(r0 + ROWS, h)
        x = np.stack([fr.strip(i, r0, r1) for i in range(n)])
        valid = x != 0
        x = x * norm[:, :, 0, None, None] + norm[:, :, 1, None, None]
        # Sigma clip against the session's median, the same mask for every pair. A fixed
        # 64 frames estimate the median and spread well, at a fraction of the cost.
        xp, vp = x[probe], valid[probe]
        if vp.all():  # most strips: no gaps, and np.median is far faster than nanmedian
            med = np.median(xp, 0)
            sig = 1.4826 * np.median(np.abs(xp - med), 0)
        else:
            xp = np.where(vp, xp, np.nan)
            med = np.nanmedian(xp, 0)
            sig = 1.4826 * np.nanmedian(np.abs(xp - med), 0)
        del xp, vp
        keep = valid & (np.abs(x - med) <= CLIP * np.maximum(sig, 1e-9))
        x[~keep] = 0
        tot_s[:, r0:r1] = x.sum(0)
        tot_c[:, r0:r1] = keep.sum(0)
        for s in range(m):
            sel = member[s]
            a_sum[s, :, r0:r1] = x[sel].sum(0)
            a_cnt[s, :, r0:r1] = keep[sel].sum(0)
    pairs = []
    for s, (k, _) in enumerate(subsets):
        b_cnt = tot_c - a_cnt[s]
        a = a_sum[s] / np.maximum(a_cnt[s], 1)
        b = (tot_s - a_sum[s]) / np.maximum(b_cnt, 1)
        # Train only where the input has nearly all its frames: edges with partial
        # coverage are noisier than k says.
        cover = (a_cnt[s].min(0) >= 0.8 * k) & (b_cnt.min(0) >= 0.8 * (n - k))
        d = out / f"k{k:03d}"
        d.mkdir(parents=True, exist_ok=True)
        # float16 around the sky level: near the sky its rounding is far below the noise.
        off = np.array([np.median(b[j][cover]) for j in range(c)], np.float32)
        np.save(d / "input.npy", (a - off[:, None, None]).astype(np.float16))
        np.save(d / "target.npy", (b - off[:, None, None]).astype(np.float16))
        np.save(d / "cover.npy", cover)
        pairs.append({"dir": d.name, "k": k, "n_target": n - k, "offset": off.tolist(),
                      "cover": round(float(cover.mean()), 3)})
    return pairs


def wait_for_disk(root: Path) -> None:
    while True:
        du = shutil.disk_usage(root)
        if du.free > DISK_FLOOR_FRACTION * du.total + DISK_MARGIN:
            return
        log.info("waiting for disk: %.0f GB free", du.free / 1e9)
        time.sleep(120)


def prep(session: dict, darks: list[dict], root: Path) -> None:
    out = root / "pairs" / session["id"]
    if (out / "done.json").exists():
        log.info("%s: already done", session["id"])
        return
    wait_for_disk(root)
    work = root / "work" / session["id"]
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(out, ignore_errors=True)
    t = time.time()
    if len(session["frames"]) > MAX_FRAMES:  # evenly through the night
        pick = np.linspace(0, len(session["frames"]) - 1, MAX_FRAMES).round().astype(int)
        session = {**session, "frames": [session["frames"][i] for i in pick]}
    keep_work = os.environ.get("PREP_KEEP_WORK") == "1"
    fr = None
    try:
        fr = Frames(register_frames(session, darks, work))
        log.info("%s: %d registered frames, %d channels, shared area %dx%d",
                 session["id"], fr.n, fr.c, fr.w, fr.h)
        rng = np.random.default_rng(int(session["id"][1:]))
        pairs = build_pairs(fr, rng, out)
        meta = {**{k: v for k, v in session.items() if k != "frames"},
                "used_frames": len(session["frames"]), "registered": fr.n,
                "channels": fr.c, "size": [fr.h, fr.w], "pairs": pairs,
                "seconds": round(time.time() - t)}
        (out / "done.json").write_text(json.dumps(meta, indent=1))
        log.info("%s: %d pairs in %.0fs", session["id"], len(pairs), time.time() - t)
    finally:
        if fr is not None:
            fr.close()
        if not keep_work:
            shutil.rmtree(work, ignore_errors=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    manifest = json.loads(Path(sys.argv[1]).read_text())
    root = Path(sys.argv[2])
    root.mkdir(parents=True, exist_ok=True)
    want = set(sys.argv[3:])
    failed = []
    for s in manifest["sessions"]:
        if want and s["id"] not in want:
            continue
        try:
            prep(s, manifest["darks"], root)
        except Exception as e:  # keep going; one bad night should not stop the rest
            log.exception("%s failed", s["id"])
            failed.append((s["id"], str(e)[:200]))
    log.info("failed: %s", failed)


if __name__ == "__main__":
    main()
