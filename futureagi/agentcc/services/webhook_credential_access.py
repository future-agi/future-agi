"""Explicit credential boundaries for already-authorized webhook rows.

The API read boundary returns ONLY the established header-name mask. It never
reads the signing secret or recovers opaque migration originals. No accessor is
an ORM property and no decrypted material is cached on a model or queued.
"""

from dataclasses import dataclass
from uuid import UUID

from agentcc.models.webhook import AgentccWebhook
from agentcc.services import webhook_credential_storage as codec
from agentcc.services.secret_mask import MASKED_SECRET

WEBHOOK_CREDENTIALS_UNAVAILABLE = "Webhook credentials could not be used."


@dataclass(frozen=True, repr=False)
class DeliveryMaterial:
    headers: dict
    secret: str


def storage_context(row, field, *, destination=None):
    """Context is taken from a scoped ORM row, never client-supplied bindings."""
    if (
        not isinstance(row, AgentccWebhook)
        or type(row.pk) is not UUID
        or type(row.organization_id) is not UUID
    ):
        raise codec.WebhookCredentialStorageError(codec.ErrorCode.INVALID_CONTEXT)
    return codec.StorageContext(
        str(row.organization_id),
        str(row.pk),
        field,
        row.url if destination is None else destination,
    )


def _active_field(row, field):
    """Only delivery, masked representation and locked updates may call this."""
    trusted = storage_context(row, field)
    ciphertext = getattr(row, "encrypted_" + field)
    # Django's PostgreSQL BinaryField adapter is the sole coercion boundary.
    # Never call bytes() on arbitrary objects or reinterpret NULL as empty.
    if type(ciphertext) is memoryview and not row._state.adding and row._state.db:
        ciphertext = ciphertext.tobytes()
    return codec.decrypt_for_delivery(
        trusted,
        storage_version=row.credential_storage_version,
        ciphertext=ciphertext,
    )


def masked_headers(authorized_row):
    """Restricted read DTO: header names and masks only, including legacy shapes.

    An opaque needs-reentry original retains the pre-migration unsupported-shape
    read contract ({}); this is NOT evidence that its credentials are empty or
    deliverable. Every other authentication/storage failure refuses the read.
    """
    try:
        headers = _active_field(authorized_row, "headers")
    except codec.WebhookCredentialStorageError as failure:
        if failure.code != codec.ErrorCode.NEEDS_REENTRY:
            raise
        return {}
    return dict.fromkeys(headers, MASKED_SECRET)


def load_delivery_material(authorized_row) -> DeliveryMaterial:
    """Authenticate BOTH fields before a body, headers, signature or transport."""
    headers = _active_field(authorized_row, "headers")
    secret = _active_field(authorized_row, "secret")
    return DeliveryMaterial(headers=headers, secret=secret)


def is_legacy_plaintext_row(row) -> bool:
    """True only for pre-upgrade rows that have not been migrated to encrypted storage."""
    if not isinstance(row, AgentccWebhook):
        return False
    if row.credential_storage_version != 0:
        return False
    enc_headers = row.encrypted_headers
    enc_secret = row.encrypted_secret
    if type(enc_headers) is memoryview:
        enc_headers = enc_headers.tobytes()
    if type(enc_secret) is memoryview:
        enc_secret = enc_secret.tobytes()
    return not enc_headers and not enc_secret


def read_masked_headers(authorized_row):
    """Upgrade-safe masked header read: encrypted storage when present, else legacy plaintext."""
    if is_legacy_plaintext_row(authorized_row):
        from agentcc.services.webhook_headers import UnsupportedHeaders, header_map

        try:
            normalized = header_map(authorized_row.headers)
        except UnsupportedHeaders:
            normalized = {}
        return dict.fromkeys(normalized, MASKED_SECRET)
    return masked_headers(authorized_row)


def read_delivery_material(authorized_row) -> DeliveryMaterial:
    """Upgrade-safe delivery read: authenticates encrypted storage when present,
    falling back to legacy plaintext ONLY for pre-upgrade rows (version 0 with
    empty encrypted columns) so zero webhook events are dropped during upgrade."""
    if is_legacy_plaintext_row(authorized_row):
        from agentcc.services.webhook_headers import UnsupportedHeaders, header_map

        raw_headers = authorized_row.headers
        if raw_headers:
            try:
                headers = header_map(raw_headers)
            except UnsupportedHeaders:
                raise codec.WebhookCredentialStorageError(
                    codec.ErrorCode.NEEDS_REENTRY
                ) from None
        else:
            headers = {}
        secret = authorized_row.secret or ""
        return DeliveryMaterial(headers=headers, secret=secret)
    return load_delivery_material(authorized_row)
