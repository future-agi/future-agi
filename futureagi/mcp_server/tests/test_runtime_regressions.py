import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connections
from django.db.models import QuerySet
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.tests.test_rbac_regressions import _viewer_client
from mcp_server.api_executor import (
    APIExecutionError,
    MCPRequestContext,
    ensure_urlconf_loaded,
    executor,
    load_urlconf_outside_workspace,
)
from mcp_server.generated_registry import registry
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.usage_helpers import (
    REDACTED,
    get_enabled_tools,
    get_or_create_connection,
    get_or_create_session,
    holds_redacted_value,
    redact_params,
    update_session_counters,
)
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.run_prompt import PromptTemplate
from model_hub.serializers.contracts import CreateEmptyDatasetRequestSerializer
from model_hub.serializers.prompt_requests import PromptRunRequestSerializer
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_workspace,
    workspace_context,
)


def test_workbench_save_accepts_existing_nullable_provider_settings():
    serializer = PromptRunRequestSerializer(
        data={
            "is_run": None,
            "name": "Saved prompt",
            "variable_names": {},
            "placeholders": [],
            "evaluation_configs": [],
            "source": "dataset",
            "prompt_config": [
                {
                    "messages": [{"role": "user", "content": "Hello"}],
                    "configuration": {
                        "model": "gpt-4o-mini",
                        "temperature": None,
                        "max_tokens": None,
                        "response_format": None,
                    },
                }
            ],
        }
    )
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_usage_never_persists_nested_provider_credentials(mcp_session):
    from mcp_server.usage_helpers import record_usage

    params = {
        "agent_name": "Support",
        "api_key": "secret-provider-key",
        "config": {"livekit_api_secret": "nested-secret"},
        "providers": [{"websocket_headers": {"X-Custom-Auth": "private-header"}}],
    }
    record_usage(
        mcp_session,
        "create_agent",
        "simulation",
        params,
        "error",
        "Invalid secret-provider-key",
        10,
    )
    record = mcp_session.usage_records.get()
    assert record.request_params["agent_name"] == "Support"
    assert record.request_params["api_key"] == "[Filtered]"
    assert record.request_params["config"]["livekit_api_secret"] == "[Filtered]"
    assert record.request_params["providers"][0]["websocket_headers"] == "[Filtered]"
    assert "secret-provider-key" not in record.error_message
    assert params["api_key"] == "secret-provider-key"


@pytest.mark.django_db
def test_usage_filters_vapi_public_key_and_public_api_key(mcp_session):
    from mcp_server.usage_helpers import record_usage

    params = {
        "agent_name": "Voice agent",
        "vapi_public_key": "vapi-pub-secret",
        "config": {"public_api_key": "legacy-pub-secret"},
    }
    record_usage(
        mcp_session,
        "create_agent",
        "simulation",
        params,
        "error",
        "Failed with vapi-pub-secret",
        10,
    )
    record = mcp_session.usage_records.get()
    assert record.request_params["agent_name"] == "Voice agent"
    assert record.request_params["vapi_public_key"] == "[Filtered]"
    assert record.request_params["config"]["public_api_key"] == "[Filtered]"
    assert "vapi-pub-secret" not in record.error_message
    assert params["vapi_public_key"] == "vapi-pub-secret"


@pytest.mark.django_db
def test_usage_keeps_candidate_ids_and_token_counts_with_their_errors(mcp_session):
    from mcp_server.usage_helpers import record_usage

    epoch_id = str(uuid.uuid4())
    candidate_id = str(uuid.uuid4())
    record_usage(
        mcp_session,
        "make_epoch_candidate_default",
        "epoch",
        {"id": epoch_id, "candidate_id": candidate_id},
        "error",
        "Candidate refused by checks",
        10,
    )
    record_usage(
        mcp_session,
        "run_prompt",
        "prompts",
        {"prompt_config": [{"configuration": {"max_tokens": 256}}]},
        "error",
        "Requested version not found",
        10,
    )
    record_usage(
        mcp_session,
        "save_environment_drafts",
        "epoch",
        {"candidates": {"a": str(uuid.uuid4()), "b": str(uuid.uuid4())}},
        "error",
        "Drafts refused",
        10,
    )
    epoch, prompt, drafts = mcp_session.usage_records.order_by("called_at")
    assert epoch.request_params["candidate_id"] == candidate_id
    assert epoch.error_message == "Candidate refused by checks"
    config = prompt.request_params["prompt_config"][0]["configuration"]
    assert config["max_tokens"] == 256
    assert prompt.error_message == "Requested version not found"
    assert "[Filtered]" not in drafts.request_params["candidates"].values()
    assert drafts.error_message == "Drafts refused"


@pytest.mark.django_db
def test_usage_still_filters_token_names_with_unexpected_values(mcp_session):
    from mcp_server.usage_helpers import record_usage

    record_usage(
        mcp_session,
        "run_prompt",
        "prompts",
        {
            "max_tokens": "sk-live-secret",
            "candidate_id": "sk-live-secret",
            "access_token": "sk-live-secret",
        },
        "error",
        "Invalid sk-live-secret",
        10,
    )
    record = mcp_session.usage_records.get()
    assert record.request_params["max_tokens"] == "[Filtered]"
    assert record.request_params["candidate_id"] == "[Filtered]"
    assert record.request_params["access_token"] == "[Filtered]"
    assert "sk-live-secret" not in record.error_message


@pytest.mark.django_db
def test_usage_keeps_only_path_size_and_sha256_of_published_skill_files(mcp_session):
    from mcp_server.usage_helpers import record_usage

    text = "---\nname: usage-skill\n---\n\nPRIVATE-SKILL-TEXT-MARKER 雪\n"
    files = [
        {"path": "SKILL.md", "content": text},
        {"path": "references/empty.md", "content": ""},
    ]
    for dry_run in (True, False):
        record_usage(
            mcp_session,
            "publish_skill",
            "skills",
            {"files": files, "dry_run": dry_run, "note": "first version"},
            "success",
            "",
            10,
        )
    dry, real = mcp_session.usage_records.order_by("called_at")
    expected = [
        {
            "path": "SKILL.md",
            "size_bytes": len(text.encode()),
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        },
        {
            "path": "references/empty.md",
            "size_bytes": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
        },
    ]
    for record, dry_run in ((dry, True), (real, False)):
        assert record.request_params["files"] == expected
        assert record.request_params["dry_run"] is dry_run
        assert record.request_params["note"] == "first version"
        assert "PRIVATE-SKILL-TEXT-MARKER" not in json.dumps(record.request_params)
    assert files[0]["content"] == text


@pytest.mark.django_db
def test_usage_filters_malformed_publish_files_and_argument_errors(
    mcp_session, user, organization, workspace
):
    from mcp_server.usage_helpers import record_usage

    marker = "PRIVATE-SKILL-TEXT-MARKER"
    # The message is the one the executor itself raises for these arguments.
    with pytest.raises(APIExecutionError) as refused:
        executor.execute_sync(
            registry.get("publish_skill"),
            {"files": marker},
            MCPRequestContext(
                user=user, organization=organization, workspace=workspace
            ),
        )
    assert refused.value.status_code == 400
    assert marker in str(refused.value)
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {"files": marker},
        "error",
        str(refused.value),
        10,
    )
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {
            "files": [
                marker,
                {"path": 7, "content": {"text": marker}, "extra": marker},
            ]
        },
        "error",
        "Review and acknowledge the warnings before publishing.",
        10,
    )
    malformed, odd = mcp_session.usage_records.order_by("called_at")
    assert malformed.request_params["files"] == "[Filtered]"
    assert marker not in malformed.error_message
    assert odd.request_params["files"] == ["[Filtered]", {"path": "[Filtered]"}]
    assert marker not in json.dumps(odd.request_params)
    # Errors the publish endpoint raises hold no file text and stay readable.
    assert odd.error_message == "Review and acknowledge the warnings before publishing."


def _publish_schema_fields():
    properties = registry.get("publish_skill").input_schema["properties"]
    return set(properties) - {"files"}


