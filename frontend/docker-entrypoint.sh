#!/bin/sh
set -eu

CONFIG_PATH="${CONFIG_PATH:-/usr/share/nginx/html/config.js}"

# Escape backslashes and quotes so values cannot break out of JS strings.
escape_js_string() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

CONFIG_NAMES="
VITE_HOST_API
VITE_PUBLIC_API_ORIGIN
VITE_AG_GRID_LICENSE_KEY
VITE_OMEGA_DEPLOY_CONTROL_PLANE
VITE_SDK_PRERELEASE_INSTALL
VITE_OMEGA_CONSOLE
VITE_OMEGA_CONSOLE_URL
AGENTCC_GATEWAY_PORT
VITE_OMEGA_HUB_CONSOLE
VITE_OMEGA_HUB_OPEN_STUDIO
VITE_OMEGA_HUB_DEPLOY
VITE_OMEGA_CODING_AGENT_IMAGE
VITE_OMEGA_CONSOLE_REMIX
VITE_HELP_LINK
VITE_GOOGLE_SITE_KEY
VITE_OMEGA_CLI_PACKAGE
VITE_OMEGA_STUDIO_DOCS_URL
VITE_MIXPANEL_SESSION_REPLAY_PERCENT
VITE_INSIGHTS_HUB
VITE_TOPICS_TAB
VITE_TOPICS_EXPLORE
VITE_TOPICS_LIVE
VITE_TOPICS_CLOSE_LOOP
VITE_WHY_EXPLAINER
VITE_SKILL_TRACES
VITE_CONTAINER_IMAGE_WORLDS_ENABLED
VITE_SKILL_CONFLICT_COMPARE
VITE_SKILL_LINK_TOOLS
VITE_SKILL_INSTALL_DECISIONS
VITE_SKILL_ROTATION
VITE_SKILLS_IMPORT_REVIEW
VITE_PROMPT_SKILL_NAV
VITE_SKILL_LIBRARY_ORDERING
VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES
VITE_INTERACTIVE_REQUEST_TIMEOUT_MS
VITE_ADD_QUEUE_CONTINUATION_MAX_PAGES
VITE_ADD_QUEUE_CONTINUATION_WALL_MS
VITE_ANALYTICS_REQUEST_TIMEOUT_MS
VITE_AGGREGATION_REQUEST_TIMEOUT_MS
VITE_AGGREGATION_POLL_TIMEOUT_MS
VITE_FILTER_VALUE_REQUEST_TIMEOUT_MS
VITE_AGGREGATION_POLL_INITIAL_DELAY_MS
VITE_AGGREGATION_POLL_MAX_DELAY_MS
VITE_AGGREGATION_POLL_BACKOFF_FACTOR
VITE_AGGREGATION_POLL_MAX_ATTEMPTS
VITE_AGGREGATION_POLL_MAX_CONSECUTIVE_FAILURES
VITE_CURSOR_MAX_EMPTY_CONTINUATIONS
VITE_OBSERVE_GRID_MAX_CONCURRENT_REQUESTS
VITE_OBSERVE_GRID_MAX_BLOCKS_IN_CACHE
VITE_OBSERVE_CURSOR_MAX_CHECKPOINTS
VITE_OBSERVE_PAGE_TRANSITION_MAX_WAIT_MS
VITE_OBSERVE_LIST_CELL_PREVIEW_MAX_CHARS
VITE_CHUNK_IMPORT_TIMEOUT_MS
VITE_CHUNK_IMPORT_MAX_RETRIES
VITE_CHUNK_IMPORT_RETRY_BASE_DELAY_MS
VITE_INTERACTIVE_MAX_PAGE_SIZE
VITE_OBSERVE_LIST_DEFAULT_PAGE_SIZE
VITE_PROPERTY_CATALOG_PAGE_SIZE
VITE_INTERACTIVE_TABLE_PAGE_SIZE
VITE_PROPERTY_CATALOG_SEARCH_PAGE_SIZE
VITE_PROPERTY_CATALOG_COMPACT_PAGE_SIZE
VITE_PROPERTY_CATALOG_LEGACY_PAGE_SIZE
VITE_PROPERTY_CATALOG_SEARCH_DEBOUNCE_MS
VITE_PROPERTY_CATALOG_SEARCH_MAX_UTF8_BYTES
VITE_PROPERTY_PICKER_RENDER_BATCH_SIZE
VITE_PROPERTY_PICKER_PREFETCH_MARGIN_PX
VITE_ATTRIBUTE_INVENTORY_SEARCH_DEBOUNCE_MS
VITE_FILTER_VALUE_SEARCH_DEBOUNCE_MS
VITE_FILTER_AUTO_APPLY_DEBOUNCE_MS
VITE_PROPERTY_CATALOG_STALE_TIME_MS
VITE_PROPERTY_CATALOG_CACHE_TIME_MS
VITE_PROPERTY_CATALOG_LEGACY_STALE_TIME_MS
VITE_PROPERTY_CATALOG_LEGACY_CACHE_TIME_MS
VITE_FILTER_VALUE_PAGE_SIZE
VITE_FILTER_VALUE_MIN_VISIBLE_RESULTS
VITE_FILTER_VALUE_STALE_TIME_MS
VITE_FILTER_VALUE_CACHE_TIME_MS
VITE_AUTOMATION_RULE_LIST_PAGE_SIZE
VITE_OBSERVE_PROJECT_PAGE_SIZE
VITE_EVAL_METRIC_MAX_WINDOW_DAYS
VITE_SIMULATION_PREVIEW_PAGE_SIZE
VITE_SIMULATION_PREVIEW_MAX_PAGE_SIZE
VITE_GROUND_TRUTH_DATASET_PAGE_SIZE
VITE_DATASET_ROW_ADJACENCY_MAX_ROWS
"

