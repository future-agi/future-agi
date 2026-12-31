"""
Tests for Phase 1: Eval List & Navigation API.

Covers:
- Unit tests for derive_eval_type, derive_output_type, get_created_by_name
- E2E API tests for EvalTemplateListView and EvalTemplateBulkDeleteView
"""

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_list import (
    build_eval_list_queryset,
    derive_eval_type,
    derive_output_type,
    get_created_by_name,
)

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def system_eval_template(organization, workspace):
    """System-owned eval template (LLM type, Pass/Fail output)."""
    return EvalTemplate.no_workspace_objects.create(
        name="hallucination_check",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        config={"output": "Pass/Fail", "eval_type_id": "CustomPromptEvaluator"},
        eval_tags=["llm", "safety"],
        visible_ui=True,
    )


@pytest.fixture
def user_eval_template(organization, workspace, user):
    """User-owned eval template (code type, score output)."""
    return EvalTemplate.no_workspace_objects.create(
        name="user_custom_eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={"output": "score", "eval_type_id": "Regex"},
        eval_tags=["code", "function"],
        visible_ui=True,
    )


@pytest.fixture
def agent_eval_template(organization, workspace):
    """User-owned agent eval template."""
    return EvalTemplate.no_workspace_objects.create(
        name="agent_quality_eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        config={"output": "choices", "eval_type_id": "AgentEval"},
        eval_tags=["agent", "agentic"],
        visible_ui=True,
    )


@pytest.fixture
def multiple_eval_templates(organization, workspace):
    """Create multiple eval templates for pagination/filter tests."""
    templates = []
    for i in range(5):
        templates.append(
            EvalTemplate.no_workspace_objects.create(
                name=f"eval_template_{i}",
                organization=organization,
                workspace=workspace,
                owner=OwnerChoices.USER.value,
                config={"output": "score"},
                eval_tags=["llm"],
                visible_ui=True,
            )
        )
    return templates


# =============================================================================
# Unit Tests: derive_eval_type
# =============================================================================


@pytest.mark.unit
class TestDeriveEvalType:
    def test_llm_from_eval_type_id(self, system_eval_template):
        """Template with LLM eval_type_id should return 'llm'."""
        assert derive_eval_type(system_eval_template) == "llm"

    def test_code_from_eval_type_id(self, user_eval_template):
        """Template with function eval_type_id should return 'code'."""
        assert derive_eval_type(user_eval_template) == "code"

    def test_agent_from_tags(self, agent_eval_template):
        """Template with agent tags should return 'agent'."""
        assert derive_eval_type(agent_eval_template) == "agent"

    def test_default_llm(self, db, organization):
        """Template with no tags or eval_type_id should default to 'llm'."""
        template = EvalTemplate.no_workspace_objects.create(
            name="bare_template",
            organization=organization,
            owner=OwnerChoices.USER.value,
            config={},
            eval_tags=[],
            visible_ui=True,
        )
        assert derive_eval_type(template) == "llm"

    def test_code_from_tags_only(self, db, organization):
        """Template with code tags but no eval_type_id should return 'code'."""
        template = EvalTemplate.no_workspace_objects.create(
            name="code_tagged",
            organization=organization,
            owner=OwnerChoices.USER.value,
            config={},
            eval_tags=["function"],
            visible_ui=True,
        )
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(eval_type="")
        template.refresh_from_db()
        assert derive_eval_type(template) == "code"

    def test_deterministic_evaluator_is_llm(self, db, organization):
        """DeterministicEvaluator is LLM-based (uses LLM with structured output), not code."""
        template = EvalTemplate.no_workspace_objects.create(
            name="deterministic_test",
            organization=organization,
            owner=OwnerChoices.USER.value,
            config={"eval_type_id": "DeterministicEvaluator"},
            eval_tags=["FUTURE_EVALS", "LLMS"],
            visible_ui=True,
        )
        assert derive_eval_type(template) == "llm"

    def test_precision_at_k_is_code(self, db, organization):
        """PrecisionAtK is a function/code eval (deterministic scoring)."""
        template = EvalTemplate.no_workspace_objects.create(
            name="precision_test",
            organization=organization,
            owner=OwnerChoices.USER.value,
            config={"eval_type_id": "PrecisionAtK"},
            eval_tags=["FUNCTION", "RAG"],
            visible_ui=True,
        )
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(eval_type="")
        template.refresh_from_db()
        assert derive_eval_type(template) == "code"


