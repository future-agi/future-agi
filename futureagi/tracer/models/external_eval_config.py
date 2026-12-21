import uuid

from django.core.exceptions import ValidationError
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplate
from tfc.utils.base_model import BaseModel
from tfc.utils.ssrf_guard import SsrfBlocked
from tracer.utils.external_eval_destination import validate_langfuse_host


class PlatformChoices(models.TextChoices):
    LANGFUSE = "langfuse"


class StatusChoices(models.TextChoices):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class ExternalEvalConfig(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="external_eval_configs",
        null=True,
        blank=True,
    )

    eval_template = models.ForeignKey(EvalTemplate, on_delete=models.CASCADE)
    name = models.CharField(
        max_length=255, help_text="Name of the external eval config"
    )
    config = models.JSONField(default=dict, blank=True, null=True)
    mapping = models.JSONField(default=dict)
    model = models.CharField(max_length=255, blank=True, null=True)

    eval_results = models.JSONField(default=dict, blank=True, null=True)
    error_message = models.TextField(null=True, blank=True)
    logs = models.JSONField(default=list, blank=True, null=True)

    platform = models.CharField(max_length=255, choices=PlatformChoices.choices)
    credentials = models.JSONField(default=dict)
    status = models.CharField(max_length=255, choices=StatusChoices.choices)

    ENC_PREFIX = "enc:v1:"
    SECRET_CREDENTIAL_KEYS = frozenset({"langfuse_secret_key"})

    @classmethod
    def get_required_credentials(cls, platform):
        """
        Returns the required credentials for a given platform.
        Override this method to add new platforms and their required credentials.
        """
        required_credentials = {
            PlatformChoices.LANGFUSE: [
                "langfuse_secret_key",
                "langfuse_public_key",
                "langfuse_host",
            ],
            # Add more platforms here as needed:
        }
        return required_credentials.get(platform, [])

    @classmethod
    def get_allowed_credentials(cls, platform):
        """Returns the declared credential/routing keys persisted for ``platform``.

        Undeclared request fields outside this allowlist are dropped before
        storage so arbitrary caller attributes are never persisted.
        """
        allowed_credentials = {
            PlatformChoices.LANGFUSE: (
                "langfuse_secret_key",
                "langfuse_public_key",
                "langfuse_host",
                "trace_id",
                "span_id",
            ),
        }
        return allowed_credentials.get(
            platform, tuple(cls.get_required_credentials(platform))
        )

    @classmethod
    def filter_allowed_credentials(cls, platform, raw_credentials):
        """Keep only declared credential keys for ``platform``."""
        if not isinstance(raw_credentials, dict):
            return {}
        allowed = set(cls.get_allowed_credentials(platform))
        if not allowed:
            return {}
        return {k: v for k, v in raw_credentials.items() if k in allowed}

    @classmethod
    def encrypt_credentials(cls, credentials):
        """Encrypt sensitive credential keys at rest using Fernet."""
        if not isinstance(credentials, dict):
            return credentials
        from integrations.services.credentials import CredentialManager

        out = dict(credentials)
        for key in cls.SECRET_CREDENTIAL_KEYS:
            val = out.get(key)
            if isinstance(val, str) and val and not val.startswith(cls.ENC_PREFIX):
                token = CredentialManager.encrypt({"value": val}).decode("ascii")
                out[key] = f"{cls.ENC_PREFIX}{token}"
        return out

    def get_decrypted_credentials(self):
        """Return credentials with encrypted secret keys decrypted.

        Legacy plaintext rows without the ``enc:v1:`` prefix are returned
        unchanged for backwards compatibility.
        """
        raw = self.credentials if isinstance(self.credentials, dict) else {}
        if not raw:
            return {}
        from integrations.services.credentials import CredentialManager

        out = dict(raw)
        for key in self.SECRET_CREDENTIAL_KEYS:
            val = out.get(key)
            if isinstance(val, str) and val.startswith(self.ENC_PREFIX):
                token = val[len(self.ENC_PREFIX) :].encode("ascii")
                decrypted = CredentialManager.decrypt(token)
                out[key] = decrypted.get("value", "")
        return out

    @classmethod
    def scrub_credentials(cls, credentials):
        """Remove secret credential keys once an external eval is terminal."""
        if not isinstance(credentials, dict):
            return {}
        scrub_keys = cls.SECRET_CREDENTIAL_KEYS | frozenset({"langfuse_public_key"})
        out = {}
        for key, value in credentials.items():
            lowered = str(key or "").strip().lower()
            if lowered in scrub_keys or any(
                token in lowered for token in ("secret", "api_key", "token", "password")
            ):
                continue
            out[key] = value
        return out

    def clean(self):
        super().clean()
        if self.status in (StatusChoices.COMPLETED, StatusChoices.FAILED):
            return
        if self.platform:
            required_keys = self.get_required_credentials(self.platform)
            if required_keys:
                missing_keys = [
                    key for key in required_keys if key not in self.credentials
                ]
                if missing_keys:
                    raise ValidationError(
                        {
                            "credentials": f"Missing required credentials for {self.platform} platform: {', '.join(missing_keys)}"
                        }
                    )

                invalid_value_keys = [
                    key for key in required_keys if not self.credentials.get(key)
                ]
                if invalid_value_keys:
                    raise ValidationError(
                        {
                            "credentials": f"Values for these credentials cannot be null or empty for {self.platform} platform: {', '.join(invalid_value_keys)}"
                        }
                    )
            if self.platform == PlatformChoices.LANGFUSE:
                host = self.credentials.get("langfuse_host")
                try:
                    validate_langfuse_host(host, allow_unresolvable=True)
                except SsrfBlocked as exc:
                    raise ValidationError({"credentials": str(exc)}) from None

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = frozenset(update_fields)
            kwargs["update_fields"] = update_fields
        if update_fields is None or any(
            field in update_fields for field in ("platform", "credentials")
        ):
            # Built-in system EvalTemplate rows have organization=None and
            # workspace=None, so EvalTemplate's workspace-scoped default manager
            # hides them during ForeignKey.validate() in a workspace context.
            self.full_clean(exclude=["eval_template"])
            if self.eval_template_id is None:
                raise ValidationError(
                    {"eval_template": ["This field cannot be null."]}
                )
            if not EvalTemplate.no_workspace_objects.filter(
                pk=self.eval_template_id
            ).exists():
                raise ValidationError(
                    {
                        "eval_template": [
                            f"eval template instance with id {self.eval_template_id} "
                            "does not exist."
                        ]
                    }
                )
        if (
            (update_fields is None or "credentials" in update_fields)
            and isinstance(self.credentials, dict)
            and self.credentials
        ):
            self.credentials = self.encrypt_credentials(self.credentials)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"External Eval Config {self.id}"

    class Meta:
        db_table = "tracer_external_eval_config"
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["platform"]),
            models.Index(fields=["organization"]),
        ]
        ordering = ["-created_at"]
