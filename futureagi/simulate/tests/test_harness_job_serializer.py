from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from simulate.credential_validation import MAX_AGENT_ENV_NAMES, MAX_ENV_CHOICES
from simulate.serializers.harness_job import (
    HarnessJobCreateSerializer,
    HarnessJobInfoSerializer,
    HarnessPreflightSerializer,
    HarnessStageOutputSerializer,
)
from simulate.serializers.harness_release import HarnessReleaseAgentRequestSerializer
from simulate.services.harness_releases import adaptation_payload
from simulate.tests.test_hosted_harness_parallelism import _create_data
from tfc.utils.serializer_fields import JsonValueField

RESERVED_MESSAGE = "metadata contains reserved execution-control keys"


def _errors(metadata, serializer_cls=HarnessJobCreateSerializer):
    data = _create_data(parallelism=1)
    data["metadata"] = metadata
    serializer = serializer_cls(data=data)
    serializer.is_valid()
    return serializer.errors


def _swagger_definitions():
    path = (
        Path(__file__).resolve().parents[3]
        / "api_contracts"
        / "openapi"
        / "swagger.json"
    )
    with path.open() as schema_file:
        return json.load(schema_file)["definitions"]


def test_observability_refusal_is_a_reserved_metadata_key():
    errors = _errors({"observability_refusal": {"code": "bound", "details": {}}})

    assert [str(message) for message in errors["metadata"]] == [RESERVED_MESSAGE]


def test_the_observability_choice_is_not_a_reserved_metadata_key():
    assert "metadata" not in _errors({"observability_enabled": True})
    assert "metadata" not in _errors({})


@pytest.mark.parametrize(
    "serializer_cls", [HarnessJobCreateSerializer, HarnessPreflightSerializer]
)
def test_the_create_and_preflight_bodies_accept_the_observability_choice(
    serializer_cls,
):
    data = _create_data(parallelism=1)
    data["metadata"] = {"observability_enabled": True, "name": "x"}
    serializer = serializer_cls(data=data)

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["metadata"]["observability_enabled"] is True
    assert serializer.validated_data["metadata"]["name"] == "x"


@pytest.mark.parametrize(
    "value",
    [{"nested": [True, None]}, [{"scenario_key": "a"}], "text", 1.5, False, None],
)
def test_stage_output_preserves_json_data(value):
    output = {
        "id": str(uuid4()),
        "title": "Stage",
        "summary": "",
        "kind": "result",
        "data": value,
    }

    assert HarnessStageOutputSerializer(output).data == output


def test_stage_output_data_is_a_required_json_value():
    field = HarnessStageOutputSerializer().fields["data"]

    assert isinstance(field, JsonValueField)
    assert field.required


def test_stage_output_requires_json_data_in_the_generated_contract():
    definition = _swagger_definitions()["HarnessStageOutput"]
    data = definition["properties"]["data"]

    assert "data" in definition["required"]
    assert data["x-json-value"] is True
    assert data.get("x-nullable") is not False


def test_a_null_metadata_value_is_still_accepted():
    assert "metadata" not in _errors({"name": None})


@pytest.mark.parametrize(
    "serializer_cls",
    [
        HarnessJobCreateSerializer,
        HarnessPreflightSerializer,
        HarnessJobInfoSerializer,
    ],
)
def test_metadata_values_are_open_json_in_the_serializer(serializer_cls):
    assert isinstance(serializer_cls().fields["metadata"].child, JsonValueField)


@pytest.mark.parametrize(
    "definition", ["HarnessJobCreate", "HarnessPreflight", "HarnessJobInfo"]
)
def test_metadata_values_are_open_json_in_the_generated_contract(definition):
    values = _swagger_definitions()[definition]["properties"]["metadata"][
        "additionalProperties"
    ]

    assert values["x-json-value"] is True


