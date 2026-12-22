"""Fail-closed authenticated request organization checks for prompt_template views."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import PermissionDenied

from model_hub.views.prompt_template import (
    PromptExecutionViewSet,
    PromptTemplateViewSet,
    UploadFileView,
    _request_organization_id,
)

pytestmark = pytest.mark.unit


def _unbound_request(**extra):
    return SimpleNamespace(
        organization=None,
        workspace=None,
        user=SimpleNamespace(
            id="user-1",
            is_authenticated=True,
            organization=SimpleNamespace(id="legacy-org"),
        ),
        data={},
        query_params={},
        GET={},
        **extra,
    )


def test_request_organization_id_helpers_ignore_legacy_user_organization():
    request = _unbound_request()
    assert _request_organization_id(request) is None
    assert UploadFileView()._request_organization_id(request) is None


def test_prompt_execution_viewset_perform_writes_require_request_organization():
    view = PromptExecutionViewSet()
    view.request = _unbound_request()

    with pytest.raises(PermissionDenied):
        view.perform_create(MagicMock())
    with pytest.raises(PermissionDenied):
        view.perform_update(MagicMock())


def test_prompt_template_viewset_fails_closed_without_request_organization():
    view = PromptTemplateViewSet()
    request = _unbound_request(
        data={"ids": ["tpl-1"], "statement": "Write a prompt"},
        query_params={"send_all": "true"},
    )
    view.request = request

    with pytest.raises(PermissionDenied):
        view.perform_create(MagicMock())

    assert view.get_next_version(request, pk="tpl-1").status_code == 403
    assert view.bulk_delete(request).status_code == 403
    assert view.generate_prompt(request).status_code == 403
    assert view.improve_prompt(request).status_code == 403
    assert view.delete_eval_config(request, pk="tpl-1").status_code == 403
    assert view.run_evals_on_multiple_versions(request, pk="tpl-1").status_code == 403

    with (
        patch(
            "model_hub.views.prompt_template.PromptTemplateViewSet.get_object",
            return_value=SimpleNamespace(id="tpl-1"),
        ),
        patch(
            "model_hub.views.prompt_template.MultipleDraftSerializer",
            return_value=SimpleNamespace(data={"new_prompts": []}),
        ),
    ):
        assert view.create_multiple_drafts(request, pk="tpl-1").status_code == 403

    with (
        patch(
            "rest_framework.viewsets.ModelViewSet.get_queryset",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.views.prompt_template.reads_no_workspace_rows",
            return_value=False,
        ),
        patch(
            "model_hub.views.prompt_template.PromptTemplate.objects.none",
            return_value="EMPTY_TEMPLATES",
        ) as mock_none,
    ):
        assert view.get_queryset() == "EMPTY_TEMPLATES"
        mock_none.assert_called_once()
