#!/usr/bin/env bash
# Offline parser and `trajectdb query` command contract tests.
set -euo pipefail
script=$(dirname "$0")/assert-oss-trials.sh
header=$'table\tname\ttype'
row=$'pg_simulate_test_execution\ttrials\tNullable(Int64)'
export response status
status=0
fake_client() {
  [[ $# == 8 && $1 == compose && $2 == trajectdb && $3 == query && $4 == --url &&
    $5 == 'url argument' && $6 == --format && $7 == tsv &&
    $8 == *'FROM system.columns'* &&
    $8 == *"table = 'pg_simulate_test_execution' AND name = 'trials'"* ]] || return 2
  printf '%s' "$response"
  return "$status"
}
export -f fake_client
run() { "$script" fake_client compose trajectdb query --url 'url argument'; }

good=$header$'\n'$row$'\n'
response=$good
actual=$(run)
[[ $actual == "$header"$'\n'"$row" ]]
for response in '' "$header"$'\n' "$row"$'\n' "$good$row"$'\n' "$good"$'\n' \
  "${good/Nullable(Int64)/Nullable(String)}" "${good/Nullable(Int64)/Int64}" \
  "${good/pg_simulate/simulate}"; do
  if run >/dev/null 2>&1; then
    printf 'Unexpectedly accepted %q\n' "$response" >&2
    exit 1
  fi
done
# Even a valid row does not excuse a client/transport failure (pipefail).
response=$good
status=42
if run >/dev/null 2>&1; then
  printf 'Unexpectedly accepted failed client\n' >&2
  exit 1
fi
printf 'OSS trials assertion tests passed\n'
