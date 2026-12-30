# shellcheck shell=bash
# The configuration Docker Compose will use, and the containers it runs, as
# bin/install reads them for deployment telemetry: which services send it and
# whether it is off in them. Sourced with the repository root as the working
# directory. compose_state_render needs DC (the compose command) and
# COMPOSE_RENDERS (1 when that Compose prints its configuration as JSON;
# Compose v1 cannot).
#
# Values never reach a shell variable: `config --format json` and
# `docker inspect` print straight into awk, which prints records only, and a
# record carries the class of each telemetry key, never its value. So
# neither `set -x` nor the install log can show a value.
#
# Records, one per line:
#   N <project>
#   S <service> <image> <build> <env_file> <dnt> <analytics> <disabled> <container>
# <image> is - when the service has none; <build> and <env_file> are 1 when
# the service lists one; <dnt>, <analytics> and <disabled> are the classes of
# DO_NOT_TRACK, FUTURE_AGI_ANALYTICS and FUTURE_AGI_TELEMETRY_DISABLED:
# absent, off, set (present, not off) or unreadable; <container> is the
# container's name, - for a rendered service.
#
# A value is read as the app reads it (tfc/deployment_telemetry/config.py):
# the whitespace Python's str.isspace matches is trimmed from both ends,
# then ASCII letters are lower-cased. A value with any other non-ASCII
# character left, a JSON escape other than \" \\ \/ \n \r \t \uXXXX, or a
# NUL is unreadable, so a misread value can only make the state unknown,
# never off.

# Services whose image runs the app, and with it the telemetry sender:
# Standalone's app, the distributed stack's backend and workers, and the jobs
# on the backend image. The clickhouse and peerdb names, here and below, are of
# releases before TrajectDB: an upgrade can still find their containers.
compose_service_is_sender() { # SERVICE
  case "$1" in
    app | backend | worker | worker-*) return 0 ;;
    postgres-schema-bootstrap | trajectdb-bootstrap) return 0 ;;
    metrics-schema-bootstrap | post-rollout-reconcile) return 0 ;;
    clickhouse-native-bootstrap | clickhouse-cdc-bootstrap | peerdb-temporal-init | peerdb-init) return 0 ;;
  esac
  return 1
}

# The shipped services that never send it, whatever keys they carry, by
# their exact names: a service of another name is judged by its image and
# keys. serving is the model server, an app of its own that sends none.
compose_service_is_non_sender() { # SERVICE
  case "$1" in
    frontend | agentcc-gateway | code-executor | serving | rabbitmq) return 0 ;;
    postgres | trajectdb | trajectdb-pg-mirror | clickhouse | redis | minio) return 0 ;;
    temporal | temporal-ui | temporal-admin-tools) return 0 ;;
    peerdb-catalog | peerdb-temporal | peerdb-minio | peerdb-server | peerdb-ui) return 0 ;;
    peerdb-flow-api | peerdb-flow-worker | peerdb-flow-snapshot-worker) return 0 ;;
    property-catalog-clickhouse-bootstrap | property-catalog-kafka) return 0 ;;
    property-catalog-kafka-volume-init | property-catalog-runtime-volume-init) return 0 ;;
    property-catalog-topic-init) return 0 ;;
    fi-collector | fi-property-catalog-consumer) return 0 ;;
  esac
  return 1
}

# Succeeds for an image of the app (futureagi/standalone, futureagi/future-agi
# or futureagi/future-agi-simulation-runner) from any registry, with any tag
# or digest.
compose_image_is_sender() { # IMAGE
  local repository="${1%%@*}"
  if [[ "${repository##*/}" == *:* ]]; then repository="${repository%:*}"; fi
  case "/$repository" in
    */futureagi/standalone | */futureagi/future-agi | */futureagi/future-agi-simulation-runner) return 0 ;;
  esac
  return 1
}

