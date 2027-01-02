"""The workspace memories that one caller may read, as Postgres has them.

``shown_today`` is the read of the old loop. The two others take the authenticated
``ToolContext`` and check its access first, by the same rules. They have a time limit
that Postgres itself keeps, so a slow query gives its thread and its connection back.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

from channels.db import database_sync_to_async
from django.db import router, transaction

from ee.falcon_ai.memory.words import ranked_by_words
from ee.falcon_ai.tool_scope import authenticated_tool_scope


class MemoryAccessDenied(Exception):
    """There is no workspace, or the caller may not read this one."""


@contextmanager
def _readable(context: Any, seconds: float) -> Iterator[Any]:
    """The caller's memories, newest first, for as long as the block runs."""
    # Imported here: the recall check runs without a database.
    from ee.falcon_ai.models import FalconMemory
    from tfc.temporal.common.db_limits import local_limits

    using = router.db_for_read(FalconMemory)
    limit = max(1, int(seconds * 1000))
    with (
        transaction.atomic(using=using),
        local_limits(statement_ms=limit, lock_ms=limit, using=using),
    ):
        user, workspace = context.user, context.workspace
        organization = context.organization
        if (
            user is None
            or organization is None
            or workspace is None
            # A copy of a workspace that has moved to another organization.
            or workspace.organization_id != organization.pk
            or not user.can_access_workspace(workspace)
        ):
            raise MemoryAccessDenied
        with authenticated_tool_scope(context):
            yield (
                FalconMemory.objects.using(using)
                .filter(organization=organization, workspace=workspace)
                .order_by("-created_at", "-id")
            )


@database_sync_to_async
def shown_today(context: Any) -> list[dict[str, str]]:
    """The memories that the old loop reads for its prompt: by its own code, in its own
    order, and with as much patience. Their names and texts only."""
    from ee.falcon_ai.agent import AgentLoop

    loop = SimpleNamespace(tool_context=context)
    shown: list[dict[str, str]] = AgentLoop.__dict__["_load_memories"].func(loop)
    return shown


def newest_memories(context: Any, limit: int, seconds: float) -> list[dict[str, Any]]:
    with _readable(context, seconds) as memories:
        fields = ("id", "key", "value", "source", "updated_at")
        return list(memories.values(*fields)[:limit])


def search_memories(
    context: Any, query: str, limit: int, seconds: float
) -> tuple[int, list[dict[str, Any]]]:
    """How many memories hold a word of ``query``, and the ``limit`` best of them."""
    until = time.monotonic() + seconds
    with _readable(context, seconds) as memories:
        # In portions, because this reads every memory of the workspace.
        rows = memories.values_list("id", "key", "value").iterator(chunk_size=500)
        texts = ((id_, f"{key}: {value}") for id_, key, value in rows)
        found = ranked_by_words(query, texts, until)
        best = found[:limit]
        whole = {
            row["id"]: row
            for row in memories.filter(id__in=best).values("id", "key", "value")
        }
    return len(found), [whole[id_] for id_ in best if id_ in whole]
