#!/usr/bin/env bash
# Upgrade rehearsal for deploy/standalone/migrate-object-store with real
# objects, run by scripts/install-smoke.sh in the Standalone install job:
#
#   deploy/tests/standalone_object_migration_rehearsal.sh [TO_IMAGE]
#
# FROM is futureagi/standalone:v1.68.0, pinned by digest (or
# OBJECT_MIGRATION_FROM_IMAGE, any release that bundles MinIO): its bundled
# MinIO writes the objects, through FROM's own storage code, and runs as FROM
# runs it (as root on a root-owned /data/objects up to v1.67, as `objects` on
# an objects-owned one later). TO is the image under
# test (default futureagi/standalone:local, the image the job built). Every
# container, network and volume is the rehearsal's own and is removed at the
# end; the migration runs against a Compose project of its own, never the
# job's install. Seeded: a small object (inline in MinIO's xl.meta), a 6 MiB
# one (part files), a two-part multipart one, keys with slashes, spaces and
# non-ASCII characters, an object with a content type and user metadata, an
# empty object, a folder marker, the bucket policy FROM sets, an unfinished
# multipart upload, and a bulk bucket that keeps the copy busy for (d).
#
#   (a) TO started as an install starts it (bin/start, then supervisord runs
#       the object store program as `objects`) on the MinIO tree FROM left
#       (mode 0700): it logs the migration message, VersityGW does not
#       start, and nothing under /data/objects, /data/objects itself included,
#       changes owner, mode, mtime or sha256.
#   (b) migrate-object-store, then TO's object store: every seeded object reads
#       back with the same sha256, size, content type and metadata; listings
#       hold only the seeded keys; the bucket policy is FROM's or none. The
#       copier leaves out a policy VersityGW refuses, and the bucket then has
#       none until the app's next upload to it, when the app writes the whole
#       policy of a bundled-store bucket that has none (NoSuchBucketPolicy).
#       That upload needs the app running, which this rehearsal does not
#       start, so it accepts no policy (--policy same-or-absent).
#   (c) migrate-object-store again: nothing to do, exit 0.
#   (e) --restore-legacy, then FROM's MinIO as FROM runs it: every seeded
#       object reads back with the same sha256, size, content type and
#       metadata, listings hold only the seeded keys, the bucket policy is
#       FROM's, and MinIO's tree outside .minio.sys (owner, mode, sha256),
#       /data/objects' own mode and owner included, is as it was before the
#       migration.
#   (d) migrate-object-store stopped (docker kill) during the copy, then run
#       again: it completes with (b)'s manifest, and (b)'s read-back passes.
#   (f) a volume with too little free space: refused (exit 3), nothing changed.
#   (g) --restore-legacy, then a migration refused right before the swap (a
#       container on the volume: exit 3, phase copied, /data/objects as MinIO
#       left it). Then an object is written and one deleted through FROM's
#       MinIO, and the migration runs again: after the swap the new object
#       reads back, the deleted one is not listed, and every other seeded
#       object reads back as in (b).
#   (h) a bucket with older versions of its files and a deleted file: refused
#       (exit 3) with both counted, nothing changed; with --latest-only the
#       current files are moved and MinIO's tree keeps the older versions.
#
# Needs docker, jq and openssl. Prints no credentials.
set -euo pipefail

ROOT=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
MIGRATE="$ROOT/deploy/standalone/migrate-object-store"
HELPER_DIR="$ROOT/deploy/tests"
HELPER=/rehearsal/standalone_object_migration_rehearsal.py
FROM_IMAGE=${OBJECT_MIGRATION_FROM_IMAGE:-futureagi/standalone:v1.68.0@sha256:0416bbfe7943dd6da378cf5f387ad5e10bb70e36ea2d141faf829ada54f9832c}
TO_IMAGE=${1:-futureagi/standalone:local}
BULK=${OBJECT_MIGRATION_BULK:-400}
GUARD_MESSAGE="object storage: /data/objects holds data written by the previous bundled object store (MinIO). Uploads stay unavailable, and the container's health check (it probes :9005) fails, until it is migrated: run deploy/standalone/migrate-object-store (INSTALLATION.md › Upgrading); ./bin/update does not run it. Nothing under /data/objects was changed."

