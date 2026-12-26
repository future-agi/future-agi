"""Saved MCP server credentials: shown as a placeholder, kept on save.

The gateway sends an MCP server's ``auth.token`` (bearer) or ``auth.key``
(API key) to the server's URL. A read of the org config shows each saved one
as the placeholder, whatever the reader's role. A save that sends the
placeholder back keeps the value saved for the same server, as long as the
server keeps the URL it was saved with. Any other change of URL needs the
value entered again.
"""

import copy
from collections.abc import Mapping
from typing import Any

from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

# The auth values of an MCP server that are credentials.
MCP_CREDENTIAL_KEYS = ("token", "key")

# What a read shows in place of each saved MCP server credential: the
# org-config placeholder, which carries no part of the value.
MCP_CREDENTIAL_PLACEHOLDER = ENCRYPTED_SENTINEL


# What a version diff shows for a server credential that differs between the
# two versions: the change, never either value.
MCP_CREDENTIAL_CHANGED = "changed"


class MCPCredentialNotKept(ValueError):
    """A placeholder was sent where no saved value can be kept."""


class MCPTextRefused(ValueError):
    """Submitted MCP settings hold text that cannot be saved.

    The message names paths only, never a value.
    """


def _refuse_unsavable_text(sent: Any, what: str) -> None:
    """Raise MCPTextRefused for a NUL character or text that is not UTF-8.

    This runs on what was submitted, before a placeholder is put back as the
    saved value: the database error for such text quotes the JSON around it.
    """
    # Imported here: the serializers package imports this module.
    from agentcc.serializers.provider_credential import (
        nul_character_error,
        unencodable_text_error,
    )

    reason = nul_character_error(sent, what) or unencodable_text_error(sent, what)
    if reason:
        raise MCPTextRefused(reason)


def _holds_value(value: object) -> bool:
    # An empty value reads back as stored, so a read tells a cleared field
    # from a saved one. Masking and restoring share this, so a read sent back
    # unchanged always restores what is saved.
    return not (value is None or (isinstance(value, str) and not value.strip()))


def masked_mcp_settings(mcp: Any) -> Any:
    """A copy of ``mcp`` with each saved server credential as the placeholder.

    ``mcp`` itself is left unchanged. Everything else reads back as stored.
    """
    masked = copy.deepcopy(mcp)
    servers = masked.get("servers") if isinstance(masked, dict) else None
    if not isinstance(servers, dict):
        return masked
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        auth = server.get("auth")
        if isinstance(auth, dict):
            for key in MCP_CREDENTIAL_KEYS:
                if _holds_value(auth.get(key)):
                    auth[key] = MCP_CREDENTIAL_PLACEHOLDER
        cred = server.get("credential")
        secret = cred.get("secret") if isinstance(cred, dict) else None
        if isinstance(secret, dict):
            if _holds_value(secret.get("value")):
                secret["value"] = MCP_CREDENTIAL_PLACEHOLDER
            parts = secret.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and _holds_value(part.get("value")):
                        part["value"] = MCP_CREDENTIAL_PLACEHOLDER
    return masked


def masked_mcp_pair(old: Any, new: Any) -> tuple[Any, Any]:
    """Masked copies of two versions' MCP settings, for a diff.

    A credential that both versions hold with different values shows as the
    placeholder in ``old`` and as ``MCP_CREDENTIAL_CHANGED`` in ``new``, so a
    rotation shows in the diff without either value.
    """
    old_masked = masked_mcp_settings(old)
    new_masked = masked_mcp_settings(new)
    old_servers = old.get("servers") if isinstance(old, dict) else None
    new_servers = new.get("servers") if isinstance(new, dict) else None
    if not isinstance(old_servers, dict) or not isinstance(new_servers, dict):
        return old_masked, new_masked
    for server_id, new_server in new_servers.items():
        old_server = old_servers.get(server_id)
        old_auth = old_server.get("auth") if isinstance(old_server, dict) else None
        new_auth = new_server.get("auth") if isinstance(new_server, dict) else None
        if not isinstance(old_auth, dict) or not isinstance(new_auth, dict):
            continue
        for key in MCP_CREDENTIAL_KEYS:
            if (
                _holds_value(old_auth.get(key))
                and _holds_value(new_auth.get(key))
                and old_auth[key] != new_auth[key]
            ):
                new_masked["servers"][server_id]["auth"][key] = MCP_CREDENTIAL_CHANGED
    return old_masked, new_masked


