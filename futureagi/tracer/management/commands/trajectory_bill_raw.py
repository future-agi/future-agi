"""Enable, disable, or inspect the collector raw-billing override key.

Manages ``fi:trajectory:bill_raw`` on the collector Redis database
(``REDIS_URL`` host, database ``FI_TRAJECTORY_SEEN_REDIS_DB``):

    python manage.py trajectory_bill_raw --status
    python manage.py trajectory_bill_raw --enable [--reason "<note>"]
    python manage.py trajectory_bill_raw --disable

While ``fi:trajectory:bill_raw`` exists, collectors bill deduplicated
storage-mode spans at raw bytes (``billing_basis="raw"``) without a deploy,
within the collector's 10-second cache TTL.
"""

from __future__ import annotations

import getpass
import json
from datetime import datetime, timezone

from django.core.management.base import BaseCommand

from tracer.services.trajectory_seen_contract import open_seen_redis

BILL_RAW_KEY = "fi:trajectory:bill_raw"


def _operator() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return ""


def _redis_target(client) -> str:
    """Return credential-free ``redis=host:port db=N`` target description."""
    pool = getattr(client, "connection_pool", None)
    kwargs = getattr(pool, "connection_kwargs", None) or {}
    if kwargs.get("path"):
        where = f"unix:{kwargs['path']}"
    else:
        where = f"{kwargs.get('host', '?')}:{kwargs.get('port', '?')}"
    return f"redis={where} db={kwargs.get('db', '?')}"


class Command(BaseCommand):
    help = "Enable, disable, or inspect fi:trajectory:bill_raw in collector Redis."

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--enable",
            action="store_true",
            help="Set fi:trajectory:bill_raw so collectors bill raw bytes.",
        )
        action.add_argument(
            "--disable",
            action="store_true",
            help="Delete fi:trajectory:bill_raw to restore configured billing.",
        )
        action.add_argument(
            "--status",
            action="store_true",
            help="Show whether fi:trajectory:bill_raw is currently set.",
        )
        parser.add_argument(
            "--reason",
            default="",
            help="Optional audit reason recorded with --enable.",
        )

    def handle(self, *args, **options):
        client = open_seen_redis()
        target = _redis_target(client)
        if options["enable"]:
            payload = {
                "enabled_at": datetime.now(timezone.utc).isoformat(),
                "operator": _operator(),
                "reason": options.get("reason") or "",
            }
            client.set(BILL_RAW_KEY, json.dumps(payload, sort_keys=True))
            report = {
                "action": "enable",
                "key": BILL_RAW_KEY,
                "bill_raw": True,
                "redis_target": target,
                "payload": payload,
            }
        elif options["disable"]:
            deleted = bool(client.delete(BILL_RAW_KEY))
            report = {
                "action": "disable",
                "key": BILL_RAW_KEY,
                "bill_raw": False,
                "deleted": deleted,
                "redis_target": target,
            }
        else:
            raw_val = client.get(BILL_RAW_KEY)
            report = {
                "action": "status",
                "key": BILL_RAW_KEY,
                "bill_raw": raw_val is not None,
                "redis_target": target,
                "value": raw_val,
            }
        self.stdout.write(json.dumps(report, sort_keys=True))
