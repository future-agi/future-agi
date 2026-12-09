#!/usr/bin/env bash
set -euo pipefail

harness_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
checkout=$(cd -- "$harness_dir/../../../.." && pwd)
output=$(dirname -- "$harness_dir")
pw=${S2_PLAYWRIGHT_DIR:-/tmp/o34s2/pw}
image=mcr.microsoft.com/playwright:v1.49.1-noble

if [[ ! -f "$pw/node_modules/playwright/package.json" ]]; then
  mkdir -p "$pw"
  while :; do
    if log=$(docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
      --mount "type=bind,src=$pw,dst=/pw" "$image" \
      npm install --prefix /pw --no-audit --no-fund playwright@1.49.1 2>&1); then
      break
    elif [[ "$log" == *E429* || "$log" == *'429 Too Many Requests'* ]]; then
      printf '%s\n' 'Package registry rate-limited the install; retrying in 60 seconds.' >&2
      sleep 60
    else
      printf '%s\n' "$log" >&2
      exit 1
    fi
  done
fi

# Nothing in the checkout is writable through /w. The evidence directory is
# the only checkout path also mounted read-write. All actual HTTP is loopback.
exec docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -e "S2_REVISION=$(git -C "$checkout" rev-parse HEAD)" \
  -e VITE_HOST_API=http://localhost:8100 -e VITE_ENVIRONMENT=development \
  -e VITE_PROTOTYPE_MODE=false -e VITE_GTM_ID= -e SENTRY_UPLOAD_SOURCEMAPS=false \
  --mount "type=bind,src=$checkout,dst=/w,readonly" \
  --mount "type=bind,src=$output,dst=/out" \
  --mount "type=bind,src=$pw,dst=/pw,readonly" \
  -w /w/frontend "$image" node /out/harness/webhook-no-reply.mjs "$@"