# =============================================================================
# Unit Tests: derive_output_type
# =============================================================================


@pytest.mark.unit
class TestDeriveOutputType:
    def test_pass_fail(self, system_eval_template):
        """Config output 'Pass/Fail' -> 'pass_fail'."""
        assert derive_output_type(system_eval_template) == "pass_fail"

    def test_score(self, user_eval_template):
        """Config output 'score' -> 'percentage'."""
        assert derive_output_type(user_eval_template) == "percentage"

    def test_prefers_normalized_output_type(self, user_eval_template):
        """Dedicated scoring field is canonical when present."""
        user_eval_template.output_type_normalized = "pass_fail"
        user_eval_template.config = {"output": "score"}
        assert derive_output_type(user_eval_template) == "pass_fail"

    def test_choices(self, agent_eval_template):
        """Config output 'choices' -> 'deterministic'."""
        assert derive_output_type(agent_eval_template) == "deterministic"

    def test_empty_config(self, db, organization):
        """Empty config should default to 'percentage'."""
        template = EvalTemplate.no_workspace_objects.create(
            name="empty_config",
            organization=organization,
            owner=OwnerChoices.USER.value,
            config={},
            eval_tags=[],
            visible_ui=True,
        )
        assert derive_output_type(template) == "percentage"


# =============================================================================
# Unit Tests: get_created_by_name
# =============================================================================


@pytest.mark.unit
class TestGetCreatedByName:
    def test_system_owner(self, system_eval_template):
        """System-owned template should return 'System'."""
        assert get_created_by_name(system_eval_template) == "System"

    def test_user_owner_without_evaluator(self, user_eval_template, organization):
        """User-owned template without creator metadata falls back to org name."""
        assert get_created_by_name(user_eval_template) == organization.display_name


# =============================================================================
# E2E API Tests: EvalTemplateListView
# =============================================================================


@pytest.mark.django_db
def test_exact_name_lookup_can_resolve_hidden_system_eval(organization, workspace):
    hidden = EvalTemplate.no_workspace_objects.create(
        name="equals",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        config={"output": "Pass/Fail", "eval_type_id": "Equals"},
        visible_ui=False,
    )

    default_names = set(
        build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            owner_filter="all",
        ).values_list("name", flat=True)
    )
    exact_names = set(
        build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            owner_filter="all",
            filters={"names": ["equals"]},
        ).values_list("name", flat=True)
    )

    assert hidden.name not in default_names
    assert exact_names == {hidden.name}