write_config_entry() {
  config_name="$1"
  config_value=$(printenv "$config_name" 2>/dev/null || :)
  config_value=$(escape_js_string "$config_value")
  printf '  %s: "%s",\n' "$config_name" "$config_value"
}

# A read-only root filesystem needs CONFIG_PATH on a writable mount
# (deploy/README.md, "Read-only root filesystem"). Without one the container
# still starts, as it always has, and serves the image's placeholder config.
if (: > "$CONFIG_PATH") 2>/dev/null; then
  {
    printf '%s\n' 'window.__FUTURE_AGI_CONFIG__ = {'
    for config_name in $CONFIG_NAMES; do
      write_config_entry "$config_name"
    done
    printf '%s\n' '};'
  } > "$CONFIG_PATH"
  echo "[entrypoint] wrote ${CONFIG_PATH}"
else
  echo "[entrypoint] warning: cannot write ${CONFIG_PATH}; serving the image's placeholder config (mount it writable on a read-only root filesystem)" >&2
fi

# futureagi/standalone runs its own nginx and needs only config.js: with this
# set, the listener settings below, this image's own, are neither checked nor
# written, and no command runs. Not for the frontend image on its own.
if [ "${FRONTEND_CONFIG_ONLY:-false}" = true ]; then
  echo '[entrypoint] FRONTEND_CONFIG_ONLY is set: exiting after config.js'
  exit 0
fi

http_enabled=${FRONTEND_HTTP_ENABLED:-true}
http_port=${FRONTEND_HTTP_PORT:-8080}
tls_enabled=${FRONTEND_TLS_ENABLED:-false}
tls_port=${FRONTEND_TLS_PORT:-8443}
reload_interval=${FRONTEND_TLS_RELOAD_INTERVAL:-30}
cert_file=${FRONTEND_TLS_CERT_FILE:-}
key_file=${FRONTEND_TLS_KEY_FILE:-}

