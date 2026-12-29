"""Tests for graph_version service helpers."""

import uuid

import pytest

from agent_playground.models.graph_version import GraphVersion
from agent_playground.services.graph_version import resolve_base_version


@pytest.mark.django_db
class TestResolveBaseVersion:
    """Tests for resolve_base_version."""

    def test_none_id_returns_none(self, graph, active_graph_version):
        """None base_version_id returns None without falling back to active."""
        assert resolve_base_version(graph, None) is None

    def test_same_graph_id_returns_version(self, graph, graph_version):
        """A non-deleted version belonging to the same graph is returned."""
        assert resolve_base_version(graph, graph_version.id) == graph_version

    def test_other_graph_id_raises_does_not_exist(
        self, graph, referenced_graph_version
    ):
        """A version belonging to another graph raises DoesNotExist."""
        with pytest.raises(GraphVersion.DoesNotExist):
            resolve_base_version(graph, referenced_graph_version.id)

    def test_soft_deleted_id_raises_does_not_exist(self, graph, graph_version):
        """A soft-deleted version on the same graph raises DoesNotExist."""
        graph_version.delete()
        with pytest.raises(GraphVersion.DoesNotExist):
            resolve_base_version(graph, graph_version.id)

    def test_unknown_id_raises_does_not_exist(self, graph):
        """An unknown UUID raises DoesNotExist."""
        with pytest.raises(GraphVersion.DoesNotExist):
            resolve_base_version(graph, uuid.uuid4())
