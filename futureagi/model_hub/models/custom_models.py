import copy
import json
import uuid
from bisect import bisect_right
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import redis
import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.api_key import validate_model_provider_choice
from model_hub.utils.credential_encryption import (
    decrypt_credential_json,
    seal_credential_json,
)
from tfc.utils.base_model import BaseModel

logger = structlog.get_logger(__name__)

_UNSET = object()

FI_PRICING_INVALIDATE_CHANNEL = "fi:pricing:invalidate"

# The purpose label of the key behind a model name's digest in the custom pricing
# cache key and log. With the organization id it scopes the key derived from
# SECRET_KEY, so a guessed name cannot be checked against a digest without it.
_MODEL_HASH_PURPOSE = "tracer.custom-model-pricing.v3"


def model_name_hash(model: Any, organization_id: Any) -> str:
    """A keyed digest of *model*'s text in *organization_id*, to name it without
    storing it: an HMAC keyed from SECRET_KEY, ``_MODEL_HASH_PURPOSE`` and the
    organization, cut to 16 hex digits."""
    text = str(model).encode("utf-8", "surrogatepass")
    salt = f"{_MODEL_HASH_PURPOSE}:{organization_id}"
    return salted_hmac(salt, text, algorithm="sha256").hexdigest()[:16]


def custom_model_pricing_cache_key(organization_id, workspace_id, model_hash) -> str:
    return f"custom_model_pricing:v4:{organization_id}:{workspace_id}:{model_hash}"


def _legacy_v3_pricing_cache_key(organization_id, workspace_id, model_hash) -> str:
    # TODO: drop the v3 key once no pod reads it.
    return f"custom_model_pricing:v3:{organization_id}:{workspace_id}:{model_hash}"


def custom_model_pattern_generation_key(organization_id) -> str:
    """The organization's generation of pattern rows. Pattern pricing results
    cached under another generation are stale."""
    return f"custom_model_pricing:v4:{organization_id}:pattern_gen"


def _publish_pricing_invalidation(organization_id) -> None:
    """Tell fi-collector to drop its cached prices for the organization."""
    payload = json.dumps(
        {"organization_id": str(organization_id)}, separators=(",", ":")
    )
    try:
        client = redis.Redis.from_url(
            settings.REDIS_URL, socket_connect_timeout=1, socket_timeout=1
        )
        try:
            client.publish(FI_PRICING_INVALIDATE_CHANNEL, payload)
        finally:
            client.close()
    except Exception:
        logger.warning("fi_pricing_invalidate_publish_failed", exc_info=True)


def effective_index(froms: Sequence[datetime], when: datetime) -> int | None:
    """Index in ``froms`` (ascending effective_from values) of the price in
    effect at ``when``: the latest <= when, else the earliest; None if empty."""
    if not froms:
        return None
    return max(bisect_right(froms, when) - 1, 0)


def invalidate_custom_model_pricing_cache(
    organization_id, workspace_id, *user_model_ids, pattern: bool = False
):
    """Clear the cached rates of *user_model_ids* once the write commits.
    ``pattern`` also bumps the organization's pattern generation, because a
    pattern row's names cannot be listed."""

    def invalidate():
        # Mirror workspace_scope_q: default workspaces share default and org models.
        defaults = set(
            Workspace.objects.filter(
                organization_id=organization_id, is_default=True
            ).values_list("pk", flat=True)
        )
        visible = (
            defaults
            if workspace_id is None or workspace_id in defaults
            else {workspace_id}
        )
        hashes = {
            model_name_hash(name, organization_id) for name in user_model_ids if name
        }
        keys = []
        for pk in visible:
            for digest in hashes:
                keys.append(custom_model_pricing_cache_key(organization_id, pk, digest))
                keys.append(_legacy_v3_pricing_cache_key(organization_id, pk, digest))
        cache.delete_many(keys)
        if pattern:
            cache.set(
                custom_model_pattern_generation_key(organization_id),
                uuid.uuid4().hex,
                None,
            )

    # A cache outage must not fail a write that already committed.
    transaction.on_commit(invalidate, robust=True)
    transaction.on_commit(
        lambda: _publish_pricing_invalidation(organization_id), robust=True
    )


