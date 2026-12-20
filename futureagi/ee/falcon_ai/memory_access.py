"""Who may change the shared workspace memory the assistant reads.

Workspace memory is shared: every member's chat loads it into the assistant's
context. Changing it is a workspace write, so it follows the same rule as
every other workspace write: members, admins and owners may change it,
viewers may only read it. The rule applies to every conversation, whatever
the request or the history behind it.
"""

from typing import Any

SHARED_MEMORY_WRITE_DENIED = (
    "Your role in this workspace is read-only, so shared workspace memory "
    "was not changed. Ask a workspace admin for the Member role."
)


def can_change_shared_memory(user: Any, workspace: Any) -> bool:
    """Whether ``user`` may save or remove shared memory in ``workspace``."""
    if user is None or workspace is None:
        return False
    if not getattr(user, "is_authenticated", False):
        return False
    allowed: bool = bool(user.can_write_to_workspace(workspace))
    return allowed
