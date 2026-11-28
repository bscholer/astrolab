#!/usr/bin/env bash
# astrolab container entrypoint.
#
# Responsibilities:
#   1. Ensure /data subdirs exist and are writable.
#   2. Optionally fetch StarNet++ v2 if ASTROLAB_ENABLE_STARNET=1 and the
#      binary is not already present. Failure is non-fatal; the app starts
#      regardless, and star-removal nodes will surface a clear error if used.
#   3. Start the job worker in the background.
#   4. exec into uvicorn (or whatever CMD was passed).

set -euo pipefail

step() { printf '\033[1;36m▸ %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m✓ %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m! %s\033[0m\n' "$*"; }
err()  { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# 1. Runtime directories under /data
# ---------------------------------------------------------------------------
step "ensuring /data layout"
mkdir -p /data/cache /data/projects /data/tools
ok "/data ready"

# ---------------------------------------------------------------------------
# 2. Optional StarNet++ download
# ---------------------------------------------------------------------------
STARNET_BIN="${ASTROLAB_STARNET_BIN:-/data/tools/starnet/starnet++}"
STARNET_DIR="$(dirname "$STARNET_BIN")"
# StarNet2 (2.x). The old StarNet++ v2 zip under wp-content/uploads is gone
# (502); this is the current download. The package unpacks into one folder.
STARNET_ZIP_URL="${ASTROLAB_STARNET_URL:-https://download.starnetastro.com/starnet2_linux_2.6.2-0241_ORT_x64_cli.zip}"
STARNET2_BIN="$STARNET_DIR/starnet2"

if [[ "${ASTROLAB_ENABLE_STARNET:-0}" == "1" ]]; then
    if [[ -x "$STARNET_BIN" || -x "$STARNET2_BIN" ]]; then
        ok "StarNet already present in $STARNET_DIR"
    else
        step "downloading StarNet++ v2 (ASTROLAB_ENABLE_STARNET=1)"
        mkdir -p "$STARNET_DIR"
        tmpzip="$(mktemp /tmp/starnet.XXXXXX.zip)"
        if curl -fL --progress-bar -o "$tmpzip" "$STARNET_ZIP_URL"; then
            unzip -q -o "$tmpzip" -d "$STARNET_DIR"
            rm -f "$tmpzip"
            # The package nests under one folder; flatten it. The binary, its
            # weights and lib/ have to stay together.
            nested="$(find "$STARNET_DIR" -mindepth 1 -maxdepth 1 -type d ! -name lib | head -n 1)"
            if [[ -n "$nested" && ! -e "$STARNET_DIR/starnet2" && ! -e "$STARNET_DIR/starnet++" ]]; then
                cp -a "$nested/." "$STARNET_DIR/" && rm -rf "$nested"
            fi
            chmod +x "$STARNET_BIN" "$STARNET2_BIN" 2>/dev/null || true
            if [[ -x "$STARNET_BIN" || -x "$STARNET2_BIN" ]]; then
                ok "StarNet installed in $STARNET_DIR"
            else
                err "StarNet extracted but no starnet2 or starnet++ in $STARNET_DIR — star removal nodes will fail"
            fi
        else
            rm -f "$tmpzip"
            warn "could not fetch StarNet++ from $STARNET_ZIP_URL"
            warn "star removal nodes will fail until starnet2 is placed in $STARNET_DIR"
        fi
    fi
fi

# ---------------------------------------------------------------------------
# 2b. Local Gaia star catalogue for plate solving
# ---------------------------------------------------------------------------
# Siril uses a local catalogue when one is installed and the online VizieR
# service otherwise, which is slow and sometimes down for hours. The catalogue
# (siril_cat_healpix8_astro.dat, about 3 GB, from Zenodo record 14692304) is too
# big for the image, so it lives on a volume: ASTROLAB_SIRIL_CATALOGS, by
# default siril-catalogs/ under the cache root. Link it where Siril looks.
CATALOGS="${ASTROLAB_SIRIL_CATALOGS:-${ASTROLAB_CACHE_ROOT_DEFAULT:-/data/cache}/siril-catalogs}"
if [[ -f "$CATALOGS/siril_cat_healpix8_astro.dat" ]]; then
    mkdir -p "$HOME/.local/share/siril"
    ln -sf "$CATALOGS/siril_cat_healpix8_astro.dat" "$HOME/.local/share/siril/gaia_astrometric.dat"
    ok "local Gaia catalogue: $CATALOGS"
else
    warn "no local Gaia catalogue in $CATALOGS; plate solving uses the online service"
fi

# ---------------------------------------------------------------------------
# 3. Start the job worker
# ---------------------------------------------------------------------------
# The worker is a separate process that polls the SQLite job table and runs
# pipeline jobs (Siril, GraXpert, StarNet++). Without it, jobs submitted via
# the API stay in 'pending' forever. We run it as a background process here
# so a single container ships both halves of the system.
#
# A small loop restarts it when it exits: the worker exits on purpose when a
# job ignores a stop for disk space (server/jobs.py, _disk_kill), and a crash
# would otherwise leave jobs queued forever. The new worker reclaims the
# dead one's job on start.
step "starting job worker"
(
    while true; do
        code=0
        python -m server.worker || code=$?
        echo "astrolab: job worker exited ($code), restarting in 5 s" >&2
        sleep 5
    done
) &
WORKER_PID=$!
ok "worker supervisor pid=$WORKER_PID"

# ---------------------------------------------------------------------------
# 4. Hand off to the foreground process (uvicorn)
# ---------------------------------------------------------------------------
# Dev reload: with ASTROLAB_DEV_RELOAD=1 or a /data/dev-reload file, uvicorn
# restarts itself when Python files under server/ or nodes/ change, so
# scripts/dev-push.sh can copy code into a running pod. Off by default.
if [[ "${1:-}" == "uvicorn" && ( "${ASTROLAB_DEV_RELOAD:-0}" == "1" || -f /data/dev-reload ) ]]; then
    warn "dev reload on: code changes under /app/server and /app/nodes restart the API"
    # Do not wait out long camera-frame requests before reloading.
    set -- "$@" --reload --reload-dir /app/server --reload-dir /app/nodes --timeout-graceful-shutdown 3
fi
exec "$@"
