#!/usr/bin/env bash
# Usage: assert-oss-trials.sh [docker ...] trajectdb query [OPTIONS...]
#
# Pass --url, and --api-key where the server asks for one, as OPTIONS.
set -euo pipefail

if (( $# < 2 )); then
  printf 'Usage: %s [docker ...] trajectdb query [OPTIONS...]\n' "$0" >&2
  exit 2
fi

# simulate.0092: PositiveSmallIntegerField NOT NULL -> pg int2 -> pg-mirror
# Nullable(Int64). A text column would sort and add up wrongly, so the type
# counts, not only the column. The client prints a header line first.
"$@" --format tsv "SELECT table, name, type FROM system.columns
  WHERE table = 'pg_simulate_test_execution' AND name = 'trials'" |
  awk '
    BEGIN { header = "table\tname\ttype"; expected = "pg_simulate_test_execution\ttrials\tNullable(Int64)" }
    { print; if ($0 != (NR == 1 ? header : expected)) mismatch = 1 }
    END {
      if (NR != 2 || mismatch) {
        print "Expected exactly one system.columns row: " expected > "/dev/stderr"
        exit 1
      }
    }'
