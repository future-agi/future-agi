"""Tests for prompt playground → agent playground synchronization."""

from unittest.mock import patch

import pytest
from django.db import transaction

from model_hub.models.run_prompt import (
    PromptTemplate,
    PromptVersion,
    UserResponseSchema,
)

pytestmark = pytest.mark.django_db


class TestSyncNodesForPromptVersion:
    """Test suite for sync_nodes_for_prompt_version function."""

    def test_sync_creates_new_input_port_when_variable_added(
        self, graph_version, llm_node_template, prompt_template, prompt_version
    ):
        """Test that adding a {{variable}} creates a new input port."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        # Create LLM node (dynamic input mode)
        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )

        # Link to prompt
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )

        # Initial state: 0 input ports
        assert (
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).count()
            == 0
        )

        # Update PromptVersion with new variable
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Hello {{name}}"}],
                }
            ],
            "configuration": {"response_format": "text"},
        }
        prompt_version.variable_names = {"name": []}
        prompt_version.save()

        # Manually trigger sync (signal would do this automatically)
        sync_nodes_for_prompt_version(prompt_version)

        # Verify new input port created
        input_ports = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        )
        assert input_ports.count() == 1
        assert input_ports.first().display_name == "name"

    def test_sync_removes_input_port_when_variable_removed(
        self, graph_version, llm_node_template, prompt_template, prompt_version
    ):
        """Test that removing a {{variable}} soft-deletes the input port."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        # Create LLM node (dynamic input mode)
        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )

        # Link to prompt
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )

        # Create initial port
        port = Port.no_workspace_objects.create(
            node=node,
            key="custom",
            display_name="old_var",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        )

        # Update PromptVersion without the variable
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "configuration": {"response_format": "text"},
        }
        prompt_version.variable_names = {}
        prompt_version.save()

        # Trigger sync
        sync_nodes_for_prompt_version(prompt_version)

        # Verify port was soft-deleted
        port.refresh_from_db()
        assert port.deleted is True

    def test_sync_updates_output_port_schema_on_response_format_change(
        self, graph_version, llm_node_template, prompt_template, prompt_version
    ):
        """Test that changing response_format updates output port schema."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        # Create LLM node (dynamic input mode)
        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )

        # Link to prompt
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )

        # Create output port with string schema
        output_port = Port.no_workspace_objects.create(
            node=node,
            key="response",
            display_name="response",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )

        # Update PromptVersion to json response_format
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "configuration": {"response_format": "json"},
        }
        prompt_version.save()

        # Trigger sync
        sync_nodes_for_prompt_version(prompt_version)

        # Verify output port schema updated
        output_port.refresh_from_db()
        assert output_port.data_schema["type"] == "object"

    @pytest.mark.parametrize("saved_as", ["object", "reference", "id"])
    def test_sync_sets_custom_schema_on_named_output_port(
        self,
        graph_version,
        llm_node_template,
        prompt_template,
        prompt_version,
        organization,
        workspace,
        saved_as,
    ):
        """A custom schema, stored in full or by id, reaches the output port."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )
        output_port = Port.no_workspace_objects.create(
            node=node,
            key="response",
            display_name="response_1",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )
        schema = {"type": "object", "properties": {"city": {"type": "string"}}}
        saved = UserResponseSchema.no_workspace_objects.create(
            name="City", schema=schema, organization=organization, workspace=workspace
        )
        response_format = str(saved.id)
        if saved_as == "object":
            response_format = {"id": str(saved.id), "name": "City", "schema": schema}
        elif saved_as == "reference":
            response_format = {"id": str(saved.id), "name": "City"}

        prompt_version.prompt_config_snapshot = {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "configuration": {"response_format": response_format},
        }
        prompt_version.save()
        sync_nodes_for_prompt_version(prompt_version)

        output_port.refresh_from_db()
        assert output_port.data_schema == schema
        assert output_port.display_name == "response_1"

    @pytest.mark.parametrize("saved_as", ["reference", "id"])
    def test_sync_reads_saved_schema_from_the_agent_organization(
        self,
        graph_version,
        llm_node_template,
        prompt_template,
        prompt_version,
        other_org_active_graph_version,
        saved_as,
    ):
        """An id that the agent's organization does not have gives a string port."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )
        output_port = Port.no_workspace_objects.create(
            node=node,
            key="response",
            display_name="response_1",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "object"},
        )
        other_graph = other_org_active_graph_version.graph
        saved = UserResponseSchema.no_workspace_objects.create(
            name="City",
            schema={"type": "object", "properties": {"city": {"type": "string"}}},
            organization=other_graph.organization,
            workspace=other_graph.workspace,
        )
        response_format = str(saved.id)
        if saved_as == "reference":
            response_format = {"id": str(saved.id), "name": "City"}

        prompt_version.prompt_config_snapshot = {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "configuration": {"response_format": response_format},
        }
        prompt_version.save()
        sync_nodes_for_prompt_version(prompt_version)

        output_port.refresh_from_db()
        assert output_port.data_schema == {"type": "string"}

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
    def test_draft_edit_syncs_ports_only_after_commit(
        self,
        graph_version,
        llm_node_template,
        prompt_template,
        draft_prompt_version,
        rollback,
    ):
        """A draft edit holds its template/version locks without graph writes."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=draft_prompt_version,
        )
        output_port = Port.no_workspace_objects.create(
            node=node,
            key="response",
            display_name="response",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
        )

        def input_names():
            return set(
                Port.no_workspace_objects.filter(
                    node=node, direction=PortDirection.INPUT
                ).values_list("display_name", flat=True)
            )

        with transaction.atomic():
            # Same locks as the workbench draft edit: template, then version.
            PromptTemplate.no_workspace_objects.select_for_update(no_key=True).get(
                pk=prompt_template.pk
            )
            draft = PromptVersion.no_workspace_objects.select_for_update().get(
                pk=draft_prompt_version.pk
            )
            draft.prompt_config_snapshot = {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "Hi {{city}}"}],
                    }
                ],
                "configuration": {"response_format": "json"},
            }
            draft.variable_names = {"city": []}
            draft.save(
                update_fields=["prompt_config_snapshot", "variable_names", "updated_at"]
            )
            # No graph rows written while the prompt locks are held.
            output_port.refresh_from_db()
            assert output_port.data_schema == {"type": "string"}
            assert input_names() == set()
            if rollback:
                transaction.set_rollback(True)

        output_port.refresh_from_db()
        if rollback:
            assert output_port.data_schema == {"type": "string"}
            assert input_names() == set()
        else:
            assert output_port.data_schema == {"type": "object"}
            assert input_names() == {"city"}

    def test_sync_extracts_variables_with_template_format(
        self, graph_version, llm_node_template, prompt_template, prompt_version
    ):
        """Jinja loop variables are not inputs; the PATCH reconcile agrees."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )
        text = "{% for item in items %}{{ item }}{% endfor %}"
        prompt_version.prompt_config_snapshot = {
            "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}],
            "configuration": {"response_format": "text", "template_format": "jinja"},
        }
        # The sync reads the saved row, not this instance.
        prompt_version.save()

        sync_nodes_for_prompt_version(prompt_version)

        input_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).values_list("display_name", flat=True)
        )
        assert input_names == {"items"}

    def test_out_of_order_syncs_keep_newer_edit(
        self,
        graph_version,
        llm_node_template,
        prompt_template,
        prompt_version,
        django_capture_on_commit_callbacks,
    ):
        """Edit B's sync runs before edit A's; the node keeps B's variables."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services import prompt_sync
        from model_hub.signals import _sync_committed_prompt_version

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )

        def input_names():
            return set(
                Port.no_workspace_objects.filter(
                    node=node, direction=PortDirection.INPUT
                ).values_list("display_name", flat=True)
            )

        def commit_edit(variable):
            # The edit is saved as committed; its post-commit sync is
            # captured, not run.
            text = "Hello {{" + variable + "}}"
            prompt_version.prompt_config_snapshot = {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": text}]}
                ],
                "configuration": {"response_format": "text"},
            }
            prompt_version.variable_names = {variable: []}
            with django_capture_on_commit_callbacks() as callbacks:
                prompt_version.save()
            (sync,) = [
                callback
                for callback in callbacks
                if getattr(callback, "func", None) is _sync_committed_prompt_version
            ]
            return sync

        sync_a = commit_edit("a")
        # Edit A's sync reads its version before edit B commits ...
        read_by_a = PromptVersion._base_manager.get(pk=prompt_version.pk)
        sync_b = commit_edit("b")
        assert read_by_a.variable_names == {"a": []}
        # ... and edit B's sync then runs first.
        sync_b()
        assert input_names() == {"b"}
        # Clear the ports so the late sync has to write them (a sync that
        # failed and was only logged would leave none).
        Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        ).update(deleted=True)

        # Edit A's sync runs last, continuing from its earlier read.
        real_sync = prompt_sync.sync_nodes_for_prompt_version
        late_syncs = []

        def sync_from_a_read(instance, ptn_ids=None):
            late_syncs.append(instance.pk)
            real_sync(read_by_a, ptn_ids=ptn_ids)

        with patch.object(
            prompt_sync, "sync_nodes_for_prompt_version", sync_from_a_read
        ):
            sync_a()

        # It re-read the version under the node lock and applied B's
        # snapshot, not the A snapshot it had read.
        assert late_syncs == [prompt_version.pk]
        assert input_names() == {"b"}

    @pytest.mark.parametrize(
        "change",
        [None, "relink", "delete", "node_row_deleted", "version_deleted"],
        ids=[
            "unchanged",
            "relinked",
            "deleted",
            "node-row-deleted",
            "version-deleted",
        ],
    )
    def test_stale_link_is_rechecked_under_node_lock(
        self,
        graph_version,
        llm_node_template,
        prompt_template,
        prompt_version,
        draft_prompt_version,
        change,
    ):
        """A link read before a relink or delete does not rewrite the node."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import cascade_soft_delete_node
        from agent_playground.services.prompt_sync import _sync_single_node

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )
        # The committed edit, written without the save signal so that only
        # the call below syncs.
        PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
            prompt_config_snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "Hello {{name}}"}],
                    }
                ],
                "configuration": {"response_format": "text"},
            }
        )
        # The deferred sync's read, before the node changes.
        stale_ptn = PromptTemplateNode.no_workspace_objects.get(node=node)
        if change == "relink":
            PromptTemplateNode.no_workspace_objects.filter(pk=stale_ptn.pk).update(
                prompt_version=draft_prompt_version
            )
        elif change == "delete":
            cascade_soft_delete_node(node)
        elif change == "node_row_deleted":
            # Only the node row: its link stays live, so the node filter
            # alone must stop the sync.
            Node.no_workspace_objects.filter(pk=node.pk).update(deleted=True)
            assert PromptTemplateNode.no_workspace_objects.filter(
                pk=stale_ptn.pk
            ).exists()
        elif change == "version_deleted":
            # Only the version row (no delete cascade): the link stays live.
            PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
                deleted=True
            )

        # Called directly so an error fails the test instead of being logged.
        synced = _sync_single_node(stale_ptn, prompt_version.pk)

        input_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).values_list("display_name", flat=True)
        )
        assert synced is (change is None)
        assert input_names == ({"name"} if change is None else set())

    @pytest.mark.django_db(transaction=True)
    def test_stale_sync_waits_for_relink_and_keeps_its_ports(
        self,
        graph_version,
        llm_node_template,
        prompt_template,
        prompt_version,
        draft_prompt_version,
        user,
        organization,
        workspace,
    ):
        """A stale sync waits on the relinking PATCH's node lock, then skips."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import update_node
        from agent_playground.services.prompt_sync import _sync_single_node
        from agent_playground.tests.prompt_locks import _finish_blocked_write

        node = Node.no_workspace_objects.create(
            name="LLM Node",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )
        # An earlier, already committed edit, written without the save signal.
        PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
            prompt_config_snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "Hello {{name}}"}],
                    }
                ],
                "configuration": {"response_format": "text"},
            }
        )
        # Read by the deferred sync of that edit.
        stale_ptn = PromptTemplateNode.no_workspace_objects.get(node=node)
        city = [{"type": "text", "text": "Hi {{city}}"}]
        data = {
            "prompt_template": {
                "messages": [{"id": "msg-0", "role": "user", "content": city}],
                "prompt_template_id": prompt_template.pk,
                "prompt_version_id": draft_prompt_version.pk,
            }
        }

        def relink_node():
            # The PATCH locks the node, relinks it and writes the draft's ports.
            update_node(node, data, user, organization, workspace)

        synced = _finish_blocked_write(
            relink_node, lambda: _sync_single_node(stale_ptn, prompt_version.pk)
        )

        assert synced is False
        ptn = PromptTemplateNode.no_workspace_objects.get(node=node)
        assert ptn.prompt_version_id == draft_prompt_version.pk
        input_names = set(
            Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            ).values_list("display_name", flat=True)
        )
        assert input_names == {"city"}

    def test_sync_handles_multiple_nodes_with_same_prompt_version(
        self, graph_version, prompt_version, prompt_template, llm_node_template
    ):
        """Test syncing when multiple nodes use the same PromptVersion."""
        from agent_playground.models.node import Node
        from agent_playground.models.port import Port, PortDirection
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version

        # Create two nodes using same prompt version
        node1 = Node.no_workspace_objects.create(
            name="Node 1",
            graph_version=graph_version,
            node_template=llm_node_template,
        )
        node2 = Node.no_workspace_objects.create(
            name="Node 2",
            graph_version=graph_version,
            node_template=llm_node_template,
        )

        # Link both nodes to the same prompt version
        PromptTemplateNode.no_workspace_objects.create(
            node=node1,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node2,
            prompt_template=prompt_template,
            prompt_version=prompt_version,
        )

        # Update PromptVersion with variable
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Hello {{user}}"}],
                }
            ],
            "configuration": {"response_format": "text"},
        }
        prompt_version.variable_names = {"user": []}
        prompt_version.save()

        # Trigger sync
        sync_nodes_for_prompt_version(prompt_version)

        # Verify both nodes got the new port
        for node in [node1, node2]:
            input_ports = Port.no_workspace_objects.filter(
                node=node, direction=PortDirection.INPUT
            )
            assert input_ports.count() == 1
            assert input_ports.first().display_name == "user"
