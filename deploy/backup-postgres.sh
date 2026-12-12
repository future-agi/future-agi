#!/usr/bin/env bash
set -euo pipefail

archive="$1/pg-$(date +%F).sql.gz"
tmp=$(mktemp "$1/.pg-XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT

python3 -I deploy/update/production_compose.py docker compose \
  --env-file deploy/.env.production -f docker-compose.distributed.yml \
  -f deploy/docker-compose.production.yml exec -T postgres pg_dump -U futureagi futureagi \
  | gzip > "$tmp"
mv -- "$tmp" "$archive"