# Prints why the first certificate in a PEM file must not be served, or
# nothing when it may be. The image has no openssl, so this walks the DER with
# busybox base64, od and awk only as far as Validity.notAfter (UTCTime or
# GeneralizedTime). An expired leaf would fail every verifying client: the
# gateway refuses one too, at startup and on reload.
# Kept on purpose: nothing in nginx:alpine-slim reads certificate dates
# (nginx -t loads an expired certificate), and the openssl package would add
# a binary to the served image for this one field. It only reads the date;
# nginx parses and checks the rest. frontend/tests/image runs it in the real
# image against openssl-issued leaves and chains, both time encodings and
# rotations.
tls_cert_problem() {
  not_after=$(
    awk '/^-----BEGIN [A-Z0-9 ]*CERTIFICATE-----/ { pem = 1; next }
         /^-----END / { if (pem) exit }
         pem' "$1" |
      tr -d ' \t\r\n' | base64 -d 2>/dev/null | od -An -v -tu1 |
      awk '
        function bad() { failed = 1; exit 1 }
        # Header length of the TLV at p (0 when malformed); its length in len.
        function header(p,   first, count, i) {
          if (p + 1 > n) return 0
          first = b[p + 1]
          if (first < 128) { len = first; return 2 }
          count = first - 128
          if (count < 1 || count > 3 || p + 1 + count > n) return 0
          len = 0
          for (i = 1; i <= count; i++) len = len * 256 + b[p + 1 + i]
          return 2 + count
        }
        function enter(p, tag,   size) {
          if (b[p] != tag || !(size = header(p))) bad()
          return p + size
        }
        function skip(p,   size) {
          if (!(size = header(p))) bad()
          return p + size + len
        }
        { for (i = 1; i <= NF; i++) b[++n] = $i + 0 }
        END {
          if (failed) exit 1
          p = enter(1, 48)                 # Certificate
          p = enter(p, 48)                 # TBSCertificate
          if (b[p] == 160) p = skip(p)     # [0] version
          p = skip(p)                      # serialNumber
          p = skip(p)                      # signature
          p = skip(p)                      # issuer
          p = enter(p, 48)                 # validity
          if (b[p] != 23 && b[p] != 24) bad()
          p = skip(p)                      # notBefore
          tag = b[p]
          if ((tag != 23 && tag != 24) || !(size = header(p)) || p + size + len - 1 > n) bad()
          t = ""
          for (i = p + size; i < p + size + len; i++) t = t sprintf("%c", b[i])
          if (t !~ /^[0-9]+Z$/) bad()
          if (tag == 23 && length(t) == 13) t = (substr(t, 1, 2) + 0 < 50 ? "20" : "19") t
          else if (tag != 24 || length(t) != 15) bad()
          print substr(t, 1, 14)
        }'
  ) || not_after=
  if [ -z "$not_after" ]; then
    echo "cannot read the certificate in $1: expected a PEM certificate"
    return 0
  fi
  now=$(date -u +%Y%m%d%H%M%S)
  # Both are 14 digits, so comparing them as strings compares the times.
  if awk -v now="$now" -v end="$not_after" 'BEGIN { exit !(now "" > end "") }'; then
    echo "TLS certificate $1 expired at $(echo "$not_after" |
      sed 's/\(....\)\(..\)\(..\)\(..\)\(..\)\(..\)/\1-\2-\3T\4:\5:\6Z/')"
  fi
}

# Warns, and still starts, when the private key's mode grants more than owner
# read-write and group read: a Kubernetes Secret mounted with fsGroup needs
# 0440 at most. stat -L reads the file behind a Secret's symlinks. Never
# prints the key.
warn_broad_key_mode() {
  key_mode=$(stat -L -c %a "$1" 2>/dev/null) || return 0
  case "$key_mode" in ''|*[!0-7]*) return 0 ;; esac
  if [ $((0$key_mode & 037)) -ne 0 ]; then
    echo "$2 warning: TLS private key $1 has mode $key_mode, which grants group write or access to others; use 0400 or 0440" >&2
  fi
}

case "$http_enabled:$tls_enabled" in
  true:true|true:false|false:true) ;;
  false:false) echo '[entrypoint] HTTP and TLS cannot both be disabled' >&2; exit 1 ;;
  *) echo '[entrypoint] FRONTEND_HTTP_ENABLED and FRONTEND_TLS_ENABLED must be true or false' >&2; exit 1 ;;
