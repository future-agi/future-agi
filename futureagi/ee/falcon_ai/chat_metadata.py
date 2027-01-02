"""One way to write into the metadata of a chat: under the lock of its row.

Several runs, tabs and workers share that field, each for entries of its own: held
calls and their question, changes that were started, a note on the summary. Whoever
stores a copy that was read before takes away what the others have written since.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from django.db import DatabaseError, connection, transaction

# All chats of a worker share one database thread, so whoever waits for a row that
# somebody else holds makes the others wait too.
LOCK_SECONDS = 3


def wait_shortly_for_locks() -> None:
    """For the rest of this transaction. A lock that is not given is an
    ``OperationalError``: the database is busy, as it may be away."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('lock_timeout', %s, true)", [f"{LOCK_SECONDS}s"]
        )


class ChatIsGone(DatabaseError):
    """The row was deleted, so there is nothing to write into."""


def change_stored_metadata(
    conversation_id: Any,
    change: Callable[[dict[str, Any]], Any],
    *,
    may_read_first: Callable[[Any], bool] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Let ``change`` edit the stored metadata; return what it returns, and the new
    metadata. Runs on a database thread. Raises an ``OperationalError`` when somebody
    holds the row for longer than ``LOCK_SECONDS``.

    ``may_read_first``: whether these stored entries may be read without a lock, to find
    out that nothing is to be stored. Most messages answer nothing, and must not wait.
    """
    from ee.agent_runtime.change_record import savable
    from ee.falcon_ai.models import Conversation

    rows = Conversation.no_workspace_objects.filter(pk=conversation_id)

    def changed(stored: Any) -> tuple[Any, dict[str, Any], bool]:
        before = stored if isinstance(stored, dict) else {}
        after = copy.deepcopy(before)
        result = change(after)
        # One character that Postgres refuses would lose all of it.
        after = savable(after)
        return result, after, after != before

    if may_read_first is not None:
        unlocked = rows.values_list("metadata", flat=True).first()
        if may_read_first(unlocked):
            result, after, differs = changed(unlocked)
            if not differs:
                return result, after
    with transaction.atomic():
        wait_shortly_for_locks()
        row = rows.select_for_update(no_key=True).values_list("metadata").first()
        if row is None:
            raise ChatIsGone("the chat is gone")
        result, after, differs = changed(row[0])
        if differs:
            rows.update(metadata=after)
    return result, after
