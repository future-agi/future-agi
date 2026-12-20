#!/bin/sh
# Entry point of the fake standalone image (see Dockerfile). sh stays PID 1
# with a TERM trap, so `docker stop` (a Compose recreate) takes no 10 s grace.
trap 'exit 0' TERM INT
mkdir -p /data /www/api/health /www/ui /app/backend /usr/local/bin
cat <<'PYEOF' > /usr/local/bin/python
#!/bin/sh
if [ "${1:-}" = "manage.py" ] && [ "${2:-}" = "seal_org_api_keys" ]; then
  if [ -n "${FAKE_SEAL_CHECK_FAIL:-}" ] || [ -f /data/fail-seal-check ]; then
    echo '{"legacy_plaintext":1}' >&2
    exit 1
  fi
  echo '{"total":0,"sealed":0,"legacy_plaintext":0,"undecryptable":0,"missing_hash":0,"rehash_needed":0,"missing_hint":0,"needs_hash_or_hint":0}'
  exit 0
fi
echo "fake python: unexpected arguments: $*" >&2
exit 127
PYEOF
chmod +x /usr/local/bin/python
ln -sf /usr/local/bin/python /bin/python
echo "start $VERSION $MODE $FLAVOR $(date +%s)" >> /data/history
case "$MODE" in
  crash)
    echo "fake app $VERSION crashes on start" >&2
    exit 1
    ;;
  slow)
    # Looks like Django migrations to bin/update's readiness loop.
    i=1
    steps=$((SLOW_SECONDS / 2))
    while [ "$i" -le "$steps" ]; do
      echo "  Applying fake.$(printf '%04d' "$i")_migration... OK"
      sleep 2 &
      wait $!
      i=$((i + 1))
    done
    ;;
esac
echo "ui $VERSION" > /www/ui/index.html
echo "$VERSION $MODE $FLAVOR" > /www/api/version.txt
# unhealthy: the UI answers, the API's /health/ never does.
[ "$MODE" = unhealthy ] || echo ok > /www/api/health/index.html
echo "$VERSION" > /data/schema
httpd -p 3000 -h /www/ui
httpd -f -p 8000 -h /www/api &
api=$!
trap 'kill "$api" 2>/dev/null; exit 0' TERM INT
echo "fake app $VERSION ($MODE) serving"
wait "$api"