ID="objmig$$"
PROJECT="fagi-rehearsal-$ID"
SMALL_PROJECT="$PROJECT-small"
VERSIONS_PROJECT="$PROJECT-versions"
VOLUME="${PROJECT}_app-data"
SMALL_VOLUME="${SMALL_PROJECT}_app-data"
VERSIONS_VOLUME="${VERSIONS_PROJECT}_app-data"
NET="$PROJECT-net"
LABEL=ai.futureagi.object-migration-rehearsal
MIGRATION_LABEL=ai.futureagi.object-migration
WORK=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/object-migration-rehearsal.XXXXXX")
mkdir -p "$WORK/out"
pulled_from=""

log() { printf '[object store migration rehearsal] %s\n' "$*" >&2; }
summary() {
  [ -z "${GITHUB_STEP_SUMMARY:-}" ] || printf -- '- %s: object store migration %s\n' "$1" "$2" >> "$GITHUB_STEP_SUMMARY"
}
pass() {
  log "PASS $*"
  summary PASS "$*"
}
fail() {
  log "FAIL $*"
  summary FAIL "$*"
  exit 1
}

cleanup() {
  local ids volume
  ids=$(docker ps -aq --filter "label=$LABEL=$ID") || true
  for volume in "$VOLUME" "$SMALL_VOLUME" "$VERSIONS_VOLUME"; do
    ids="$ids $(docker ps -aq --filter "label=$MIGRATION_LABEL.volume=$volume" || true)"
  done
  # shellcheck disable=SC2086 # one container ID per word
  [ -z "${ids// /}" ] || docker rm -f $ids >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  docker volume rm -f "$VOLUME" "$SMALL_VOLUME" "$VERSIONS_VOLUME" >/dev/null 2>&1 || true
  [ -z "$pulled_from" ] || docker image rm "$FROM_IMAGE" >/dev/null 2>&1 || true
  rm -rf "$WORK" 2>/dev/null || true
}
trap cleanup EXIT

# Credentials for this rehearsal only.
store_user=rehearsal
store_password=$(openssl rand -hex 24)
[ -z "${GITHUB_ACTIONS:-}" ] || echo "::add-mask::$store_password"
(
  umask 077
  printf 'MINIO_ROOT_USER=%s\nMINIO_ROOT_PASSWORD=%s\nROOT_ACCESS_KEY_ID=%s\nROOT_SECRET_ACCESS_KEY=%s\n' \
    "$store_user" "$store_password" "$store_user" "$store_password" > "$WORK/store.env"
)

# dir, project: an install directory with this checkout's docker-compose.yml
# whose Compose project (and so its app-data volume) is the rehearsal's own.
make_project() {
  local name
  mkdir -p "$1"
  cp "$ROOT/docker-compose.yml" "$1/"
  (
    umask 077
    printf 'COMPOSE_PROJECT_NAME=%s\nMINIO_ROOT_USER=%s\nMINIO_ROOT_PASSWORD=%s\n' \
      "$2" "$store_user" "$store_password" > "$1/.env"
  )
  name=$(cd "$1" && env -u COMPOSE_FILE -u COMPOSE_PROFILES COMPOSE_PROJECT_NAME="$2" \
    docker compose config --format json | jq -r .name)
  [ "$name" = "$2" ] || fail "docker compose resolves the project in $1 as '$name', not $2"
}

# dir, project, arguments...: migrate-object-store for that project.
migrate_in() {
  local dir=$1 project=$2
  shift 2
  timeout 900 env -u COMPOSE_FILE -u COMPOSE_PROFILES COMPOSE_PROJECT_NAME="$project" \
    "$MIGRATE" --project-dir "$dir" "$@"
}

