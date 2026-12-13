#!/usr/bin/env bash
# Stored files of a running Standalone install, read from the Docker host the
# way a browser on it reads them: through the published object-storage port.
#
# Run it in the install's directory (docker compose finds the stack there)
# once the app is healthy; scripts/install-smoke.sh runs it as
# smoke_object_reads. It seeds, with the app's own code in the app container:
#   - one text object under a public key and the same under agent-fix/,
#     uploaded with the app's storage client after ensure_bucket, as every
#     upload is;
#   - one PNG through upload_image_to_s3 under images/<id>/<uuid>, the call
#     that stores a dataset's image cells (model_hub/views/develop_dataset.py);
# and takes the URLs the app hands out for them: get_object_url for the
# objects and the image, get_presigned_object_url for the agent-fix/ object.
# Each is then fetched from this host without credentials, and must answer:
#   public object                       200 with the seeded body
#   agent-fix/ object, unsigned         403
#   agent-fix/ object, presigned        200 with the seeded body
#   dataset image                       200, image/png, the seeded bytes
# and, in the app container, the agent-fix/ object read with the app's own
# signed request returns the seeded body.
# Every URL must start with OBJECT_READS_BASE, by default MINIO_URL's default
# http://localhost:${MINIO_API_PORT:-9005}: the port published on the host.
# The seeded objects are removed afterwards.
#
# Exit 0 when all five hold; otherwise 1, naming each that did not on stderr.
set -euo pipefail

