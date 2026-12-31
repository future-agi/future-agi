"""Data a simulate migration needs in place before ``migrate`` runs it.

``0186_scrub_user_api_key_from_call_metadata`` removes an old key from
``call_metadata`` with an UPDATE of that column alone. Postgres logs such an
UPDATE without the row's other long values unless the table has full replica
identity, and a ClickHouse mirror then keeps empty values for them, such as
``eval_outputs``, in its newest version of the call.

Deployed migration files are immutable (``scripts/check_update_safety.py``), so
0186 stays as it is. A ``pre_migrate`` receiver on this app removes the key
first, with an UPDATE that writes the long columns of the row again, and leaves
0186 no call to change:

- it acts only when the plan about to run applies 0186 forwards and the calls'
  table exists, so fresh installs, databases that already have 0186 and
  ``migrate --check``/``--plan`` are untouched;
- each call is one UPDATE that commits by itself on the database ``migrate``
  targets (``using``), so no lock outlasts a row, and a stopped run goes on
  where it was when ``migrate`` starts again;
- the content of the other columns and ``updated_at`` stay the same.
"""

from __future__ import annotations

import structlog
from django.db import connections

logger = structlog.get_logger(__name__)

TABLE = "simulate_call_execution"
SCRUB_MIGRATION = (
    "simulate",
    "0186_scrub_user_api_key_from_call_metadata",
)


def _applies_scrub(plan) -> bool:
    return any(
        (migration.app_label, migration.name) == SCRUB_MIGRATION and not backwards
        for migration, backwards in plan or ()
    )


def scrub_calls_before_0186(sender, using="default", plan=None, **kwargs):
    """``pre_migrate`` receiver: remove the key with the long columns kept."""
    if not _applies_scrub(plan):
        return
    connection = connections[using]
    if connection.vendor != "postgresql":
        return
    if TABLE not in connection.introspection.table_names():
        return
    from simulate.management.commands.scrub_call_metadata_keys import (
        scrub_call_executions,
    )

    scrubbed = scrub_call_executions(using=using)
    if scrubbed:
        logger.info(
            "simulate_call_metadata_keys_scrubbed", rows=scrubbed, database=using
        )
