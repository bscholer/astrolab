"""Build the scrubbed seed data for the public demo (astrolab-demo.benscholer.com).

Standard library only, so it can be piped into a running instance without installing
anything, and it only reads from that instance:

    kubectl -n astrolab exec -i deploy/astrolab -- python - < scripts/build_demo_seed.py > seed.tar

With no --targets it keeps the whole library. The tar holds `data/` (the catalog, target
pictures, a made-up horizon scan) and `cache/` (the finished images the projects point
at), ready to copy over the demo's /data and /cache. The report goes to stderr. Nothing
leaves this process except the tar.

Privacy: this keeps an allow-list, not a block-list. The settings table is rebuilt from
nothing (the real one has the site, the scope token, the horizon and sky-map scans), FITS
headers keep only the keys below, and finished images are re-encoded without metadata. The
report ends with a leak scan that looks for the real site's numbers and a few other
strings in everything it is about to write, and the build fails if it finds any.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import io
import json
import math
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

# The demo's made-up site: a rounded spot in the Bend, OR area, the same as the chart's.
DEMO_SITE = (44.06, -121.31, 1100.0)
DEMO_SCOPE_URL = "http://astrolab-demo-fakescope:9902"
DEMO_PANO_SCAN = "demo-yard"

HEADER_KEYS = {
    "BAYERPAT", "CAMERA", "DATE-OBS", "DEC", "DET-TEMP", "EXPTIME", "FILTER", "FOCALLEN",
    "GAIN", "INSTRUME", "NAXIS1", "NAXIS2", "OBJECT", "ORIGIN", "RA", "TELESCOP",
    "XBINNING", "XPIXSZ", "YBINNING", "YPIXSZ",
}  # fmt: skip
# Settings written into the seed. Everything else is dropped.
CACHE_MAX_BYTES = 2 * 1024**3


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def q(n: int) -> str:
    return ",".join("?" * n)


def pick(conn: sqlite3.Connection, sql: str, args=()) -> list:
    return [r[0] for r in conn.execute(sql, args)]


def delete_not_in(conn, table: str, col: str, keep: list) -> None:
    """Delete rows of `table` whose `col` is not among `keep`, however many there are."""
    conn.execute("create temp table if not exists _keep(v)")
    conn.execute("delete from _keep")
    conn.executemany("insert into _keep values (?)", [(k,) for k in keep])
    conn.execute(f'delete from "{table}" where "{col}" not in (select v from _keep)')


def has_finished_image(conn: sqlite3.Connection, project_id: str) -> bool:
    """Whether the project's current version has a finished picture on disk."""
    row = conn.execute(
        "select j.outputs_json from projects p "
        "join project_history h on h.project_id = p.id and h.seq = p.current_seq "
        "join jobs j on j.id = h.job_id where p.id = ?",
        (project_id,),
    ).fetchone()
    try:
        path = json.loads(row[0] or "{}").get("image", {}).get("path") if row else None
    except ValueError:
        return False
    return bool(path) and path.startswith("/cache/") and os.path.isfile(path)


