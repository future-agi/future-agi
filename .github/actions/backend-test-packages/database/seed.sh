#!/usr/bin/env bash
# The plan job, only when no saved dump matched: migrate this checkout once and
# stage it as the record every leg of this run restores, instead of each leg
# migrating from zero. Run in futureagi, after the environment action.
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
CI_PRESEED_DIGEST="$stage/preseed" CI_PRESEED_DUMP="$stage/dump.sql.gz" \
  uv run pytest .ci/migrated_db.py --create-db -q
printf '%s\n' "$recipe" > "$stage/recipe"
(cd "$stage" && sha256sum dump.sql.gz preseed recipe > checksums)
bash "$(dirname "$0")/verify-record.sh" "$stage" "$recipe"
{
  echo "artifact=backend-db-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
  echo "recipe=$recipe"
} >> "$GITHUB_OUTPUT"
