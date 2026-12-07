#!/usr/bin/env bash
# Pull the backend test service images, Docker Hub ones through Google's public
# pull-through mirror first.
#
#   pull-service-images.sh <label>        (run in futureagi, where the compose file is)
#
# GitHub-hosted runners share egress IPs, so anonymous Docker Hub pulls hit the
# pull limit. For every image in docker-compose.test.yml that lives on Docker
# Hub and has no digest pin, this pulls it from $DOCKER_HUB_MIRROR (default
# mirror.gcr.io) and tags it with the name the compose file uses, so the file,
# the migrated-database key and the service receipt see no change. An image the
# mirror cannot serve gets a warning and is left to the last step, which pulls
# whatever is still missing, from its own registry, through registry-retry.sh.
# That step's exit status is the script's.
set -uo pipefail

if (($# != 1)); then
  echo "usage: pull-service-images.sh <label>" >&2
  exit 2
fi
label=$1
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mirror=${DOCKER_HUB_MIRROR:-mirror.gcr.io}
compose=(docker compose -f docker-compose.test.yml -p futureagi-test)

if ! images=$("${compose[@]}" config --images); then
  echo "::error::$label: could not list the images in docker-compose.test.yml."
  exit 2
fi

mirror_pull() {
  local image=$1 ref=$1
  [[ $image == */* ]] || ref=library/$image
  if docker pull --quiet "$mirror/$ref" > /dev/null && docker tag "$mirror/$ref" "$image"; then
    echo "$label: $image pulled through $mirror."
  else
    echo "::warning::$label: $mirror could not serve $image; pulling it from Docker Hub."
  fi
}

for image in $images; do
  host=${image%%/*}
  # A digest pin, or a registry host (a dot, a port or localhost), is not Docker Hub.
  if [[ $image == *@* || ($image == */* && ($host == *.* || $host == *:* || $host == localhost)) ]]; then
    continue
  fi
  mirror_pull "$image" &
done
wait

exec bash "$here/registry-retry.sh" "$label" "${compose[@]}" pull --policy missing --quiet
