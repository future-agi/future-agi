"""
Tests for Phase 3: Single Eval Creation API.

Covers:
- Validation (name format, instructions variables, output type, choice_scores)
- Successful creation with different output types
- Duplicate name rejection
"""

from types import SimpleNamespace

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine.formatting import format_eval_value
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.views.separate_evals import (
    _imported_eval_name,
    _user_eval_name_error,
    _user_eval_name_error_response,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context
from tfc.utils.api_errors import ApiErrorCode

# =============================================================================
# E2E API Tests: EvalTemplateCreateV2View
# =============================================================================


CREATE_V2_URL = "/model-hub/eval-templates/create-v2/"


def _valid_payload(**overrides):
    """Base valid payload for creating an eval."""
    payload = {
        "name": "my-test-eval",
        "eval_type": "llm",
        "instructions": "Evaluate if {{response}} matches {{expected}}.",
        "model": "turing_large",
        "output_type": "pass_fail",
        "pass_threshold": 0.5,
        "description": "A test eval",
        "tags": ["test"],
        "check_internet": False,
    }
    payload.update(overrides)
    return payload


@pytest.mark.e2e
@pytest.mark.django_db
class TestEvalTemplateCreateV2API:
    url = CREATE_V2_URL

    # --- Happy path ---

    def test_create_pass_fail_eval(self, auth_client):
        """Create a Pass/Fail eval successfully."""
        response = auth_client.post(self.url, _valid_payload(), format="json")
        assert response.status_code == 200
        assert response.data["status"] is True
        result = response.data["result"]
        assert "id" in result
        assert result["name"] == "my-test-eval"
        assert result["version"] == "V1"

        # Verify DB record
        template = EvalTemplate.objects.get(id=result["id"])
        assert template.output_type_normalized == "pass_fail"
        assert template.pass_threshold == 0.5
        assert template.choice_scores is None

    @pytest.mark.parametrize("eval_type", ["agent", "llm"])
    def test_the_inputs_keep_the_order_of_the_instructions(
        self, auth_client, eval_type
    ):
        names = [f"picture_{n}" for n in (7, 3, 9, 1, 8, 2)]
        text = " ".join(f"{{{{{name}}}}}" for name in [*names, names[0]])
        response = auth_client.post(
            self.url,
            _valid_payload(eval_type=eval_type, instructions=text),
            format="json",
        )
        assert response.status_code == 200, response.data
        template = EvalTemplate.objects.get(id=response.data["result"]["id"])
        assert template.config["required_keys"] == names

    def test_create_percentage_eval(self, auth_client):
        """Create a Percentage eval successfully."""
        response = auth_client.post(
            self.url,
            _valid_payload(output_type="percentage", pass_threshold=0.7),
            format="json",
        )
        assert response.status_code == 200
        result = response.data["result"]

        template = EvalTemplate.objects.get(id=result["id"])
        assert template.output_type_normalized == "percentage"
        assert template.pass_threshold == 0.7

    @pytest.mark.parametrize(
        "sent, stored",
        [
            ({"Choice 1": 0.5}, None),
            ({"good": 1.0, "bad": 0.0}, {"good": 1.0, "bad": 0.0}),
        ],
        ids=["one_label_is_dropped", "a_real_map_is_kept"],
    )
    def test_create_percentage_eval_choice_scores(self, auth_client, sent, stored):
        """One label would give every item the same score, so it is not saved."""
        response = auth_client.post(
            self.url,
            _valid_payload(output_type="percentage", choice_scores=sent),
            format="json",
        )
        assert response.status_code == 200
        template = EvalTemplate.objects.get(id=response.data["result"]["id"])
        assert template.config["output"] == "score"
        assert template.choice_scores == stored
        assert template.config["choice_scores"] == stored
        assert template.choices == list(stored or {})
        version = EvalTemplateVersion.objects.get(eval_template=template)
        assert version.choice_scores == stored

        # What a run of the saved eval makes of a judge's number.
        if stored is None:
            result = {"output": "score", "metrics": [{"id": "score", "value": 0.9}]}
            assert format_eval_value(result, template) == 0.9

    def test_create_deterministic_eval(self, auth_client):
        """Create a Deterministic Choices eval with choice_scores.

        Note: DRF camelCase middleware transforms dict keys in request body,
        so choice labels get lowercased with underscore prefix in the DB.
        Use lowercase keys in choice_scores to avoid this transformation.
        """
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="deterministic-eval",
                output_type="deterministic",
                choice_scores={"yes": 1.0, "no": 0.0, "maybe": 0.5},
                pass_threshold=0.6,
            ),
            format="json",
        )
        assert response.status_code == 200
        result = response.data["result"]

        template = EvalTemplate.objects.get(id=result["id"])
        assert template.output_type_normalized == "deterministic"
        assert template.choice_scores == {"yes": 1.0, "no": 0.0, "maybe": 0.5}
        assert template.pass_threshold == 0.6

    @pytest.mark.parametrize(
        "choices",
        [
            {"Yes": 1.0, "yes": 0.0},
            {"Yes": 1.0, "Yes ": 0.0},
            {"Only": 1.0},
        ],
    )
    def test_create_rejects_duplicate_or_single_choices(self, auth_client, choices):
        response = auth_client.post(
            self.url,
            _valid_payload(
                name=f"invalid-choice-{abs(hash(str(choices)))}",
                output_type="deterministic",
                choice_scores=choices,
            ),
            format="json",
        )
        assert response.status_code == 400
        assert not EvalTemplate.objects.filter(
            name__startswith="invalid-choice-"
        ).exists()

    def test_create_sets_backward_compat_fields(self, auth_client):
        """New eval also sets backward-compatible config fields."""
        response = auth_client.post(self.url, _valid_payload(), format="json")
        assert response.status_code == 200
        result = response.data["result"]

        template = EvalTemplate.objects.get(id=result["id"])
        assert template.config["output"] == "Pass/Fail"
        assert "response" in template.config["required_keys"]
        assert "expected" in template.config["required_keys"]
        assert template.criteria == "Evaluate if {{response}} matches {{expected}}."
        # Backward compat fields
        assert template.config.get("custom_eval") is True
        assert template.config.get("rule_prompt") == template.criteria

    def test_create_creates_v1_version(self, auth_client):
        """Creating an eval should also create a V1 version."""
        from model_hub.models.evals_metric import EvalTemplateVersion

        response = auth_client.post(
            self.url, _valid_payload(name="versioned-eval"), format="json"
        )
        assert response.status_code == 200
        template_id = response.data["result"]["id"]

        versions = EvalTemplateVersion.objects.filter(eval_template_id=template_id)
        assert versions.count() == 1
        assert versions.first().version_number == 1
        assert versions.first().is_default is True

    def test_create_deterministic_sets_choices_map(self, auth_client):
        """Deterministic eval sets choices_map for backward compat."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="choices-eval",
                output_type="deterministic",
                choice_scores={"yes": 1.0, "no": 0.0, "maybe": 0.5},
            ),
            format="json",
        )
        assert response.status_code == 200
        template = EvalTemplate.objects.get(id=response.data["result"]["id"])
        assert "choices_map" in template.config
        assert template.config["choices_map"]["yes"] == "pass"
        assert template.config["choices_map"]["no"] == "fail"
        assert template.config["choices_map"]["maybe"] == "neutral"
        assert isinstance(template.choices, list)
        assert template.multi_choice is False
        assert template.config["multi_choice"] is False

    def test_create_with_tags(self, auth_client):
        """Tags are stored in eval_tags."""
        response = auth_client.post(
            self.url,
            _valid_payload(tags=["safety", "llm"]),
            format="json",
        )
        assert response.status_code == 200
        result = response.data["result"]

        template = EvalTemplate.objects.get(id=result["id"])
        assert "safety" in template.eval_tags
        assert "llm" in template.eval_tags

    # --- Validation: Name ---

    def test_create_uppercase_name_rejected(self, auth_client):
        """Names with uppercase letters are rejected."""
        response = auth_client.post(
            self.url,
            _valid_payload(name="MyEval"),
            format="json",
        )
        assert response.status_code == 400

    def test_create_name_with_spaces_rejected(self, auth_client):
        """Names with spaces are rejected."""
        response = auth_client.post(
            self.url,
            _valid_payload(name="my eval"),
            format="json",
        )
        assert response.status_code == 400

    def test_create_name_starting_with_hyphen_rejected(self, auth_client):
        response = auth_client.post(
            self.url,
            _valid_payload(name="-my-eval"),
            format="json",
        )
        assert response.status_code == 400

    def test_create_duplicate_name_rejected(self, auth_client):
        """Duplicate names within org are rejected."""
        first = auth_client.post(
            self.url, _valid_payload(name="unique-eval"), format="json"
        )
        assert first.status_code == 200
        first_id = first.data["result"]["id"]

        response = auth_client.post(
            self.url, _valid_payload(name="unique-eval"), format="json"
        )
        assert response.status_code == 400
        assert response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
        assert response.data["result"] == "An evaluation with this name already exists."
        assert response.data["existing_template_id"] == first_id

    def test_create_duplicate_name_with_visible_system_template_returns_id(
        self, auth_client
    ):
        system_template = EvalTemplate.no_workspace_objects.create(
            name="visible-system-eval",
            organization=None,
            workspace=None,
            owner=OwnerChoices.SYSTEM.value,
            config={},
            visible_ui=True,
        )
        response = auth_client.post(
            self.url, _valid_payload(name="visible-system-eval"), format="json"
        )
        assert response.status_code == 400
        assert response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
        assert response.data["result"] == "An evaluation with this name already exists."
        assert response.data["existing_template_id"] == str(system_template.id)

    def test_create_duplicate_name_with_hidden_user_template_omits_id(
        self, auth_client, organization, workspace
    ):
        EvalTemplate.no_workspace_objects.create(
            name="hidden-user-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            visible_ui=False,
        )
        response = auth_client.post(
            self.url, _valid_payload(name="hidden-user-eval"), format="json"
        )
        assert response.status_code == 400
        assert response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
        assert response.data["result"] == "An evaluation with this name already exists."
        assert "existing_template_id" not in response.data

    def test_create_duplicate_name_with_hidden_system_template_omits_id(
        self, auth_client
    ):
        EvalTemplate.no_workspace_objects.create(
            name="hidden-system-eval",
            organization=None,
            workspace=None,
            owner=OwnerChoices.SYSTEM.value,
            config={},
            visible_ui=False,
        )
        response = auth_client.post(
            self.url, _valid_payload(name="hidden-system-eval"), format="json"
        )
        assert response.status_code == 400
        assert response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
        assert response.data["result"] == "An evaluation with this name already exists."
        assert "existing_template_id" not in response.data

    def test_duplicate_name_in_unreadable_workspace_omits_id(
        self, organization, workspace, user
    ):
        other_workspace = Workspace.objects.create(
            name="Other Eval Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        existing = EvalTemplate.no_workspace_objects.create(
            name="other-ws-hidden-id",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            visible_ui=True,
        )
        member = User.objects.create_user(
            email="eval-name-member@example.com",
            password="test-password-123!",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=member,
            organization=organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "is_active": True,
            },
        )

        with restored_workspace_context(
            workspace=None,
            organization=None,
            user=None,
            no_workspace_access=False,
        ):
            other_ws_request = SimpleNamespace(
                user=user, organization=organization, workspace=other_workspace
            )
            other_ws_error = _user_eval_name_error(
                existing.name, organization, request=other_ws_request
            )
            assert other_ws_error is not None
            assert other_ws_error.code == ApiErrorCode.EVAL_NAME_EXISTS
            assert (
                other_ws_error.message == "An evaluation with this name already exists."
            )
            assert other_ws_error.existing_template_id is None
            other_ws_response = _user_eval_name_error_response(other_ws_error)
            assert other_ws_response.status_code == 400
            assert other_ws_response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
            assert "existing_template_id" not in other_ws_response.data

            no_ws_request = SimpleNamespace(
                user=member, organization=organization, workspace=None
            )
            no_ws_error = _user_eval_name_error(
                existing.name, organization, request=no_ws_request
            )
            assert no_ws_error is not None
            assert no_ws_error.code == ApiErrorCode.EVAL_NAME_EXISTS
            assert no_ws_error.existing_template_id is None

    def test_update_duplicate_name_returns_code_and_respects_visibility(
        self, auth_client, organization, workspace
    ):
        created = auth_client.post(
            self.url, _valid_payload(name="editable-eval"), format="json"
        )
        assert created.status_code == 200
        editable_id = created.data["result"]["id"]

        visible_taken = EvalTemplate.no_workspace_objects.create(
            name="visible-taken-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            visible_ui=True,
        )
        EvalTemplate.no_workspace_objects.create(
            name="hidden-taken-eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            visible_ui=False,
        )

        visible_response = auth_client.put(
            f"/model-hub/eval-templates/{editable_id}/update/",
            {"name": "visible-taken-eval"},
            format="json",
        )
        assert visible_response.status_code == 400
        assert visible_response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
        assert (
            visible_response.data["result"]
            == "An evaluation with this name already exists."
        )
        assert visible_response.data["existing_template_id"] == str(visible_taken.id)

        hidden_response = auth_client.put(
            f"/model-hub/eval-templates/{editable_id}/update/",
            {"name": "hidden-taken-eval"},
            format="json",
        )
        assert hidden_response.status_code == 400
        assert hidden_response.data["code"] == ApiErrorCode.EVAL_NAME_EXISTS.value
        assert (
            hidden_response.data["result"]
            == "An evaluation with this name already exists."
        )
        assert "existing_template_id" not in hidden_response.data

    def test_imported_eval_name_disambiguates_existing_name(
        self, organization, workspace
    ):
        EvalTemplate.no_workspace_objects.create(
            name="import-clash",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            visible_ui=True,
        )
        assert _imported_eval_name("import-clash", organization) == (
            "import-clash-imported"
        )
        assert _imported_eval_name("Bad Name", organization) == "Bad Name"

    # --- Validation: Instructions ---

    def test_create_no_variables_rejected(self, auth_client):
        """Instructions without template variables are rejected."""
        response = auth_client.post(
            self.url,
            _valid_payload(instructions="No variables here."),
            format="json",
        )
        assert response.status_code == 400
        assert "template variable" in str(response.data["result"]).lower()

    def test_create_empty_instructions_rejected(self, auth_client):
        """Empty instructions are rejected."""
        response = auth_client.post(
            self.url,
            _valid_payload(instructions=""),
            format="json",
        )
        assert response.status_code == 400

    def test_create_variable_only_in_user_message_accepted(self, auth_client):
        """LLM eval with the variable in a User turn (plain-text System) is
        accepted. The old gate scanned only req.instructions (mirrored the
        System turn) and rejected this payload."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="var-in-user-turn-eval",
                instructions="Judge the answer.",
                messages=[
                    {"role": "system", "content": "Judge the answer."},
                    {"role": "user", "content": "Input: {{input}}"},
                ],
            ),
            format="json",
        )
        assert response.status_code == 200, response.data

    def test_create_variable_only_in_assistant_message_accepted(self, auth_client):
        """Same widened-gate coverage for a variable that lives in the
        Assistant turn only."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="var-in-assistant-turn-eval",
                instructions="Judge the answer.",
                messages=[
                    {"role": "system", "content": "Judge the answer."},
                    {"role": "user", "content": "See the reply."},
                    {"role": "assistant", "content": "Expected: {{expected}}"},
                ],
            ),
            format="json",
        )
        assert response.status_code == 200, response.data

    def test_create_no_variables_in_any_turn_still_rejected(self, auth_client):
        """Widening the scan must not open a hole: an LLM eval with no
        template variable anywhere (instructions or messages) still fails."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="no-vars-any-turn-eval",
                instructions="Judge the answer.",
                messages=[
                    {"role": "system", "content": "Judge the answer."},
                    {"role": "user", "content": "Plain text with no braces."},
                ],
            ),
            format="json",
        )
        assert response.status_code == 400
        assert "template variable" in str(response.data["result"]).lower()

    # --- Validation: Scoring ---

    def test_create_deterministic_without_choices_rejected(self, auth_client):
        """Deterministic output_type requires choice_scores."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="no-choices-eval",
                output_type="deterministic",
                choice_scores=None,
            ),
            format="json",
        )
        assert response.status_code == 400
        assert "choice_scores" in str(response.data["result"]).lower()

    def test_create_choice_scores_out_of_range_rejected(self, auth_client):
        """Choice scores outside 0-1 are rejected."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="bad-choices-eval",
                output_type="deterministic",
                choice_scores={"yes": 1.5, "no": -0.1},
            ),
            format="json",
        )
        assert response.status_code == 400

    def test_create_pass_threshold_out_of_range_rejected(self, auth_client):
        """Pass threshold outside 0-1 is rejected."""
        response = auth_client.post(
            self.url,
            _valid_payload(pass_threshold=1.5),
            format="json",
        )
        assert response.status_code == 400

    # --- Agent eval creation ---

    def test_create_agent_eval(self, auth_client):
        """Agent evals route to AgentEvaluator and persist agent-specific config."""
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="agent-eval",
                eval_type="agent",
                mode="quick",
                tools={"internet": True, "connectors": []},
                knowledge_bases=[],
                data_injection={"variables_only": True},
                summary={"type": "short"},
            ),
            format="json",
        )
        assert response.status_code == 200
        template = EvalTemplate.objects.get(id=response.data["result"]["id"])
        assert template.eval_type == "agent"
        assert template.config["eval_type_id"] == "AgentEvaluator"
        assert template.config["agent_mode"] == "quick"
        assert template.config["tools"] == {"internet": True, "connectors": []}
        assert template.config["knowledge_bases"] == []
        assert template.config["summary"] == {"type": "short"}
        assert template.config["rule_prompt"] == template.criteria

    # --- Draft creation (TH-4076) ---

    def test_create_draft_snake_case(self, auth_client):
        """is_draft=true skips name + instructions validation and returns a
        temp-named draft template."""
        response = auth_client.post(
            self.url,
            {
                "is_draft": True,
                "eval_type": "agent",
                "output_type": "pass_fail",
                "model": "turing_large",
                "pass_threshold": 0.5,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        result = response.data["result"]
        assert result["name"].startswith("draft-")
        template = EvalTemplate.objects.get(id=result["id"])
        assert template.name.startswith("draft-")

    def test_create_draft_rejects_camel_case_alias(self, auth_client):
        """isDraft must be rejected — camelCase aliases were removed in
        f930da68a; the frontend strips response-added camel twins before
        sending request bodies, so the wire contract is snake_case-only
        (TH-4076)."""
        response = auth_client.post(
            self.url,
            {
                "isDraft": True,
                "eval_type": "agent",
                "output_type": "pass_fail",
                "model": "turing_large",
                "pass_threshold": 0.5,
            },
            format="json",
        )
        assert response.status_code == 400, response.data
        assert response.data["details"] == {"isDraft": ["Unknown field."]}

    # --- Code eval creation ---

    def test_create_code_eval(self, auth_client):
        """Code evals route to CustomCodeEval and store code + language."""
        code = "def evaluate(response, expected):\n    return response == expected\n"
        response = auth_client.post(
            self.url,
            _valid_payload(
                name="code-eval",
                eval_type="code",
                instructions="",
                code=code,
                code_language="python",
            ),
            format="json",
        )
        assert response.status_code == 200
        template = EvalTemplate.objects.get(id=response.data["result"]["id"])
        assert template.eval_type == "code"
        assert template.config["eval_type_id"] == "CustomCodeEval"
        assert template.config["code"] == code
        assert template.config["language"] == "python"


@pytest.mark.django_db
@pytest.mark.parametrize("eval_type", ["llm", "agent"])
def test_create_keeps_multi_choice(auth_client, eval_type):
    """A choices eval created as multi-choice stays one, as an update saves
    it: on the template, in its config and in V1's snapshot."""
    from model_hub.models.evals_metric import EvalTemplateVersion

    response = auth_client.post(
        CREATE_V2_URL,
        _valid_payload(
            name=f"multi-{eval_type}",
            eval_type=eval_type,
            output_type="deterministic",
            choice_scores={"yes": 1.0, "no": 0.0, "maybe": 0.5},
            multi_choice=True,
        ),
        format="json",
    )
    assert response.status_code == 200, response.data
    template = EvalTemplate.objects.get(id=response.data["result"]["id"])
    assert template.multi_choice is True
    assert template.config["multi_choice"] is True
    version = EvalTemplateVersion.objects.get(eval_template=template)
    assert version.config_snapshot["multi_choice"] is True


# =============================================================================
# E2E API Tests: DuplicateEvalTemplateView
# =============================================================================


@pytest.mark.e2e
@pytest.mark.django_db
class TestDuplicateEvalTemplateAPI:
    create_url = "/model-hub/eval-templates/create-v2/"
    url = "/model-hub/duplicate-eval-template/"

    def _create_eval(self, auth_client, name):
        response = auth_client.post(
            self.create_url,
            {
                "name": name,
                "eval_type": "llm",
                "instructions": "Evaluate if {{response}} matches {{expected}}.",
                "model": "turing_large",
                "output_type": "pass_fail",
                "pass_threshold": 0.5,
                "tags": ["test"],
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        return response.data["result"]["id"]

    def test_duplicate_returns_eval_template_id(self, auth_client):
        """Duplicate returns the new template's id under `eval_template_id` —
        the key the eval detail page reads to navigate to the copy."""
        src_id = self._create_eval(auth_client, "dup-source")
        response = auth_client.post(
            self.url,
            {"eval_template_id": src_id, "name": "dup-source-copy-1"},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert response.data["status"] is True
        new_id = response.data["result"]["eval_template_id"]
        assert new_id
        assert new_id != src_id
        assert EvalTemplate.objects.get(id=new_id).name == "dup-source-copy-1"

    def test_duplicate_rejects_existing_name(self, auth_client):
        """A name that already exists is rejected, so the copy name must be unique."""
        src_id = self._create_eval(auth_client, "dup-dupe")
        first = auth_client.post(
            self.url,
            {"eval_template_id": src_id, "name": "dup-dupe-copy"},
            format="json",
        )
        assert first.status_code == 200, first.data
        again = auth_client.post(
            self.url,
            {"eval_template_id": src_id, "name": "dup-dupe-copy"},
            format="json",
        )
        assert again.status_code == 400
