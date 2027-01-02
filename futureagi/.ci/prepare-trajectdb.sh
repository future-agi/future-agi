#!/usr/bin/env bash
# prepare-trajectdb.sh [WORKERS]
#
# Run in futureagi, with test-trajectdb healthy and .venv installed, before any
# test. It does what the tests cannot do for themselves:
#
# 1. The schema pack on TRAJECTDB_URL. Django migration 0078 applies it, but a
#    job that restores the saved PostgreSQL dump never runs that migration.
# 2. With WORKERS > 0, one server for each pytest-xdist worker, with the schema
#    pack. A TrajectDB database would isolate nothing: spans, traces and scores
#    exist only in "default", and table names are unique across databases.
#    tfc/settings/xdist_isolation.py reads FI_XDIST_TRAJECTDB_URL_TEMPLATE.
# 3. The server binary, for the live tests that start servers of their own.
#    Without it they skip.
set -euo pipefail
workers=${1:-0}
if ! [[ $workers =~ ^[0-9]{1,2}$ ]]; then
  echo "::error title=TrajectDB::the worker count must be a number below 100, not '$workers'" >&2
  exit 2
fi
workers=$((10#$workers))
: "${TRAJECTDB_URL:?set to the address of test-trajectdb}" "${RUNNER_TEMP:?}" "${GITHUB_ENV:?}"
# Clear of the ports the live tests use for their own servers (144xx).
port_base=14600

schema() { .venv/bin/python -m tracer.services.trajectdb.apply_schema --url "$1"; }

schema "$TRAJECTDB_URL"

if ((workers > 0)); then
  service=$(docker compose -f docker-compose.test.yml -p futureagi-test ps -q test-trajectdb)
  # The image ID the service runs, so no registry is asked and none can differ.
  image=$(docker inspect --format '{{.Image}}' "$service")
  for ((i = 0; i < workers; i++)); do
    # Match the settings of test-trajectdb, so a query behaves the same on both.
    docker run --detach --name "futureagi-test-trajectdb-gw$i" \
      --env TRAJECTDB_AUTO_COST_ESTIMATION=false \
      --publish "127.0.0.1:$((port_base + i)):4318" "$image" \
      serve --data /data --bind 0.0.0.0:4318 --allow-insecure-bind --max-query-memory-mb 2048 > /dev/null
  done
  for ((i = 0; i < workers; i++)); do
    url="http://127.0.0.1:$((port_base + i))"
    if ! curl --silent --fail --output /dev/null --retry 60 --retry-delay 1 --retry-all-errors --max-time 5 "$url/readyz"; then
      docker logs --tail 50 "futureagi-test-trajectdb-gw$i" >&2 || true
      echo "::error title=TrajectDB::the server of pytest worker gw$i did not become ready" >&2
      exit 1
    fi
    schema "$url" > /dev/null
  done
  # {index:02} is Python format syntax, expanded in each worker.
  echo "FI_XDIST_TRAJECTDB_URL_TEMPLATE=http://127.0.0.1:146{index:02}" >> "$GITHUB_ENV"
  echo "TrajectDB: one server for each of $workers pytest workers"
fi

bash .ci/trajectdb-binary.sh "$RUNNER_TEMP/trajectdb"
{
  # The live tests read one name or the other.
  echo "TRAJECTDB_TEST_BINARY=$RUNNER_TEMP/trajectdb"
  echo "TRAJECTDB_BINARY=$RUNNER_TEMP/trajectdb"
} >> "$GITHUB_ENV"
