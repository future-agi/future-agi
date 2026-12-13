import uuid

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from tfc.utils.base_model import BaseModel


class ProjectOtlpForwarding(BaseModel):
    """Per-project OTLP/HTTP destination that ingested spans are forwarded to.

    ``headers_encrypted`` is a Fernet blob made by
    ``CredentialManager.encrypt({"Header-Name": "value"})``; the fi-collector
    reads this table directly and decrypts it with the same key.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.OneToOneField(
        "tracer.Project",
        on_delete=models.CASCADE,
        related_name="otlp_forwarding",
    )
    endpoint_url = models.TextField(default="", blank=True)
    headers_encrypted = models.BinaryField(null=True, blank=True)
    enabled = models.BooleanField(default=False)
    sampling_ratio = models.FloatField(
        default=1.0,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
    )

    class Meta:
        db_table = "tracer_project_otlp_forwarding"
