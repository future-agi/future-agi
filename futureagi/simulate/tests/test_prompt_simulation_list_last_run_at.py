from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.db.models import Max

from simulate.views.prompt_simulation import PromptSimulationListView


def test_prompt_simulation_list_annotates_last_run_at():
    """PromptSimulationListView must annotate last_run_at on the read queryset."""
    annotated_qs = MagicMock()
    annotated_qs.order_by.return_value = annotated_qs
    annotated_qs.count.return_value = 0
    annotated_qs.__getitem__.return_value = []

    read_qs = MagicMock()
    read_qs.annotate.return_value = annotated_qs

    request = SimpleNamespace(
        user=SimpleNamespace(id=uuid4()),
        validated_query_data={"limit": 10, "page": 1},
    )
    prompt_template = SimpleNamespace(id=uuid4())
    org = SimpleNamespace(id=uuid4())

    view = PromptSimulationListView()
    with (
        patch(
            "simulate.views.prompt_simulation.get_user_organization",
            return_value=org,
        ),
        patch(
            "simulate.views.prompt_simulation.get_object_or_404",
            return_value=prompt_template,
        ),
        patch(
            "simulate.views.prompt_simulation.limit_to_readable_workspace",
            side_effect=lambda qs, *_a, **_kw: qs,
        ),
        patch(
            "simulate.views.prompt_simulation.run_test_workspace_filter",
            return_value={},
        ),
        patch(
            "simulate.views.prompt_simulation.RunTest.objects.filter",
            return_value=MagicMock(),
        ),
        patch(
            "simulate.views.prompt_simulation._run_test_read_queryset",
            return_value=read_qs,
        ),
        patch(
            "simulate.views.prompt_simulation.RunTestSerializer",
            return_value=SimpleNamespace(data=[]),
        ),
    ):
        response = view.get(request, prompt_template_id=prompt_template.id)

    assert response.status_code == 200
    read_qs.annotate.assert_called_once()
    kwargs = read_qs.annotate.call_args.kwargs
    assert "last_run_at" in kwargs
    assert isinstance(kwargs["last_run_at"], Max)