# network, image, helper arguments...: the helper in a container of the image.
helper() {
  local network=$1 image=$2
  shift 2
  docker run --rm --label "$LABEL=$ID" --network "$network" --env-file "$WORK/store.env" \
    -v "$HELPER_DIR:/rehearsal:ro" -v "$WORK/out:/work" --entrypoint python "$image" \
    -I "$HELPER" "$@"
}

# volume, directory under /data, tree arguments...: its listing with hashes.
tree() {
  local volume=$1 dir=$2
  shift 2
  docker run --rm --label "$LABEL=$ID" --network none --user 0:0 -v "$volume:/data:ro" \
    -v "$HELPER_DIR:/rehearsal:ro" --entrypoint python "$TO_IMAGE" \
    -I "$HELPER" tree --root "/data/$dir" "$@"
}

# volume, shell test: true when the test holds on the volume (read-only).
on_volume() {
  docker run --rm --label "$LABEL=$ID" --network none --user 0:0 -v "$1:/data:ro" \
    --entrypoint sh "$TO_IMAGE" -c "$2"
}

# The uid:gid FROM runs its MinIO as: its `objects` user when its
# [program:objects] says user=objects, else root (v1.67 and earlier).
FROM_OWNER=0:0
# volume, container name: FROM's MinIO on the volume, as FROM runs it (as
# FROM_OWNER on a 0700 /data/objects of that owner; /data 0700 root, or 0710
# root:objects when the store runs as `objects`), reachable as minio:9000 on
# $NET.
start_from_minio() {
  local prepare='mkdir -p /data/objects && chmod 700 /data /data/objects'
  if [ "$FROM_OWNER" != 0:0 ]; then
    prepare="mkdir -p /data/objects && chown root:${FROM_OWNER#*:} /data && chmod 710 /data"
    prepare="$prepare && chown $FROM_OWNER /data/objects && chmod 700 /data/objects"
  fi
  docker run --rm --label "$LABEL=$ID" --network none --user 0:0 -v "$1:/data" \
    --entrypoint sh "$FROM_IMAGE" -c "$prepare"
  docker run -d --name "$2" --label "$LABEL=$ID" --network "$NET" --network-alias minio \
    --user "$FROM_OWNER" --env-file "$WORK/store.env" -e MINIO_BROWSER=off -e HOME=/tmp \
    -v "$1:/data" --entrypoint /usr/local/bin/minio "$FROM_IMAGE" server /data/objects \
    --address :9000 --console-address 127.0.0.1:9006 --certs-dir /tmp/minio-certs \
    --quiet >/dev/null
}

stop_container() {
  docker stop -t 30 "$1" >/dev/null
  docker rm -f "$1" >/dev/null
}

# container name: TO's [program:objects] command line on $VOLUME, as the
# objects user, listening on its own loopback (127.0.0.1:9007).
start_to_store() {
  # bin/start creates the versioning directory before the store starts; this helper runs the store
  # command directly, and --restore-legacy moves the directory aside, so create it here the same way.
  docker run --rm --label "$LABEL=$ID" --network none --user 0:0 -v "$VOLUME:/data" --entrypoint sh "$TO_IMAGE" \
    -c "install -d -m 0700 -o 18061 -g 18061 /data/objects-versions"
  docker run -d --name "$1" --label "$LABEL=$ID" --network none --user 18061:18061 \
    -e HOME=/nonexistent --env-file "$WORK/store.env" -v "$VOLUME:/data" \
    --entrypoint "${objects_cmd[0]}" "$TO_IMAGE" "${objects_cmd[@]:1}" >/dev/null
}

# leg, seed record, check arguments...: TO's store on $VOLUME reads back every
# object the record lists, and lists no other.
check_to_store() {
  local leg=$1 seed=$2 store="$PROJECT-store"
  shift 2
  start_to_store "$store"
  if ! helper "container:$store" "$TO_IMAGE" check --endpoint 127.0.0.1:9007 \
      --seed "$seed" "$@" > "$WORK/check-$leg.txt" 2>&1; then
    cat "$WORK/check-$leg.txt" >&2
    docker logs --tail 50 "$store" >&2 2>&1 || true
    fail "($leg) the new store does not serve every seeded object as FROM stored it"
  fi
  cat "$WORK/check-$leg.txt" >&2
  stop_container "$store"
}

