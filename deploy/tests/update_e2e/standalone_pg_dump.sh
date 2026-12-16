#!/usr/bin/env bash
# Rehearsal backup hook (bin/update FUTURE_AGI_UPDATE_BACKUP_COMMAND): a
# pg_dump of the install's Postgres into a timestamped file; fails if empty.
set -euo pipefail
BACKUPS="$(dirname -- "$0")/backups"
cd "${FUTURE_AGI_UPDATE_ROOT:?run me from bin/update}"
if docker compose version >/dev/null 2>&1; then dc=(docker compose); else dc=(docker-compose); fi
# The user and database Compose gives Postgres (.env, else the compose defaults).
read -r pg_user pg_db < <("${dc[@]}" config --format json | python3 -c 'import json, sys
e = json.load(sys.stdin)["services"]["postgres"]["environment"]
print(e["POSTGRES_USER"], e["POSTGRES_DB"])')
umask 077
out="$BACKUPS/pg-${FUTURE_AGI_UPDATE_PROJECT}-${FUTURE_AGI_UPDATE_FROM_VERSION}-to-${FUTURE_AGI_UPDATE_TO_VERSION}-$(date -u +%Y%m%dT%H%M%SZ).sql"
"${dc[@]}" exec -T postgres pg_dump -U "$pg_user" "$pg_db" >"$out.partial"
if [[ ! -s "$out.partial" ]]; then
  rm -f "$out.partial"
  echo "backup hook: pg_dump wrote nothing" >&2
  exit 1
fi
mv "$out.partial" "$out"
# Only a completed dump may answer this stage's challenge. The updater reads
# the original file descriptor; write in place, without logging the attempt.
if [[ -n "${FUTURE_AGI_UPDATE_BACKUP_ATTESTATION_FILE:-}" ]]; then
  printf '%s\n' "${FUTURE_AGI_UPDATE_BACKUP_ATTEMPT_ID:?}" >"$FUTURE_AGI_UPDATE_BACKUP_ATTESTATION_FILE"
fi
echo "backup hook: $out ($(wc -c <"$out" | tr -d ' ') bytes)"
