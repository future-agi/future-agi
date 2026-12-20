#!/usr/bin/env bash
# Offline parser and clickhouse-client command contract tests.
set -euo pipefail
script=$(dirname "$0")/assert-oss-trials.sh
row=$'my_db\tsimulate_test_execution\ttrials\tInt16'
export response status
status=0
fake_client() {
  [[ $# == 7 && $1 == compose && $2 == clickhouse-client && $3 == --host &&
    $4 == 'host argument' && $5 == --param_db=my_db && $6 == --query &&
    $7 == *'FROM system.columns'* && $7 == *'database = {db:String}'* &&
    $7 == *"table = 'simulate_test_execution' AND name = 'trials'"* &&
    $7 == *'FORMAT TabSeparated'* ]] || return 2
  printf '%s' "$response"
  return "$status"
}
export -f fake_client
run() { "$script" my_db fake_client compose clickhouse-client --host 'host argument'; }

response=$row$'\n'
actual=$(run)
[[ $actual == "$row" ]]
for response in '' "$row"$'\n'"$row"$'\n' "$row"$'\n\n' \
  "${row%Int16}Nullable(Int16)" "${row%Int16}UInt16" "${row/my_db/other}"; do
  if run >/dev/null 2>&1; then
    printf 'Unexpectedly accepted %q\n' "$response" >&2
    exit 1
  fi
done
# Even a valid row does not excuse a client/transport failure (pipefail).
response=$row$'\n'
status=42
if run >/dev/null 2>&1; then
  printf 'Unexpectedly accepted failed client\n' >&2
  exit 1
fi
printf 'OSS trials assertion tests passed\n'
