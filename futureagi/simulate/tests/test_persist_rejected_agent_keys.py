"""Tests for persisting build-time rejected agent keys onto the version runtime."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.services import harness_agent_versions as hav
from simulate.services.hosted_harness import HostedHarnessError


@pytest.mark.unit
def test_refuse_rejected_values_persists_merged_rejections_idempotently() -> None:
    runtime = SimpleNamespace(
        pk=uuid.uuid4(),
        agent_version_id=uuid.uuid4(),
        preflight_report={
            "missing": [],
            "invalid": [],
            "rejected": ["EXISTING_KEY"],
            "checks": [{"id": "credentials_valid", "status": "passed"}],
        },
    )
    stored = {"OPENAI_API_KEY": "k"}

    with (
        patch.object(hav, "stored_version_values", return_value=stored),
        patch.object(hav, "rejected_value_names", return_value=["OPENAI_API_KEY"]),
        patch.object(hav, "version_definition_id", return_value=str(uuid.uuid4())),
        patch.object(hav.HarnessAgentVersionRuntime, "no_workspace_objects") as qs,
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            hav.refuse_rejected_values(runtime)

        assert exc_info.value.code == "agent_preflight_failed"
        assert exc_info.value.status_code == 422
        assert hav.stored_rejections(runtime) == ["EXISTING_KEY", "OPENAI_API_KEY"]
        assert runtime.preflight_report["checks"] == [
            {"id": "credentials_valid", "status": "passed"}
        ]
        qs.filter.assert_called_once_with(pk=runtime.pk)
        qs.filter.return_value.update.assert_called_once()

        # Second refusal with the same rejected key is idempotent (no extra DB write).
        with pytest.raises(HostedHarnessError):
            hav.refuse_rejected_values(runtime)

        assert qs.filter.return_value.update.call_count == 1


@pytest.mark.django_db
def test_refuse_rejected_values_persists_to_db_so_stored_rejections_reads_it(
    organization, workspace
) -> None:
    definition = AgentDefinition.objects.create(
        agent_name="Persisted Rejection Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = AgentVersion.objects.create(
        agent_definition=definition,
        version_number=1,
        commit_message="Initial version",
        status=AgentVersion.StatusChoices.ACTIVE,
        organization=organization,
        workspace=workspace,
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "1" * 64,
        source_kind="github",
        trigger="connect",
        preflight_status="passed",
        preflight_report={"missing": [], "invalid": [], "checks": []},
    )
    stored = {"OPENAI_API_KEY": "k"}

    with (
        patch.object(hav, "stored_version_values", return_value=stored),
        patch.object(hav, "rejected_value_names", return_value=["OPENAI_API_KEY"]),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            hav.refuse_rejected_values(runtime)

    assert exc_info.value.status_code == 422
    reloaded = HarnessAgentVersionRuntime.no_workspace_objects.get(pk=runtime.pk)
    assert hav.stored_rejections(reloaded) == ["OPENAI_API_KEY"]
    assert reloaded.preflight_status == "passed"
