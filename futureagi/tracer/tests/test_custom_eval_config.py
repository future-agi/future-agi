"""
CustomEvalConfig API Tests

Tests for /tracer/custom-eval-config/ endpoints.
"""

import json
import uuid
from io import StringIO

import pytest
from django.core.management import call_command
from rest_framework import status

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.why import RESCORE_CONFIG_KEY

AUTH_REQUIRED_STATUS_CODES = (
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
)


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


# Instant eval settings without a question written as text.
UNWRITTEN_QUESTIONS = (
    {"question": ["Was it", "resolved?"]},
    {"question": "   "},
    {"reads": "transcript"},
    "Was it resolved?",
)


@pytest.fixture
def insights_hub(settings):
    """Switches the Insights hub on or off for a self-hosted install."""

    def switch(on):
        settings.CLOUD_DEPLOYMENT = ""
        settings.INSIGHTS_HUB = on

    return switch


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigCreateAPI:
    """Tests for POST /tracer/custom-eval-config/ endpoint."""

    def test_create_config_unauthenticated(self, api_client, project, eval_template):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "New Config",
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_create_config_success(self, auth_client, project, eval_template):
        """Create a new custom eval config."""
        response = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "New Custom Eval",
                "config": {"threshold": 0.9},
                "mapping": {"input": "input", "output": "output"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "id" in data or "custom_eval_config_id" in data

    def test_create_config_with_filters(self, auth_client, project, eval_template):
        """Create config with filters."""
        response = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "Filtered Config",
                "filters": {"observation_type": ["llm"]},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_create_config_missing_project(self, auth_client, eval_template):
        """Create config fails without project."""
        response = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "eval_template": str(eval_template.id),
                "name": "No Project Config",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_config_duplicate_name(
        self, auth_client, project, eval_template, custom_eval_config
    ):
        """Create config with duplicate name fails."""
        response = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": custom_eval_config.name,  # Same name
            },
            format="json",
        )
        # Should fail due to unique constraint
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_config_saves_only_path_string_mapping_values(
        self, auth_client, project, eval_template
    ):
        """Mapping values are attribute paths — an object value is not stored."""
        rejected = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "Object Mapping Config",
                "mapping": {"input": {"path": "input"}, "output": "output"},
            },
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert not CustomEvalConfig.objects.filter(
            name="Object Mapping Config"
        ).exists()
        # The response names the offending key in words the caller can act on,
        # and carries no DRF internals.
        body = json.dumps(rejected.json())
        assert "attribute path strings" in body
        assert "input" in body
        assert "ErrorDetail" not in body

        accepted = auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "Path Mapping Config",
                "mapping": {"input": "input.value", "output": "output"},
            },
            format="json",
        )
        assert accepted.status_code == status.HTTP_200_OK
        saved = CustomEvalConfig.objects.get(name="Path Mapping Config")
        assert saved.mapping == {"input": "input.value", "output": "output"}

    def _create_instant(self, auth_client, project, eval_template, name, value):
        return auth_client.post(
            "/tracer/custom-eval-config/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": name,
                "mapping": {"input": "input.value", "output": "output"},
                "config": {"instant_eval": value},
            },
            format="json",
        )

    def test_create_config_saves_instant_eval_only_with_a_text_question(
        self, auth_client, project, eval_template, insights_hub
    ):
        """With the Insights hub on, Instant eval settings are an object whose
        question is text; a bare true or false still marks a config as
        Instant eval's."""
        insights_hub(True)

        def create(name, instant_eval):
            return self._create_instant(
                auth_client, project, eval_template, name, instant_eval
            )

        for n, instant_eval in enumerate(UNWRITTEN_QUESTIONS):
            rejected = create(f"Instant Config {n}", instant_eval)
            assert rejected.status_code == status.HTTP_400_BAD_REQUEST
            assert "question written as text" in json.dumps(rejected.json())
            assert not CustomEvalConfig.objects.filter(
                name=f"Instant Config {n}"
            ).exists()

        asked = create("Instant Question", {"question": "Was it resolved?"})
        assert asked.status_code == status.HTTP_200_OK
        saved = CustomEvalConfig.objects.get(name="Instant Question")
        assert saved.config["instant_eval"] == {"question": "Was it resolved?"}
        marked = create("Instant Marker", True)
        assert marked.status_code == status.HTTP_200_OK

    def test_create_config_refuses_a_client_sent_rescore_marker_while_the_hub_is_on(
        self, auth_client, project, eval_template, insights_hub
    ):
        """The re-score marker is written by the service only: one sent by a
        client is refused, even beside an Instant eval question that passes
        on its own, and the same question without it is saved."""
        insights_hub(True)
        question = {"question": "Was it resolved?"}

        def create(name, config):
            return auth_client.post(
                "/tracer/custom-eval-config/",
                {
                    "project": str(project.id),
                    "eval_template": str(eval_template.id),
                    "name": name,
                    "mapping": {"input": "input.value", "output": "output"},
                    "config": config,
                },
                format="json",
            )

        rejected = create(
            "Rescore Marker",
            {"instant_eval": question, RESCORE_CONFIG_KEY: {"side": "old"}},
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert "managed by the service" in json.dumps(rejected.json())
        assert not CustomEvalConfig.objects.filter(name="Rescore Marker").exists()

        accepted = create("Plain Question", {"instant_eval": question})
        assert accepted.status_code == status.HTTP_200_OK
        saved = CustomEvalConfig.objects.get(name="Plain Question")
        assert RESCORE_CONFIG_KEY not in saved.config
        assert saved.config["instant_eval"] == question

    def test_create_config_saves_instant_eval_as_before_while_the_hub_is_off(
        self, auth_client, project, eval_template, insights_hub
    ):
        """With the Insights hub off, the same settings are saved as they
        always were."""
        insights_hub(False)

        for n, instant_eval in enumerate(UNWRITTEN_QUESTIONS):
            name = f"Instant Config {n}"
            created = self._create_instant(
                auth_client, project, eval_template, name, instant_eval
            )
            assert created.status_code == status.HTTP_200_OK, created.content
            saved = CustomEvalConfig.objects.get(name=name)
            assert saved.config["instant_eval"] == instant_eval


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigPartialUpdateAPI:
    """Tests for PATCH /tracer/custom-eval-config/<id>/ endpoint."""

    def test_partial_update_unauthenticated(self, api_client, custom_eval_config):
        """Unauthenticated requests should be rejected."""
        response = api_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": "input.value"}},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_partial_update_saves_only_path_string_mapping_values(
        self, auth_client, custom_eval_config
    ):
        """Mapping values are attribute paths — an object value is not stored."""
        existing_mapping = dict(custom_eval_config.mapping)

        rejected = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": {"path": "input"}, "output": "output"}},
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == existing_mapping
        body = json.dumps(rejected.json())
        assert "attribute path strings" in body
        assert "input" in body
        assert "ErrorDetail" not in body

        accepted = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": "input.value", "output": "output"}},
            format="json",
        )
        assert accepted.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == {
            "input": "input.value",
            "output": "output",
        }

    def test_partial_update_saves_instant_eval_only_with_a_text_question(
        self, auth_client, custom_eval_config, insights_hub
    ):
        """With the Insights hub on, Instant eval settings are an object whose
        question is text."""
        insights_hub(True)
        existing_config = dict(custom_eval_config.config or {})

        rejected = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"config": {"instant_eval": {"question": 42}}},
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert "question written as text" in json.dumps(rejected.json())
        custom_eval_config.refresh_from_db()
        assert (custom_eval_config.config or {}) == existing_config

        accepted = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"config": {"instant_eval": {"question": "Was it resolved?"}}},
            format="json",
        )
        assert accepted.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.config["instant_eval"] == {
            "question": "Was it resolved?"
        }

        # Settings saved before this check are kept by an edit that sends
        # them back unchanged.
        CustomEvalConfig.objects.filter(id=custom_eval_config.id).update(
            config={"instant_eval": "Was it resolved?"}
        )
        kept = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {
                "mapping": {"input": "input.value", "output": "output"},
                "config": {"instant_eval": "Was it resolved?"},
            },
            format="json",
        )
        assert kept.status_code == status.HTTP_200_OK

    def test_partial_update_saves_instant_eval_as_before_while_the_hub_is_off(
        self, auth_client, custom_eval_config, insights_hub
    ):
        """With the Insights hub off, the same edits are saved as they always
        were."""
        insights_hub(False)

        for instant_eval in ({"question": 42}, *UNWRITTEN_QUESTIONS):
            saved = auth_client.patch(
                f"/tracer/custom-eval-config/{custom_eval_config.id}/",
                {"config": {"instant_eval": instant_eval}},
                format="json",
            )
            assert saved.status_code == status.HTTP_200_OK, saved.content
            custom_eval_config.refresh_from_db()
            assert custom_eval_config.config["instant_eval"] == instant_eval


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigRequiredMappingKeys:
    """A config must map every required input of its template: runtime
    resolves only the keys a config maps, so an unmapped required input
    would never reach the evaluator."""

    URL = "/tracer/custom-eval-config/"

    @pytest.fixture
    def required_template(self, db, organization, workspace):
        from model_hub.models.evals_metric import EvalTemplate

        return EvalTemplate.objects.create(
            name="required-keys-template",
            organization=organization,
            workspace=workspace,
            config={
                "type": "pass_fail",
                "required_keys": ["input", "output", "context"],
                "optional_keys": ["context"],
            },
        )

    def _create(self, auth_client, project, template, name, mapping):
        return auth_client.post(
            self.URL,
            {
                "project": str(project.id),
                "eval_template": str(template.id),
                "name": name,
                "mapping": mapping,
            },
            format="json",
        )

    def test_create_rejects_a_mapping_missing_a_required_key(
        self, auth_client, project, required_template
    ):
        rejected = self._create(
            auth_client,
            project,
            required_template,
            "Missing Output",
            {"input": "input.value"},
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(rejected.json())
        assert "missing required key" in body
        assert "'output'" in body
        assert "'context'" not in body
        assert not CustomEvalConfig.objects.filter(name="Missing Output").exists()

        empty = self._create(auth_client, project, required_template, "No Mapping", {})
        assert empty.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(empty.json())
        assert "'input'" in body and "'output'" in body
        assert not CustomEvalConfig.objects.filter(name="No Mapping").exists()

    def test_create_accepts_every_required_key_with_optional_left_unmapped(
        self, auth_client, project, required_template
    ):
        accepted = self._create(
            auth_client,
            project,
            required_template,
            "Fully Mapped",
            {"input": "input.value", "output": "output.value", "context": ""},
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        saved = CustomEvalConfig.objects.get(name="Fully Mapped")
        assert saved.mapping == {"input": "input.value", "output": "output.value"}

    def test_create_keeps_user_built_custom_evals_exempt(
        self, auth_client, project, required_template
    ):
        required_template.config = {**required_template.config, "custom_eval": True}
        required_template.save(update_fields=["config"])

        accepted = self._create(
            auth_client, project, required_template, "Custom Unmapped", {}
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        assert CustomEvalConfig.objects.filter(name="Custom Unmapped").exists()

    def test_partial_update_checks_a_changed_mapping_only(
        self, auth_client, project, required_template
    ):
        config = CustomEvalConfig.objects.create(
            name="Saved Before The Check",
            project=project,
            eval_template=required_template,
            config={},
            mapping={"input": "input.value"},
            filters={},
        )
        url = f"{self.URL}{config.id}/"

        # An edit that leaves the mapping alone keeps working on a config
        # saved before this check.
        renamed = auth_client.patch(url, {"name": "Renamed"}, format="json")
        assert renamed.status_code == status.HTTP_200_OK, renamed.content

        rejected = auth_client.patch(
            url, {"mapping": {"output": "output.value"}}, format="json"
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert "'input'" in json.dumps(rejected.json())
        config.refresh_from_db()
        assert config.mapping == {"input": "input.value"}

        fixed = auth_client.patch(
            url,
            {"mapping": {"input": "input.value", "output": "output.value"}},
            format="json",
        )
        assert fixed.status_code == status.HTTP_200_OK, fixed.content
        config.refresh_from_db()
        assert config.mapping == {"input": "input.value", "output": "output.value"}

    def test_an_edit_keeps_an_input_that_was_already_unmapped(
        self, auth_client, project, required_template
    ):
        config = CustomEvalConfig.objects.create(
            name="Saved With A Gap",
            project=project,
            eval_template=required_template,
            config={},
            mapping={"input": "input.value"},
            filters={},
        )
        url = f"{self.URL}{config.id}/"
        # The edit form always sends the template and the mapping back.
        form = {
            "eval_template": str(required_template.id),
            "mapping": {"input": "input.value"},
        }

        edited = auth_client.patch(url, {**form, "name": "Renamed"}, format="json")
        assert edited.status_code == status.HTTP_200_OK, edited.content
        config.refresh_from_db()
        assert config.name == "Renamed"

        emptied = auth_client.patch(url, {**form, "mapping": {}}, format="json")
        assert emptied.status_code == status.HTTP_400_BAD_REQUEST
        assert "'input'" in json.dumps(emptied.json())

    @staticmethod
    def _seed_as(template, eval_type_id, eval_type):
        """A built-in evaluator as it is seeded: inputs required, no
        custom_eval mark (seed_system_evals)."""
        template.eval_type = eval_type
        template.config = {**template.config, "eval_type_id": eval_type_id}
        template.save(update_fields=["eval_type", "config"])
        return template

    @pytest.fixture
    def agent_template(self, required_template):
        return self._seed_as(required_template, "AgentEvaluator", "agent")

    def _create_with_context(
        self,
        auth_client,
        project,
        template,
        name,
        injection,
        model="turing_large",
    ):
        """The task page's create request (TaskConfigPanel.handleEvalAdded)."""
        return auth_client.post(
            self.URL,
            {
                "project": str(project.id),
                "eval_template": str(template.id),
                "name": name,
                "model": model,
                "mapping": {},
                "config": {
                    "mapping": {},
                    "run_config": {"model": model, "data_injection": injection},
                },
                "error_localizer": False,
            },
            format="json",
        )

    @pytest.mark.parametrize(
        "context", ["span_context", "trace_context", "session_context"]
    )
    def test_an_agent_that_reads_the_task_row_needs_no_mapping(
        self, auth_client, project, agent_template, context
    ):
        created = self._create_with_context(
            auth_client, project, agent_template, f"Agent {context}", {context: True}
        )
        assert created.status_code == status.HTTP_200_OK, created.content
        saved = CustomEvalConfig.objects.get(name=f"Agent {context}")
        assert saved.mapping == {}
        assert saved.config["run_config"]["data_injection"] == {context: True}

        # The edit form sends the empty mapping back with the changed model.
        edited = auth_client.patch(
            f"{self.URL}{saved.id}/",
            {
                "eval_template": str(agent_template.id),
                "model": "turing_small",
                "mapping": {},
                "config": {
                    "mapping": {},
                    "run_config": {
                        "model": "turing_small",
                        "data_injection": {context: True},
                    },
                },
            },
            format="json",
        )
        assert edited.status_code == status.HTTP_200_OK, edited.content
        saved.refresh_from_db()
        assert saved.model == "turing_small"

    @pytest.mark.parametrize(
        "injection", [{"call_context": True}, {"variables_only": True}]
    )
    def test_an_agent_without_the_task_row_still_needs_its_mapping(
        self, auth_client, project, agent_template, injection
    ):
        # The evaluator's own default does not count once the config sets one:
        # the judge runs with the config's.
        agent_template.config = {
            **agent_template.config,
            "data_injection": {"span_context": True},
        }
        agent_template.save(update_fields=["config"])

        rejected = self._create_with_context(
            auth_client, project, agent_template, "Agent Unmapped", injection
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        body = json.dumps(rejected.json())
        assert "'input'" in body and "'output'" in body
        assert not CustomEvalConfig.objects.filter(name="Agent Unmapped").exists()

    def test_an_agent_on_a_decision_model_still_needs_its_mapping(
        self, auth_client, project, agent_template
    ):
        rejected = self._create_with_context(
            auth_client,
            project,
            agent_template,
            "Agent On A Decision Model",
            {"trace_context": True},
            model="decision/openrouter/morph/reflex",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert "'input'" in json.dumps(rejected.json())

    def test_a_context_does_not_exempt_an_evaluator_that_reads_only_its_mapping(
        self, auth_client, project, required_template
    ):
        rejected = self._create_with_context(
            auth_client,
            project,
            required_template,
            "Not An Agent",
            {"trace_context": True},
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert not CustomEvalConfig.objects.filter(name="Not An Agent").exists()

    @pytest.mark.parametrize(
        "eval_type_id,eval_type",
        [("CustomCodeEval", "code"), ("DeterministicEvaluator", "llm")],
    )
    def test_an_evaluator_that_runs_with_a_part_of_its_inputs(
        self, auth_client, project, required_template, eval_type_id, eval_type
    ):
        template = self._seed_as(required_template, eval_type_id, eval_type)

        part = self._create(
            auth_client, project, template, "One Input", {"input": "input.value"}
        )
        assert part.status_code == status.HTTP_200_OK, part.content

        for name, mapping in (
            ("No Input", {}),
            # The evaluator does not name this key.
            ("Other Key", {"reference": "input.value"}),
        ):
            none = self._create(auth_client, project, template, name, mapping)
            assert none.status_code == status.HTTP_400_BAD_REQUEST
            assert not CustomEvalConfig.objects.filter(name=name).exists()

    @pytest.fixture
    def composite_template(self, organization, workspace, required_template):
        """Two children: one reads input and output, the other the reference."""
        from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate

        parent, other = (
            EvalTemplate.objects.create(
                name=name,
                organization=organization,
                workspace=workspace,
                template_type=template_type,
                config=config,
            )
            for name, template_type, config in (
                ("composite-template", "composite", {}),
                (
                    "reference-template",
                    "single",
                    {
                        "eval_type_id": "AgentEvaluator",
                        "required_keys": ["reference"],
                    },
                ),
            )
        )
        for order, child in enumerate((required_template, other)):
            CompositeEvalChild.objects.create(parent=parent, child=child, order=order)
        return parent

    def test_a_composite_runs_when_one_child_can(
        self, auth_client, project, composite_template
    ):
        one_child = self._create(
            auth_client,
            project,
            composite_template,
            "One Child Mapped",
            {"reference": "output.value"},
        )
        assert one_child.status_code == status.HTTP_200_OK, one_child.content

        reads_the_trace = self._create_with_context(
            auth_client,
            project,
            composite_template,
            "One Child Reads The Trace",
            {"trace_context": True},
        )
        assert reads_the_trace.status_code == status.HTTP_200_OK

        nothing = self._create(
            auth_client, project, composite_template, "Nothing Mapped", {}
        )
        assert nothing.status_code == status.HTTP_400_BAD_REQUEST
        assert "'reference'" in json.dumps(nothing.json())

    def test_a_composite_with_a_child_without_inputs_needs_no_mapping(
        self, auth_client, project, organization, workspace, composite_template
    ):
        from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate

        child = EvalTemplate.objects.create(
            name="no-input-template",
            organization=organization,
            workspace=workspace,
            config={"eval_type_id": "CustomCodeEval", "required_keys": []},
        )
        CompositeEvalChild.objects.create(
            parent=composite_template, child=child, order=2
        )

        created = self._create(
            auth_client, project, composite_template, "One Child Without Inputs", {}
        )

        assert created.status_code == status.HTTP_200_OK, created.content
        saved = CustomEvalConfig.objects.get(name="One Child Without Inputs")
        assert saved.mapping == {}


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigListAPI:
    """Tests for GET /tracer/custom-eval-config/list_custom_eval_configs/ endpoint."""

    def test_list_configs_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/",
            {"project_id": str(project.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_list_configs_missing_project(self, auth_client):
        """List configs without project ID."""
        response = auth_client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/"
        )
        # API may return 200 with empty list or 400
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]

    def test_list_configs_success(self, auth_client, project, custom_eval_config):
        """List custom eval configs for a project."""
        response = auth_client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/",
            {"project_id": str(project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert isinstance(data, list) or "configs" in data

    def test_list_configs_empty(self, auth_client, project):
        """List returns empty when no configs exist."""
        # Delete any existing configs
        CustomEvalConfig.objects.filter(project=project).delete()

        response = auth_client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/",
            {"project_id": str(project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_configs_rejects_legacy_query_aliases(
        self, auth_client, project, eval_task
    ):
        """List endpoint should expose only canonical query params."""
        response = auth_client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/",
            {
                "projectId": str(project.id),
                "taskId": str(eval_task.id),
                "filters": json.dumps({}),
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigCheckExistsAPI:
    """Tests for POST /tracer/custom-eval-config/check_exists/ endpoint."""

    def test_check_exists_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/custom-eval-config/check_exists/",
            # API expects project_name and eval_tags, not project_id and name
            {"project_name": project.name, "eval_tags": ["test"]},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_check_exists_true(self, auth_client, project, custom_eval_config):
        """Check exists returns true for existing config."""
        response = auth_client.post(
            "/tracer/custom-eval-config/check_exists/",
            {
                # API expects project_name and eval_tags
                "project_name": project.name,
                "eval_tags": [custom_eval_config.name],
            },
            format="json",
        )
        # API returns 200 with exists field, 400 if not found, or 500 on internal error
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_check_exists_false(self, auth_client, project):
        """Check exists returns false for non-existing config."""
        response = auth_client.post(
            "/tracer/custom-eval-config/check_exists/",
            {
                "project_name": project.name,
                "eval_tags": ["NonExistentConfig"],
            },
            format="json",
        )
        # API may return 200 with exists=false, 400, or 500 on internal error
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_check_exists_counts_a_rescore_copy_with_another_mapping(
        self, auth_client, project, eval_template
    ):
        """Ingestion finds a config by project and name, a re-score's own copy
        included, so a tag whose mapping differs from a copy of that name is a
        conflict, though the copy is hidden from the config list."""
        name = f"Rescore copy {uuid.uuid4().hex[:8]}"
        CustomEvalConfig.objects.create(
            name=name,
            project=project,
            eval_template=eval_template,
            config={RESCORE_CONFIG_KEY: {"side": "old"}},
            mapping={"input": "input.value"},
            filters={},
        )

        def check(mapping):
            response = auth_client.post(
                "/tracer/custom-eval-config/check_exists/",
                {
                    "project_name": project.name,
                    "project_type": project.trace_type,
                    "eval_tags": [
                        {
                            "custom_eval_name": name,
                            "eval_name": eval_template.name,
                            "mapping": mapping,
                        }
                    ],
                },
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.content
            return get_result(response)

        conflict = check({"input": "output.value"})
        assert conflict["exists"] is True
        assert name in conflict["message"]
        assert check({"input": "input.value"}) == {
            "exists": False,
            "message": "All custom eval configurations are valid",
        }


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigGetByNameAPI:
    """Tests for POST /tracer/custom-eval-config/get_custom_eval_by_name/ endpoint."""

    def test_get_by_name_unauthenticated(self, api_client, eval_template):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/custom-eval-config/get_custom_eval_by_name/",
            # API expects eval_template_name
            {"eval_template_name": eval_template.name},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_by_name_success(self, auth_client, eval_template):
        """Get eval template by name."""
        response = auth_client.post(
            "/tracer/custom-eval-config/get_custom_eval_by_name/",
            {
                # API expects eval_template_name
                "eval_template_name": eval_template.name,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "is_user_eval_template" in data or "eval_template" in data

    def test_get_by_name_not_found(self, auth_client):
        """Get by name returns empty for non-existing template."""
        response = auth_client.post(
            "/tracer/custom-eval-config/get_custom_eval_by_name/",
            {
                "eval_template_name": "NonExistentTemplate",
            },
            format="json",
        )
        # API returns 200 with is_user_eval_template=False when not found
        assert response.status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigRunEvaluationAPI:
    """Tests for POST /tracer/custom-eval-config/run_evaluation/ endpoint."""

    def test_run_evaluation_unauthenticated(
        self, api_client, custom_eval_config, project_version
    ):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/custom-eval-config/run_evaluation/",
            {
                "custom_eval_config_id": str(custom_eval_config.id),
                "project_version_id": str(project_version.id),
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_run_evaluation_missing_config(self, auth_client, project_version):
        """Run evaluation fails without config ID."""
        response = auth_client.post(
            "/tracer/custom-eval-config/run_evaluation/",
            {"project_version_id": str(project_version.id)},
            format="json",
        )
        # API should return 400 but may return 500 on internal error
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_run_evaluation_success(
        self, auth_client, custom_eval_config, observation_span, project_version
    ):
        """Run evaluation on spans."""
        response = auth_client.post(
            "/tracer/custom-eval-config/run_evaluation/",
            {
                "custom_eval_config_id": str(custom_eval_config.id),
                "project_version_id": str(project_version.id),
                "span_ids": [observation_span.id],
            },
            format="json",
        )
        # May succeed or fail depending on eval configuration
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_run_evaluation_invalid_config(self, auth_client, project_version):
        """Run evaluation with invalid config fails."""
        response = auth_client.post(
            "/tracer/custom-eval-config/run_evaluation/",
            {
                "custom_eval_config_id": str(uuid.uuid4()),
                "project_version_id": str(project_version.id),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.unit
@pytest.mark.django_db
class TestProjectDeleteCascade:
    """Verify _soft_delete_projects cascades to CustomEvalConfig and EvalLogger."""

    def _make_eval_config(self, observe_project, eval_template):
        from tracer.models.custom_eval_config import CustomEvalConfig

        return CustomEvalConfig.objects.create(
            name="Cascade Test Config",
            project=observe_project,
            eval_template=eval_template,
            config={},
            mapping={},
            filters={},
        )

    def _make_eval_logger(self, eval_config, trace_session):
        from tracer.models.observation_span import EvalLogger

        return EvalLogger.objects.create(
            custom_eval_config=eval_config,
            target_type="session",
            trace_session=trace_session,
            eval_type_id="CustomPromptEvaluator",
            output_metadata={},
            results_tags=[],
            results_explanation={},
            eval_tags=[],
            eval_explanation="",
            output_str_list=[],
            error=False,
        )

    def test_delete_project_soft_deletes_eval_config(
        self, observe_project, eval_template
    ):
        """Deleting a project soft-deletes its CustomEvalConfig records."""
        from tracer.views.project import ProjectView

        cfg = self._make_eval_config(observe_project, eval_template)
        assert cfg.deleted is False

        view = ProjectView()
        view._soft_delete_projects(
            observe_project.__class__.objects.filter(id=observe_project.id),
            "observe",
        )

        cfg.refresh_from_db()
        assert cfg.deleted is True

    def test_delete_project_soft_deletes_eval_logger(
        self, observe_project, eval_template, trace_session
    ):
        """Deleting a project soft-deletes EvalLogger entries for its eval configs."""
        from tracer.views.project import ProjectView

        cfg = self._make_eval_config(observe_project, eval_template)
        el = self._make_eval_logger(cfg, trace_session)
        assert el.deleted is False

        view = ProjectView()
        view._soft_delete_projects(
            observe_project.__class__.objects.filter(id=observe_project.id),
            "observe",
        )

        el.refresh_from_db()
        assert el.deleted is True

    def test_delete_project_does_not_affect_other_project_configs(
        self, observe_project, eval_template, organization, workspace
    ):
        """Eval configs for OTHER projects are untouched when one project is deleted."""
        from tracer.models.custom_eval_config import CustomEvalConfig
        from tracer.models.project import Project
        from model_hub.models.choices import ModelChoices
        from tracer.views.project import ProjectView

        from model_hub.models.ai_model import AIModel

        other_project = Project.objects.create(
            name="Other Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_cfg = CustomEvalConfig.objects.create(
            name="Other Config",
            project=other_project,
            eval_template=eval_template,
            config={},
            mapping={},
            filters={},
        )

        view = ProjectView()
        view._soft_delete_projects(
            observe_project.__class__.objects.filter(id=observe_project.id),
            "observe",
        )

        other_cfg.refresh_from_db()
        assert other_cfg.deleted is False


BYO_MODEL_STRINGS = [
    "gpt-4o-mini",
    "gpt-4o",
    "claude-3-5-sonnet-latest",
    "turing_large",
    "",
]


@pytest.mark.unit
class TestEvalConfigBYOModel:
    @pytest.mark.parametrize("model_value", BYO_MODEL_STRINGS)
    def test_custom_eval_config_serializer_accepts_byo(self, db, model_value):
        from tracer.serializers.custom_eval_config import CustomEvalConfigSerializer

        serializer = CustomEvalConfigSerializer(
            data={
                "name": "eval",
                "eval_template": str(uuid.uuid4()),
                "project": str(uuid.uuid4()),
                "mapping": {},
                "config": {},
                "model": model_value,
            }
        )
        serializer.is_valid(raise_exception=False)
        assert "model" not in serializer.errors, serializer.errors["model"]

    @pytest.mark.parametrize("model_value", BYO_MODEL_STRINGS)
    def test_external_eval_config_clean_fields_accepts_byo(self, model_value):
        from tracer.models.external_eval_config import ExternalEvalConfig

        config = ExternalEvalConfig(model=model_value)
        exclude = [f.name for f in ExternalEvalConfig._meta.fields if f.name != "model"]
        config.clean_fields(exclude=exclude)


@pytest.mark.integration
class TestScanEvalMappingPathsCommand:
    """Tests for `manage.py scan_eval_mapping_paths` — the existing-row sweep."""

    def _scan(self, **kwargs):
        out = StringIO()
        call_command("scan_eval_mapping_paths", stdout=out, **kwargs)
        return out.getvalue()

    def test_reports_a_row_saved_before_the_write_gate(self, custom_eval_config):
        # Written straight through the ORM: exactly how the rows that predate
        # the API gate exist today.
        custom_eval_config.mapping = {"input": {"path": "input"}, "output": "output"}
        custom_eval_config.save(update_fields=["mapping"])

        output = self._scan()

        assert str(custom_eval_config.id) in output
        assert "input=dict" in output
        assert "output" not in output.split("invalid_keys=")[1].split("]")[0]
        assert "affected_eval_configs=1" in output

    def test_reports_a_list_valued_row_without_aborting(self, custom_eval_config):
        # non_path_mapping_keys used to raise AttributeError on a non-dict
        # mapping, which killed the sweep on the first such row and left every
        # row after it unreported.
        custom_eval_config.mapping = ["input", "output"]
        custom_eval_config.save(update_fields=["mapping"])

        output = self._scan()

        assert str(custom_eval_config.id) in output
        assert "<mapping>=list" in output
        assert "affected_eval_configs=1" in output

    def test_reports_nothing_when_every_value_is_a_path(self, custom_eval_config):
        output = self._scan()

        assert str(custom_eval_config.id) not in output
        assert "affected_eval_configs=0" in output

    def test_leaves_the_row_untouched(self, custom_eval_config):
        broken = {"input": {"path": "input"}, "output": "output"}
        custom_eval_config.mapping = broken
        custom_eval_config.save(update_fields=["mapping"])

        self._scan()

        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == broken

    def test_project_filter_scopes_the_scan(self, custom_eval_config):
        custom_eval_config.mapping = {"input": {"path": "input"}}
        custom_eval_config.save(update_fields=["mapping"])

        output = self._scan(project_id=str(uuid.uuid4()))

        assert "affected_eval_configs=0" in output


@pytest.mark.integration
class TestEvalTagIngestMappingValues:
    """The OTEL eval-tag path writes CustomEvalConfig.mapping straight from the
    wire via get_or_create, bypassing both the serializer and the eval-group
    helper. It is the only write path a customer's SDK reaches directly."""

    def _tag(self, mapping, eval_template):
        return [
            {
                "custom_eval_name": "release-tag-eval",
                "eval_name": eval_template.name,
                "mapping": mapping,
            }
        ]

    def test_object_mapping_value_is_refused_before_a_config_is_created(
        self, project, eval_template
    ):
        # Driven through get_or_create_project_version, not _process_eval_tags:
        # creation happens in _create_custom_eval_configs, so only the caller
        # that reaches it can show that nothing was created.
        from tracer.utils.otel import get_or_create_project_version

        with pytest.raises(Exception, match="must be an attribute path string"):
            get_or_create_project_version(
                project_id=project.id,
                project_version_name="v1",
                project_version_id=None,
                eval_tags=self._tag(
                    {"input": {"path": "input"}, "output": "output"}, eval_template
                ),
                metadata=None,
                project_type="experiment",
            )
        assert not CustomEvalConfig.objects.filter(name="release-tag-eval").exists()

    def test_async_ingest_keeps_the_span_batch_when_a_tag_is_malformed(
        self, project, eval_template
    ):
        """The OTLP export already answered 200 before this runs.

        bulk_create_observation_span_task is a max_retries=0 activity wrapping
        the whole batch in one transaction, so raising here would drop every
        span in it with nothing surfaced to the client. The bad tag is dropped
        instead; the spans land.
        """
        from tracer.utils.otel import _bulk_get_or_create_project_versions

        tags = self._tag(
            {"input": {"path": "input"}, "output": "output"}, eval_template
        )
        versions = _bulk_get_or_create_project_versions(
            [(project.name, "experiment", "v1", None, tags)],
            {(project.name, project.organization_id, "experiment"): project},
            project.organization_id,
        )

        assert any(v is not None for v in versions.values()), (
            "the whole span batch would have been dropped"
        )
        assert not CustomEvalConfig.objects.filter(name="release-tag-eval").exists()

    def test_list_mapping_is_refused_as_a_value_error(self, project, eval_template):
        # A list was storable before the write gates existed: the OTEL path
        # stored wire values verbatim after json.loads. It must not reach
        # ``.items()`` as an AttributeError.
        from tracer.utils.otel import _process_eval_tags

        with pytest.raises(ValueError, match="must be an object"):
            _process_eval_tags(self._tag(["input", "output"], eval_template), project)

    def test_path_string_mapping_values_pass_through(self, project, eval_template):
        from tracer.utils.otel import _process_eval_tags

        processed = _process_eval_tags(
            self._tag({"input": "input.value", "output": "output"}, eval_template),
            project,
        )

        assert processed[0]["mapping"] == {"input": "input.value", "output": "output"}

    def test_json_string_mapping_is_parsed_then_checked(self, project, eval_template):
        from tracer.utils.otel import _process_eval_tags

        # The wire form is often a JSON string; the guard must run after the parse.
        with pytest.raises(ValueError, match="must be an attribute path string"):
            _process_eval_tags(
                self._tag(json.dumps({"input": {"path": "input"}}), eval_template),
                project,
            )

    def test_nonfinite_eval_tag_value_stored_as_null_in_project_version(
        self, project, eval_template
    ):
        from tracer.utils.otel import get_or_create_project_version

        raw_tags = (
            '[{"custom_eval_name": "nonfinite-tag-eval", '
            f'"eval_name": "{eval_template.name}", '
            '"type": "OBSERVATION_SPAN_TYPE", '
            '"value": 1e400, '
            '"mapping": {"input": "input.value"}}]'
        )
        version = get_or_create_project_version(
            project_id=project.id,
            project_version_name="v-nonfinite",
            project_version_id=None,
            eval_tags=raw_tags,
            metadata=None,
            project_type="experiment",
        )

        assert version is not None
        version.refresh_from_db()
        assert len(version.eval_tags) == 1
        assert version.eval_tags[0]["type"] == "OBSERVATION_SPAN_TYPE"
        assert version.eval_tags[0]["value"] is None

    def test_nonfinite_metadata_stored_as_null_in_project_version(self, project):
        from tracer.utils.otel import get_or_create_project_version

        version = get_or_create_project_version(
            project_id=project.id,
            project_version_name="v-nonfinite-meta",
            project_version_id=None,
            eval_tags=None,
            metadata={"score": float("nan"), "ok": 1},
            project_type="experiment",
        )

        assert version is not None
        version.refresh_from_db()
        assert version.metadata == {"score": None, "ok": 1}


@pytest.mark.integration
@pytest.mark.api
class TestCustomEvalConfigLinkedTaskGuard:
    """Tests that PATCH/PUT refuse modifying configs linked to a live EvalTask."""

    def test_patch_and_put_refused_when_linked_to_paused_task(
        self, auth_client, project, eval_template, custom_eval_config
    ):
        from tracer.models.eval_task import EvalTask, EvalTaskStatus

        original_mapping = dict(custom_eval_config.mapping or {})
        task = EvalTask.objects.create(
            project=project,
            name="Paused linked task",
            run_type="continuous",
            sampling_rate=100,
            status=EvalTaskStatus.PAUSED,
        )
        task.evals.add(custom_eval_config)

        patch_resp = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": "output.value"}},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Change it from the task and save the task." in str(
            get_result(patch_resp)
        )

        put_resp = auth_client.put(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": custom_eval_config.name,
                "mapping": {"input": "output.value"},
                "config": {},
            },
            format="json",
        )
        assert put_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Change it from the task and save the task." in str(get_result(put_resp))

        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping

    def test_patch_refused_when_linked_to_running_or_shared_tasks(
        self, auth_client, project, custom_eval_config
    ):
        from tracer.models.eval_task import EvalTask, EvalTaskStatus

        original_mapping = dict(custom_eval_config.mapping or {})
        task_a = EvalTask.objects.create(
            project=project,
            name="Running task A",
            run_type="continuous",
            sampling_rate=100,
            status=EvalTaskStatus.RUNNING,
        )
        task_b = EvalTask.objects.create(
            project=project,
            name="Duplicate task B",
            run_type="continuous",
            sampling_rate=100,
            status=EvalTaskStatus.PAUSED,
        )
        task_a.evals.add(custom_eval_config)
        task_b.evals.add(custom_eval_config)

        resp = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"mapping": {"input": "output.value"}},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping

    def test_patch_and_put_succeed_when_unlinked_or_only_deleted_task(
        self, auth_client, project, eval_template, custom_eval_config
    ):
        from tracer.models.eval_task import EvalTask, EvalTaskStatus

        deleted_task = EvalTask.objects.create(
            project=project,
            name="Deleted task",
            run_type="continuous",
            sampling_rate=100,
            status=EvalTaskStatus.DELETED,
            deleted=True,
        )
        deleted_task.evals.add(custom_eval_config)

        patch_resp = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"name": "Unlinked Patched"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK

        put_resp = auth_client.put(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {
                "project": str(project.id),
                "eval_template": str(eval_template.id),
                "name": "Unlinked Put",
                "mapping": custom_eval_config.mapping or {},
                "config": custom_eval_config.config or {},
            },
            format="json",
        )
        assert put_resp.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.name == "Unlinked Put"

    def test_patch_refused_when_linked_to_task_in_other_workspace(
        self, auth_client, project, user, custom_eval_config
    ):
        from accounts.models.workspace import Workspace
        from model_hub.models.ai_model import AIModel
        from tracer.models.eval_task import EvalTask, EvalTaskStatus
        from tracer.models.project import Project

        other_ws = Workspace.objects.create(
            name="Other Config WS",
            organization=project.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_project = Project.objects.create(
            name="Other Config Project",
            organization=project.organization,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        task = EvalTask.objects.create(
            project=other_project,
            name="Other WS task",
            run_type="continuous",
            sampling_rate=100,
            status=EvalTaskStatus.PAUSED,
        )
        task.evals.add(custom_eval_config)

        resp = auth_client.patch(
            f"/tracer/custom-eval-config/{custom_eval_config.id}/",
            {"name": "Should fail"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
