"""Fail-closed authenticated request organization checks for EvalGroupView and PromptLabelViewSet."""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import PermissionDenied

from model_hub.views.eval_group import EvalGroupView
from model_hub.views.prompt_labels import PromptLabelViewSet

pytestmark = pytest.mark.unit


def _unbound_request(**extra):
    attrs = {
        "organization": None,
        "workspace": None,
        "user": SimpleNamespace(
            id="user-1",
            is_authenticated=True,
            organization=SimpleNamespace(id="legacy-org"),
        ),
        "data": {},
        "query_params": {},
        "validated_query_data": {"name": None, "page_size": 10, "page_number": 0},
    }
    attrs.update(extra)
    return SimpleNamespace(**attrs)


def test_eval_group_endpoints_refuse_without_request_organization():
    view = EvalGroupView()
    request = _unbound_request()
    view.request = request

    assert inspect.unwrap(EvalGroupView.list)(view, request).status_code == 403
    assert (
        inspect.unwrap(EvalGroupView.retrieve)(view, request, pk="group-1").status_code
        == 403
    )
    assert view.update(request, pk="group-1").status_code == 403
    assert view.destroy(request, pk="group-1").status_code == 403

    edit_req = _unbound_request(
        data={"added_template_ids": ["tpl-1"], "eval_group_id": "group-1"}
    )
    assert view.edit_eval_list(edit_req).status_code == 403


def test_prompt_label_viewset_fails_closed_without_request_organization():
    view = PromptLabelViewSet()
    request = _unbound_request()
    view.request = request

    with (
        patch(
            "rest_framework.viewsets.ModelViewSet.get_queryset",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.views.prompt_labels.PromptLabel.no_workspace_objects.none",
            return_value="EMPTY_QS",
        ) as mock_none,
    ):
        assert view.get_queryset() == "EMPTY_QS"
        mock_none.assert_called_once()

    assert view.create(request).status_code == 403
    assert view.update(request).status_code == 403
    assert view.destroy(request).status_code == 403
    assert view.create_system_labels(request).status_code == 403

    with pytest.raises(PermissionDenied):
        view.perform_create(MagicMock())
    with pytest.raises(PermissionDenied):
        view.perform_update(MagicMock())

    get_by_name_req = _unbound_request(query_params={"name": "my-prompt"})
    assert view.get_by_name(get_by_name_req).status_code == 403

    remove_req = _unbound_request(data={"label_id": "lbl-1", "version_id": "ver-1"})
    assert (
        inspect.unwrap(PromptLabelViewSet.remove_label_from_version)(
            view, remove_req
        ).status_code
        == 403
    )

    set_default_req = _unbound_request(
        data={"template_name": "my-prompt", "version": "v1"}
    )
    assert (
        inspect.unwrap(PromptLabelViewSet.set_default)(
            view, set_default_req
        ).status_code
        == 403
    )
