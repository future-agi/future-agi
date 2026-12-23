# shellcheck shell=bash
# Standalone legacy MinIO object-store guard shared by bin/install.
#
# Reuses the same read-only preflight probe that bin/update apply runs
# (/opt/futureagi/bin/migrate_objects.py preflight --data /data inside the
# target standalone image, with the app-data volume mounted read-only).
# Stops before `docker compose up -d` when the volume still holds unmigrated
# MinIO data or an interrupted swap, leaving the previous release running and
# naming the exact migration command to run.
#
# Expects DC, ROOT, say, and die from bin/install.

OBJECT_MIGRATION_SCRIPT="deploy/standalone/migrate-object-store"
OBJECT_MIGRATION_COPIER="/opt/futureagi/bin/migrate_objects.py"

# Read services.app.environment.{STORAGE_BACKEND,STORAGE_BUNDLED} and
# volumes.app-data.name from `docker compose config` YAML output.
# Prints three lines: backend=<val>, bundled=<val>, volume=<val>.
# Values are never secret and stay inside the awk pipeline.
standalone_object_store_facts() { # PROJECT_NAME
  local project_name="$1"
  $DC config 2>/dev/null | awk -v project="$project_name" '
    function unquote(s) {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", s)
      if ((substr(s, 1, 1) == "\"" && substr(s, length(s), 1) == "\"") ||
          (substr(s, 1, 1) == "'"'"'" && substr(s, length(s), 1) == "'"'"'")) {
        s = substr(s, 2, length(s) - 2)
      }
      return s
    }
    /^services:/ { section = "services"; in_app = 0; in_env = 0; next }
    /^volumes:/  { section = "volumes"; in_app_data = 0; next }
    /^[^[:space:]]/ { section = ""; in_app = 0; in_env = 0; in_app_data = 0; next }

    section == "services" && /^  [^[:space:]]/ {
      svc = $1; sub(/:$/, "", svc)
      in_app = (svc == "app")
      in_env = 0
      next
    }
    section == "services" && in_app && /^    environment:/ { in_env = 1; next }
    section == "services" && in_app && /^    [^[:space:]]/ { in_env = 0; next }
    section == "services" && in_app && in_env && /^      STORAGE_BACKEND:/ {
      val = $0; sub(/^      STORAGE_BACKEND:[[:space:]]*/, "", val)
      backend = tolower(unquote(val))
      next
    }
    section == "services" && in_app && in_env && /^      STORAGE_BUNDLED:/ {
      val = $0; sub(/^      STORAGE_BUNDLED:[[:space:]]*/, "", val)
      bundled = tolower(unquote(val))
      next
    }

    section == "volumes" && /^  [^[:space:]]/ {
      vol = $1; sub(/:$/, "", vol)
      in_app_data = (vol == "app-data")
      next
    }
    section == "volumes" && in_app_data && /^    name:/ {
      val = $0; sub(/^    name:[[:space:]]*/, "", val)
      volume = unquote(val)
      next
    }

    END {
      if (volume == "" && project != "") volume = project "_app-data"
      print "backend=" backend
      print "bundled=" bundled
      print "volume=" volume
    }
  '
}

# Quote a single argument for copy-pasting into POSIX shells when needed.
object_store_shell_quote() {
  local value="$1"
  if [[ "$value" =~ ^[A-Za-z0-9_./:@+-]+$ ]]; then
    printf '%s' "$value"
  else
    printf "'%s'" "${value//\'/\'\\\'\'}"
  fi
}