def build(src_path: str, targets: list[str], extra_projects: list[str]) -> tuple[str, dict]:
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    real_site = {
        r[0]: r[1]
        for r in src.execute(
            "select key,value_json from settings where key in "
            "('site_latitude','site_longitude','scope_service_token','capture_root')"
        )
    }
    tmp = tempfile.mkdtemp(prefix="demo-seed-")
    path = os.path.join(tmp, "astrolab.sqlite")
    dst = sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.execute("pragma journal_mode=delete")
    counts: dict[str, list[int]] = {}

    def before(*tables):
        for t in tables:
            counts[t] = [dst.execute(f'select count(*) from "{t}"').fetchone()[0], 0]

    all_tables = pick(dst, "select name from sqlite_master where type='table'")
    before(*all_tables)

    # Targets by name; projects by name prefix (the Veil is also a "C 34" project).
    names = targets + extra_projects
    projects = dst.execute("select id,name from projects").fetchall()
    if targets:
        target_ids = pick(dst, f"select id from targets where name in ({q(len(targets))})", targets)
        project_ids = [
            pid
            for pid, name in projects
            if any(name == n or name.startswith(n + " (") for n in names)
        ]
    else:
        target_ids = pick(dst, "select id from targets")
        project_ids = [pid for pid, _ in projects]
    project_ids = [pid for pid in project_ids if has_finished_image(dst, pid)]
    session_ids = pick(
        dst, f"select id from sessions where target_id in ({q(len(target_ids))})", target_ids
    )
    # Projects also list their sessions; keep any session a kept project uses.
    for (raw,) in dst.execute(
        f"select source_session_ids from projects where id in ({q(len(project_ids))})",
        project_ids,
    ):
        for s in json.loads(raw or "[]"):
            with contextlib.suppress(ValueError):
                session_ids.append(int(s))
    session_ids = sorted(set(session_ids))
    session_targets = pick(
        dst, f"select target_id from sessions where id in ({q(len(session_ids))})", session_ids
    )
    all_target_ids = sorted({t for t in [*target_ids, *session_targets] if t is not None})

    delete_not_in(dst, "targets", "id", all_target_ids)
    delete_not_in(dst, "sessions", "id", session_ids)
    for t in ("session_frames", "session_verdicts", "calibration_matches"):
        delete_not_in(dst, t, "session_id", session_ids)
    frame_ids = pick(dst, "select frame_id from session_frames")
    delete_not_in(dst, "frames", "id", frame_ids)
    delete_not_in(dst, "projects", "id", project_ids)
    delete_not_in(dst, "project_history", "project_id", project_ids)
    job_ids = pick(dst, "select job_id from project_history where job_id is not null")
    delete_not_in(dst, "jobs", "id", job_ids)
    delete_not_in(dst, "job_events", "job_id", job_ids)
    delete_not_in(dst, "target_masters", "project_id", project_ids)
    delete_not_in(dst, "target_images", "project_id", project_ids)
    master_ids = {
        m for m in pick(dst, "select master_id from calibration_matches") if m is not None
    }
    delete_not_in(dst, "masters", "id", sorted(master_ids))

    # FITS headers: keep only the allow-listed keys.
    rows = dst.execute("select id,fits_headers from frames").fetchall()
    for fid, raw in rows:
        if not raw:
            continue
        try:
            kept = {k: v for k, v in json.loads(raw).items() if k in HEADER_KEYS}
        except ValueError:
            kept = {}
        dst.execute("update frames set fits_headers=? where id=?", (json.dumps(kept), fid))

    # Settings: rebuilt from nothing.
    dst.execute("delete from settings")
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    for k, v in {
        "site_latitude": DEMO_SITE[0],
        "site_longitude": DEMO_SITE[1],
        "site_elevation_m": DEMO_SITE[2],
        "scope_service_url": DEMO_SCOPE_URL,
        "cache_root": "/cache",
        "cache_max_bytes": CACHE_MAX_BYTES,
        "scope_skymap": fake_skymap(fake_horizon()),
    }.items():
        dst.execute("insert into settings values (?,?,?)", (k, json.dumps(v), now))

    dst.commit()
    for t in all_tables:
        if t in counts:
            counts[t][1] = dst.execute(f'select count(*) from "{t}"').fetchone()[0]
    dst.execute("vacuum")
    dst.close()
    return path, {"counts": counts, "real_site": real_site, "projects": len(project_ids)}


def final_images(db_path: str) -> dict[str, str]:
    """Each kept job's finished picture that still exists: {cache path: job id}."""
    conn = sqlite3.connect(db_path)
    found: dict[str, str] = {}
    for jid, out in conn.execute("select id,outputs_json from jobs"):
        try:
            p = json.loads(out or "{}").get("image", {}).get("path")
        except ValueError:
            continue
        if p and p.startswith("/cache/") and os.path.isfile(p):
            found[p] = jid
    conn.close()
    return found