manifest_of() {
  on_volume "$VOLUME" 'cat /data/objects-migration/manifest.jsonl' | sort -u
}

# listing file: the mode and owner of the listed directory itself, from the
# row `tree --strict` writes for it (path ".").
root_row() {
  local row
  row=$(grep -m1 "^\.$(printf '\t')" "$1") || return 1
  cut -f5,6 <<<"$row"
}

log "FROM $FROM_IMAGE"
log "TO $TO_IMAGE"
docker image inspect "$TO_IMAGE" >/dev/null 2>&1 || fail "there is no image $TO_IMAGE"
if ! docker image inspect "$FROM_IMAGE" >/dev/null 2>&1; then
  docker pull --quiet "$FROM_IMAGE" >/dev/null || fail "cannot pull $FROM_IMAGE"
  pulled_from=1
fi
cmd=$(docker run --rm --label "$LABEL=$ID" --network none --entrypoint sed "$TO_IMAGE" \
  -n '/^\[program:objects\]/,/^\[/{s/^command=//p;}' /etc/futureagi/supervisord.conf)
read -r -a objects_cmd <<<"$cmd"
[ "${objects_cmd[0]:-}" = /opt/futureagi/bin/objects-store ] \
  || fail "TO's [program:objects] does not start through bin/objects-store: $cmd"
if docker run --rm --label "$LABEL=$ID" --network none --entrypoint sh "$FROM_IMAGE" -c \
    "sed -n '/^\\[program:objects\\]/,/^\\[/p' /etc/futureagi/supervisord.conf | grep -qx user=objects"; then
  # FROM's own `objects` user and group (v1.68.0: 18061 with gid 998).
  FROM_OWNER=$(docker run --rm --label "$LABEL=$ID" --network none --entrypoint sh "$FROM_IMAGE" \
    -c 'printf "%s:%s" "$(id -u objects)" "$(id -g objects)"')
fi
log "FROM runs its MinIO as $FROM_OWNER"

docker network create --internal --label "$LABEL=$ID" "$NET" >/dev/null
docker volume create --label "$LABEL=$ID" --label "com.docker.compose.project=$PROJECT" \
  --label com.docker.compose.volume=app-data "$VOLUME" >/dev/null
make_project "$WORK/install" "$PROJECT"

# ---- seed with FROM ---------------------------------------------------------
start_from_minio "$VOLUME" "$PROJECT-from"
helper "$NET" "$FROM_IMAGE" seed --endpoint minio:9000 --out /work/seed.json \
  --bulk "$BULK" || fail "seeding through FROM's MinIO"
stop_container "$PROJECT-from"
seeded=$(jq '[.buckets[].objects | length] | add' "$WORK/out/seed.json")
pass "seeded $seeded objects through FROM's storage code and MinIO"
tree "$VOLUME" objects --strict > "$WORK/legacy-tree.txt"
tree "$VOLUME" objects --skip .minio.sys > "$WORK/legacy-data.txt"

# ---- (a) the guard ----------------------------------------------------------
# The object store program runs as `objects`, which cannot look inside a
# root-owned 0700 /data/objects (v1.67 and earlier): only bin/start, which
# finds .minio.sys as root, can tell it to refuse.
[ "$(root_row "$WORK/legacy-tree.txt")" = "$(printf '0o700\t%s' "$FROM_OWNER")" ] \
  || fail "(a) FROM did not leave /data/objects owned by $FROM_OWNER with mode 0700"
guard="$PROJECT-guard"
docker run -d --name "$guard" --label "$LABEL=$ID" --network none \
  --env-file "$WORK/store.env" -v "$VOLUME:/data" "$TO_IMAGE" >/dev/null