esac

check_port() {
  case "$2" in
    ''|*[!0-9]*|??????*) echo "[entrypoint] $1 must be a port from 1 to 65535" >&2; exit 1 ;;
  esac
  if [ "$2" -lt 1 ] || [ "$2" -gt 65535 ]; then
    echo "[entrypoint] $1 must be a port from 1 to 65535" >&2
    exit 1
  fi
  # Overrides written up to v1.68 still set 80 and 443.
  if [ "$2" -lt 1024 ]; then
    echo "[entrypoint] warning: $1 is $2, but this image now listens on 8080 (HTTP) and 8443 (HTTPS) by default and the shipped Compose files publish 8080: nothing answers on a published port whose container port differs" >&2
  fi
}

if [ "$http_enabled" = true ]; then check_port FRONTEND_HTTP_PORT "$http_port"; fi
if [ "$tls_enabled" = true ]; then
  check_port FRONTEND_TLS_PORT "$tls_port"
  if [ "$http_enabled" = true ] && [ "$http_port" -eq "$tls_port" ]; then
    echo '[entrypoint] HTTP and TLS ports must differ' >&2
    exit 1
  fi
  case "$reload_interval" in
    ''|*[!0-9]*|???*) echo '[entrypoint] FRONTEND_TLS_RELOAD_INTERVAL must be 1-60 seconds' >&2; exit 1 ;;
  esac
  if [ "$reload_interval" -lt 1 ] || [ "$reload_interval" -gt 60 ]; then
    echo '[entrypoint] FRONTEND_TLS_RELOAD_INTERVAL must be 1-60 seconds' >&2
    exit 1
  fi
  for path in "$cert_file" "$key_file"; do
    # Paths go into nginx directives; reject characters that could inject directives.
    case "$path" in
      ''|*[!a-zA-Z0-9_./-]*) echo '[entrypoint] TLS file paths must be nonempty and contain only letters, digits, _, -, . and /' >&2; exit 1 ;;
    esac
    if [ ! -s "$path" ] || [ ! -r "$path" ]; then
      echo "[entrypoint] TLS file missing, empty or unreadable: $path" >&2
      # Up to v1.68 this image ran as root and read a root-owned key.
      if [ -e "$path" ] && [ ! -r "$path" ]; then
        echo "[entrypoint] this image runs as uid $(id -u), no longer as root: on the host, make the file mounted at $path readable to that uid (chown $(id -u))" >&2
      fi
      exit 1
    fi
  done
  problem=$(tls_cert_problem "$cert_file")
  if [ -n "$problem" ]; then
    echo "[entrypoint] $problem" >&2
    exit 1
  fi
  warn_broad_key_mode "$key_file" '[entrypoint]'
fi

# The ports of this image up to v1.68: 80, and 443 for HTTPS. The Compose files
# of those releases lead there and follow the image tag "latest", so a `docker
# compose pull` puts this image under them. It listens there too, unless a port
# was chosen, and only where a process without rights may: in a Docker
# container it may, on Kubernetes or in the host's network it may not.
old_http_port=
old_tls_port=
free_from=$(cat /proc/sys/net/ipv4/ip_unprivileged_port_start 2>/dev/null || :)
case "$free_from" in
  ''|*[!0-9]*) ;;
  *)
    if [ "$http_enabled" = true ] && [ -z "${FRONTEND_HTTP_PORT:-}" ] && [ "$free_from" -le 80 ] &&
       ! { [ "$tls_enabled" = true ] && [ "$tls_port" -eq 80 ]; }; then
      old_http_port=80
    fi
    if [ "$tls_enabled" = true ] && [ -z "${FRONTEND_TLS_PORT:-}" ] && [ "$free_from" -le 443 ] &&
       ! { [ "$http_enabled" = true ] && [ "$http_port" -eq 443 ]; }; then
      old_tls_port=443
    fi
    ;;
esac