@pytest.mark.e2e
@pytest.mark.django_db
class TestEvalTemplateListAPI:
    url = "/model-hub/eval-templates/list/"

    def test_list_default(self, auth_client, system_eval_template, user_eval_template):
        """Default list returns both system and user templates."""
        response = auth_client.post(self.url, {}, format="json")
        assert response.status_code == 200
        data = response.data
        assert data["status"] is True
        result = data["result"]
        assert "items" in result
        assert "total" in result
        assert "page" in result
        assert "page_size" in result
        # Should find at least the user template (system templates may not have org)
        assert result["total"] >= 1

    def test_list_internal_error_is_sanitized_500(self, auth_client, monkeypatch):
        private_error = "private eval-list query and stack"

        def fail(*_args, **_kwargs):
            raise RuntimeError(private_error)

        monkeypatch.setattr(
            "model_hub.utils.eval_list.build_eval_list_queryset",
            fail,
        )

        response = auth_client.post(self.url, {}, format="json")

        assert response.status_code == 500
        rendered = response.content.decode()
        assert "Evaluations could not be loaded" in rendered
        assert private_error not in rendered

    def test_list_charts_internal_error_is_sanitized_500(
        self, auth_client, monkeypatch
    ):
        private_error = "private eval-chart query and stack"

        def fail(*_args, **_kwargs):
            raise RuntimeError(private_error)

        monkeypatch.setattr(
            "model_hub.views.separate_evals.read_eval_list_charts",
            fail,
        )

        response = auth_client.post(
            "/model-hub/eval-templates/list-charts/",
            {"template_ids": []},
            format="json",
        )

        assert response.status_code == 500
        rendered = response.content.decode()
        assert "Evaluation charts could not be loaded" in rendered
        assert private_error not in rendered

    def test_list_response_shape(self, auth_client, user_eval_template):
        """Verify each item has all required fields.

        Note: response.data returns snake_case keys (pre-rendering).
        The camelCase middleware converts at HTTP level, not in test client.
        """
        response = auth_client.post(self.url, {}, format="json")
        assert response.status_code == 200
        items = response.data["result"]["items"]
        assert len(items) >= 1

        item = items[0]
        required_fields = [
            "id",
            "name",
            "template_type",
            "eval_type",
            "output_type",
            "owner",
            "created_by_name",
            "version_count",
            "current_version",
            "last_updated",
            "thirty_day_chart",
            "thirty_day_error_rate",
            "thirty_day_run_count",
            "tags",
        ]
        for field in required_fields:
            assert field in item, f"Missing field: {field}"

    def test_list_search(self, auth_client, user_eval_template, agent_eval_template):
        """Search filter returns matching templates."""
        response = auth_client.post(self.url, {"search": "user_custom"}, format="json")
        assert response.status_code == 200
        items = response.data["result"]["items"]
        for item in items:
            assert "user_custom" in item["name"].lower()

    def test_list_owner_filter_user(
        self, auth_client, system_eval_template, user_eval_template
    ):
        """owner_filter='user' excludes system templates."""
        response = auth_client.post(self.url, {"owner_filter": "user"}, format="json")
        assert response.status_code == 200
        items = response.data["result"]["items"]
        for item in items:
            assert item["owner"] == "user"

    def test_list_owner_filter_system(
        self, auth_client, system_eval_template, user_eval_template
    ):
        """owner_filter='system' excludes user templates."""
        response = auth_client.post(self.url, {"owner_filter": "system"}, format="json")
        assert response.status_code == 200
        items = response.data["result"]["items"]
        for item in items:
            assert item["owner"] == "system"

    def test_list_pagination(self, auth_client, multiple_eval_templates):
        """Pagination returns correct page size and total."""
        response = auth_client.post(
            self.url, {"page": 0, "page_size": 2}, format="json"
        )
        assert response.status_code == 200
        result = response.data["result"]
        assert len(result["items"]) <= 2
        assert result["total"] >= 5

    def test_list_pagination_page_2(self, auth_client, multiple_eval_templates):
        """Second page returns different items."""
        r1 = auth_client.post(self.url, {"page": 0, "page_size": 2}, format="json")
        r2 = auth_client.post(self.url, {"page": 1, "page_size": 2}, format="json")
        assert r1.status_code == 200
        assert r2.status_code == 200
        ids1 = {item["id"] for item in r1.data["result"]["items"]}
        ids2 = {item["id"] for item in r2.data["result"]["items"]}
        # Pages should not overlap
        assert ids1.isdisjoint(ids2)

    def test_list_sort_by_name_asc(self, auth_client, multiple_eval_templates):
        """sort_by='name', sort_order='asc' returns alphabetical order."""
        response = auth_client.post(
            self.url,
            {"sort_by": "name", "sort_order": "asc", "page_size": 100},
            format="json",
        )
        assert response.status_code == 200
        items = response.data["result"]["items"]
        names = [item["name"] for item in items]
        assert names == sorted(names)

    def test_list_invalid_page_size(self, auth_client):
        """Invalid page_size returns 400."""
        response = auth_client.post(self.url, {"page_size": -1}, format="json")
        assert response.status_code == 400

    def test_list_invalid_page_size_too_large(self, auth_client):
        """page_size > 100 returns 400."""
        response = auth_client.post(self.url, {"page_size": 200}, format="json")
        assert response.status_code == 400

    def test_list_eval_type_fields(
        self, auth_client, user_eval_template, agent_eval_template
    ):
        """Verify eval_type is correctly derived for different templates."""
        response = auth_client.post(self.url, {"page_size": 100}, format="json")
        assert response.status_code == 200
        items = response.data["result"]["items"]
        items_by_name = {item["name"]: item for item in items}

        if "user_custom_eval" in items_by_name:
            assert items_by_name["user_custom_eval"]["eval_type"] == "code"
        if "agent_quality_eval" in items_by_name:
            assert items_by_name["agent_quality_eval"]["eval_type"] == "agent"

    def test_list_creator_fallback_uses_org_name(
        self, auth_client, user_eval_template, organization
    ):
        response = auth_client.post(
            self.url, {"search": user_eval_template.name}, format="json"
        )
        assert response.status_code == 200
        items = response.data["result"]["items"]
        assert len(items) == 1
        assert items[0]["created_by_name"] == organization.display_name

    def test_list_created_by_filter_matches_org_name(
        self, auth_client, user_eval_template, organization
    ):
        response = auth_client.post(
            self.url,
            {
                "owner_filter": "user",
                "filters": {"created_by": [organization.display_name]},
                "page_size": 100,
            },
            format="json",
        )
        assert response.status_code == 200
        item_names = {item["name"] for item in response.data["result"]["items"]}
        assert user_eval_template.name in item_names

    def test_list_version_defaults_no_versions(self, auth_client, user_eval_template):
        """Templates without any version rows fall back to V1 / count=1."""
        response = auth_client.post(self.url, {}, format="json")
        assert response.status_code == 200
        for item in response.data["result"]["items"]:
            assert item["current_version"] == "V1"
            assert item["version_count"] == 1

    def test_list_reflects_default_version(
        self, auth_client, organization, workspace, user
    ):
        """List should reflect the version flagged is_default, not always V1."""
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        template = EvalTemplate.no_workspace_objects.create(
            name="multi_version_eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "score"},
            eval_tags=["llm"],
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=1,
            is_default=False,
            organization=organization,
            workspace=workspace,
        )
        EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=2,
            is_default=True,
            organization=organization,
            workspace=workspace,
        )
        EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=3,
            is_default=False,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.post(
            self.url, {"search": "multi_version_eval"}, format="json"
        )
        assert response.status_code == 200
        items = response.data["result"]["items"]
        assert len(items) == 1
        assert items[0]["current_version"] == "V2"
        assert items[0]["version_count"] == 3

    def test_list_template_type_single(self, auth_client, user_eval_template):
        """All templates should show 'single' until Phase 7."""
        response = auth_client.post(self.url, {}, format="json")
        assert response.status_code == 200
        for item in response.data["result"]["items"]:
            assert item["template_type"] == "single"