guard_failed() {
  printf '%s\n' "$logs" | tail -n 40 >&2
  fail "(a) $1"
}
logs=""
for _ in $(seq 1 180); do
  logs=$(docker logs "$guard" 2>&1 || true)
  ! grep -qxF -- "$GUARD_MESSAGE" <<<"$logs" || break
  sleep 1
done
grep -qxF -- "$GUARD_MESSAGE" <<<"$logs" \
  || guard_failed "TO's start on the MinIO tree does not log the migration message as one line"
# A wrapper that exited instead of waiting would be started again by
# supervisord within seconds, and log the message again.
sleep 5
logs=$(docker logs "$guard" 2>&1 || true)
logged=$(grep -cxF -- "$GUARD_MESSAGE" <<<"$logs" || true)
[ "$logged" -eq 1 ] \
  || guard_failed "the migration message was logged $logged times: the start wrapper did not wait"
[ "$(docker inspect --format '{{.State.Running}}' "$guard")" = true ] \
  || guard_failed "TO's container stopped on the MinIO tree"
procs=$(docker exec "$guard" sh -c 'cat /proc/[0-9]*/comm 2>/dev/null; true') \
  || guard_failed "cannot list the processes of TO's container"
! grep -qx versitygw <<<"$procs" || guard_failed "VersityGW runs on the MinIO tree"
docker rm -f "$guard" >/dev/null
tree "$VOLUME" objects --strict > "$WORK/after-guard.txt"
if ! cmp -s "$WORK/legacy-tree.txt" "$WORK/after-guard.txt"; then
  diff "$WORK/legacy-tree.txt" "$WORK/after-guard.txt" | head -n 20 >&2 || true
  fail "(a) the owner, mode, mtime or sha256 of something under /data/objects changed while TO started on it"
fi
pass "(a) TO's start on the MinIO tree logs the migration message, VersityGW does not start, and the owner, mode, mtime and sha256 of /data/objects and everything under it are unchanged"

# ---- (b) migrate, then read back through the new store ----------------------
rc=0
migrate_in "$WORK/install" "$PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-b.log" 2>&1 || rc=$?
cat "$WORK/migrate-b.log" >&2
[ "$rc" -eq 0 ] || fail "(b) migrate-object-store exited $rc"
on_volume "$VOLUME" 'test -f /data/objects-migration/DONE &&
  test -f /data/objects.minio-legacy/.minio.sys/format.json &&
  ! test -e /data/objects/.minio.sys && ! test -e /data/objects-v2' \
  || fail "(b) the trees are not in place after the migration"
# The copier translates MinIO's bucket policy into the equivalent VersityGW
# policy so public URLs return 200 and private prefixes stay 403 immediately.
check_to_store b /work/seed.json --policy equivalent
manifest_of > "$WORK/manifest-b.txt"
rows=$(wc -l < "$WORK/manifest-b.txt")
[ "$rows" -eq "$seeded" ] || fail "(b) the manifest has $rows rows for $seeded objects"
pass "(b) after the migration every seeded object reads back from VersityGW with the same sha256, size, content type and metadata ($(grep '^policy ' "$WORK/check-b.txt" | paste -sd ';' -))"

# ---- (c) a second run -------------------------------------------------------
rc=0
migrate_in "$WORK/install" "$PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-c.log" 2>&1 || rc=$?
cat "$WORK/migrate-c.log" >&2
[ "$rc" -eq 0 ] || fail "(c) a second migrate-object-store exited $rc"
grep -q "the migration is done already" "$WORK/migrate-c.log" \
  || fail "(c) a second migrate-object-store did not report the migration as done"
pass "(c) a second run changes nothing and exits 0"

# ---- (e) restore, then FROM reads every object ------------------------------
rc=0
migrate_in "$WORK/install" "$PROJECT" --restore-legacy --image "$TO_IMAGE" \
  > "$WORK/migrate-e.log" 2>&1 || rc=$?
