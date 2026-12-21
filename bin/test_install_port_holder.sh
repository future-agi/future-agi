#!/usr/bin/env bash
# Stubbed Windows netstat output for bin/lib/ports.sh; no host ports are opened.
# The bash -c scripts expand their arguments in the child shell.
# shellcheck disable=SC2016
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# lsof and ss are deliberately absent so the netstat branch is taken.
STUB="$TMP/stubbin"
mkdir -p "$STUB"
for tool in awk bash grep sed tail cut uname mktemp mv rm; do
  ln -s "$(command -v "$tool")" "$STUB/$tool"
done
cat >"$STUB/netstat" <<'EOF'
#!/usr/bin/env bash
[[ "$*" == '-ano' ]] || exit 1
# CRLF is the native Windows line ending. Non-listening rows come first so
# checking only the local port would pick the wrong PID.
printf '%s\r\n' \
  'Active Connections' \
  '  Proto  Local Address          Foreign Address        State           PID' \
  '  TCP    127.0.0.1:3000        127.0.0.1:80           ESTABLISHED     9991' \
  '  TCP    127.0.0.1:3000        127.0.0.1:800          TIME_WAIT       9992' \
  '  TCP    0.0.0.0:30001         0.0.0.0:0              LISTENING       7777' \
  '  TCP    0.0.0.0:3000          0.0.0.0:0              LISTENING       44576' \
  '  TCP    [::]:5432             [::]:0                 LISTENING       1234' \
  '  TCP    127.0.0.1:3001        0.0.0.0:0              ABHÖREN         44577' \
  '  TCP    [::1]:3002            [::]:0                 ÉCOUTE          44578' \
  '  TCP    0.0.0.0:3003          0.0.0.0:0              侦听            44579' \
  '  TCP    127.0.0.1:5000        127.0.0.1:80           ESTABLISHED     9993' \
  '  TCP    [::1]:5001            [::1]:443              TIME_WAIT       9994' \
  '  UDP    0.0.0.0:4000          *:*                                    9999'
EOF
chmod +x "$STUB/netstat"

run_holder() { # run_holder <port> -> stdout of port_holder, always exit 0
  env -i PATH="$STUB" bash -c 'source "$1/bin/lib/ports.sh"; port_holder "$2"' - "$ROOT" "$1"
}

PASS=0
FAIL=0
check() { # check <desc> <expected> <actual>
  local desc="$1" expected="$2" actual="$3"
  if [[ "$actual" == "$expected" ]]; then
    PASS=$((PASS + 1))
    echo "ok - $desc"
  else
    FAIL=$((FAIL + 1))
    echo "not ok - $desc"
    echo "  expected: [$expected]"
    echo "  got: [$actual]"
  fi
}

# Compare the PID rather than localized text or whitespace.
holder_pid() {
  run_holder "$1" | awk '{gsub(/\r/, ""); print $NF}'
}
check "detects occupied TCP port 3000, not :30001 or a connected row" "44576" "$(holder_pid 3000)"
check "detects IPv6 TCP listener" "1234" "$(holder_pid 5432)"
check "detects German loopback listener" "44577" "$(holder_pid 3001)"
check "detects French IPv6 loopback listener" "44578" "$(holder_pid 3002)"
check "detects Chinese listener" "44579" "$(holder_pid 3003)"
check "matches exact port 30001" "7777" "$(holder_pid 30001)"
check "reports unoccupied port as free" "" "$(run_holder 3999)"
check "ignores UDP-only port" "" "$(run_holder 4000)"
check "ignores established TCP connection" "" "$(run_holder 5000)"
check "ignores TCP time-wait connection" "" "$(run_holder 5001)"
check "does not match a port suffix" "" "$(run_holder 300)"