def test_publish_skill_allowlist_is_the_tools_own_non_file_fields():
    from mcp_server.usage_helpers import _file_text_tool_keys

    assert _file_text_tool_keys("publish_skill") == _publish_schema_fields()
    assert _publish_schema_fields() == {
        "note",
        "labels",
        "tags",
        "dry_run",
        "acknowledge_warnings",
        "expected_digest",
        "expected_release_revision",
        "expected_head_version",
        "expected_head_digest",
        "evidence_run_id",
    }


@pytest.mark.django_db
def test_usage_redacts_unknown_publish_keys_with_or_without_files(mcp_session):
    from mcp_server.usage_helpers import FILTERED_NAMES_KEY, record_usage

    marker = "PRIVATE-SKILL-TEXT-MARKER"
    digest = "sha256:" + "0" * 64
    kept = {
        "note": "first version",
        "labels": ["prod"],
        "tags": ["a"],
        "dry_run": True,
        "acknowledge_warnings": False,
        "expected_digest": digest,
        "expected_release_revision": 0,
        "expected_head_version": None,
        "expected_head_digest": digest,
        "evidence_run_id": "00000000-0000-4000-8000-000000000001",
    }
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {
            **kept,
            "files": [{"path": "SKILL.md", "content": marker}],
            "file": marker,
            "documents": [{"path": "SKILL.md", "content": marker}],
        },
        "success",
        "",
        10,
    )
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        # Text in the place of an ID is not an ID: the name stays, the text goes.
        {"bundle": {"SKILL.md": marker}, "evidence_run_id": marker},
        "success",
        "",
        10,
    )
    with_files, without_files = mcp_session.usage_records.order_by("called_at")
    stored = with_files.request_params
    for key, value in kept.items():
        assert stored[key] == value
    # Unknown names are only counted, never stored.
    assert "file" not in stored
    assert "documents" not in stored
    assert stored[FILTERED_NAMES_KEY] == 2
    assert stored["files"][0]["path"] == "SKILL.md"
    assert without_files.request_params == {
        FILTERED_NAMES_KEY: 1,
        "evidence_run_id": "[Filtered]",
    }
    for record in (with_files, without_files):
        assert marker not in json.dumps(record.request_params)


@pytest.mark.django_db
def test_usage_keeps_only_publish_paths_the_skills_api_accepts(mcp_session):
    from mcp_server.usage_helpers import record_usage
    from model_hub.services.skills_hub.limits import MAX_PATH

    secret = "AKIA" + "Q" * 16
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {
            "files": [
                {"path": "a" * MAX_PATH, "content": "x"},
                {"path": "a" * (MAX_PATH + 1), "content": "x"},
                {"path": "a" * 10_000, "content": "x"},
                {"path": "../SKILL.md", "content": "x"},
                {"path": "/SKILL.md", "content": "x"},
                {"path": "scripts\\run.sh", "content": "x"},
                {"path": f"references/{secret}.md", "content": "x"},
            ]
        },
        "success",
        "",
        10,
    )
    stored = mcp_session.usage_records.get().request_params["files"]
    assert [item["path"] for item in stored] == [
        "a" * MAX_PATH,
        "[Filtered]",
        "[Filtered]",
        "[Filtered]",
        "[Filtered]",
        "[Filtered]",
        "references/[redacted, 20 chars].md",
    ]
    assert secret not in json.dumps(stored)


@pytest.mark.django_db
def test_usage_keeps_publish_file_summaries_up_to_the_file_cap(
    mcp_session, monkeypatch
):
    from mcp_server.usage_helpers import record_usage
    from model_hub.services.skills_hub import limits

    monkeypatch.setattr(limits, "MAX_FILES", 3)
    files = [{"path": f"f{n}.md", "content": "x"} for n in range(5)]
    record_usage(
        mcp_session, "publish_skill", "skills", {"files": files}, "success", "", 10
    )
    stored = mcp_session.usage_records.get().request_params["files"]
    assert [item["path"] for item in stored[:3]] == ["f0.md", "f1.md", "f2.md"]
    assert stored[3:] == ["[Filtered]"]


@pytest.mark.parametrize(
    "params",
    [
        {"agent_id": "a1", "api_key": "typed"},
        {"env_values": {"DATABASE_URL": "typed", "MODE": "typed"}},
        {"source": {"environment_values": {"DATABASE_URL": "typed"}}},
        {"providers": [{"websocket_headers": {"X-Custom-Auth": "typed"}}]},
        {"servers": [{"env": [{"name": "MODE", "value": "typed"}]}]},
        # Not secrets, but their names are filtered as well.
        {"packet": {"candidate_digest": f"sha256:{'a' * 64}"}},
        {"harness": {"context_tokens": 131072}},
        {"expected_drafts": {"environment": {"id": "d1", "revision": 3}}},
    ],
)
def test_filtered_params_are_recognized_when_they_are_sent_back(params):
    assert holds_redacted_value(params) is False
    assert holds_redacted_value(redact_params(params)) is True


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        # The filter text put back into the shape the tool asks for.
        ({"websocket_headers": {"X-Custom-Auth": REDACTED}}, True),
        ({"env": [{"name": "MODE", "value": REDACTED}]}, True),
        ({"env_values": json.dumps({"MODE": "typed", "KEY": REDACTED})}, True),
        # Ordinary data, such as a cell copied from a scrubbed log.
        ({"rows": [{"cells": [{"column_name": "in", "value": REDACTED}]}]}, False),
        ({"new_value": json.dumps({"authorization": REDACTED})}, False),
        # Only the whole value counts, also where a secret belongs.
        ({"api_key": f"typed{REDACTED}typed"}, False),
        ({"env_values": {"NOTE": f"Scrub to {REDACTED}", "PORT": 8080}}, False),
        ({"api_key": None, "max_tokens": 200}, False),
        ({}, False),
    ],
)
def test_only_the_whole_filter_text_in_a_secret_place_is_recognized(params, expected):
    assert holds_redacted_value(params) is expected


_PUBLISH_MARKER = "PRIVATE-SKILL-TEXT-MARKER"


@pytest.fixture
def publish_limits(monkeypatch):
    from types import SimpleNamespace

    from model_hub.services.skills_hub import limits

    defaults = limits.derive(SimpleNamespace())
    for name in ("MAX_FILES", "MAX_FILE_BYTES", "MAX_VERSION_BYTES"):
        monkeypatch.setattr(limits, name, defaults[name])
    return limits


def _publish_file(index, size, batch=0):
    path = f"references/{index}.md"
    text = f"{_PUBLISH_MARKER}-{batch}-{index} 雪\n"
    if index == 0:
        path = "SKILL.md"
        text = (
            "---\nname: usage-skill\n"
            "description: Use when checking usage records for published skills.\n"
            f"---\n\n{text}"
        )
    return {"path": path, "content": text + "x" * (size - len(text.encode()))}


def _publish_files_at_limit(limits, *, batch=0, extra_files=0):
    # Reserve one full-size reference and spread the remaining bytes over the rest.
    count = limits.MAX_FILES + extra_files - 1
    size, remainder = divmod(limits.MAX_VERSION_BYTES - limits.MAX_FILE_BYTES, count)
    sizes = [size] * count
    sizes[0] += remainder
    sizes.append(limits.MAX_FILE_BYTES)
    return [_publish_file(i, size, batch) for i, size in enumerate(sizes)]


def _expected_publish_summaries(files):
    return [
        {
            "path": file["path"],
            "size_bytes": len(file["content"].encode()),
            "sha256": hashlib.sha256(file["content"].encode()).hexdigest(),
        }
        for file in files
    ]


def _record_publish_usage(session, files):
    from mcp_server.usage_helpers import record_usage

    record_usage(
        session, "publish_skill", "skills", {"files": files}, "success", "", 10
    )