# =============================================================================
# E2E API Tests: Negation Filters (TH-4359)
# =============================================================================


@pytest.mark.e2e
@pytest.mark.django_db
class TestEvalListNegationFilters:
    """Tests for ``_not`` filter variants added in TH-4359."""

    url = "/model-hub/eval-templates/list/"

    # --- eval_type_not ---

    def test_eval_type_not_excludes_matching(
        self, auth_client, system_eval_template, user_eval_template, agent_eval_template
    ):
        """eval_type_not=['code'] should exclude code evals, keep llm and agent."""
        response = auth_client.post(
            self.url,
            {"filters": {"eval_type_not": ["code"]}, "page_size": 100},
            format="json",
        )
        assert response.status_code == 200
        items = response.data["result"]["items"]
        eval_types = {item["eval_type"] for item in items}
        assert "code" not in eval_types

    def test_eval_type_not_keeps_non_matching(
        self, auth_client, system_eval_template, user_eval_template, agent_eval_template
    ):
        """eval_type_not=['llm'] should still return code and agent evals."""
        response = auth_client.post(
            self.url,
            {"filters": {"eval_type_not": ["llm"]}, "page_size": 100},
            format="json",
        )
        assert response.status_code == 200
        items = response.data["result"]["items"]
        item_names = {item["name"] for item in items}
        assert user_eval_template.name in item_names
        assert agent_eval_template.name in item_names

    def test_eval_type_not_multiple(
        self, auth_client, system_eval_template, user_eval_template, agent_eval_template
    ):
        """Excluding multiple types leaves only the remaining type."""
        response = auth_client.post(
            self.url,
            {"filters": {"eval_type_not": ["llm", "agent"]}, "page_size": 100},
            format="json",
        )
        assert response.status_code == 200
        items = response.data["result"]["items"]
        for item in items:
            assert item["eval_type"] not in ("llm", "agent")

    # --- created_by_not ---

    def test_created_by_not_excludes_user(
        self, auth_client, organization, workspace, user
    ):
        """created_by_not should exclude evals created by the named user."""
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        keep_tmpl = EvalTemplate.no_workspace_objects.create(
            name="keep_this_eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "score"},
            visible_ui=True,
        )
        exclude_tmpl = EvalTemplate.no_workspace_objects.create(
            name="exclude_this_eval",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "score"},
            visible_ui=True,
        )
        EvalTemplateVersion.objects.create(
            eval_template=keep_tmpl,
            version_number=1,
            is_default=True,
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        from accounts.models import User

        other_user = User.objects.create_user(
            email="other@example.com",
            password="test",
            name="OtherUser",
        )
        EvalTemplateVersion.objects.create(
            eval_template=exclude_tmpl,
            version_number=1,
            is_default=True,
            organization=organization,
            workspace=workspace,
            created_by=other_user,
        )

        response = auth_client.post(
            self.url,
            {
                "owner_filter": "user",
                "filters": {"created_by_not": ["OtherUser"]},
                "page_size": 100,
            },
            format="json",
        )
        assert response.status_code == 200
        item_names = {item["name"] for item in response.data["result"]["items"]}
        assert "exclude_this_eval" not in item_names
        assert "keep_this_eval" in item_names

    # --- Serializer accepts _not fields ---

    def test_serializer_accepts_eval_type_not(self, auth_client):
        response = auth_client.post(
            self.url,
            {"filters": {"eval_type_not": ["llm"]}},
            format="json",
        )
        assert response.status_code == 200

    def test_serializer_accepts_output_type_not(self, auth_client):
        response = auth_client.post(
            self.url,
            {"filters": {"output_type_not": ["pass_fail"]}},
            format="json",
        )
        assert response.status_code == 200

    def test_serializer_accepts_created_by_not(self, auth_client):
        response = auth_client.post(
            self.url,
            {"filters": {"created_by_not": ["SomeUser"]}},
            format="json",
        )
        assert response.status_code == 200

    def test_serializer_rejects_invalid_eval_type_not(self, auth_client):
        response = auth_client.post(
            self.url,
            {"filters": {"eval_type_not": ["invalid_type"]}},
            format="json",
        )
        assert response.status_code == 400


# =============================================================================
# E2E API Tests: EvalTemplateBulkDeleteView
# =============================================================================


@pytest.mark.e2e
@pytest.mark.django_db
class TestEvalTemplateBulkDeleteAPI:
    url = "/model-hub/eval-templates/bulk-delete/"

    def test_delete_user_templates(self, auth_client, user_eval_template):
        """Deleting user-owned templates should succeed."""
        response = auth_client.post(
            self.url,
            {"template_ids": [str(user_eval_template.id)]},
            format="json",
        )
        assert response.status_code == 200
        assert response.data["result"]["deleted_count"] == 1

        # Verify template is soft-deleted
        user_eval_template.refresh_from_db()
        assert user_eval_template.deleted is True
        assert user_eval_template.deleted_at is not None

    def test_delete_system_templates_rejected(self, auth_client, system_eval_template):
        """System templates should not be deleted."""
        response = auth_client.post(
            self.url,
            {"template_ids": [str(system_eval_template.id)]},
            format="json",
        )
        assert response.status_code == 200
        # deleted_count should be 0 since system templates are filtered out
        assert response.data["result"]["deleted_count"] == 0

        # Verify template is still alive
        system_eval_template.refresh_from_db()
        assert system_eval_template.deleted is False

    def test_delete_empty_list(self, auth_client):
        """Empty template_ids list should return validation error."""
        response = auth_client.post(
            self.url,
            {"template_ids": []},
            format="json",
        )
        assert response.status_code == 400

    def test_delete_rejects_unknown_fields(self, auth_client, user_eval_template):
        response = auth_client.post(
            self.url,
            {
                "template_ids": [str(user_eval_template.id)],
                "templateIds": [str(user_eval_template.id)],
            },
            format="json",
        )

        assert response.status_code == 400
        assert response.data["message"] == "templateIds: Unknown field."
        user_eval_template.refresh_from_db()
        assert user_eval_template.deleted is False

    def test_delete_mixed_templates(
        self, auth_client, system_eval_template, user_eval_template
    ):
        """Bulk delete with mixed system/user templates only deletes user ones."""
        response = auth_client.post(
            self.url,
            {
                "template_ids": [
                    str(system_eval_template.id),
                    str(user_eval_template.id),
                ]
            },
            format="json",
        )
        assert response.status_code == 200
        assert response.data["result"]["deleted_count"] == 1

        system_eval_template.refresh_from_db()
        assert system_eval_template.deleted is False

        user_eval_template.refresh_from_db()
        assert user_eval_template.deleted is True
        assert user_eval_template.deleted_at is not None


# =============================================================================
# TH-5355: output_type filter regression — the UI→DB reverse map must
# expand each many-to-one entry (e.g. "percentage" → score/numeric/reason/"")
# instead of collapsing duplicates and losing all but the last DB value.
# =============================================================================


@pytest.mark.django_db
class TestEvalListOutputTypeFilter:
    """Pins ``build_eval_list_queryset``'s ``output_type`` filter against
    the bug fixed in PR #562 — the previous reverse-map comprehension
    only retained the last DB value for each UI value, so filtering by
    "percentage" matched only ``config.output == ""`` and returned an
    empty list for real-world evals (score / numeric / reason)."""

    def _make_eval(self, organization, workspace, name: str, db_output: str):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": db_output},
            eval_tags=["llm"],
            visible_ui=True,
        )

    @pytest.fixture
    def evals_one_per_db_output(self, organization, workspace):
        """One eval per known DB output value, so filter assertions can
        check the exact set returned.

        ``EvalTemplate.name`` is validated as a slug (lowercase + ``-_``),
        so the keys are mapped to slug-safe names rather than echoed
        verbatim (e.g. ``Pass/Fail`` → ``eval_pass_fail``)."""
        name_for_output = {
            "Pass/Fail": "eval_pass_fail",
            "score": "eval_score",
            "numeric": "eval_numeric",
            "reason": "eval_reason",
            "": "eval_empty_output",
            "choices": "eval_choices",
        }
        return {
            db_out: self._make_eval(organization, workspace, slug, db_out)
            for db_out, slug in name_for_output.items()
        }

    def test_percentage_expands_to_all_four_db_values(
        self, organization, workspace, evals_one_per_db_output
    ):
        """The headline TH-5355 case: ``percentage`` must match score,
        numeric, reason, AND the empty-string output — not just one."""
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"output_type": ["percentage"]},
        )
        actual_outputs = {t.config.get("output", "") for t in qs}
        assert actual_outputs == {"score", "numeric", "reason", ""}

    def test_pass_fail_matches_single_db_value(
        self, organization, workspace, evals_one_per_db_output
    ):
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"output_type": ["pass_fail"]},
        )
        actual_outputs = {t.config.get("output", "") for t in qs}
        assert actual_outputs == {"Pass/Fail"}

    def test_deterministic_matches_choices(
        self, organization, workspace, evals_one_per_db_output
    ):
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"output_type": ["deterministic"]},
        )
        actual_outputs = {t.config.get("output", "") for t in qs}
        assert actual_outputs == {"choices"}

    def test_multiple_ui_values_union(
        self, organization, workspace, evals_one_per_db_output
    ):
        """Selecting more than one chip in the FE filter must union
        the matching DB-value sets, not intersect them."""
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"output_type": ["percentage", "pass_fail"]},
        )
        actual_outputs = {t.config.get("output", "") for t in qs}
        assert actual_outputs == {"score", "numeric", "reason", "", "Pass/Fail"}

    def test_unknown_ui_value_is_silently_ignored(
        self, organization, workspace, evals_one_per_db_output
    ):
        """Pins the known quirk that an unknown UI value (typo / FE bug)
        results in ``output_values == []``, which the ``if output_values:``
        guard treats as "no filter" — so the filter is silently skipped
        and every visible eval comes back.

        Same behavior as before PR #562 (old code's
        ``if ot in reverse_map`` guard had the same effect). Whether the
        endpoint should instead return an empty list or raise a 400 is a
        separate UX call — pin current behavior here so a future change
        is explicit."""
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"output_type": ["bogus_value"]},
        )
        # All six visible evals from the fixture are returned, exactly
        # as if no output_type filter had been supplied.
        actual_outputs = {t.config.get("output", "") for t in qs}
        assert actual_outputs == {
            "Pass/Fail",
            "score",
            "numeric",
            "reason",
            "",
            "choices",
        }

    def test_no_output_type_filter_returns_everything_visible(
        self, organization, workspace, evals_one_per_db_output
    ):
        """Without the filter all six evals are visible — sanity check
        that the test fixture isn't accidentally hidden by some other
        gate (visible_ui / deleted / owner_filter)."""
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={},
        )
        assert qs.count() >= 6


