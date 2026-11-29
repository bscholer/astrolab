"""Score a trained checkpoint on every held-out pair, at every depth.

Uses the run's last checkpoint by default: picking the best one by held-out score
would tune the report to the held-out sessions.

    python -m ml.denoise.eval_model /cache/ml/denoise v1 [last|best]
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import torch

from ml.denoise.model import UNet
from ml.denoise.train import evaluate, load_pairs


def main() -> None:
    root, run = Path(sys.argv[1]), sys.argv[2]
    which = sys.argv[3] if len(sys.argv) > 3 else "last"
    device = "cuda" if torch.cuda.is_available() else "cpu"
    net = UNet()
    net.load_state_dict(torch.load(root / "runs" / run / f"{which}.pt", map_location=device))
    net.to(device)
    hold = load_pairs(root, "holdout")
    ev = evaluate(net, hold, device)
    (root / "runs" / run / f"eval_{which}.json").write_text(json.dumps(ev, indent=1))
    groups = defaultdict(list)
    for r in ev["rows"]:
        groups[(r["object"], r["template"], r["k"])].append(r)
    for key, rows in sorted(groups.items()):
        g = np.median([r["gain"] for r in rows])
        gf = np.median([r["gain_faint"] for r in rows])
        print(f"{key[0]:>10} {key[1]:>9} k={key[2]:<4} gain {g:6.2f} faint {gf:6.2f}"
              f"  ({len(rows)} channels)")
    print(f"all: gain median {ev['gain_median']:.2f} faint {ev['gain_faint_median']:.2f}")


if __name__ == "__main__":
    main()
