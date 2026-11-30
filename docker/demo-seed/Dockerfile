# The scrubbed demo seed (scripts/build_demo_seed.py), as an image the demo pod's init
# container copies into its data and cache volumes on every start. Built by
# scripts/publish_demo_seed.sh, not by CI: the seed comes from a real instance.
FROM busybox:1.37
COPY seed /seed