def _not_kept(server_id: str, field: str) -> MCPCredentialNotKept:
    return MCPCredentialNotKept(
        f"Enter mcp.servers.{server_id}.{field} again. A saved value is kept only "
        "for the same server and URL."
    )


def mcp_server_with_unsent_credentials(server_id: str, sent: Any, saved: Any) -> Any:
    """``sent``, one edited server, with the saved credential it left out.

    The edit form never holds a saved credential. It sends ``auth`` only to
    replace it, to rename an API key's header (``auth`` without a key) or to
    remove it (``auth.type`` "none"), so no ``auth`` means keep. Kept only at
    the URL it was saved with, as in ``mcp_server_with_saved_credentials``;
    anything else raises MCPCredentialNotKept instead of dropping it unsaid.
    A connector's ``part_values``, which the form does not show, stay the same way,
    and its catalog record always: its approvals at /mcp hold by that record.
    """
    if not isinstance(sent, Mapping) or not isinstance(saved, Mapping):
        return sent
    result = dict(sent)
    record = {k: saved[k] for k in ("catalog_ref", "catalogRef") if k in saved}
    if not {"catalog_ref", "catalogRef"} & set(sent):
        result.update(record)
    moved = sent.get("url") != saved.get("url")
    part_values = saved.get("part_values")
    if part_values and not moved and not {"part_values", "partValues"} & set(sent):
        result["part_values"] = copy.deepcopy(part_values)
    auth = sent.get("auth")
    raw_saved_auth = saved.get("auth")
    saved_auth = raw_saved_auth if isinstance(raw_saved_auth, Mapping) else {}
    if isinstance(auth, Mapping):
        renames_header = (
            auth.get("type") == "api_key"
            and _holds_value(auth.get("header"))
            and not any(_holds_value(auth.get(key)) for key in MCP_CREDENTIAL_KEYS)
        )
        if renames_header:
            if (
                moved
                or saved_auth.get("type") != "api_key"
                or not _holds_value(saved_auth.get("key"))
            ):
                raise _not_kept(server_id, "auth.key")
            result["auth"] = {**auth, "key": saved_auth["key"]}
        return result
    if auth is not None or sent.get("credential") is not None:
        return result
    held = next((k for k in MCP_CREDENTIAL_KEYS if _holds_value(saved_auth.get(k))), "")
    if held:
        if moved:
            raise _not_kept(server_id, f"auth.{held}")
        result["auth"] = copy.deepcopy(dict(saved_auth))
    credential = saved.get("credential")
    if isinstance(credential, Mapping):
        if moved and credential.get("secret"):
            raise _not_kept(server_id, "credential.secret.value")
        result["credential"] = copy.deepcopy(dict(credential))
    return result


