"""Moving an evaluator between workspaces as a versioned JSON document."""

import json

import pytest

from accounts.models.organization import Organization
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    OwnerChoices,
)
from model_hub.tests.eval_version_rewrite import allow_content_rewrites

CREATE_URL = "/model-hub/eval-templates/create-v2/"
IMPORT_URL = "/model-hub/eval-templates/import/"
FORMAT = "futureagi-evaluator/1"

DOCUMENT_KEYS = {"format", "name", "description", "kind", "config"}
LLM_CONFIG_KEYS = {
    "instructions",
    "messages",
    "model",
    "output_type",
    "pass_threshold",
    "choice_scores",
    "multi_choice",
    "template_format",
    "check_internet",
}


def _export_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/export/"


def _create(auth_client, **overrides):
    payload = {
        "name": "relevance-judge",
        "eval_type": "llm",
        "instructions": "Is {{response}} relevant to {{question}}?",
        "messages": [
            {"role": "system", "content": "Is {{response}} relevant to {{question}}?"},
            {"role": "user", "content": "Question: {{question}}"},
        ],
        "model": "turing_large",
        "output_type": "deterministic",
        "choice_scores": {"yes": 1.0, "partly": 0.5, "no": 0.0},
        "pass_threshold": 0.6,
        "description": "Judges relevance",
        "tags": ["quality"],
    }
    payload.update(overrides)
    response = auth_client.post(CREATE_URL, payload, format="json")
    assert response.status_code == 200, response.data
    return response.data["result"]["id"]


def _export(auth_client, template_id):
    response = auth_client.get(_export_url(template_id))
    assert response.status_code == 200, response.data
    return response.data["result"]


def _import(auth_client, document):
    return auth_client.post(IMPORT_URL, document, format="json")


@pytest.mark.django_db
class TestEvaluatorExport:
    def test_export_is_a_versioned_document_of_the_pinned_version(self, auth_client):
        template_id = _create(auth_client)

        document = _export(auth_client, template_id)

        assert document["format"] == FORMAT
        assert document["name"] == "relevance-judge"
        assert document["description"] == "Judges relevance"
        assert document["kind"] == "llm"
        config = document["config"]
        assert config["instructions"] == "Is {{response}} relevant to {{question}}?"
        assert config["messages"][1] == {
            "role": "user",
            "content": "Question: {{question}}",
        }
        assert config["model"] == "turing_large"
        assert config["output_type"] == "deterministic"
        assert config["pass_threshold"] == 0.6
        assert config["choice_scores"] == {"yes": 1.0, "partly": 0.5, "no": 0.0}

    def test_export_carries_only_the_allowlisted_fields(self, auth_client, user):
        template_id = _create(auth_client)
        template = EvalTemplate.objects.get(id=template_id)
        version = EvalTemplateVersion.objects.get_default(template)
        snapshot = dict(version.config_snapshot)
        snapshot["api_key"] = "sk-hidden-value"
        snapshot["provider_credentials"] = {"secret": "hidden-credential"}
        snapshot["knowledge_bases"] = ["kb-hidden-id"]
        version.config_snapshot = snapshot
        with allow_content_rewrites():
            version.save(update_fields=["config_snapshot"])

        document = _export(auth_client, template_id)

        assert set(document) == DOCUMENT_KEYS
        assert set(document["config"]) == LLM_CONFIG_KEYS
        text = json.dumps(document)
        for hidden in (
            str(template.id),
            str(version.id),
            str(template.organization_id),
            str(template.workspace_id),
            str(user.id),
            user.email,
            "sk-hidden-value",
            "hidden-credential",
            "kb-hidden-id",
        ):
            assert hidden not in text

    def test_export_of_another_organizations_template_is_not_found(self, auth_client):
        other_org = Organization.objects.create(name="Other Organization")
        foreign = EvalTemplate.no_workspace_objects.create(
            name="foreign-judge",
            organization=other_org,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={"rule_prompt": "Is {{response}} fine?"},
        )

        response = auth_client.get(_export_url(foreign.id))

        assert response.status_code == 404

    def test_export_refuses_a_template_it_could_not_import_back(self, auth_client):
        template_id = _create(
            auth_client,
            name="row-judge",
            instructions="Judge the whole row.",
            messages=None,
            output_type="pass_fail",
            choice_scores=None,
            data_injection={"full_row": True},
        )

        response = auth_client.get(_export_url(template_id))

        assert response.status_code == 400