@pytest.mark.django_db
def test_usage_keeps_only_digests_at_publish_limits(mcp_session, publish_limits):
    files = _publish_files_at_limit(publish_limits)
    sizes = [len(file["content"].encode()) for file in files]
    assert len(files) == publish_limits.MAX_FILES
    assert max(sizes) == publish_limits.MAX_FILE_BYTES
    assert sum(sizes) == publish_limits.MAX_VERSION_BYTES

    expected = _expected_publish_summaries(files)
    _record_publish_usage(mcp_session, files)
    stored = mcp_session.usage_records.get().request_params
    assert stored == {"files": expected}
    assert _PUBLISH_MARKER not in json.dumps(stored)


@pytest.mark.django_db
def test_publish_usage_size_grows_only_by_size_digits(mcp_session, publish_limits):
    small_size, large_size = 256, publish_limits.MAX_FILE_BYTES
    expected = []
    for size in (small_size, large_size):
        files = [_publish_file(0, size)]
        expected.append({"files": _expected_publish_summaries(files)})
        _record_publish_usage(mcp_session, files)

    small, large = mcp_session.usage_records.order_by("called_at")
    assert [small.request_params, large.request_params] == expected
    small_bytes = len(json.dumps(small.request_params))
    large_bytes = len(json.dumps(large.request_params))
    assert large_bytes - small_bytes == len(str(large_size)) - len(str(small_size))


@pytest.mark.django_db
def test_usage_marks_one_file_past_the_publish_limit(mcp_session, publish_limits):
    files = _publish_files_at_limit(publish_limits, extra_files=1)
    assert len(files) == publish_limits.MAX_FILES + 1
    expected = _expected_publish_summaries(files[: publish_limits.MAX_FILES])
    _record_publish_usage(mcp_session, files)
    stored = mcp_session.usage_records.get().request_params
    assert stored == {"files": [*expected, "[Filtered]"]}
    assert _PUBLISH_MARKER not in json.dumps(stored)


@pytest.mark.django_db(transaction=True)
def test_parallel_publish_usage_keeps_digests_separate(mcp_session, publish_limits):
    batches = [_publish_files_at_limit(publish_limits, batch=i) for i in range(4)]
    expected = [{"files": _expected_publish_summaries(files)} for files in batches]
    barrier = Barrier(4)

    def record(files):
        try:
            with workspace_context(
                user=mcp_session.user,
                organization=mcp_session.organization,
                workspace=mcp_session.workspace,
            ):
                barrier.wait(timeout=10)
                _record_publish_usage(mcp_session, files)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(record, files) for files in batches]
        for future in futures:
            future.result(timeout=30)

    stored = list(mcp_session.usage_records.values_list("request_params", flat=True))
    assert len(stored) == 4
    assert _PUBLISH_MARKER not in json.dumps(stored)
    for params in expected:
        assert params in stored


@pytest.mark.django_db
def test_usage_stores_no_unknown_publish_argument_name(mcp_session):
    from mcp_server.usage_helpers import FILTERED_NAMES_KEY, record_usage

    marker = "PRIVATE-SKILL-TEXT-MARKER"
    secret = "AKIA" + "Q" * 16
    # A 32-hex key, as an organization API key is, starting with a letter.
    key_like = "f" + uuid.uuid4().hex[1:]
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {
            "files": [{"path": "SKILL.md", "content": "x"}],
            "note": "n",
            f"---\nname: first-skill\n---\n\n{marker}": 1,
            "n" * 65: 1,
            secret: 1,
            key_like: 1,
            "extra_name": 1,
        },
        "error",
        "",
        10,
    )
    stored = mcp_session.usage_records.get().request_params
    assert set(stored) == {"files", "note", FILTERED_NAMES_KEY}
    assert stored[FILTERED_NAMES_KEY] == 5
    text = json.dumps(stored)
    for name in (marker, "n" * 65, secret, key_like, "extra_name"):
        assert name not in text


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key, value",
    [
        ("note", "PRIVATE-SKILL-TEXT-MARKER" + "x" * 2001),
        ("labels", ["Not A Label PRIVATE-SKILL-TEXT-MARKER"]),
        ("expected_digest", "PRIVATE-SKILL-TEXT-MARKER"),
        ("expected_head_digest", "sha256:PRIVATE-SKILL-TEXT-MARKER"),
        ("dry_run", "PRIVATE-SKILL-TEXT-MARKER"),
    ],
)
def test_usage_redacts_publish_values_that_fail_their_schema(mcp_session, key, value):
    from mcp_server.usage_helpers import record_usage

    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {"files": [{"path": "SKILL.md", "content": "x"}], key: value},
        "error",
        "Invalid arguments",
        10,
    )
    stored = mcp_session.usage_records.get().request_params
    assert stored[key] == "[Filtered]"
    assert "PRIVATE-SKILL-TEXT-MARKER" not in json.dumps(stored)


@pytest.mark.django_db
def test_usage_redacts_publish_values_when_the_schema_cannot_be_evaluated(
    mcp_session, monkeypatch
):
    from types import SimpleNamespace

    from mcp_server.usage_helpers import record_usage

    broken = SimpleNamespace(
        input_schema={
            "properties": {
                "note": {"$ref": "#/definitions/missing"},
                "labels": {"type": 5},
            }
        }
    )
    monkeypatch.setattr(registry, "get", lambda name: broken)
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {"note": "PRIVATE-SKILL-TEXT-MARKER", "labels": ["x"]},
        "error",
        "",
        10,
    )
    stored = mcp_session.usage_records.get().request_params
    assert stored == {"note": "[Filtered]", "labels": "[Filtered]"}


@pytest.mark.django_db
def test_usage_keeps_publish_values_that_fit_their_schema(mcp_session):
    from mcp_server.usage_helpers import MAX_KEPT_CHARS, record_usage

    digest = "sha256:" + "a" * 64
    sent = {
        "note": "n" * MAX_KEPT_CHARS,
        "labels": ["prod", "stable-1"],
        "tags": ["a.b"],
        "dry_run": False,
        "acknowledge_warnings": True,
        "expected_digest": digest,
        "expected_release_revision": 3,
        "expected_head_version": 2,
        "expected_head_digest": digest,
    }
    record_usage(
        mcp_session,
        "publish_skill",
        "skills",
        {**sent, "files": [{"path": "SKILL.md", "content": "x"}]},
        "success",
        "",
        10,
    )
    stored = mcp_session.usage_records.get().request_params
    for key, value in sent.items():
        assert stored[key] == value


def test_schema_accepts_caches_validator_compilation_per_schema(monkeypatch):
    from types import SimpleNamespace

    from jsonschema import Draft7Validator

    from mcp_server import usage_helpers

    usage_helpers._compiled_property_validator.cache_clear()
    calls = 0
    real_check_schema = Draft7Validator.check_schema

    def counting_check_schema(schema):
        nonlocal calls
        calls += 1
        return real_check_schema(schema)

    monkeypatch.setattr(
        Draft7Validator, "check_schema", staticmethod(counting_check_schema)
    )
    tool = SimpleNamespace(
        input_schema={
            "properties": {
                "note": {"type": "string", "maxLength": 20},
                "broken": {"type": 5},
            }
        }
    )
    monkeypatch.setattr(registry, "get", lambda name: tool)

    assert usage_helpers._schema_accepts("publish_skill", "note", "ok") is True
    assert usage_helpers._schema_accepts("publish_skill", "note", "x" * 21) is False
    assert usage_helpers._schema_accepts("publish_skill", "note", "still ok") is True
    assert calls == 1

    # Malformed schemas are also cached and fail closed without re-running check_schema.
    assert usage_helpers._schema_accepts("publish_skill", "broken", "v") is False
    assert usage_helpers._schema_accepts("publish_skill", "broken", "v2") is False
    assert calls == 2

    # Replacing the tool schema compiles the new schema rather than returning a stale result.
    updated = SimpleNamespace(
        input_schema={"properties": {"note": {"type": "string", "maxLength": 5}}}
    )
    monkeypatch.setattr(registry, "get", lambda name: updated)
    assert usage_helpers._schema_accepts("publish_skill", "note", "toolong") is False
    assert calls == 3


