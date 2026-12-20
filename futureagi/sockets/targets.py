"""Shared relay/subscriber target names, including established prompt job IDs."""

from uuid import UUID

# Keep the prompt endpoint prefixes: existing clients subscribe to the returned
# generate_<uuid>/improve_<uuid> value, not just its UUID suffix.
PROMPT_JOB_PREFIXES = ("generate_", "improve_")
TARGET_PATTERN = (
    r"^(?:(?:generate|improve)_)?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![\s\S])"
)


def normalize_socket_target(value: str | UUID) -> str:
    value = str(value)
    prefix = ""
    for candidate in PROMPT_JOB_PREFIXES:
        if value.startswith(candidate):
            prefix, value = candidate, value[len(candidate) :]
            break
    return prefix + str(UUID(value))


def relay_group(organization_id, subscription=None) -> str:
    """Isolate the relay protocol from groups joined by pre-v2 workers."""
    # Accepted unbound targets: client-chosen opaque IDs cannot be published to;
    # DataConsumer refuses bare UUIDs that name no template (unknown_target);
    # generate_/improve_ IDs are returned
    # only to the requesting caller. Keep the job object-message guard in
    # tfc/utils/api_serializers.py (pinned by test_websocket_message_contract.py)
    # until TH-11020 provides a binding store.
    room = f"ws2.{organization_id}"
    if subscription is None:
        return room
    try:
        subscription = normalize_socket_target(subscription)
    except ValueError:
        # Keep opaque identifiers used by older subscription clients.
        pass
    return f"{room}.{subscription}"


def relay_delivery(
    organization_id,
    message,
    subscription=None,
    *,
    workspace_id=None,
    workspace_scoped=False,
):
    """Bind the channel-layer destination and its routing metadata together."""
    target: dict[str, str | None] = (
        {"kind": "organization", "id": str(organization_id)}
        if subscription is None
        else {"kind": "subscription", "id": str(subscription)}
    )
    if workspace_id is not None or workspace_scoped:
        scoped_ws = str(workspace_id) if workspace_id is not None else None
        target["workspace_id"] = scoped_ws
    return relay_group(organization_id, subscription), {
        "type": "send_data",
        "target": target,
        "data": message,
    }