@pytest.mark.django_db
class TestEvaluatorImport:
    def test_round_trip_creates_a_new_template_with_equal_config(self, auth_client):
        source_id = _create(auth_client)
        document = _export(auth_client, source_id)
        EvalTemplate.objects.filter(id=source_id).update(deleted=True)

        response = _import(auth_client, document)

        assert response.status_code == 200, response.data
        new_id = response.data["result"]["id"]
        assert new_id != source_id
        assert response.data["result"]["name"] == "relevance-judge"
        assert response.data["result"]["version"] == "V1"
        imported = EvalTemplate.objects.get(id=new_id)
        assert EvalTemplateVersion.objects.filter(eval_template=imported).count() == 1
        assert _export(auth_client, new_id) == document
        assert str(source_id) not in json.dumps(imported.config)

    def test_name_collision_appends_a_deterministic_suffix(self, auth_client):
        source_id = _create(auth_client)
        document = _export(auth_client, source_id)

        first = _import(auth_client, document)
        second = _import(auth_client, document)

        assert first.status_code == 200, first.data
        assert second.status_code == 200, second.data
        assert first.data["result"]["name"] == "relevance-judge-imported"
        assert second.data["result"]["name"] == "relevance-judge-imported-2"
        source = EvalTemplate.objects.get(id=source_id)
        assert source.name == "relevance-judge"
        assert source.config == _source_config_after(source)

    def test_unknown_top_level_field_is_rejected(self, auth_client):
        document = _export(auth_client, _create(auth_client))
        document["id"] = "00000000-0000-0000-0000-000000000000"

        response = _import(auth_client, document)

        assert response.status_code == 400
        assert EvalTemplate.objects.filter(deleted=False).count() == 1

    def test_unknown_config_field_is_rejected(self, auth_client):
        document = _export(auth_client, _create(auth_client))
        document["config"]["api_key"] = "sk-anything"

        response = _import(auth_client, document)

        assert response.status_code == 400
        assert EvalTemplate.objects.filter(deleted=False).count() == 1

    @pytest.mark.parametrize(
        "fmt", ["futureagi-evaluator/2", "futureagi-evaluator", "", None]
    )
    def test_wrong_format_is_rejected(self, auth_client, fmt):
        document = _export(auth_client, _create(auth_client))
        document["format"] = fmt

        response = _import(auth_client, document)

        assert response.status_code == 400
        assert EvalTemplate.objects.filter(deleted=False).count() == 1

    @pytest.mark.parametrize("kind", [["llm"], {"llm": 1}, 1])
    def test_non_text_kind_is_rejected(self, auth_client, kind):
        document = _export(auth_client, _create(auth_client))
        document["kind"] = kind

        response = _import(auth_client, document)

        assert response.status_code == 400
        assert EvalTemplate.objects.filter(deleted=False).count() == 1

    def test_import_runs_the_create_validation(self, auth_client):
        document = _export(auth_client, _create(auth_client))
        document["config"]["choice_scores"] = {"yes": 2.0, "no": 0.0}

        response = _import(auth_client, document)

        assert response.status_code == 400
        assert EvalTemplate.objects.filter(deleted=False).count() == 1


def _source_config_after(source):
    """The source keeps the config it was created with."""
    version = EvalTemplateVersion.objects.get_default(source)
    return version.config_snapshot