def fake_horizon() -> dict:
    """A made-up yard: a tree line to the north, a house to the east, a low ridge west."""
    alt = []
    for az in range(360):
        a = 8.0 + 4.0 * math.sin(math.radians(az * 3)) + 2.0 * math.sin(math.radians(az * 11))
        if az >= 330 or az <= 40:
            a += 14.0 + 6.0 * math.sin(math.radians(az * 17)) ** 2
        if 75 <= az <= 115:
            a = max(a, 28.0 - abs(az - 95) * 0.2)
        if 240 <= az <= 290:
            a += 6.0 * math.sin(math.radians((az - 240) * 3.6))
        alt.append(round(max(a, 2.0), 2))
    return {"step_deg": 1.0, "alt": alt, "compass": True, "scan": DEMO_PANO_SCAN}


def pano_files() -> list[tuple[str, bytes]]:
    """A scan folder that /api/scope/horizon reads, with no pictures of a real yard."""
    root = f"data/pano/{DEMO_PANO_SCAN}"
    horizon = fake_horizon()
    width = 2880
    result = {
        "tiles": 0, "used": 0, "compass": True, "alt_top": 90.0, "alt_bottom": -30.0,
        "width": width, "height": int(120 * width / 360),
    }  # fmt: skip
    files = [
        (f"{root}/manifest.json", json.dumps({"tiles": []}).encode()),
        (f"{root}/pano.json", json.dumps(result).encode()),
        (f"{root}/horizon.json", json.dumps(horizon).encode()),
    ]
    jpeg = fake_pano_jpeg(horizon, width)
    mask = fake_sky_mask(horizon)
    return (
        files
        + ([(f"{root}/pano.jpg", jpeg)] if jpeg else [])
        + ([(f"{root}/sky_auto.png", mask)] if mask else [])
    )


FINISH_KINDS = {
    "channel_map", "color_balance", "auto_bp_shift", "stretch",
    "starnet_extract", "starnet_replace", "starnet_recombine", "save_image",
}  # fmt: skip
PREVIEW_EDGE = 1024
STEP_PORTS = ("image", "starless", "stars", "ha", "oiii", "sii", "r", "g", "b", "l")
WCS_KEYS = {
    "CTYPE1", "CTYPE2", "CRVAL1", "CRVAL2", "CUNIT1", "CUNIT2", "EQUINOX", "RADESYS",
    "LONPOLE", "LATPOLE", "PC1_1", "PC1_2", "PC2_1", "PC2_2", "CROTA1", "CROTA2",
}  # fmt: skip
WCS_PER_PIXEL = ("CD1_1", "CD1_2", "CD2_1", "CD2_2", "CDELT1", "CDELT2")


def finishing_base(conn: sqlite3.Connection, project_id: str) -> tuple[str, str] | None:
    """(node hash, port) of the image the editor's quick preview starts from."""
    row = conn.execute(
        "select p.template_json, j.node_hashes_json from projects p "
        "join project_history h on h.project_id = p.id and h.seq = p.current_seq "
        "join jobs j on j.id = h.job_id where p.id = ?",
        (project_id,),
    ).fetchone()
    if not row:
        return None
    try:
        nodes = json.loads(row[0])["nodes"]
        hashes = json.loads(row[1] or "{}")
        i = len(nodes)
        while i > 0 and nodes[i - 1]["kind"] in FINISH_KINDS:
            i -= 1
        node_id, port = nodes[i]["inputs"]["image"].split(".", 1)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    return (hashes[node_id], port) if hashes.get(node_id) and i > 0 else None