# =============================================================================
# Tag filter — case-insensitive (TH-5638)
# =============================================================================


@pytest.mark.unit
@pytest.mark.django_db
class TestTagFilterCaseInsensitive:
    """Tag filters must match regardless of how the tag was stored (TH-5638).

    The fix lowercases both the stored tags (via DB ARRAY/UNNEST/LOWER) and
    the filter values so any casing (iOS, coDe, GPT4, ...) matches correctly.
    """

    def _make(self, organization, workspace, name, tags):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "score"},
            eval_tags=tags,
            visible_ui=True,
        )

    def test_uppercase_filter_matches_lowercase_stored(self, organization, workspace):
        """Filter tag 'CODE' matches eval stored with 'code'."""
        self._make(organization, workspace, "eval_stored_lower", ["code"])
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"tags": ["CODE"]},
        )
        assert qs.filter(name="eval_stored_lower").exists()

    def test_lowercase_filter_matches_uppercase_stored(self, organization, workspace):
        """Filter tag 'code' matches eval stored with 'CODE'."""
        self._make(organization, workspace, "eval_stored_upper", ["CODE"])
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"tags": ["code"]},
        )
        assert qs.filter(name="eval_stored_upper").exists()

    def test_mixed_case_filter_matches_title_stored(self, organization, workspace):
        """Filter tag 'CODE' matches eval stored with 'Code'."""
        self._make(organization, workspace, "eval_stored_title", ["Code"])
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"tags": ["CODE"]},
        )
        assert qs.filter(name="eval_stored_title").exists()

    def test_arbitrary_mixed_case_filter_matches(self, organization, workspace):
        """Filter 'iOS' matches stored 'ios', 'IOS', 'iOS' — not just lower/upper/title."""
        self._make(organization, workspace, "eval_ios_lower", ["ios"])
        self._make(organization, workspace, "eval_ios_upper", ["IOS"])
        self._make(organization, workspace, "eval_ios_mixed", ["iOS"])
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"tags": ["iOS"]},
        )
        names = set(qs.values_list("name", flat=True))
        assert "eval_ios_lower" in names
        assert "eval_ios_upper" in names
        assert "eval_ios_mixed" in names

    def test_tags_not_filter_is_also_case_insensitive(self, organization, workspace):
        """Exclusion filter 'tags_not' works case-insensitively."""
        self._make(organization, workspace, "eval_to_exclude", ["CODE"])
        self._make(organization, workspace, "eval_to_keep", ["safety"])
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            filters={"tags_not": ["code"]},
        )
        names = set(qs.values_list("name", flat=True))
        assert "eval_to_exclude" not in names
        assert "eval_to_keep" in names

    @pytest.mark.parametrize("asked", ["RED_TEAMING", "red_teaming", "Red Teaming"])
    def test_a_tag_of_two_words_matches_every_stored_spelling(
        self, organization, workspace, asked
    ):
        """The page asks for RED_TEAMING; built-ins store 'Red Teaming' and the
        create page 'red_teaming'."""
        for name, tag in (
            ("eval_built_in", "Red Teaming"),
            ("eval_created", "red_teaming"),
            ("eval_edited", "RED_TEAMING"),
            ("eval_other", "teaming"),
        ):
            self._make(organization, workspace, name, [tag])

        def names(**filters):
            qs = build_eval_list_queryset(
                organization=organization,
                workspace=workspace,
                owner_filter="user",
                filters=filters,
            )
            return set(qs.values_list("name", flat=True))

        assert names(tags=[asked]) == {"eval_built_in", "eval_created", "eval_edited"}
        assert names(tags_not=[asked]) == {"eval_other"}


