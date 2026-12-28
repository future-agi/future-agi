"""Test panel inputs (Tracing/Dataset tab mapping and project) saved per version."""

import uuid

import pytest

from accounts.models.organization import Organization
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services import eval_test_mapping
from model_hub.services.version_evaluation_digest import hashed_field_names
from tracer.models.project import Project

TRACING_BUCKET = {
    "mapping": {"response": "span.output", "question": "span.input"},
    "row_type": "Span",
}
DATASET_BUCKET = {"mapping": {"response": "answer"}}


def _create_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/create/"


def _list_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/"


def _restore_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/"


@pytest.fixture
def user_template(organization, workspace, user):
    return EvalTemplate.no_workspace_objects.create(
        name="test-mapping-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        criteria="Check {{response}} for {{question}}",
        model="turing_large",
        visible_ui=True,
    )


@pytest.fixture
def own_project(organization, workspace):
    return Project.no_workspace_objects.create(
        name="Observe project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def foreign_project(db):
    other_org = Organization.objects.create(name="Other Organization")
    return Project.no_workspace_objects.create(
        name="Someone else's project",
        organization=other_org,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _versions_by_number(auth_client, template_id):
    response = auth_client.get(_list_url(template_id))
    assert response.status_code == 200, response.data
    return {v["version_number"]: v for v in response.data["result"]["versions"]}


# =============================================================================
# Unit: shape validation and merge
# =============================================================================


@pytest.mark.unit
class TestNormalizeTestMapping:
    def test_none_and_empty_tabs_mean_no_change(self):
        assert eval_test_mapping.normalize_test_mapping(None) == {}
        assert (
            eval_test_mapping.normalize_test_mapping(
                {"tracing": {"mapping": {}}, "dataset": None}
            )
            == {}
        )

    def test_keeps_a_cleared_tracing_variable_and_drops_an_empty_dataset_one(self):
        project_id = str(uuid.uuid4())
        result = eval_test_mapping.normalize_test_mapping(
            {
                "tracing": {
                    "mapping": {"response": "span.output", "question": ""},
                    "project_id": project_id.upper(),
                    "row_type": "Trace",
                },
                "dataset": {"mapping": {"response": "answer", "question": ""}},
            }
        )
        assert result == {
            "tracing": {
                "mapping": {"response": "span.output", "question": ""},
                "project_id": project_id,
                "row_type": "Trace",
            },
            "dataset": {"mapping": {"response": "answer"}},
        }

    @pytest.mark.parametrize(
        "raw",
        [
            ["not", "an", "object"],
            {"custom": {"mapping": {"a": "b"}}},
            {"tracing": "span.output"},
            {"tracing": {"mapping": {"a": 1}}},
            {"tracing": {"mapping": {"a": "b"}, "project_id": "not-a-uuid"}},
            {"tracing": {"mapping": {"a": "b"}, "row_type": "Row"}},
            {"dataset": {"mapping": {"a": "b"}, "project_id": str(uuid.uuid4())}},
            {"dataset": {"mapping": {f"v{i}": "c" for i in range(201)}}},
        ],
    )
    def test_rejects_bad_shapes(self, raw):
        with pytest.raises(eval_test_mapping.EvalTestMappingError):
            eval_test_mapping.normalize_test_mapping(raw)

    def test_merge_replaces_sent_tabs_and_keeps_the_others(self):
        previous = {"tracing": TRACING_BUCKET, "dataset": DATASET_BUCKET}
        update = {"dataset": {"mapping": {"response": "reply"}}}
        merged = eval_test_mapping.merge_test_mapping(previous, update)
        assert merged == {
            "tracing": TRACING_BUCKET,
            "dataset": {"mapping": {"response": "reply"}},
        }
        merged["tracing"]["mapping"]["response"] = "changed"
        assert TRACING_BUCKET["mapping"]["response"] == "span.output"

    def test_test_mapping_is_not_part_of_the_version_content_hash(self):
        # Display state only: a pin's content hash must not move with it.
        assert "test_mapping" not in hashed_field_names()


# =============================================================================
# Unit: EvalTemplateVersionManager.create_version
# =============================================================================


@pytest.mark.unit
@pytest.mark.django_db
class TestCreateVersionCarriesTestMapping:
    def test_unset_carries_the_current_default_versions_mapping(
        self, user_template, user, organization
    ):
        saved = {"tracing": TRACING_BUCKET}
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            user=user,
            organization=organization,
            test_mapping=saved,
        )
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template, user=user, organization=organization
        )
        v2.refresh_from_db()
        assert v1.test_mapping == saved
        assert v2.test_mapping == saved

        # The carried value is a copy, not a shared object.
        v2.test_mapping["tracing"]["mapping"]["response"] = "changed"
        v1.refresh_from_db()
        assert v1.test_mapping["tracing"]["mapping"]["response"] == "span.output"

    def test_explicit_none_is_honored(self, user_template, user, organization):
        EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            user=user,
            organization=organization,
            test_mapping={"dataset": DATASET_BUCKET},
        )
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            user=user,
            organization=organization,
            test_mapping=None,
        )
        v2.refresh_from_db()
        assert v2.test_mapping is None

    def test_composite_versions_do_not_carry_a_mapping(
        self, user_template, user, organization
    ):
        EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            user=user,
            organization=organization,
            test_mapping={"tracing": TRACING_BUCKET},
        )
        user_template.template_type = "composite"
        user_template.save(update_fields=["template_type"])
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template, user=user, organization=organization
        )
        v2.refresh_from_db()
        assert v2.test_mapping is None

    def test_first_version_has_no_mapping(self, user_template, user, organization):
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template, user=user, organization=organization
        )
        v1.refresh_from_db()
        assert v1.test_mapping is None