def test_schema_accepts_enforces_nested_uuid_formats(monkeypatch):
    from types import SimpleNamespace

    from mcp_server import usage_helpers

    usage_helpers._compiled_property_validator.cache_clear()
    valid_id = str(uuid.uuid4())
    tool = SimpleNamespace(
        input_schema={
            "properties": {
                "nullable_id": {
                    "anyOf": [
                        {"type": "string", "format": "uuid"},
                        {"type": "null"},
                    ]
                },
                "run_ids": {
                    "type": "array",
                    "items": {"type": "string", "format": "uuid"},
                },
                "meta": {
                    "type": "object",
                    "properties": {"ref_id": {"$ref": "#/definitions/UuidRef"}},
                },
            },
            "definitions": {
                "UuidRef": {"type": "string", "format": "uuid"},
            },
        }
    )
    monkeypatch.setattr(registry, "get", lambda name: tool)

    assert (
        usage_helpers._schema_accepts("publish_skill", "nullable_id", valid_id) is True
    )
    assert usage_helpers._schema_accepts("publish_skill", "nullable_id", None) is True
    assert (
        usage_helpers._schema_accepts("publish_skill", "nullable_id", "not-a-uuid")
        is False
    )

    assert usage_helpers._schema_accepts("publish_skill", "run_ids", [valid_id]) is True
    assert (
        usage_helpers._schema_accepts(
            "publish_skill", "run_ids", [valid_id, "not-a-uuid"]
        )
        is False
    )

    assert (
        usage_helpers._schema_accepts("publish_skill", "meta", {"ref_id": valid_id})
        is True
    )
    assert (
        usage_helpers._schema_accepts("publish_skill", "meta", {"ref_id": "not-a-uuid"})
        is False
    )


def test_minimal_dataset_request_has_a_valid_model_type():
    serializer = CreateEmptyDatasetRequestSerializer(
        data={"new_dataset_name": "MCP dataset"}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["model_type"] == "GenerativeLLM"


@pytest.mark.django_db
def test_unknown_dataset_columns_reject_row_creation(user, workspace):
    dataset = Dataset.objects.create(
        name="MCP columns",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )
    with pytest.raises(APIExecutionError, match="missing") as error:
        executor.execute_sync(
            registry.get("add_dataset_rows"),
            {
                "dataset_id": str(dataset.id),
                "rows": [
                    {"cells": [{"column_name": "missing", "value": "must survive"}]}
                ],
            },
            MCPRequestContext(user, user.organization, workspace),
        )
    assert error.value.status_code == 400
    assert not Row.objects.filter(dataset=dataset).exists()


@pytest.mark.django_db
def test_urlconf_loading_refuses_to_run_inside_a_bound_workspace(user, workspace):
    # Importing view modules evaluates class-level querysets such as
    # ``queryset = Model.objects.all()``; a bound workspace would be pinned.
    clear_workspace_context()
    ensure_urlconf_loaded()
    with workspace_context(workspace, organization=user.organization, user=user):
        with pytest.raises(RuntimeError, match="before a workspace is bound"):
            ensure_urlconf_loaded()


@pytest.mark.django_db
def test_urlconf_loading_clears_bound_workspace_for_in_process_callers(user, workspace):
    with workspace_context(workspace, organization=user.organization, user=user):
        assert get_current_workspace() == workspace
        load_urlconf_outside_workspace()
        assert get_current_workspace() == workspace


@pytest.mark.django_db
def test_workspace_denial_preserves_forbidden_status(user, workspace):
    context = MCPRequestContext(user, user.organization, workspace)
    with patch(
        "mcp_server.api_executor.APIKeyAuthentication._set_workspace_context",
        side_effect=PermissionDenied("Read-only workspace"),
    ):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(
                registry.get("create_prompt_template"),
                {"name": "Must not be created"},
                context,
            )
    assert error.value.status_code == 403
    assert not PromptTemplate.objects.filter(name="Must not be created").exists()


def _org_member_with_own_workspace(organization, name):
    """A member-level user whose only workspace is a non-default one.

    Member level (not admin) means workspace access comes purely from the
    WorkspaceMembership row, so revoking it is a real loss of access.
    """
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email=f"{name}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=name,
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    own_workspace = Workspace.objects.create(
        name=f"{name} workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=member,
    )
    ws_membership = WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=own_workspace,
        role="Workspace Admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
        organization_membership=org_membership,
    )
    return member, own_workspace, org_membership, ws_membership


def _assert_denied_without_side_effects(context, dataset_name):
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            registry.get("create_dataset"),
            {"new_dataset_name": dataset_name},
            context,
        )
    assert error.value.status_code == 403
    assert not Dataset.no_workspace_objects.filter(name=dataset_name).exists()

    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(registry.get("list_datasets"), {}, context)
    assert error.value.status_code == 403


@pytest.mark.django_db
def test_revoked_workspace_membership_fails_closed(user, workspace):
    """Losing the credential's workspace must not fall back to another one.

    Django's resolver would otherwise auto-join the member to the default
    workspace and run the tool there, in a workspace the key never targeted.
    """
    from accounts.models.workspace import WorkspaceMembership

    member, own_workspace, _, ws_membership = _org_member_with_own_workspace(
        user.organization, "revoked-member"
    )
    context = MCPRequestContext(member, user.organization, own_workspace)
    executor.execute_sync(
        registry.get("create_dataset"), {"new_dataset_name": "before revoke"}, context
    )
    assert Dataset.no_workspace_objects.get(name="before revoke").workspace_id == (
        own_workspace.id
    )

    ws_membership.is_active = False
    ws_membership.save(update_fields=["is_active"])

    _assert_denied_without_side_effects(context, "after revoke")
    assert not Dataset.no_workspace_objects.filter(workspace=workspace).exists()
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).exists()


@pytest.mark.django_db
def test_deactivated_workspace_fails_closed(user, workspace):
    member, own_workspace, _, _ = _org_member_with_own_workspace(
        user.organization, "inactive-workspace-member"
    )
    context = MCPRequestContext(member, user.organization, own_workspace)

    own_workspace.is_active = False
    own_workspace.save(update_fields=["is_active"])

    _assert_denied_without_side_effects(context, "in deactivated workspace")
    assert not Dataset.no_workspace_objects.filter(workspace=workspace).exists()


@pytest.mark.django_db
def test_revoked_organization_membership_fails_closed(user, workspace):
    """A user removed from the org must get 403, not their next organization."""
    from accounts.models import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member, own_workspace, org_membership, _ = _org_member_with_own_workspace(
        user.organization, "moved-member"
    )
    other_org = Organization.objects.create(name="Other Organization")
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=other_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    other_workspace = Workspace.objects.create(
        name="Other default",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=member,
    )
    context = MCPRequestContext(member, user.organization, own_workspace)

    org_membership.is_active = False
    org_membership.save(update_fields=["is_active"])

    _assert_denied_without_side_effects(context, "after leaving org")
    assert not Dataset.no_workspace_objects.filter(organization=other_org).exists(), (
        "tool must not run in the user's other organization"
    )
    assert not Dataset.no_workspace_objects.filter(workspace=other_workspace).exists()


