"""Unit tests for prompt stats response_time aggregation and null handling."""

from unittest.mock import MagicMock, patch

import pytest

from model_hub.serializers.contracts import DatasetRunPromptStatsResultSerializer
from model_hub.views.run_prompt import DatasetRunPromptStatsView
from tfc.utils.functions import get_prompt_stats


@pytest.mark.unit
def test_get_prompt_stats_returns_none_avg_time_when_no_timed_cells():
    rp = MagicMock(id="rp-1", name="Prompt A", model="gpt-4o")
    agg_result = {
        "total_prompt_tokens": 100,
        "total_completion_tokens": 50,
        "total_response_time": 0,
        "timed_cells_count": 0,
        "cells_count": 2,
    }
    qs = MagicMock()
    qs.aggregate.return_value = agg_result

    with (
        patch("tfc.utils.functions.Cell.objects.filter", return_value=qs),
        patch(
            "tfc.utils.functions.run_prompt_cells_cost",
            return_value=0.01,
        ),
    ):
        stats = get_prompt_stats([rp], "dataset-1")

    assert stats["avg_time"] is None
    assert stats["avg_tokens"] == 75.0
    assert stats["avg_cost"] == 0.005


@pytest.mark.unit
def test_get_prompt_stats_keeps_the_cost_of_a_cheap_prompt():
    """gpt-4o-mini, 100 + 50 tokens per cell: not rounded to 0."""
    rp = MagicMock(id="rp-1", name="Prompt A", model="gpt-4o-mini")
    qs = MagicMock()
    qs.aggregate.return_value = {
        "total_prompt_tokens": 200,
        "total_completion_tokens": 100,
        "total_response_time": 0,
        "timed_cells_count": 0,
        "cells_count": 2,
    }

    with (
        patch("tfc.utils.functions.Cell.objects.filter", return_value=qs),
        patch("tfc.utils.functions.run_prompt_cells_cost", return_value=0.00009),
    ):
        stats = get_prompt_stats([rp], "dataset-1")

    assert stats["avg_cost"] == 0.000045


@pytest.mark.unit
def test_get_prompt_stats_averages_only_timed_cells():
    rp = MagicMock(id="rp-1", name="Prompt A", model="gpt-4o")
    agg_result = {
        "total_prompt_tokens": 200,
        "total_completion_tokens": 100,
        "total_response_time": 3.5,
        "timed_cells_count": 2,
        "cells_count": 4,
    }
    qs = MagicMock()
    qs.aggregate.return_value = agg_result

    with (
        patch("tfc.utils.functions.Cell.objects.filter", return_value=qs),
        patch(
            "tfc.utils.functions.run_prompt_cells_cost",
            return_value=0.04,
        ),
    ):
        stats = get_prompt_stats([rp], "dataset-1")

    assert stats["avg_time"] == 1.75
    assert stats["avg_tokens"] == 75.0


@pytest.mark.unit
def test_get_prompt_stats_empty_prompters_returns_none_avg_time():
    stats = get_prompt_stats([], "dataset-1")
    assert stats["avg_time"] is None
    assert stats["avg_tokens"] == 0
    assert stats["avg_cost"] == 0
    assert stats["prompts"] == []


@pytest.mark.unit
def test_get_prompt_stats_ignores_non_finite_response_time():
    rp = MagicMock(id="rp-1", name="Prompt A", model="gpt-4o")
    agg_result = {
        "total_prompt_tokens": 10,
        "total_completion_tokens": 10,
        "total_response_time": float("nan"),
        "timed_cells_count": 1,
        "cells_count": 1,
    }
    qs = MagicMock()
    qs.aggregate.return_value = agg_result

    with (
        patch("tfc.utils.functions.Cell.objects.filter", return_value=qs),
        patch(
            "tfc.utils.functions.run_prompt_cells_cost",
            return_value=0.0,
        ),
    ):
        stats = get_prompt_stats([rp], "dataset-1")

    assert stats["avg_time"] is None


@pytest.mark.unit
def test_run_prompt_stats_serializer_accepts_null_avg_time():
    ser = DatasetRunPromptStatsResultSerializer(
        data={
            "avg_tokens": 0,
            "avg_cost": 0,
            "avg_time": None,
            "prompts": [],
        }
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["avg_time"] is None


@pytest.mark.unit
def test_run_prompt_stats_view_empty_prompt_ids_returns_null_avg_time():
    view = DatasetRunPromptStatsView()
    request = MagicMock()
    request.query_params = {"prompt_ids": "nonexistent-id"}
    org = MagicMock(id="org-1")
    request.organization = org
    dataset = MagicMock(id="ds-1", organization_id="org-1")

    dataset_qs = MagicMock()
    dataset_qs.first.return_value = dataset

    with (
        patch(
            "model_hub.views.run_prompt.Dataset.objects.filter", return_value=dataset_qs
        ),
        patch("model_hub.views.run_prompt.RunPrompter.objects.filter", return_value=[]),
    ):
        resp = view.get(request, "ds-1")

    assert resp.status_code == 200
    assert resp.data["result"]["avg_time"] is None


@pytest.mark.unit
def test_delete_column_view_reraises_http404_instead_of_500():
    """OME-1517: DeleteColumnView must propagate Http404 as 404 (never catch into 500)."""
    import uuid

    from django.http import Http404

    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace
    from model_hub.views.develop_dataset import DeleteColumnView

    view = DeleteColumnView()
    org_id = uuid.uuid4()
    request = MagicMock()
    request.organization = Organization(id=org_id)
    request.workspace = Workspace(
        id=uuid.uuid4(), organization_id=org_id, is_default=True
    )
    with patch(
        "model_hub.views.develop_dataset.get_object_or_404",
        side_effect=Http404("Dataset not found"),
    ):
        with pytest.raises(Http404):
            view.delete(request, "00000000-0000-0000-0000-000000000000", "col-missing")


@pytest.mark.unit
def test_get_prompt_stats_handles_unpriced_model_returning_none_total_cost():
    rp = MagicMock(
        id="rp-1",
        name="Prompt Placeholder",
        model="unpriced-custom-model-xyz",
    )
    agg_result = {
        "total_prompt_tokens": 100,
        "total_completion_tokens": 50,
        "total_response_time": 1.5,
        "timed_cells_count": 1,
        "cells_count": 2,
    }
    qs = MagicMock()
    # One query: a model with no scheduled price is priced from the stats'
    # own token sums, with no per-stretch sums.
    qs.aggregate.return_value = agg_result

    with patch("tfc.utils.functions.Cell.objects.filter", return_value=qs):
        stats = get_prompt_stats([rp], "dataset-1")

    assert qs.aggregate.call_count == 1
    assert stats["avg_cost"] == 0.0
    assert stats["avg_tokens"] == 75.0
    assert stats["avg_time"] == 1.5
    assert len(stats["prompts"]) == 1
