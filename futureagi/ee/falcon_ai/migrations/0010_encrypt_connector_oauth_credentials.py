"""Encrypt connector OAuth credentials stored in the older base64 encoding.

``oauth_client`` now stores access tokens, refresh tokens and client secrets
encrypted with the integration credential key (``enc::`` prefix). Rows written
before that hold base64 text; this migration encrypts them in place.

It is idempotent: values that already carry the prefix, and empty values, are
left alone. Without an integration key there is nothing to encrypt with, so it
changes no row; those values are still read and are encrypted on their next
write. A key that settings generated for this process (none set in the
environment) counts as no key. The reverse turns encrypted values back into
base64 text, so the code before this change can read them again.
"""

import base64
import binascii
import os

from django.conf import settings
from django.db import migrations

ENCRYPTED_PREFIX = "enc::"
FIELDS = ("oauth_access_token", "oauth_refresh_token", "oauth_client_secret")


def _legacy_plaintext(value):
    # The same reading as oauth_client._decode_token for an unprefixed value.
    try:
        return base64.b64decode(value.encode("utf-8")).decode("utf-8")
    except (binascii.Error, ValueError):
        # Not base64: the old reader returned such a value as it was.
        return value


def _key_is_configured():
    # Settings make a random key per process when none is set in the
    # environment; values encrypted with it are lost when the process exits.
    if not os.environ.get("INTEGRATION_ENCRYPTION_KEY"):
        return False
    return bool(getattr(settings, "INTEGRATION_ENCRYPTION_KEY", ""))


def encrypt_stored_credentials(apps, schema_editor):
    if not _key_is_configured():
        return
    from integrations.services.credentials import CredentialManager

    connector_model = apps.get_model("falcon_ai", "MCPConnector")
    rows = connector_model._base_manager.only("pk", *FIELDS)
    for connector in rows.iterator():
        changes = {}
        for field in FIELDS:
            value = getattr(connector, field)
            if not value or value.startswith(ENCRYPTED_PREFIX):
                continue
            blob = CredentialManager.encrypt({"v": _legacy_plaintext(value)})
            changes[field] = ENCRYPTED_PREFIX + blob.decode("utf-8")
        if changes:
            connector_model._base_manager.filter(pk=connector.pk).update(**changes)


def decrypt_to_legacy(apps, schema_editor):
    if not getattr(settings, "INTEGRATION_ENCRYPTION_KEY", ""):
        return
    from integrations.services.credentials import CredentialManager

    connector_model = apps.get_model("falcon_ai", "MCPConnector")
    rows = connector_model._base_manager.only("pk", *FIELDS)
    for connector in rows.iterator():
        changes = {}
        for field in FIELDS:
            value = getattr(connector, field)
            if not value or not value.startswith(ENCRYPTED_PREFIX):
                continue
            blob = value[len(ENCRYPTED_PREFIX) :].encode("utf-8")
            try:
                plaintext = CredentialManager.decrypt(blob).get("v", "")
            except ValueError:
                # Encrypted under another key: the old code cannot read it
                # either, so the connector signs in again.
                plaintext = ""
            changes[field] = base64.b64encode(plaintext.encode("utf-8")).decode(
                "utf-8"
            )
        if changes:
            connector_model._base_manager.filter(pk=connector.pk).update(**changes)


class Migration(migrations.Migration):
    dependencies = [
        ("falcon_ai", "0009_resync_builtin_skills"),
    ]

    operations = [
        migrations.RunPython(encrypt_stored_credentials, decrypt_to_legacy),
    ]