def small_fits(path: str) -> bytes | None:
    """The FITS as a block-mean copy near PREVIEW_EDGE px, with only allow-listed header keys."""
    try:
        import numpy as np  # type: ignore[import-not-found]
        from astropy.io import fits  # type: ignore[import-not-found]
    except ImportError:
        return None
    with fits.open(path, memmap=False) as hdul:
        data = np.nan_to_num(np.asarray(hdul[0].data, dtype=np.float32))
        header = hdul[0].header
        keys = (HEADER_KEYS | WCS_KEYS | {"ROWORDER"}) - {"NAXIS1", "NAXIS2"}
        keep = {k: header[k] for k in keys if k in header}
        solved = {k: header[k] for k in (*WCS_PER_PIXEL, "CRPIX1", "CRPIX2") if k in header}
    planes = data if data.ndim == 3 else data[None]
    f = max(1, math.ceil(max(planes.shape[1:]) / PREVIEW_EDGE))
    for k, v in solved.items():
        keep[k] = (v - 0.5) / f + 0.5 if k.startswith("CRPIX") else v * f
    h, w = planes.shape[1] // f * f, planes.shape[2] // f * f
    small = planes[:, :h, :w].reshape(planes.shape[0], h // f, f, w // f, f).mean(axis=(2, 4))
    out = io.BytesIO()
    fits.PrimaryHDU(small.astype(np.float32) if data.ndim == 3 else small[0], fits.Header(keep)
                    ).writeto(out)  # fmt: skip
    return out.getvalue()


def crop_source(template_json: str) -> tuple[str, str] | None:
    """(node id, port) feeding the crop step, whose picture the crop editor frames."""
    try:
        for node in json.loads(template_json)["nodes"]:
            if node["kind"] == "crop":
                node_id, port = node["inputs"]["image"].split(".", 1)
                return node_id, port
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def fetch_preview(node_hash: str, port: str) -> bytes | None:
    """The 512 px preview the running app draws for a node output (it caches it too)."""
    url = f"http://127.0.0.1:8000/api/preview/{node_hash}/{urllib.parse.quote(port)}?fmt=png"
    try:
        with urllib.request.urlopen(url, timeout=300) as r:
            data = r.read()
        if too_dark(data):
            with urllib.request.urlopen(url + "&force_stretch=1", timeout=300) as r:
                data = r.read()
        return data
    except OSError:
        return None


def too_dark(png: bytes) -> bool:
    """A step's preview that came out black because its linear data was not stretched."""
    try:
        from PIL import Image, ImageStat  # type: ignore[import-not-found]

        return ImageStat.Stat(Image.open(io.BytesIO(png)).convert("L")).mean[0] < 6
    except (ImportError, OSError):
        return False


def final_png(outputs_json: str | None) -> str | None:
    try:
        path = json.loads(outputs_json or "{}")["image"]["path"]
    except (ValueError, KeyError, TypeError):
        return None
    return path if path.startswith("/cache/") and os.path.isfile(path) else None


def linearized_fits(png_path: str, gamma: float = 2.0) -> bytes | None:
    """A stand-in for a finishing base the cache dropped: the final picture, made dark again,
    which the finishing steps stretch back to something close to it."""
    try:
        import numpy as np  # type: ignore[import-not-found]
        from astropy.io import fits  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    img = Image.open(png_path).convert("RGB")
    img.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE))
    data = np.transpose((np.asarray(img, dtype=np.float32) / 255) ** gamma, (2, 0, 1))
    out = io.BytesIO()
    fits.PrimaryHDU(data).writeto(out)
    return out.getvalue()


def thumb_png(png_path: str, edge: int = 512) -> bytes | None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    img = Image.open(png_path).convert("RGB")
    img.thumbnail((edge, edge))
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def shown_step(name: str) -> bool:
    """The steps the pipeline view draws a tile for: all but the per-night copies of the early
    steps. The per-night stacks and channel splits (stack@54, extract@19) have tiles too."""
    return "@" not in name or name.split("@")[0].startswith(("stack", "extract", "pack"))


