"""Tests for eval template visibility, orchestrator tool dispatch, feedback
workspace scoping, and missing-organization fail-closed behavior in
evaluate_with_agent and EvalOrchestrator.

Exercises real run_tool("evaluate_with_agent", ...) and EvalOrchestrator
against PostgreSQL models, stubbing only managed model gateways, billing,
and vector/MCP external boundaries.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_dataset_with_rows, make_trace
from ai_tools.tools.evaluations.evaluate_with_agent import (
    eval_template_visible_to_context,
)
from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator
from ee.agenthub.eval_orchestrator.utils import gather_available_resources
from model_hub.models.develop_dataset import Cell, Row
from model_hub.models.evals_metric import EvalTemplate, Feedback
from tfc.constants.roles import OrganizationRoles
from tracer.models.observation_span import ObservationSpan

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

_CRITERIA = "Is the answer accurate?"
_SCOUT_BRIEF_JSON = json.dumps(
    {
        "complexity": "simple",
        "recommended_model": "small",
        "criteria_needs_formalization": False,
        "data_plan": {"sufficient": True, "needs_drill_down": [], "relevant_areas": []},
        "resource_plan": {
            "use_kb": False,
            "kb_query_hints": [],
            "use_feedback": True,
            "use_mcp_tools": [],
        },
        "reasoning": "Use feedback examples when available.",
    }
)
_SUBMIT_PARAMS = {
    "result": "Passed",
    "confidence": 0.9,
    "explanation": "Answer meets criteria.",
}


def _tool_call(tool: str, params: dict) -> str:
    payload = json.dumps({"tool": tool, "params": params})
    return f"<tool_call>\n{payload}\n</tool_call>"


def _gateway_reply(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def _create_template(
    label: str,
    *,
    owner: str,
    organization=None,
    workspace=None,
    deleted: bool = False,
    config: dict | None = None,
) -> EvalTemplate:
    """Create an EvalTemplate and preserve explicit None organization/workspace."""
    name = f"{label}-{uuid.uuid4().hex[:6]}"
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        owner=owner,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
        config=config or {},
        eval_tags=["guard-test"],
    )
    # BaseModel.save() fills missing organization/workspace from active context;
    # pin the exact scope under test.
    EvalTemplate._base_manager.filter(pk=template.pk).update(
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )
    template.refresh_from_db()
    return template


def _make_span(trace, *, input_text: str, output_text: str) -> ObservationSpan:
    now = timezone.now()
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=trace.project,
        trace=trace,
        name="guard-span",
        observation_type="llm",
        start_time=now - timedelta(seconds=2),
        end_time=now,
        input={"prompt": input_text},
        output={"response": output_text},
        status="OK",
        metadata={"source": "test"},
    )


@pytest.fixture(autouse=True)
def allow_agentic_eval_feature():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        yield


@pytest.fixture(autouse=True)
def allow_ai_credits():
    with patch(
        "ai_tools.tools.evaluations.evaluate_with_agent._usage_refusal",
        return_value=None,
    ):
        yield


@pytest.fixture
def sibling_workspace(tool_context):
    return Workspace.objects.create(
        name="Sibling Eval Workspace",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


@pytest.fixture
def sibling_workspace_context(tool_context, sibling_workspace):
    member = User.objects.create_user(
        email=f"sibling-eval-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Sibling Member",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    return ToolContext(
        user=member,
        organization=tool_context.organization,
        workspace=sibling_workspace,
    )


@pytest.fixture
def gateway():
    replies: list[dict] = []

    def answer(client, payload):
        return replies.pop(0)

    with patch(
        "ee.turing.client.TuringClient._call_managed_gateway",
        autospec=True,
        side_effect=answer,
    ):
        yield SimpleNamespace(replies=replies)


def _evaluate_with_template(trace, context, template_id: str):
    return run_tool(
        "evaluate_with_agent",
        {
            "source_id": str(trace.id),
            "input_scope": "trace",
            "criteria": _CRITERIA,
            "eval_template_id": template_id,
        },
        context,
    )


class TestEvalTemplateVisibility:
    """evaluate_with_agent and EvalOrchestrator enforce EvalTemplate scope."""

    @pytest.mark.parametrize(
        ("owner", "with_workspace"),
        [
            ("user", True),
            ("user", False),
            ("system", False),
        ],
    )
    def test_foreign_org_template_is_not_found_before_model_or_feedback(
        self, tool_context, owner, with_workspace
    ):
        trace = make_trace(tool_context)
        other_org = Organization.objects.create(name="Foreign Template Org")
        other_ws = None
        if with_workspace:
            other_ws = Workspace.objects.create(
                name="Foreign Template WS",
                organization=other_org,
                is_default=True,
                is_active=True,
                created_by=tool_context.user,
            )
        foreign_template = _create_template(
            "foreign-secret-tmpl",
            owner=owner,
            organization=other_org,
            workspace=other_ws,
        )

        template_id = str(foreign_template.id)
        with (
            patch(
                "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
            ) as mock_em,
            patch("ee.agenthub.eval_orchestrator.EvalScout") as mock_scout,
            patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as mock_orch,
        ):
            result = _evaluate_with_template(trace, tool_context, template_id)

        assert result.is_error
        assert result.error_code == "NOT_FOUND"
        assert result.data is None
        assert foreign_template.name not in result.content
        mock_em.assert_not_called()
        mock_scout.assert_not_called()
        mock_orch.assert_not_called()

    def test_sibling_and_legacy_workspace_templates_respect_workspace_scope(
        self, tool_context, sibling_workspace, sibling_workspace_context
    ):
        default_trace = make_trace(tool_context)
        sibling_trace = make_trace(sibling_workspace_context)

        sibling_template = _create_template(
            "sibling-only-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=sibling_workspace,
        )
        default_template = _create_template(
            "default-only-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
        )
        legacy_null_ws_template = _create_template(
            "legacy-org-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=None,
        )

        cases = [
            (default_trace, tool_context, sibling_template),
            (sibling_trace, sibling_workspace_context, default_template),
            (sibling_trace, sibling_workspace_context, legacy_null_ws_template),
        ]
        for trace, ctx, template in cases:
            with (
                patch(
                    "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
                ) as mock_em,
                patch("ee.agenthub.eval_orchestrator.EvalScout") as mock_scout,
                patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as mock_orch,
            ):
                result = _evaluate_with_template(trace, ctx, str(template.id))

            assert result.is_error
            assert result.error_code == "NOT_FOUND"
            assert result.data is None
            assert template.name not in result.content
            mock_em.assert_not_called()
            mock_scout.assert_not_called()
            mock_orch.assert_not_called()

    def test_deleted_orphan_unknown_and_malformed_template_ids_are_not_found(
        self, tool_context
    ):
        trace = make_trace(tool_context)
        deleted_org_tmpl = _create_template(
            "deleted-org-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
            deleted=True,
        )
        deleted_sys_tmpl = _create_template(
            "deleted-sys-tmpl",
            owner="system",
            organization=None,
            workspace=None,
            deleted=True,
        )
        orphan_user_tmpl = _create_template(
            "orphan-user-tmpl",
            owner="user",
            organization=None,
            workspace=None,
        )

        bad_ids = [
            str(deleted_org_tmpl.id),
            str(deleted_sys_tmpl.id),
            str(orphan_user_tmpl.id),
            str(uuid.uuid4()),
            "not-a-uuid",
        ]
        for bad_id in bad_ids:
            with (
                patch(
                    "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
                ) as mock_em,
                patch("ee.agenthub.eval_orchestrator.EvalScout") as mock_scout,
                patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as mock_orch,
            ):
                result = _evaluate_with_template(trace, tool_context, bad_id)

            assert result.is_error
            assert result.error_code == "NOT_FOUND"
            assert result.data is None
            mock_em.assert_not_called()
            mock_scout.assert_not_called()
            mock_orch.assert_not_called()

    def test_visible_own_legacy_and_system_templates_succeed(
        self, tool_context, gateway
    ):
        trace = make_trace(tool_context)
        own_tmpl = _create_template(
            "own-ws-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
        )
        legacy_tmpl = _create_template(
            "legacy-default-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=None,
        )
        system_tmpl = _create_template(
            "global-sys-tmpl",
            owner="system",
            organization=None,
            workspace=None,
        )

        for template in (own_tmpl, legacy_tmpl, system_tmpl):
            gateway.replies.extend(
                [
                    _gateway_reply(_SCOUT_BRIEF_JSON),
                    _gateway_reply(_tool_call("submit_result", _SUBMIT_PARAMS)),
                ]
            )
            with patch(
                "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
            ) as mock_em:
                mock_em.return_value.get_feedback_count.return_value = 0
                result = _evaluate_with_template(trace, tool_context, str(template.id))

            assert not result.is_error, result.content
            assert result.data["result"] == "Passed"

    def test_visibility_helper_fails_closed_without_org_and_for_unseated_member(
        self, tool_context
    ):
        own_tmpl = _create_template(
            "helper-own-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
        )
        system_tmpl = _create_template(
            "helper-sys-tmpl",
            owner="system",
            organization=None,
            workspace=None,
        )

        no_org_ctx = ToolContext(
            user=tool_context.user,
            organization=None,
            workspace=None,
        )
        assert not eval_template_visible_to_context(str(own_tmpl.id), no_org_ctx)
        assert not eval_template_visible_to_context(str(system_tmpl.id), no_org_ctx)

        unseated_member = User.objects.create_user(
            email=f"unseated-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Unseated Member",
            organization=tool_context.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        unseated_ctx = ToolContext(
            user=unseated_member,
            organization=tool_context.organization,
            workspace=None,
        )
        assert not eval_template_visible_to_context(str(own_tmpl.id), unseated_ctx)
        assert eval_template_visible_to_context(str(system_tmpl.id), unseated_ctx)

        owner_no_ws_ctx = ToolContext(
            user=tool_context.user,
            organization=tool_context.organization,
            workspace=None,
        )
        assert eval_template_visible_to_context(str(own_tmpl.id), owner_no_ws_ctx)

    def test_resolve_input_mapping_ignores_foreign_and_sibling_templates(
        self, tool_context, sibling_workspace
    ):
        trace = make_trace(
            tool_context,
            input={"prompt": "question"},
            output={"response": "answer"},
        )
        other_org = Organization.objects.create(name="Other Mapping Org")
        foreign_tmpl = _create_template(
            "foreign-mapping-tmpl",
            owner="user",
            organization=other_org,
            workspace=None,
            config={"required_keys": ["output"]},
        )
        sibling_tmpl = _create_template(
            "sibling-mapping-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=sibling_workspace,
            config={"required_keys": ["output"]},
        )
        own_tmpl = _create_template(
            "own-mapping-tmpl",
            owner="user",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
            config={"required_keys": ["output"]},
        )
        system_tmpl = _create_template(
            "system-mapping-tmpl",
            owner="system",
            organization=None,
            workspace=None,
            config={"required_keys": ["output"]},
        )

        for disallowed in (foreign_tmpl, sibling_tmpl):
            orch = EvalOrchestrator(
                eval_config=EvalConfig(
                    criteria=_CRITERIA,
                    input_scope="trace",
                    source_id=str(trace.id),
                    eval_template_id=str(disallowed.id),
                    organization_id=str(tool_context.organization.id),
                    workspace=tool_context.workspace,
                ),
                scout_brief={"available_resources": {}},
            )
            _, cols = orch._resolve_input_mapping()
            assert cols == ["input", "output"]

        for allowed in (own_tmpl, system_tmpl):
            orch = EvalOrchestrator(
                eval_config=EvalConfig(
                    criteria=_CRITERIA,
                    input_scope="trace",
                    source_id=str(trace.id),
                    eval_template_id=str(allowed.id),
                    organization_id=str(tool_context.organization.id),
                    workspace=tool_context.workspace,
                ),
                scout_brief={"available_resources": {}},
            )
            _, cols = orch._resolve_input_mapping()
            assert cols == ["output"]


class TestOrchestratorToolAllowList:
    """EvalOrchestrator._execute_tool refuses any handler omitted from self.tools."""

    def test_run_loop_refuses_unlisted_resource_tools_before_handlers(
        self, tool_context, gateway
    ):
        trace = make_trace(tool_context)
        orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(trace.id),
                kb_id=None,
                eval_template_id=str(uuid.uuid4()),
                organization_id=str(tool_context.organization.id),
                workspace=tool_context.workspace,
            ),
            scout_brief={
                "available_resources": {
                    "knowledge_bases": [],
                    "feedback_count": 0,
                    "mcp_tools": [],
                }
            },
        )

        gateway.replies.extend(
            [
                _gateway_reply(
                    _tool_call(
                        "search_kb",
                        {"query": "secret", "kb_id": str(uuid.uuid4())},
                    )
                ),
                _gateway_reply(
                    _tool_call(
                        "get_feedback_examples",
                        {"eval_template_id": str(uuid.uuid4())},
                    )
                ),
                _gateway_reply(
                    _tool_call(
                        "call_mcp_tool",
                        {"tool_name": "read_secrets", "params": {}},
                    )
                ),
                _gateway_reply(_tool_call("submit_result", _SUBMIT_PARAMS)),
            ]
        )

        with (
            patch("model_hub.utils.kb_indexer.KBIndexer") as mock_kb,
            patch(
                "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
            ) as mock_em,
            patch("ee.falcon_ai.mcp_proxy.MCPConnectorProxy") as mock_mcp,
        ):
            output = orch.run()

        assert output["result"]["result"] == "Passed"
        assert output["resources_used"] == []
        mock_kb.assert_not_called()
        mock_em.assert_not_called()
        mock_mcp.assert_not_called()

    def test_execute_tool_enforces_live_tools_list_and_rejects_non_string_name(
        self, tool_context
    ):
        trace = make_trace(tool_context)
        orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(trace.id),
                organization_id=str(tool_context.organization.id),
                workspace=tool_context.workspace,
            ),
            scout_brief={"available_resources": {}},
        )
        orch.tools = [
            tool for tool in orch.tools if tool["function"]["name"] != "inspect_data"
        ]
        orch._tool_inspect_data = MagicMock()

        removed_result = orch._execute_tool(
            "inspect_data",
            {"target_type": "trace", "target_id": str(trace.id), "depth": "detail"},
        )
        bad_name_result = orch._execute_tool(["search_kb"], {})

        assert removed_result == {"error": "Tool not available: inspect_data"}
        orch._tool_inspect_data.assert_not_called()
        assert "error" in bad_name_result

    def test_listed_resource_tools_remain_dispatchable(self, tool_context):
        kb_id = str(uuid.uuid4())
        template_id = str(uuid.uuid4())
        trace = make_trace(tool_context)
        orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(trace.id),
                kb_id=kb_id,
                eval_template_id=template_id,
                available_resources={"mcp_tools": [{"name": "echo"}]},
                organization_id=str(tool_context.organization.id),
                workspace=tool_context.workspace,
            ),
            scout_brief={
                "available_resources": {
                    "knowledge_bases": [{"id": kb_id}],
                    "feedback_count": 2,
                    "mcp_tools": [{"name": "echo"}],
                }
            },
        )

        allowed = orch._allowed_tool_names()
        assert {"search_kb", "get_feedback_examples", "call_mcp_tool"} <= allowed

        with (
            patch("tfc.utils.storage.resolve_owned_kb_id", return_value=kb_id),
            patch("model_hub.utils.kb_indexer.KBIndexer") as mock_kb,
        ):
            mock_kb.return_value.search.return_value = [{"chunk_text": "policy"}]
            kb_res = orch._execute_tool(
                "search_kb", {"query": "policy", "kb_id": kb_id}
            )
        assert kb_res["chunks"] == [{"chunk_text": "policy"}]


class TestFeedbackFewShotWorkspaceScope:
    """Feedback count and RAG retrieval scope few-shots to caller's workspace."""

    def test_evaluate_with_agent_passes_workspace_id_to_count_and_rag(
        self, tool_context, sibling_workspace, sibling_workspace_context, gateway
    ):
        system_tmpl = _create_template(
            "shared-sys-feedback-tmpl",
            owner="system",
            organization=None,
            workspace=None,
        )
        default_trace = make_trace(tool_context)
        sibling_trace = make_trace(sibling_workspace_context)

        for trace, ctx, expected_ws in (
            (default_trace, tool_context, tool_context.workspace),
            (sibling_trace, sibling_workspace_context, sibling_workspace),
        ):
            gateway.replies.extend(
                [
                    _gateway_reply(_SCOUT_BRIEF_JSON),
                    _gateway_reply(
                        _tool_call(
                            "get_feedback_examples",
                            {"eval_template_id": str(system_tmpl.id)},
                        )
                    ),
                    _gateway_reply(_tool_call("submit_result", _SUBMIT_PARAMS)),
                ]
            )
            with (
                patch(
                    "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
                ) as mock_em_cls,
                patch(
                    "model_hub.utils.optimization_feedback.DatasetFeedbackVectorDB"
                ) as scoped_vectors,
            ):
                scoped_vectors.return_value.feedback_vector_ids.return_value = [
                    str(uuid.uuid4())
                ]
                em = mock_em_cls.return_value
                em.get_feedback_count.return_value = 3
                em.retrieve_avg_rag_based_examples.return_value = [
                    {"feedback_comment": "scoped", "feedback_value": "Passed"}
                ]
                em.process_examples.return_value = [
                    {"feedback": "scoped", "label": "Passed"}
                ]

                result = _evaluate_with_template(trace, ctx, str(system_tmpl.id))

            assert not result.is_error, result.content
            if expected_ws.is_default:
                scoped_vectors.return_value.feedback_vector_ids.assert_called_once_with(
                    str(system_tmpl.id)
                )
                assert em.db_client is scoped_vectors.return_value
                em.get_feedback_count.assert_not_called()
            else:
                scoped_vectors.assert_not_called()
                em.get_feedback_count.assert_called_once_with(
                    eval_id=str(system_tmpl.id),
                    organization_id=str(ctx.organization.id),
                    workspace_id=str(expected_ws.id),
                )
            em.retrieve_avg_rag_based_examples.assert_called_once()
            rag_kwargs = em.retrieve_avg_rag_based_examples.call_args.kwargs
            assert rag_kwargs["eval_id"] == str(system_tmpl.id)
            assert rag_kwargs["organization_id"] == str(ctx.organization.id)
            assert rag_kwargs["workspace_id"] == (
                None if expected_ws.is_default else str(expected_ws.id)
            )

    def test_feedback_vector_params_keep_legacy_and_private_rows_separate(
        self, tool_context, sibling_workspace, monkeypatch
    ):
        """Run the manager's count and ranking paths at the vector read boundary."""
        from agentic_eval.core.database import ch_vector
        from agentic_eval.core.embeddings import embedding_manager

        template = _create_template("feedback-scope", owner="system")
        template_id = str(template.id)
        org_id = str(tool_context.organization.id)
        default = tool_context.workspace
        vectors = {}
        for workspace, comment in (
            (None, "legacy-example"),
            (default, "default-example"),
            (sibling_workspace, "private-example"),
        ):
            feedback = Feedback.no_workspace_objects.create(
                source="eval_playground",
                source_id=str(uuid.uuid4()),
                eval_template=template,
                organization=tool_context.organization,
                workspace=workspace,
                user=tool_context.user,
                value="Passed",
            )
            # BaseModel may fill a missing workspace from the active context.
            Feedback._base_manager.filter(pk=feedback.pk).update(workspace=workspace)
            metadata = {
                "item_id": str(feedback.id),
                "feedback_id": str(feedback.id),
                "organization_id": org_id,
                "input_type": "text",
                "prompt": "question",
                "feedback_comment": comment,
                "feedback_value": feedback.value,
            }
            if workspace is not None:
                metadata["workspace_id"] = str(workspace.id)
            vectors[str(uuid.uuid4())] = metadata

        def count(sql, params):
            assert ("%(workspace_id)s" in sql) == ("workspace_id" in params)
            assert params["organization_id"] == org_id
            assert params["eval_id"] == template_id
            matches = sum(
                "workspace_id" not in params
                or meta.get("workspace_id") == params["workspace_id"]
                for meta in vectors.values()
            )
            return [(matches,)]

        def read(sql, params=None):
            if params is not None:
                assert params["eval_id"] == template_id
                return [
                    (key,)
                    for key, meta in vectors.items()
                    if meta["feedback_id"] in params["feedback_ids"]
                ]
            assert org_id in sql
            rows = []
            for key, meta in vectors.items():
                if "id IN (" in sql and key not in sql:
                    continue
                if "'workspace_id'" in sql and (
                    "workspace_id" not in meta or meta["workspace_id"] not in sql
                ):
                    continue
                rows.append(
                    (key, template_id, [1.0], list(meta), list(meta.values()), 0, 0.1)
                )
            return rows

        monkeypatch.setattr(embedding_manager, "serving_available", lambda: True)
        monkeypatch.setattr(
            embedding_manager,
            "model_manager",
            SimpleNamespace(_use_serving=True, text_model=lambda text: [1.0]),
        )
        with (
            patch.object(ch_vector.clickhouse_driver, "Client") as client,
            patch.object(
                ch_vector.ClickHouseVectorDB, "execute_read", side_effect=read
            ),
            patch.object(embedding_manager.EmbeddingManager, "close"),
        ):
            client.return_value.execute.side_effect = count
            for workspace, expected in (
                (default, {"legacy-example", "default-example"}),
                (sibling_workspace, {"private-example"}),
            ):
                resources = gather_available_resources(
                    organization_id=org_id,
                    eval_template_id=template_id,
                    workspace_id=str(workspace.id),
                    workspace_is_default=workspace.is_default,
                )
                assert resources["feedback_count"] == len(expected)
                orch = EvalOrchestrator(
                    eval_config=EvalConfig(
                        criteria=_CRITERIA,
                        input_scope="trace",
                        source_id=str(uuid.uuid4()),
                        organization_id=org_id,
                        eval_template_id=template_id,
                        workspace=workspace,
                    ),
                    scout_brief={"available_resources": resources},
                )
                with patch.object(
                    orch,
                    "_resolve_input_mapping",
                    return_value=(["question"], ["prompt"]),
                ):
                    result = orch._execute_tool(
                        "get_feedback_examples", {"eval_template_id": template_id}
                    )
                assert result["count"] > 0
                assert {
                    meta["feedback_comment"]
                    for meta in vectors.values()
                    if meta["feedback_comment"] in str(result["fewshots"])
                } == expected

    def test_gather_resources_omits_workspace_when_none_and_skips_missing_org(
        self, tool_context
    ):
        template_id = str(uuid.uuid4())
        with patch(
            "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
        ) as mock_em_cls:
            em = mock_em_cls.return_value
            em.get_feedback_count.return_value = 4

            org_wide = gather_available_resources(
                organization_id=str(tool_context.organization.id),
                eval_template_id=template_id,
                workspace_id=None,
            )
            assert org_wide["feedback_count"] == 4
            em.get_feedback_count.assert_called_once_with(
                eval_id=template_id,
                organization_id=str(tool_context.organization.id),
            )

        with patch(
            "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
        ) as mock_em_cls:
            no_org = gather_available_resources(
                organization_id="",
                eval_template_id=template_id,
                workspace_id=str(tool_context.workspace.id),
            )
            assert no_org["feedback_count"] == 0
            mock_em_cls.assert_not_called()

    def test_tool_get_feedback_fails_closed_when_org_missing(self):
        template_id = str(uuid.uuid4())
        orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(uuid.uuid4()),
                eval_template_id=template_id,
                organization_id=None,
                workspace=None,
            ),
            scout_brief={"available_resources": {"feedback_count": 2}},
        )
        assert orch._org_id is None

        with patch(
            "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager"
        ) as mock_em_cls:
            res = orch._execute_tool(
                "get_feedback_examples", {"eval_template_id": template_id}
            )

        assert res == {"fewshots": "", "count": 0}
        mock_em_cls.assert_not_called()


