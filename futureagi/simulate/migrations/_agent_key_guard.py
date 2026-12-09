"""Frozen key check for simulate.0104_remove_agent_definition_api_key.

Django never loads this module as a migration (its name starts with "_"). It
is a copy of key_problem in agentcc/migrations/_integration_key_guard.py (itself
a copy of model_hub 0125's), frozen here so a later change to settings handling
or to another app's migrations cannot change what 0104 does: the key is unset,
made up for this process (INTEGRATION_ENCRYPTION_KEY_EPHEMERAL), or not a key
Fernet accepts. It never returns or names the key.
"""

from cryptography.fernet import Fernet
from django.conf import settings

KEY_UNSET = "is not set"
KEY_EPHEMERAL = "is made up for this process"
KEY_MALFORMED = "is not a valid Fernet key (32 url-safe base64-encoded bytes)"


def key_problem():
    """Why this deployment cannot decrypt the stored keys (KEY_UNSET,
    KEY_EPHEMERAL, KEY_MALFORMED), or None when it can."""
    key = getattr(settings, "INTEGRATION_ENCRYPTION_KEY", "")
    if not key:
        return KEY_UNSET
    if getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", False):
        return KEY_EPHEMERAL
    try:
        Fernet(key.encode() if isinstance(key, str) else key)
    except (TypeError, ValueError):  # binascii.Error is a ValueError
        return KEY_MALFORMED
    return None
