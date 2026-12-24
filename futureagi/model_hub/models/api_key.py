import copy
import uuid
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.db import models

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import LiteLlmModelProvider
from model_hub.utils.credential_encryption import (
    decrypt_credential_json,
    decrypt_credential_value,
    encrypt_credential_json,
    encrypt_credential_value,
    is_encrypted_credential,
    seal_credential_json,
    seal_credential_value,
)
from tfc.utils.base_model import BaseModel

if TYPE_CHECKING:
    from django.db.models.base import ModelState


def validate_model_provider_choice(value):
    valid_choices = [choice.value for choice in LiteLlmModelProvider]
    if value not in valid_choices and not value == "custom":
        raise ValidationError(
            f"Invalid provider choice. Valid choices are: {', '.join(valid_choices)}"
        )


def mask_key(key):
    if isinstance(key, str):
        if key:
            if len(key) <= 8:
                visible_chars = min(4, len(key))
                return key[:visible_chars] + "*" * max(len(key) - visible_chars, 4)
            return key[:4] + "*" * min(max(len(key) - 8, 0), 10) + key[-4:]
        return key
    elif isinstance(key, dict):
        masked_json = {}
        for key_id, value in key.items():
            if isinstance(value, str) and value:
                masked_json[key_id] = value[0:4] + "*" * (6) + value[-4:]
            elif isinstance(value, dict):
                # Recursively mask nested dictionaries
                masked_json[key_id] = mask_key(value)
            elif isinstance(value, list):
                # Recursively mask nested lists
                masked_json[key_id] = [mask_key(item) for item in value]
            else:
                # For other types, keep as-is
                masked_json[key_id] = value
        return masked_json
    elif isinstance(key, list):
        # Handle lists by masking each item
        return [mask_key(item) for item in key]
    else:
        # For other types, return as-is
        return key


_UNSET = object()


class _EncryptedKeyMixin:
    """Shared encrypted ``key`` lifecycle for ``ApiKey`` and ``SecretModel``."""

    _credential_model_label = ""

    if TYPE_CHECKING:
        pk: object
        key: str | None
        _state: ModelState
        _base_manager: Any

        def get_deferred_fields(self) -> set[str]: ...

    def _init_key_state(self):
        self._actual_key = None
        self._loaded_raw_key = _UNSET if "key" in self.get_deferred_fields() else None
        if "key" not in self.get_deferred_fields() and self.key:
            self._actual_key = self.decrypt_key()

    def encrypt_key(self, key):
        return encrypt_credential_value(key)

    def decrypt_key(self):
        return decrypt_credential_value(
            self.key, model_label=self._credential_model_label
        )

    def is_encrypted_key(self, key):
        return is_encrypted_credential(key)

    @property
    def actual_key(self):
        if "key" in self.get_deferred_fields():
            raw_key = self.key
            self._loaded_raw_key = raw_key or None
            self._actual_key = self.decrypt_key() if raw_key else None
        return self._actual_key

    def _seal_key_for_save(self, update_fields=None):
        if update_fields is not None and "key" not in update_fields:
            return
        if "key" in self.get_deferred_fields():
            return
        if self._state.adding:
            loaded_key = None
        elif self._loaded_raw_key is _UNSET:
            loaded_key = (
                type(self)
                ._base_manager.filter(pk=self.pk)
                .values_list("key", flat=True)
                .first()
            )
        else:
            loaded_key = self._loaded_raw_key
        if self.key:
            self.key, self._actual_key = seal_credential_value(
                self.key,
                loaded_value=loaded_key,
                model_label=self._credential_model_label,
            )
        else:
            self._actual_key = None

    def _refresh_key_state(self, fields=None):
        if (fields is None or "key" in fields) and "key" in self.__dict__:
            self._loaded_raw_key = self.key or None
            self._actual_key = self.decrypt_key() if self.key else None


# Server-written model discovery keys kept in ``ApiKey.config_json`` next to
# any JSON credentials. They are never credentials: ``actual_json``
# leaves them out, and only ``record_discovered_models`` writes them.
# v1.68.0 reads the two older names below from the stored, still encrypted
# JSON and would hide the provider's bundled models, so they are not written:
# its pods share these rows during a rollout and after a rollback.
DISCOVERED_MODELS_KEY = "provider_listing"
MODELS_CATALOG_AUTHORITATIVE_KEY = "provider_listing_authoritative"
DISCOVERY_CONFIG_KEYS = frozenset(
    {
        DISCOVERED_MODELS_KEY,
        MODELS_CATALOG_AUTHORITATIVE_KEY,
        "models_list",
        "models_catalog_authoritative",
    }
)


