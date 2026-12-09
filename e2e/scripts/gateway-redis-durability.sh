#!/usr/bin/env bash
# OME-1159 stack test: on Standalone the LLM gateway's budget and run state
# survive a Redis restart and an app restart, are never evicted by cache
# pressure, and a full gateway Redis refuses calls instead of allowing them.
#
#   E2E_STACK=standalone bin/e2e down -v && E2E_STACK=standalone bin/e2e up
#   E2E_STACK=standalone e2e/scripts/gateway-redis-durability.sh [r1|r2|all]
#
# Each check prints PASS or FAIL with the refusal codes and messages the
# gateway returned and key counts (never key names with ids, values,
# passwords or tokens), and the script exits 1 if any check failed. It finds
# the gateway's Redis from the app's AGENTCC_REDIS_ADDRESS (the port only),
# so the same commands run against any head.
#
# R1  restart: an org past its Block budget and a run past its run budget are
#     refused; after `supervisorctl restart` of the Redis program that serves
#     the gateway (the gateway keeps running), and again after
#     `docker compose restart app`, both are still refused and their keys are
#     still there.
# R2  eviction: filler written to the cache database (6379/1) past its memory
#     cap leaves the gateway's keys in place and both refusals stand. Filler
#     written to the gateway's own Redis until it refuses writes: a new run
#     with a run budget is refused (no call forwarded), the org stays refused,
#     and an org with a Block budget is refused once its spend passes it
#     (the spend the full Redis could not record is still counted).
set -euo pipefail
# The checkout whose bin/e2e drives the stack: E2E_ROOT, else this script's
# checkout, else the current directory (a copy run against another head).
ROOT="${E2E_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
[[ -x "$ROOT/bin/e2e" ]] || ROOT="$PWD"
[[ "${E2E_STACK:-}" == standalone ]] || { echo "E2E_STACK=standalone only" >&2; exit 2; }
WHAT="${1:-all}"
API="${E2E_API_URL:-http://localhost:8100}"
GW="${E2E_GATEWAY_URL:-http://localhost:28090}"
ADMIN_TOKEN="${AGENTCC_ADMIN_TOKEN:-local-dev-only-admin-token-replace-me}"
MOCK_BASE="${E2E_MOCK_LLM_PUBLIC_URL:-http://llm.e2e-public.test:8080}"
MODEL=gpt-4o-mini
TAG="ome1159-$(date +%s)-$RANDOM"
FAILED=0
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

e2e() { "$ROOT/bin/e2e" "$@"; }
say() { printf '%s\n' "$*"; }
pass() { say "PASS $*"; }
fail() { say "FAIL $*"; FAILED=1; }

# --- Redis, inside the app container (the password stays in its env) --------
gateway_port() {
  e2e compose exec -T app sh -c 'printf %s "${AGENTCC_REDIS_ADDRESS##*:}"'
}
redis_in() { # port db redis-cli args...
  local port="$1" db="$2"
  shift 2
  e2e compose exec -T app sh -c 'p="$0" d="$1"; shift; REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli --no-auth-warning -p "$p" -n "$d" "$@"' \
    "$port" "$db" "$@"
}
key_count() { # port db pattern
  redis_in "$1" "$2" --scan --pattern "$3" | grep -c . || true
}
redis_program() { # the supervisord program serving a port
  case "$1" in 6379) echo redis ;; 6380) echo redis-gateway ;; *) echo "unknown Redis port $1" >&2; exit 2 ;; esac
}
counts() { # label
  local port db=4
  port=$(gateway_port)
  say "  keys ($1, gateway Redis port $port db $db): budget=$(key_count "$port" $db 'agentcc:budget:*') run=$(key_count "$port" $db 'agentcc:abud:*') total=$(redis_in "$port" $db DBSIZE | tr -d '\r')"
}