# /tmp is writable even in the Helm read-only-root deployment. Its ConfigMap
# nginx.conf need not include this file, but the image's nginx.conf does.
if ! (mkdir -p /tmp/futureagi-nginx && : > /tmp/futureagi-nginx/listen.conf) 2>/dev/null; then
  echo '[entrypoint] cannot write /tmp/futureagi-nginx/listen.conf: mount a writable /tmp on a read-only root filesystem' >&2
  exit 1
fi
{
  if [ "$http_enabled" = true ]; then
    for port in "$http_port" $old_http_port; do
      printf 'listen %s;\nlisten [::]:%s;\n' "$port" "$port"
    done
  fi
  # Compose files up to v1.68 publish container port 80: answer there too
  # where the runtime lets any uid bind it (Docker sets
  # ip_unprivileged_port_start to 0).
  if [ "$http_enabled" = true ] && [ "$http_port" -ne 80 ] \
    && { [ "$tls_enabled" != true ] || [ "$tls_port" -ne 80 ]; } \
    && [ "$(cat /proc/sys/net/ipv4/ip_unprivileged_port_start 2>/dev/null || echo 1024)" -le 80 ]; then
    printf 'listen 80;\nlisten [::]:80;\n'
  fi
  if [ "$tls_enabled" = true ]; then
    for port in "$tls_port" $old_tls_port; do
      printf 'listen %s ssl;\nlisten [::]:%s ssl;\n' "$port" "$port"
    done
    printf 'ssl_certificate "%s";\nssl_certificate_key "%s";\n' "$cert_file" "$key_file"
    printf '%s\n' 'ssl_protocols TLSv1.2 TLSv1.3;' \
      'ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305;' \
      'ssl_prefer_server_ciphers off;' \
      'ssl_session_cache shared:SSL:10m;' \
      'ssl_session_tickets off;'
  fi
} > /tmp/futureagi-nginx/listen.conf

if [ -n "$old_http_port$old_tls_port" ]; then
  echo "[entrypoint] also listening on port ${old_http_port:-$old_tls_port}${old_http_port:+${old_tls_port:+ and $old_tls_port}}, where the Compose files up to v1.68 lead"
fi

validate_omega_upstream() {
  if ! printf '%s' "$2" | grep -Eq '^https?://[A-Za-z0-9._-]+(:[0-9]{1,5})?/?$'; then
    echo "[entrypoint] $1 must be http(s)://host[:port], with no path" >&2
    exit 1
  fi
}