service=${OBJECT_READS_SERVICE:-app}
base=${OBJECT_READS_BASE:-http://localhost:${MINIO_API_PORT:-9005}}
seed=${OBJECT_READS_SEED:-$(date +%s)-$$}
body="futureagi object reads $seed"
# A 1x1 PNG.
png=iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==

work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/object-reads.XXXXXX")
trap 'rm -rf "$work"' EXIT

seed_code='
import json
import os
import uuid
from io import BytesIO

from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage import upload_image_to_s3
from tfc.utils.storage_client import (
    ensure_bucket,
    get_object_url,
    get_presigned_object_url,
    get_storage_client,
)

seed = os.environ["OBJECT_READS_SEED"]
body = os.environ["OBJECT_READS_BODY"].encode()
bucket = UPLOAD_BUCKET_NAME
client = get_storage_client()
ensure_bucket(client, bucket)
public_key = f"object-reads/{seed}.txt"
private_key = f"agent-fix/object-reads/{seed}.txt"
for key in (public_key, private_key):
    client.put_object(
        bucket, key, BytesIO(body), len(body), content_type="text/plain"
    )
image_key = f"images/object-reads-{seed}/{uuid.uuid4()}"
image = upload_image_to_s3(os.environ["OBJECT_READS_PNG"], object_key=image_key)
# The app reads agent-fix/ objects with requests signed by its own keys, as
# agent contracts and code archives do; the bucket policy must not refuse it.
try:
    response = client.get_object(bucket, private_key)
    try:
        signed = "ok" if response.read() == body else "other content"
    finally:
        response.close()
        response.release_conn()
except Exception as exc:
    code = getattr(exc, "code", "")
    signed = f"refused: {type(exc).__name__} {code}".strip()
print(
    "OBJECT_READS "
    + json.dumps(
        {
            "keys": [public_key, private_key, image_key],
            "public": get_object_url(bucket, public_key),
            "private": get_object_url(bucket, private_key),
            "presigned": get_presigned_object_url(bucket, private_key),
            "image": image,
            "signed": signed,
        }
    )
)
'

cleanup_code='
import json
import os

from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import get_storage_client

client = get_storage_client()
for key in json.loads(os.environ["OBJECT_READS_KEYS"]):
    client.remove_object(UPLOAD_BUCKET_NAME, key)
'

# Output shown on failure keeps no signature, credential or access key: query
# strings, X-Amz-* values and the S3 error fields that echo them are replaced.
redact() {
  sed -E \
    -e 's/\?[^[:space:]"<>]*/?[redacted]/g' \
    -e 's/(X-Amz-[A-Za-z]+=)[^&[:space:]"<>]*/\1[redacted]/g' \
    -e 's#<(AWSAccessKeyId|StringToSign|StringToSignBytes|CanonicalRequest|CanonicalRequestBytes|SignatureProvided)>[^<]*</#<\1>[redacted]</#g'
}

if ! docker compose exec -T -e NO_STARTUP_DB_MUTATIONS=false -e ALLOW_OPERATOR_SHELL=true \
    -e OBJECT_READS_SEED="$seed" -e OBJECT_READS_BODY="$body" \
    -e OBJECT_READS_PNG="$png" "$service" python manage.py shell -c "$seed_code" \
    > "$work/seed.log" 2>&1; then
  echo "seeding objects in the $service container failed:" >&2
  tail -n 40 "$work/seed.log" | redact >&2
  exit 1
fi
seeded=$(grep '^OBJECT_READS ' "$work/seed.log" | tail -n 1 || true)
seeded=${seeded#OBJECT_READS }
if [ -z "$seeded" ] || ! jq -e 'type == "object"' >/dev/null 2>&1 <<<"$seeded"; then
  echo "seeding objects in the $service container printed no URLs:" >&2
  tail -n 40 "$work/seed.log" | redact >&2
  exit 1
fi

printf '%s' "$body" > "$work/body"
printf '%s' "$png" | base64 -d > "$work/image"

failures=()

# what, url, status, file the body must equal (or empty), content type the
# answer must have (or empty)
expect() {
  local what=$1 url=$2 status=$3 file=$4 type=$5 got code answer
  case $url in
    "$base"/*) ;;
    *)
      failures+=("$what: ${url%%\?*} is not under $base, the port published on this host")
      return
      ;;
  esac
  rm -f "$work/got" "$work/curl.err"
  got=$(curl -sS --noproxy '*' --max-time 30 -o "$work/got" \
    -w '%{http_code} %{content_type}' "$url" 2>"$work/curl.err" || true)
  code=${got%% *}
  if [ "$code" != "$status" ]; then
    answer=$({ cat "$work/got" "$work/curl.err" | tr -s '\n' ' ' | redact | head -c 300; } 2>/dev/null || true)
    failures+=("$what: answered ${code:-nothing}, wanted $status: $answer")
  elif [ -n "$file" ] && ! cmp -s "$file" "$work/got"; then
    failures+=("$what: answered $status with other content than was stored")
  elif [ -n "$type" ] && [ "${got#* }" != "$type" ] && [[ "${got#* }" != "$type;"* ]]; then
    failures+=("$what: answered content type ${got#* }, wanted $type")
  else
    echo "PASS  $what: $status"
  fi
}

expect "public object, unsigned" "$(jq -r .public <<<"$seeded")" 200 "$work/body" ""
expect "agent-fix/ object, unsigned" "$(jq -r .private <<<"$seeded")" 403 "" ""
expect "agent-fix/ object, presigned" "$(jq -r .presigned <<<"$seeded")" 200 "$work/body" ""
expect "dataset image, unsigned" "$(jq -r .image <<<"$seeded")" 200 "$work/image" image/png
signed=$(jq -r '.signed // "not reported"' <<<"$seeded")
if [ "$signed" = ok ]; then
  echo "PASS  agent-fix/ object, signed by the app: read"
else
  failures+=("agent-fix/ object, signed by the app in the $service container: $signed")
fi

docker compose exec -T -e NO_STARTUP_DB_MUTATIONS=false -e ALLOW_OPERATOR_SHELL=true \
  -e OBJECT_READS_KEYS="$(jq -c .keys <<<"$seeded")" "$service" \
  python manage.py shell -c "$cleanup_code" > "$work/cleanup.log" 2>&1 \
  || echo "removing the seeded objects failed (ignored): $(tail -n 5 "$work/cleanup.log" | redact)" >&2

if [ ${#failures[@]} -gt 0 ]; then
  printf 'FAIL  %s\n' "${failures[@]}" >&2
  exit 1
fi
