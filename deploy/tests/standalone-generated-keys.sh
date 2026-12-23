#!/usr/bin/env bash
# The bundled object storage's generated keys, end to end, on a Standalone
# container of its own. scripts/install-smoke.sh runs it in the Standalone
# install job (smoke_generated_keys):
#
#   deploy/tests/standalone-generated-keys.sh [IMAGE]
#
# IMAGE (default futureagi/standalone:local, the image the job built) starts as
# `cp .env.example .env && docker compose up -d` starts the app container: with
# the environment docker compose resolves for the app service from this
# checkout's docker-compose.yml and .env.example (the user "futureagi", the
# CHANGEME- placeholder as MINIO_ROOT_PASSWORD and S3_SECRET_KEY), the
# service's capabilities, security options and process limit, the image's own
# entrypoint, and a volume of its own. It gets no network and no published
# ports: what is checked runs inside the container (bin/start, the object
# storage behind nginx on :9005, and the app's Python code). Postgres and
# ClickHouse are not started, so the bootstrap keeps waiting for them and the
# API does not start; neither is needed here.
#
#   1. bin/start wrote /data/secrets/object-storage with mode 0640, owned by
#      root:futureagi, in a 0750 root:futureagi directory, and neither the
#      code-evals user (sandbox) nor the object-storage user (objects) can read it.
#   2. As the app's user, in a process bin/start did not launch (docker exec,
#      like `docker compose exec`), the app's settings switch the placeholder
#      keys to the ones in the file, and the app's storage client creates the
#      upload bucket, writes an object and reads it back. The placeholder keys
#      themselves are refused by the store.
#   3. After `docker restart`, bin/start logged the generated keys once only,
#      the file is byte for byte the same (sha256, compared, never printed)
#      and still 0640 root:futureagi, and the app reads the object written
#      before the restart.
#
# Prints no keys and no hash of them. The container and its volume carry a
# label and are removed at the end. Exit 0 when every check holds; otherwise
# 1, naming the first that did not on stderr.
set -euo pipefail

ROOT=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
IMAGE=${1:-futureagi/standalone:local}
KEYS=/data/secrets/object-storage
WAIT=${GENERATED_KEYS_WAIT_SECONDS:-180}
ID="genkeys$$"
NAME="fagi-generated-keys-$ID"
VOLUME="$NAME-data"
LABEL=ai.futureagi.generated-keys-check
OBJECT="generated-keys/$ID.txt"
BODY="futureagi generated keys $ID"
GENERATED_MESSAGE="uses keys generated for this install, kept in $KEYS"
WORK=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/generated-keys.XXXXXX")

summary() {
  [ -z "${GITHUB_STEP_SUMMARY:-}" ] \
    || printf -- '- %s: %s\n' "$1" "$2" >> "$GITHUB_STEP_SUMMARY"
}
pass() {
  echo "PASS  $*"
  summary PASS "generated object storage keys: $*"
}
fail() {
  echo "FAIL  $*" >&2
  summary FAIL "generated object storage keys: $*"
  exit 1
}

# Output shown on failure keeps no key, signature or credential.
redact() {
  sed -E \
    -e 's/(access_key|secret_key)=[^[:space:]]*/\1=[redacted]/g' \
    -e 's/(Credential=)[^,[:space:]]*/\1[redacted]/g' \
    -e 's/\?[^[:space:]"<>]*/?[redacted]/g' \
    -e 's/(X-Amz-[A-Za-z]+=)[^&[:space:]"<>]*/\1[redacted]/g' \
    -e 's#<(AWSAccessKeyId|StringToSign|StringToSignBytes|CanonicalRequest|CanonicalRequestBytes|SignatureProvided)>[^<]*</#<\1>[redacted]</#g'
}

cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm -f "$VOLUME" >/dev/null 2>&1 || true
  rm -rf "$WORK" 2>/dev/null || true
}
trap cleanup EXIT

show_logs() {
  docker logs --tail 40 "$NAME" 2>&1 | redact >&2 || true
}

command -v jq >/dev/null 2>&1 || fail "jq is not installed"
docker image inspect "$IMAGE" >/dev/null 2>&1 || fail "there is no image $IMAGE"

# ---- the app service as docker compose resolves it from .env.example --------
mkdir -p "$WORK/install"
cp "$ROOT/docker-compose.yml" "$WORK/install/docker-compose.yml"
cp "$ROOT/.env.example" "$WORK/install/.env"
if ! (cd "$WORK/install" && env -u COMPOSE_FILE -u COMPOSE_PROFILES -u COMPOSE_ENV_FILES \
    -u MINIO_ROOT_USER -u MINIO_ROOT_PASSWORD -u S3_ACCESS_KEY -u S3_SECRET_KEY \
    COMPOSE_PROJECT_NAME="$NAME" docker compose config --format json) \
    > "$WORK/compose.json" 2> "$WORK/compose.err"; then
  fail "docker compose cannot resolve docker-compose.yml with .env.example: $(tail -n 5 "$WORK/compose.err" | redact)"
