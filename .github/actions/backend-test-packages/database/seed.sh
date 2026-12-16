#!/usr/bin/env bash
# The plan job, only when no saved dump matched: migrate this checkout once and
# stage it as the record every leg of this run restores, instead of each leg
# migrating from zero. Run in futureagi, after the environment action.
#
# With ANCESTOR (a directory under RUNNER_TEMP holding an ancestor's saved
# record, fetched by fetch_migrated_db.py --ancestor-of), restore that dump and
# migrate it forward instead: this checkout only adds migration files to its
# inputs, or changes settings modules but not the schema settings they build.
# Any failure there prints one `dump-fallback:` line and migrates from zero,
# as without it.
#
# Artifacts of a public repository are public, this run's hand-off included:
# migrate WITHOUT the private package, as producer.sh does for the dump it
# saves. A leg with the package applies the rest when it migrates the restored
# database, and the control job (producer.sh) compares this dump with its own
# fresh migrate and fails the run if they differ.
set -euo pipefail
if [[ -e ee/cloud ]]; then
  echo 'The private package is checked out; no public dump is made here.' >&2
  exit 1
fi
stage="$RUNNER_TEMP/migrated-db"
# The fetch may have left a partial or unverified record here.
rm -rf "$stage"
mkdir -p "$stage"
recipe=$(bash "$(dirname "$0")/key.sh")
pg=(docker compose -f docker-compose.test.yml -p futureagi-test exec -T test-db)
reason=""
forward() {
  local base=$1 base_recipe
  base_recipe=$(cat "$base/recipe" 2> /dev/null) || { reason="the ancestor's record has no recipe"; return 1; }
  bash "$(dirname "$0")/verify-record.sh" "$base" "$base_recipe" || { reason="the ancestor's record is incomplete"; return 1; }
  # The runtime part (database image, Compose file, tools) must match: the
  # dump is replayed by this runtime's pg_restore and digested by its psql.
  [[ ${base_recipe##*-} == "${recipe##*-}" ]] || { reason="the ancestor's dump is for another runtime"; return 1; }
  "${pg[@]}" dropdb -U test_user --if-exists test_tfc_test &&
    "${pg[@]}" createdb -U test_user test_tfc_test || { reason="could not create the test database"; return 1; }
  python3 -I .ci/db_dump.py restore "$base/dump.sql.gz" test_user test_tfc_test "${pg[@]}" || { reason="the ancestor's dump did not restore"; return 1; }
  # No --create-db: pytest's migrate applies only this checkout's new migrations.
  CI_PRESEED_DIGEST="$stage/preseed" CI_PRESEED_DUMP="$stage/dump.sql.gz" \
    uv run pytest .ci/migrated_db.py -q || { reason="the forward migrate failed"; return 1; }
  echo "dump-forward: restored ${base_recipe} and migrated it forward"
}
mode=zero
if [[ -n ${ANCESTOR:-} ]]; then
  if forward "$RUNNER_TEMP/$ANCESTOR"; then
    mode=forward
  else
    echo "dump-fallback: ${reason}; migrating from zero"
    rm -rf "$stage"
    mkdir -p "$stage"
  fi
fi
if [[ $mode == zero ]]; then
  CI_PRESEED_DIGEST="$stage/preseed" CI_PRESEED_DUMP="$stage/dump.sql.gz" \
    uv run pytest .ci/migrated_db.py --create-db -q
fi
printf '%s\n' "$recipe" > "$stage/recipe"
(cd "$stage" && sha256sum dump.sql.gz preseed recipe > checksums)
bash "$(dirname "$0")/verify-record.sh" "$stage" "$recipe"
{
  echo "artifact=backend-db-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
  echo "recipe=$recipe"
  echo "forward=$([[ $mode == forward ]] && echo true || echo false)"
} >> "$GITHUB_OUTPUT"
