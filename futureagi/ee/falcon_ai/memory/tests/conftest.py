"""A caller who may read one workspace, and memories to read."""

from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from ai_tools.base import ToolContext
from ee.agent_runtime.tests.engine_under_test import (  # noqa: F401
    no_custom_models_without_a_database,
    no_mark_around_inputs,
)
from ee.falcon_ai.models import FalconMemory
from tfc.middleware.workspace_context import clear_workspace_context


@pytest.fixture
def context(user, organization, workspace):
    """The caller. The ``user`` fixture leaves its workspace in the ambient context,
    where the model manager would hide a filter that this package has lost."""
    clear_workspace_context()
    yield ToolContext(user=user, organization=organization, workspace=workspace)
    clear_workspace_context()


@pytest.fixture
def remember(context):
    """Save memories, the newest first, and return their IDs in the same order."""

    def save(memories, *, workspace=None) -> list[str]:
        workspace = workspace or context.workspace
        now = timezone.now()
        rows = FalconMemory.no_workspace_objects.bulk_create(
            [
                FalconMemory(
                    organization=workspace.organization,
                    workspace=workspace,
                    created_by=context.user,
                    key=key,
                    value=value,
                )
                for key, value in memories
            ],
            batch_size=500,
        )
        for age, row in enumerate(rows):
            row.created_at = row.updated_at = now - dt.timedelta(minutes=age)
        FalconMemory.no_workspace_objects.bulk_update(
            rows, ["created_at", "updated_at"], batch_size=500
        )
        return [str(row.id) for row in rows]

    return save
