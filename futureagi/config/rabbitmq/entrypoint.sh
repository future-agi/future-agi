#!/bin/sh
set -eu
/bin/sh /etc/rabbitmq/futureagi-preflight.sh /var/lib/rabbitmq "${RABBITMQ_NODENAME:-}"
# No chown, cookie creation or broker execution happens before admission.
exec /usr/local/bin/docker-entrypoint.sh rabbitmq-server
