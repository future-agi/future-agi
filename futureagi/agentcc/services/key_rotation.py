"""Read side of gateway API key secret rotation (TH-14033).

The gateway marks each request log row with the secret that authenticated it
(metadata ``auth_key_slot``: ``current`` or ``previous``). The key's detail page
reads the previous secret's last use and request count from those rows, so an
admin can see when every app has moved to the new secret.
"""

from django.db.models import Count, Max

from agentcc.models import AgentccRequestLog

AUTH_KEY_SLOT_METADATA = "auth_key_slot"
PREVIOUS_SECRET_SLOT = "previous"


def previous_secret_usage(api_key):
    """The previous secret's last use and request count since the rotation.

    Returns ``{"last_used_at": datetime | None, "request_count": int}``, or an
    empty dict for a key that was never rotated.
    """
    if api_key.secret_rotated_at is None:
        return {}
    rows = AgentccRequestLog.no_workspace_objects.filter(
        organization_id=api_key.organization_id,
        api_key_id=api_key.gateway_key_id,
        deleted=False,
        started_at__gte=api_key.secret_rotated_at,
        # jsonb containment, which the metadata GIN index serves.
        metadata__contains={AUTH_KEY_SLOT_METADATA: PREVIOUS_SECRET_SLOT},
    ).aggregate(last_used_at=Max("started_at"), request_count=Count("id"))
    return {
        "last_used_at": rows["last_used_at"],
        "request_count": rows["request_count"] or 0,
    }
