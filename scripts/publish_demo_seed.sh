#!/usr/bin/env bash
# Build the scrubbed seed from the running instance and publish it as an image for the demo.
#
#   scripts/publish_demo_seed.sh            # build, look at the report, then push
#   TARGETS="C 20,M 33,NGC 6960" ALSO="C 34" scripts/publish_demo_seed.sh
#
# Needs kubectl access to the astrolab namespace, docker, and a ghcr.io login that can push
# ghcr.io/bscholer/astrolab-demo-seed. The seed builder stops with a non-zero exit if its leak
# scan finds the real site or the scope token, and nothing is built or pushed then.
set -euo pipefail
cd "$(dirname "$0")/.."

TARGETS="${TARGETS:-C 20,M 33,NGC 6960}"
ALSO="${ALSO:-C 34}"
IMAGE="${IMAGE:-ghcr.io/bscholer/astrolab-demo-seed}"
TAG="${TAG:-$(date +%Y-%m-%d)}"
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

docker build -t "$IMAGE:$TAG" "$work/ctx"
docker push "$IMAGE:$TAG"
digest="$(docker inspect --format='{{index .RepoDigests 0}}' "$IMAGE:$TAG")"
echo
echo "Set this in homelab-config, k8s/charts/services/astrolab/values-demo.yaml:"
echo "  demo:"
echo "    seedImage: $digest"
