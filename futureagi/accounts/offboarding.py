"""Member offboarding and fail-closed hard-erasure public entrypoints."""

from accounts.services.hard_erase import (
    HardEraseRefused,
    authorized_scope,
    install_hard_erase_guard,
    locked_preflight,
)
from accounts.services.offboarding import (
    actor_outranks,
    actor_outranks_in_workspace,
    hard_erase_member,
    hard_erase_organization,
    holds_workspace_admin_seat,
    may_grant_seat,
    offboard_organization_member,
    organization_level,
    readmit_retained_member,
    workspace_rank,
)

__all__ = [
    "HardEraseRefused",
    "actor_outranks",
    "actor_outranks_in_workspace",
    "authorized_scope",
    "hard_erase_member",
    "hard_erase_organization",
    "holds_workspace_admin_seat",
    "install_hard_erase_guard",
    "locked_preflight",
    "may_grant_seat",
    "offboard_organization_member",
    "organization_level",
    "readmit_retained_member",
    "workspace_rank",
]
