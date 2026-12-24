from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    SAVE_ADDED_MODEL_KEY,
    counts_as_differing,
    differing_graded_fields,
)
from model_hub.services.eval_version_pinning import _dedup_json, maybe_pin_new_version
from model_hub.views.separate_evals import _COMPOSITE_SINGLE_UPDATE_REFUSAL

pytestmark = pytest.mark.django_db

_CREATE_V2_URL = "/model-hub/eval-templates/create-v2/"
_LEGACY_UPDATE_URL = "/model-hub/update-eval-template/"


def _update_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/update/"


def _versions_create_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/create/"


def _live_versions(template_id):
    return list(
        EvalTemplateVersion.objects.filter(
            eval_template_id=template_id, deleted=False
        ).order_by("version_number")
    )


def _flagged_defaults(template_id):
    return list(
        EvalTemplateVersion.objects.filter(
            eval_template_id=template_id, is_default=True, deleted=False
        )
    )


def _published_payload(eval_type="llm", **overrides):
    payload = {
        "name": f"pub-{eval_type}-eval",
        "eval_type": eval_type,
        "model": "turing_large",
        "output_type": "pass_fail",
        "is_draft": False,
    }
    if eval_type == "code":
        payload["instructions"] = ""
        payload["code"] = "def evaluate(row):\n    return 1.0"
        payload["code_language"] = "python"
    elif eval_type == "agent":
        payload["instructions"] = "Judge {{response}} for accuracy."
        payload["mode"] = "auto"
    else:
        payload["instructions"] = "Evaluate {{response}} strictly."
        payload["messages"] = [
            {"role": "system", "content": "You are an evaluator."},
            {"role": "user", "content": "{{response}}"},
        ]
    payload.update(overrides)
    return payload


def _draft_payload(eval_type="llm", **overrides):
    payload = {
        "name": f"draft-{eval_type}-eval",
        "eval_type": eval_type,
        "instructions": "Initial draft {{response}}",
        "model": "turing_large",
        "output_type": "pass_fail",
        "is_draft": True,
    }
    payload.update(overrides)
    return payload


def _create_template(auth_client, payload):
    response = auth_client.post(_CREATE_V2_URL, payload, format="json")
    assert response.status_code == 200, response.data
    return response.data["result"]["id"]


