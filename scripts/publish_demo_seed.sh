#!/usr/bin/env bash
# Build the scrubbed seed from the running instance and publish it as an image for the demo.
#
#   scripts/publish_demo_seed.sh            # build, look at the report, then push
#   TARGETS="C 20,M 33,NGC 6960" ALSO="C 34" scripts/publish_demo_seed.sh
#
# Needs kubectl access to the astrolab namespace, docker with buildx, and a ghcr.io login that
# can push ghcr.io/bscholer/astrolab-demo-seed. The seed builder stops with a non-zero exit if
# its leak scan finds the real site or the scope token, and nothing is built or pushed then.
#
# The image is built for the cluster's CPU, not this machine's. A plain `docker build` on an
# Apple Silicon Mac makes an arm64 image, which the demo pod (an amd64 node) cannot run.
# PLATFORM=linux/amd64 is the default; change it if the demo moves to another kind of node.
set -euo pipefail
cd "$(dirname "$0")/.."

TARGETS="${TARGETS:-C 20,M 33,NGC 6960}"
ALSO="${ALSO:-C 34}"
IMAGE="${IMAGE:-ghcr.io/bscholer/astrolab-demo-seed}"
TAG="${TAG:-$(date +%Y-%m-%d)}"
PLATFORM="${PLATFORM:-linux/amd64}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

kubectl -n astrolab exec -i deploy/astrolab -- python - --targets "$TARGETS" --also-projects "$ALSO" \
  < scripts/build_demo_seed.py > "$work/seed.tar"

mkdir "$work/ctx" "$work/ctx/seed"
tar -xf "$work/seed.tar" -C "$work/ctx/seed"
cp docker/demo-seed/Dockerfile "$work/ctx/"

echo
echo "Seed: $(du -sh "$work/ctx/seed" | cut -f1). Finished images in it:"
find "$work/ctx/seed/cache" -name image.png | wc -l
read -r -p "Push $IMAGE:$TAG? Look at the images first if you want to. [y/N] " ok
[ "$ok" = "y" ] || { echo "not pushed"; exit 1; }

docker buildx build --platform "$PLATFORM" --provenance=false --push \
  --metadata-file "$work/meta.json" -t "$IMAGE:$TAG" "$work/ctx"
digest="$IMAGE@$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["containerimage.digest"])' "$work/meta.json")"

# Check what was pushed is for the platform the demo needs. A single-platform image and a
# multi-platform one describe themselves differently, so read both shapes.
platforms="$(docker buildx imagetools inspect "$digest" --format '{{json .}}' 2>/dev/null | python3 -c '
import json, sys
try:
    img = json.load(sys.stdin).get("image") or {}
except ValueError:
    img = {}
found = {img["os"] + "/" + img["architecture"]} if "architecture" in img else set(img)
print(" ".join(sorted(found)))
' || true)"
if [ -z "$platforms" ]; then
  echo "WARNING: could not read the pushed image's platform. Check it before using it:" >&2
  echo "  docker buildx imagetools inspect $digest" >&2
elif [[ " $platforms " != *" $PLATFORM "* ]]; then
  echo "WARNING: pushed image has platforms: $platforms (wanted $PLATFORM). Do not use it." >&2
  exit 1
else
  echo
  echo "Pushed for $platforms."
fi
echo "Set this in homelab-config, k8s/charts/services/astrolab/values-demo.yaml:"
echo "  demo:"
echo "    seedImage: $digest"