fi
app_env() {
  jq -r --arg name "$1" '.services.app.environment[$name] // ""' "$WORK/compose.json"
}
user=$(app_env MINIO_ROOT_USER)
password=$(app_env MINIO_ROOT_PASSWORD)
if [ "$user" != futureagi ] || [ "$(app_env S3_ACCESS_KEY)" != futureagi ] \
    || [[ "$password" != CHANGEME-* ]] || [ "$(app_env S3_SECRET_KEY)" != "$password" ]; then
  fail "with .env.example, docker compose does not give the app the default user and a CHANGEME- placeholder password, the keys this check starts from"
fi
(
  umask 077
  jq -r '.services.app.environment // {} | to_entries[]
    | select(.value != null) | select(.value | tostring | test("\n") | not)
    | "\(.key)=\(.value)"' "$WORK/compose.json" > "$WORK/app.env"
)
run_args=()
while IFS= read -r value; do
  run_args+=(--cap-drop "$value")
done < <(jq -r '.services.app.cap_drop[]?' "$WORK/compose.json")
while IFS= read -r value; do
  run_args+=(--cap-add "$value")
done < <(jq -r '.services.app.cap_add[]?' "$WORK/compose.json")
while IFS= read -r value; do
  run_args+=(--security-opt "$value")
done < <(jq -r '.services.app.security_opt[]?' "$WORK/compose.json")
pids=$(jq -r '.services.app.pids_limit // ""' "$WORK/compose.json")
[ -z "$pids" ] || run_args+=(--pids-limit "$pids")

# ---- start ------------------------------------------------------------------
docker volume create --label "$LABEL=$ID" "$VOLUME" >/dev/null
docker run -d --name "$NAME" --label "$LABEL=$ID" --network none \
  --env-file "$WORK/app.env" "${run_args[@]}" -v "$VOLUME:/data" "$IMAGE" >/dev/null \
  || fail "cannot start a container of $IMAGE"

# The object storage, through nginx on :9005 as the app reaches it.
store_answers() {
  docker exec "$NAME" python -I -S -c "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:9005/minio/health/live', timeout=5).close()" \
    >/dev/null 2>&1
}
# when: waits until the object storage answers, at most WAIT seconds.
wait_for_store() {
  local deadline=$((SECONDS + WAIT))
  until store_answers; do
    if [ "$(docker inspect --format '{{.State.Running}}' "$NAME" 2>/dev/null)" != true ]; then
      show_logs
      fail "$1: the container stopped"
    fi
    if (( SECONDS >= deadline )); then
      show_logs
      fail "$1: the object storage did not answer on :9005 within ${WAIT}s"
    fi
    sleep 2
  done
}

# when: the key file and its directory have their owner and mode.
check_modes() {
  local modes
  modes=$(docker exec "$NAME" stat -c '%a %U:%G' "$KEYS" "$(dirname "$KEYS")" 2>&1) \
    || fail "$1: no $KEYS ($(redact <<<"$modes" | head -c 300))"
  [ "$modes" = "$(printf '640 root:futureagi\n750 root:futureagi')" ] \
    || fail "$1: $KEYS and its directory are '$(paste -sd ',' - <<<"$modes")', wanted 640 root:futureagi in a 750 root:futureagi directory"
}

key_file_hash() {
  docker exec "$NAME" sha256sum "$KEYS" | cut -d' ' -f1
}

# Run as the app's user from /app/backend. The process starts with the
# container's environment (the placeholder keys); importing the settings
# applies the keys file, as in every process of the app.
probe_code='
import json
import os
from io import BytesIO

shipped = (os.environ.get("S3_ACCESS_KEY", ""), os.environ.get("S3_SECRET_KEY", ""))

from minio import Minio
from minio.error import S3Error

from tfc.settings.bundled_object_storage import is_shipped_key, read_keys
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import ensure_bucket, get_storage_client

step = os.environ["GENERATED_KEYS_STEP"]
key = os.environ["GENERATED_KEYS_OBJECT"]
body = os.environ["GENERATED_KEYS_BODY"].encode()
bucket = UPLOAD_BUCKET_NAME
keys = read_keys()
report = {
    "started_with_shipped_keys": all(is_shipped_key(value) for value in shipped),
    "keys_file": "read" if keys else "unreadable",
    "signs_with_file_keys": keys is not None
    and (os.environ.get("S3_ACCESS_KEY"), os.environ.get("S3_SECRET_KEY")) == keys,
}


