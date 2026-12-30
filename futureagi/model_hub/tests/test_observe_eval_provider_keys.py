"""Regression tests for Observe trace detail, experiment review-queue handoff,
linked prompt experiment trace IDs, and gateway BYOK provider key visibility."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory

from model_hub.utils.annotation_queue_helpers import (
    _resolve_pg_sources_bulk,
    resolve_source_object,
)
from model_hub.views.experiment_runner import (
    ExperimentRunner,
    _process_row_impl,
    _resolve_row_trace_id,
)
from model_hub.views.experiments import DatasetExperimentsView
from model_hub.views.run_prompt import ApiKeyViewSet


@pytest.mark.unit
def test_dataset_row_bulk_and_single_resolve_via_cell_and_enforce_tenant_gate():
    org_a = SimpleNamespace(pk=uuid.uuid4())
    org_b = SimpleNamespace(pk=uuid.uuid4())
    row_a = SimpleNamespace(
        pk=uuid.uuid4(),
        id=None,
        dataset=SimpleNamespace(organization=org_a, workspace=None),
    )
    row_a.id = row_a.pk
    row_b = SimpleNamespace(
        pk=uuid.uuid4(),
        id=None,
        dataset=SimpleNamespace(organization=org_b, workspace=None),
    )
    row_b.id = row_b.pk

    cell_a = SimpleNamespace(pk=uuid.uuid4(), row=row_a)
    cell_b = SimpleNamespace(pk=uuid.uuid4(), row=row_b)

    empty_qs = MagicMock()
    empty_qs.select_related.return_value = empty_qs
    empty_qs.order_by.return_value = []
    empty_qs.first.return_value = None
    empty_qs.__iter__.return_value = iter([])

    cell_qs = MagicMock()
    cell_qs.select_related.return_value = [cell_a, cell_b]

    fake_row_model = SimpleNamespace(
        no_workspace_objects=SimpleNamespace(filter=MagicMock(return_value=empty_qs)),
        objects=SimpleNamespace(filter=MagicMock(return_value=empty_qs)),
    )

    with (
        patch(
            "model_hub.utils.annotation_queue_helpers.get_source_model",
            return_value=fake_row_model,
        ),
        patch(
            "model_hub.models.develop_dataset.Cell.no_workspace_objects.filter",
            return_value=cell_qs,
        ),
        patch(
            "model_hub.models.dataset_versions.DatasetVersionItem.no_workspace_objects.filter",
            return_value=empty_qs,
        ),
    ):
        bulk = _resolve_pg_sources_bulk(
            "dataset_row",
            [str(cell_a.pk), str(cell_b.pk)],
            organization=org_a,
            workspace=None,
        )
        single = resolve_source_object(
            "dataset_row",
            str(cell_a.pk),
            organization=org_a,
            workspace=None,
        )

    assert bulk == {("dataset_row", str(cell_a.pk)): row_a}
    assert ("dataset_row", str(cell_b.pk)) not in bulk
    assert single is row_a


@pytest.mark.unit
def test_experiment_runner_persists_linked_trace_id_and_rows_view_exposes_it():
    org = SimpleNamespace(id=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())
    dataset = SimpleNamespace(id=uuid.uuid4(), organization=org, workspace=ws)
    experiment = SimpleNamespace(id=uuid.uuid4(), dataset=dataset)
    row = SimpleNamespace(id=uuid.uuid4())
    column = SimpleNamespace(id=uuid.uuid4(), dataset=dataset)

    runner = ExperimentRunner.__new__(ExperimentRunner)
    runner.experiment = experiment
    runner.dataset = dataset

    saved_calls = []

    def _capture_update_or_create(**kwargs):
        saved_calls.append(kwargs)
        return MagicMock(), True

    fake_run_prompt_instance = MagicMock()
    fake_run_prompt_instance.litellm_response.side_effect = lambda: (
        "GREEN",
        {"data": {"response": "ok"}, "metadata": {"response_time": 42}},
    )

    with (
        patch("model_hub.views.experiment_runner.close_old_connections"),
        patch(
            "model_hub.views.experiment_runner.populate_placeholders",
            side_effect=lambda msgs, *a, **kw: msgs,
        ),
        patch(
            "model_hub.views.experiment_runner.remove_empty_text_from_messages",
            side_effect=lambda msgs: msgs,
        ),
        patch(
            "model_hub.views.experiment_runner.RunPrompt",
            return_value=fake_run_prompt_instance,
        ) as mock_rp,
        patch(
            "model_hub.views.experiment_runner.Cell.objects.update_or_create",
            side_effect=_capture_update_or_create,
        ),
    ):
        runner.process_row(
            row=row,
            column=column,
            messages=[{"role": "user", "content": "Repeat GREEN"}],
            model="gpt-4o-mini",
            model_config={},
        )

    assert len(saved_calls) == 1
    persisted = json.loads(saved_calls[0]["defaults"]["value_infos"])
    trace_id = persisted.get("trace_id")
    assert trace_id and str(uuid.UUID(trace_id)) == trace_id
    assert persisted["metadata"]["trace_id"] == trace_id
    # Verify RunPrompt received trace/experiment linkage metadata
    rp_config = mock_rp.call_args.kwargs["run_prompt_config"]
    assert rp_config["trace_id"] == trace_id
    assert rp_config["experiment_id"] == str(experiment.id)

    # Verify _process_row_impl also persists a canonical trace_id
    saved_impl_calls = []
    with (
        patch("model_hub.views.experiment_runner.close_old_connections"),
        patch("model_hub.views.experiment_runner.Row.objects.get", return_value=row),
        patch(
            "model_hub.views.experiment_runner.Column.objects.get", return_value=column
        ),
        patch(
            "model_hub.views.experiment_runner.ExperimentsTable.objects.get",
            return_value=experiment,
        ),
        patch(
            "model_hub.views.experiment_runner.populate_placeholders",
            side_effect=lambda msgs, *a, **kw: msgs,
        ),
        patch(
            "model_hub.views.experiment_runner.remove_empty_text_from_messages",
            side_effect=lambda msgs: msgs,
        ),
        patch(
            "model_hub.views.experiment_runner.RunPrompt",
            return_value=fake_run_prompt_instance,
        ),
        patch(
            "model_hub.views.experiment_runner.is_experiment_cancelled",
            return_value=False,
        ),
        patch(
            "model_hub.views.experiment_runner.Cell.objects.update_or_create",
            side_effect=lambda **kw: (saved_impl_calls.append(kw), True),
        ),
    ):
        _process_row_impl(
            row_id=row.id,
            column_id=column.id,
            dataset_id=dataset.id,
            experiment_id=experiment.id,
            messages=[{"role": "user", "content": "Repeat BLUE"}],
            model="gpt-4o-mini",
            model_config={},
            skip_celery_evals=True,
        )

    assert len(saved_impl_calls) == 1
    impl_info = json.loads(saved_impl_calls[0]["defaults"]["value_infos"])
    assert impl_info["trace_id"] != trace_id
    assert str(uuid.UUID(impl_info["trace_id"])) == impl_info["trace_id"]

    # Verify DatasetExperimentsView exposes trace_id in cell response
    rows_view = DatasetExperimentsView()
    fake_cell = SimpleNamespace(
        row_id=row.id,
        value="GREEN",
        status="PASS",
        value_infos=json.dumps(persisted),
    )
    _, _, cell_data = rows_view._process_exp_dataset_cell(
        fake_cell,
        column=column,
        group_id=None,
        diff=False,
        experiment=experiment,
        base_column=None,
        row_id=None,
        index=0,
        prefetched_base_cells={},
    )
    assert cell_data["metadata"]["trace_id"] == trace_id
    assert cell_data["value_infos"]["trace_id"] == trace_id


@pytest.mark.unit
def test_resolve_row_trace_id_normalizes_32_hex_provider_trace_id():
    raw_hex = "0123456789abcdef0123456789abcdef"
    resolved = _resolve_row_trace_id(
        {"data": {"trace_id": raw_hex}}, fallback_trace_id="fallback"
    )
    assert resolved == str(uuid.UUID(hex=raw_hex))


@pytest.mark.unit
def test_api_key_list_includes_active_gateway_byok_providers_masked_and_deduped():
    org = SimpleNamespace(pk=uuid.uuid4(), id=None)
    org.id = org.pk
    legacy_openai = {
        "id": str(uuid.uuid4()),
        "provider": "openai",
        "organization": str(org.pk),
        "masked_actual_key": "sk-p**********9999",
        "auth_failed_at": None,
        "auth_error_class": None,
    }
    gw_openrouter = SimpleNamespace(
        id=uuid.uuid4(),
        provider_name="openrouter",
        organization_id=org.pk,
        encrypted_credentials=b"enc-or",
    )
    gw_dup_openai = SimpleNamespace(
        id=uuid.uuid4(),
        provider_name="OpenAI",
        organization_id=org.pk,
        encrypted_credentials=b"enc-oa",
    )

    gw_qs = MagicMock()
    gw_qs.filter.return_value = gw_qs
    gw_qs.order_by.return_value = [gw_openrouter, gw_dup_openai]

    view = ApiKeyViewSet()
    request = APIRequestFactory().get("/model-hub/api-keys/")
    view.request = request
    view.format_kwarg = None

    with (
        patch.object(view, "get_queryset", return_value=[]),
        patch.object(view, "filter_queryset", side_effect=lambda qs: qs),
        patch.object(
            view,
            "get_serializer",
            return_value=SimpleNamespace(data=[legacy_openai]),
        ),
        patch.object(
            view, "_key_scope", return_value={"organization": org, "workspace": None}
        ),
        patch.object(view, "paginate_queryset", return_value=None),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            return_value=gw_qs,
        ),
        patch(
            "integrations.services.credentials.CredentialManager.decrypt",
            return_value={"api_key": "sk-or-v1-supersecretkey12345678"},
        ),
    ):
        response = view.list(request)

    assert response.status_code == 200
    assert len(response.data) == 2
    by_provider = {item["provider"]: item for item in response.data}
    assert set(by_provider.keys()) == {"openai", "openrouter"}
    assert by_provider["openai"]["source"] == "model_hub"
    or_entry = by_provider["openrouter"]
    assert or_entry["source"] == "gateway"
    assert or_entry["id"] == str(gw_openrouter.id)
    assert or_entry["organization"] == str(org.pk)
    assert "supersecretkey" not in str(or_entry["masked_actual_key"])
    assert or_entry["masked_actual_key"].startswith("sk-o")
    assert or_entry["masked_actual_key"].endswith("5678")


@pytest.mark.unit
def test_api_key_serializer_includes_model_hub_source_field():
    from model_hub.serializers.run_prompt import (
        ApiKeyResponseSerializer,
        ApiKeySerializer,
    )

    fake_key = SimpleNamespace(
        id=uuid.uuid4(),
        provider="anthropic",
        organization=None,
        masked_actual_key="sk-a**********1234",
        auth_failed_at=None,
        auth_error_class=None,
    )
    serialized = ApiKeySerializer(fake_key).data
    assert serialized["source"] == "model_hub"

    resp_ser = ApiKeyResponseSerializer(
        data={
            "id": str(uuid.uuid4()),
            "provider": "openrouter",
            "organization": None,
            "masked_actual_key": "sk-o**********5678",
            "source": "gateway",
        }
    )
    assert resp_ser.is_valid(), resp_ser.errors
    assert resp_ser.validated_data["source"] == "gateway"