# Succeeds for the model server's image (futureagi/serving) from any
# registry, with any tag or digest: it runs no telemetry sender.
compose_image_is_non_sender() { # IMAGE
  local repository="${1%%@*}"
  if [[ "${repository##*/}" == *:* ]]; then repository="${repository%:*}"; fi
  case "/$repository" in
    */futureagi/serving) return 0 ;;
  esac
  return 1
}

# Succeeds when VERSION, as `docker-compose version --short` prints it, is 2
# or later: that docker-compose prints its configuration as JSON.
compose_version_renders() { # VERSION
  local major="${1#v}" two_or_later='^0*([2-9]|[1-9][0-9]+)$'
  major="${major%%.*}"
  [[ "$major" =~ $two_or_later ]]
}

# The inspect template: a container's service label, image and name, then,
# as JSON, only its environment entries whose name is exactly DO_NOT_TRACK,
# FUTURE_AGI_ANALYTICS or FUTURE_AGI_TELEMETRY_DISABLED; one line per
# container, so a newline in a value stays inside its entry. It holds no
# double quote: Windows PowerShell 5.1 drops those from a native command's
# arguments.
COMPOSE_INSPECT_FORMAT='{{json (index .Config.Labels `com.docker.compose.service`)}} {{json .Config.Image}} {{json .Name}}{{range .Config.Env}}{{if eq (index (split . `=`) 0) `DO_NOT_TRACK` `FUTURE_AGI_ANALYTICS` `FUTURE_AGI_TELEMETRY_DISABLED`}} {{json .}}{{end}}{{end}}'