def verdict(call):
    try:
        return call()
    except S3Error as exc:
        return f"refused: S3Error {exc.code}"
    except Exception as exc:
        return f"failed: {type(exc).__name__}"


client = get_storage_client()


def write():
    ensure_bucket(client, bucket)
    client.put_object(
        bucket, key, BytesIO(body), len(body), content_type="text/plain"
    )
    return "ok"


def read():
    response = client.get_object(bucket, key)
    try:
        data = response.read()
    finally:
        response.close()
        response.release_conn()
    return "ok" if data == body else "other content"


def remove():
    client.remove_object(bucket, key)
    return "ok"


def shipped_keys():
    other = Minio(
        "127.0.0.1:9005",
        access_key=shipped[0],
        secret_key=shipped[1],
        secure=False,
        region="us-east-1",
    )
    other.bucket_exists(bucket)
    return "accepted"


if step == "write":
    report["write"] = verdict(write)
report["read"] = verdict(read)
if step == "read":
    report["remove"] = verdict(remove)
report["shipped_keys"] = verdict(shipped_keys)
print("GENERATED_KEYS " + json.dumps(report))
'

# when, step (write or read): runs the probe and checks its report.
probe() {
  local when=$1 step=$2 log="$WORK/probe-$2.log" report value
  docker exec -u futureagi -w /app/backend -e HOME=/home/futureagi \
    -e GENERATED_KEYS_STEP="$step" -e GENERATED_KEYS_OBJECT="$OBJECT" \
    -e GENERATED_KEYS_BODY="$BODY" "$NAME" python -c "$probe_code" > "$log" 2>&1 || true
  report=$(grep '^GENERATED_KEYS ' "$log" | tail -n 1 || true)
  report=${report#GENERATED_KEYS }
  if [ -z "$report" ] || ! jq -e 'type == "object"' >/dev/null 2>&1 <<<"$report"; then
    tail -n 30 "$log" | redact >&2
    fail "$when: the app's code in the container printed no report"
  fi
  jq -e '.started_with_shipped_keys == true' >/dev/null <<<"$report" \
    || fail "$when: the app's process did not start with the placeholder keys, so this run does not check the generated ones"
  value=$(jq -r '.keys_file' <<<"$report")
  [ "$value" = read ] || fail "$when: the app's user could not read a key pair from $KEYS"
  jq -e '.signs_with_file_keys == true' >/dev/null <<<"$report" \
    || fail "$when: the app's settings did not switch S3_ACCESS_KEY and S3_SECRET_KEY to the keys in $KEYS"
  if [ "$step" = write ]; then
    value=$(jq -r '.write' <<<"$report")
    [ "$value" = ok ] || fail "$when: the app could not create the bucket and write an object: $value"
  fi
  value=$(jq -r '.read' <<<"$report")
  [ "$value" = ok ] || fail "$when: the app could not read the object back: $value"
  value=$(jq -r '.shipped_keys' <<<"$report")
  [[ "$value" == "refused: S3Error"* ]] \
    || fail "$when: the object storage answered the placeholder keys with '$value', wanted a refusal"
}

# ---- first start ------------------------------------------------------------
wait_for_store "first start"
check_modes "first start"
if docker exec -u sandbox "$NAME" cat "$KEYS" >/dev/null 2>&1; then
  fail "the code-evals user (sandbox) can read $KEYS"
fi
if docker exec -u objects "$NAME" cat "$KEYS" >/dev/null 2>&1; then
  fail "the object-storage user (objects) can read $KEYS"
fi
pass "first start: bin/start wrote $KEYS (0640 root:futureagi, in a 0750 directory); sandbox and objects users cannot read it"
hash_before=$(key_file_hash) || fail "cannot hash $KEYS"
[ -n "$hash_before" ] || fail "cannot hash $KEYS"
probe "first start" write
pass "first start: the app's user signs with the generated keys and writes and reads an object; the placeholder keys are refused"

# ---- restart ----------------------------------------------------------------
docker restart -t 30 "$NAME" >/dev/null || fail "docker restart failed"
wait_for_store "after a restart"
check_modes "after a restart"
hash_after=$(key_file_hash) || fail "after a restart: cannot hash $KEYS"
[ "$hash_after" = "$hash_before" ] || fail "after a restart: $KEYS changed"
logged=$(docker logs "$NAME" 2>&1 | grep -cF -- "$GENERATED_MESSAGE" || true)
[ "$logged" = 1 ] \
  || fail "after a restart: bin/start logged generating keys $logged times, wanted once (on the first start)"
probe "after a restart" read
pass "after a restart: the same key file (0640 root:futureagi), and the app reads the object written before it"
