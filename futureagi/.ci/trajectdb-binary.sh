#!/usr/bin/env bash
# trajectdb-binary.sh OUT
#
# Copy the trajectdb binary out of the image docker-compose.test.yml pins for
# test-trajectdb, for tests that start servers of their own. The version stays
# in one place, the Compose file, and the tests run the bytes that ship.
# The binary is linked against Debian 12's glibc, which Ubuntu 24.04 satisfies.
set -euo pipefail
out=${1:?usage: trajectdb-binary.sh OUT}
backend=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
image=$(docker compose -f "$backend/docker-compose.test.yml" config --images test-trajectdb)
if [[ $image != */trajectdb:* && $image != */trajectdb@* ]]; then
  echo "::error title=TrajectDB binary::docker-compose.test.yml names no TrajectDB image for test-trajectdb: '$image'" >&2
  exit 1
fi
# A job that runs test-trajectdb already has the image.
if ! docker image inspect "$image" > /dev/null 2>&1; then
  bash "$backend/../.github/scripts/registry-retry.sh" "TrajectDB image pull" docker pull --quiet "$image"
fi
container=$(docker create "$image")
trap 'docker rm --force "$container" > /dev/null' EXIT
docker cp "$container:/usr/local/bin/trajectdb" "$out"
chmod 755 "$out"
# Fails here, with the loader's own message, if the runner cannot execute it.
"$out" --version
