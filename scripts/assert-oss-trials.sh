#!/usr/bin/env bash
# Usage: assert-oss-trials.sh DATABASE [docker ...] clickhouse-client [OPTIONS...]
set -euo pipefail

if (( $# < 2 )) || [[ ! $1 =~ ^[a-zA-Z0-9_]+$ ]]; then
  printf 'Usage: %s DATABASE [docker ...] clickhouse-client [OPTIONS...]\n' "$0" >&2
  exit 2
fi
database=$1
shift

# simulate.0092: PositiveSmallIntegerField NOT NULL -> pg int2 -> PeerDB Int16.
# Compare complete TSV records (no headers); Nullable(Int16) is not equivalent.
"$@" "--param_db=$database" --query "
  SELECT database, table, name, type FROM system.columns
  WHERE database = {db:String} AND table = 'simulate_test_execution' AND name = 'trials'
  FORMAT TabSeparated" |
  awk -v db="$database" '
    BEGIN { expected = db "\tsimulate_test_execution\ttrials\tInt16" }
    { print; if ($0 != expected) mismatch = 1 }
    END {
      if (NR != 1 || mismatch) {
        print "Expected exactly one system.columns row: " expected > "/dev/stderr"
        exit 1
      }
    }'