# Prints the proxy_pass lines of one Omega upstream (http(s)://host[:port]).
# An IP literal or a name in /etc/hosts is proxied as is. Any other host name
# goes through a variable, so nginx resolves it per request with the
# container's DNS server: when it does not resolve (the gateway is not
# running, or COMPOSE_PROFILES=omega without the overlay) /omega/* answers
# 502 and the rest of the UI keeps working, instead of nginx refusing to
# start with "host not found in upstream".
omega_proxy_pass() {
  omega_host=${2#*://}
  omega_host=${omega_host%%:*}
  if printf '%s' "$omega_host" | grep -Eq '^[0-9.]+$' \
    || awk -v h="$omega_host" '$1 !~ /^#/ { for (i = 2; i <= NF; i++) if ($i == h) found = 1 } END { exit !found }' /etc/hosts 2>/dev/null; then
    printf '    proxy_pass %s;\n' "$2"
    return 0
  fi
  omega_resolvers=$(awk '$1 == "nameserver" && !seen[$2]++ { ns = $2; if (ns ~ /:/) ns = "[" ns "]"; out = out (out == "" ? "" : " ") ns } END { print out }' /etc/resolv.conf 2>/dev/null || true)
  if [ -n "$omega_resolvers" ]; then
    printf '    resolver %s valid=10s;\n' "$omega_resolvers"
  fi
  printf '    set $%s %s;\n' "$1" "$2"
  printf '    proxy_pass $%s;\n' "$1"
}

omega_gateway_upstream=${OMEGA_GATEWAY_UPSTREAM:-}
omega_console_upstream=${OMEGA_CONSOLE_UPSTREAM:-}
if [ -n "$omega_gateway_upstream" ]; then
  validate_omega_upstream OMEGA_GATEWAY_UPSTREAM "$omega_gateway_upstream"
  omega_gateway_upstream=${omega_gateway_upstream%/}
fi
if [ -n "$omega_console_upstream" ]; then
  validate_omega_upstream OMEGA_CONSOLE_UPSTREAM "$omega_console_upstream"
  omega_console_upstream=${omega_console_upstream%/}
fi
if ! (: > /tmp/futureagi-nginx/omega.conf) 2>/dev/null; then
  echo '[entrypoint] cannot write /tmp/futureagi-nginx/omega.conf: mount a writable /tmp on a read-only root filesystem' >&2
  exit 1
fi
{
  if [ -n "$omega_gateway_upstream" ]; then
    cat <<EOF
location ^~ /omega/api/ {
$(omega_proxy_pass omega_api_upstream "$omega_gateway_upstream")
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_set_header Host \$http_host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_set_header Upgrade \$http_upgrade;
    proxy_set_header Connection \$http_connection;
}
EOF
  else
    cat <<'EOF'
location = /omega/api/healthz {
    default_type application/json;
    add_header Cache-Control "no-store" always;
    include /etc/nginx/security-headers.conf;
    return 200 '{"live":false}';
}
location ^~ /omega/api/ {
    default_type application/json;
    add_header Cache-Control "no-store" always;
    include /etc/nginx/security-headers.conf;
    return 404 '{"error":"omega_gateway_not_configured"}';
}
EOF
  fi
  if [ -n "$omega_console_upstream" ]; then
    cat <<EOF
location ^~ /omega/console/ {
$(omega_proxy_pass omega_console_upstream "$omega_console_upstream")
    # No URI on proxy_pass and no rewrite: the gateway's Console listener serves
    # only /omega/console/..., so the prefix must reach it unchanged.
    # A header of its own drops the server-level UI headers here
    # (X-Frame-Options DENY, frame-ancestors 'none'), which would stop this UI
    # from framing the Console: the Console sends its own CSP, whose
    # frame-ancestors names the UI origin (OMEGA_CONSOLE_FRAME_ANCESTORS).
    proxy_hide_header X-Content-Type-Options;
    add_header X-Content-Type-Options "nosniff" always;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_set_header Host \$http_host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
}
EOF
  else
    # Unconfigured: an honest 404, so the frame shows its setup panel
    # instead of this UI's own index.html.
    cat <<'EOF'
location ^~ /omega/console/ {
    default_type application/json;
    add_header Cache-Control "no-store" always;
    include /etc/nginx/security-headers.conf;
    return 404 '{"error":"omega_console_not_configured"}';
}
EOF
  fi
} > /tmp/futureagi-nginx/omega.conf

if [ "$tls_enabled" = true ] && [ "${1:-}" = nginx ]; then
  # After exec this PID becomes nginx's master; HUP replaces workers without
  # interrupting connections. A rejected config leaves its old workers alive.
  nginx_pid=$$
  last_hash=$(cat "$cert_file" "$key_file" | md5sum)
  (
    while kill -0 "$nginx_pid" 2>/dev/null; do
      sleep "$reload_interval"
      if [ ! -s "$cert_file" ] || [ ! -s "$key_file" ] ||
         [ ! -r "$cert_file" ] || [ ! -r "$key_file" ]; then
        echo '[tls-reload] certificate or key missing, empty or unreadable; keeping current configuration' >&2
        continue
      fi
      new_hash=$(cat "$cert_file" "$key_file" | md5sum)
      if [ "$new_hash" != "$last_hash" ]; then
        # Logged once per content; a later change is checked again.
        last_hash=$new_hash
        problem=$(tls_cert_problem "$cert_file")
        if [ -n "$problem" ]; then
          echo "[tls-reload] $problem; keeping current configuration" >&2
          continue
        fi
        warn_broad_key_mode "$key_file" '[tls-reload]'
        echo '[tls-reload] certificate files changed; signalling nginx master' >&2
        kill -HUP "$nginx_pid" 2>/dev/null || exit 0
      fi
    done
  ) &
fi

exec "$@"
