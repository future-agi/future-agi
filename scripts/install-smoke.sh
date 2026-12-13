# shellcheck shell=bash
# Checks against an install running on this machine, shared by the install
# smoke test and the upgrade job in .github/workflows/standalone-ci.yml.
# Source it, then call the functions. They read FAGI_ADMIN_EMAIL and
# FAGI_ADMIN_PASSWORD (the account ./bin/install created), SMOKE_API and
# SMOKE_OTLP, and keep their scratch files in RUNNER_TEMP.

SMOKE_API=${SMOKE_API:-http://127.0.0.1:8000}
SMOKE_OTLP=${SMOKE_OTLP:-http://127.0.0.1:4318}

# >>> object store migration rehearsal >>>
# In the Standalone install job (GITHUB_JOB=standalone-install), sourcing this
# file also runs deploy/tests/standalone_object_migration_rehearsal.sh once:
# deploy/standalone/migrate-object-store from v1.66.0's MinIO to the image the
# job built, on containers, networks and volumes of its own (the install the
# smoke test checks is left alone). Sourcing fails when the rehearsal does.
# Every other job and caller only gets the functions below;
# FAGI_OBJECT_MIGRATION_REHEARSAL=skip skips it.
if [ "${GITHUB_JOB:-}" = standalone-install ] \
    && [ "${FAGI_OBJECT_MIGRATION_REHEARSAL:-}" != skip ] \
    && [ "${FAGI_OBJECT_MIGRATION_REHEARSAL:-}" != done ]; then
  export FAGI_OBJECT_MIGRATION_REHEARSAL=done
  if ! bash "$(dirname -- "${BASH_SOURCE[0]}")/../deploy/tests/standalone_object_migration_rehearsal.sh"; then
    echo "::error::object store migration rehearsal failed (deploy/tests/standalone_object_migration_rehearsal.sh)" >&2
    return 1 2>/dev/null || exit 1
  fi
fi
# <<< object store migration rehearsal <<<

# seconds, command...: rerun the command until it succeeds
eventually() {
  local deadline=$((SECONDS + $1))
  shift
  until "$@"; do
    (( SECONDS < deadline )) || return 1
    sleep 5
  done
}

# Prints an access token for the account (POST /accounts/token/).
smoke_sign_in() {
  curl -fsS --max-time 30 -X POST "$SMOKE_API/accounts/token/" \
      -H 'Content-Type: application/json' \
      -d "$(jq -n --arg email "$FAGI_ADMIN_EMAIL" --arg password "$FAGI_ADMIN_PASSWORD" '{$email, $password}')" \
    | jq -er '.access'
}

# token: prints the account's API key, then its secret key (GET /accounts/keys/).
smoke_keys() {
  curl -fsS --max-time 30 "$SMOKE_API/accounts/keys/" -H "Authorization: Bearer $1" \
    | jq -er '.data | select(.api_key and .secret_key) | .api_key, .secret_key'
}

# project, API key, secret key: sends a two-span OTLP/HTTP trace (an agent run
# with one LLM call answering "Paris") to fi-collector, which must answer 200.
smoke_send_trace() {
  local project=$1 api_key=$2 secret_key=$3 start code
  start=$(date +%s%N)
  jq -n --arg trace "$(openssl rand -hex 16)" --arg root "$(openssl rand -hex 8)" \
    --arg child "$(openssl rand -hex 8)" --arg project "$project" \
    --arg t0 "$start" --arg t1 "$((start + 500000000))" \
    --arg t2 "$((start + 1500000000))" --arg t3 "$((start + 2000000000))" '
    def attr($k; $v): {key: $k, value: {stringValue: $v}};
    {resourceSpans: [{
      resource: {attributes: [attr("service.name"; $project),
        attr("project_name"; $project), attr("project_type"; "observe")]},
      scopeSpans: [{scope: {name: "ci-smoke"}, spans: [
        {traceId: $trace, spanId: $root, name: "agent.run", kind: 1,
         startTimeUnixNano: $t0, endTimeUnixNano: $t3, status: {code: 1},
         attributes: [attr("fi.span.kind"; "AGENT"),
           attr("input.value"; "What is the capital of France?"),
           attr("output.value"; "Paris")]},
        {traceId: $trace, spanId: $child, parentSpanId: $root, name: "llm.call",
         kind: 3, startTimeUnixNano: $t1, endTimeUnixNano: $t2, status: {code: 1},
         attributes: [attr("fi.span.kind"; "LLM"), attr("llm.model_name"; "gpt-4o-mini"),
           attr("input.value"; "capital of France?"), attr("output.value"; "Paris"),
           {key: "llm.token_count.prompt", value: {intValue: "12"}},
           {key: "llm.token_count.completion", value: {intValue: "3"}}]}
      ]}]
    }]}' > "$RUNNER_TEMP/otlp.json"
  code=$(curl -sS --max-time 30 -o "$RUNNER_TEMP/otlp-response.txt" -w '%{http_code}' \
    -X POST "$SMOKE_OTLP/v1/traces" -H 'Content-Type: application/json' \
    -H "X-Api-Key: $api_key" -H "X-Secret-Key: $secret_key" \
    --data @"$RUNNER_TEMP/otlp.json") || true
  if [ "$code" != 200 ]; then
    echo "OTLP/HTTP ingest on $SMOKE_OTLP answered ${code:-nothing}: $(head -c 300 "$RUNNER_TEMP/otlp-response.txt" || true)" >&2
    return 1
  fi
  # The Standalone install job's smoke step (GITHUB_JOB=standalone-install in
  # .github/workflows/standalone-ci.yml) calls this once, with the app up and
  # signed in to, and calls no check of its own for stored files: they are
  # read here, after the trace went in (smoke_object_reads). Its output stays
  # in RUNNER_TEMP/object-reads.txt; when a read fails, the failing reads go
  # to stderr and this fails. Then the generated object storage keys are
  # checked on a container of their own (smoke_generated_keys, output in
  # RUNNER_TEMP/generated-keys.txt, failures on stderr likewise);
  # FAGI_GENERATED_KEYS_CHECK=skip leaves that out. Other jobs and callers
  # send the trace only.
  if [ "${GITHUB_JOB:-}" = standalone-install ]; then
    if ! smoke_object_reads > "$RUNNER_TEMP/object-reads.txt" 2>&1; then
      echo "stored files read through the published object-storage port:" >&2
      grep -v '^PASS  ' "$RUNNER_TEMP/object-reads.txt" >&2 || true
      return 1
    fi
    if [ "${FAGI_GENERATED_KEYS_CHECK:-}" != skip ] \
        && ! smoke_generated_keys > "$RUNNER_TEMP/generated-keys.txt" 2>&1; then
      echo "generated object storage keys, on a container started with .env.example's keys:" >&2
      grep -v '^PASS  ' "$RUNNER_TEMP/generated-keys.txt" >&2 || true
      return 1
    fi
  fi
}

# token, project: the trace smoke_send_trace sent reads back through the
# Observe API.
smoke_trace_readable() {
  local token=$1 project=$2 project_id
  project_id=$(curl -fsS --max-time 30 -G "$SMOKE_API/tracer/project/" \
      -H "Authorization: Bearer $token" --data-urlencode "name=$project" \
    | jq -er --arg name "$project" '[.result.projects[] | select(.name == $name)][0].id') \
    || return 1
  curl -fsS --max-time 30 -G "$SMOKE_API/tracer/observation-span/list_spans_observe/" \
      -H "Authorization: Bearer $token" --data-urlencode "project_id=$project_id" \
      --data-urlencode page_number=0 --data-urlencode page_size=10 \
    > "$RUNNER_TEMP/spans.json" || return 1
  grep -q '"llm.call"' "$RUNNER_TEMP/spans.json" && grep -q 'Paris' "$RUNNER_TEMP/spans.json"
}

# Standalone only, in the install's directory: stored files read from this
# host through the published object-storage port, as a browser reads them. A
# public object answers, an agent-fix/ object answers only when presigned, and
# a dataset image loads (deploy/tests/standalone-object-reads.sh). Names each
# read that did not on stderr. smoke_send_trace runs it in the Standalone
# install job.
smoke_object_reads() {
  bash "$(dirname "${BASH_SOURCE[0]}")/../deploy/tests/standalone-object-reads.sh"
}

# Standalone only: a container of its own from the image the job built
# (futureagi/standalone:local), started with the keys docker compose takes
# from .env.example (the default user, the CHANGEME- placeholder password).
# Its object storage gets generated keys in a 0640 file, the app signs with
# them and reads and writes objects, and a restart keeps the same pair
# (deploy/tests/standalone-generated-keys.sh). The install under test is left
# alone. Names what did not hold on stderr. smoke_send_trace runs it in the
# Standalone install job.
smoke_generated_keys() {
  bash "$(dirname "${BASH_SOURCE[0]}")/../deploy/tests/standalone-generated-keys.sh"
}

# tag, service...: every running container of each service (docker compose ps
# in the install's directory) was created from an image with that tag. Names
# the first one that was not on stderr.
smoke_services_run_tag() {
  local tag=$1 service ids id image
  shift
  for service in "$@"; do
    ids=$(docker compose ps -q "$service") || return 1
    if [ -z "$ids" ]; then
      echo "$service has no running container" >&2
      return 1
    fi
    for id in $ids; do
      image=$(docker inspect --format '{{.Config.Image}}' "$id") || return 1
      if [ "${image##*:}" != "$tag" ]; then
        echo "$service runs $image, not :$tag" >&2
        return 1
      fi
    done
  done
}