# awk shared by both readers: JSON strings, decoded one character at a time
# (an ASCII one from a 1-127 table; anything else is matched against the
# UTF-8 of the non-ASCII whitespace, else counts as non-ASCII), and the
# classification of a value. Under LC_ALL=C, as the callers run it.
_COMPOSE_AWK_COMMON='
function init(   n, c) {
  HEX = "0123456789abcdef"
  SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:/@+-"
  for (n = 1; n < 128; n++) { c = sprintf("%c", n); CHR[n] = c; ORD[c] = n }
  ASCIIWS[CHR[9]] = 1; ASCIIWS[CHR[10]] = 1; ASCIIWS[CHR[11]] = 1
  ASCIIWS[CHR[12]] = 1; ASCIIWS[CHR[13]] = 1; ASCIIWS[CHR[28]] = 1
  ASCIIWS[CHR[29]] = 1; ASCIIWS[CHR[30]] = 1; ASCIIWS[CHR[31]] = 1
  ASCIIWS[CHR[32]] = 1
  NWS[1] = "\302\205"; NWS[2] = "\302\240"; NWS[3] = "\341\232\200"
  NWS[4] = "\342\200\200"; NWS[5] = "\342\200\201"; NWS[6] = "\342\200\202"
  NWS[7] = "\342\200\203"; NWS[8] = "\342\200\204"; NWS[9] = "\342\200\205"
  NWS[10] = "\342\200\206"; NWS[11] = "\342\200\207"; NWS[12] = "\342\200\210"
  NWS[13] = "\342\200\211"; NWS[14] = "\342\200\212"; NWS[15] = "\342\200\250"
  NWS[16] = "\342\200\251"; NWS[17] = "\342\200\257"; NWS[18] = "\342\201\237"
  NWS[19] = "\343\200\200"
  nws = 19
  for (n = 1; n <= nws; n++) NWSLEN[n] = length(NWS[n])
  KEYS["DO_NOT_TRACK"] = 1; KEYS["FUTURE_AGI_ANALYTICS"] = 2
  KEYS["FUTURE_AGI_TELEMETRY_DISABLED"] = 3
  ONV["1"] = 1; ONV["true"] = 1; ONV["yes"] = 1; ONV["on"] = 1
  broken = 0
}
function addch(c) {
  if (smode == "text") sbuf = sbuf c
  else if (smode == "value") tok[++ntok] = c
}
function addtok(t) {
  if (smode == "value") tok[++ntok] = t
  else if (smode == "text") sbad = 1
}
function addcp(cp) {
  if (cp > 0 && cp < 128) addch(CHR[cp])
  else if (cp == 133 || cp == 160 || cp == 5760 || (cp >= 8192 && cp <= 8202) || cp == 8232 || cp == 8233 || cp == 8239 || cp == 8287 || cp == 12288) addtok("WS")
  else addtok("NA")
}
function addraw(line, i,   k) {
  for (k = 1; k <= nws; k++) {
    if (substr(line, i, NWSLEN[k]) == NWS[k]) { addtok("WS"); return NWSLEN[k] }
  }
  addtok("NA")
  return 1
}
function badesc() {
  if (smode == "value") vbad = 1
  else if (smode == "text") sbad = 1
}
function readstr(line, i, n,   c, esc, h, d, x, v) {
  while (i <= n) {
    c = substr(line, i, 1)
    if (c == "\"") return i + 1
    if (c == "\\") {
      esc = substr(line, i + 1, 1)
      if (esc == "u") {
        v = 0
        for (h = 1; h <= 4; h++) {
          d = tolower(substr(line, i + 1 + h, 1))
          x = (d == "") ? 0 : index(HEX, d)
          if (x == 0) { broken = 1; return 0 }
          v = v * 16 + x - 1
        }
        addcp(v)
        i += 6
        continue
      }
      if (esc == "\"" || esc == "\\" || esc == "/") addch(esc)
      else if (esc == "n") addch(CHR[10])
      else if (esc == "r") addch(CHR[13])
      else if (esc == "t") addch(CHR[9])
      else if (esc == "") return 0
      else badesc()
      i += 2
      continue
    }
    if (c in ORD) {
      if (ORD[c] < 32) broken = 1
      addch(c)
      i++
      continue
    }
    i += addraw(line, i)
  }
  return 0
}
function isws(t) { return t == "WS" || (length(t) == 1 && (t in ASCIIWS)) }
function classify(key, lo, hi,   x, v, t) {
  if (vbad) return "unreadable"
  while (lo <= hi && isws(tok[lo])) lo++
  while (hi >= lo && isws(tok[hi])) hi--
  v = ""
  for (x = lo; x <= hi; x++) {
    t = tok[x]
    if (length(t) != 1) return "unreadable"
    v = v t
  }
  v = tolower(v)
  if (key == "DO_NOT_TRACK") return (v != "" && v != "0") ? "off" : "set"
  # Opt-in: only an on value turns telemetry on.
  if (key == "FUTURE_AGI_ANALYTICS") return (v in ONV) ? "set" : "off"
  return (v in ONV) ? "off" : "set"
}
function clean(x,   out, k, ch) {
  out = ""
  for (k = 1; k <= length(x); k++) {
    ch = substr(x, k, 1)
    out = out ((index(SAFE, ch) > 0) ? ch : "_")
  }
  return (out == "") ? "-" : out
}
'