# What the scenario screens read: open objects carry any JSON value, and a change's `affects` is its scenario keys or
# `all`, so the generated types match what the server sends.
OPEN_OBJECTS = [
    ("HarnessEnvironmentWorld", "runtime"),
    ("HarnessEnvironmentScenario", "fixture"),
    ("HarnessEnvironmentScenario", "persona"),
    ("HarnessEnvironmentSettings", "source"),
    ("HarnessEnvironmentSettings", "runtime"),
    ("HarnessEnvironmentSettings", "security"),
    ("HarnessEnvironmentSettings", "artifacts"),
]


@pytest.mark.parametrize(("definition", "field"), OPEN_OBJECTS)
def test_the_scenario_screens_open_objects_carry_any_json_value(definition, field):
    values = _swagger_definitions()[definition]["properties"][field][
        "additionalProperties"
    ]

    assert values["x-json-value"] is True


@pytest.mark.parametrize("field", ["patch", "sources"])
def test_a_review_change_s_patch_and_sources_carry_any_json_value(field):
    items = _swagger_definitions()["HarnessReviewChange"]["properties"][field]["items"]

    assert items["additionalProperties"]["x-json-value"] is True


def test_a_review_change_affects_its_scenario_keys_or_all():
    from simulate.serializers.harness_environment import HarnessReviewChangeSerializer

    field = HarnessReviewChangeSerializer().fields["affects"]

    affects = _swagger_definitions()["HarnessReviewChange"]["properties"]["affects"]

    assert affects["x-string-or-array"] is True
    assert field.to_representation(["refund"]) == ["refund"]
    assert field.to_representation("all") == "all"


def test_the_run_warning_declares_the_scenarios_it_names():
    keys = _swagger_definitions()["HarnessRunWarning"]["properties"]["scenario_keys"]

    assert keys["type"] == "array" and keys["items"]["type"] == "string"


def test_a_readiness_fix_can_open_the_agent_s_versions():
    category = _swagger_definitions()["HarnessCapabilityFix"]["properties"]["category"]

    assert "agent_version" in category["enum"]


def _source_errors(source):
    data = _create_data(parallelism=1)
    data["source"] = {**data["source"], **source}
    serializer = HarnessJobCreateSerializer(data=data)
    serializer.is_valid()
    return serializer.errors.get("source", {})


_GITHUB = {"kind": "github", "repository": "acme/agent", "visibility": "public"}


def test_subfolder_is_refused_until_the_sandbox_reads_it(settings):
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False

    errors = _source_errors({**_GITHUB, "subfolder": "agents/support"})

    assert "not supported yet" in str(errors["subfolder"][0])
    assert "subfolder" not in _source_errors({**_GITHUB, "subfolder": ""})


def test_subfolder_only_on_a_github_source(settings):
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True

    errors = _source_errors({"subfolder": "agents/support"})

    assert "only a github source" in str(errors["subfolder"][0])


@pytest.mark.parametrize(
    "subfolder", ["agents/support", "my..agent", "a-b_c.d/e", "", None]
)
def test_subfolder_accepts_a_relative_folder(settings, subfolder):
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True

    assert "subfolder" not in _source_errors({**_GITHUB, "subfolder": subfolder})


@pytest.mark.parametrize(
    "subfolder", ["/agents", "agents/", "../agents", "agents/../x", ".", "a//b", "a b"]
)
def test_subfolder_refuses_an_unsafe_path(settings, subfolder):
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True

    assert "subfolder" in _source_errors({**_GITHUB, "subfolder": subfolder})


@pytest.mark.parametrize("missing", ["bundle_artifact_id", "archive_artifact_id"])
def test_bundle_source_requires_bundle_and_archive_ids(missing):
    from uuid import uuid4

    from simulate.serializers.harness_job import HarnessSourceSerializer

    source = {
        "kind": "bundle",
        "bundle_artifact_id": str(uuid4()),
        "archive_artifact_id": str(uuid4()),
    }
    source.pop(missing)
    serializer = HarnessSourceSerializer(data=source)
    assert not serializer.is_valid()
    assert missing in serializer.errors