class ApiKey(_EncryptedKeyMixin, BaseModel):
    disable_auto_workspace_assignment = False
    _credential_model_label = "ApiKey"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="api_key_org",
        blank=True,
        null=True,
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="api_keys",
        null=True,
        blank=True,
    )
    provider = models.CharField(
        max_length=50, validators=[validate_model_provider_choice]
    )
    key = models.TextField(null=True, blank=True)
    config_json = models.JSONField(null=True, blank=True)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True, default=None
    )
    # Whether the provider accepted this key on its latest call. Only the time
    # and the provider's error class are kept: the provider's message can echo
    # part of the key. Written by model_hub.services.provider_key_auth.
    auth_failed_at = models.DateTimeField(null=True, blank=True)
    auth_error_class = models.CharField(max_length=100, null=True, blank=True)
    auth_failure_count = models.PositiveIntegerField(null=True, blank=True)
    auth_failure_notified_at = models.DateTimeField(null=True, blank=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._actual_json = {}
        self._loaded_raw_json = (
            _UNSET if "config_json" in self.get_deferred_fields() else None
        )
        self._init_key_state()
        if "config_json" not in self.get_deferred_fields() and self.config_json:
            self._actual_json = self.decrypt_json(self.config_json)

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "key" in instance.__dict__ and instance.key:
            instance._loaded_raw_key = instance.key
        if "config_json" in instance.__dict__ and instance.config_json:
            instance._loaded_raw_json = copy.deepcopy(instance.config_json)
        return instance

    @property
    def actual_json(self):
        """The saved JSON credentials, without the server-written model
        discovery keys (``DISCOVERY_CONFIG_KEYS``), which are not credentials."""
        # decrypt_json can hand back a non-dict for a malformed row.
        cfg: Any = self._full_actual_json()
        if not isinstance(cfg, dict):
            return cfg
        return {k: v for k, v in cfg.items() if k not in DISCOVERY_CONFIG_KEYS}

    def _full_actual_json(self):
        """Decrypted ``config_json`` including the discovery keys, loading a
        deferred ``config_json`` first."""
        if "config_json" in self.get_deferred_fields():
            raw_json = self.config_json
            self._loaded_raw_json = copy.deepcopy(raw_json) if raw_json else None
            self._actual_json = self.decrypt_json(raw_json) if raw_json else {}
        return self._actual_json

    @property
    def discovered_models(self):
        """``(model_ids, authoritative)`` the server last discovered with this key."""
        full = self._full_actual_json()
        cfg = full if isinstance(full, dict) else {}
        models_list = cfg.get(DISCOVERED_MODELS_KEY)
        if not isinstance(models_list, list):
            return [], False
        return models_list, bool(cfg.get(MODELS_CATALOG_AUTHORITATIVE_KEY, False))

    def record_discovered_models(self, model_ids, authoritative=True):
        """Store a successful, non-empty provider listing as this key's
        authoritative catalog. Written with a single-column update so the key
        itself, its scope and its auth state are left as they are."""
        credentials = self.actual_json
        merged = {
            **(credentials if isinstance(credentials, dict) else {}),
            DISCOVERED_MODELS_KEY: list(model_ids),
            MODELS_CATALOG_AUTHORITATIVE_KEY: bool(authoritative),
        }
        encrypted = self.encrypt_json(merged)
        type(self)._base_manager.filter(pk=self.pk).update(config_json=encrypted)
        self.config_json = encrypted
        # Keep the loaded-raw snapshot in step with the row so a later save
        # of this instance sees the stored ciphertext as unchanged.
        self._loaded_raw_json = copy.deepcopy(encrypted) if encrypted else None
        self._actual_json = merged

    @property
    def masked_actual_key(self):
        if not self.actual_key:
            if self.actual_json:
                return mask_key(self.actual_json)
            else:
                return None
        return mask_key(self.actual_key)

    def clean(self):
        super().clean()
        validate_model_provider_choice(self.provider)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        self._seal_key_for_save(update_fields=update_fields)
        seal_json = (
            update_fields is None or "config_json" in update_fields
        ) and "config_json" not in self.get_deferred_fields()
        if seal_json:
            if self._state.adding:
                loaded_json = None
            elif self._loaded_raw_json is _UNSET:
                loaded_json = (
                    type(self)
                    ._base_manager.filter(pk=self.pk)
                    .values_list("config_json", flat=True)
                    .first()
                )
            else:
                loaded_json = self._loaded_raw_json
            if self.config_json:
                self.config_json, self._actual_json = seal_credential_json(
                    self.config_json, loaded_raw=loaded_json, model_label="ApiKey"
                )
            else:
                self._actual_json = {}
        self.full_clean()
        super().save(*args, **kwargs)
        if "key" not in self.get_deferred_fields():
            self._loaded_raw_key = self.key
        if "config_json" not in self.get_deferred_fields():
            self._loaded_raw_json = (
                copy.deepcopy(self.config_json) if self.config_json else None
            )

    def encrypt_json(self, config_json):
        if not isinstance(config_json, dict):
            return config_json
        return encrypt_credential_json(config_json, model_label="ApiKey")

    def _encrypt_value(self, value):
        return encrypt_credential_json(value, model_label="ApiKey")

    def get_decrypted_json_key(self, json_key):
        return decrypt_credential_value(json_key, model_label="ApiKey")

    def decrypt_json(self, json_key=None):
        if not json_key:
            json_key = self.config_json
        return decrypt_credential_json(json_key, model_label="ApiKey")

    def _decrypt_value(self, value):
        if isinstance(value, str):
            return (
                ""
                if value == ""
                else decrypt_credential_value(value, model_label="ApiKey")
            )
        return decrypt_credential_json(value, model_label="ApiKey")

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        fields_list = list(fields) if fields is not None else None
        super().refresh_from_db(
            using=using, fields=fields_list, from_queryset=from_queryset
        )
        self._refresh_key_state(fields_list)
        if (
            fields_list is None or "config_json" in fields_list
        ) and "config_json" in self.__dict__:
            self._loaded_raw_json = (
                copy.deepcopy(self.config_json) if self.config_json else None
            )
            self._actual_json = (
                self.decrypt_json(self.config_json) if self.config_json else {}
            )


class ProviderKeyAuthEmailClaim(models.Model):
    """Shared email cooldown, independent of the lifetime of any one key."""

    organization = models.OneToOneField(
        Organization, primary_key=True, on_delete=models.CASCADE, related_name="+"
    )
    claimed_at = models.DateTimeField()


class SecretType(models.TextChoices):  # pragma: allowlist secret
    API_KEY = "API_KEY", "API Key"
    PASSWORD = "PASSWORD", "Password"  # pragma: allowlist secret
    TOKEN = "TOKEN", "Token"
    OTHER = "OTHER", "Other"


def validate_secret_type(value):
    valid_choices = [choice.value for choice in SecretType]
    if value not in valid_choices:
        raise ValidationError(
            f"Invalid secret type. Valid choices are: {', '.join(valid_choices)}"
        )


class SecretModel(_EncryptedKeyMixin, BaseModel):
    _credential_model_label = "SecretModel"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="organization_secrets",
        blank=True,
        null=True,
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="secrets",
        null=True,
        blank=True,
    )

    secret_type = models.CharField(
        max_length=50,
        choices=SecretType.choices,
        validators=[validate_secret_type],
        default=SecretType.OTHER,
    )

    key = models.TextField(null=True, blank=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_key_state()

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "key" in instance.__dict__ and instance.key:
            instance._loaded_raw_key = instance.key
        return instance

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        fields_list = list(fields) if fields is not None else None
        super().refresh_from_db(
            using=using, fields=fields_list, from_queryset=from_queryset
        )
        self._refresh_key_state(fields_list)

    def clean(self):
        super().clean()
        validate_secret_type(self.secret_type)

    def save(self, *args, **kwargs):
        self._seal_key_for_save(update_fields=kwargs.get("update_fields"))
        self.full_clean()
        super().save(*args, **kwargs)
        if "key" not in self.get_deferred_fields():
            self._loaded_raw_key = self.key

    class Meta:
        db_table = "secrets"
        ordering = ["-created_at"]
        unique_together = [
            "organization",
            "workspace",
            "name",
        ]  # Ensure unique names within an organization and workspace

    def __str__(self):
        return f"{self.name} ({self.organization.display_name if self.organization.display_name else self.organization.name if self.organization else 'No Org'})"