# awk reading `config --format json`: the project name, and for each service
# its image, whether it lists build or env_file, and the class of each
# telemetry key in its environment. Exits 1 on no input, 4 on input that is
# not one JSON object (a number must follow JSON's grammar, so 1e or 01 is
# not one), 5 when that names no project.
_COMPOSE_AWK_RENDER='
function ctx() {
  R = ""; K = ""
  if (depth > 0 && ctype[depth] == "o") { R = crole[depth]; K = ckey[depth] }
}
function done() { expect = (depth == 0) ? "done" : "commaorend" }
function beginstr() {
  sbuf = ""; sbad = 0; ntok = 0; vbad = 0; smode = "none"
  if (expect == "key" || expect == "keyorend") { skind = "key"; smode = "text"; return }
  skind = "value"
  if (expect != "value" && expect != "valueorend") { broken = 1; return }
  ctx()
  if ((R == "root" && K == "name") || (R == "service" && K == "image")) smode = "text"
  else if (R == "env" && (K in KEYS)) smode = "value"
}
function endstr(   s) {
  if (skind == "key") {
    ckey[depth] = sbad ? SUBSEP : sbuf
    expect = "colon"
    return
  }
  ctx()
  if (R == "root" && K == "name") { havename = 1; pname = sbad ? "" : sbuf }
  else if (R == "service") {
    s = csvc[depth]
    if (K == "image") img[s] = sbad ? "?" : sbuf
    else if (K == "build") bld[s] = 1
    else if (K == "env_file") ef[s] = 1
    else if (K == "environment") envbad[s] = 1
  }
  else if (R == "env" && (K in KEYS)) kcls[csvc[depth], KEYS[K]] = classify(K, 1, ntok)
  done()
}
function openc(c,   nr, s) {
  if (expect != "value" && expect != "valueorend") { broken = 1; return }
  ctx()
  nr = "other"; s = ""
  if (depth == 0) {
    if (c != "{") { broken = 1; return }
    nr = "root"
  }
  else if (R == "root" && K == "services" && c == "{") nr = "services"
  else if (R == "services" && c == "{") {
    nr = "service"; s = K
    if (!(s in svcseen)) { svcseen[s] = 1; svcorder[++nsvc] = s }
  }
  else if (R == "service") {
    s = csvc[depth]
    if (K == "environment") { if (c == "{") nr = "env"; else envbad[s] = 1 }
    else if (K == "build") bld[s] = 1
    else if (K == "env_file") ef[s] = 1
    else if (K == "image") img[s] = "?"
  }
  else if (R == "env" && (K in KEYS)) kcls[csvc[depth], KEYS[K]] = "unreadable"
  else if (R == "root" && K == "name") { havename = 1; pname = "" }
  depth++
  ctype[depth] = (c == "{") ? "o" : "a"
  crole[depth] = nr
  csvc[depth] = (nr == "env" || nr == "service") ? s : ""
  ckey[depth] = ""
  expect = (c == "{") ? "keyorend" : "valueorend"
}
function closec(c) {
  if (depth == 0) { broken = 1; return }
  if (c == "}" && (ctype[depth] != "o" || (expect != "keyorend" && expect != "commaorend"))) { broken = 1; return }
  if (c == "]" && (ctype[depth] != "a" || (expect != "valueorend" && expect != "commaorend"))) { broken = 1; return }
  depth--
  done()
}
function comma() {
  if (depth == 0 || expect != "commaorend") { broken = 1; return }
  expect = (ctype[depth] == "o") ? "key" : "value"
}
function literal(lit,   s) {
  if (expect != "value" && expect != "valueorend") { broken = 1; return }
  if (lit != "true" && lit != "false" && lit != "null" && lit !~ /^-?(0|[1-9][0-9]*)([.][0-9]+)?([eE][+-]?[0-9]+)?$/) { broken = 1; return }
  ctx()
  if (R == "root" && K == "name") { havename = 1; pname = "" }
  else if (R == "service" && lit != "null") {
    s = csvc[depth]
    if (K == "build") bld[s] = 1
    else if (K == "env_file") ef[s] = 1
    else if (K == "image") img[s] = "?"
    else if (K == "environment") envbad[s] = 1
  }
  else if (R == "env" && (K in KEYS) && lit != "null") kcls[csvc[depth], KEYS[K]] = "unreadable"
  done()
}
function keyclass(s, n) {
  if (s in envbad) return "unreadable"
  if ((s, n) in kcls) return kcls[s, n]
  return "absent"
}
BEGIN { init(); depth = 0; expect = "value"; havename = 0; pname = ""; nsvc = 0 }
{
  line = $0
  n = length(line)
  i = 1
  while (i <= n && !broken) {
    c = substr(line, i, 1)
    if (c == " " || c == "\t" || c == "\r") { i++; continue }
    if (c == "\"") {
      beginstr()
      i = readstr(line, i + 1, n)
      if (i == 0) { broken = 1; break }
      endstr()
      continue
    }
    if (c == "{" || c == "[") { openc(c); i++; continue }
    if (c == "}" || c == "]") { closec(c); i++; continue }
    if (c == ":") {
      if (expect != "colon") broken = 1
      expect = "value"
      i++
      continue
    }
    if (c == ",") { comma(); i++; continue }
    j = i
    while (j <= n) {
      d = substr(line, j, 1)
      if (d == "," || d == "]" || d == "}" || d == ":" || d == " " || d == "\t" || d == "\r") break
      j++
    }
    literal(substr(line, i, j - i))
    i = j
  }
  if (broken) exit
}
END {
  if (NR == 0) exit 1
  if (broken || depth != 0 || expect != "done") exit 4
  if (!havename || pname == "") exit 5
  print "N " clean(pname)
  for (k = 1; k <= nsvc; k++) {
    s = svcorder[k]
    image = (s in img) ? clean(img[s]) : "-"
    print "S " clean(s) " " image " " ((s in bld) ? 1 : 0) " " ((s in ef) ? 1 : 0) " " keyclass(s, 1) " " keyclass(s, 2) " " keyclass(s, 3) " -"
  }
}
'