@pytest.mark.django_db
def test_resolved_tenant_drift_is_denied_even_if_membership_checks_pass(
    user, workspace
):
    """Defense in depth: if Django resolves any tenant other than the one the
    credential authenticated as, the executor refuses rather than proceeding."""
    from accounts.models.workspace import Workspace

    other_workspace = Workspace.objects.create(
        name="Drifted",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    context = MCPRequestContext(user, user.organization, workspace)

    def resolve_elsewhere(self, request, _user):
        request.organization = user.organization
        request.workspace = other_workspace

    with patch(
        "mcp_server.api_executor.APIKeyAuthentication._set_workspace_context",
        resolve_elsewhere,
    ):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(
                registry.get("create_dataset"),
                {"new_dataset_name": "drifted dataset"},
                context,
            )
    assert error.value.status_code == 403
    assert not Dataset.no_workspace_objects.filter(name="drifted dataset").exists()


@pytest.mark.django_db
def test_api_key_context_resolves_tenant_from_the_key(user, workspace):
    """With the OrgApiKey on the context, Django resolves the org from the key
    (as the REST API does) and the key's workspace is honoured."""
    from accounts.models import OrgApiKey

    member, own_workspace, _, _ = _org_member_with_own_workspace(
        user.organization, "keyed-member"
    )
    org_api_key = OrgApiKey.no_workspace_objects.create(
        organization=user.organization,
        workspace=own_workspace,
        user=member,
        type="user",
        enabled=True,
        api_key=f"fi-{uuid.uuid4().hex}",
        secret_key=f"sk-{uuid.uuid4().hex}",
    )
    context = MCPRequestContext(
        member, user.organization, own_workspace, api_key=org_api_key
    )

    executor.execute_sync(
        registry.get("create_dataset"), {"new_dataset_name": "keyed dataset"}, context
    )

    created = Dataset.no_workspace_objects.get(name="keyed dataset")
    assert created.workspace_id == own_workspace.id
    assert created.organization_id == user.organization.id


@pytest.mark.django_db
def test_workbench_get_requires_write_access_before_creating_a_draft(user, workspace):
    from model_hub.models.run_prompt import PromptVersion

    template = PromptTemplate.objects.create(
        name="Read-only workbench",
        organization=user.organization,
        workspace=workspace,
    )
    with patch(
        "accounts.models.user.User.can_write_to_workspace",
        return_value=False,
    ):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(
                registry.get("get_prompt_template"),
                {"id": str(template.id)},
                MCPRequestContext(user, user.organization, workspace),
            )
    assert error.value.status_code == 403
    assert not PromptVersion.objects.filter(original_template=template).exists()


def _workspace_role_user(organization, name, level, role):
    member, workspace, _, ws_membership = _org_member_with_own_workspace(
        organization, name
    )
    ws_membership.level = level
    ws_membership.role = role
    ws_membership.save(update_fields=["level", "role"])
    return member, workspace


@pytest.mark.django_db
def test_viewer_can_open_a_saved_prompt_template_without_a_new_version(user):
    from model_hub.models.run_prompt import PromptVersion
    from tfc.constants.levels import Level

    viewer, workspace = _workspace_role_user(
        user.organization, "tpl-viewer", Level.WORKSPACE_VIEWER, "Workspace Viewer"
    )
    template = PromptTemplate.objects.create(
        name="Saved template",
        organization=user.organization,
        workspace=workspace,
    )
    PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot={"messages": []},
        is_draft=False,
        is_default=True,
    )
    # The fixture's workspace is still bound; a cold URLconf would pin to it.
    load_urlconf_outside_workspace()

    result = executor.execute_sync(
        registry.get("get_prompt_template"),
        {"id": str(template.id)},
        MCPRequestContext(viewer, user.organization, workspace),
    )

    assert result["prompt_config"] == [{"messages": []}]
    assert PromptVersion.objects.filter(original_template=template).count() == 1


@pytest.mark.django_db
def test_viewer_cannot_create_a_first_draft_but_member_can(user):
    from model_hub.models.run_prompt import PromptVersion
    from tfc.constants.levels import Level

    viewer, workspace = _workspace_role_user(
        user.organization, "tpl-viewer2", Level.WORKSPACE_VIEWER, "Workspace Viewer"
    )
    template = PromptTemplate.objects.create(
        name="Versionless template",
        organization=user.organization,
        workspace=workspace,
    )
    load_urlconf_outside_workspace()
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            registry.get("get_prompt_template"),
            {"id": str(template.id)},
            MCPRequestContext(viewer, user.organization, workspace),
        )
    assert error.value.status_code == 403
    assert not PromptVersion.objects.filter(original_template=template).exists()

    member, member_workspace = _workspace_role_user(
        user.organization, "tpl-member", Level.WORKSPACE_MEMBER, "Workspace Member"
    )
    member_template = PromptTemplate.objects.create(
        name="Member template",
        organization=user.organization,
        workspace=member_workspace,
    )
    result = executor.execute_sync(
        registry.get("get_prompt_template"),
        {"id": str(member_template.id)},
        MCPRequestContext(member, user.organization, member_workspace),
    )
    assert result["is_draft"] is True
    assert PromptVersion.objects.filter(original_template=member_template).count() == 1


TOOL_CALL_URL = "/mcp/internal/tool-call/"


def _template(organization, workspace, name, *, saved):
    from model_hub.models.run_prompt import PromptVersion

    template = PromptTemplate.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    if saved:
        PromptVersion.objects.create(
            original_template=template,
            template_version="v1",
            prompt_config_snapshot={"messages": []},
            is_draft=False,
            is_default=True,
        )
    return template


def _versions(template):
    from model_hub.models.run_prompt import PromptVersion

    return PromptVersion.no_workspace_objects.filter(original_template=template)


@pytest.mark.django_db
def test_viewer_opens_a_saved_template_through_the_tool_call_route(user, workspace):
    template = _template(user.organization, workspace, "Transport saved", saved=True)
    client = _viewer_client(user.organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": "get_prompt_template", "params": {"id": str(template.id)}},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert response.data["result"]["data"]["prompt_config"] == [{"messages": []}]
    assert _versions(template).count() == 1


@pytest.mark.django_db
def test_tool_call_transport_still_refuses_viewer_drafts_and_writes(user, workspace):
    template = _template(
        user.organization, workspace, "Transport versionless", saved=False
    )
    client = _viewer_client(user.organization, workspace)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": "get_prompt_template", "params": {"id": str(template.id)}},
        format="json",
    )
    assert response.status_code == 403, response.data
    assert not _versions(template).exists()

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": "create_prompt_template", "params": {"name": "Viewer write"}},
        format="json",
    )
    assert response.status_code == 403, response.data
    assert not PromptTemplate.no_workspace_objects.filter(name="Viewer write").exists()


@pytest.mark.django_db
def test_tool_call_transport_refuses_a_member_with_no_workspace(user):
    member, own_workspace, _, _ = _org_member_with_own_workspace(
        user.organization, "unbound-member"
    )
    template = _template(user.organization, own_workspace, "Unbound call", saved=True)
    # No authentication runs here, so the call resolves no workspace.
    client = APIClient()
    client.force_authenticate(user=member)

    response = client.post(
        TOOL_CALL_URL,
        {"tool_name": "get_prompt_template", "params": {"id": str(template.id)}},
        format="json",
    )

    assert response.status_code == 403, response.data
    assert _versions(template).count() == 1


@pytest.mark.django_db
def test_viewer_rest_get_does_not_create_a_first_draft(user, workspace):
    template = _template(user.organization, workspace, "REST versionless", saved=False)
    client = _viewer_client(user.organization, workspace)

    response = client.get(f"/model-hub/prompt-templates/{template.id}/")

    assert response.status_code == 403, response.data
    assert response.data.get("code") == "no_saved_version"
    assert not _versions(template).exists()


def _open_without_a_workspace(caller, template):
    from model_hub.views.prompt_template import PromptTemplateViewSet

    request = APIRequestFactory().get(f"/model-hub/prompt-templates/{template.id}/")
    request.workspace = None
    request.organization = template.organization
    force_authenticate(request, user=caller)
    view = PromptTemplateViewSet.as_view({"get": "retrieve"})
    with workspace_context(None, organization=template.organization, user=caller):
        return view(request, pk=str(template.id))


