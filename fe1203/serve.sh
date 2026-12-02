#!/bin/bash
# serve.sh <TREE>...: (re)start the harness nginx (own master, this user, prefix /srv/c/nginx) serving each listed
# tree's dist on its cells.json port with THAT tree's frontend/nginx.conf + security-headers.conf. The only edits:
#   include /tmp/futureagi-nginx/listen*.conf;    -> listen 127.0.0.1:<port>;
#   root /usr/share/nginx/html;                   -> root /srv/c/trees/<TREE>/frontend/dist;
#   include /etc/nginx/security-headers.conf;     -> include /srv/c/nginx/<TREE>-security-headers.conf;
#   + one access_log line (byte counts) after the first "server {".
# Then checks per tree: SPA route 200 with the no-cache header, the largest hashed JS gzip-encoded with the
# immutable header, config.js carrying VITE_HOST_API. Explicit rc checks, STOP + exit 1 on any failure.
set -uo pipefail
N=/srv/c/nginx; R=/srv/c/results; L=/srv/c/lane
stop(){ echo "STOP serve: $*"; exit 1; }
(( $# >= 1 )) || stop "usage: serve.sh <TREE>..."
mkdir -p "$N/servers" "$N/tmp" "$R/server" /srv/c/logs || stop "mkdir"
rm -f "$N"/servers/*.conf
# No "-e <error log>" switch: it exists only in nginx >= 1.19.5 (Ubuntu 22.04 ships 1.18.0). The error log is set
# in the main config instead; nginx 1.18 may still print a harmless alert about its compiled-in default log path
# before it reads the config.
NG=(nginx -p "$N" -c "$N/nginx.conf")

cat > "$N/nginx.conf" <<EOF
error_log /srv/c/logs/nginx-error.log;
worker_processes 2;
pid $N/nginx.pid;
events { worker_connections 1024; }
http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    sendfile on;
    tcp_nopush on;
    keepalive_timeout 65;
    client_body_temp_path $N/tmp/body;
    proxy_temp_path $N/tmp/proxy;
    fastcgi_temp_path $N/tmp/fastcgi;
    uwsgi_temp_path $N/tmp/uwsgi;
    scgi_temp_path $N/tmp/scgi;
    log_format fe1202 '\$msec \$request_time \$server_port \$status \$bytes_sent \$body_bytes_sent \$request_method \$request_uri \$sent_http_content_encoding \$sent_http_cache_control';
    # The packaged default /var/log/nginx/access.log is not writable by this user; each server logs itself.
    access_log off;
    include $N/servers/*.conf;
}
EOF

for T in "$@"; do
  PORT=$(python3 -I "$L/cells.py" port "$T") || stop "unknown tree $T"
  F=/srv/c/trees/$T/frontend; DIST=$F/dist
  [[ -f $DIST/index.html && -f $DIST/config.js ]] || stop "$T dist incomplete"
  cp "$F/security-headers.conf" "$N/$T-security-headers.conf" || stop "$T security-headers.conf missing"
  sed -e "s#include /tmp/futureagi-nginx/listen\*\.conf;#listen 127.0.0.1:$PORT;#" \
      -e "s#root /usr/share/nginx/html;#root $DIST;#g" \
      -e "s#include /etc/nginx/security-headers.conf;#include $N/$T-security-headers.conf;#g" \
      -e "0,/^server {/s#^server {#server {\n    access_log $R/server/nginx-$T.log fe1202;#" \
      "$F/nginx.conf" > "$N/servers/$T.conf" || stop "$T sed"
  c="$N/servers/$T.conf"
  grep -q "listen 127.0.0.1:$PORT;" "$c" || stop "$T: listen not rewritten"
  ! grep -qE '/usr/share/nginx/html|/tmp/futureagi-nginx|/etc/nginx/security-headers.conf' "$c" || stop "$T: unrewritten path left in $c"
  [[ $(grep -c "access_log $R/server/nginx-$T.log fe1202;" "$c") == 1 ]] || stop "$T: access_log not inserted once"
  touch "$R/server/nginx-$T.log" || stop "log touch"
done

if [[ -f $N/nginx.pid ]] && kill -0 "$(cat "$N/nginx.pid")" 2>/dev/null; then
  "${NG[@]}" -s quit || stop "nginx quit failed"
  for _ in $(seq 1 50); do [[ -f $N/nginx.pid ]] || break; sleep 0.2; done
  [[ ! -f $N/nginx.pid ]] || stop "nginx did not stop"
fi
"${NG[@]}" -t > /srv/c/logs/nginx-t.log 2>&1 || { cat /srv/c/logs/nginx-t.log; stop "nginx -t failed"; }
"${NG[@]}" || stop "nginx start failed"
sleep 0.5

for T in "$@"; do
  PORT=$(python3 -I "$L/cells.py" port "$T")
  DIST=/srv/c/trees/$T/frontend/dist
  H=$R/server/headers-$T.txt; : > "$H"
  # SPA fallback: an app route answers index.html with the never-cache header (location ~* \.html$).
  curl -sS -D - -o /dev/null "http://127.0.0.1:$PORT/auth/jwt/login" >> "$H" || stop "$T curl spa"
  grep -q '^HTTP/1.1 200' "$H" || stop "$T SPA route not 200"
  grep -qi '^Cache-Control: no-cache, no-store, must-revalidate' "$H" || stop "$T SPA route Cache-Control"
  js=$(cd "$DIST" && ls -S assets/*.js | head -1)
  echo "--- /$js" >> "$H"
  curl -sS -D - -o /dev/null -H 'Accept-Encoding: gzip, deflate, br' "http://127.0.0.1:$PORT/$js" > "$H.js" || stop "$T curl js"
  cat "$H.js" >> "$H"
  grep -q '^HTTP/1.1 200' "$H.js" || stop "$T asset not 200"
  grep -qi '^Content-Encoding: gzip' "$H.js" || stop "$T asset not gzip"
  grep -qi '^Cache-Control: public, immutable' "$H.js" || stop "$T asset Cache-Control"
  rm -f "$H.js"
  echo "--- /config.js" >> "$H"
  curl -sS "http://127.0.0.1:$PORT/config.js" | grep -qF 'VITE_HOST_API: "http://127.0.0.1:8000",' || stop "$T config.js"
  curl -sS -f -o /dev/null "http://127.0.0.1:$PORT/speedapp-blank.html" || stop "$T blank page"
  echo "serve $T :$PORT ok"
done
