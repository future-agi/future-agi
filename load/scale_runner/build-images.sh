#!/usr/bin/env bash
# Build the two local runner images used by load/scale_runner/run_scale.py.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TAG="${SCALE_RUNNER_IMAGE_TAG:-e2e-local}"

docker build -f "$ROOT/load/scale_runner/Dockerfile.locust" -t "futureagi-scale-locust:${TAG}" "$ROOT"
docker build -f "$ROOT/load/scale_probes/Dockerfile.probe" -t "futureagi-scale-probe:${TAG}" "$ROOT"
printf 'built futureagi-scale-locust:%s and futureagi-scale-probe:%s\n' "$TAG" "$TAG"
