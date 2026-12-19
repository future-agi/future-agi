"""Durable request nonces keyed by composite primary key (aud, id)."""

from django.db import models


class EnvelopeNonce(models.Model):
    pk = models.CompositePrimaryKey("aud", "id")
    aud = models.CharField(max_length=32)
    id = models.CharField(max_length=32)
    exp = models.BigIntegerField(db_index=True)

    class Meta:
        db_table = "accounts_envelope_nonce"
