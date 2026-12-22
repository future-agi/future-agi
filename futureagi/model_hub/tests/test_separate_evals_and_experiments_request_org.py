"""Tests for request-organization resolution in separate_evals and experiments."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from model_hub.views import experiment_feedback_v2, experiments, separate_evals


def test_separate_evals_request_organization_requires_bound_request_org():
    org = SimpleNamespace(id="org-1")
    scoped_org = SimpleNamespace(id="org-scoped")
    user_org = SimpleNamespace(id="user-org")

    bound = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=user_org),
    )
    assert separate_evals._request_organization(bound) is org

    scoped = SimpleNamespace(
        _authenticated_request_scope=(scoped_org, None),
        user=SimpleNamespace(organization=user_org),
    )
    assert separate_evals._request_organization(scoped) is scoped_org

    unbound = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    assert separate_evals._request_organization(unbound) is None

    explicit_none = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=user_org),
    )
    assert separate_evals._request_organization(explicit_none) is None


def test_separate_evals_get_eval_metric_template_refuses_unbound_and_allows_bound():
    org = SimpleNamespace(id="org-1")
    user_org = SimpleNamespace(id="user-org")
    unbound = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    bound = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=user_org),
    )

    with patch(
        "model_hub.views.separate_evals.EvalTemplate.no_workspace_objects.filter"
    ) as mock_filter:
        assert separate_evals._get_eval_metric_template(unbound, "tpl-1") is None
        mock_filter.assert_not_called()

        mock_filter.return_value.first.return_value = "TEMPLATE"
        with patch(
            "model_hub.views.separate_evals._request_workspace_filter",
            return_value=separate_evals.Q(),
        ):
            assert (
                separate_evals._get_eval_metric_template(bound, "tpl-1") == "TEMPLATE"
            )
        mock_filter.assert_called_once()


def test_experiments_request_organization_requires_bound_request_org():
    org = SimpleNamespace(id="org-1")
    scoped_org = SimpleNamespace(id="org-scoped")
    user_org = SimpleNamespace(id="user-org")

    bound = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=user_org),
    )
    assert experiments._request_organization(bound) is org

    scoped = SimpleNamespace(
        _authenticated_request_scope=(scoped_org, None),
        user=SimpleNamespace(organization=user_org),
    )
    assert experiments._request_organization(scoped) is scoped_org

    unbound = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    assert experiments._request_organization(unbound) is None

    explicit_none = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=user_org),
    )
    assert experiments._request_organization(explicit_none) is None


def test_experiments_scoped_helpers_refuse_unbound_and_allow_bound():
    org = SimpleNamespace(id="org-1")
    user_org = SimpleNamespace(id="user-org")
    unbound = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    bound = SimpleNamespace(
        organization=org,
        workspace=None,
        user=SimpleNamespace(organization=user_org),
    )

    with patch(
        "model_hub.views.experiments.ExperimentsTable.objects.none"
    ) as mock_none:
        mock_none.return_value = "EMPTY_EXP"
        assert experiments._scoped_experiment_queryset(unbound) == "EMPTY_EXP"
        mock_none.assert_called_once()

    with patch("model_hub.views.experiments.Dataset.objects.none") as mock_ds_none:
        mock_ds_none.return_value = "EMPTY_DS"
        assert experiments._scoped_dataset_queryset(unbound) == "EMPTY_DS"
        mock_ds_none.assert_called_once()

    with patch(
        "model_hub.views.experiments.UserEvalMetric.objects.none"
    ) as mock_metric_none:
        mock_metric_none.return_value = "EMPTY_METRIC"
        assert (
            experiments._scoped_eval_metric_queryset(
                unbound, SimpleNamespace(id="ds-1")
            )
            == "EMPTY_METRIC"
        )
        mock_metric_none.assert_called_once()

    with patch(
        "model_hub.views.experiments.PromptVersion.objects.none"
    ) as mock_pv_none:
        mock_pv_none.return_value = "EMPTY_PV"
        assert experiments._scoped_prompt_versions(unbound) == "EMPTY_PV"
        mock_pv_none.assert_called_once()

    with (
        patch(
            "model_hub.views.experiments._request_workspace_filter",
            return_value=experiments.Q(),
        ),
        patch(
            "model_hub.views.experiments.Dataset.objects.filter",
            return_value="FILTERED_DS",
        ) as mock_ds_filter,
        patch(
            "model_hub.services.dataset_permissions.visible_datasets",
            return_value="BOUND_DS",
        ) as mock_visible,
    ):
        assert experiments._scoped_dataset_queryset(bound) == "BOUND_DS"
        mock_ds_filter.assert_called_once()
        assert mock_ds_filter.call_args.kwargs["organization"] is org
        mock_visible.assert_called_once_with(bound, "FILTERED_DS")


def test_experiment_feedback_v2_refuses_unbound_and_allows_bound():
    org = SimpleNamespace(id="org-1")
    user_org = SimpleNamespace(id="user-org")
    view = experiment_feedback_v2.ExperimentFeedbackGetTemplateV2View()

    unbound = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    with patch.object(
        experiment_feedback_v2, "_get_experiment_or_error"
    ) as mock_get_exp:
        response = view.get(unbound, "exp-1")
        assert response.status_code == 403
        mock_get_exp.assert_not_called()

    bound = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=user_org),
    )
    sentinel_response = MagicMock(status_code=404)
    with patch.object(
        experiment_feedback_v2,
        "_get_experiment_or_error",
        return_value=(None, sentinel_response),
    ) as mock_get_exp:
        response = view.get(bound, "exp-1")
        assert response is sentinel_response
        mock_get_exp.assert_called_once()
        assert mock_get_exp.call_args.args[1] is org


def test_force_auth_user_routes_through_workspace_context_only_when_unset():
    org = SimpleNamespace(id="org-forced")
    user_org = SimpleNamespace(id="user-org")
    force_user = SimpleNamespace(organization=user_org, is_authenticated=True)

    # Explicit None stays fail-closed even when _force_auth_user is set
    explicit_none = SimpleNamespace(
        organization=None,
        _force_auth_user=force_user,
        user=force_user,
    )
    assert experiments._request_organization(explicit_none) is None

    # Explicit _authenticated_request_scope=(None, None) stays fail-closed
    explicit_scope_none = SimpleNamespace(
        _authenticated_request_scope=(None, None),
        _force_auth_user=force_user,
        user=force_user,
    )
    assert separate_evals._request_organization(explicit_scope_none) is None

    # Unset request with _force_auth_user delegates to _set_workspace_context
    forced_request = SimpleNamespace(_force_auth_user=force_user, user=force_user)

    def _bind(req, _u):
        req.organization = org

    unauth_user = SimpleNamespace(organization=user_org, is_authenticated=False)
    unauth_request = SimpleNamespace(_force_auth_user=unauth_user, user=unauth_user)
    assert experiment_feedback_v2._request_organization(unauth_request) is None

    with patch(
        "accounts.authentication.APIKeyAuthentication._set_workspace_context",
        side_effect=_bind,
    ) as mock_set:
        assert experiments._request_organization(forced_request) is org
        mock_set.assert_called_once_with(forced_request, force_user)

    fb_forced = SimpleNamespace(_force_auth_user=force_user, user=force_user)
    with patch(
        "accounts.authentication.APIKeyAuthentication._set_workspace_context",
        side_effect=_bind,
    ) as mock_set:
        assert experiment_feedback_v2._request_organization(fb_forced) is org
        mock_set.assert_called_once_with(fb_forced, force_user)
