import uuid
from decimal import Decimal

import django.core.validators
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0110_enforcement_visibility"),
    ]

    operations = [
        migrations.CreateModel(
            name="ManagedToolPriceRate",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "app_id",
                    models.CharField(
                        db_index=True,
                        help_text="Canonical catalog app_id (e.g. 'exa', 'parallel-search', 'firecrawl').",
                        max_length=64,
                    ),
                ),
                (
                    "tool_name",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Empty for connector default rate; set for per-tool override (e.g. 'deep_research').",
                        max_length=128,
                    ),
                ),
                (
                    "unit",
                    models.CharField(
                        choices=[
                            ("call", "Call"),
                            ("search", "Search"),
                            ("page", "Page"),
                            ("query", "Query"),
                            ("session", "Session"),
                            ("task", "Task"),
                        ],
                        default="call",
                        max_length=32,
                    ),
                ),
                (
                    "upstream_usd_per_unit",
                    models.DecimalField(
                        decimal_places=6,
                        help_text="Direct upstream vendor unit cost in USD (6 decimal places).",
                        max_digits=12,
                        validators=[
                            django.core.validators.MinValueValidator(
                                Decimal("0.000000")
                            )
                        ],
                    ),
                ),
                (
                    "markup_bps",
                    models.IntegerField(
                        default=2000,
                        help_text="Platform markup in basis points (2000 = 20%, 0 = pass-through).",
                        validators=[
                            django.core.validators.MinValueValidator(0),
                            django.core.validators.MaxValueValidator(50000),
                        ],
                    ),
                ),
                (
                    "free_on_failure",
                    models.BooleanField(
                        default=True,
                        help_text="When True, failed upstream vendor calls charge $0 to the customer.",
                    ),
                ),
                (
                    "max_usd_per_call",
                    models.DecimalField(
                        blank=True,
                        decimal_places=6,
                        help_text="Optional upstream USD ceiling per single tool invocation.",
                        max_digits=12,
                        null=True,
                        validators=[
                            django.core.validators.MinValueValidator(
                                Decimal("0.000000")
                            )
                        ],
                    ),
                ),
                (
                    "vendor_pricing_url",
                    models.URLField(
                        blank=True,
                        default="",
                        help_text="Canonical vendor pricing documentation URL for verification.",
                        max_length=512,
                    ),
                ),
                (
                    "last_verified_at",
                    models.DateTimeField(
                        default=django.utils.timezone.now,
                        help_text="Timestamp when this vendor rate was last verified.",
                    ),
                ),
                (
                    "price_effective_until",
                    models.DateTimeField(
                        blank=True,
                        help_text="Optional expiry timestamp after which sync/admin flags this rate as stale.",
                        null=True,
                    ),
                ),
                ("is_active", models.BooleanField(db_index=True, default=True)),
                (
                    "is_custom_override",
                    models.BooleanField(
                        default=False,
                        help_text="Preserved by sync_managed_tool_pricing unless --force is supplied.",
                    ),
                ),
                ("notes", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "Managed Tool Price Rate",
                "verbose_name_plural": "Managed Tool Price Rates",
                "db_table": "agentcc_managed_tool_price_rate",
                "ordering": ["app_id", "tool_name"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("app_id", "tool_name"),
                        name="agentcc_managed_tool_price_rate_app_tool_uniq",
                    )
                ],
            },
        ),
    ]
