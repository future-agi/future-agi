"""The rule the assistant's user tools apply before they change a pending
organization invite. Any tool that rewrites one (the invite tool when it
merges or refreshes it, the role tool when the role change carries over to
it) checks every such invite with ``may_replace_pending_invite`` first, and
records the acting user as its inviter when it writes it."""


def may_replace_pending_invite(actor, actor_level, invite):
    """Whether the actor may change a pending invite, which someone else may
    have sent. The actor is an organization Admin or Owner here, so their
    level in every workspace of the organization is the higher of that and
    Workspace Admin, as access checks resolve it.

    An invite the actor sent may be changed when they could still send it:
    its organization level is one they may grant (the same or below their
    own; an Owner may grant Owner). Its workspace seats need no check, as
    Workspace Admin is the highest seat and the actor holds it everywhere;
    an invite of theirs with no seats may be changed too.

    Any other invite takes the level and seat parts of the rule a pending
    change sets for Members page inviters below org Admin (that rule also
    checks the recorded inviter's rank, which these tools do not): its
    organization level is below the actor's, and each workspace seat is below
    the actor's level there. Such an invite with no workspace seats leaves
    nothing to weigh in a workspace; only an Owner, who may grant every level
    below their own anywhere, changes it.
    """
    from tfc.constants.levels import Level
    from tfc.permissions.utils import can_invite_at_level

    if invite.invited_by_id == actor.id:
        return can_invite_at_level(actor_level, invite.level)

    if invite.level >= actor_level:
        return False
    entries = invite.workspace_access or []
    if not entries:
        return actor_level >= Level.OWNER
    actor_ws_level = max(actor_level, Level.WORKSPACE_ADMIN)
    return all(
        entry.get("level", Level.WORKSPACE_VIEWER) < actor_ws_level
        for entry in entries
    )
