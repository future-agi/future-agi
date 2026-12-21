import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.constants.harness_environment import AGENT_TYPE_CHAT, AGENT_TYPE_VOICE
from simulate.models import (
    HarnessEnvironmentVersion,
    HostedHarnessJob,
    HostedHarnessStageOutput,
)
from simulate.selectors.stage_outputs import stage_output
from simulate.serializers.agent_fix import AgentFixListEnvironmentSerializer
from simulate.services.harness_environment import (
    _with_agent_type,
    agent_type,
    annotate_for_list,
)


def _make_env(organization, workspace, *, payload=None):
    return HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessJob.State.COMPLETED,
        payload=payload or {"agent": {"connector": "auto"}},
    )


def test_agent_fix_list_environment_serializer_accepts_null_agent_type():
    serializer = AgentFixListEnvironmentSerializer(
        data={"id": str(uuid.uuid4()), "name": "Undecided Design", "agent_type": None}
    )
    assert serializer.fields["agent_type"].allow_null is True
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["agent_type"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "raw_modality",
    ["\tvoice\t", "\nvoice\n", "\t\nVOICE \r\n"],
)
def test_whitespace_modality_tabs_and_newlines_match_between_sql_and_python(
    organization, workspace, raw_modality
):
    env_snapshot = _make_env(organization, workspace)
    HostedHarnessStageOutput.objects.create(
        job=env_snapshot,
        title="Contract",
        kind="contract",
        data={"modality": raw_modality},
    )

    env_version = _make_env(organization, workspace)
    ver = HarnessEnvironmentVersion.objects.create(
        job=env_version,
        organization=organization,
        workspace=workspace,
        version_number=1,
        archive_size=0,
        documents={"contract": {"modality": raw_modality}},
    )
    env_version.environment_version = ver
    env_version.save(update_fields=["environment_version"])

    for env in (env_snapshot, env_version):
        sql_row = _with_agent_type(
            HostedHarnessJob.no_workspace_objects.filter(pk=env.pk)
        ).get()
        listed = annotate_for_list(
            HostedHarnessJob.no_workspace_objects.filter(pk=env.pk)
        ).get()
        py_type = agent_type(
            listed,
            contract=(ver.documents["contract"] if env.pk == env_version.pk else None),
        )
        assert sql_row.list_agent_type == AGENT_TYPE_VOICE
        assert py_type == AGENT_TYPE_VOICE


@pytest.mark.django_db
def test_two_active_normalized_contracts_agree_between_sql_and_python(
    organization, workspace
):
    env = _make_env(organization, workspace)
    older = HostedHarnessStageOutput.objects.create(
        job=env,
        title="Older Contract",
        kind="contract",
        data={"modality": AGENT_TYPE_VOICE},
    )
    newer = HostedHarnessStageOutput.objects.create(
        job=env,
        title="Newer Contract",
        kind="contract",
        data={"modality": AGENT_TYPE_CHAT},
    )
    now = timezone.now()
    HostedHarnessStageOutput.no_workspace_objects.filter(pk=older.pk).update(
        created_at=now - timedelta(minutes=5)
    )
    HostedHarnessStageOutput.no_workspace_objects.filter(pk=newer.pk).update(
        created_at=now
    )

    sql_row = _with_agent_type(
        HostedHarnessJob.no_workspace_objects.filter(pk=env.pk)
    ).get()
    listed = annotate_for_list(
        HostedHarnessJob.no_workspace_objects.filter(pk=env.pk)
    ).get()

    assert stage_output(env, "contract") == {"modality": AGENT_TYPE_CHAT}
    assert agent_type(listed) == AGENT_TYPE_CHAT
    assert sql_row.list_agent_type == AGENT_TYPE_CHAT


@pytest.mark.django_db
@pytest.mark.parametrize("bad_contract", [["not", "an", "object"], "voice", 42, True])
def test_non_object_version_contract_falls_back_to_voice_snapshot(
    organization, workspace, bad_contract
):
    env = _make_env(organization, workspace)
    HostedHarnessStageOutput.objects.create(
        job=env,
        title="Snapshot Contract",
        kind="contract",
        data={"modality": AGENT_TYPE_VOICE},
    )
    ver = HarnessEnvironmentVersion.objects.create(
        job=env,
        organization=organization,
        workspace=workspace,
        version_number=1,
        archive_size=0,
        documents={"contract": bad_contract},
    )
    env.environment_version = ver
    env.save(update_fields=["environment_version"])

    sql_row = _with_agent_type(
        HostedHarnessJob.no_workspace_objects.filter(pk=env.pk)
    ).get()
    listed = annotate_for_list(
        HostedHarnessJob.no_workspace_objects.filter(pk=env.pk)
    ).get()

    assert sql_row.list_agent_type == AGENT_TYPE_VOICE
    assert agent_type(listed) == AGENT_TYPE_VOICE
