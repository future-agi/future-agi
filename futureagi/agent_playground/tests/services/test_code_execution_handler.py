"""Tests for CodeExecutionHandler port/config/flag rules."""
# ruff: noqa: F811

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction

from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.node import Node
from agent_playground.models.node_template import NodeTemplate
from agent_playground.models.port import Port
from agent_playground.services.handlers import get_handler
from agent_playground.services.handlers.code_execution import CodeExecutionHandler
from agent_playground.services.node_crud import (
    cascade_soft_delete_node,
    create_node,
    update_node,
)
from agent_playground.tests.code_node_helpers import (  # noqa: F401
    VALID_CONFIG,
    code_off,
    code_on,
    code_template,
)
from agent_playground.utils.version_content import update_version_content


def _data(code_template: NodeTemplate, **extra: Any) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "type": NodeType.ATOMIC,
        "name": "Code1",
        "node_template_id": code_template.id,
        **extra,
    }


@pytest.mark.django_db
class TestCodeExecutionHandler:
    def test_registered_for_template(self) -> None:
        handler = get_handler(template_name="code_execution")
        assert isinstance(handler, CodeExecutionHandler)
        assert handler.accepts_prompt_template is False

    def test_create_refused_when_off(
        self, code_off, graph_version, user, organization, workspace, code_template
    ) -> None:
        data = _data(code_template, config=VALID_CONFIG)
        with (
            pytest.raises(ValidationError, match="not enabled on this deployment"),
            transaction.atomic(),
        ):
            create_node(graph_version, data, user, organization, workspace)
        assert not Node.no_workspace_objects.filter(id=data["id"]).exists()

    def test_create_when_on_builds_ports(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        data = _data(
            code_template,
            config=VALID_CONFIG,
            ports=[
                {
                    "id": uuid.uuid4(),
                    "key": "custom",
                    "display_name": "Node1.response",
                    "direction": PortDirection.INPUT,
                }
            ],
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)
        ports = set(
            Port.no_workspace_objects.filter(node=node).values_list(
                "direction", "key", "display_name"
            )
        )
        assert ports == {
            (PortDirection.INPUT, "custom", "Node1.response"),
            (PortDirection.OUTPUT, "result", "result"),
        }
        assert node.config == VALID_CONFIG

    def test_create_with_draft_config_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        data = _data(code_template, config={})
        node, _ = create_node(graph_version, data, user, organization, workspace)
        assert Node.no_workspace_objects.filter(id=node.id).exists()

    @pytest.mark.parametrize(
        "bad_config,expected_text",
        [
            ({"language": "ruby"}, "language must be one of"),
            (
                {"language": "python", "env": {"K": "V"}},
                "Unknown code node config key 'env'",
            ),
            ({"timeout_seconds": 120}, "timeout_seconds must be an integer"),
        ],
    )
    def test_create_rejects_bad_config_when_on(
        self,
        bad_config: dict[str, Any],
        expected_text: str,
        code_on,
        graph_version,
        user,
        organization,
        workspace,
        code_template,
    ) -> None:
        data = _data(code_template, config=bad_config)
        with (
            pytest.raises(ValidationError, match=expected_text),
            transaction.atomic(),
        ):
            create_node(graph_version, data, user, organization, workspace)
        assert not Node.no_workspace_objects.filter(id=data["id"]).exists()

    def test_create_rejects_custom_output_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        data = _data(
            code_template,
            config=VALID_CONFIG,
            ports=[
                {
                    "id": uuid.uuid4(),
                    "key": "custom",
                    "display_name": "extra",
                    "direction": PortDirection.OUTPUT,
                }
            ],
        )
        with (
            pytest.raises(ValidationError, match="one output port, 'result'"),
            transaction.atomic(),
        ):
            create_node(graph_version, data, user, organization, workspace)
        assert not Node.no_workspace_objects.filter(id=data["id"]).exists()

    def test_create_accepts_result_output_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        data = _data(
            code_template,
            config=VALID_CONFIG,
            ports=[
                {
                    "id": uuid.uuid4(),
                    "key": "result",
                    "display_name": "result",
                    "direction": PortDirection.OUTPUT,
                }
            ],
        )
        node, _ = create_node(graph_version, data, user, organization, workspace)
        outputs = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            ).values_list("key", "display_name")
        )
        assert outputs == {("result", "result")}

    def test_patch_rejects_custom_output_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node, _ = create_node(
            graph_version,
            _data(code_template, config=VALID_CONFIG),
            user,
            organization,
            workspace,
        )
        with (
            pytest.raises(ValidationError, match="one output port, 'result'"),
            transaction.atomic(),
        ):
            update_node(
                node,
                {
                    "ports": [
                        {
                            "id": uuid.uuid4(),
                            "key": "custom",
                            "display_name": "extra",
                            "direction": PortDirection.OUTPUT,
                        }
                    ]
                },
                user,
                organization,
                workspace,
            )
        outputs = list(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            ).values_list("key", flat=True)
        )
        assert outputs == ["result"]

    def test_patch_result_output_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node, _ = create_node(
            graph_version,
            _data(code_template, config=VALID_CONFIG),
            user,
            organization,
            workspace,
        )
        update_node(
            node,
            {
                "ports": [
                    {
                        "id": uuid.uuid4(),
                        "key": "result",
                        "display_name": "result",
                        "direction": PortDirection.OUTPUT,
                    }
                ]
            },
            user,
            organization,
            workspace,
        )
        outputs = list(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.OUTPUT
            ).values_list("key", flat=True)
        )
        assert outputs == ["result"]

    def test_snapshot_rejects_custom_output_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node_data = _data(
            code_template,
            config=VALID_CONFIG,
            ports=[
                {
                    "key": "custom",
                    "display_name": "extra",
                    "direction": PortDirection.OUTPUT,
                }
            ],
        )
        with (
            pytest.raises(ValidationError, match="one output port, 'result'"),
            transaction.atomic(),
        ):
            update_version_content(
                graph=graph_version.graph,
                version=graph_version,
                nodes_data=[node_data],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_patch_refused_when_off(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node, _ = create_node(
            graph_version,
            _data(code_template, config=VALID_CONFIG),
            user,
            organization,
            workspace,
        )
        code_on.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
        with pytest.raises(ValidationError), transaction.atomic():
            update_node(node, {"name": "Renamed"}, user, organization, workspace)
        node.refresh_from_db()
        assert node.name == "Code1"

    def test_patch_rejects_bad_timeout_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node, _ = create_node(
            graph_version,
            _data(code_template, config=VALID_CONFIG),
            user,
            organization,
            workspace,
        )
        with pytest.raises(ValidationError), transaction.atomic():
            update_node(
                node,
                {"config": {**VALID_CONFIG, "timeout_seconds": 61}},
                user,
                organization,
                workspace,
            )
        node.refresh_from_db()
        assert node.config == VALID_CONFIG

    def test_patch_valid_config_when_on(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node, _ = create_node(
            graph_version,
            _data(code_template, config=VALID_CONFIG),
            user,
            organization,
            workspace,
        )
        updated_config = {**VALID_CONFIG, "timeout_seconds": 45}
        update_node(node, {"config": updated_config}, user, organization, workspace)
        node.refresh_from_db()
        assert node.config == updated_config

    def test_snapshot_refused_when_off(
        self, code_off, graph_version, user, organization, workspace, code_template
    ) -> None:
        with (
            pytest.raises(ValidationError, match="not enabled"),
            transaction.atomic(),
        ):
            update_version_content(
                graph=graph_version.graph,
                version=graph_version,
                nodes_data=[_data(code_template, config=VALID_CONFIG)],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_delete_allowed_when_off(
        self, code_on, graph_version, user, organization, workspace, code_template
    ) -> None:
        node, _ = create_node(
            graph_version,
            _data(code_template, config=VALID_CONFIG),
            user,
            organization,
            workspace,
        )
        code_on.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
        cascade_soft_delete_node(node)
        node.refresh_from_db()
        assert node.deleted is True