class TestMissingOrgFailClosed:
    """EvalOrchestrator._scope_to_caller fails closed when _org_id is falsy."""

    def test_missing_org_returns_empty_queryset_for_inspect_and_search(
        self, tool_context
    ):
        secret_row_val = "confidential-row-secret-9c41"
        secret_span_val = "confidential-span-secret-7b22"
        _, _, rows = make_dataset_with_rows(
            tool_context,
            row_data=[{"input": "prompt", "output": secret_row_val}],
        )
        row = rows[0]
        cell = Cell.objects.get(row=row, value=secret_row_val)
        trace = make_trace(
            tool_context,
            input={"prompt": "hi"},
            output={"response": secret_span_val},
        )
        span = _make_span(trace, input_text="hi", output_text=secret_span_val)

        unscoped_orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(uuid.uuid4()),
                organization_id=None,
                workspace=None,
            ),
            scout_brief={"available_resources": {}},
        )
        assert unscoped_orch._org_id is None
        assert unscoped_orch._scope_to_caller(Row.objects.all(), "dataset").count() == 0

        for target_type, target_id in (
            ("dataset_row", str(row.id)),
            ("cell", str(cell.id)),
            ("trace", str(trace.id)),
            ("span", str(span.id)),
        ):
            res = unscoped_orch._execute_tool(
                "inspect_data",
                {"target_type": target_type, "target_id": target_id, "depth": "detail"},
            )
            assert "error" in res
            assert secret_row_val not in str(res)
            assert secret_span_val not in str(res)

        unscoped_span_orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="span",
                source_id=str(span.id),
                organization_id=None,
                workspace=None,
            ),
            scout_brief={"available_resources": {}},
        )
        unscoped_span_orch._org_id = None
        search_res = unscoped_span_orch._execute_tool(
            "search_data", {"keyword": secret_span_val}
        )
        assert search_res == {"matches": [], "count": 0}

        # Contrast control: caller with valid org and workspace can read own data.
        scoped_orch = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="span",
                source_id=str(span.id),
                organization_id=str(tool_context.organization.id),
                workspace=tool_context.workspace,
            ),
            scout_brief={"available_resources": {}},
        )
        own_row = scoped_orch._execute_tool(
            "inspect_data",
            {"target_type": "dataset_row", "target_id": str(row.id), "depth": "detail"},
        )
        own_search = scoped_orch._execute_tool(
            "search_data", {"keyword": secret_span_val}
        )
        assert own_row.get("row_id") == str(row.id)
        assert own_search["count"] == 1
