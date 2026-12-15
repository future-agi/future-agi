"""Regression tests for Observe trace detail, experiment review-queue handoff,
linked prompt experiment trace IDs, and gateway BYOK provider key visibility."""

import json
import uuid
from inspect import unwrap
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
from tracer.views.trace import TraceView


@pytest.mark.unit
def test_trace_view_retrieve_normalizes_32_hex_trace_id_to_dashed_uuid():
    raw_hex = "a1b2c3d4e5f64a7b8c9d0e1f2a3b4c5d"
    expected_dashed = str(uuid.UUID(hex=raw_hex))
    captured = {}

    class _FakeHandler:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def fetch(self):
            return {"trace_id": captured["pk"], "observation_spans": []}

    view = TraceView()
    request = APIRequestFactory().get(f"/tracer/trace/{raw_hex}/")
    request.validated_query_data = {}

    with (
        patch(
            "tracer.services.clickhouse.v2.query_builders.trace_detail.TraceDetailHandlerV2",
            _FakeHandler,
        ),
        patch("tracer.views.trace.V2AnalyticsQueryService", return_value=MagicMock()),
    ):
        response = unwrap(view.retrieve)(view, request, pk=raw_hex)

    assert response.status_code == 200
    assert captured["pk"] == expected_dashed
    assert response.data["result"]["trace_id"] == expected_dashed


@pytest.mark.unit
def test_trace_detail_tolerates_legacy_detail_read_without_unserved_attr():
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        retrieve_trace_detail_ch,
    )

    project_id = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    span_id = "span-root-1"
    # Deliberately omit `has_unserved_span_rows` and `resource_json_by_span`
    legacy_detail_read = SimpleNamespace(
        project_id=project_id,
        spans=[
            {
                "span_id": span_id,
                "parent_span_id": "",
                "trace_id": trace_id,
                "project_id": project_id,
                "name": "chat_completion",
                "observation_type": "llm",
                "status": "OK",
                "start_time": "2026-12-11T12:00:00Z",
                "end_time": "2026-12-11T12:00:01Z",
                "duration_ms": 1000,
                "attributes_json": "{}",
                "metadata_json": "{}",
                "events_json": "[]",
            }
        ],
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=2,
        elapsed_ms=5.0,
        eval_unavailable=False,
        annotation_unavailable=False,
    )

    request = APIRequestFactory().get(f"/tracer/trace/{trace_id}/")
    request.user = SimpleNamespace(is_authenticated=True, id=uuid.uuid4())
    request.organization = SimpleNamespace(id=uuid.uuid4())
    request.workspace = None
    fake_view = SimpleNamespace()

    empty_qs = MagicMock()
    empty_qs.first.return_value = None
    empty_qs.select_related.return_value = []
    empty_qs.values_list.return_value = []
    empty_qs.__iter__.return_value = iter([])

    with (
        patch(
            "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
            return_value=legacy_detail_read,
        ),
        patch(
            "tracer.services.clickhouse.v2.query_builders.trace_detail._withhold_trace_recordings",
            side_effect=lambda _req, _span_map, trace_data, **kw: (trace_data, False),
        ),
        patch(
            "tracer.models.project.Project.no_workspace_objects.filter",
            return_value=empty_qs,
        ),
        patch(
            "tracer.models.trace.Trace.objects.filter",
            return_value=empty_qs,
        ),
        patch(
            "tracer.models.custom_eval_config.CustomEvalConfig.objects.filter",
            return_value=empty_qs,
        ),
        patch(
            "model_hub.models.score.Score.objects.filter",
            return_value=empty_qs,
        ),
        patch(
            "tracer.services.clickhouse.v2.query_builders.trace_detail._read_trace_scores",
            return_value=({}, {}, False),
        )
        if hasattr(
            __import__(
                "tracer.services.clickhouse.v2.query_builders.trace_detail",
                fromlist=["_read_trace_scores"],
            ),
            "_read_trace_scores",
        )
        else patch(
            "tracer.models.observation_span.ObservationSpan.objects.filter",
            return_value=empty_qs,
        ),
    ):
        result = retrieve_trace_detail_ch(
            fake_view,
            request,
            trace_id,
            analytics=MagicMock(),
            project_id=project_id,
            scope_project_ids=[project_id],
        )

    assert result["trace"]["id"] == trace_id
    assert len(result["observation_spans"]) == 1
    assert (
        result["observation_spans"][0]["observation_span"]["name"] == "chat_completion"
    )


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
    empty_qs.select_related.return_value = []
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


def test_add_items_returns_400_when_all_items_fail():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from model_hub.views.annotation_queues import QueueItemViewSet

    view = QueueItemViewSet()
    queue = SimpleNamespace(id="q-1", workspace=None, status="active")
    org = SimpleNamespace(id="org-1")
    req = SimpleNamespace(
        organization=org,
        workspace=None,
        user=SimpleNamespace(id="u-1"),
        validated_data={
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": "00000000-0000-0000-0000-000000000099",
                }
            ]
        },
        data={},
    )
    qs_mock = MagicMock()
    qs_mock.order_by.return_value.values_list.return_value.first.return_value = 0

    with (
        patch.object(view, "_get_queue_for_management", return_value=queue),
        patch.object(view, "_require_queue_manager", return_value=None),
        patch(
            "model_hub.views.annotation_queues.resolve_source_objects_bulk",
            return_value={},
        ),
        patch(
            "model_hub.views.annotation_queues.QueueItem.objects.filter",
            return_value=qs_mock,
        ),
        patch(
            "model_hub.views.annotation_queues._finalize_bulk_add",
            return_value=(0, "active"),
        ),
    ):
        resp = view._add_items_enumerated(req, queue, req.validated_data["items"])

    assert resp.status_code == 400
    assert resp.data["status"] is False
    assert resp.data["result"]["added"] == 0
    assert resp.data["result"]["duplicates"] == 0
    assert len(resp.data["result"]["errors"]) == 1
    assert "Not found: dataset_row=" in resp.data["result"]["errors"][0]