# =============================================================================
# API: Save Version, version list and restore
# =============================================================================


@pytest.mark.e2e
@pytest.mark.django_db
class TestSaveVersionPersistsTestMapping:
    def test_save_version_persists_mapping_and_list_returns_it(
        self, auth_client, user_template, own_project
    ):
        tracing = {**TRACING_BUCKET, "project_id": str(own_project.id)}
        response = auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"tracing": tracing}},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert response.data["result"]["test_mapping"] == {"tracing": tracing}

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[1]["test_mapping"] == {"tracing": tracing}

    def test_save_version_keeps_a_cleared_tracing_variable(
        self, auth_client, user_template
    ):
        tracing = {
            "mapping": {"response": "span.output", "question": ""},
            "row_type": "Span",
        }
        response = auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"tracing": tracing}},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert response.data["result"]["test_mapping"] == {"tracing": tracing}

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[1]["test_mapping"] == {"tracing": tracing}

    def test_saving_one_tab_keeps_the_other_tabs_saved_mapping(
        self, auth_client, user_template
    ):
        auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"tracing": TRACING_BUCKET}},
            format="json",
        )
        response = auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"dataset": DATASET_BUCKET}},
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[2]["test_mapping"] == {
            "tracing": TRACING_BUCKET,
            "dataset": DATASET_BUCKET,
        }
        # The earlier version is untouched.
        assert versions[1]["test_mapping"] == {"tracing": TRACING_BUCKET}

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"test_mapping": None},
            {"test_mapping": {"tracing": {"mapping": {}}}},
        ],
    )
    def test_save_without_a_mapping_keeps_the_saved_one(
        self, auth_client, user_template, body
    ):
        auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"tracing": TRACING_BUCKET}},
            format="json",
        )
        response = auth_client.post(_create_url(user_template.id), body, format="json")
        assert response.status_code == 200, response.data

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[2]["test_mapping"] == {"tracing": TRACING_BUCKET}

    def test_bad_shape_is_rejected_without_creating_a_version(
        self, auth_client, user_template
    ):
        response = auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"tracing": {"mapping": {"response": 7}}}},
            format="json",
        )
        assert response.status_code == 400
        assert not EvalTemplateVersion.objects.filter(
            eval_template=user_template
        ).exists()

    def test_project_from_another_organization_is_not_saved(
        self, auth_client, user_template, foreign_project
    ):
        response = auth_client.post(
            _create_url(user_template.id),
            {
                "test_mapping": {
                    "tracing": {
                        **TRACING_BUCKET,
                        "project_id": str(foreign_project.id),
                    }
                }
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[1]["test_mapping"] == {"tracing": TRACING_BUCKET}

    def test_restore_brings_back_the_older_versions_mapping(
        self, auth_client, user_template
    ):
        older = {"dataset": {"mapping": {"response": "old_answer"}}}
        newer = {"dataset": {"mapping": {"response": "new_answer"}}}
        auth_client.post(
            _create_url(user_template.id), {"test_mapping": older}, format="json"
        )
        auth_client.post(
            _create_url(user_template.id), {"test_mapping": newer}, format="json"
        )
        v1 = EvalTemplateVersion.objects.get(
            eval_template=user_template, version_number=1
        )

        response = auth_client.post(
            _restore_url(user_template.id, v1.id), {}, format="json"
        )
        assert response.status_code == 200, response.data

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[3]["test_mapping"] == older
        assert versions[3]["is_default"] is True

    def test_restoring_a_version_saved_before_mappings_keeps_the_current_one(
        self, auth_client, user_template, user, organization
    ):
        legacy = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            user=user,
            organization=organization,
            test_mapping=None,
        )
        auth_client.post(
            _create_url(user_template.id),
            {"test_mapping": {"tracing": TRACING_BUCKET}},
            format="json",
        )

        response = auth_client.post(
            _restore_url(user_template.id, legacy.id), {}, format="json"
        )
        assert response.status_code == 200, response.data

        versions = _versions_by_number(auth_client, user_template.id)
        assert versions[3]["test_mapping"] == {"tracing": TRACING_BUCKET}
