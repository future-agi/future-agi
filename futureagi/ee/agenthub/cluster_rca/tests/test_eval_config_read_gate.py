"""End-to-end tests for the eval_config read gate in Cluster RCA.

Exercises the real user entry point (``falcon_bridge.run_cluster_rca`` and
``ClusterAnalysisAgent.run``) backed by real PostgreSQL ``Organization``,
``Workspace``, ``Project``, ``EvalTemplate``, ``CustomEvalConfig``, and
``TraceErrorGroup`` rows — only the gateway LLM round-trip and ClickHouse
schema context are stubbed.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.agenthub.cluster_rca import falcon_bridge
from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
from ee.agenthub.cluster_rca.constants import Confidence
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ClusterSource, TraceErrorGroup


def _tool_call(call_id: str, name: str, args: dict):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _llm_reply(tool_calls=None, finish: str = "tool_calls"):
    serialized_calls = (
        [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for tc in tool_calls
        ]
        if tool_calls
        else None
    )
    msg_dict: dict = {"role": "assistant", "content": None}
    if serialized_calls is not None:
        msg_dict["tool_calls"] = serialized_calls
    message = SimpleNamespace(
        content=None,
        tool_calls=tool_calls,
        model_dump=lambda: dict(msg_dict),
    )
    return SimpleNamespace(
        response=SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=finish)]
        ),
        cost_usd=0.0,
    )


def _create_tenant_and_cluster(
    *,
    source: str = ClusterSource.EVAL,
    with_eval_config: bool = True,
    cluster_label: str | None = None,
    mapping: dict | None = None,
    config: dict | None = None,
):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"RCA Eval Gate Org {suffix}")
    user = User.objects.create_user(
        email=f"rca-eval-gate-{suffix}@futureagi.com",
        password="x",
        name="RCA Eval Gate",
        organization=org,
        is_active=True,
    )
    membership = OrganizationMembership._base_manager.create(
        user=user,
        organization=org,
        is_active=True,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    workspace = Workspace.objects.create(
        name=f"RCA Eval Gate WS {suffix}",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    WorkspaceMembership._base_manager.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        is_active=True,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
    )
    project = Project.objects.create(
        name=f"RCA Eval Gate Project {suffix}",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    eval_cfg = None
    if with_eval_config:
        template = EvalTemplate.objects.create(
            name=f"Hallucination Template {suffix}",
            description="checks grounding",
            organization=org,
            workspace=workspace,
            config={"type": "pass_fail", "criteria": "grounded"},
        )
        eval_cfg = CustomEvalConfig.objects.create(
            name="Hallucination Check",
            project=project,
            eval_template=template,
            config=config if config is not None else {"pass_threshold": 0.8},
            mapping=(
                mapping
                if mapping is not None
                else {"reference": "recording_url", "output": "transcript.0"}
            ),
            filters={},
        )
    now = timezone.now()
    prefix = "E" if source == ClusterSource.EVAL else "S"
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_label or f"{prefix}-{suffix.upper()}",
        error_type="eval" if source == ClusterSource.EVAL else "timeout",
        source=source,
        eval_target_type="span" if source == ClusterSource.EVAL else None,
        eval_config=eval_cfg,
        title="Evaluator failures on voice calls",
        first_seen=now - timedelta(hours=4),
        last_seen=now,
        error_count=14,
        unique_traces=10,
    )
    return org, workspace, project, eval_cfg, cluster


def _run_through_bridge(org, workspace, project, cluster, replies):
    frames: list[dict] = []
    model_calls: list[dict] = []
    posted: list[str] = []
    queue = list(replies)

    async def send_callback(frame: dict):
        frames.append(frame)

    def fake_llm(_client, **kwargs):
        model_calls.append(
            {"messages": list(kwargs.get("messages", [])), "tools": kwargs.get("tools")}
        )
        return queue.pop(0)

    tool_context = SimpleNamespace(
        user=workspace.created_by, organization=org, workspace=workspace
    )
    with (
        patch("ee.agenthub.cluster_rca.agent.call_llm_raw", side_effect=fake_llm),
        patch(
            "ee.agenthub.cluster_rca.agent.get_gateway_client",
            return_value=object(),
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.build_project_schema_context",
            return_value="",
        ),
        patch(
            "tracer.utils.feed.post_rca_comment_to_linked_issue",
            lambda cluster_pk: posted.append(cluster_pk) or True,
        ),
    ):
        reply = asyncio.run(
            falcon_bridge.run_cluster_rca(
                tool_context=tool_context,
                context_info={
                    "entity_type": "error_cluster",
                    "entity_id": cluster.cluster_id,
                    "project_id": str(project.id),
                },
                user_message=f"Investigate {cluster.cluster_id}",
                send_callback=send_callback,
            )
        )
    cluster.refresh_from_db()
    return reply, frames, model_calls, posted


class TestEvalConfigReadGateBridgeE2E:
    """Real-user-path tests through ``falcon_bridge.run_cluster_rca`` and DB."""

    @pytest.mark.django_db(transaction=True)
    def test_eval_cluster_blocks_finding_and_synthesis_until_eval_config_is_read(self):
        org, workspace, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL,
            cluster_label="E-15EA6C21",
        )
        grounded_synthesis = (
            "The evaluator mapping binds reference to recording_url instead of "
            "transcript.0. Every call fails the evaluator pass_threshold of 0.8."
        )
        grounded_fix = (
            "Update the Hallucination Check eval_config mapping so reference "
            "reads spans.last.output instead of recording_url."
        )
        replies = [
            # Turn 1: standard cluster read — hands back eval_config id Cfg01.
            _llm_reply(
                [
                    _tool_call(
                        "c1",
                        "read",
                        {"entity": "cluster", "id": cluster.cluster_id},
                    )
                ]
            ),
            # Turn 2: model attempts both submit_finding and submit_synthesis
            # about the mapping/evaluator BEFORE calling read(eval_config).
            _llm_reply(
                [
                    _tool_call(
                        "c2",
                        "submit_finding",
                        {
                            "finding_type": "failure_mode",
                            "title": "Evaluator mapping mismatch",
                            "description": (
                                "The evaluator receives an empty reference "
                                "due to a broken mapping."
                            ),
                            "confidence": "H",
                        },
                    ),
                    _tool_call(
                        "c3",
                        "submit_synthesis",
                        {
                            "synthesis": (
                                "The evaluator fails because its mapping is "
                                "wrong. Traces fail the pass_threshold."
                            ),
                            "fix": "Fix the evaluator mapping.",
                            "confidence": "H",
                        },
                    ),
                ]
            ),
            # Turn 3: model follows the rejection's exact call hint.
            _llm_reply(
                [_tool_call("c4", "read", {"entity": "eval_config", "id": "Cfg01"})]
            ),
            # Turn 4: after inspecting mapping/config, submissions succeed.
            _llm_reply(
                [
                    _tool_call(
                        "c5",
                        "submit_finding",
                        {
                            "finding_type": "failure_mode",
                            "title": "Reference mapped to recording_url",
                            "description": (
                                "eval_config maps reference to recording_url "
                                "with pass_threshold 0.8."
                            ),
                            "confidence": "H",
                        },
                    ),
                    _tool_call(
                        "c6",
                        "submit_synthesis",
                        {
                            "synthesis": grounded_synthesis,
                            "fix": grounded_fix,
                            "confidence": "H",
                        },
                    ),
                ]
            ),
        ]

        reply, frames, model_calls, posted = _run_through_bridge(
            org, workspace, project, cluster, replies
        )

        # Without the gate, Turn 2's submit_synthesis would end the run in 2
        # calls without ever reading eval_config.
        assert len(model_calls) == 4
        assert reply is not None
        assert grounded_synthesis in reply["content"]
        assert posted == [str(cluster.id)]

        step_results = [f["data"] for f in frames if f["type"] == "rca_step_result"]
        rejected_finding = next(
            r for r in step_results if r["tool"] == "submit_finding"
        )
        assert rejected_finding["result"]["is_error"] is True
        assert rejected_finding["result"]["code"] == "invalid_args"
        assert (
            "read(entity='eval_config', id='Cfg01')"
            in rejected_finding["result"]["message"]
        )

        synth_results = [r for r in step_results if r["tool"] == "submit_synthesis"]
        assert len(synth_results) == 2
        assert synth_results[0]["result"]["is_error"] is True
        assert (
            "read(entity='eval_config', id='Cfg01')"
            in synth_results[0]["result"]["message"]
        )
        assert synth_results[1]["result"] == {
            "status": "accepted",
            "investigation_complete": True,
        }

        cfg_read = next(
            r
            for r in step_results
            if r["tool"] == "read"
            and isinstance(r["result"], dict)
            and r["result"].get("id") == "Cfg01"
        )
        assert cfg_read["result"]["mapping"] == {
            "reference": "recording_url",
            "output": "transcript.0",
        }
        assert cfg_read["result"]["config"] == {"pass_threshold": 0.8}

        # Only the grounded Turn 4 synthesis is streamed and persisted.
        synth_frames = [f["data"] for f in frames if f["type"] == "rca_synthesis"]
        assert len(synth_frames) == 1
        assert synth_frames[0]["synthesis"] == grounded_synthesis
        assert cluster.rca_synthesis == grounded_synthesis
        assert cluster.rca_fix == grounded_fix
        assert cluster.rca_confidence == "M"
        assert cluster.rca_trace is not None

    @pytest.mark.django_db(transaction=True)
    def test_eval_cluster_blocks_even_when_model_skips_read_cluster(self):
        org, workspace, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL,
        )
        final_synthesis = (
            "The judge threshold rejects valid answers at 0.8. "
            "The eval_config mapping passes recording_url as reference."
        )
        replies = [
            # Turn 1: skips read(cluster) entirely and tries to submit directly.
            _llm_reply(
                [
                    _tool_call(
                        "c1",
                        "submit_synthesis",
                        {
                            "synthesis": "The judge threshold is misconfigured.",
                            "fix": "Lower the metric threshold.",
                            "confidence": "M",
                        },
                    )
                ]
            ),
            # Turn 2: obeys the minted Cfg01 alias registered by the gate error.
            _llm_reply(
                [_tool_call("c2", "read", {"entity": "eval_config", "id": "Cfg01"})]
            ),
            # Turn 3: grounded submission succeeds.
            _llm_reply(
                [
                    _tool_call(
                        "c3",
                        "submit_synthesis",
                        {
                            "synthesis": final_synthesis,
                            "fix": "Fix the reference mapping in Hallucination Check.",
                            "confidence": "H",
                        },
                    )
                ]
            ),
        ]

        _reply, frames, model_calls, _posted = _run_through_bridge(
            org, workspace, project, cluster, replies
        )

        assert len(model_calls) == 3
        step_results = [f["data"] for f in frames if f["type"] == "rca_step_result"]
        assert step_results[0]["tool"] == "submit_synthesis"
        assert step_results[0]["result"]["is_error"] is True
        assert (
            "read(entity='eval_config', id='Cfg01')"
            in step_results[0]["result"]["message"]
        )
        assert step_results[1]["tool"] == "read"
        assert step_results[1]["result"]["id"] == "Cfg01"
        assert step_results[2]["result"]["status"] == "accepted"
        assert cluster.rca_synthesis == final_synthesis

    @pytest.mark.django_db(transaction=True)
    def test_scanner_cluster_never_gated_when_mentioning_eval_terms(self):
        org, workspace, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.SCANNER,
            with_eval_config=False,
        )
        scanner_synthesis = (
            "The downstream evaluator metric mapping times out on threshold "
            "checks. The judge client exceeds its 10s deadline."
        )
        replies = [
            _llm_reply(
                [
                    _tool_call(
                        "c1",
                        "submit_finding",
                        {
                            "finding_type": "failure_mode",
                            "title": "Evaluator metric timeout",
                            "description": "Judge mapping fails on threshold call.",
                            "confidence": "H",
                        },
                    ),
                    _tool_call(
                        "c2",
                        "submit_synthesis",
                        {
                            "synthesis": scanner_synthesis,
                            "fix": "Raise the judge client timeout.",
                            "confidence": "H",
                        },
                    ),
                ]
            )
        ]

        _reply, frames, model_calls, _posted = _run_through_bridge(
            org, workspace, project, cluster, replies
        )

        assert len(model_calls) == 1
        step_results = [f["data"] for f in frames if f["type"] == "rca_step_result"]
        assert all(not r["result"].get("is_error") for r in step_results)
        assert cluster.rca_synthesis == scanner_synthesis


@pytest.mark.django_db
class TestEvalConfigReadGateEdgeCases:
    """Real-DB agent-loop edge cases for keyword coverage and guard safety."""

    @staticmethod
    def _build_agent(project, cluster):
        with (
            patch(
                "ee.agenthub.cluster_rca.agent.get_gateway_client",
                return_value=object(),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.build_project_schema_context",
                return_value="",
            ),
        ):
            return ClusterAnalysisAgent(
                cluster_id=str(cluster.id),
                project_id=str(project.id),
            )

    @pytest.mark.parametrize(
        ("field_target", "keyword_text"),
        [
            ("finding_title", "Broken eval setup"),
            ("finding_description", "The field mapping points to recording_url."),
            ("synthesis", "The evaluator rejects valid transcripts."),
            ("synthesis", "The LLM judge expects a different format."),
            ("synthesis", "The grounding metric fails every span."),
            ("fix", "Lower pass_threshold from 0.8 to 0.5."),
        ],
    )
    def test_all_config_keywords_gate_until_eval_config_read(
        self, field_target, keyword_text
    ):
        _org, _ws, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL
        )
        agent = self._build_agent(project, cluster)

        if field_target == "finding_title":
            blocked = agent._execute_tool(
                "submit_finding",
                {
                    "finding_type": "failure_mode",
                    "title": keyword_text,
                    "description": "Every trace fails on this check.",
                    "confidence": "H",
                },
            )
        elif field_target == "finding_description":
            blocked = agent._execute_tool(
                "submit_finding",
                {
                    "finding_type": "failure_mode",
                    "title": "Consistent span failure",
                    "description": keyword_text,
                    "confidence": "H",
                },
            )
        elif field_target == "synthesis":
            blocked = agent._execute_tool(
                "submit_synthesis",
                {
                    "synthesis": keyword_text,
                    "fix": "Inspect the input wiring.",
                    "confidence": "H",
                },
            )
        else:
            blocked = agent._execute_tool(
                "submit_synthesis",
                {
                    "synthesis": "Every trace fails consistently across calls.",
                    "fix": keyword_text,
                    "confidence": "H",
                },
            )

        assert blocked["is_error"] is True
        assert blocked["code"] == "invalid_args"
        assert "read(entity='eval_config', id='Cfg01')" in blocked["message"]
        assert agent.findings == []
        assert agent.synthesis is None
        assert agent._investigation_complete is False

        cfg_res = agent._execute_tool("read", {"entity": "eval_config", "id": "Cfg01"})
        assert not cfg_res.get("is_error")
        assert cfg_res["id"] == "Cfg01"

        if field_target.startswith("finding"):
            ok = agent._execute_tool(
                "submit_finding",
                {
                    "finding_type": "failure_mode",
                    "title": keyword_text,
                    "description": keyword_text,
                    "confidence": "H",
                },
            )
            assert ok["status"] == "accepted"
            assert len(agent.findings) == 1
        else:
            ok = agent._execute_tool(
                "submit_synthesis",
                {
                    "synthesis": keyword_text,
                    "fix": keyword_text,
                    "confidence": "H",
                },
            )
            assert ok["status"] == "accepted"
            assert agent._investigation_complete is True

    def test_bogus_and_unrelated_eval_config_reads_do_not_bypass_gate(self):
        org, ws, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL
        )
        other_template = EvalTemplate.objects.create(
            name="Other Template",
            description="other",
            organization=org,
            workspace=ws,
            config={"type": "pass_fail"},
        )
        other_cfg = CustomEvalConfig.objects.create(
            name="Other Eval",
            project=project,
            eval_template=other_template,
            config={"pass_threshold": 0.5},
            mapping={"input": "prompt"},
            filters={},
        )
        agent = self._build_agent(project, cluster)

        # Bogus alias returns not_found and does not satisfy the gate.
        bogus = agent._execute_tool("read", {"entity": "eval_config", "id": "Cfg99"})
        assert bogus["is_error"] is True
        still_blocked = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": "The evaluator mapping is wrong.",
                "fix": "Fix the mapping.",
                "confidence": "H",
            },
        )
        assert still_blocked["is_error"] is True
        assert "read(entity='eval_config', id='Cfg01')" in still_blocked["message"]

        # Reading an unrelated eval_config does not unlock the cluster's config.
        other_read = agent._execute_tool(
            "read", {"entity": "eval_config", "id": str(other_cfg.id)}
        )
        assert not other_read.get("is_error")
        still_blocked_2 = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": "The evaluator mapping is wrong.",
                "fix": "Fix the mapping.",
                "confidence": "H",
            },
        )
        assert still_blocked_2["is_error"] is True
        assert "read(entity='eval_config', id='Cfg01')" in still_blocked_2["message"]

        # Reading the cluster's own eval_config unlocks submission.
        own_read = agent._execute_tool("read", {"entity": "eval_config", "id": "Cfg01"})
        assert not own_read.get("is_error")
        accepted = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": "The evaluator mapping is wrong.",
                "fix": "Fix the mapping.",
                "confidence": "H",
            },
        )
        assert accepted["status"] == "accepted"

    def test_non_eval_findings_and_prevalence_wording_are_not_gated(self):
        _org, _ws, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL
        )
        agent = self._build_agent(project, cluster)

        finding_res = agent._execute_tool(
            "submit_finding",
            {
                "finding_type": "failure_mode",
                "title": "High prevalence of 504 gateway timeouts",
                "description": (
                    "Upstream checkout calls time out after 30s with symmetric "
                    "retry spikes."
                ),
                "confidence": "H",
            },
        )
        assert finding_res["status"] == "accepted"

        synth_res = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "High prevalence of upstream 504 timeouts causes checkout "
                    "failures. The payment service stalls under burst traffic."
                ),
                "fix": "Add a 5s client timeout with exponential backoff.",
                "confidence": "H",
            },
        )
        assert synth_res["status"] == "accepted"
        assert agent._investigation_complete is True

    def test_soft_deleted_eval_config_does_not_trap_agent(self):
        _org, _ws, project, cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL
        )
        CustomEvalConfig.objects.filter(id=cfg.id).update(deleted=True)
        agent = self._build_agent(project, cluster)

        first = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": "The evaluator mapping failed.",
                "fix": "Check the evaluator mapping.",
                "confidence": "M",
            },
        )
        assert first["is_error"] is True
        assert "read(entity='eval_config', id='Cfg01')" in first["message"]

        missing = agent._execute_tool("read", {"entity": "eval_config", "id": "Cfg01"})
        assert missing["is_error"] is True
        assert missing["code"] == "not_found"

        # After attempting to read the cluster's deleted eval_config, the agent
        # is not trapped in an unpassable gate.
        second = agent._execute_tool(
            "submit_synthesis",
            {
                "synthesis": (
                    "The evaluator config was deleted so mapping cannot be read."
                ),
                "fix": "Recreate the eval configuration.",
                "confidence": "L",
            },
        )
        assert second["status"] == "accepted"
        assert agent._investigation_complete is True

    def test_forced_synthesis_at_budget_exhaustion_is_not_blocked(self):
        _org, _ws, project, _cfg, cluster = _create_tenant_and_cluster(
            source=ClusterSource.EVAL
        )
        agent = self._build_agent(project, cluster)
        agent.max_turns = 1
        replies = [
            _llm_reply(finish="stop"),
            _llm_reply(
                [
                    _tool_call(
                        "c-forced",
                        "submit_synthesis",
                        {
                            "synthesis": (
                                "Traces fail the evaluator check. "
                                "Suspected mapping mismatch."
                            ),
                            "fix": "Inspect the evaluator mapping.",
                            "confidence": "L",
                        },
                    )
                ]
            ),
        ]

        with patch(
            "ee.agenthub.cluster_rca.agent.call_llm_raw",
            side_effect=lambda _client, **kw: replies.pop(0),
        ):
            result = agent.run()

        assert result.synthesis is not None
        assert result.synthesis.confidence == Confidence.LOW
        assert result.terminated_reason == "synthesis_forced"
        assert result.synthesis_is_last_resort is False