cat "$WORK/migrate-e.log" >&2
[ "$rc" -eq 0 ] || fail "(e) migrate-object-store --restore-legacy exited $rc"
on_volume "$VOLUME" 'test -f /data/objects/.minio.sys/format.json &&
  test -d /data/objects.versity-post-migration &&
  test -f /data/objects-migration.restored/DONE && ! test -e /data/objects-migration' \
  || fail "(e) the MinIO tree is not back in place"
# /data/objects itself, as --restore-legacy left it (before the old MinIO's
# start sets its mode): the mode and owner it had before the migration.
tree "$VOLUME" objects --strict > "$WORK/restored-tree.txt"
[ "$(root_row "$WORK/restored-tree.txt")" = "$(root_row "$WORK/legacy-tree.txt")" ] \
  || fail "(e) /data/objects does not have its mode and owner from before the migration"
start_from_minio "$VOLUME" "$PROJECT-from"
if ! helper "$NET" "$TO_IMAGE" check --endpoint minio:9000 --seed /work/seed.json \
    --policy same > "$WORK/check-e.txt" 2>&1; then
  cat "$WORK/check-e.txt" >&2
  fail "(e) FROM's MinIO does not serve every seeded object after --restore-legacy"
fi
stop_container "$PROJECT-from"
tree "$VOLUME" objects --skip .minio.sys > "$WORK/restored-data.txt"
if ! cmp -s "$WORK/legacy-data.txt" "$WORK/restored-data.txt"; then
  diff "$WORK/legacy-data.txt" "$WORK/restored-data.txt" | head -n 20 >&2 || true
  fail "(e) MinIO's tree differs from before the migration"
fi
pass "(e) after --restore-legacy FROM's MinIO serves every seeded object, and its tree, /data/objects itself included, is as before"