class CustomAIModel(BaseModel):
    class EnvTypes(models.TextChoices):
        PRODUCTION = "Production", "Production"
        TRAINING = "Training", "Training"
        VALIDATION = "Validation", "Validation"
        CORPUS = "Corpus", "Corpus"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    user_model_id = models.CharField(max_length=255, null=False)
    match_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        db_default="",
        validators=[
            RegexValidator(
                r"^(?:[^\s?\[\]*][^\s?\[\]]*)?\Z",
                "Start with a literal prefix and use only * as a wildcard; "
                "no whitespace, ? or brackets.",
            )
        ],
    )
    match_priority = models.IntegerField(default=0, db_default=0)
    deleted = models.BooleanField(default=False)
    key_config = models.JSONField(null=True, blank=True)
    provider = models.CharField(
        max_length=50, validators=[validate_model_provider_choice], null=False
    )
    input_token_cost = models.FloatField(null=False)
    output_token_cost = models.FloatField(null=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)
    default_metric = models.ForeignKey(
        "Metric",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="custom_defaulted_by",
    )
    baseline_model_environment = models.CharField(
        max_length=100,
        choices=EnvTypes.choices,
        default=None,
        blank=True,
        null=True,
    )
    baseline_model_version = models.CharField(
        max_length=255, default=None, blank=True, null=True
    )

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="custom_ai_models"
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="custom_ai_models",
        null=True,
        blank=True,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._actual_json = {}
        self._loaded_key_config = (
            _UNSET if "key_config" in self.get_deferred_fields() else None
        )
        if "key_config" not in self.get_deferred_fields() and self.key_config:
            self._actual_json = decrypt_credential_json(
                self.key_config, model_label="CustomAIModel"
            )

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "key_config" in instance.__dict__ and instance.key_config:
            instance._loaded_key_config = copy.deepcopy(instance.key_config)
        return instance

    def save(self, *args, **kwargs):
        previous = None
        if not self._state.adding:
            previous = (
                type(self)
                ._base_manager.filter(pk=self.pk)
                .values_list(
                    "organization_id", "workspace_id", "user_model_id", "match_pattern"
                )
                .first()
            )
        self._save_and_record_price(*args, **kwargs)
        scope = (self.organization_id, self.workspace_id)
        previous_pattern = previous[3] if previous else ""
        if previous and previous[:2] != scope:
            invalidate_custom_model_pricing_cache(
                previous[0], previous[1], previous[2], pattern=bool(previous_pattern)
            )
            previous = None
        invalidate_custom_model_pricing_cache(
            *scope,
            self.user_model_id,
            previous[2] if previous else None,
            pattern=bool(previous_pattern or self.match_pattern),
        )

    def _save_and_record_price(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        adding = self._state.adding
        # The stored price columns before this save: only an actual
        # input/output change appends a price. Comparing against the history
        # alone would revert a scheduled price once it takes effect (POST
        # /prices/ keeps the columns on the price effective at that moment).
        records_price = update_fields is None or bool(
            {"input_token_cost", "output_token_cost"} & set(update_fields)
        )
        stored = (
            type(self)
            ._base_manager.filter(pk=self.pk)
            .values_list("input_token_cost", "output_token_cost")
            .first()
            if records_price and not adding
            else None
        )
        seal_cfg = (
            update_fields is None or "key_config" in update_fields
        ) and "key_config" not in self.get_deferred_fields()
        if seal_cfg:
            if self._state.adding:
                loaded_cfg = None
            elif self._loaded_key_config is _UNSET:
                loaded_cfg = (
                    type(self)
                    ._base_manager.filter(pk=self.pk)
                    .values_list("key_config", flat=True)
                    .first()
                )
            else:
                loaded_cfg = self._loaded_key_config
            if self.key_config:
                self.key_config, self._actual_json = seal_credential_json(
                    self.key_config, loaded_raw=loaded_cfg, model_label="CustomAIModel"
                )
            else:
                self._actual_json = {}
        self.full_clean()
        super().save(*args, **kwargs)
        if "key_config" not in self.get_deferred_fields():
            self._loaded_key_config = (
                copy.deepcopy(self.key_config) if self.key_config else None
            )
        if not records_price:
            return
        if stored is not None and tuple(stored) == (
            self.input_token_cost,
            self.output_token_cost,
        ):
            return
        self._record_price(adding or stored is None, stored)

    def _record_price(self, adding, stored=None):
        """Append-only price history: the first price is effective from the
        model's creation; a changed input/output price is effective now.
        A field that did not change keeps the price in effect now, not the
        stored column (a scheduled price never advances the columns, so an old
        form posting the stale column back would silently revert it), and the
        cache/reasoning rates carry over. Past rows are never edited."""
        if adding:
            CustomAIModelPrice.objects.create(
                custom_model=self,
                effective_from=self.created_at,
                input_token_cost=self.input_token_cost,
                output_token_cost=self.output_token_cost,
                created_by=self.user,
            )
            return
        now = timezone.now()
        current = (
            self.price_history.filter(effective_from__lte=now)
            .order_by("-effective_from")
            .first()
        )
        input_changed = stored is None or stored[0] != self.input_token_cost
        output_changed = stored is None or stored[1] != self.output_token_cost
        input_cost = (
            self.input_token_cost
            if current is None or input_changed
            else current.input_token_cost
        )
        output_cost = (
            self.output_token_cost
            if current is None or output_changed
            else current.output_token_cost
        )
        if current is not None and (
            current.input_token_cost == input_cost
            and current.output_token_cost == output_cost
        ):
            self._sync_price_columns(input_cost, output_cost)
            return
        CustomAIModelPrice.objects.create(
            custom_model=self,
            effective_from=now,
            input_token_cost=input_cost,
            output_token_cost=output_cost,
            **{
                field: getattr(current, field, None)
                for field in CustomAIModelPrice.DETAIL_RATE_FIELDS
            },
        )
        self._sync_price_columns(input_cost, output_cost)

    def _sync_price_columns(self, input_cost, output_cost):
        """Keep the legacy columns on the price in effect now (no history row)."""
        if (self.input_token_cost, self.output_token_cost) == (
            input_cost,
            output_cost,
        ):
            return
        type(self)._base_manager.filter(pk=self.pk).update(
            input_token_cost=input_cost, output_token_cost=output_cost
        )
        self.input_token_cost, self.output_token_cost = input_cost, output_cost

    def price_at(self, when=None):
        """The price effective at ``when`` (default now): the greatest
        effective_from <= when, else the earliest price; without any history,
        the model's own input/output columns with null detail rates."""
        if when is None:
            when = timezone.now()
        history = self.price_history.all()
        price = (
            history.filter(effective_from__lte=when).order_by("-effective_from").first()
            or history.order_by("effective_from").first()
        )
        if price is None:
            price = CustomAIModelPrice(
                custom_model=self,
                effective_from=self.created_at,
                input_token_cost=self.input_token_cost,
                output_token_cost=self.output_token_cost,
            )
        return price

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        fields_list = list(fields) if fields is not None else None
        super().refresh_from_db(
            using=using, fields=fields_list, from_queryset=from_queryset
        )
        if (
            fields_list is None or "key_config" in fields_list
        ) and "key_config" in self.__dict__:
            self._loaded_key_config = (
                copy.deepcopy(self.key_config) if self.key_config else None
            )
            self._actual_json = (
                decrypt_credential_json(self.key_config, model_label="CustomAIModel")
                if self.key_config
                else {}
            )

    @property
    def actual_json(self):
        if "key_config" in self.get_deferred_fields():
            raw_cfg = self.key_config
            self._loaded_key_config = copy.deepcopy(raw_cfg) if raw_cfg else None
            self._actual_json = (
                decrypt_credential_json(raw_cfg, model_label="CustomAIModel")
                if raw_cfg
                else {}
            )
        return self._actual_json

    class Meta:
        unique_together = ["organization", "user_model_id", "deleted"]

    def __str__(self):
        return str(self.id)


class CustomAIModelPrice(models.Model):
    """Append-only, effective-dated price of a custom model, in USD per 1M
    tokens. Cache-read, cache-write, and reasoning rates are stored on the
    price entry for future pricing support, but are not yet applied to trace
    span costs; 0 is stored as an explicit zero rate."""

    DETAIL_RATE_FIELDS = (
        "cache_read_token_cost",
        "cache_write_token_cost",
        "reasoning_token_cost",
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    custom_model = models.ForeignKey(
        CustomAIModel, on_delete=models.CASCADE, related_name="price_history"
    )
    effective_from = models.DateTimeField()
    input_token_cost = models.FloatField()
    output_token_cost = models.FloatField()
    cache_read_token_cost = models.FloatField(null=True, blank=True)
    cache_write_token_cost = models.FloatField(null=True, blank=True)
    reasoning_token_cost = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        db_table = "model_hub_customaimodelprice"
        ordering = ["effective_from"]
        constraints = [
            models.UniqueConstraint(
                fields=["custom_model", "effective_from"],
                name="custom_model_price_effective_unique",
            )
        ]

    def __str__(self):
        return f"{self.custom_model_id}@{self.effective_from.isoformat()}"
