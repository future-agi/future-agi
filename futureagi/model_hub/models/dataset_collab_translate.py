"""Dataset-scoped translation cache; never a replacement for a source cell."""

from django.db import models


class DatasetTranslation(models.Model):
    id = models.BigAutoField(primary_key=True)
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    fingerprint = models.CharField(max_length=64)
    model = models.CharField(max_length=255)
    target = models.CharField(max_length=16)
    source_language = models.CharField(max_length=16, null=True)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "fingerprint", "model", "target"],
                name="dataset_translation_unique",
            )
        ]