# --- API and gateway ---------------------------------------------------------
api() { # method path [json] (Authorization from $ACCESS, org/workspace headers)
  local method="$1" path="$2" body="${3:-}"
  local -a args=(-sS -X "$method" "$API$path" -H 'Content-Type: application/json')
  [[ -n "${ACCESS:-}" ]] && args+=(-H "Authorization: Bearer $ACCESS")
  [[ -n "${ORG:-}" ]] && args+=(-H "X-Organization-Id: $ORG" -H "X-Workspace-Id: $WS")
  [[ -n "$body" ]] && args+=(-d "$body")
  curl "${args[@]}"
}
provision() { # label -> sets ORG WS ACCESS KEY for that org; prints nothing secret
  local label="$1" email password
  email="e2e-$TAG-$label@example.com"
  password="E2e-$TAG-$label"   # synthetic test value
  ACCESS="" ORG="" WS=""
  api POST /accounts/e2e/clean-signup/ "{\"email\":\"$email\",\"full_name\":\"E2E $label\",\"password\":\"$password\"}" >/dev/null
  ACCESS=$(api POST /accounts/token/ "{\"email\":\"$email\",\"password\":\"$password\",\"remember_me\":true}" | jq -r .access)
  local info
  info=$(api GET /accounts/user-info/)
  ORG=$(jq -r .organization.id <<<"$info")
  WS=$(jq -r .default_workspace_id <<<"$info")
  [[ "$WS" != null ]] || { info=$(api GET /accounts/user-info/); WS=$(jq -r .default_workspace_id <<<"$info"); }
  KEY=$(api POST /agentcc/api-keys/ "{\"name\":\"$TAG-$label\"}" | jq -r .result.key)
  [[ "$KEY" == sk-* || ${#KEY} -gt 20 ]] || { echo "no gateway key for $label" >&2; exit 1; }
  local provider_key="sk-e2e-synthetic-$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')"
  api POST /agentcc/provider-credentials/ "{\"provider_name\":\"e2e-$TAG-$label\",\"credentials\":{\"api_key\":\"$provider_key\"},\"base_url\":\"$MOCK_BASE/s/$TAG-$label/-\",\"api_format\":\"openai\",\"models_list\":[\"$MODEL\"],\"extra_config\":{\"api_path_prefix\":\"/v1\"}}" >/dev/null
}
set_org_budget() { # limit
  api POST /agentcc/gateways/default/update-config/ '{"budgets":{"enabled":true}}' >/dev/null
  api POST /agentcc/gateways/default/set-budget/ "{\"level\":\"org_limit\",\"config\":{\"limit\":$1,\"alert_threshold\":80,\"on_exceed\":\"block\",\"saved_at\":\"$(date -u +%FT%TZ)\"}}" >/dev/null
}
wait_synced() { # org want_budget(true|false)
  local i config
  for i in $(seq 1 90); do
    config=$(curl -sS "$GW/-/orgs/$1/config" -H "Authorization: Bearer $ADMIN_TOKEN" || true)
    if jq -e --arg p "e2e-$TAG" '(.providers // {} | keys | map(startswith($p)) | any)' <<<"$config" >/dev/null 2>&1; then
      if [[ "$2" == false ]] || jq -e '.budgets.enabled == true and .budgets.action == "block"' <<<"$config" >/dev/null 2>&1; then
        return 0
      fi
    fi
    sleep 2
  done
  echo "the gateway never received org config" >&2
  exit 1
}
# One chat call: prints "<http status> <error code or ok> <error message>".
chat() { # key [run_id budget_usd]
  local -a headers=(-H "Authorization: Bearer $1" -H 'Content-Type: application/json')
  [[ -n "${2:-}" ]] && headers+=(-H "x-agentcc-run-id: $2" -H "x-agentcc-budget-usd: $3")
  local status
  status=$(curl -sS -o "$WORK/body" -w '%{http_code}' -X POST "$GW/v1/chat/completions" "${headers[@]}" \
    -d "{\"model\":\"$MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"$TAG\"}]}" || echo 000)
  if [[ "$status" == 200 ]]; then
    echo "200 ok"
  else
    printf '%s %s %s\n' "$status" "$(jq -r '.error.code // "unknown"' "$WORK/body" 2>/dev/null || echo unparsed)" \
      "$(jq -r '.error.message // ""' "$WORK/body" 2>/dev/null | head -c 300)"
  fi
}
# Call until refused (at most $3 calls); prints the refusal line.
spend_until_refused() { # key max [run budget]
  local i out
  for i in $(seq 1 "$2"); do
    out=$(chat "$1" "${3:-}" "${4:-}")
    [[ "$out" == "200 ok" ]] || { echo "$out"; return 0; }
  done
  echo "200 ok"
}
wait_gateway() { # until a keyless call is answered by the gateway's auth
  local i
  for i in $(seq 1 120); do
    [[ "$(curl -s -o /dev/null -w '%{http_code}' "$GW/healthz" || true)" == 200 ]] && return 0
    sleep 2
  done
  echo "gateway not healthy" >&2
  exit 1
}
expect_run_state() { # label: the run's stored keys (spend, holds) are all still there
  local now
  now=$(key_count "$(gateway_port)" 4 'agentcc:abud:*')
  if [[ "$now" -ge "$RUN_KEYS" ]]; then pass "$1: run keys $RUN_KEYS -> $now"; else fail "$1: run keys $RUN_KEYS -> $now (run spend lost: its budget starts again)"; fi
}
expect_refused() { # label key code [run budget]
  local out
  out=$(chat "$2" "${4:-}" "${5:-}")
  if [[ "$out" == "$3"* ]]; then pass "$1: $out"; else fail "$1: $out (want $3)"; fi
}

# --- set up: org A past its org budget, org B's run past its run budget ------
setup() {
  provision budget
  KEY_A=$KEY ORG_A=$ORG
  set_org_budget 0.000001
  wait_synced "$ORG_A" true
  REFUSAL_A=$(spend_until_refused "$KEY_A" 4)
  say "  org budget refusal: $REFUSAL_A"
  [[ "$REFUSAL_A" == "429 org_budget_exceeded"* ]] || { fail "R0 org budget never refused: $REFUSAL_A"; return 1; }
  CODE_A="429 org_budget_exceeded"

  provision run
  KEY_B=$KEY ORG_B=$ORG
  wait_synced "$ORG_B" false
  RUN_B="run-$TAG"
  # Just over one call's worst case (about $0.00246 for the mock model): the
  # calls pass, and the run's spend and holds are stored under its scope.
  RUN_BUDGET=0.00247
  local first
  first=$(spend_until_refused "$KEY_B" 3 "$RUN_B" "$RUN_BUDGET")
  say "  run budget calls: $first"
  [[ "$first" == "200 ok" ]] \
    || { fail "R0 a run's calls are refused: the run budget is below one call's worst case"; return 1; }
  RUN_KEYS=$(key_count "$(gateway_port)" 4 'agentcc:abud:*')
  [[ "$RUN_KEYS" -gt 0 ]] || { fail "R0 no run state stored"; return 1; }
  counts "before"
}

r1() {
  local port program
  port=$(gateway_port)
  program=$(redis_program "$port")
  say "R1 restart: supervisorctl restart $program (port $port), gateway keeps running"
  e2e compose exec -T app supervisorctl -c /etc/futureagi/supervisord.conf restart "$program" >/dev/null
  sleep 20 # the gateway's Redis circuit breaker reopens after 15 s
  counts "after Redis restart"
  expect_refused "R1 org budget after Redis restart" "$KEY_A" "$CODE_A"
  expect_run_state "R1 run state after Redis restart"

  say "R1 restart: docker compose restart app"
  e2e compose restart app >/dev/null 2>&1
  for _ in $(seq 1 150); do
    [[ "$(curl -s -o /dev/null -w '%{http_code}' "$API/health/" || true)" == 200 ]] && break
    sleep 2
  done
  wait_gateway
  wait_synced "$ORG_A" true
  sleep 5
  counts "after app restart"
  expect_refused "R1 org budget after app restart" "$KEY_A" "$CODE_A"
  expect_run_state "R1 run state after app restart"
}

fill() { # port db prefix -> 4 MiB batches of 1 KiB filler keys until Redis refuses a write, or 512 MiB
  local batch out
  for batch in $(seq 1 128); do
    out=$(redis_in "$1" "$2" EVAL "
      local payload = string.rep('x', 1024)
      for i = 1, 4096 do
        local ok = redis.pcall('SET', ARGV[1] .. ARGV[2] .. ':' .. i, payload)
        if type(ok) == 'table' and ok.err then return 'refused: ' .. string.sub(ok.err, 1, 60) end
      end
      return 'ok'" 0 "$3" "$batch" 2>&1 | tr -d '\r' | head -c 200)
    if [[ "$out" != ok ]]; then echo "batch $batch: $out"; return 0; fi
  done
  echo "wrote 128 batches (512 MiB) without a refusal"
}
drop() { # port db prefix
  redis_in "$1" "$2" EVAL "
    local n, cursor = 0, '0'
    repeat
      local r = redis.call('SCAN', cursor, 'MATCH', ARGV[1] .. '*', 'COUNT', 1000)
      cursor = r[1]
      for _, k in ipairs(r[2]) do redis.call('UNLINK', k); n = n + 1 end
    until cursor == '0'
    return n" 0 "$3" >/dev/null
}

r2() {
  local port before_budget before_run after_budget after_run
  port=$(gateway_port)
  say "R2 eviction: filler in the cache database (6379 db 1) past its cap"
  before_budget=$(key_count "$port" 4 'agentcc:budget:*')
  before_run=$(key_count "$port" 4 'agentcc:abud:*')
  say "  cache filler: $(fill 6379 1 ome1159:filler:)"
  say "  cache evicted_keys: $(redis_in 6379 0 INFO stats | tr -d '\r' | grep '^evicted_keys:' | cut -d: -f2)"
  after_budget=$(key_count "$port" 4 'agentcc:budget:*')
  after_run=$(key_count "$port" 4 'agentcc:abud:*')
  if [[ "$after_budget" -ge "$before_budget" && "$after_run" -ge "$before_run" && "$before_run" -gt 0 ]]; then
    pass "R2 gateway keys survive cache pressure: budget $before_budget->$after_budget run $before_run->$after_run"
  else
    fail "R2 gateway keys evicted by cache pressure: budget $before_budget->$after_budget run $before_run->$after_run"
  fi
  expect_refused "R2 org budget after cache pressure" "$KEY_A" "$CODE_A"
  expect_run_state "R2 run state after cache pressure"
  drop 6379 1 ome1159:filler:

  # An org whose Block budget a few calls cross, before the store fills.
  provision full
  local key_c=$KEY org_c=$ORG
  set_org_budget 0.00002
  wait_synced "$org_c" true
  local first
  first=$(chat "$key_c")
  [[ "$first" == "200 ok" ]] || fail "R2 org C first call: $first"

  say "R2 full gateway Redis: filler in the gateway's database (port $port db 4) until it refuses writes"
  say "  gateway filler: $(fill "$port" 4 ome1159:filler:)"
  say "  gateway Redis evicted_keys: $(redis_in "$port" 0 INFO stats | tr -d '\r' | grep '^evicted_keys:' | cut -d: -f2) maxmemory_policy: $(redis_in "$port" 0 INFO memory | tr -d '\r' | grep '^maxmemory_policy:' | cut -d: -f2)"
  counts "gateway Redis full"
  local fresh
  fresh=$(chat "$KEY_B" "run-$TAG-fresh" "$RUN_BUDGET")
  if [[ "$fresh" == "200 ok" ]]; then
    fail "R2 a new run with a run budget on a full gateway Redis was allowed (state not stored)"
  else
    pass "R2 a new run with a run budget on a full gateway Redis is refused: $fresh"
  fi
  expect_refused "R2 org budget on a full gateway Redis" "$KEY_A" "$CODE_A"
  expect_run_state "R2 run state on a full gateway Redis"
  local refused
  refused=$(spend_until_refused "$key_c" 12)
  if [[ "$refused" == "429 org_budget_exceeded"* ]]; then
    pass "R2 org C's budget still trips while the gateway Redis is full: $refused"
  else
    fail "R2 org C spent past its Block budget while the gateway Redis was full: $refused"
  fi
  drop "$port" 4 ome1159:filler:
  counts "filler removed"
}

wait_gateway
setup || { say "RESULT FAIL (setup)"; exit 1; }
case "$WHAT" in
  r1) r1 ;;
  r2) r2 ;;
  all) r1; r2 ;;
  *) echo "usage: $0 [r1|r2|all]" >&2; exit 2 ;;
esac
if [[ "$FAILED" == 0 ]]; then say "RESULT PASS"; else say "RESULT FAIL"; exit 1; fi