def test_bundle_source_accepted():
    from uuid import uuid4

    from simulate.serializers.harness_job import HarnessSourceSerializer

    serializer = HarnessSourceSerializer(
        data={
            "kind": "bundle",
            "bundle_artifact_id": str(uuid4()),
            "archive_artifact_id": str(uuid4()),
        }
    )
    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize(
    "key", ["authoring_object_key", "simulation_only", "provided_bundle"]
)
def test_user_metadata_cannot_set_authoring_object_key(key):
    assert RESERVED_MESSAGE in str(_errors({key: True}).get("metadata", ""))


@pytest.mark.parametrize(
    "serializer_cls", [HarnessJobCreateSerializer, HarnessPreflightSerializer]
)
@pytest.mark.parametrize(
    "key",
    [
        "build_checkpoint",
        "build_resume",
        "build_user_inputs",
        "customization",
        "customization_parked",
        "customization_result",
        "customization_resume_object_key",
        "conversation_checkpoints",
        "draft_saves",
        "draft_validation",
        "evidence_adds",
        "failed_scenario_changes",
        "scenario_extend",
        "provided_bundle_recorded",
        "environment_job_id",
        "run_request",
        "version_pins",
        "release_versions",
        "execution_manifest",
        "coding_agent_key_id",
        "rl_api_key_id",
        "policy_endpoint",
        "policy_routed_seen",
        "alk_features",
        "harness_spend",
        "usage_limit",
        "usage_reports",
        "authoring_usage_reports",
        "certify_only",
        "agent_reading",
        "scenario_proving",
        "scenario_keys",
        "proving_asked",
        "validation_outcome",
        "scenario_proofs_recorded",
        "held_back_locked_version_id",
        "held_back_read_left_out",
        "rl_test_eval",
    ],
)
def test_user_metadata_cannot_set_the_platforms_own_job_records(serializer_cls, key):
    errors = _errors({"name": "x", key: {"any": "value"}}, serializer_cls)

    assert [str(message) for message in errors["metadata"]] == [RESERVED_MESSAGE]


def test_the_platforms_job_records_are_named_as_the_services_write_them():
    from simulate.selectors import held_back
    from simulate.services import (
        harness_agent_versions,
        harness_build_checkpoint,
        harness_held_builds,
        harness_usage,
        hosted_harness,
        sandbox_admission,
    )
    from simulate.services.harness_versioning import first_build, validation

    for key in (
        harness_agent_versions.HAND_MOVE_KEY,
        harness_build_checkpoint.BUILD_CHECKPOINT_KEY,
        harness_build_checkpoint.BUILD_RESUME_KEY,
        harness_build_checkpoint.BUILD_USER_INPUTS_KEY,
        harness_held_builds.HOLD_KEY,
        harness_usage.NATIVE_RUN_BUDGET_KEY,
        held_back.HELD_BACK_METADATA_KEY,
        held_back.VERIFY_LOCKED_VERSION_KEY,
        held_back.VERIFY_READ_LEFT_OUT_KEY,
        hosted_harness.RERUN_EXECUTION_KEYS,
        sandbox_admission.CAPACITY_WAIT_FROM_KEY,
        first_build.BASE_KEY,
        first_build.UNREAD_KEY,
        validation.MOVE_RESULT,
        validation.MOVE_TRIES_KEY,
        validation.MOVE_BUSY_WAITS_KEY,
        validation.MOVE_BUSY_WAIT_SINCE_KEY,
        *hosted_harness.RUN_DROPPED_METADATA,
    ):
        assert RESERVED_MESSAGE in str(_errors({key: True}).get("metadata")), key