@pytest.mark.django_db
def test_legacy_template_without_a_workspace_drafts_only_for_org_admins(user):
    from accounts.models import User
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    # The legacy templates have no workspace, so none is bound while they save.
    clear_workspace_context()
    load_urlconf_outside_workspace()
    template = PromptTemplate.objects.create(
        name="Legacy template", organization=user.organization
    )
    admin_template = PromptTemplate.objects.create(
        name="Legacy admin template", organization=user.organization
    )
    template.refresh_from_db()
    admin_template.refresh_from_db()
    assert template.workspace_id is None
    assert admin_template.workspace_id is None
    member, *_ = _org_member_with_own_workspace(user.organization, "legacy-member")
    # An organization Admin with no workspace membership at all.
    admin = User.objects.create_user(
        email=f"legacy-admin-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="legacy-admin",
        organization=user.organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=user.organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )

    # Below organization Admin, a read with no workspace reads no rows, so the
    # member never reaches the draft check: the template is not found, which
    # this view answers with 404.
    response = _open_without_a_workspace(member, template)
    assert response.status_code == 404, response.data
    assert "No PromptTemplate matches" in str(response.data)
    assert not _versions(template).exists()

    response = _open_without_a_workspace(admin, admin_template)
    assert response.status_code == 200, response.data
    assert response.data["is_draft"] is True
    assert _versions(admin_template).count() == 1

    response = _open_without_a_workspace(user, template)
    assert response.status_code == 200, response.data
    assert response.data["is_draft"] is True
    assert _versions(template).count() == 1


def _assert_shortened_description(result, template):
    """An agent that has only MCP cannot read a refused prompt anywhere else."""
    assert result["id"] == str(template.id)
    assert result["name"] == template.name
    assert "characters left out" in result["description"]
    assert result["_mcp"]["truncated"] is True
    assert result["_mcp"]["shortened_text"] == ["/description"]
    assert "Do not save such a text back" in result["_mcp"]["message"]
    template.refresh_from_db()
    assert template.description == "x" * 70000


@pytest.mark.django_db
def test_oversized_saved_template_read_is_shortened(user, workspace):
    template = _template(user.organization, workspace, "Large saved", saved=True)
    template.description = "x" * 70000
    template.save(update_fields=["description"])
    load_urlconf_outside_workspace()

    result = executor.execute_sync(
        registry.get("get_prompt_template"),
        {"id": str(template.id)},
        MCPRequestContext(user, user.organization, workspace),
    )

    _assert_shortened_description(result, template)
    assert _versions(template).count() == 1


@pytest.mark.django_db
def test_oversized_read_of_an_existing_draft_is_shortened(user, workspace):
    from model_hub.models.run_prompt import PromptVersion

    template = _template(user.organization, workspace, "Large draft", saved=False)
    PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot={"messages": []},
        is_draft=True,
    )
    template.description = "x" * 70000
    template.save(update_fields=["description"])
    load_urlconf_outside_workspace()

    result = executor.execute_sync(
        registry.get("get_prompt_template"),
        {"id": str(template.id)},
        MCPRequestContext(user, user.organization, workspace),
    )

    _assert_shortened_description(result, template)
    assert _versions(template).count() == 1


@pytest.mark.django_db
def test_oversized_write_response_retains_success_and_created_id(user, workspace):
    result = executor.execute_sync(
        registry.get("create_prompt_template"),
        {"name": "Large MCP prompt", "description": "x" * 70000},
        MCPRequestContext(user, user.organization, workspace),
    )
    assert result["_mcp"]["truncated"] is True
    assert "succeeded" in result["_mcp"]["message"]
    saved = PromptTemplate.objects.get(pk=result["id"])
    assert saved.description == "x" * 70000


@pytest.fixture
def execute_write_response(user, workspace):
    def execute(name, arguments, response):
        with patch("mcp_server.api_executor.resolve") as resolve:
            match = resolve.return_value
            match.args, match.kwargs = (), {}
            match.func.return_value = response
            return executor.execute_sync(
                registry.get(name),
                arguments,
                MCPRequestContext(user, workspace.organization, workspace),
            )

    return execute


@pytest.mark.django_db
@pytest.mark.parametrize(
    "outcomes,extra",
    [
        ([("refused", "scenario_unknown")], {}),
        ([("refused", "not_saved")], {}),
        ([("queued", "applied")], {}),
        (
            [("applied", "applied"), ("refused", "needs_rework")],
            {"draft": {"id": "draft-1", "revision": 3}},
        ),
    ],
)
def test_oversized_amend_summarizes_receipts(execute_write_response, outcomes, extra):
    rows = [
        {
            "scenario": f"scenario-{i}",
            "outcome": outcome,
            "code": code,
            "why": "A detailed explanation for this scenario change.",
            "field": None,
            "problems": [],
        }
        for i, (outcome, code) in enumerate(outcomes * (600 // len(outcomes)))
    ]
    changes = [{"op": "drop", "scenario": row["scenario"]} for row in rows]
    result = execute_write_response(
        "amend_environment_scenarios",
        {"id": "env", "changes": changes},
        Response({"receipts": rows, **extra}),
    )
    assert result["_mcp"]["http_status"] == 200
    assert "succeeded" not in result["_mcp"]["message"]
    count = len(rows) // len(outcomes)
    assert result["receipt_counts"] == {
        outcome: {"count": count, "codes": {code: count}} for outcome, code in outcomes
    }
    if "draft" in extra:
        assert result["draft"] == extra["draft"]
        assert result["_mcp"]["target"] == "draft"
    elif "queued" in result["receipt_counts"]:
        assert result["_mcp"]["target"] == "environment"


@pytest.mark.django_db
def test_oversized_amend_preserves_multiple_refusal_reasons_and_uncoded_rows(
    execute_write_response,
):
    rows = (
        [
            {
                "scenario": f"unknown-{i}",
                "outcome": "refused",
                "code": "scenario_unknown",
                "why": "Nothing in this suite answers to that scenario name.",
                "field": None,
                "problems": [],
            }
            for i in range(250)
        ]
        + [
            {
                "scenario": f"locked-{i}",
                "outcome": "refused",
                "code": "not_editable",
                "why": "instruction is not editable: it is proved, not described",
                "field": "instruction",
                "problems": [],
            }
            for i in range(150)
        ]
        + [
            {
                "scenario": f"rework-{i}",
                "outcome": "refused",
                "code": "needs_rework",
                "why": "dropping a scenario changes the suite, so it needs a re-proof",
                "field": None,
                "problems": [],
            }
            for i in range(75)
        ]
        + [
            {
                "scenario": f"missing-code-{i}",
                "outcome": "refused",
                "why": "refusal row emitted without a code key",
                "field": "must_pass",
                "problems": [],
            }
            for i in range(25)
        ]
        + [
            {
                "scenario": f"none-code-{i}",
                "outcome": "refused",
                "code": None,
                "why": "refusal row emitted with null code",
                "field": "must_pass",
                "problems": [],
            }
            for i in range(15)
        ]
        + [
            {
                "scenario": f"blank-code-{i}",
                "outcome": "refused",
                "code": "   ",
                "why": "refusal row emitted with blank code",
                "field": "must_pass",
                "problems": [],
            }
            for i in range(10)
        ]
        + [
            {
                "scenario": f"applied-{i}",
                "outcome": "applied",
                "code": "applied",
                "why": "tests updated",
                "field": "tests",
                "problems": [],
            }
            for i in range(100)
        ]
    )
    changes = [{"op": "drop", "scenario": row["scenario"]} for row in rows]
    result = execute_write_response(
        "amend_environment_scenarios",
        {"id": "env", "changes": changes},
        Response({"receipts": rows}),
    )

    assert result["_mcp"]["truncated"] is True
    assert result["_mcp"]["http_status"] == 200
    assert result["receipt_counts"] == {
        "refused": {
            "count": 525,
            "codes": {
                "scenario_unknown": 250,
                "not_editable": 150,
                "needs_rework": 75,
                "unspecified": 50,
            },
        },
        "applied": {
            "count": 100,
            "codes": {"applied": 100},
        },
    }
    assert (
        sum(result["receipt_counts"]["refused"]["codes"].values())
        == result["receipt_counts"]["refused"]["count"]
    )


@pytest.mark.django_db
def test_oversized_invalid_must_pass_amend_through_real_view_keeps_refusal_counts(
    user, workspace, settings
):
    from simulate.tests.test_harness_scenario_amend import SUITE, _job

    settings.HARNESS_PROVIDER = "hosted"
    job = _job(user, workspace, SUITE)
    changes = (
        [
            {
                "op": "set_field",
                "scenario": "one",
                "field": "must_pass",
                "value": "yes",
            }
            for _ in range(250)
        ]
        + [
            {
                "op": "set_field",
                "scenario": "missing-scenario",
                "field": "tests",
                "value": "reworded",
            }
            for _ in range(200)
        ]
        + [
            {
                "op": "set_field",
                "scenario": "one",
                "field": "instruction",
                "value": "reworded",
            }
            for _ in range(150)
        ]
    )
    load_urlconf_outside_workspace()

    result = executor.execute_sync(
        registry.get("amend_environment_scenarios"),
        {"id": str(job.id), "changes": changes, "rework": False},
        MCPRequestContext(user, user.organization, workspace),
    )

    assert result["_mcp"]["truncated"] is True
    assert result["_mcp"]["http_status"] == 200
    assert result["receipt_counts"] == {
        "refused": {
            "count": 600,
            "codes": {
                "edit_invalid": 250,
                "scenario_unknown": 200,
                "not_editable": 150,
            },
        }
    }
    assert (
        sum(result["receipt_counts"]["refused"]["codes"].values())
        == result["receipt_counts"]["refused"]["count"]
    )


@pytest.mark.django_db
def test_parked_build_cancel_with_large_stage_output_reports_canceled(
    user, workspace, settings
):
    from simulate.models import HostedHarnessJob, HostedHarnessStageOutput
    from simulate.services.hosted_harness import create_hosted_job
    from simulate.tests.test_harness_provider import _v1_payload

    settings.HARNESS_PROVIDER = "hosted"
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(),
        idempotency_key=f"oversized-parked-cancel-{uuid.uuid4()}",
        workspace=workspace,
        state=HostedHarnessJob.State.PARKED,
    )
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=job,
        title="Authoring trace",
        summary="Oversized stage output",
        kind="trace",
        data={"blob": "x" * 70000},
    )
    load_urlconf_outside_workspace()

    result = executor.execute_sync(
        registry.get("cancel_environment_build"),
        {"id": str(job.id)},
        MCPRequestContext(user, user.organization, workspace),
    )

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    # A coding agent gets the build without its stage outputs, so the answer fits.
    assert "_mcp" not in result
    assert "x" * 1000 not in json.dumps(result, default=str)
    assert result["status"]["state"] == "canceled"
    assert result["status"]["cancel_status"] == "requested"
    assert result["job"]["job_id"] == str(job.id)
    assert result["job"]["run_id"] == str(job.run_id)
    assert "stage_outputs" not in result
    assert "receipts" not in result
    assert "receipt_counts" not in result