# ---- (d) a copy stopped half way, then run again ----------------------------
migrate_in "$WORK/install" "$PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-d1.log" 2>&1 &
pid=$!
killed=""
deadline=$((SECONDS + 600))
while [ "$SECONDS" -lt "$deadline" ] && kill -0 "$pid" 2>/dev/null; do
  copier=$(docker ps -q --filter "label=$MIGRATION_LABEL=copy" \
    --filter "label=$MIGRATION_LABEL.volume=$VOLUME" || true)
  if [ -n "$copier" ]; then
    done_rows=$(docker exec "$copier" sh -c \
      'wc -l < /data/objects-migration/manifest.jsonl 2>/dev/null || echo 0' 2>/dev/null || echo 0)
    done_rows=${done_rows//[!0-9]/}
    if [ "${done_rows:-0}" -ge 25 ]; then
      docker kill "$copier" >/dev/null && killed=$done_rows
      break
    fi
  fi
  sleep 0.2
done
rc=0
wait "$pid" || rc=$?
cat "$WORK/migrate-d1.log" >&2
[ -n "$killed" ] || fail "(d) the copy was not stopped half way (raise OBJECT_MIGRATION_BULK)"
[ "$rc" -ne 0 ] || fail "(d) migrate-object-store reported success after its copier was killed"
on_volume "$VOLUME" 'test -f /data/objects/.minio.sys/format.json &&
  ! test -e /data/objects-migration/DONE' \
  || fail "(d) a stopped copy changed /data/objects"
rc=0
migrate_in "$WORK/install" "$PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-d2.log" 2>&1 || rc=$?
cat "$WORK/migrate-d2.log" >&2
[ "$rc" -eq 0 ] || fail "(d) migrate-object-store after a stopped copy exited $rc"
manifest_of > "$WORK/manifest-d.txt"
if ! cmp -s "$WORK/manifest-b.txt" "$WORK/manifest-d.txt"; then
  diff "$WORK/manifest-b.txt" "$WORK/manifest-d.txt" | head -n 20 >&2 || true
  fail "(d) the manifest after a stopped copy differs from (b)'s"
fi
check_to_store d /work/seed.json --policy equivalent
pass "(d) a copy killed after $killed objects continues on the next run and ends with (b)'s manifest"

# ---- (f) not enough free space ----------------------------------------------
# tmpfs keeps its files only while a container has it mounted: a holder keeps
# it mounted through the leg.
docker volume create --driver local --opt type=tmpfs --opt device=tmpfs --opt o=size=64m \
  --label "$LABEL=$ID" --label "com.docker.compose.project=$SMALL_PROJECT" \
  --label com.docker.compose.volume=app-data "$SMALL_VOLUME" >/dev/null
docker run -d --name "$PROJECT-holder" --label "$LABEL=$ID" --network none \
  -v "$SMALL_VOLUME:/data" --entrypoint sleep "$TO_IMAGE" infinity >/dev/null
make_project "$WORK/small" "$SMALL_PROJECT"
start_from_minio "$SMALL_VOLUME" "$PROJECT-from-small"
helper "$NET" "$FROM_IMAGE" seed --endpoint minio:9000 --out /work/seed-small.json \
  --no-large || fail "(f) seeding the small volume"
stop_container "$PROJECT-from-small"
tree "$SMALL_VOLUME" . > "$WORK/small-before.txt"
rc=0
migrate_in "$WORK/small" "$SMALL_PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-f.log" 2>&1 || rc=$?
cat "$WORK/migrate-f.log" >&2
[ "$rc" -eq 3 ] || fail "(f) migrate-object-store exited $rc on a volume without room, not 3"
grep -q "not enough free space on the volume" "$WORK/migrate-f.log" \
  || fail "(f) the refusal does not name the free space"
tree "$SMALL_VOLUME" . > "$WORK/small-after.txt"
cmp -s "$WORK/small-before.txt" "$WORK/small-after.txt" \
  || fail "(f) a refused migration changed the volume"
docker rm -f "$PROJECT-holder" >/dev/null
pass "(f) without room for the copy the migration is refused (exit 3) and the volume is unchanged"

# ---- (g) the old store changes between two runs -----------------------------
rc=0
migrate_in "$WORK/install" "$PROJECT" --restore-legacy --image "$TO_IMAGE" \
  > "$WORK/migrate-g0.log" 2>&1 || rc=$?
cat "$WORK/migrate-g0.log" >&2
[ "$rc" -eq 0 ] || fail "(g) migrate-object-store --restore-legacy exited $rc"
# A container started on the volume during the copy keeps the copy from the
# swap: the run stops with the copy verified (phase copied).
migrate_in "$WORK/install" "$PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-g1.log" 2>&1 &
pid=$!
busy=""
deadline=$((SECONDS + 600))
while [ "$SECONDS" -lt "$deadline" ] && kill -0 "$pid" 2>/dev/null; do
  copier=$(docker ps -q --filter "label=$MIGRATION_LABEL=copy" \
    --filter "label=$MIGRATION_LABEL.volume=$VOLUME" || true)
  if [ -n "$copier" ]; then
    docker run -d --name "$PROJECT-busy" --label "$LABEL=$ID" --network none \
      -v "$VOLUME:/data:ro" --entrypoint sleep "$TO_IMAGE" infinity >/dev/null
    busy=1
    break
  fi
  sleep 0.2
done
rc=0
wait "$pid" || rc=$?
cat "$WORK/migrate-g1.log" >&2
[ -n "$busy" ] || fail "(g) the copy was not found running (raise OBJECT_MIGRATION_BULK)"
[ "$rc" -eq 3 ] \
  || fail "(g) migrate-object-store exited $rc with a container on the volume before the swap, not 3"
grep -qF "before the swap: the app container or other containers run on $VOLUME" \
  "$WORK/migrate-g1.log" || fail "(g) the refusal before the swap does not name the containers"
on_volume "$VOLUME" 'test -f /data/objects/.minio.sys/format.json &&
  test -d /data/objects-v2 && ! test -e /data/objects-migration/DONE &&
  grep -q "\"phase\": \"copied\"" /data/objects-migration/state.json' \
  || fail "(g) the refused swap did not leave the verified copy beside MinIO's tree"
docker rm -f "$PROJECT-busy" >/dev/null
# Between the runs, through the old MinIO: one object written, one deleted.
start_from_minio "$VOLUME" "$PROJECT-from"
helper "$NET" "$FROM_IMAGE" mutate --endpoint minio:9000 --seed /work/seed.json \
  --out /work/seed-g.json --put drift/added.txt --delete small.txt \
  || fail "(g) writing and deleting through FROM's MinIO"
stop_container "$PROJECT-from"
rc=0
migrate_in "$WORK/install" "$PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-g2.log" 2>&1 || rc=$?
cat "$WORK/migrate-g2.log" >&2
[ "$rc" -eq 0 ] || fail "(g) migrate-object-store after the old store changed exited $rc"
grep -q "copy records of objects the old store does not hold now were removed" \
  "$WORK/migrate-g2.log" || fail "(g) the rerun did not take the deleted object out of the copy"
on_volume "$VOLUME" 'test -f /data/objects-migration/DONE &&
  ! test -e /data/objects/.minio.sys && ! test -e /data/objects/futureagi/small.txt &&
  test -f /data/objects/futureagi/drift/added.txt' \
  || fail "(g) the swapped-in tree does not hold the new object without the deleted one"
check_to_store g /work/seed-g.json --policy equivalent
pass "(g) after a run stopped at the swap, an object written and one deleted through the old MinIO: the next run copies the new one, drops the deleted one, and swaps in a tree with exactly the old store's objects"

# ---- (h) older versions of files --------------------------------------------
docker volume create --label "$LABEL=$ID" --label "com.docker.compose.project=$VERSIONS_PROJECT" \
  --label com.docker.compose.volume=app-data "$VERSIONS_VOLUME" >/dev/null
make_project "$WORK/versions" "$VERSIONS_PROJECT"
start_from_minio "$VERSIONS_VOLUME" "$PROJECT-from-versions"
helper "$NET" "$FROM_IMAGE" versions --endpoint minio:9000 --out /work/seed-versions.json \
  || fail "(h) writing files with older versions"
stop_container "$PROJECT-from-versions"
tree "$VERSIONS_VOLUME" objects --skip .minio.sys > "$WORK/versions-before.txt"
rc=0
migrate_in "$WORK/versions" "$VERSIONS_PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" \
  > "$WORK/migrate-h1.log" 2>&1 || rc=$?
cat "$WORK/migrate-h1.log" >&2
[ "$rc" -eq 3 ] || fail "(h) migrate-object-store exited $rc on a bucket with older versions, not 3"
grep -q "holds 3 older versions and 1 delete marker that --latest-only would drop" "$WORK/migrate-h1.log" \
  || fail "(h) the refusal does not count the 3 older versions and the delete marker"
on_volume "$VERSIONS_VOLUME" '! test -e /data/objects.minio-legacy && ! test -e /data/objects-migration/DONE' \
  || fail "(h) a refused migration swapped the trees"
rc=0
migrate_in "$WORK/versions" "$VERSIONS_PROJECT" --to-image "$TO_IMAGE" --from-image "$FROM_IMAGE" --latest-only \
  > "$WORK/migrate-h2.log" 2>&1 || rc=$?
cat "$WORK/migrate-h2.log" >&2
[ "$rc" -eq 0 ] || fail "(h) migrate-object-store --latest-only exited $rc"
tree "$VERSIONS_VOLUME" objects.minio-legacy --skip .minio.sys > "$WORK/versions-after.txt"
cmp -s "$WORK/versions-before.txt" "$WORK/versions-after.txt" \
  || fail "(h) MinIO's tree does not keep every version after the migration"
VOLUME="$VERSIONS_VOLUME" check_to_store h /work/seed-versions.json --policy same-or-absent
pass "(h) older versions and a delete marker are counted and refused; --latest-only moves the current files and leaves every version in MinIO's tree"