def test_release_adaptation_reuses_write_only_hosted_credentials():
    organization = SimpleNamespace(id=uuid4())
    world = SimpleNamespace(
        parent_id=None, digest="world", name="Order support", object_key="world.tar.gz"
    )
    suite = SimpleNamespace(
        id=uuid4(),
        organization_id=organization.id,
        environment=world,
        personas=[{}],
        digest="suite",
        name="Order scenarios",
        object_key="suite.tar.gz",
    )
    version = SimpleNamespace(
        id=uuid4(),
        organization_id=organization.id,
        agent_definition=SimpleNamespace(agent_type="voice"),
        agent_definition_id=uuid4(),
        configuration_snapshot={},
    )
    credential = "release-credential-fixture"
    serializer = HarnessReleaseAgentRequestSerializer(
        data={
            "suite_id": str(suite.id),
            "agent_version_id": str(version.id),
            "agent": {
                "connector": "vapi",
                "mode": "provider_import",
                "config": {"assistant_id": "order-agent"},
            },
            "credential_values": {"VAPI_API_KEY": credential},
            "name": "Order release",
            "idempotency_key": "use-release",
        },
    )

    assert serializer.is_valid(), serializer.errors
    assert credential not in json.dumps(serializer.data, default=str)
    data = serializer.validated_data
    job = adaptation_payload(
        organization,
        suite=suite,
        agent=data["agent"],
        agent_version=version,
        name=data["name"],
        secret_values=data["credential_values"],
    )
    assert job.pop("credential_values") == {"VAPI_API_KEY": credential}
    assert "VAPI_API_KEY" in job["agent"]["secret_refs"]
    assert credential not in json.dumps(job)


def test_build_resume_and_status_schemas_are_typed_in_generated_contract():
    definitions = _swagger_definitions()

    status_props = definitions["HarnessJobStatus"]["properties"]
    assert (
        status_props["failure_summary"]["$ref"]
        == "#/definitions/HarnessBuildFailureSummary"
    )
    assert (
        status_props["input_request"]["$ref"]
        == "#/definitions/HarnessBuildInputRequest"
    )
    assert status_props["checkpoint"]["$ref"] == "#/definitions/HarnessBuildCheckpoint"

    resume_req = definitions["HarnessEnvironmentBuildResumeRequest"]["properties"]
    assert (
        resume_req["secret_files"]["additionalProperties"]["$ref"]
        == "#/definitions/HarnessBuildSecretFileRef"
    )
    assert resume_req["agent_config"]["additionalProperties"]["x-json-value"] is True

    resume_resp = definitions["HarnessEnvironmentBuildResumeResponse"]["properties"]
    assert (
        resume_resp["probes"]["items"]["$ref"]
        == "#/definitions/HarnessCredentialProbeResult"
    )

    counts = definitions["HarnessEnvironmentStatusCounts"]
    assert "needs_input" in counts["required"]


def _with_required_names(names):
    data = _create_data(parallelism=1)
    if names is not None:
        data["required_env_names"] = names
    return HarnessJobCreateSerializer(data=data)