# awk reading the inspect template's lines: one record per container. Exits
# 4 on a line that is not three or more JSON strings.
_COMPOSE_AWK_INSPECT='
function entry(   x, k) {
  k = ""
  for (x = 1; x <= ntok; x++) {
    if (tok[x] == "=") break
    if (length(tok[x]) != 1) return
    k = k tok[x]
  }
  if (x > ntok || !(k in KEYS)) return
  ev[KEYS[k]] = classify(k, x + 1, ntok)
}
BEGIN { init() }
{
  line = $0
  n = length(line)
  if (n > 0 && substr(line, n, 1) == "\r") n--
  if (n == 0) next
  i = 1; field = 0; svc = ""; im = ""; nm = ""
  ev[1] = "absent"; ev[2] = "absent"; ev[3] = "absent"
  while (i <= n) {
    c = substr(line, i, 1)
    if (c == " ") { i++; continue }
    if (c != "\"") { broken = 1; break }
    field++
    sbuf = ""; sbad = 0; ntok = 0; vbad = 0
    smode = (field <= 3) ? "text" : "value"
    i = readstr(line, i + 1, n)
    if (i == 0 || broken) { broken = 1; break }
    if (field == 1) svc = sbad ? SUBSEP : sbuf
    else if (field == 2) im = sbad ? "?" : sbuf
    else if (field == 3) nm = sbad ? SUBSEP : sbuf
    else entry()
  }
  if (broken || field < 3) { broken = 1; exit }
  sub(/^\//, "", nm)
  print "S " clean(svc) " " clean(im) " 0 0 " ev[1] " " ev[2] " " ev[3] " " clean(nm)
}
END { if (broken) exit 4 }
'

# Appends WORD to the space-separated list in the variable named VARIABLE,
# unless the list holds it already.
_compose_add() { # VARIABLE WORD
  local list="${!1}"
  if [[ " $list " != *" $2 "* ]]; then
    printf -v "$1" '%s' "${list:+$list }$2"
  fi
}

# Renders the configuration `up` will use, `$DC config --format json` in
# this directory and environment, with COMPOSE_FILE set to SETTING when one
# is given. Sets COMPOSE_RENDER to its records and COMPOSE_RENDER_PROJECT to
# the project it names, or returns 1 with COMPOSE_RENDER_CAUSE saying why
# there is none. Its stderr is discarded, so a failing `config` gets a
# generic cause; `$DC config` shows the error.
compose_state_render() { # [SETTING]
  local status=0 newline=$'\n'
  COMPOSE_RENDER="" COMPOSE_RENDER_PROJECT="" COMPOSE_RENDER_CAUSE=""
  if [[ "${COMPOSE_RENDERS:-0}" != 1 ]]; then
    COMPOSE_RENDER_CAUSE="Compose v1 cannot print it"
    return 1
  fi
  if [[ -n "${1:-}" ]]; then
    COMPOSE_RENDER=$(COMPOSE_FILE="$1" $DC config --format json 2>/dev/null \
      | LC_ALL=C awk "$_COMPOSE_AWK_COMMON$_COMPOSE_AWK_RENDER" 2>/dev/null) || status=$?
  else
    COMPOSE_RENDER=$($DC config --format json 2>/dev/null \
      | LC_ALL=C awk "$_COMPOSE_AWK_COMMON$_COMPOSE_AWK_RENDER" 2>/dev/null) || status=$?
  fi
  if (( status != 0 )); then
    COMPOSE_RENDER=""
    case "$status" in
      4) COMPOSE_RENDER_CAUSE="the installer cannot read what \`$DC config\` printed" ;;
      5) COMPOSE_RENDER_CAUSE="\`$DC config\` names no project" ;;
      *) COMPOSE_RENDER_CAUSE="\`$DC config\` failed" ;;
    esac
    return 1
  fi
  COMPOSE_RENDER_PROJECT="${COMPOSE_RENDER%%"$newline"*}"
  COMPOSE_RENDER_PROJECT="${COMPOSE_RENDER_PROJECT#N }"
  return 0
}