@pytest.mark.django_db
def test_oversized_build_cancel_preserves_confirmed_and_pending_status(
    execute_write_response,
):
    confirmed = execute_write_response(
        "cancel_environment_build",
        {"id": "job-1"},
        Response(
            {
                "job": {"job_id": "job-1", "run_id": "run-1"},
                "status": {"state": "canceled", "cancel_status": "confirmed"},
                "stage_outputs": [{"data": {"blob": "x" * 70000}}],
                "receipts": [
                    {
                        "receipt_id": "r1",
                        "scenario_key": "case-1",
                        "status": "passed",
                    }
                ],
            }
        ),
    )
    assert confirmed["_mcp"]["truncated"] is True
    assert confirmed["_mcp"]["http_status"] == 200
    assert confirmed["_mcp"]["message"] == "Build cancellation completed."
    assert confirmed["status"] == {"state": "canceled", "cancel_status": "confirmed"}
    assert confirmed["job"] == {"job_id": "job-1", "run_id": "run-1"}
    assert "receipts" not in confirmed
    assert "receipt_counts" not in confirmed

    pending = execute_write_response(
        "cancel_environment_build",
        {"id": "job-2"},
        Response(
            {
                "job": {"job_id": "job-2", "run_id": "run-2"},
                "status": {"state": "cleaning_up", "cancel_status": "requested"},
                "stage_outputs": [{"data": {"blob": "x" * 70000}}],
                "receipts": [],
            }
        ),
    )
    assert pending["_mcp"]["truncated"] is True
    assert pending["_mcp"]["http_status"] == 200
    assert "get_environment_build" in pending["_mcp"]["message"]
    assert "may or may not" not in pending["_mcp"]["message"]
    assert pending["status"] == {"state": "cleaning_up", "cancel_status": "requested"}
    assert pending["job"] == {"job_id": "job-2", "run_id": "run-2"}

    with pytest.raises(APIExecutionError, match="may or may not have applied") as error:
        execute_write_response(
            "cancel_environment_build",
            {"id": "job-3"},
            Response({"stage_outputs": [{"data": {"blob": "x" * 70000}}]}),
        )
    assert error.value.status_code == 413
    assert "get_environment_build before retrying" in str(error.value)


@pytest.mark.django_db
def test_oversized_default_move_preserves_validation(execute_write_response):
    validation = {"state": "validating", "job_id": "job-1"}
    result = execute_write_response(
        "set_environment_default_version",
        {"id": "env", "piece": "agent", "version_id": "v", "expected_default_id": None},
        Response({"versions": ["x" * 70000], "validation": validation}, status=202),
    )
    assert result["_mcp"]["http_status"] == 202
    assert "succeeded" not in result["_mcp"]["message"]
    assert result["validation"] == validation
    assert "versions" not in result


@pytest.mark.django_db
def test_oversized_completed_default_move_returns_receipt(execute_write_response):
    agents = [{"id": f"v{i}", "is_default": i == 0} for i in range(2500)]
    result = execute_write_response(
        "set_environment_default_version",
        {
            "id": "env",
            "piece": "agent",
            "version_id": "v0",
            "expected_default_id": None,
        },
        Response(
            {"agent": agents, "environment": [], "suite": [], "locked_versions": []}
        ),
    )
    assert result["_mcp"]["http_status"] == 200
    assert result["_mcp"]["truncated"] is True
    assert "list_environment_versions" not in result["_mcp"]["message"]
    assert "agent" not in result


@pytest.mark.django_db
def test_oversized_write_without_item_outcomes_preserves_status(execute_write_response):
    result = execute_write_response(
        "create_prompt_template",
        {"name": "example"},
        Response({"id": "template-1", "items": ["x" * 70000]}),
    )
    assert result["_mcp"]["http_status"] == 200
    assert "succeeded" not in result["_mcp"]["message"]
    assert result["id"] == "template-1"
    assert "items" not in result


@pytest.mark.django_db
def test_oversized_unknown_write_names_verification_read(execute_write_response):
    with pytest.raises(APIExecutionError, match="may or may not have applied") as error:
        execute_write_response(
            "create_prompt_template",
            {"name": "example"},
            Response({"id": "template-1", "receipts": [{"detail": "x" * 70000}]}),
        )
    assert error.value.status_code == 413
    assert "list_prompt_templates before retrying" in str(error.value)
    assert error.value.data["_mcp"]["http_status"] == 200
    assert error.value.data["id"] == "template-1"


@pytest.mark.django_db
def test_oversized_read_post_is_shortened(user, workspace):
    # List-eval-templates is a read even though its filters use a POST body.
    with patch.object(
        executor, "_normalize_response", return_value={"items": ["x" * 100000]}
    ):
        result = executor.execute_sync(
            registry.get("list_eval_templates"),
            {},
            MCPRequestContext(user, user.organization, workspace),
        )
    assert "characters left out" in result["items"][0]
    assert result["_mcp"]["truncated"] is True
    assert result["_mcp"]["shortened_text"] == ["/items/0"]
    assert "succeeded" not in result["_mcp"]["message"]


@pytest.mark.django_db
def test_oversized_read_says_which_rows_had_to_go_and_how_to_read_them(user, workspace):
    rows = [{"id": i, "text": "x" * 200, "n": [i] * 300} for i in range(100)]
    with patch.object(executor, "_normalize_response", return_value={"items": rows}):
        result = executor.execute_sync(
            registry.get("list_eval_templates"),
            {"search": "tone"},
            MCPRequestContext(user, user.organization, workspace),
        )
    kept = len(result["items"])
    assert 0 < kept < 100
    assert result["items"] == rows[:kept]
    assert result["_mcp"]["left_out"] == [
        {"path": "/items", "kept": kept, "total": 100}
    ]
    assert result["_mcp"]["retry_arguments"] == {"search": "tone", "page_size": kept}


