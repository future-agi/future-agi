"""Set default and Restore refuse a composite evaluator.

A composite grades with its child rows and its own aggregation columns. Neither
action can put those back, so both refuse before writing anything: the version
marked default stays the one that grades. A single evaluator is unaffected
(see TestSetDefaultVersion and TestRestoreVersion in test_eval_versioning.py).
"""

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

CREATE_URL = "/model-hub/eval-templates/create-composite/"


def _composite_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/composite/"


def _set_default_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/set-default/"


def _restore_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/"


@pytest.fixture
def child_evals(organization, workspace):
    return [
        EvalTemplate.no_workspace_objects.create(
            name=f"composite-version-child-{n}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            visible_ui=True,
        )
        for n in (1, 2)
    ]


@pytest.fixture
def composite_with_two_versions(auth_client, child_evals):
    """A composite saved twice, as the page does: V1 on create, V2 on an edit.

    V2 is the default and holds both children; V1 holds the first child only.
    """
    first, second = child_evals
    created = auth_client.post(
        CREATE_URL,
        {
            "name": "composite-with-versions",
            "description": "first description",
            "child_template_ids": [str(first.id)],
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    composite_id = created.data["result"]["id"]

    edited = auth_client.patch(
        _composite_url(composite_id),
        {
            "description": "second description",
            "child_template_ids": [str(first.id), str(second.id)],
        },
        format="json",
    )
    assert edited.status_code == 200, edited.data

    composite = EvalTemplate.objects.get(id=composite_id)
    versions = list(
        EvalTemplateVersion.objects.filter(eval_template=composite).order_by(
            "version_number"
        )
    )
    assert [v.version_number for v in versions] == [1, 2]
    assert [v.is_default for v in versions] == [False, True]
    return composite, versions[0], versions[1]


def _state(composite):
    composite.refresh_from_db()
    versions = EvalTemplateVersion.objects.filter(eval_template=composite)
    return {
        "config": composite.config,
        "criteria": composite.criteria,
        "eval_tags": list(composite.eval_tags or []),
        "default_version_ids": sorted(
            str(v.id) for v in versions.filter(is_default=True)
        ),
        "version_count": versions.count(),
    }


def _refusal_text(response):
    return str(response.data)


@pytest.mark.integration
@pytest.mark.django_db
class TestCompositeVersionActionsRefused:
    def test_set_default_on_a_composites_older_version_is_refused_and_changes_nothing(
        self, auth_client, composite_with_two_versions
    ):
        composite, v1, v2 = composite_with_two_versions
        before = _state(composite)

        response = auth_client.put(
            _set_default_url(composite.id, v1.id), {}, format="json"
        )

        assert response.status_code == 400, response.data
        assert "not available for a composite evaluator" in _refusal_text(response)
        after = _state(composite)
        assert after == before
        assert after["default_version_ids"] == [str(v2.id)]

    def test_restore_on_a_composites_older_version_is_refused_and_adds_no_version(
        self, auth_client, composite_with_two_versions
    ):
        composite, v1, v2 = composite_with_two_versions
        before = _state(composite)

        response = auth_client.post(
            _restore_url(composite.id, v1.id), {}, format="json"
        )

        assert response.status_code == 400, response.data
        assert "not available for a composite evaluator" in _refusal_text(response)
        after = _state(composite)
        assert after == before
        assert after["version_count"] == 2
        assert after["default_version_ids"] == [str(v2.id)]
