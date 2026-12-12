import uuid

from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.api_key import KeysAtRestMixin, validate_model_provider_choice
from model_hub.services import key_at_rest
from tfc.utils.base_model import BaseModel


class CustomAIModel(KeysAtRestMixin, BaseModel):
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
                r"^[^\s?\[\]]*\Z",
                "Use only * as a wildcard; no whitespace, ? or brackets.",
            )
        ],
    )
    match_priority = models.IntegerField(default=0, db_default=0)
    deleted = models.BooleanField(default=False)
    # Every string ``enc::`` plus Fernet ciphertext (RF19).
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

    secret_fields = ("key_config",)

    @property
    def actual_json(self):
        """The clear credentials, for a provider call only; ``KeyUnreadable``
        (a ``ValueError``) when this deployment cannot decrypt them."""
        if not self.key_config:
            return {}
        return self._clear("key_config", f"key of custom model {self.user_model_id}")

    @property
    def masked_json(self):
        """What every response shows: the masked credentials, a placeholder for
        a value that cannot be decrypted, never a key or its ciphertext."""
        if not self.key_config:
            return {}
        return key_at_rest.mask(
            self.key_config, self._stored_snapshot().get("key_config")
        )

    def save(self, *args, **kwargs):
        adding = self._state.adding
        # The stored columns before this save: only an actual input/output
        # change appends a price. Comparing against the history alone would
        # revert a scheduled price once it takes effect (POST /prices/ keeps
        # the columns at the price effective at that moment).
        stored = (
            None
            if adding
            else type(self)
            ._base_manager.filter(pk=self.pk)
            .values_list("input_token_cost", "output_token_cost")
            .first()
        )
        super().save(*args, **kwargs)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and not (
            {"input_token_cost", "output_token_cost"} & set(update_fields)
        ):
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
        the model's own input/output columns with fallback detail rates."""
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

    class Meta:
        unique_together = ["organization", "user_model_id", "deleted"]

    def __str__(self):
        return str(self.id)


class CustomAIModelPrice(models.Model):
    """Append-only, effective-dated price of a custom model, in USD per 1M
    tokens. A NULL cache rate uses the input rate and a NULL reasoning rate
    the output rate; 0 is an explicit free rate."""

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
        unique_together = [("custom_model", "effective_from")]
        ordering = ["effective_from"]

    def __str__(self):
        return f"{self.custom_model_id}@{self.effective_from.isoformat()}"