# Exercise the actual preflight and .env writer, not just the row parser.
# All four adjacent occupied ports must be skipped before saving 3004.
printf 'FRONTEND_PORT=3000\n' >"$TMP/.env"
out=$(env -i PATH="$STUB" bash -c '
  cd "$2"
  source "$1/bin/lib/env.sh"
  source "$1/bin/lib/ports.sh"
  DIM="" RESET=""
  ok() { printf "%s\n" "$*"; }
  warn() { printf "%s\n" "$*"; }
  say() { printf "%s\n" "$*"; }
  docker() { return 0; } # No containers already own these ports.
  check_host_ports 0 example 1
  printf "SAVED=%s" "$(env_value FRONTEND_PORT "")"
' - "$ROOT" "$TMP")
check "preflight saves the next free frontend port" "SAVED=3004" "${out##*$'\n'}"
if [[ "${PORT_TEST_EVIDENCE:-}" == 1 ]]; then
  printf '\n--- Actual preflight output (stubbed Windows netstat) ---\n%s\n' "$out"
fi

# A re-run on a running stack: Docker prints the collector's adjacent ports
# as one range, and the run must still take them for its own container.
DOCKER_PS=$(printf '%s\n' \
  $'example-app-1\t0.0.0.0:3000->3000/tcp, :::3000->3000/tcp, 127.0.0.1:4317-4318->4317-4318/tcp' \
  $'example-minio-1\t[::]:9010->9000/tcp' \
  $'other-app-1\t127.0.0.1:5000-5002->5000-5002/tcp' \
  $'example-redis-1\t6379/tcp')
held() { # held <port> <project> -> yes|no
  env -i PATH="$STUB" DOCKER_PS="$DOCKER_PS" bash -c '
    source "$1/bin/lib/ports.sh"
    docker() { printf "%s\n" "$DOCKER_PS"; }
    held_by_project "$2" "$3" && echo yes || echo no
  ' - "$ROOT" "$1" "$2"
}
check "own container holds the first port of a range" "yes" "$(held 4317 example)"
check "own container holds the last port of a range" "yes" "$(held 4318 example)"
check "a port just past a range is not held" "no" "$(held 4319 example)"
check "own container holds a single mapped port" "yes" "$(held 3000 example)"
check "IPv6 bracketed host address is parsed" "yes" "$(held 9010 example)"
check "the container-side port is not the host port" "no" "$(held 9000 example)"
check "another project's range is not ours" "no" "$(held 5001 example)"
check "a project-name prefix is not ours" "no" "$(held 3000 exam)"
check "an unpublished port is not held" "no" "$(held 6379 example)"

# The full preflight on that stack keeps the collector on 4317/4318 and moves
# only the port a foreign process holds, naming the new port.
RERUN="$TMP/rerun"
mkdir -p "$RERUN/bin"
for tool in awk bash grep sed tail cut uname mktemp mv rm; do
  ln -s "$(command -v "$tool")" "$RERUN/bin/$tool"
done
cat >"$RERUN/bin/netstat" <<'NETSTAT'
#!/usr/bin/env bash
printf '%s\r\n' \
  '  TCP    127.0.0.1:4317        0.0.0.0:0              LISTENING       501' \
  '  TCP    127.0.0.1:4318        0.0.0.0:0              LISTENING       501' \
  '  TCP    0.0.0.0:8090          0.0.0.0:0              LISTENING       777'
NETSTAT
chmod +x "$RERUN/bin/netstat"

preflight() { # preflight <docker ps output> -> preflight output; .env in $RERUN
  : >"$RERUN/.env"
  env -i PATH="$RERUN/bin" DOCKER_PS="$1" bash -c '
    cd "$2"
    source "$1/bin/lib/env.sh"
    source "$1/bin/lib/ports.sh"
    DIM="" RESET="" BOLD="" YELLOW=""
    ok() { printf "%s\n" "$*"; }
    warn() { printf "%s\n" "$*"; }
    say() { printf "%s\n" "$*"; }
    docker() { [[ -n "$DOCKER_PS" ]] && printf "%s\n" "$DOCKER_PS"; return 0; }
    check_host_ports 0 example 1
  ' - "$ROOT" "$RERUN"
}
has() { grep -qF -- "$1" <<<"$2" && echo yes || echo no; }

out=$(preflight "$DOCKER_PS")
check "re-run keeps the collector's OTLP gRPC port" "" "$(grep '^FI_COLLECTOR_OTLP_PORT=' "$RERUN/.env")"
check "re-run keeps the collector's OTLP HTTP port" "" "$(grep '^FI_COLLECTOR_OTLP_HTTP_PORT=' "$RERUN/.env")"
check "re-run reports the range-held port as its own" "yes" \
  "$(has 'FI_COLLECTOR_OTLP_PORT=4317  (held by this project' "$out")"
check "a foreign holder still moves its port" "AGENTCC_GATEWAY_PORT=8091" "$(grep '^AGENTCC_GATEWAY_PORT=' "$RERUN/.env")"
check "a moved port is named in the summary" "yes" "$(has 'AGENTCC_GATEWAY_PORT: 8090 → 8091' "$out")"
check "no OTLP warning when the OTLP ports did not move" "no" "$(has 'over OTLP' "$out")"
if [[ "${PORT_TEST_EVIDENCE:-}" == 1 ]]; then
  printf '\n--- Re-run preflight output (range-held collector) ---\n%s\n' "$out"
fi

# A foreign process on the collector ports moves them, with the OTLP warning.
out=$(preflight "")
check "a foreign OTLP holder moves the port" "FI_COLLECTOR_OTLP_PORT=4319" "$(grep '^FI_COLLECTOR_OTLP_PORT=' "$RERUN/.env")"
check "a moved OTLP port names the new port" "yes" "$(has 'FI_COLLECTOR_OTLP_PORT: 4317 → 4319' "$out")"
check "a moved OTLP port warns that traces need the new port" "yes" "$(has 'over OTLP' "$out")"

# Existing platform choices keep precedence, even when they report no holder.
cat >"$STUB/ss" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' 'LISTEN 0 128 127.0.0.1:3000 0.0.0.0:*'
EOF
chmod +x "$STUB/ss"
check "ss takes precedence over netstat" "LISTEN 0 128 127.0.0.1:3000 0.0.0.0:*" "$(run_holder 3000)"
cat >"$STUB/lsof" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' 'COMMAND PID USER' 'node 42 test'
EOF
chmod +x "$STUB/lsof"
check "lsof takes precedence over ss and netstat" "node (pid 42)" "$(run_holder 3000)"
printf '#!/usr/bin/env bash\nexit 1\n' >"$STUB/lsof"
check "empty lsof result stays free" "" "$(run_holder 3000)"
rm "$STUB/lsof" "$STUB/ss"
printf '#!/usr/bin/env bash\nexit 1\n' >"$STUB/netstat"
check "empty netstat result stays free" "" "$(run_holder 3000)"

printf '%s\n' '---' "$PASS pass, $FAIL fail"
[[ "$FAIL" -eq 0 ]]
