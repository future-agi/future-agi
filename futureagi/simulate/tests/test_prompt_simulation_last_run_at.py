import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.db.models import Max

from simulate.views import prompt_simulation as ps


def test_prompt_simulation_list_annotates_last_run_at():
    view = ps.PromptSimulationListCreateView()
    request = SimpleNamespace(
        user=SimpleNamespace(id="user-1", organization=SimpleNamespace(id="org-1")),
        organization=SimpleNamespace(id="org-1"),
        validated_query_data={"limit": 10, "page": 1},
    )

    qs = MagicMock()
    qs.annotate.return_value = qs
    qs.order_by.return_value = qs
    qs.count.return_value = 0
    qs.__getitem__.return_value = []

    serializer = MagicMock()
    serializer.data = []

    with (
        patch.object(ps, "get_request_organization", return_value=request.organization),
        patch.object(ps.PromptTemplate.objects, "filter", return_value=MagicMock()),
        patch.object(
            ps,
            "get_object_or_404",
            return_value=SimpleNamespace(id="pt-1", name="Support Prompt"),
        ),
        patch.object(ps, "run_test_workspace_filter", return_value={}),
        patch.object(
            ps, "limit_to_readable_workspace", side_effect=lambda q, *a, **kw: q
        ),
        patch.object(ps.RunTest.objects, "filter", return_value=qs),
        patch.object(ps, "_run_test_read_queryset", return_value=qs),
        patch.object(ps, "harness_run_tests_context", return_value={}),
        patch.object(ps, "RunTestSerializer", return_value=serializer),
    ):
        response = inspect.unwrap(ps.PromptSimulationListCreateView.get)(
            view, request, "00000000-0000-0000-0000-000000000001"
        )

    assert response.status_code == 200
    qs.annotate.assert_called_once()
    _, kwargs = qs.annotate.call_args
    assert "last_run_at" in kwargs
    assert isinstance(kwargs["last_run_at"], Max)
    assert kwargs["last_run_at"].source_expressions[0].name == "executions__created_at"
