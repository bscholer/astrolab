"""List the sessions to build denoise training pairs from.

Runs where the catalog is (the astrolab pod) and writes JSON that prep.py reads in the Job,
which has no catalog. One entry per capture folder: its usable light frames (archived
folders resolved to their NAS copy), the template it would stack with, and the split.

    python -m ml.denoise.manifest /cache/ml/denoise/manifest.json
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import defaultdict

DB = "file:/data/astrolab.sqlite?mode=ro"
# Whole targets kept out of training. M 33 goes entirely because its HaOIII and Astro
# sessions show the same field.
HOLDOUT = {"NGC 7380", "M 33"}
MIN_FRAMES = 80
DUO = {"HAOIII", "DUO", "DUAL"}


def main(out: str) -> None:
    c = sqlite3.connect(DB, uri=True)
    archived = dict(c.execute("select folder, nas_path from archived_folders"))
    folders: dict[str, dict] = {}
    files: dict[str, list[str]] = defaultdict(list)
    rows = c.execute(
        "select path, object, filter, exptime, gain from frames "
        "where image_type='LIGHT' and quality='ok' and camera='TELE' and exptime >= 10 "
        "order by date_obs"
    )
    for path, obj, filt, exp, gain in rows:
        if not obj:  # unnamed folders: unknown pointing, left out for now
            continue
        d = os.path.dirname(path)
        local = path
        if not os.path.exists(local):
            nas = archived.get(d) or next(
                (n + d[len(f):] for f, n in archived.items() if d.startswith(f + "/")), None
            )
            local = os.path.join(nas, os.path.basename(path)) if nas else None
            if not local or not os.path.exists(local):
                continue
        key = os.path.dirname(local)
        folders.setdefault(key, {"object": obj, "filter": filt, "exptime": exp, "gain": gain})
        files[key].append(local)

    # Exposure, gain and temperature from the catalog: the dark files carry none of them in
    # their headers, and calibrate takes them as dark_bins, as the job builder passes them.
    darks = [{"path": p, "exptime": e, "gain": g, "ccd_temp": t} for p, e, g, t in c.execute(
        "select path, exptime, gain, ccd_temp from masters where kind='dark' and camera='TELE'")
        if os.path.exists(p)]
    sessions = []
    for key, meta in folders.items():
        if len(files[key]) < MIN_FRAMES:
            continue
        duo = (meta["filter"] or "").replace("-", "").upper() in DUO
        sessions.append({
            "id": f"s{len(sessions):03d}",
            "folder": key,
            **meta,
            "template": "duo" if duo else "broadband",
            "split": "holdout" if meta["object"] in HOLDOUT else "train",
            "frames": files[key],
        })
    with open(out, "w") as f:
        json.dump({"darks": darks, "sessions": sessions}, f, indent=1)
    for s in sessions:
        print(s["id"], s["split"], s["template"], len(s["frames"]), s["object"], s["exptime"])


if __name__ == "__main__":
    main(sys.argv[1])