@pytest.mark.django_db
def test_oversized_read_that_cannot_be_shortened_remains_a_size_error(user, workspace):
    # Thousands of small fields: no long text and no list to cut.
    with patch.object(
        executor,
        "_normalize_response",
        return_value={f"field_{i}": i for i in range(10000)},
    ):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(
                registry.get("list_eval_templates"),
                {},
                MCPRequestContext(user, user.organization, workspace),
            )
    assert error.value.status_code == 413


@pytest.mark.django_db
def test_oversized_workbench_get_preserves_its_write_receipt(user, workspace):
    template = PromptTemplate.objects.create(
        name="Oversized workbench",
        organization=user.organization,
        workspace=workspace,
    )
    with patch.object(
        executor,
        "_normalize_response",
        return_value={"id": str(template.id), "items": ["x" * 100000]},
    ):
        result = executor.execute_sync(
            registry.get("get_prompt_template"),
            {"id": str(template.id)},
            MCPRequestContext(user, user.organization, workspace),
        )
    assert result["id"] == str(template.id)
    assert result["_mcp"]["truncated"] is True


@pytest.mark.django_db
def test_http_reuse_extends_the_window_before_tool_completion(mcp_connection):
    session = get_or_create_session(mcp_connection, transport="streamable_http")
    for minutes in (29, 31):
        admitted_at = session.started_at + timedelta(minutes=minutes)
        with patch.object(timezone, "now", return_value=admitted_at):
            reused = get_or_create_session(mcp_connection, transport="streamable_http")
        assert reused.pk == session.pk


@pytest.mark.django_db
def test_http_reuse_closes_all_older_active_http_sessions(mcp_session):
    connection = mcp_session.connection
    now = timezone.now()
    history = []
    for minutes in (40, 10, 1):
        started = now - timedelta(minutes=minutes)
        with patch.object(timezone, "now", return_value=started):
            history.append(
                MCPSession.objects.create(
                    connection=connection,
                    user=connection.user,
                    organization=connection.organization,
                    workspace=connection.workspace,
                    transport="streamable_http",
                )
            )

    with patch.object(timezone, "now", return_value=now):
        current = get_or_create_session(connection, transport="streamable_http")

    assert current.pk == history[-1].pk
    for older in history[:-1]:
        older.refresh_from_db()
        assert (older.status, older.ended_at) == ("disconnected", now)
    mcp_session.refresh_from_db()
    assert (mcp_session.status, mcp_session.ended_at) == ("active", None)


@pytest.mark.django_db
def test_http_id_cannot_reopen_a_replaced_session(mcp_connection):
    old = get_or_create_session(mcp_connection, transport="streamable_http")
    rollover = old.last_activity_at + timedelta(minutes=31)
    with patch.object(timezone, "now", return_value=rollover):
        current = get_or_create_session(mcp_connection, transport="streamable_http")
    with patch.object(timezone, "now", return_value=rollover + timedelta(minutes=1)):
        reused = get_or_create_session(
            mcp_connection, old.pk, transport="streamable_http"
        )

    assert reused.pk == current.pk != old.pk
    old.refresh_from_db()
    assert (old.status, old.ended_at) == ("disconnected", rollover)


@pytest.mark.django_db
def test_http_id_reconnect_requires_matching_transport_and_clears_end(mcp_connection):
    session = get_or_create_session(mcp_connection, transport="streamable_http")
    ended = timezone.now()
    MCPSession.objects.filter(pk=session.pk).update(
        status="disconnected", ended_at=ended
    )

    other = get_or_create_session(mcp_connection, session.pk, transport="stdio")
    assert other.pk != session.pk
    assert other.transport == "stdio"
    session.refresh_from_db()
    assert (session.status, session.ended_at) == ("disconnected", ended)

    reopened = get_or_create_session(
        mcp_connection, session.pk, transport="streamable_http"
    )
    assert reopened.pk == session.pk
    session.refresh_from_db()
    assert (session.status, session.ended_at) == ("active", None)


@pytest.mark.django_db(transaction=True)
def test_overlapping_http_rollovers_share_one_replacement(mcp_connection, auth_client):
    now = timezone.now()
    with patch.object(timezone, "now", return_value=now - timedelta(minutes=31)):
        old = get_or_create_session(mcp_connection, transport="streamable_http")

    barrier = Barrier(2)
    update = QuerySet.update

    def overlap(qs, **fields):
        # Let both callers reach rollover before either can close the idle session.
        if qs.model is MCPSession and fields.get("status") == "disconnected":
            barrier.wait(timeout=10)
        return update(qs, **fields)

    def admit():
        try:
            return get_or_create_session(mcp_connection, transport="streamable_http").pk
        finally:
            connections.close_all()

    with (
        patch.object(timezone, "now", return_value=now),
        patch.object(QuerySet, "update", overlap),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        futures = [pool.submit(admit) for _ in range(2)]
        first, second = [future.result(timeout=30) for future in futures]

    assert first == second != old.pk
    old.refresh_from_db()
    assert (old.status, old.ended_at) == ("disconnected", now)
    summary = auth_client.get("/mcp/analytics/summary/")
    assert summary.status_code == 200
    assert summary.data["result"]["total_sessions"] == 2
    assert summary.data["result"]["active_sessions"] == 1
    listed = auth_client.get("/mcp/sessions/", {"status": "active"})
    assert listed.status_code == 200
    assert [row["id"] for row in listed.data["result"]] == [str(first)]


@pytest.mark.django_db
def test_session_counters_do_not_lose_updates_from_stale_instances(mcp_session):
    another = MCPSession.objects.get(pk=mcp_session.pk)
    update_session_counters(mcp_session, False)
    update_session_counters(another, True)
    mcp_session.refresh_from_db()
    assert (mcp_session.tool_call_count, mcp_session.error_count) == (2, 1)


@pytest.mark.django_db
def test_agents_only_connection_sees_exactly_the_legacy_agents_tools(mcp_connection):
    """A pre-migration config with only `agents` enabled must not silently gain
    write access to agent definitions or environments. Its retired legacy
    scenario, saved-test and run-detail tools are gone; its reads remain."""
    config = mcp_connection.tool_config
    config.enabled_groups = ["agents"]
    config.save(update_fields=["enabled_groups"])

    assert get_enabled_tools(mcp_connection) == {
        "list_agents",
        "get_agent",
        "list_test_executions",
    }


@pytest.mark.django_db
def test_disabling_every_group_keeps_every_tool_disabled(mcp_connection):
    config = mcp_connection.tool_config
    config.enabled_groups = []
    config.save(update_fields=["enabled_groups"])
    assert get_enabled_tools(mcp_connection) == set()


@pytest.mark.django_db(transaction=True)
def test_parallel_first_requests_share_connection_and_config(user, workspace):
    barrier = Barrier(2)

    def initialize():
        try:
            with workspace_context(
                user=user, organization=user.organization, workspace=workspace
            ):
                barrier.wait(timeout=10)
                return get_or_create_connection(user, user.organization, workspace).pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(initialize) for _ in range(2)]
        ids = [future.result(timeout=30) for future in futures]
    assert ids[0] == ids[1]
    assert (
        MCPConnection.no_workspace_objects.filter(
            user=user, workspace=workspace
        ).count()
        == 1
    )
    assert (
        MCPToolGroupConfig.no_workspace_objects.filter(connection_id=ids[0]).count()
        == 1
    )


def test_discovery_retains_full_input_schema_and_hides_unmounted_routes():
    from django.test import override_settings

    tool = registry.get("run_prompt")
    assert tool.to_discovery_dict()["input_schema"] == tool.input_schema
    with override_settings(ROOT_URLCONF="mcp_server.urls"):
        assert not tool.is_available()
