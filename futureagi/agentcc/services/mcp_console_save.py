"""The mcp section of the console's own saves: update-config, the single-section
MCP actions and POST org-configs/.

These do not go through ``org_config_writer``, so what its rules keep true of
connectors and virtual servers is kept true for them here, in one place.
"""

from collections.abc import Mapping
from typing import Any

from rest_framework import serializers

from agentcc.serializers.org_config import refuse_connector_changes
from agentcc.services.connector_virtual_bundles import _new_virtual_server_id
from agentcc.services.mcp_default_server import with_default_server
from agentcc.services.mcp_revisions import drop_stale_pins
from agentcc.services.settings_errors import SettingsRefused


def prepared_mcp(mcp: Any, previous: Any) -> Any:
    """``mcp`` as it is stored in place of ``previous``, read under the org's
    lock:

    - the default virtual server follows the servers (``with_default_server``);
    - a connector keeps its catalog record and joins no other virtual server,
      where it would run without its approvals (``refuse_connector_changes``);
    - a server that is gone or moved leaves no pins (``drop_stale_pins``);
    - each virtual server has an id: the gateway keeps approvals and limits by
      it, and refuses every call that needs one on a virtual server without.

    A section left as it was is not touched. Raises SettingsRefused."""
    if mcp == previous:
        return mcp
    mcp = with_default_server(mcp, previous)
    try:
        refuse_connector_changes(mcp, previous)
    except serializers.ValidationError as exc:
        detail = exc.detail[0] if isinstance(exc.detail, list) else exc.detail
        raise SettingsRefused(str(detail)) from exc
    if not isinstance(mcp, dict):
        return mcp
    mcp = dict(mcp)
    drop_stale_pins(mcp, previous if isinstance(previous, dict) else None)
    if isinstance(mcp.get("virtual_servers"), dict):
        mcp["virtual_servers"] = _with_ids(mcp["virtual_servers"], previous)
    return mcp


def _with_ids(virtual_servers: dict[str, Any], previous: Any) -> dict[str, Any]:
    held = previous.get("virtual_servers") if isinstance(previous, dict) else None
    held = held if isinstance(held, Mapping) else {}
    out = {}
    for slug, entry in virtual_servers.items():
        if isinstance(entry, dict) and not entry.get("id"):
            before = held.get(slug)
            if isinstance(before, Mapping):
                stored_id = before.get("id")
                if stored_id:
                    entry = {**entry, "id": stored_id}
                # Leave an existing entry stored without an id for
                # enforce_mcp_write, which records any id it issues.
            else:
                entry = {**entry, "id": _new_virtual_server_id()}
        out[slug] = entry
    return out
