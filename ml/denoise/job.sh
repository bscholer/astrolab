#!/usr/bin/env bash
# Run a command as a one-off Job in the astrolab namespace, on the astrolab image and
# volumes (captures and NAS read-only, no catalog PVC). Code is synced to /cache first.
#
#   ml/denoise/job.sh <name> [--gpu] -- <command...>
#
# The command runs in /app with PYTHONPATH=/cache/ml/denoise/code:/app.
set -euo pipefail
name=$1; shift
gpu=false
if [[ ${1:-} == --gpu ]]; then gpu=true; shift; fi
[[ ${1:-} == -- ]] && shift
here=$(cd "$(dirname "$0")" && pwd)

image=$(kubectl -n astrolab get deploy astrolab -o jsonpath='{.spec.template.spec.containers[0].image}')

# Sync the code through the astrolab pod; /cache is the same host directory in both.
tar -C "$here/../.." --exclude='*.pyc' --exclude=__pycache__ -cf - ml/denoise |
  kubectl -n astrolab exec -i deploy/astrolab -- sh -c \
    'rm -rf /cache/ml/denoise/code/ml && mkdir -p /cache/ml/denoise/code && tar -C /cache/ml/denoise/code -xf -'

cmd=$(printf '%q ' "$@" | base64 -w0)
if $gpu; then
  runtime='runtimeClassName: nvidia'
  limits='nvidia.com/gpu: "1"
              memory: 32Gi'
else
  runtime=''
  limits='memory: 32Gi'
fi

kubectl -n astrolab delete job "$name" --ignore-not-found --wait=true >/dev/null
kubectl -n astrolab create -f - <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: $name
  labels: {app.kubernetes.io/part-of: astrolab-ml}
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 172800
  template:
    metadata:
      labels: {app.kubernetes.io/part-of: astrolab-ml}
    spec:
      restartPolicy: Never
      $runtime
      nodeSelector: {kubernetes.io/hostname: lambda-ubuntu}
      containers:
        - name: main
          image: $image
          workingDir: /app
          # The image's entrypoint would start a job worker, so it is skipped; this does
          # the one part of it Siril needs, linking the local Gaia catalogue for plate solving.
          command: [sh, -c, 'mkdir -p ~/.local/share/siril && ln -sf /cache/siril-catalogs/siril_cat_healpix8_astro.dat ~/.local/share/siril/gaia_astrometric.dat && echo "\$CMD" | base64 -d > /tmp/cmd.sh && exec nice -n 10 bash /tmp/cmd.sh']
          env:
            - {name: CMD, value: "$cmd"}
            - {name: PYTHONPATH, value: /cache/ml/denoise/code:/app}
            - {name: PYTHONUNBUFFERED, value: "1"}
            - {name: ASTROLAB_HOME, value: /tmp/astrolab-home}
            - {name: NVIDIA_DRIVER_CAPABILITIES, value: "compute,utility"}
          resources:
            requests: {cpu: "4", memory: 8Gi}
            limits:
              $limits
          volumeMounts:
            - {name: cache, mountPath: /cache}
            - {name: captures, mountPath: /captures, readOnly: true}
            - {name: nas, mountPath: /nas, subPath: Dwarf, readOnly: true}
      volumes:
        - name: cache
          hostPath: {path: /scratch/astrolab-cache, type: Directory}
        - name: captures
          hostPath: {path: /scratch/captures, type: Directory}
        - name: nas
          nfs: {server: 192.168.1.120, path: /mnt/user/data, readOnly: true}
EOF