def mcp_server_with_saved_credentials(server_id: str, sent: Any, saved: Any) -> Any:
    """``sent`` server settings with each placeholder put back as ``saved`` has it.

    ``saved`` is the server of the same ID in the active version, or None. A
    placeholder keeps the saved value only while the server URL stays the
    one it was saved with. Otherwise MCPCredentialNotKept is raised, naming
    the server ID and the field only. NUL or non-UTF-8 text anywhere in
    ``sent`` raises MCPTextRefused first, naming paths only.
    """
    _refuse_unsavable_text(sent, f"mcp.servers.{server_id}")
    result = sent
    auth = sent.get("auth") if isinstance(sent, Mapping) else None
    if isinstance(auth, Mapping):
        sent_back = [
            key
            for key in MCP_CREDENTIAL_KEYS
            if auth.get(key) == MCP_CREDENTIAL_PLACEHOLDER
        ]
        if sent_back:
            saved_auth = saved.get("auth") if isinstance(saved, Mapping) else None
            restored = dict(auth)
            for key in sent_back:
                prior = saved_auth.get(key) if isinstance(saved_auth, Mapping) else None
                if not _holds_value(prior) or sent.get("url") != saved.get("url"):
                    message = (
                        f"Enter mcp.servers.{server_id}.auth.{key} again. A saved value "
                        "is kept only for the same server and URL."
                    )
                    raise MCPCredentialNotKept(message)
                restored[key] = prior
            result = {**result, "auth": restored}

    cred = result.get("credential") if isinstance(result, Mapping) else None
    secret = cred.get("secret") if isinstance(cred, Mapping) else None
    if isinstance(cred, Mapping) and isinstance(secret, Mapping):
        saved_cred = saved.get("credential") if isinstance(saved, Mapping) else None
        saved_secret = (
            saved_cred.get("secret") if isinstance(saved_cred, Mapping) else None
        )
        restored_secret = dict(secret)
        changed = False
        if secret.get("value") == MCP_CREDENTIAL_PLACEHOLDER:
            prior = (
                saved_secret.get("value") if isinstance(saved_secret, Mapping) else None
            )
            if not _holds_value(prior) or sent.get("url") != saved.get("url"):
                raise MCPCredentialNotKept(
                    f"Enter mcp.servers.{server_id}.credential.secret.value again. "
                    "A saved value is kept only for the same server and URL."
                )
            restored_secret["value"] = prior
            changed = True
        parts = secret.get("parts")
        if isinstance(parts, list):
            saved_parts_raw = (
                saved_secret.get("parts") if isinstance(saved_secret, Mapping) else None
            )
            saved_parts = saved_parts_raw if isinstance(saved_parts_raw, list) else []
            saved_by_key = {
                (p.get("in"), p.get("name")): p.get("value")
                for p in saved_parts
                if isinstance(p, Mapping)
            }
            new_parts = []
            parts_changed = False
            for idx, part in enumerate(parts):
                if (
                    isinstance(part, Mapping)
                    and part.get("value") == MCP_CREDENTIAL_PLACEHOLDER
                ):
                    prior = saved_by_key.get((part.get("in"), part.get("name")))
                    if not _holds_value(prior) or sent.get("url") != saved.get("url"):
                        raise MCPCredentialNotKept(
                            f"Enter mcp.servers.{server_id}.credential.secret.parts[{idx}].value "
                            "again. A saved value is kept only for the same server and URL."
                        )
                    new_parts.append({**part, "value": prior})
                    parts_changed = True
                else:
                    new_parts.append(part)
            if parts_changed:
                restored_secret["parts"] = new_parts
                changed = True
        if changed:
            result = {**result, "credential": {**cred, "secret": restored_secret}}
    return result


def mcp_with_saved_credentials(sent: Any, saved: Any) -> Any:
    """``sent`` MCP settings with each server placeholder put back as saved.

    ``saved`` is the MCP section of the active version, or None. See
    ``mcp_server_with_saved_credentials`` for the rule. The whole section is
    checked for NUL or non-UTF-8 text before anything is put back.
    """
    _refuse_unsavable_text(sent, "mcp")
    servers = sent.get("servers") if isinstance(sent, Mapping) else None
    if not isinstance(servers, Mapping):
        return sent
    saved_servers = saved.get("servers") if isinstance(saved, Mapping) else None
    if not isinstance(saved_servers, Mapping):
        saved_servers = {}
    return {
        **sent,
        "servers": {
            server_id: mcp_server_with_saved_credentials(
                server_id, server, saved_servers.get(server_id)
            )
            for server_id, server in servers.items()
        },
    }