@pytest.mark.django_db
class TestEvalListFilterCombinator:
    """Verify AND/OR combinator behavior for advanced eval list filters."""

    def test_and_combinator_is_default_and_intersects_filters(
        self, organization, workspace, user_eval_template, agent_eval_template
    ):
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            owner_filter="user",
            filters={"eval_type": ["code"], "output_type": ["deterministic"]},
        )
        assert list(qs.values_list("name", flat=True)) == []

    def test_or_combinator_unions_advanced_filters(
        self, organization, workspace, user_eval_template, agent_eval_template
    ):
        qs = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            owner_filter="user",
            filters={"eval_type": ["code"], "output_type": ["deterministic"]},
            filter_combinator="or",
        )
        names = set(qs.values_list("name", flat=True))
        assert names == {user_eval_template.name, agent_eval_template.name}

    def test_or_combinator_keeps_owner_search_and_org_scope_anded_outside(
        self,
        organization,
        workspace,
        system_eval_template,
        user_eval_template,
        agent_eval_template,
    ):
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(name="Other Eval List Org")
        other_template = EvalTemplate.no_workspace_objects.create(
            name="other_org_code_eval",
            organization=other_org,
            workspace=None,
            owner=OwnerChoices.USER.value,
            eval_type="code",
            config={"output": "score"},
            eval_tags=["safety"],
            visible_ui=True,
        )

        # owner_filter="user" stays ANDed outside OR (excludes system_eval_template)
        # organization scope stays ANDed outside OR (excludes other_template)
        qs_user = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            owner_filter="user",
            filters={"tags": ["safety"], "eval_type": ["agent"]},
            filter_combinator="or",
        )
        names_user = set(qs_user.values_list("name", flat=True))
        assert agent_eval_template.name in names_user
        assert system_eval_template.name not in names_user
        assert other_template.name not in names_user

        # search stays ANDed outside OR
        qs_search = build_eval_list_queryset(
            organization=organization,
            workspace=workspace,
            owner_filter="user",
            search="user_custom",
            filters={"eval_type": ["code"], "output_type": ["deterministic"]},
            filter_combinator="or",
        )
        assert list(qs_search.values_list("name", flat=True)) == [
            user_eval_template.name
        ]

    def test_invalid_combinator_raises_value_error(self, organization, workspace):
        with pytest.raises(ValueError, match="filter_combinator"):
            build_eval_list_queryset(
                organization=organization,
                workspace=workspace,
                filters={"eval_type": ["code"]},
                filter_combinator="xor",
            )

    def test_api_accepts_or_combinator_and_rejects_invalid(
        self,
        auth_client,
        user_eval_template,
        agent_eval_template,
    ):
        resp = auth_client.post(
            "/model-hub/eval-templates/list/",
            data={
                "owner_filter": "user",
                "filters": {
                    "eval_type": ["code"],
                    "output_type": ["deterministic"],
                },
                "filter_combinator": "or",
            },
            format="json",
        )
        assert resp.status_code == 200
        names = {item["name"] for item in resp.data["result"]["items"]}
        assert names == {user_eval_template.name, agent_eval_template.name}

        bad = auth_client.post(
            "/model-hub/eval-templates/list/",
            data={"filter_combinator": "xor"},
            format="json",
        )
        assert bad.status_code == 400