def node_entries(db_path: str) -> list[tuple[str, bytes]]:
    """Cache entries for each kept project's steps, so the pipeline tiles, the crop editor and
    the palette tiles draw in the demo. Most steps carry only their preview as a PNG; the
    crop's input and the finishing base carry a small FITS the editor works from."""
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "select p.id, p.template_json, j.node_hashes_json, j.outputs_json from projects p "
        "join project_history h on h.project_id = p.id and h.seq = p.current_seq "
        "join jobs j on j.id = h.job_id"
    ).fetchall()
    fits_ports: dict[str, set[str]] = {}
    stand_in: dict[str, str] = {}
    nodes: dict[str, str] = {}
    synth: list[tuple[str, str, str, bytes]] = []  # (hash, port, kind, data) for dropped steps
    for pid, template_json, hashes_json, outputs_json in rows:
        hashes = json.loads(hashes_json or "{}")
        final = final_png(outputs_json)
        gone = {
            h
            for name, h in hashes.items()
            if shown_step(name) and h and not os.path.isfile(f"/cache/{h}/_outputs.json")
        }
        done_here: set[str] = set()
        base = finishing_base(conn, pid)
        crop = crop_source(template_json)
        crop_hash = hashes.get(crop[0]) if crop else None
        wanted = [(base[0], base[1])] if base else []
        wanted += [(crop_hash, crop[1])] if crop and crop_hash else []
        crop_drawn = hashes.get("crop") and hashes["crop"] not in gone
        for h, port in wanted:
            if h in gone and final and not (h == crop_hash and crop_drawn):
                data = linearized_fits(final)
                if data:
                    synth.append((h, port, "fits", data))
                    done_here.add(h)
        thumb = thumb_png(final) if final else None
        for h in gone - done_here - {crop_hash if crop_drawn else None}:
            if thumb:
                synth += [(h, port, "png", thumb) for port in STEP_PORTS]
                done_here.add(h)
        for name, h in hashes.items():
            if shown_step(name) and h:
                nodes[h] = name
        if base and base[0] not in gone:
            fits_ports.setdefault(base[0], set()).add(base[1])
        if crop and crop_hash:
            if crop_hash in gone and hashes.get("crop") and hashes["crop"] not in gone:
                stand_in[crop_hash] = hashes["crop"]
            if crop_hash not in done_here:
                fits_ports.setdefault(crop_hash, set()).add(crop[1])
    conn.close()

    jobs: list[tuple[str, str, dict, str]] = []
    for h in {*nodes, *stand_in}:
        source = stand_in.get(h, h)  # a step the cache dropped is drawn from the crop's output
        try:
            with open(f"/cache/{source}/_outputs.json") as f:
                manifest = json.load(f)
        except (OSError, ValueError):
            continue
        for port, spec in manifest.items():
            jobs.append((h, port, spec, source))

    def work(job):
        h, port, spec, source = job
        if port in fits_ports.get(h, ()):
            try:
                return job, small_fits(os.path.join("/cache", source, spec["path"])), "fits"
            except (OSError, KeyError, ValueError):
                return job, None, "fits"
        return job, fetch_preview(source, port), "png"

    done = []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for i, result in enumerate(pool.map(work, jobs), 1):
            done.append(result)
            if i % 20 == 0:
                log(f"   step previews {i}/{len(jobs)}")  # also keeps the exec stream busy
    for h, port, kind, data in synth:
        done.append(((h, port, {"path": "", "type": "image/png"}, h), data, kind))
    files: list[tuple[str, bytes]] = []
    manifests: dict[str, dict] = {}
    for (h, port, spec, _), data, kind in done:
        if not data:
            continue
        kept = manifests.get(h, {}).get(port)
        if kept and kept["path"].endswith(".fits") and kind == "png":
            continue  # two projects share this step, and one of them needs the FITS
        name = f"{port}.{'fits' if kind == 'fits' else 'png'}"  # the app finds files by port name
        manifests.setdefault(h, {})[port] = {
            **spec,
            "path": name,
            "type": "image/png" if kind == "png" else spec.get("type", "image/fits"),
            "display_ready": False,
        }
        files.append((f"cache/{h}/{name}", data))
    for h, manifest in manifests.items():
        files += [
            (f"cache/{h}/_done", b""),
            (f"cache/{h}/_outputs.json", json.dumps(manifest).encode()),
        ]
    return files