def test_required_env_names_drop_reserved_and_invalid_names_and_repeats():
    serializer = _with_required_names(
        ["B_KEY", "SIMULATOR_TOKEN", "1BAD", "A_KEY", "ALK_RUN_ID", "a-b", "B_KEY"]
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["required_env_names"] == ["B_KEY", "A_KEY"]


def test_required_env_names_are_optional():
    serializer = _with_required_names(None)

    assert serializer.is_valid(), serializer.errors
    assert "required_env_names" not in serializer.validated_data


def test_required_env_names_are_never_echoed():
    serializer = _with_required_names(["A_KEY"])

    assert serializer.is_valid(), serializer.errors
    assert "required_env_names" not in serializer.data


def test_too_many_required_env_names_are_refused():
    serializer = _with_required_names(
        [f"KEY_{index}" for index in range(MAX_AGENT_ENV_NAMES + 1)]
    )

    assert not serializer.is_valid()
    assert "required_env_names" in serializer.errors


def _with_required_choices(choices):
    data = _create_data(parallelism=1)
    data["required_env_choices"] = choices
    return HarnessJobCreateSerializer(data=data)


def test_required_env_choices_keep_groups_of_two_or_more_usable_names():
    serializer = _with_required_choices(
        [
            ["OPENAI_API_KEY", "AGENTCC_API_KEY", "1BAD"],
            ["SIMULATOR_TOKEN", "A_KEY"],
            ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
        ]
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["required_env_choices"] == [
        ["AGENTCC_API_KEY", "OPENAI_API_KEY"]
    ]
    assert "required_env_choices" not in serializer.data


def test_too_many_required_env_choices_are_refused():
    serializer = _with_required_choices(
        [[f"A_{index}", f"B_{index}"] for index in range(MAX_ENV_CHOICES + 1)]
    )

    assert not serializer.is_valid()
    assert "required_env_choices" in serializer.errors


@pytest.mark.parametrize(
    "name",
    [
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_POLICY_API_KEY",
        "fi_api_key",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "API_TOKEN",
        "SLACK_BOT_TOKEN",
        "DATABASE_PASSWORD",
        "DB_PASS",
        "SENTRY_DSN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "CLIENT_SECRET",
        "AUTH_HEADER",
        "BEARER_TOKEN",
        "SERVICE_ROLE",
    ],
)
def test_is_sensitive_environment_name_flags_credentials(name):
    from simulate import credential_validation

    detector = getattr(credential_validation, "is_sensitive_environment_name", None)
    assert detector is not None
    assert detector(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "FI_BASE_URL",
        "FI_TRACES_URL",
        "OPENAI_BASE_URL",
        "ENDPOINT_URL",
        "DB_URL",
        "LOG_LEVEL",
        "APP_REGION",
        "MAX_TOKENS",
        "MAX_TOKEN",
        "TOKEN_LIMIT",
        "PROMPT_TOKEN",
        "OUTPUT_TOKEN",
        "PUBLIC_KEY_ID",
        "KEYBOARD",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "OPENAI_KEY",
        "PLAINTEXT_KEY",
        "",
    ],
)
def test_is_sensitive_environment_name_allows_non_secret_settings(name):
    from simulate import credential_validation

    detector = getattr(credential_validation, "is_sensitive_environment_name", None)
    assert detector is not None
    assert detector(name) is False


def test_private_github_without_installation_says_how_to_connect():
    errors = _source_errors({**_GITHUB, "visibility": "private"})

    assert [str(message) for message in errors["installation_id"]] == [
        "This repository is private. Install the Future AGI GitHub App on it and "
        "enter its installation ID."
    ]


@pytest.mark.parametrize(
    "serializer_cls", [HarnessJobCreateSerializer, HarnessPreflightSerializer]
)
@pytest.mark.parametrize("connector", ["http", "chat_endpoint"])
@pytest.mark.parametrize("mode", [None, "connect_only"])
def test_chat_endpoint_refuses_remote_source(serializer_cls, connector, mode):
    data = _create_data(parallelism=1)
    data["source"] = {
        "kind": "remote",
        "endpoint": "https://chat.example.com/v1/chat",
    }
    agent = {
        "connector": connector,
        "config": {"url": "https://chat.example.com/v1/chat"},
        "secret_refs": {},
    }
    if mode is not None:
        agent["mode"] = mode
    data["agent"] = agent

    serializer = serializer_cls(data=data)
    assert not serializer.is_valid()
    assert "source" in serializer.errors


@pytest.mark.parametrize(
    "serializer_cls", [HarnessJobCreateSerializer, HarnessPreflightSerializer]
)
@pytest.mark.parametrize("connector", ["http", "chat_endpoint"])
@pytest.mark.parametrize("source", [None, {"kind": "provider"}])
def test_chat_endpoint_accepts_omitted_or_provider_source(
    serializer_cls, connector, source
):
    data = _create_data(parallelism=1)
    if source is None:
        data.pop("source", None)
    else:
        data["source"] = source
    data["agent"] = {
        "connector": connector,
        "mode": "connect_only",
        "config": {"url": "https://chat.example.com/v1/chat"},
        "secret_refs": {},
    }

    serializer = serializer_cls(data=data)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source"]["kind"] == "provider"
