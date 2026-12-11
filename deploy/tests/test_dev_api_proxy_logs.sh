#!/bin/sh
# Exercise the rendered config with the Compose proxy image, without publishing
# ports, contacting Compose services, or sending any request to Django.
set -eu
template=$(dirname "$0")/../dev-api-proxy/default.conf.template
docker run --rm -i --pull=never --network none \
    -v "$(cd "$(dirname "$template")" && pwd)/default.conf.template:/etc/nginx/templates/default.conf.template:ro" \
    -e 'NGINX_ENVSUBST_FILTER=^DEV_API_PROXY_' -e DEV_API_PROXY_BACKEND_HOST=backend \
    -e DEV_API_PROXY_OTLP_MAX_BODY_SIZE=16m -e DEV_API_PROXY_CONNECT_TIMEOUT=5s \
    -e DEV_API_PROXY_READ_TIMEOUT=30s -e DEV_API_PROXY_SEND_TIMEOUT=30s \
    nginx:1.27-alpine sh -eu <<'PROBE'
/docker-entrypoint.d/20-envsubst-on-templates.sh
# Only the two upstream addresses are fixture-specific.
sed -i 's/server backend:80 resolve;/server 127.0.0.1:18080;/; s/server fi-collector:4318 resolve;/server 127.0.0.1:18080;/' /etc/nginx/conf.d/default.conf
printf '%s\n' 'server { listen 127.0.0.1:18080; access_log off; return 200 "ok"; }' >/etc/nginx/conf.d/responder.conf
# Capture the same destination that normally goes to container stdout.
rm /var/log/nginx/access.log
touch /var/log/nginx/access.log
nginx
for path in /model-hub/skills /model-hub/skills/; do
    test "$(wget -qO- "http://127.0.0.1:8000${path}?content_search=synthetic-log-marker")" = ok
done
test "$(wget -qO- 'http://127.0.0.1:8000/health/?page=1')" = ok
grep -Fq 'GET /health/?page=1' /var/log/nginx/access.log
if grep -Fq synthetic-log-marker /var/log/nginx/access.log; then
    echo 'Private collection query was present in the proxy access log.' >&2
    exit 1
fi
# A refused backend makes nginx answer 502 and write the request line to its
# error log, as a backend recreate does on DEV.
rm /var/log/nginx/error.log
touch /var/log/nginx/error.log
sed -i 's/server 127.0.0.1:18080;/server 127.0.0.1:18081;/' /etc/nginx/conf.d/default.conf
nginx -s reload
sleep 1
for path in /model-hub/skills /model-hub/skills/; do
    wget -qO- "http://127.0.0.1:8000${path}?content_search=synthetic-log-marker" >/dev/null 2>&1 || true
done
wget -qO- 'http://127.0.0.1:8000/health/?page=2' >/dev/null 2>&1 || true
sleep 1
grep -Fq 'GET /health/?page=2' /var/log/nginx/error.log
if grep -Fq synthetic-log-marker /var/log/nginx/error.log /var/log/nginx/access.log; then
    echo 'Private collection query was present in the proxy error log.' >&2
    exit 1
fi
PROBE