# Inspects every container of PROJECT, running or not, so orphans and the
# services of other profiles count too. Sets COMPOSE_INVENTORY to their
# records (empty when there are none), or returns 1 with
# COMPOSE_INVENTORY_CAUSE when docker cannot list or inspect them all.
compose_state_inventory() { # PROJECT
  local ids id kind rest status=0 records=0
  local -a containers=()
  COMPOSE_INVENTORY="" COMPOSE_INVENTORY_CAUSE=""
  if ! ids=$(docker ps -aq --filter "label=com.docker.compose.project=$1" 2>/dev/null); then
    COMPOSE_INVENTORY_CAUSE="docker ps failed"
    return 1
  fi
  local cid_re='^[0-9a-f]{12,64}$'
  while read -r id; do
    if [[ -z "$id" ]]; then continue; fi
    if [[ ! "$id" =~ $cid_re ]]; then
      COMPOSE_INVENTORY_CAUSE="docker ps printed an unexpected container id"
      return 1
    fi
    containers+=("$id")
  done <<<"$ids"
  if (( ${#containers[@]} == 0 )); then return 0; fi
  COMPOSE_INVENTORY=$(docker inspect --format "$COMPOSE_INSPECT_FORMAT" "${containers[@]}" 2>/dev/null \
    | LC_ALL=C awk "$_COMPOSE_AWK_COMMON$_COMPOSE_AWK_INSPECT" 2>/dev/null) || status=$?
  while read -r kind rest; do
    if [[ "$kind" == S ]]; then records=$((records + 1)); fi
  done <<<"$COMPOSE_INVENTORY"
  if (( status != 0 || records != ${#containers[@]} )); then
    COMPOSE_INVENTORY=""
    COMPOSE_INVENTORY_CAUSE="docker inspect failed"
    return 1
  fi
  return 0
}

# Sets _COMPOSE_ROLE for a service: sender when its name is a sender's or its
# image is the app's; else excluded when its name is a listed non-sender's or
# its image is the model server's; else unresolved when it is built here or
# has no image, keyed (judged by its keys) on another image with a telemetry
# key, else unchecked.
_compose_role() { # SERVICE IMAGE BUILD KEYED
  if [[ "$3" != 1 ]] && compose_image_is_non_sender "$2"; then
    _COMPOSE_ROLE=excluded
  elif compose_service_is_sender "$1" || compose_image_is_sender "$2"; then
    _COMPOSE_ROLE=sender
  elif compose_service_is_non_sender "$1"; then
    _COMPOSE_ROLE=excluded
  elif [[ "$3" == 1 || "$2" == - ]]; then
    _COMPOSE_ROLE=unresolved
  elif [[ "$4" == 1 ]]; then
    _COMPOSE_ROLE=keyed
  else
    _COMPOSE_ROLE=unchecked
  fi
}

# The telemetry state of RECORDS (a render or an inventory). A sender is off
# when any key is off (the app reads them as one switch), else unresolved
# when a key is unreadable, it still lists env_file (Compose did not read
# that file into its environment) or it is an unknown service built here,
# else off when it has no FUTURE_AGI_ANALYTICS (telemetry is opt-in), else
# on. Sets:
#   COMPOSE_STATE              on when a sender is on; else unknown when one
#                              is unresolved or there is none; else off
#   COMPOSE_STATE_ON           the services on
#   COMPOSE_STATE_UNRESOLVED   the services not confirmed off
#   COMPOSE_STATE_CONTAINERS   the containers of either (inventory records)
#   COMPOSE_STATE_OFF_KEYS     the keys that turn the senders off
#   COMPOSE_STATE_NOT_CHECKED  unknown services on other images with no key
#   COMPOSE_STATE_NOT_CHECKED_CONTAINERS
#                              their containers (inventory records)
#   COMPOSE_STATE_CAUSE        why the state is unknown
# Lists are space-separated. The state leaves out the services not checked,
# so callers name them next to it.
compose_state_classify() { # RECORDS
  local kind service image build env_file dnt analytics disabled container
  local keyed key senders=0
  COMPOSE_STATE=unknown COMPOSE_STATE_ON="" COMPOSE_STATE_UNRESOLVED=""
  COMPOSE_STATE_CONTAINERS="" COMPOSE_STATE_OFF_KEYS="" COMPOSE_STATE_NOT_CHECKED=""
  COMPOSE_STATE_NOT_CHECKED_CONTAINERS="" COMPOSE_STATE_CAUSE=""
  while read -r kind service image build env_file dnt analytics disabled container; do
    if [[ "$kind" != S ]]; then continue; fi
    keyed=0
    if [[ "$dnt" != absent || "$analytics" != absent || "$disabled" != absent ]]; then keyed=1; fi
    _compose_role "$service" "$image" "$build" "$keyed"
    case "$_COMPOSE_ROLE" in
      excluded) continue ;;
      unchecked)
        _compose_add COMPOSE_STATE_NOT_CHECKED "$service"
        if [[ -n "$container" && "$container" != - ]]; then
          _compose_add COMPOSE_STATE_NOT_CHECKED_CONTAINERS "$container"
        fi
        continue ;;
    esac
    senders=$((senders + 1))
    key=""
    if [[ "$dnt" == off ]]; then
      key=DO_NOT_TRACK
    elif [[ "$analytics" == off ]]; then
      key=FUTURE_AGI_ANALYTICS
    elif [[ "$disabled" == off ]]; then
      key=FUTURE_AGI_TELEMETRY_DISABLED
    fi
    if [[ -n "$key" ]]; then
      _compose_add COMPOSE_STATE_OFF_KEYS "$key"
      continue
    fi
    if [[ "$dnt" == unreadable || "$analytics" == unreadable || "$disabled" == unreadable \
          || "$env_file" == 1 || "$_COMPOSE_ROLE" == unresolved ]]; then
      _compose_add COMPOSE_STATE_UNRESOLVED "$service"
    elif [[ "$analytics" == absent ]]; then
      # Opt-in: without FUTURE_AGI_ANALYTICS the app sends nothing.
      _compose_add COMPOSE_STATE_OFF_KEYS FUTURE_AGI_ANALYTICS
      continue
    else
      _compose_add COMPOSE_STATE_ON "$service"
    fi
    if [[ -n "$container" && "$container" != - ]]; then
      _compose_add COMPOSE_STATE_CONTAINERS "$container"
    fi
  done <<<"$1"
  if [[ -n "$COMPOSE_STATE_ON" ]]; then
    COMPOSE_STATE=on
  elif [[ -n "$COMPOSE_STATE_UNRESOLVED" ]]; then
    COMPOSE_STATE_CAUSE="${COMPOSE_STATE_UNRESOLVED// /, } not confirmed off"
  elif (( senders == 0 )); then
    COMPOSE_STATE_CAUSE="no service that sends telemetry"
  else
    COMPOSE_STATE=off
  fi
  return 0
}
