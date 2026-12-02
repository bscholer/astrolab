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
    return files + ([(f"{root}/pano.jpg", jpeg)] if jpeg else [])


FINISH_KINDS = {
    "channel_map", "color_balance", "auto_bp_shift", "stretch",
    "starnet_extract", "starnet_replace", "starnet_recombine", "save_image",
}  # fmt: skip
PREVIEW_EDGE = 1024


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
        keep = {
            k: hdul[0].header[k]
            for k in (HEADER_KEYS | {"ROWORDER"}) - {"NAXIS1", "NAXIS2"}
            if k in hdul[0].header
        }
    planes = data if data.ndim == 3 else data[None]
    f = max(1, math.ceil(max(planes.shape[1:]) / PREVIEW_EDGE))
    h, w = planes.shape[1] // f * f, planes.shape[2] // f * f
    small = planes[:, :h, :w].reshape(planes.shape[0], h // f, f, w // f, f).mean(axis=(2, 4))
    out = io.BytesIO()
    fits.PrimaryHDU(small.astype(np.float32) if data.ndim == 3 else small[0], fits.Header(keep)
                    ).writeto(out)  # fmt: skip
    return out.getvalue()


def preview_bases(db_path: str) -> list[tuple[str, bytes]]:
    """Cache entries the editor's quick preview reads, so the palette tiles render in the demo."""
    conn = sqlite3.connect(db_path)
    files: list[tuple[str, bytes]] = []
    for (pid,) in conn.execute("select id from projects").fetchall():
        base = finishing_base(conn, pid)
        if base is None:
            continue
        node_hash, port = base
        entry = f"/cache/{node_hash}"
        try:
            with open(f"{entry}/_outputs.json") as f:
                spec = json.load(f)[port]
            data = small_fits(os.path.join(entry, spec["path"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if data is None:
            continue
        manifest = {port: {**spec, "path": "base.fits"}}
        root = entry.lstrip("/")
        files += [
            (f"{root}/_done", b""),
            (f"{root}/_outputs.json", json.dumps(manifest).encode()),
            (f"{root}/base.fits", data),
        ]
    conn.close()
    return files


def tree_files(root: str, prefix: str) -> list[tuple[str, bytes]]:
    """Every file under `root`, as seed paths under `prefix`."""
    out: list[tuple[str, bytes]] = []
    for here, _, names in os.walk(root):
        for n in sorted(names):
            p = os.path.join(here, n)
            with open(p, "rb") as f:
                out.append((f"{prefix}/{os.path.relpath(p, root)}", f.read()))
    return out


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
    ap.add_argument("--home", default="/data", help="folder holding sky_thumbs and sky_hips")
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
    extra_files = [*pano_files(), *preview_bases(db_path)]
    for sub in ("sky_thumbs", "sky_hips"):
        if os.path.isdir(os.path.join(args.home, sub)):
            extra_files += tree_files(os.path.join(args.home, sub), f"data/{sub}")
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