def fake_skymap(horizon: dict) -> dict:
    """What a few weeks of nights would have taught the scheduler about the made-up yard."""
    nights = [f"2026-11-{d:02d}" for d in (3, 6, 9, 12, 15, 19)]
    cells: dict[str, dict] = {}
    for alt in range(0, 90, 5):
        for az in range(0, 360, 5):
            edge = horizon["alt"][az + 2]
            if alt >= edge + 5:
                good = 10 + (alt + az) % 9
                cells[f"{alt}/{az}"] = {"good": good, "failed": 1, "nights": nights[:4]}
            elif alt + 5 <= edge:
                cells[f"{alt}/{az}"] = {"good": 0, "failed": 14 + az % 7, "nights": nights}
            elif (alt + az) % 3:
                cells[f"{alt}/{az}"] = {"good": 2, "failed": 3, "nights": nights[:2]}
    return cells


def fake_sky_mask(horizon: dict) -> bytes | None:
    """The sky test's result for the drawn panorama: sky above the horizon, ground below."""
    try:
        from PIL import Image, ImageDraw  # type: ignore[import-not-found]
    except ImportError:
        return None
    w, h = 2048, 1024
    img = Image.new("L", (w, h), 128)
    draw = ImageDraw.Draw(img)
    bottom = int(120 / 180 * h)
    for x in range(w):
        top = int((90 - horizon["alt"][int(x / w * 360) % 360]) / 180 * h)
        draw.line([(x, 0), (x, top - 1)], fill=255)
        draw.line([(x, top), (x, bottom)], fill=0)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def fake_wide_jpeg(horizon: dict) -> bytes | None:
    """A drawn wide-camera view: night sky, a faint Milky Way, stars and the yard skyline."""
    try:
        import random

        import numpy as np  # type: ignore[import-not-found]
        from PIL import Image, ImageFilter  # type: ignore[import-not-found]
    except ImportError:
        return None
    w, h, az0, fov, alt_c = 1280, 720, 150.0, 45.0, 18.0
    fov_v = fov * h / w
    rng = np.random.default_rng(3)
    alt = alt_c + (0.5 - (np.arange(h) + 0.5) / h) * fov_v
    base = np.stack(
        [8 + 22 * np.exp(-alt / 14), 11 + 26 * np.exp(-alt / 14), 26 + 44 * np.exp(-alt / 16)], -1
    )
    img = np.repeat(base[:, None, :], w, axis=1)
    yy, xx = np.mgrid[0:h, 0:w]
    band = np.exp(-((((xx - w * 0.55) * 0.5 + (yy - h * 0.35) * 0.87) / 150.0) ** 2))
    noise = Image.fromarray((rng.random((h // 8, w // 8)) * 255).astype(np.uint8))
    noise = (
        np.asarray(
            noise.resize((w, h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(6)),
            dtype=np.float32,
        )
        / 255
    )
    img += (band * (0.35 + noise))[..., None] * np.array([34, 36, 40.0])
    pic = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8))
    px = pic.load()
    star = random.Random(5)
    for _ in range(2200):
        x, y = star.randrange(w), star.randrange(h)
        v = int(70 + 185 * star.random() ** 5)
        px[x, y] = (v, v, min(255, v + 12))
        if v > 190:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                if 0 <= x + dx < w and 0 <= y + dy < h:
                    px[x + dx, y + dy] = (v // 2, v // 2, v // 2 + 8)
    for x in range(w):
        az = (az0 + (x / w - 0.5) * fov) % 360
        i, f = int(az), az % 1
        a = horizon["alt"][i] * (1 - f) + horizon["alt"][(i + 1) % 360] * f
        top = max(0, int((0.5 - (a - alt_c) / fov_v) * h))
        for y in range(top, h):
            px[x, y] = (7, 8, 10)
    out = io.BytesIO()
    pic.save(out, format="JPEG", quality=88)
    return out.getvalue()


def showcase_files(db_path: str) -> list[tuple[str, bytes]]:
    """The scope page's pictures: the Veil stack, a close-up of it for the tele, a wide sky."""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return []
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "select j.outputs_json from projects p "
        "join project_history h on h.project_id = p.id and h.seq = p.current_seq "
        "join jobs j on j.id = h.job_id where p.name like 'NGC 6960%' order by p.name"
    ).fetchone()
    conn.close()
    files: list[tuple[str, bytes]] = []
    try:
        path = json.loads(row[0] or "{}")["image"]["path"] if row else None
        if path and os.path.isfile(path):
            img = Image.open(path).convert("RGB")
            img.thumbnail((1800, 1800))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88)
            files.append(("data/showcase/stack.jpg", buf.getvalue()))
            cw = int(img.width * 0.5)
            ch = min(img.height, int(cw * 9 / 16))
            left, top = (img.width - cw) // 2, (img.height - ch) // 2
            tele = img.crop((left, top, left + cw, top + ch)).resize((1280, 720), Image.LANCZOS)
            buf = io.BytesIO()
            tele.save(buf, format="JPEG", quality=88)
            files.append(("data/showcase/tele.jpg", buf.getvalue()))
    except (ValueError, KeyError, TypeError, OSError):
        pass
    wide = fake_wide_jpeg(fake_horizon())
    if wide:
        files.append(("data/showcase/wide.jpg", wide))
    return files


def fake_pano_jpeg(horizon: dict, width: int = 2880) -> bytes | None:
    """A drawn night panorama of the made-up yard, equirectangular, 90 to -30 degrees."""
    try:
        import random

        from PIL import Image, ImageDraw  # type: ignore[import-not-found]
    except ImportError:
        return None
    ppd = width / 360
    height = int(120 * ppd)
    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / (90 * ppd)
        c = (int(6 + 30 * t**2), int(10 + 38 * t**2), int(26 + 52 * t**1.5))
        draw.line([(0, y), (width, y)], fill=c if t <= 1 else (6, 7, 10))
    rng = random.Random(7)
    for _ in range(900):
        x, y = rng.randrange(width), rng.randrange(int(80 * ppd))
        v = rng.randrange(120, 255)
        draw.point((x, y), fill=(v, v, v))
    for x in range(width):
        alt = horizon["alt"][int(x / ppd) % 360]
        top = int((90 - alt) * ppd)
        draw.line([(x, top), (x, height)], fill=(8, 9, 11))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85)
    return out.getvalue()


def cache_markers(image_path: str) -> list[tuple[str, bytes]]:
    """The files that make a cache entry count as committed (see server/cache.py)."""
    entry = os.path.dirname(image_path)
    display_ready = False
    try:
        with open(os.path.join(entry, "_outputs.json")) as f:
            display_ready = bool(json.load(f)["image"]["display_ready"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    manifest = {"image": {"path": "image.png", "type": "image/png", "display_ready": display_ready}}
    root = entry.lstrip("/")
    return [(f"{root}/_done", b""), (f"{root}/_outputs.json", json.dumps(manifest).encode())]


def reencode(path: str) -> bytes:
    """The PNG without its metadata chunks. Falls back to the raw bytes if Pillow is missing."""
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        with open(path, "rb") as f:
            return f.read()
    img = Image.open(path)
    img.load()
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=False)
    return out.getvalue()


def needles(real: dict) -> list[str]:
    """Strings that must not appear anywhere in the output. Never printed."""
    found = ["SITELAT", "SITELONG", "OBSERVER", "192.168.", "bscholer", "benscholer", "@gmail"]
    for key in ("site_latitude", "site_longitude"):
        try:
            v = float(json.loads(real[key]))
        except (KeyError, ValueError, TypeError):
            continue
        s = f"{abs(v):.4f}"
        found += [s, s[:-1], f"{abs(v):.3f}"]  # the full value and its roundings
    token = real.get("scope_service_token")
    if token:
        try:
            t = json.loads(token)
            if isinstance(t, str) and len(t) >= 8:
                found.append(t)
        except ValueError:
            pass
    return [n for n in found if n]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", default="", help="comma-separated target names (default: all)")
    ap.add_argument("--also-projects", default="", help="more project names to keep")
    ap.add_argument("--db", default="/data/astrolab.sqlite")
    ap.add_argument("--target-images", default="/data/target_images")
    ap.add_argument("--max-image-mb", type=int, default=60)
    args = ap.parse_args()
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    extra = [t.strip() for t in args.also_projects.split(",") if t.strip()]

    db_path, info = build(args.db, targets, extra)
    images = final_images(db_path)
    log("== rows kept (before -> after)")
    for t, (b, a) in sorted(info["counts"].items()):
        log(f"   {t:22} {b:>8} -> {a}")
    log(f"== projects kept: {info['projects']}; finished images found: {len(images)}")

    ns = needles(info["real_site"])
    leaks: dict[str, int] = {}

    # A rounded coordinate such as 44.015 also turns up in timestamps ("...T16:23:44.015616"),
    # so a match right after "hh:mm:" is the seconds field, not a place.
    patterns = [re.compile(rb"(?<!\d\d:\d\d:)" + re.escape(n.encode())) for n in ns]

    def scan(label: str, blob: bytes) -> None:
        for i, pat in enumerate(patterns):
            c = len(pat.findall(blob))
            if c:
                leaks[f"{label} <- needle #{i}"] = c

    with open(db_path, "rb") as f:
        db_bytes = f.read()
    scan("astrolab.sqlite", db_bytes)

    buf = tarfile.open(fileobj=sys.stdout.buffer, mode="w|")  # noqa: SIM115 (closed below)

    def add(name: str, data: bytes) -> None:
        ti = tarfile.TarInfo(name)
        ti.size = len(data)
        ti.mtime = int(time.time())
        buf.addfile(ti, io.BytesIO(data))

    total = 0
    pending: list[tuple[str, bytes]] = [("data/astrolab.sqlite", db_bytes)]
    for path, jid in sorted(images.items()):
        if os.path.getsize(path) > args.max_image_mb * 1024**2:
            log(f"   skipped (over {args.max_image_mb} MB): {path[:20]}... job {jid[:8]}")
            continue
        data = reencode(path)
        scan(path, data)
        pending.append((path.lstrip("/"), data))
        pending.extend(cache_markers(path))
        total += len(data)
        log(f"   image {len(data) / 1048576:6.1f} MB  {path[:20]}...")
    ti_dir = args.target_images
    if os.path.isdir(ti_dir):
        for fn in sorted(os.listdir(ti_dir)):
            p = os.path.join(ti_dir, fn)
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    data = f.read()
                scan(p, data)
                pending.append((f"data/target_images/{fn}", data))
    extra_files = [*pano_files(), *node_entries(db_path), *showcase_files(db_path)]
    for name, data in extra_files:
        scan(name, data)
        pending.append((name, data))
    tar_mb = sum(len(d) for _, d in pending) / 1048576
    log(f"== images: {total / 1048576:.0f} MB; tar total ~{tar_mb:.0f} MB")

    if leaks:
        log("== LEAK SCAN FAILED (needles are not printed):")
        for k, c in leaks.items():
            log(f"   {k}: {c} match(es)")
        return 2
    log(f"== leak scan: {len(ns)} needles, 0 matches in {len(pending)} files")
    for name, data in pending:
        add(name, data)
    buf.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