# Stop a Standalone install/upgrade before `docker compose up -d` when the
# app-data volume still holds unmigrated MinIO data. Fresh installs (no volume
# yet or empty /data/objects) and already-migrated installs return 0 cleanly.
check_standalone_legacy_object_store() { # APP_IMAGE PROJECT_NAME RETRY_CMD
  local app_image="$1" project_name="$2" retry_cmd="$3"
  local script_path="${ROOT:-.}/${OBJECT_MIGRATION_SCRIPT}"
  if [[ ! -f "$script_path" ]]; then
    return 0
  fi

  local facts backend="" bundled="" volume="" key value
  facts=$(standalone_object_store_facts "$project_name" || true)
  while IFS='=' read -r key value; do
    case "$key" in
      backend) backend="$value" ;;
      bundled) bundled="$value" ;;
      volume) volume="$value" ;;
    esac
  done <<<"$facts"

  if [[ "$backend" != "minio" || "$bundled" != "true" ]]; then
    return 0
  fi

  local display_image="${app_image:-futureagi/standalone:<release>}"
  local quoted_image migrate_cmd
  quoted_image=$(object_store_shell_quote "$display_image")
  migrate_cmd="${OBJECT_MIGRATION_SCRIPT} --to-image ${quoted_image}"
  local then_msg="This run changed nothing on the volume and restarted nothing. Move them with \`${migrate_cmd}\` (it checks for older object versions before stopping the app, keeps MinIO's files, and prints --latest-only if needed; INSTALLATION.md › Upgrading), then run \`${retry_cmd}\` again."

  if [[ -z "$app_image" || -z "$volume" || ! "$volume" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$ ]]; then
    die "Cannot check the app-data volume for files of the earlier bundled object store (MinIO): the Compose configuration names no app image or valid app-data volume. ${then_msg}"
  fi

  local inspect_err inspect_rc=0
  inspect_err=$(docker volume inspect --format '{{.Name}}' "$volume" 2>&1 >/dev/null) || inspect_rc=$?
  if (( inspect_rc != 0 )); then
    if [[ "$(printf '%s' "$inspect_err" | tr '[:upper:]' '[:lower:]')" == *"no such volume"* ]]; then
      return 0
    fi
    die "Cannot check the app-data volume (${volume}) for files of the earlier bundled object store (MinIO): ${inspect_err:-exit code ${inspect_rc}}. ${then_msg}"
  fi

  say "  Checking the app-data volume (${volume}) for files of the earlier bundled object store (MinIO)"

  local probe_out_file probe_err_file probe_rc=0
  probe_out_file=$(mktemp "${TMPDIR:-/tmp}/fagi-objprobe-out.XXXXXX")
  probe_err_file=$(mktemp "${TMPDIR:-/tmp}/fagi-objprobe-err.XXXXXX")
  docker run --rm --pull never --network none --read-only --user 0:0 \
    --label ai.futureagi.object-migration=probe \
    --mount "type=volume,src=${volume},dst=/data,readonly,volume-nocopy" \
    --entrypoint python "$app_image" -I -B "$OBJECT_MIGRATION_COPIER" preflight --data /data \
    >"$probe_out_file" 2>"$probe_err_file" || probe_rc=$?

  local probe_out probe_err
  probe_out=$(cat "$probe_out_file" 2>/dev/null || true)
  probe_err=$(cat "$probe_err_file" 2>/dev/null || true)
  rm -f -- "$probe_out_file" "$probe_err_file"

  local status=""
  while IFS='=' read -r key value; do
    if [[ "$key" == "status" ]]; then
      status="${value%$'\r'}"
    fi
  done <<<"$probe_out"

  if (( probe_rc == 0 )) && [[ "$status" == "nothing" || "$status" == "done" ]]; then
    return 0
  fi

  # A target image pinned to an older MinIO release has neither the copier
  # nor STORAGE_BUNDLED_SERVER=versitygw; it still serves MinIO's tree.
  if (( probe_rc == 2 )) && [[ "$probe_err" == *"$OBJECT_MIGRATION_COPIER"* && "$probe_err" == *"No such file"* ]]; then
    local image_env
    image_env=$(docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$app_image" 2>/dev/null || true)
    if ! printf '%s\n' "$image_env" | grep -qx 'STORAGE_BUNDLED_SERVER=versitygw'; then
      return 0
    fi
  fi

  if (( probe_rc == 0 )) && [[ "$status" == "copy" || "$status" == "swap" ]]; then
    local what="this release's object store does not serve them"
    if [[ "$status" == "swap" ]]; then
      what="a migration of them stopped part way through its swap; the same command finishes it"
    fi
    die "The app-data volume (${volume}) still holds the files of the object store earlier releases bundled (MinIO), and ${what}: started now, uploads and every stored file (dataset images and audio, knowledge base documents, attachments, exports) would stay unavailable. ${then_msg}"
  fi

  local last_err="" line
  while IFS= read -r line; do
    line="${line%$'\r'}"
    if [[ -n "${line//[[:space:]]/}" ]]; then
      last_err="$line"
    fi
  done <<<"$probe_err"

  local detail
  if (( probe_rc != 0 )); then
    detail="exit code ${probe_rc}${last_err:+: ${last_err}}"
  else
    detail="unexpected answer '${status:-none}'"
  fi
  die "Checking the app-data volume (${volume}) for files of the earlier bundled object store (MinIO) did not answer (${detail}); this release's object store stays off while they are there. ${then_msg}"
}