# The `value` of every chip above the Evaluations list, in its order:
# EVAL_TAGS in frontend/src/sections/evals/constant.js.
CATEGORY_CHIPS = (
    "RED_TEAMING RETRIEVAL_SYSTEMS HARMFUL_OBJECTS CHATBOT_BEHAVIORS OUTPUT_FORMAT "
    "NLP_METRICS DATA_LEAKAGE OUTPUT_VALIDATION IMAGE AUDIO MEDICAL FINANCE AGENTS "
    "SAFETY RAG HALLUCINATION CONVERSATION CODE PDF TEXT COMPLIANCE INSURANCE SALES "
    "TOOLS"
).split()


@pytest.mark.django_db
def test_every_category_chip_finds_its_built_in_evaluators(auth_client):
    from model_hub.management.commands.seed_system_evals import seed_evals

    seed_evals(force=True)

    def answer(**body):
        response = auth_client.post(
            "/model-hub/eval-templates/list/",
            {"owner_filter": "system", "page": 0, "page_size": 100, **body},
            format="json",
        )
        assert response.status_code == 200, response.content
        return response.json()["result"]

    everything = answer()["items"] + answer(page=1)["items"]
    carried = {}
    for item in everything:
        for tag in {t.lower().replace("_", " ") for t in item["tags"]}:
            carried[tag] = carried.get(tag, 0) + 1

    assert len(CATEGORY_CHIPS) == 24
    found = {c: answer(filters={"tags": [c]})["total"] for c in CATEGORY_CHIPS}
    assert found == {c: carried.get(c.lower().replace("_", " "), 0) for c in found}
    assert [c for c, total in found.items() if not total] == []
