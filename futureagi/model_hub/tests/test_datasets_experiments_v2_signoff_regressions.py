"""Regression tests for Datasets & Experiments V2 sign-off fixes."""  # noqa: FORMAT

import base64
import inspect
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.apps import apps as django_apps
from django.core.management import call_command
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.api_key import ApiKey, SecretModel
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import key_at_rest
from model_hub.services.custom_model_prices import add_price
from model_hub.services.dataset_version_save import live_rows
from tfc.temporal.experiments.client import (
    start_experiment_v2_workflow,
    start_experiment_v2_workflow_async,
    start_rerun_cells_v2_workflow,
    start_rerun_cells_v2_workflow_async,
)
from tfc.temporal.schedules.model_hub import MODEL_HUB_SCHEDULES


class TemporalAdmissionAndScheduleTests(TestCase):
    def test_temporal_starters_accept_admission_id_and_native_runs(self):
        for fn in (
            start_experiment_v2_workflow,
            start_experiment_v2_workflow_async,
            start_rerun_cells_v2_workflow,
            start_rerun_cells_v2_workflow_async,
        ):
            sig = inspect.signature(fn)
            assert "admission_id" in sig.parameters
            assert "native_runs" in sig.parameters

    def test_experiment_schedule_dispatcher_is_registered(self):
        by_id = {cfg.schedule_id: cfg for cfg in MODEL_HUB_SCHEDULES}
        assert "dispatch-experiment-schedules" in by_id
        cfg = by_id["dispatch-experiment-schedules"]
        assert cfg.activity_name == "dispatch_experiment_schedules"
        assert cfg.interval_seconds == 60


class CustomModelPriceHistorySafetyTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Price History Org")
        self.user = User.objects.create_user(
            email="price-history@example.com",
            password="testpassword123",
            name="Price User",
            organization=self.org,
        )
        self.workspace = Workspace.objects.create(
            name="Price WS",
            organization=self.org,
            is_default=True,
            created_by=self.user,
        )

    def test_future_price_preserves_legacy_rate_until_effective_from(self):
        model = CustomAIModel.objects.create(
            user_model_id="custom/future-model",
            provider="openai",
            input_token_cost=1.5,
            output_token_cost=3.0,
            organization=self.org,
            workspace=self.workspace,
            user=self.user,
        )
        # Simulate pre-upgrade model with no price_history rows yet
        CustomAIModelPrice.objects.filter(custom_model=model).delete()
        future_at = timezone.now() + timedelta(days=7)
        add_price(
            model,
            {
                "effective_from": future_at,
                "input_token_cost": 9.0,
                "output_token_cost": 18.0,
            },
            created_by=self.user,
        )
        model.refresh_from_db()
        assert model.input_token_cost == 1.5
        assert model.output_token_cost == 3.0
        now_price = model.price_at(timezone.now())
        assert now_price.input_token_cost == 1.5
        assert now_price.output_token_cost == 3.0
        future_price = model.price_at(future_at + timedelta(seconds=1))
        assert future_price.input_token_cost == 9.0
        assert future_price.output_token_cost == 18.0


class CustomModelPriceSeedDefaultDirectTests(TransactionTestCase):
    databases = "__all__"

    def test_0135_opening_price_seed_runs_on_default_direct_alias(self):
        org = Organization.objects.create(name="Direct Alias Org")
        user = User.objects.create_user(
            email="direct-alias@example.com",
            password="testpassword123",
            name="Direct User",
            organization=org,
        )
        workspace = Workspace.objects.create(
            name="Direct WS",
            organization=org,
            is_default=True,
            created_by=user,
        )
        model = CustomAIModel.objects.create(
            user_model_id="custom/direct-alias-model",
            provider="openai",
            input_token_cost=2.25,
            output_token_cost=4.5,
            organization=org,
            workspace=workspace,
            user=user,
        )
        CustomAIModelPrice.objects.filter(custom_model=model).delete()
        alias = (
            "default_direct" if "default_direct" in connections.databases else "default"
        )
        from importlib import import_module

        mig = import_module("model_hub.migrations.0135_datasets_experiments_v2_schema")
        with connections[alias].schema_editor() as schema_editor:
            mig._seed_custom_model_prices(django_apps, schema_editor)
        seeded = CustomAIModelPrice.objects.using(alias).filter(
            custom_model_id=model.pk
        )
        assert seeded.count() == 1
        row = seeded.first()
        assert row.input_token_cost == 2.25
        assert row.output_token_cost == 4.5


class ProviderKeysRollingDeploySafetyTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Key Safety Org")
        self.user = User.objects.create_user(
            email="key-safety@example.com",
            password="testpassword123",
            name="Key User",
            organization=self.org,
        )

    def test_saves_keep_legacy_base64_format_for_rolling_deploy_and_rollback(self):
        api_key = ApiKey.objects.create(
            organization=self.org,
            provider="openai",
            key="sk-rolling-deploy-safe-1234",
            user=self.user,
        )
        raw = (
            ApiKey._base_manager.filter(pk=api_key.pk)
            .values_list("key", flat=True)
            .first()
        )
        assert not raw.startswith(key_at_rest.ENCRYPTED_PREFIX)
        assert api_key.decrypt_key() == "sk-rolling-deploy-safe-1234"

        secret = SecretModel.objects.create(
            organization=self.org,
            name="test-secret",
            key="secret-rolling-safe-5678",
        )
        raw_s = (
            SecretModel._base_manager.filter(pk=secret.pk)
            .values_list("key", flat=True)
            .first()
        )
        assert not raw_s.startswith(key_at_rest.ENCRYPTED_PREFIX)
        assert secret.decrypt_key() == "secret-rolling-safe-5678"

    def test_model_hub_keys_at_rest_command_repairs_wrapped_enc_tokens(self):
        fernet_key = Fernet.generate_key().decode("ascii")
        with override_settings(
            INTEGRATION_ENCRYPTION_KEY=fernet_key,
            INTEGRATION_ENCRYPTION_KEYS="",
            ENV_TYPE="production",
        ):
            enc_token = key_at_rest.encrypt("sk-wrapped-recovery-test")
            wrapped = base64.b64encode(enc_token.encode("utf-8")).decode("utf-8")
            api_key = ApiKey.objects.create(
                organization=self.org,
                provider="openai",
                key="placeholder",
                user=self.user,
            )
            ApiKey._base_manager.filter(pk=api_key.pk).update(key=wrapped)

            out = StringIO()
            call_command(
                "model_hub_keys_at_rest", "--repair-wrapped", "--confirm", stdout=out
            )
            assert "1 row(s) repaired" in out.getvalue()
            repaired_raw = (
                ApiKey._base_manager.filter(pk=api_key.pk)
                .values_list("key", flat=True)
                .first()
            )
            assert repaired_raw == enc_token
            assert key_at_rest.read(repaired_raw) == (
                "ciphertext",
                "sk-wrapped-recovery-test",
            )


class LargeDatasetSnapshotCapTests(TestCase):
    def test_live_rows_honors_configured_max_bytes_above_10mib(self):
        org = Organization.objects.create(name="Large Dataset Org")
        user = User.objects.create_user(
            email="large-ds@example.com",
            password="testpassword123",
            name="Large DS User",
            organization=org,
        )
        ws = Workspace.objects.create(
            name="Large DS WS",
            organization=org,
            is_default=True,
            created_by=user,
        )
        dataset = Dataset.objects.create(
            name="Large Snapshot Dataset",
            organization=org,
            workspace=ws,
            source=DatasetSourceChoices.BUILD.value,
        )
        col = Column.objects.create(
            name="payload",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        # 12 rows x 1 MiB = ~12 MiB (> old hardcoded 10 MiB, < default 50 MiB)
        rows = Row.objects.bulk_create(
            [Row(dataset=dataset, order=i) for i in range(12)]
        )
        big_val = "x" * (1024 * 1024)
        Cell.objects.bulk_create([Cell(row=r, column=col, value=big_val) for r in rows])
        with patch(
            "model_hub.services.dataset_version_save._max_snapshot_bytes",
            return_value=20 * 1024 * 1024,
        ):
            snap = live_rows(dataset, [col.id])
        assert len(snap) == 12