class TestUpdateSavesVersion:
    """Failing-first tests for saving a version on non-draft graded updates."""

    def test_non_draft_graded_update_saves_new_default_version_for_llm(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        initial_versions = _live_versions(template_id)
        assert len(initial_versions) == 1
        v1 = initial_versions[0]

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "Evaluate {{response}} for factual grounding.",
                "model": "gpt-4o",
                "output_type": "deterministic",
                "choice_scores": {"Exact": 1.0, "Partial": 0.5, "Wrong": 0.0},
                "multi_choice": True,
                "pass_threshold": 0.75,
                "error_localizer_enabled": True,
                "template_format": "jinja",
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        v1_after, v2 = versions
        assert v1_after.id == v1.id
        assert v1_after.is_default is False
        assert v2.version_number == 2
        assert v2.is_default is True

        flagged = _flagged_defaults(template_id)
        assert [v.id for v in flagged] == [v2.id]

        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert EvalTemplateVersion.objects.get_default(fresh_row).id == v2.id
        assert differing_graded_fields(fresh_row, v2) == []

    @pytest.mark.parametrize(
        "eval_type,update_payload",
        [
            (
                "code",
                {
                    "code": "def evaluate(row):\n    return 0.0",
                    "code_language": "python",
                },
            ),
            (
                "agent",
                {
                    "instructions": "Audit {{response}} step by step.",
                    "mode": "quick",
                },
            ),
        ],
    )
    def test_non_draft_graded_update_saves_new_default_version_for_code_and_agent(
        self, auth_client, eval_type, update_payload
    ):
        template_id = _create_template(auth_client, _published_payload(eval_type))
        v1 = _live_versions(template_id)[0]

        response = auth_client.put(
            _update_url(template_id),
            update_payload,
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        assert versions[0].is_default is False
        v2 = versions[1]
        assert v2.is_default is True
        assert [v.id for v in _flagged_defaults(template_id)] == [v2.id]

        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert differing_graded_fields(fresh_row, v2) == []

    def test_non_draft_cross_type_eval_type_update_saves_new_default_version(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))

        response = auth_client.put(
            _update_url(template_id),
            {
                "eval_type": "code",
                "code": "def evaluate(row):\n    return True",
                "code_language": "python",
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        v2 = versions[1]
        assert v2.is_default is True
        assert [v.id for v in _flagged_defaults(template_id)] == [v2.id]

        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.eval_type == "code"
        assert differing_graded_fields(fresh_row, v2) == []

    def test_non_draft_explicit_is_draft_false_saves_version(self, auth_client):
        template_id = _create_template(auth_client, _published_payload("llm"))

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "Updated with explicit false {{response}}",
                "is_draft": False,
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        v2 = versions[1]
        assert v2.is_default is True
        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert differing_graded_fields(fresh_row, v2) == []

    def test_draft_marked_update_writes_row_only_and_keeps_default_version(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        v1 = _live_versions(template_id)[0]

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "Working copy draft {{response}}",
                "model": "gpt-4o",
                "pass_threshold": 0.9,
                "is_draft": True,
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert [v.id for v in versions] == [v1.id]
        assert versions[0].is_default is True

        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.criteria == "Working copy draft {{response}}"
        assert fresh_row.model == "gpt-4o"
        assert fresh_row.pass_threshold == 0.9
        assert counts_as_differing(differing_graded_fields(fresh_row, versions[0]))

    @pytest.mark.parametrize("start_as_draft", [True, False])
    def test_draft_and_publish_together_rejected_without_mutation(
        self, auth_client, start_as_draft
    ):
        payload = _draft_payload("llm") if start_as_draft else _published_payload("llm")
        template_id = _create_template(auth_client, payload)
        before_row = EvalTemplate.objects.get(id=template_id)
        before_versions = [v.id for v in _live_versions(template_id)]

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "Should never persist {{response}}",
                "is_draft": True,
                "publish": True,
            },
            format="json",
        )
        assert response.status_code == 400
        body_text = str(response.data).lower()
        assert "is_draft" in body_text
        assert "publish" in body_text

        after_row = EvalTemplate.objects.get(id=template_id)
        assert after_row.criteria == before_row.criteria
        assert after_row.visible_ui == before_row.visible_ui
        assert [v.id for v in _live_versions(template_id)] == before_versions

    def test_non_draft_update_after_prior_draft_publishes_working_copy(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        draft_resp = auth_client.put(
            _update_url(template_id),
            {"instructions": "Drafted criteria {{response}}", "is_draft": True},
            format="json",
        )
        assert draft_resp.status_code == 200, draft_resp.data
        assert len(_live_versions(template_id)) == 1

        # Re-sending the same graded value without is_draft aligns the default
        # version with the working copy even though the row column itself is
        # already equal to the incoming value.
        publish_resp = auth_client.put(
            _update_url(template_id),
            {"instructions": "Drafted criteria {{response}}"},
            format="json",
        )
        assert publish_resp.status_code == 200, publish_resp.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        v2 = versions[1]
        assert v2.is_default is True
        assert v2.criteria == "Drafted criteria {{response}}"
        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert differing_graded_fields(fresh_row, v2) == []

    def test_non_draft_non_graded_update_does_not_publish_prior_draft_changes(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        v1 = _live_versions(template_id)[0]

        draft_resp = auth_client.put(
            _update_url(template_id),
            {"instructions": "Unpublished draft {{response}}", "is_draft": True},
            format="json",
        )
        assert draft_resp.status_code == 200, draft_resp.data

        meta_resp = auth_client.put(
            _update_url(template_id),
            {"description": "Updated description only"},
            format="json",
        )
        assert meta_resp.status_code == 200, meta_resp.data

        versions = _live_versions(template_id)
        assert [v.id for v in versions] == [v1.id]
        assert versions[0].is_default is True

        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.description == "Updated description only"
        assert fresh_row.criteria == "Unpublished draft {{response}}"

    def test_version_failure_rolls_back_row_update(self, auth_client):
        template_id = _create_template(auth_client, _published_payload("llm"))
        before_row = EvalTemplate.objects.get(id=template_id)
        v1 = _live_versions(template_id)[0]

        with patch.object(
            EvalTemplateVersion.objects,
            "create_version",
            side_effect=RuntimeError("simulated version write failure"),
        ):
            response = auth_client.put(
                _update_url(template_id),
                {"instructions": "Must roll back {{response}}"},
                format="json",
            )

        assert response.status_code == 400
        after_row = EvalTemplate.objects.get(id=template_id)
        assert after_row.criteria == before_row.criteria
        assert after_row.config == before_row.config
        versions = _live_versions(template_id)
        assert [v.id for v in versions] == [v1.id]
        assert versions[0].is_default is True

    def test_first_publish_version_failure_rolls_back_visible_ui(self, auth_client):
        template_id = _create_template(auth_client, _draft_payload("llm"))
        before_row = EvalTemplate.objects.get(id=template_id)
        assert before_row.visible_ui is False

        with patch.object(
            EvalTemplateVersion.objects,
            "create_version",
            side_effect=RuntimeError("simulated V1 write failure"),
        ):
            response = auth_client.put(
                _update_url(template_id),
                {
                    "instructions": "Must roll back publish {{response}}",
                    "publish": True,
                },
                format="json",
            )

        assert response.status_code == 400
        after_row = EvalTemplate.objects.get(id=template_id)
        assert after_row.visible_ui is False
        assert after_row.criteria == before_row.criteria
        assert _live_versions(template_id) == []

    def test_clearing_choice_scores_on_deterministic_eval_saves_version(
        self, auth_client
    ):
        template_id = _create_template(
            auth_client,
            _published_payload(
                "llm",
                output_type="deterministic",
                choice_scores={"Good": 1.0, "Bad": 0.0},
            ),
        )
        assert len(_live_versions(template_id)) == 1

        response = auth_client.put(
            _update_url(template_id),
            {"output_type": "pass_fail", "choice_scores": None},
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        v2 = versions[1]
        assert v2.is_default is True
        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.choice_scores is None
        assert differing_graded_fields(fresh_row, v2) == []

    def test_non_draft_update_copies_row_without_adding_config_model_key(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="no-config-model-update-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail", "template_format": "mustache"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail", "template_format": "mustache"},
            criteria="Check {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"instructions": "Updated {{response}} without model"},
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template.id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        assert versions[0].is_default is False
        v2 = versions[1]
        assert v2.is_default is True

        fresh_row = EvalTemplate.objects.get(id=template.id)
        assert "model" not in (fresh_row.config or {})
        assert "model" not in (v2.config_snapshot or {})
        assert v2.model == "turing_large"
        assert differing_graded_fields(fresh_row, v2) == []

    def test_is_draft_null_rejected_by_field_validation(self, auth_client):
        template_id = _create_template(auth_client, _published_payload("llm"))

        response = auth_client.put(
            _update_url(template_id),
            {"instructions": "Null flag {{response}}", "is_draft": None},
            format="json",
        )
        assert response.status_code == 400
        assert "null" in str(response.data).lower()
        assert len(_live_versions(template_id)) == 1

    def test_non_draft_update_locks_row_before_reading_and_mutating(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="update-lock-order-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={
                "output": "Pass/Fail",
                "template_format": "mustache",
                "pass_threshold": 0.5,
            },
            eval_tags=["llm"],
            criteria="C1 {{response}}",
            model="turing_large",
            pass_threshold=0.5,
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        saw_for_update_before_jev = []

        with CaptureQueriesContext(connection) as ctx:
            from model_hub.utils import jev_templates

            real_validate = jev_templates.validate_jev_template_save

            def _spy_validate(*args, **kwargs):
                saw_for_update_before_jev.append(
                    any(
                        "model_hub_evaltemplate" in q["sql"].lower()
                        and "for update" in q["sql"].lower()
                        for q in ctx.captured_queries
                    )
                )
                return real_validate(*args, **kwargs)

            with patch(
                "model_hub.utils.jev_templates.validate_jev_template_save",
                side_effect=_spy_validate,
            ):
                response = auth_client.put(
                    _update_url(template.id),
                    {"pass_threshold": 0.8},
                    format="json",
                )

        assert response.status_code == 200, response.data
        assert saw_for_update_before_jev == [True]

    def test_non_draft_update_reads_fresh_post_lock_state_instead_of_stale_row(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="update-fresh-post-lock-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={
                "output": "Pass/Fail",
                "template_format": "mustache",
                "pass_threshold": 0.5,
                "rule_prompt": "C1 {{response}}",
            },
            eval_tags=["llm"],
            criteria="C1 {{response}}",
            model="turing_large",
            pass_threshold=0.5,
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        # Simulate a concurrent Save committing C2 right before the update
        # acquires the row lock. If the update reads the row before locking,
        # its config write overwrites C2 and builds V2 from stale C1.
        real_select_for_update = EvalTemplate.no_workspace_objects.select_for_update
        injected = {"done": False}

        def _commit_before_lock(*args, **kwargs):
            if not injected["done"]:
                injected["done"] = True
                EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
                    criteria="C2 {{response}}",
                    config={
                        "output": "Pass/Fail",
                        "template_format": "mustache",
                        "pass_threshold": 0.5,
                        "rule_prompt": "C2 {{response}}",
                    },
                )
            return real_select_for_update(*args, **kwargs)

        with patch.object(
            EvalTemplate.no_workspace_objects,
            "select_for_update",
            side_effect=_commit_before_lock,
        ):
            response = auth_client.put(
                _update_url(template.id),
                {"pass_threshold": 0.8},
                format="json",
            )

        assert response.status_code == 200, response.data
        assert injected["done"] is True

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        versions = _live_versions(template.id)
        assert len(versions) == 2
        v2 = versions[1]
        assert v2.is_default is True
        assert fresh_row.criteria == "C2 {{response}}"
        assert fresh_row.config["rule_prompt"] == "C2 {{response}}"
        assert fresh_row.pass_threshold == 0.8
        assert v2.criteria == "C2 {{response}}"
        assert v2.config_snapshot["rule_prompt"] == "C2 {{response}}"
        assert v2.pass_threshold == 0.8
        assert differing_graded_fields(fresh_row, v2) == []


class TestLegacyUpdateSavesVersion:
    """Failing-first tests for POST /model-hub/update-eval-template/."""

    def test_legacy_update_graded_fields_saves_new_default_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-versioned-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={
                "output": "choices",
                "choices_map": {"yes": "pass", "no": "fail"},
                "multi_choice": False,
            },
            eval_tags=["llm"],
            criteria="V1 {{response}}",
            model="turing_large",
            choices=["yes", "no"],
            multi_choice=False,
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        # 1. Criteria + choices_map + multi_choice without model: saves V2 and
        # does not add config["model"] when absent from the row.
        resp1 = auth_client.post(
            _LEGACY_UPDATE_URL,
            {
                "eval_template_id": str(template.id),
                "criteria": "V2 {{response}}",
                "choices_map": {"exact": "pass", "partial": "neutral", "bad": "fail"},
                "multi_choice": True,
            },
            format="json",
        )
        assert resp1.status_code == 200, resp1.data

        versions = _live_versions(template.id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        assert versions[0].is_default is False
        v2 = versions[1]
        assert v2.is_default is True
        assert [v.id for v in _flagged_defaults(template.id)] == [v2.id]

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert "model" not in (fresh_row.config or {})
        assert "model" not in (v2.config_snapshot or {})
        assert v2.criteria == "V2 {{response}}"
        assert v2.choices == ["exact", "partial", "bad"]
        assert v2.multi_choice is True
        assert differing_graded_fields(fresh_row, v2) == []

        # 2. Model change saves V3.
        resp2 = auth_client.post(
            _LEGACY_UPDATE_URL,
            {
                "eval_template_id": str(template.id),
                "model": "gpt-4o",
            },
            format="json",
        )
        assert resp2.status_code == 200, resp2.data

        versions = _live_versions(template.id)
        assert len(versions) == 3
        v3 = versions[2]
        assert v3.is_default is True
        assert [v.id for v in _flagged_defaults(template.id)] == [v3.id]
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.model == "gpt-4o"
        assert differing_graded_fields(fresh_row, v3) == []

        # 3. Function-eval config change saves V4.
        resp3 = auth_client.post(
            _LEGACY_UPDATE_URL,
            {
                "eval_template_id": str(template.id),
                "function_eval": True,
                "config": {"config": {"code": "return 1"}},
            },
            format="json",
        )
        assert resp3.status_code == 200, resp3.data

        versions = _live_versions(template.id)
        assert len(versions) == 4
        v4 = versions[3]
        assert v4.is_default is True
        assert [v.id for v in _flagged_defaults(template.id)] == [v4.id]
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.config["function_eval"] is True
        assert fresh_row.config["config"] == {"code": "return 1"}
        assert differing_graded_fields(fresh_row, v4) == []

    def test_legacy_update_version_failure_rolls_back_row_write(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-rollback-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Original {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        with patch.object(
            EvalTemplateVersion.objects,
            "create_version",
            side_effect=RuntimeError("simulated legacy version failure"),
        ):
            response = auth_client.post(
                _LEGACY_UPDATE_URL,
                {
                    "eval_template_id": str(template.id),
                    "criteria": "Must roll back {{response}}",
                },
                format="json",
            )

        assert response.status_code == 400
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Original {{response}}"
        versions = _live_versions(template.id)
        assert [v.id for v in versions] == [v1.id]
        assert versions[0].is_default is True

    def test_legacy_update_locks_row_before_reading_and_mutating(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-lock-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "choices", "multi_choice": False},
            eval_tags=["llm"],
            criteria="C1 {{response}}",
            model="turing_large",
            multi_choice=False,
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        real_select_for_update = EvalTemplate.no_workspace_objects.select_for_update
        injected = {"done": False}

        def _commit_before_lock(*args, **kwargs):
            if not injected["done"]:
                injected["done"] = True
                EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
                    criteria="C2 {{response}}",
                )
            return real_select_for_update(*args, **kwargs)

        with CaptureQueriesContext(connection) as ctx:
            with patch.object(
                EvalTemplate.no_workspace_objects,
                "select_for_update",
                side_effect=_commit_before_lock,
            ):
                response = auth_client.post(
                    _LEGACY_UPDATE_URL,
                    {
                        "eval_template_id": str(template.id),
                        "multi_choice": True,
                    },
                    format="json",
                )

        assert response.status_code == 200, response.data
        assert injected["done"] is True
        assert any(
            "model_hub_evaltemplate" in q["sql"].lower()
            and "for update" in q["sql"].lower()
            for q in ctx.captured_queries
        )

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        versions = _live_versions(template.id)
        assert len(versions) == 2
        v2 = versions[1]
        assert v2.is_default is True
        assert fresh_row.criteria == "C2 {{response}}"
        assert fresh_row.multi_choice is True
        assert v2.criteria == "C2 {{response}}"
        assert v2.multi_choice is True
        assert differing_graded_fields(fresh_row, v2) == []


class TestNoEditLeavesRowUnchanged:
    """Failing-first tests proving updates with no edit leave graded row fields untouched."""

    def test_description_only_update_on_row_without_template_format_leaves_config_unchanged(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="no-template-format-desc-only",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail"},
            criteria="Check {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"description": "Updated description only"},
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.description == "Updated description only"
        assert "template_format" not in (fresh_row.config or {})
        assert fresh_row.config == {"output": "Pass/Fail"}
        assert differing_graded_fields(fresh_row, v1) == []
        assert counts_as_differing(differing_graded_fields(fresh_row, v1)) is False
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_same_instructions_preserves_stored_required_keys_in_both_orders(
        self, auth_client, organization, workspace, user
    ):
        for idx, stored_order in enumerate((["alpha", "beta"], ["beta", "alpha"])):
            original_config = {
                "output": "Pass/Fail",
                "template_format": "mustache",
                "rule_prompt": "Compare {{alpha}} with {{beta}}",
                "required_keys": list(stored_order),
            }
            template = EvalTemplate.no_workspace_objects.create(
                name=f"req-keys-order-{idx}",
                organization=organization,
                workspace=workspace,
                owner=OwnerChoices.USER.value,
                config=dict(original_config),
                eval_tags=["llm"],
                criteria="Compare {{alpha}} with {{beta}}",
                model="turing_large",
                visible_ui=True,
            )
            v1 = EvalTemplateVersion.objects.create_version(
                eval_template=template,
                config_snapshot=dict(original_config),
                criteria=template.criteria,
                model=template.model,
                user=user,
                organization=organization,
                workspace=workspace,
                make_default=True,
            )

            response = auth_client.put(
                _update_url(template.id),
                {"instructions": "Compare {{alpha}} with {{beta}}"},
                format="json",
            )
            assert response.status_code == 200, response.data

            fresh_row = EvalTemplate.all_objects.get(id=template.id)
            assert fresh_row.config["required_keys"] == stored_order
            assert fresh_row.config == original_config
            assert differing_graded_fields(fresh_row, v1) == []
            assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_same_instructions_with_no_vars_and_absent_required_keys_leaves_config_unchanged(
        self, auth_client, organization, workspace, user
    ):
        original_config = {
            "output": "Pass/Fail",
            "template_format": "mustache",
            "rule_prompt": "Plain rubric without variables",
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="req-keys-absent-empty",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(original_config),
            eval_tags=["llm"],
            criteria="Plain rubric without variables",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(original_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"instructions": "Plain rubric without variables"},
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert "required_keys" not in fresh_row.config
        assert fresh_row.config == original_config
        assert differing_graded_fields(fresh_row, v1) == []
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    @pytest.mark.parametrize(
        "case_name,initial_model,extra_config",
        [
            ("jev-model", "decision/openrouter/typesafe/jev-1.14", {}),
            ("jev-mapping", "", {"jev_mapping": {"revision": "jev-map-v1"}}),
        ],
    )
    def test_metadata_update_on_code_eval_with_jev_state_locks_before_repair(
        self,
        auth_client,
        organization,
        workspace,
        case_name,
        initial_model,
        extra_config,
    ):
        initial_config = {
            "eval_type_id": "CustomCodeEval",
            "code": "def evaluate(x): return 1",
            "output": "Pass/Fail",
            **extra_config,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name=f"code-jev-lock-{case_name}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            config=dict(initial_config),
            eval_tags=["code"],
            criteria="def evaluate(x): return 1",
            model=initial_model,
            visible_ui=True,
        )

        real_select_for_update = EvalTemplate.no_workspace_objects.select_for_update
        injected = {"done": False}

        def _commit_before_lock(*args, **kwargs):
            if not injected["done"]:
                injected["done"] = True
                EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
                    config={
                        **initial_config,
                        "code": "def evaluate(x): return 2",
                    }
                )
            return real_select_for_update(*args, **kwargs)

        with CaptureQueriesContext(connection) as ctx:
            with patch.object(
                EvalTemplate.no_workspace_objects,
                "select_for_update",
                side_effect=_commit_before_lock,
            ):
                response = auth_client.put(
                    _update_url(template.id),
                    {"description": "Metadata rename on code eval"},
                    format="json",
                )

        assert response.status_code == 200, response.data
        assert injected["done"] is True
        assert any(
            "model_hub_evaltemplate" in q["sql"].lower()
            and "for update" in q["sql"].lower()
            for q in ctx.captured_queries
        )

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.description == "Metadata rename on code eval"
        assert fresh_row.model in (None, "")
        assert "jev_mapping" not in (fresh_row.config or {})
        assert fresh_row.config["code"] == "def evaluate(x): return 2"

    def test_noop_update_stating_existing_values_on_legacy_row_saves_no_version(
        self, auth_client, organization, workspace, user
    ):
        original_config = {
            "output": "Pass/Fail",
            "rule_prompt": "Check {{alpha}} and {{beta}}",
            "required_keys": ["beta", "alpha"],
            "pass_threshold": 0.5,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="noop-legacy-existing-values",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(original_config),
            eval_tags=["llm"],
            criteria="Check {{alpha}} and {{beta}}",
            model="turing_large",
            pass_threshold=0.5,
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(original_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {
                "instructions": "Check {{alpha}} and {{beta}}",
                "model": "turing_large",
                "pass_threshold": 0.5,
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert [v.id for v in _live_versions(template.id)] == [v1.id]
        assert fresh_row.config == original_config
        assert "template_format" not in fresh_row.config
        assert "model" not in fresh_row.config
        assert differing_graded_fields(fresh_row, v1) == []

    def test_resent_instructions_without_rule_prompt_adds_it_once_then_is_noop(
        self, auth_client, organization, workspace, user
    ):
        original_config = {
            "output": "Pass/Fail",
            "template_format": "mustache",
            "required_keys": ["response"],
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="missing-rule-prompt-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(original_config),
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(original_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        first = auth_client.put(
            _update_url(template.id),
            {"instructions": "Check {{response}}"},
            format="json",
        )
        assert first.status_code == 200, first.data

        fresh_after_first = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_after_first.config["rule_prompt"] == "Check {{response}}"
        versions_after_first = _live_versions(template.id)
        assert len(versions_after_first) == 2
        v2 = versions_after_first[1]
        assert versions_after_first[0].id == v1.id
        assert v2.is_default is True
        assert v2.config_snapshot["rule_prompt"] == "Check {{response}}"
        assert differing_graded_fields(fresh_after_first, v2) == []

        second = auth_client.put(
            _update_url(template.id),
            {"instructions": "Check {{response}}"},
            format="json",
        )
        assert second.status_code == 200, second.data

        fresh_after_second = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_after_second.config == fresh_after_first.config
        assert [v.id for v in _live_versions(template.id)] == [v1.id, v2.id]

    @pytest.mark.parametrize(
        "case_name,initial_model,extra_config",
        [
            ("jev-model", "decision/openrouter/typesafe/jev-1.14", {}),
            ("jev-mapping", "", {"jev_mapping": {"revision": "jev-map-v1"}}),
        ],
    )
    def test_name_only_update_on_dirty_code_eval_repairs_row_and_saves_no_version(
        self,
        auth_client,
        organization,
        workspace,
        user,
        case_name,
        initial_model,
        extra_config,
    ):
        initial_config = {
            "eval_type_id": "CustomCodeEval",
            "code": "def evaluate(x): return 1",
            "output": "Pass/Fail",
            **extra_config,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name=f"dirty-code-name-only-{case_name}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            config=dict(initial_config),
            eval_tags=["code"],
            criteria="def evaluate(x): return 1",
            model=initial_model,
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(initial_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        new_name = f"repaired-code-name-only-{case_name}"
        response = auth_client.put(
            _update_url(template.id),
            {"name": new_name},
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.name == new_name
        assert fresh_row.model in (None, "")
        assert "model" not in (fresh_row.config or {})
        assert "jev_mapping" not in (fresh_row.config or {})
        assert [v.id for v in _live_versions(template.id)] == [v1.id]


class TestBlankInstructionsWithMessages:
    """Failing-first tests for blank instructions paired with prompt messages."""

    def test_update_blank_instructions_with_user_turn_prompt_rebuilds_required_keys(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        v1 = _live_versions(template_id)[0]
        messages = [
            {"role": "system", "content": ""},
            {"role": "user", "content": "Grade {{answer}}"},
        ]

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "",
                "messages": messages,
                "template_format": "mustache",
                "is_draft": True,
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template_id)
        assert fresh_row.criteria == ""
        assert fresh_row.config["rule_prompt"] == ""
        assert fresh_row.config["messages"] == messages
        assert fresh_row.config["required_keys"] == ["answer"]
        assert [v.id for v in _live_versions(template_id)] == [v1.id]

    def test_update_blank_instructions_with_user_turn_prompt_non_draft_saves_version(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        v1 = _live_versions(template_id)[0]
        messages = [
            {"role": "system", "content": ""},
            {"role": "user", "content": "Grade {{answer}}"},
        ]

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "",
                "messages": messages,
                "template_format": "mustache",
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template_id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        assert versions[0].is_default is False
        v2 = versions[1]
        assert v2.is_default is True
        fresh_row = EvalTemplate.all_objects.get(id=template_id)
        assert fresh_row.config["required_keys"] == ["answer"]
        assert v2.config_snapshot["required_keys"] == ["answer"]
        assert differing_graded_fields(fresh_row, v2) == []

    @pytest.mark.parametrize(
        "case_name,stored_messages,request_extra",
        [
            (
                "blank-system-message",
                [{"role": "system", "content": "Old {{response}}"}],
                {"messages": [{"role": "system", "content": "   "}]},
            ),
            (
                "empty-messages-list",
                [{"role": "user", "content": "Old {{response}}"}],
                {"messages": []},
            ),
            (
                "omitted-messages-empty-stored",
                [],
                {},
            ),
        ],
    )
    def test_update_blank_instructions_with_no_non_empty_prompt_returns_400(
        self,
        auth_client,
        organization,
        workspace,
        user,
        case_name,
        stored_messages,
        request_extra,
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"blank-prompt-400-{case_name}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "output": "Pass/Fail",
                "eval_type_id": "CustomPromptEvaluator",
                "rule_prompt": "Old {{response}}",
                "messages": stored_messages,
                "required_keys": ["response"],
            },
            eval_tags=["llm"],
            criteria="Old {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"instructions": "", "is_draft": True, **request_extra},
            format="json",
        )
        assert response.status_code == 400
        assert "non-empty message prompt" in str(response.data).lower()

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Old {{response}}"
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_update_explicit_empty_messages_does_not_fall_back_to_stored_messages(
        self, auth_client
    ):
        template_id = _create_template(
            auth_client,
            _published_payload(
                "llm",
                instructions="Check {{old_sys}}",
                messages=[
                    {"role": "system", "content": "Check {{old_sys}}"},
                    {"role": "user", "content": "Inspect {{old_user}}"},
                ],
            ),
        )

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "Check {{new_var}}",
                "messages": [],
                "is_draft": True,
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template_id)
        assert fresh_row.config["messages"] == []
        assert fresh_row.config["required_keys"] == ["new_var"]

    def test_update_clearing_stored_messages_drops_old_message_var_from_required_keys(
        self, auth_client, organization, workspace, user
    ):
        original_config = {
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "template_format": "mustache",
            "rule_prompt": "",
            "messages": [{"role": "user", "content": "Check {{x}}"}],
            "required_keys": ["x"],
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="clear-stored-messages-vars",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(original_config),
            eval_tags=["llm"],
            criteria="",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(original_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {
                "instructions": "Grade {{y}}",
                "messages": [],
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.config["messages"] == []
        assert "x" not in fresh_row.config["required_keys"]
        assert fresh_row.config["required_keys"] == ["y"]

        versions = _live_versions(template.id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        v2 = versions[1]
        assert v2.is_default is True
        assert v2.config_snapshot["messages"] == []
        assert "x" not in v2.config_snapshot["required_keys"]
        assert v2.config_snapshot["required_keys"] == ["y"]
        assert differing_graded_fields(fresh_row, v2) == []

    def test_update_code_eval_allows_blank_instructions(self, auth_client):
        template_id = _create_template(auth_client, _published_payload("code"))

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": "",
                "code": "def evaluate(row):\n    return 0.5",
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template_id)
        assert fresh_row.criteria == "def evaluate(row):\n    return 0.5"
        versions = _live_versions(template_id)
        assert len(versions) == 2
        assert versions[1].is_default is True
        assert differing_graded_fields(fresh_row, versions[1]) == []

    @pytest.mark.parametrize(
        "eval_type_id",
        ["CustomPromptEvaluator", "DeterministicEvaluator"],
    )
    def test_name_only_update_on_blank_stored_prompt_returns_200(
        self, auth_client, organization, workspace, user, eval_type_id
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"blank-stored-name-only-{eval_type_id.lower()}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "output": "Pass/Fail",
                "eval_type_id": eval_type_id,
                "rule_prompt": "",
                "messages": [],
            },
            eval_tags=["llm"],
            criteria="",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        new_name = f"renamed-blank-stored-{eval_type_id.lower()}"
        response = auth_client.put(
            _update_url(template.id),
            {"name": new_name},
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.name == new_name
        assert fresh_row.criteria == ""
        assert fresh_row.config["rule_prompt"] == ""
        assert fresh_row.config["messages"] == []
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    @pytest.mark.parametrize(
        "case_name,instructions_value,is_draft",
        [
            ("empty-draft", "", True),
            ("whitespace-non-draft", "   ", False),
        ],
    )
    def test_update_deterministic_evaluator_rejects_blank_instructions_even_with_messages(
        self,
        auth_client,
        organization,
        workspace,
        user,
        case_name,
        instructions_value,
        is_draft,
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"det-blank-prompt-{case_name}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "output": "Pass/Fail",
                "eval_type_id": "DeterministicEvaluator",
                "rule_prompt": "Original {{response}}",
                "messages": [],
                "required_keys": ["response"],
            },
            eval_tags=["llm"],
            criteria="Original {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        payload = {
            "instructions": instructions_value,
            "messages": [
                {"role": "system", "content": ""},
                {"role": "user", "content": "Grade {{answer}}"},
            ],
            "template_format": "mustache",
        }
        if is_draft:
            payload["is_draft"] = True

        response = auth_client.put(
            _update_url(template.id),
            payload,
            format="json",
        )
        assert response.status_code == 400
        assert (
            "Evaluation criteria (rule_prompt) are required. Add grading instructions."
            in str(response.data)
        )

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Original {{response}}"
        assert fresh_row.config["rule_prompt"] == "Original {{response}}"
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_update_deterministic_evaluator_switching_to_llm_allows_blank_instructions_with_messages(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="det-switch-to-llm-blank",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "output": "Pass/Fail",
                "eval_type_id": "DeterministicEvaluator",
                "rule_prompt": "Original {{response}}",
                "messages": [],
                "required_keys": ["response"],
            },
            eval_tags=["llm"],
            criteria="Original {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {
                "eval_type": "llm",
                "instructions": "",
                "messages": [
                    {"role": "system", "content": ""},
                    {"role": "user", "content": "Grade {{answer}}"},
                ],
                "is_draft": True,
            },
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.config["eval_type_id"] == "CustomPromptEvaluator"
        assert fresh_row.config["required_keys"] == ["answer"]


class TestSaveAlignsRow:
    """Failing-first tests for Save applying the new version onto the row."""

    def test_save_empty_body_on_row_without_config_model_aligns_row(
        self, auth_client, organization, workspace
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="save-empty-body-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            description="Keep description",
            visible_ui=True,
        )

        response = auth_client.post(
            _versions_create_url(template.id), {}, format="json"
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template.id)
        assert len(versions) == 1
        v1 = versions[0]
        assert v1.is_default is True
        assert [v.id for v in _flagged_defaults(template.id)] == [v1.id]

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.config["model"] == "turing_large"
        assert differing_graded_fields(fresh_row, v1) == []
        assert fresh_row.name == "save-empty-body-eval"
        assert fresh_row.description == "Keep description"
        assert fresh_row.owner == OwnerChoices.USER.value
        assert fresh_row.eval_tags == ["llm"]

    def test_save_body_criteria_and_model_land_on_row(
        self, auth_client, organization, workspace
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="save-body-overrides-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm", "keep-tag"],
            criteria="Old instructions {{response}}",
            model="turing_large",
            description="Unchanged description",
            visible_ui=True,
        )

        response = auth_client.post(
            _versions_create_url(template.id),
            {"criteria": "New instructions {{response}}", "model": "gpt-4o"},
            format="json",
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template.id)
        assert len(versions) == 1
        v1 = versions[0]
        assert v1.is_default is True
        assert [v.id for v in _flagged_defaults(template.id)] == [v1.id]

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "New instructions {{response}}"
        assert fresh_row.model == "gpt-4o"
        assert fresh_row.config["model"] == "gpt-4o"
        assert differing_graded_fields(fresh_row, v1) == []
        assert fresh_row.name == "save-body-overrides-eval"
        assert fresh_row.description == "Unchanged description"
        assert fresh_row.owner == OwnerChoices.USER.value
        assert fresh_row.eval_tags == ["llm", "keep-tag"]

    def test_draft_update_then_save_makes_one_version_with_the_new_rule_prompt(
        self, auth_client
    ):
        """How Improve judge saves: runs build the judge from rule_prompt, which
        the version copies from the row and never from the request."""
        template_id = _create_template(
            auth_client, _published_payload("llm", messages=None)
        )
        draft = "Evaluate {{response}} strictly.\nRequire an answer."

        response = auth_client.put(
            _update_url(template_id),
            {"instructions": draft, "is_draft": True},
            format="json",
        )
        assert response.status_code == 200, response.data
        response = auth_client.post(
            _versions_create_url(template_id),
            {"criteria": draft, "model": "turing_large"},
            format="json",
        )
        assert response.status_code == 200, response.data

        _, v2 = _live_versions(template_id)
        assert response.data["result"]["version_number"] == v2.version_number == 2
        assert [v.id for v in _flagged_defaults(template_id)] == [v2.id]
        assert v2.criteria == draft
        assert v2.config_snapshot["rule_prompt"] == draft
        row = EvalTemplate.objects.get(id=template_id)
        assert row.config["rule_prompt"] == draft

    def test_a_check_record_stays_on_the_version_that_was_checked(self, auth_client):
        """The Agreement tab lists the versions that were checked before a save. A
        later save is another definition and claims no check."""
        template_id = _create_template(
            auth_client, _published_payload("llm", messages=None)
        )
        aligned = {
            "source_key": "a:b",
            "before": {"draft": 0.5, "check": 0.5},
            "after": {"draft": 1.0, "check": 0.75},
        }
        response = auth_client.post(
            _versions_create_url(template_id),
            {"config_snapshot": {"rule_prompt": "ignored", "aligned_on": aligned}},
            format="json",
        )
        assert response.status_code == 200, response.data
        listed = auth_client.get(f"/model-hub/eval-templates/{template_id}/versions/")
        newest = listed.data["result"]["versions"][0]
        assert newest["version_number"] == 2
        assert newest["config_snapshot"]["aligned_on"] == aligned
        assert newest["config_snapshot"]["rule_prompt"] != "ignored"
        row = EvalTemplate.objects.get(id=template_id)
        assert "aligned_on" not in row.config
        # The record is no edit: the row still is what the version saved, also for
        # a dataset binding pinned to it.
        assert differing_graded_fields(row, _live_versions(template_id)[-1]) == []
        assert _dedup_json(newest["config_snapshot"]) == _dedup_json(row.config)

        for body in ({}, {"config_snapshot": {"checked_on": {"n": 4, "model": "m"}}}):
            response = auth_client.post(
                _versions_create_url(template_id), body, format="json"
            )
            assert response.status_code == 200, response.data
        _, _, plain, checked = _live_versions(template_id)
        assert "aligned_on" not in plain.config_snapshot
        assert "aligned_on" not in checked.config_snapshot
        assert checked.config_snapshot["checked_on"] == {"n": 4, "model": "m"}

        response = auth_client.post(
            _versions_create_url(template_id),
            {"config_snapshot": {"aligned_on": "yes"}},
            format="json",
        )
        assert response.status_code == 400
        assert len(_live_versions(template_id)) == 4

    def test_a_save_that_starts_from_a_checked_version_claims_no_check(
        self, auth_client, organization, workspace, user
    ):
        """The evaluator picker sends the picked version's whole snapshot back, as a
        new version or as the edit of an evaluation on a dataset."""
        template_id = _create_template(
            auth_client, _published_payload("llm", messages=None)
        )
        records = {
            "aligned_on": {"before": {"check": 0.5}, "after": {"check": 1.0}},
            "checked_on": {"n": 4, "accuracy": 1.0},
        }
        response = auth_client.post(
            _versions_create_url(template_id),
            {"config_snapshot": records},
            format="json",
        )
        assert response.status_code == 200, response.data
        checked = _live_versions(template_id)[-1]
        assert records.items() <= checked.config_snapshot.items()
        edited = {**checked.config_snapshot, "rule_prompt": "Edited {{output}}"}

        def save():
            response = auth_client.post(
                _versions_create_url(template_id),
                {"config_snapshot": edited},
                format="json",
            )
            assert response.status_code == 200, response.data
            return _live_versions(template_id)[-1]

        assert not records.keys() & save().config_snapshot.keys()

        binding = UserEvalMetric.objects.create(
            name="On a dataset",
            template_id=template_id,
            dataset=Dataset.no_workspace_objects.create(
                name="Support", organization=organization, workspace=workspace
            ),
            organization=organization,
            workspace=workspace,
            pinned_version=checked,
            config={},
        )
        maybe_pin_new_version(
            binding,
            {"config": {"config": edited}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        pinned = binding.pinned_version
        assert pinned.version_number > checked.version_number
        assert pinned.config_snapshot["rule_prompt"] == "Edited {{output}}"
        assert not records.keys() & pinned.config_snapshot.keys()

        # An editor may still show a version that was deleted meanwhile.
        EvalTemplateVersion.objects.filter(pk=checked.pk).update(deleted=True)
        assert not records.keys() & save().config_snapshot.keys()

    def test_improve_starts_from_the_default_version_not_the_newest(
        self, auth_client, organization, workspace
    ):
        """A saved draft that was rolled back must not come back: the next
        improvement builds on the version the judge scores with."""
        from model_hub.services.eval_improve import _current_template

        template_id = _create_template(
            auth_client, _published_payload("llm", messages=None)
        )
        v1 = _live_versions(template_id)[0]
        draft = "Evaluate {{response}} strictly.\nRequire an answer."
        response = auth_client.put(
            _update_url(template_id),
            {"instructions": draft, "is_draft": True},
            format="json",
        )
        assert response.status_code == 200, response.data
        response = auth_client.post(
            _versions_create_url(template_id),
            {"criteria": draft, "model": "turing_large"},
            format="json",
        )
        assert response.status_code == 200, response.data
        _, instructions, current = _current_template(
            organization, workspace, template_id
        )
        assert (current["version"], instructions) == (2, draft)

        response = auth_client.put(
            f"/model-hub/eval-templates/{template_id}/versions/{v1.id}/set-default/",
            {},
            format="json",
        )
        assert response.status_code == 200, response.data
        _, instructions, current = _current_template(
            organization, workspace, template_id
        )
        assert (current["version"], instructions) == (1, v1.criteria)

    @pytest.mark.parametrize("with_existing_v1", [False, True])
    def test_save_failed_align_via_apply_rolls_back_and_leaves_no_version(
        self, auth_client, organization, workspace, user, with_existing_v1
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"save-rollback-apply-{str(with_existing_v1).lower()}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Original {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        existing_ids = []
        if with_existing_v1:
            v1 = EvalTemplateVersion.objects.create_version(
                eval_template=template,
                config_snapshot={"output": "Pass/Fail", "model": "turing_large"},
                criteria="Original {{response}}",
                model="turing_large",
                user=user,
                organization=organization,
                workspace=workspace,
                make_default=True,
            )
            existing_ids = [v1.id]

        with patch(
            "model_hub.views.separate_evals._apply_version_snapshot_to_template",
            side_effect=RuntimeError("simulated align failure"),
        ):
            response = auth_client.post(
                _versions_create_url(template.id),
                {"criteria": "Should roll back", "model": "gpt-4o"},
                format="json",
            )

        assert response.status_code == 400
        assert [v.id for v in _live_versions(template.id)] == existing_ids
        if existing_ids:
            assert [v.id for v in _flagged_defaults(template.id)] == existing_ids
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Original {{response}}"
        assert fresh_row.model == "turing_large"
        assert "model" not in (fresh_row.config or {})

    def test_save_failed_align_via_template_save_rolls_back_and_leaves_no_version(
        self, auth_client, organization, workspace
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="save-rollback-row-save",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Original {{response}}",
            model="turing_large",
            visible_ui=True,
        )

        with patch.object(
            EvalTemplate,
            "save",
            side_effect=RuntimeError("simulated template save failure"),
        ):
            response = auth_client.post(
                _versions_create_url(template.id),
                {"criteria": "Should roll back", "model": "gpt-4o"},
                format="json",
            )

        assert response.status_code == 400
        assert _live_versions(template.id) == []
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Original {{response}}"
        assert fresh_row.model == "turing_large"

    def test_save_locks_row_before_building_snapshot_and_jev_check(
        self, auth_client, organization, workspace
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="save-lock-order-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        saw_for_update_before_jev = []

        with CaptureQueriesContext(connection) as ctx:
            from model_hub.utils import jev_templates

            real_validate = jev_templates.validate_jev_template_save

            def _spy_validate(*args, **kwargs):
                saw_for_update_before_jev.append(
                    any(
                        "model_hub_evaltemplate" in q["sql"].lower()
                        and "for update" in q["sql"].lower()
                        for q in ctx.captured_queries
                    )
                )
                return real_validate(*args, **kwargs)

            with patch(
                "model_hub.utils.jev_templates.validate_jev_template_save",
                side_effect=_spy_validate,
            ):
                response = auth_client.post(
                    _versions_create_url(template.id), {}, format="json"
                )

        assert response.status_code == 200, response.data
        assert saw_for_update_before_jev == [True]


class TestUpdateSavesVersionPins:
    """Pins verifying existing and invariant behavior that already holds."""

    def test_pin_unversioned_template_non_publish_update_saves_no_version(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _draft_payload("llm"))
        assert _live_versions(template_id) == []

        response = auth_client.put(
            _update_url(template_id),
            {"instructions": "Edited unversioned draft {{response}}"},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert _live_versions(template_id) == []
        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.criteria == "Edited unversioned draft {{response}}"
        assert fresh_row.visible_ui is False

    def test_pin_first_publish_creates_v1_and_republish_is_idempotent(
        self, auth_client
    ):
        template_id = _create_template(auth_client, _draft_payload("llm"))

        first = auth_client.put(
            _update_url(template_id),
            {"instructions": "Ready {{response}}", "publish": True},
            format="json",
        )
        assert first.status_code == 200, first.data
        versions = _live_versions(template_id)
        assert len(versions) == 1
        assert versions[0].version_number == 1
        assert versions[0].is_default is True
        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.visible_ui is True
        assert differing_graded_fields(fresh_row, versions[0]) == []

        second = auth_client.put(
            _update_url(template_id),
            {"publish": True},
            format="json",
        )
        assert second.status_code == 200, second.data
        assert [v.id for v in _live_versions(template_id)] == [versions[0].id]

    def test_pin_non_graded_only_updates_create_no_version(self, auth_client):
        template_id = _create_template(auth_client, _published_payload("llm"))
        v1 = _live_versions(template_id)[0]

        for payload in (
            {"description": "Updated description"},
            {"name": "renamed-pin-eval"},
            {"tags": ["quality", "safety"]},
            {
                "description": "With null graded keys",
                "instructions": None,
                "model": None,
            },
        ):
            response = auth_client.put(_update_url(template_id), payload, format="json")
            assert response.status_code == 200, response.data

        assert [v.id for v in _live_versions(template_id)] == [v1.id]
        fresh_row = EvalTemplate.objects.get(id=template_id)
        assert fresh_row.name == "renamed-pin-eval"
        assert fresh_row.description == "With null graded keys"
        assert fresh_row.eval_tags == ["quality", "safety"]

    def test_pin_legacy_config_without_template_format_non_graded_update_creates_no_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-no-format-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail"},
            criteria="Check {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"description": "Legacy description edit"},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_pin_noop_graded_update_creates_no_version(self, auth_client):
        created_payload = _published_payload("llm")
        template_id = _create_template(auth_client, created_payload)
        v1 = _live_versions(template_id)[0]

        response = auth_client.put(
            _update_url(template_id),
            {
                "instructions": created_payload["instructions"],
                "model": created_payload["model"],
                "output_type": created_payload["output_type"],
                "messages": created_payload["messages"],
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        assert [v.id for v in _live_versions(template_id)] == [v1.id]

    def test_pin_save_added_model_key_only_difference_noop_creates_no_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="save-model-key-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={
                "output": "Pass/Fail",
                "template_format": "mustache",
                "pass_threshold": 0.5,
            },
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            pass_threshold=0.5,
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "output": "Pass/Fail",
                "template_format": "mustache",
                "pass_threshold": 0.5,
                "model": "turing_large",
            },
            criteria="Check {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        assert differing_graded_fields(template, v1) == [SAVE_ADDED_MODEL_KEY]

        response = auth_client.put(
            _update_url(template.id),
            {"pass_threshold": 0.5},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_pin_composite_template_update_is_refused(
        self, auth_client, organization, workspace, user
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name="composite-pin-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type=COMPOSITE,
            description="Initial composite description",
            eval_tags=["composite"],
            config={},
            criteria="",
            model="",
            pass_threshold=0.5,
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        original_updated_at = composite.updated_at

        response = auth_client.put(
            _update_url(composite.id),
            {"pass_threshold": 0.85},
            format="json",
        )
        assert response.status_code == 400, response.data
        assert response.data["status"] is False
        assert response.data["code"] == "invalid"
        for field in ("message", "detail", "error", "result"):
            assert response.data[field] == _COMPOSITE_SINGLE_UPDATE_REFUSAL

        fresh_row = EvalTemplate.no_workspace_objects.get(id=composite.id)
        assert fresh_row.pass_threshold == 0.5
        assert fresh_row.config == {}
        assert fresh_row.criteria == ""
        assert fresh_row.description == "Initial composite description"
        assert fresh_row.eval_tags == ["composite"]
        assert fresh_row.name == "composite-pin-eval"
        assert fresh_row.updated_at == original_updated_at
        assert [v.id for v in _live_versions(composite.id)] == [v1.id]

    def test_pin_invalid_and_refused_updates_create_no_version(
        self, auth_client, organization, workspace
    ):
        template_id = _create_template(auth_client, _published_payload("llm"))
        v1 = _live_versions(template_id)[0]

        bad_threshold = auth_client.put(
            _update_url(template_id),
            {"pass_threshold": 2.5},
            format="json",
        )
        assert bad_threshold.status_code == 400

        unknown_field = auth_client.put(
            _update_url(template_id),
            {"not_a_real_field": True},
            format="json",
        )
        assert unknown_field.status_code == 400
        assert [v.id for v in _live_versions(template_id)] == [v1.id]

        system_template = EvalTemplate.no_workspace_objects.create(
            name="system-readonly-eval",
            organization=None,
            workspace=None,
            owner=OwnerChoices.SYSTEM.value,
            config={"output": "Pass/Fail"},
            criteria="System rule",
            model="turing_large",
            visible_ui=True,
        )
        system_resp = auth_client.put(
            _update_url(system_template.id),
            {"instructions": "Cannot edit"},
            format="json",
        )
        assert system_resp.status_code == 404
        assert _live_versions(system_template.id) == []

    def test_pin_save_composite_row_is_unchanged(
        self, auth_client, organization, workspace
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name="save-composite-pin-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type=COMPOSITE,
            config={"output": "Pass/Fail"},
            eval_tags=["composite"],
            criteria="Composite criteria",
            model="turing_large",
            description="Composite description",
            visible_ui=True,
        )

        response = auth_client.post(
            _versions_create_url(composite.id),
            {"criteria": "Should not touch composite row", "model": "gpt-4o"},
            format="json",
        )
        assert response.status_code == 400, response.data
        assert "saving the composite" in str(response.data.get("message", "")).lower()
        assert "saving the composite" in str(response.data.get("result", "")).lower()

        fresh_row = EvalTemplate.all_objects.get(id=composite.id)
        assert fresh_row.config == {"output": "Pass/Fail"}
        assert "model" not in fresh_row.config
        assert fresh_row.criteria == "Composite criteria"
        assert fresh_row.model == "turing_large"
        assert fresh_row.description == "Composite description"
        assert _live_versions(composite.id) == []

    def test_pin_save_replaces_default_leaving_single_flagged_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="save-single-default-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail", "model": "turing_large"},
            eval_tags=["llm"],
            criteria="V1 {{response}}",
            model="turing_large",
            description="Keep desc",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail", "model": "turing_large"},
            criteria="V1 {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.post(
            _versions_create_url(template.id), {}, format="json"
        )
        assert response.status_code == 200, response.data

        versions = _live_versions(template.id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        assert versions[0].is_default is False
        assert versions[1].is_default is True
        assert [v.id for v in _flagged_defaults(template.id)] == [versions[1].id]

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.name == "save-single-default-pin"
        assert fresh_row.description == "Keep desc"
        assert fresh_row.owner == OwnerChoices.USER.value
        assert fresh_row.eval_tags == ["llm"]

    def test_pin_save_jev_check_rejects_before_writing_version_or_row(
        self, auth_client, organization, workspace
    ):
        from rest_framework.response import Response

        template = EvalTemplate.no_workspace_objects.create(
            name="save-jev-reject-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Original {{response}}",
            model="turing_large",
            visible_ui=True,
        )

        with patch(
            "model_hub.utils.jev_templates.validate_jev_template_save",
            return_value=Response({"message": "Invalid Jev mapping"}, status=400),
        ):
            response = auth_client.post(
                _versions_create_url(template.id),
                {"criteria": "Rejected {{response}}", "model": "gpt-4o"},
                format="json",
            )

        assert response.status_code == 400
        assert _live_versions(template.id) == []
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Original {{response}}"
        assert fresh_row.model == "turing_large"
        assert "model" not in (fresh_row.config or {})

    def test_pin_save_added_model_key_remains_in_differing_graded_fields(
        self, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="pre-existing-save-model-key-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail", "model": "turing_large"},
            criteria="Check {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        diffs = differing_graded_fields(template, v1)
        assert diffs == [SAVE_ADDED_MODEL_KEY]
        assert counts_as_differing(diffs) is False

    def test_pin_legacy_update_unversioned_template_creates_no_version(
        self, auth_client, organization, workspace
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-unversioned-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Initial {{response}}",
            model="turing_large",
            visible_ui=True,
        )

        response = auth_client.post(
            _LEGACY_UPDATE_URL,
            {
                "eval_template_id": str(template.id),
                "criteria": "Updated {{response}}",
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        assert _live_versions(template.id) == []
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.criteria == "Updated {{response}}"

    def test_pin_legacy_update_non_graded_metadata_only_creates_no_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-meta-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="V1 {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        # Leave an unsaved draft difference on the row first to confirm a
        # metadata-only legacy update does not publish it either.
        draft_resp = auth_client.put(
            _update_url(template.id),
            {"instructions": "Draft {{response}}", "is_draft": True},
            format="json",
        )
        assert draft_resp.status_code == 200, draft_resp.data

        response = auth_client.post(
            _LEGACY_UPDATE_URL,
            {
                "eval_template_id": str(template.id),
                "name": "legacy-update-meta-renamed",
                "description": "Metadata only",
                "eval_tags": ["llm", "meta"],
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        assert [v.id for v in _live_versions(template.id)] == [v1.id]
        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.name == "legacy-update-meta-renamed"
        assert fresh_row.description == "Metadata only"
        assert fresh_row.eval_tags == ["llm", "meta"]

    def test_pin_legacy_update_noop_graded_payload_creates_no_version(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-noop-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Same {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.post(
            _LEGACY_UPDATE_URL,
            {
                "eval_template_id": str(template.id),
                "criteria": "Same {{response}}",
                "model": "turing_large",
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_pin_legacy_update_composite_is_refused(
        self, auth_client, organization, workspace, user
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name="legacy-update-composite-pin",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type=COMPOSITE,
            description="Initial legacy composite",
            config={},
            eval_tags=["composite"],
            criteria="Initial",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        original_updated_at = composite.updated_at

        for payload in (
            {
                "eval_template_id": str(composite.id),
                "criteria": "Updated composite text",
            },
            {
                "eval_template_id": str(composite.id),
                "description": "Updated composite description",
                "eval_tags": ["mutated"],
            },
        ):
            response = auth_client.post(
                _LEGACY_UPDATE_URL,
                payload,
                format="json",
            )
            assert response.status_code == 400, response.data
            assert response.data["status"] is False
            assert response.data["code"] == "invalid"
            for field in ("message", "detail", "error", "result"):
                assert response.data[field] == _COMPOSITE_SINGLE_UPDATE_REFUSAL

        fresh_row = EvalTemplate.no_workspace_objects.get(id=composite.id)
        assert fresh_row.name == "legacy-update-composite-pin"
        assert fresh_row.description == "Initial legacy composite"
        assert fresh_row.eval_tags == ["composite"]
        assert fresh_row.criteria == "Initial"
        assert fresh_row.model == "turing_large"
        assert fresh_row.config == {}
        assert fresh_row.updated_at == original_updated_at
        assert [v.id for v in _live_versions(composite.id)] == [v1.id]

    def test_pin_drop_jev_model_from_code_eval_noop_on_healthy_rows(
        self, organization, workspace
    ):
        from model_hub.utils.jev_templates import drop_jev_model_from_code_eval

        healthy_llm = EvalTemplate.no_workspace_objects.create(
            name="pin-jev-drop-healthy-llm",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        assert drop_jev_model_from_code_eval(healthy_llm) is False
        assert healthy_llm.model == "turing_large"
        assert healthy_llm.config == {
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
        }

        jev_llm = EvalTemplate.no_workspace_objects.create(
            name="pin-jev-drop-jev-llm",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "model": "decision/openrouter/typesafe/jev-1.14",
                "jev_mapping": {"revision": "jev-map-v1"},
            },
            criteria="Check {{response}}",
            model="decision/openrouter/typesafe/jev-1.14",
            visible_ui=True,
        )
        assert drop_jev_model_from_code_eval(jev_llm) is False
        assert jev_llm.model == "decision/openrouter/typesafe/jev-1.14"
        assert jev_llm.config["model"] == "decision/openrouter/typesafe/jev-1.14"
        assert jev_llm.config["jev_mapping"] == {"revision": "jev-map-v1"}

        healthy_code = EvalTemplate.no_workspace_objects.create(
            name="pin-jev-drop-healthy-code",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            config={"eval_type_id": "CustomCodeEval", "code": "return 1"},
            criteria="return 1",
            model="",
            visible_ui=True,
        )
        assert drop_jev_model_from_code_eval(healthy_code) is False
        assert healthy_code.model == ""
        assert healthy_code.config == {
            "eval_type_id": "CustomCodeEval",
            "code": "return 1",
        }

        dirty_code = EvalTemplate.no_workspace_objects.create(
            name="pin-jev-drop-dirty-code",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            config={
                "eval_type_id": "CustomCodeEval",
                "code": "return 1",
                "model": "decision/openrouter/typesafe/jev-1.14",
                "jev_mapping": {"revision": "jev-map-v1"},
            },
            criteria="return 1",
            model="decision/openrouter/typesafe/jev-1.14",
            visible_ui=True,
        )
        assert drop_jev_model_from_code_eval(dirty_code) is True
        assert dirty_code.model is None
        assert "model" not in dirty_code.config
        assert "jev_mapping" not in dirty_code.config

    def test_pin_required_keys_updates_when_set_differs_or_stored_non_list(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="pin-req-keys-updates",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={
                "output": "Pass/Fail",
                "template_format": "mustache",
                "rule_prompt": "Check {{alpha}}",
                "required_keys": "alpha",
            },
            eval_tags=["llm"],
            criteria="Check {{alpha}}",
            model="turing_large",
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(template.config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        # Stored non-list is normalized to a list and saves a version immediately.
        resp1 = auth_client.put(
            _update_url(template.id),
            {"instructions": "Check {{alpha}}"},
            format="json",
        )
        assert resp1.status_code == 200, resp1.data
        fresh = EvalTemplate.all_objects.get(id=template.id)
        assert fresh.config["required_keys"] == ["alpha"]
        versions_after_first = _live_versions(template.id)
        assert len(versions_after_first) == 2
        assert versions_after_first[1].is_default is True
        assert versions_after_first[1].config_snapshot["required_keys"] == ["alpha"]
        assert differing_graded_fields(fresh, versions_after_first[1]) == []

        # Adding a variable updates the set and saves a new version.
        resp2 = auth_client.put(
            _update_url(template.id),
            {"instructions": "Check {{alpha}} and {{gamma}}"},
            format="json",
        )
        assert resp2.status_code == 200, resp2.data
        fresh = EvalTemplate.all_objects.get(id=template.id)
        assert set(fresh.config["required_keys"]) == {"alpha", "gamma"}
        assert len(_live_versions(template.id)) == 3

    def test_pin_explicit_template_format_still_writes_to_config(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name="pin-explicit-template-format",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            criteria="Check {{response}}",
            model="turing_large",
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail"},
            criteria="Check {{response}}",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"template_format": "jinja"},
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh = EvalTemplate.all_objects.get(id=template.id)
        assert fresh.config["template_format"] == "jinja"
        versions = _live_versions(template.id)
        assert len(versions) == 2
        assert versions[1].is_default is True
        assert differing_graded_fields(fresh, versions[1]) == []

    def test_pin_metadata_update_on_decision_model_llm_locks_and_leaves_config_unchanged(
        self, auth_client
    ):
        pytest.importorskip("ee.jev.mapping")

        with patch("tfc.ee_gates._jev_denied_off_cloud", return_value=False):
            create_resp = auth_client.post(
                _CREATE_V2_URL,
                {
                    "name": "pin-jev-llm-desc-lock",
                    "eval_type": "llm",
                    "instructions": "Judge {{input}}",
                    "model": "jev-latest",
                    "output_type": "pass_fail",
                    "jev_mapping": {
                        "revision": "jev-map-v1",
                        "question_type": "noul",
                    },
                    "is_draft": False,
                },
                format="json",
            )
            assert create_resp.status_code == 200, create_resp.data
            template_id = create_resp.data["result"]["id"]

            before_row = EvalTemplate.all_objects.get(id=template_id)
            before_config = dict(before_row.config)
            assert "jev_mapping" in before_config
            v1 = _live_versions(template_id)[0]

            with CaptureQueriesContext(connection) as ctx:
                response = auth_client.put(
                    _update_url(template_id),
                    {"description": "Updated Jev description"},
                    format="json",
                )

        assert response.status_code == 200, response.data
        assert any(
            "model_hub_evaltemplate" in q["sql"].lower()
            and "for update" in q["sql"].lower()
            for q in ctx.captured_queries
        )

        fresh_row = EvalTemplate.all_objects.get(id=template_id)
        assert fresh_row.description == "Updated Jev description"
        assert fresh_row.config == before_config
        assert differing_graded_fields(fresh_row, v1) == []
        assert [v.id for v in _live_versions(template_id)] == [v1.id]

    def test_pin_metadata_update_on_decision_model_llm_locks_before_snapshot_oss(
        self, auth_client, organization, workspace, user
    ):
        stored_config = {
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "model": "decision/openrouter/typesafe/jev-1.14",
            "jev_mapping": {"revision": "jev-map-v1", "question_type": "noul"},
            "rule_prompt": "Judge {{input}}",
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="pin-decision-llm-lock-oss",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(stored_config),
            eval_tags=["llm"],
            criteria="Judge {{input}}",
            model="decision/openrouter/typesafe/jev-1.14",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(stored_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        real_select_for_update = EvalTemplate.no_workspace_objects.select_for_update
        lock_called = {"done": False}

        def _spy_lock(*args, **kwargs):
            lock_called["done"] = True
            return real_select_for_update(*args, **kwargs)

        with CaptureQueriesContext(connection) as ctx:
            with (
                patch.object(
                    EvalTemplate.no_workspace_objects,
                    "select_for_update",
                    side_effect=_spy_lock,
                ),
                patch(
                    "model_hub.utils.jev_templates.validate_jev_template_save",
                    return_value=None,
                ),
            ):
                response = auth_client.put(
                    _update_url(template.id),
                    {"description": "Updated OSS decision description"},
                    format="json",
                )

        assert response.status_code == 200, response.data
        assert lock_called["done"] is True
        assert any(
            "model_hub_evaltemplate" in q["sql"].lower()
            and "for update" in q["sql"].lower()
            for q in ctx.captured_queries
        )

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.description == "Updated OSS decision description"
        assert fresh_row.config == stored_config
        assert [v.id for v in _live_versions(template.id)] == [v1.id]

    def test_pin_update_without_messages_key_keeps_stored_messages_and_required_keys(
        self, auth_client, organization, workspace, user
    ):
        stored_messages = [{"role": "user", "content": "Check {{x}}"}]
        original_config = {
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "template_format": "mustache",
            "rule_prompt": "",
            "messages": stored_messages,
            "required_keys": ["x"],
        }
        template = EvalTemplate.no_workspace_objects.create(
            name="pin-omit-messages-keeps-vars",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(original_config),
            eval_tags=["llm"],
            criteria="",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(original_config),
            criteria=template.criteria,
            model=template.model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        response = auth_client.put(
            _update_url(template.id),
            {"instructions": "Grade {{y}}"},
            format="json",
        )
        assert response.status_code == 200, response.data

        fresh_row = EvalTemplate.all_objects.get(id=template.id)
        assert fresh_row.config["messages"] == stored_messages
        assert "x" in fresh_row.config["required_keys"]
        assert set(fresh_row.config["required_keys"]) == {"x", "y"}

        versions = _live_versions(template.id)
        assert len(versions) == 2
        assert versions[0].id == v1.id
        v2 = versions[1]
        assert v2.is_default is True
        assert v2.config_snapshot["messages"] == stored_messages
        assert "x" in v2.config_snapshot["required_keys"]
        assert set(v2.config_snapshot["required_keys"]) == {"x", "y"}
        assert differing_graded_fields(fresh_row, v2) == []
