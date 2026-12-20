import copy
import json
from types import SimpleNamespace

import pytest

from simulate.services.agent_reading import (
    AGENT_FILE,
    AGENTS_FILE,
    CONTRACT_FILE,
    CONTRACT_MAX_BYTES,
    FAILURE_FILE,
    ReadingResultInvalid,
    collect_reading,
    collect_scan,
)
from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxProviderError,
)
from simulate.tests.sandbox_reads import reading_exec

SHA = "a" * 40
CHUNK = 64 * 1024
SUPPORT = {
    "name": "support_agent",
    "subfolder": "agents/support",
    "entry": "agents/support/main.py",
    "framework": {"name": "langgraph", "version": "0.2.60", "label": None},
    "confidence": "high",
    "evidence": ["langgraph.json -> support"],
    "env_names": ["OPENAI_API_KEY", "DB_URL"],
    "estimates": {"tools": 3, "prompt_files": 1},
}
FOUND = {
    "schema_version": "futureagi.agent-scan.v1",
    "status": "found",
    "commit_sha": SHA,
    "agents": [SUPPORT],
    "truncated": False,
    "error": None,
}
REFUSAL = {
    "domain": "agent",
    "stage": "understanding_agent",
    "code": "agent_type_unsupported",
    "message": "This agent drives a browser.",
    "retryable": False,
    "details": {},
}


def _sandbox(files, read=None):
    read = read if read is not None else []

    def download_file_stream(path, _timeout=None):
        assert path in {AGENTS_FILE, CONTRACT_FILE, AGENT_FILE}
        if path not in files:
            raise SandboxFileNotFoundError(path)
        body = files[path]
        if isinstance(body, Exception):
            raise body
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        for start in range(0, len(body), CHUNK):
            read.append(path)
            yield body[start : start + CHUNK]

    # The failure record alone is served by the capped shell read, not the stream.
    failures = {path: body for path, body in files.items() if path == FAILURE_FILE}
    return SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=download_file_stream),
        process=SimpleNamespace(exec=reading_exec(failures)),
    )


def _scan(**changes):
    scan = copy.deepcopy(FOUND)
    scan.update(changes)
    return scan


def _agent(**changes):
    agent = copy.deepcopy(SUPPORT)
    agent.update(changes)
    return _scan(agents=[agent])


def test_a_found_scan_is_returned_as_written():
    result = collect_scan(_sandbox({AGENTS_FILE: FOUND}))

    assert result.failure is None
    assert result.scan["commit_sha"] == SHA
    assert result.scan["agents"][0]["subfolder"] == "agents/support"
    assert result.scan["agents"][0]["framework"]["name"] == "langgraph"


def test_collect_scan_strips_runner_reserved_env_names():
    scan = _agent(
        env_names=[
            "OPENAI_API_KEY",
            "FI_API_KEY",
            "FI_SECRET_KEY",
            "FI_BASE_URL",
            "HARNESS_OBSERVABILITY_API_KEY",
            "harness_observability_secret_key",
            "HARNESS_PLATFORM_API_KEY",
            "harness_platform_url",
            "SIMULATOR_API_KEY",
            "simulator_token",
            "ALK_SCAN_MAX_SECONDS",
            "alk_internal",
            "DB_URL",
        ]
    )

    result = collect_scan(_sandbox({AGENTS_FILE: scan}))

    assert result.failure is None
    assert result.scan["agents"][0]["env_names"] == [
        "OPENAI_API_KEY",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_BASE_URL",
        "DB_URL",
    ]


@pytest.mark.parametrize(
    "scan",
    [
        _scan(status="none", agents=[]),
        _scan(
            status="error",
            agents=[],
            error={"code": "scan_limit_reached", "message": "Too many files."},
        ),
        _scan(commit_sha=None, agents=[{**SUPPORT, "subfolder": ""}]),
        _agent(framework={"name": "other", "version": None, "label": "camel"}),
    ],
    ids=["none", "error", "upload", "other_framework"],
)
def test_every_agreed_shape_is_accepted(scan):
    assert collect_scan(_sandbox({AGENTS_FILE: scan})).scan is not None


@pytest.mark.parametrize(
    "scan",
    [
        _scan(schema_version="futureagi.agent-scan.v2"),
        _scan(status="found", agents=[]),
        _scan(status="none"),
        _scan(status="error", error=None, agents=[]),
        _scan(commit_sha="main"),
        _scan(agents=[SUPPORT] * 51),
        _agent(subfolder="/agents/support"),
        _agent(subfolder="agents/../secrets"),
        _agent(entry="../main.py"),
        _agent(framework={"name": "raw", "version": None, "label": None}),
        _agent(framework={"name": "other", "version": None, "label": None}),
        _agent(framework={"name": "langgraph", "version": None, "label": "camel"}),
        _agent(confidence="certain"),
        _agent(evidence=["x"] * 6),
        _agent(evidence=["x" * 201]),
        _agent(env_names=["OPENAI_API_KEY=sk-123"]),
        _agent(estimates={"tools": -1, "prompt_files": 0}),
        _agent(instrumentation="datadog"),
    ],
    ids=[
        "unknown_schema",
        "found_without_agents",
        "none_with_agents",
        "error_without_error",
        "branch_not_commit",
        "over_the_cap",
        "absolute_folder",
        "folder_escapes",
        "entry_escapes",
        "raw_not_none",
        "other_without_label",
        "label_without_other",
        "unknown_confidence",
        "too_much_evidence",
        "evidence_too_long",
        "env_value_not_name",
        "negative_estimate",
        "unknown_instrumentation",
    ],
)
def test_a_scan_outside_the_format_is_a_retryable_failure(scan):
    with pytest.raises(ReadingResultInvalid) as raised:
        collect_scan(_sandbox({AGENTS_FILE: scan}))

    assert raised.value.code == "reading_file_invalid"


def test_a_failure_file_wins_over_the_result_files():
    files = {FAILURE_FILE: REFUSAL, AGENTS_FILE: FOUND}

    scan = collect_scan(_sandbox(files))
    reading = collect_reading(_sandbox(files))

    assert scan.scan is None and scan.failure["code"] == "agent_type_unsupported"
    assert reading.agent is None and reading.failure["retryable"] is False


def _model_error(status):
    return {
        "domain": "infrastructure",
        "stage": "understanding_agent",
        "code": "agent_reading_model_error",
        "message": "The model provider failed while the agent was being read.",
        "retryable": False,
        "details": {"status": status},
    }


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_our_model_gateway_failing_leaves_the_reading_retryable(status):
    reading = collect_reading(_sandbox({FAILURE_FILE: _model_error(status)}))

    assert reading.failure["code"] == "agent_reading_model_error"
    assert reading.failure["retryable"] is True


@pytest.mark.parametrize("status", [400, 404, None])
def test_other_model_errors_keep_the_retryable_flag_they_were_written_with(status):
    reading = collect_reading(_sandbox({FAILURE_FILE: _model_error(status)}))

    assert reading.failure["retryable"] is False


def test_a_refusal_with_a_gateway_status_is_not_made_retryable():
    refusal = {**REFUSAL, "details": {"status": 401}}

    reading = collect_reading(_sandbox({FAILURE_FILE: refusal}))

    assert reading.failure["retryable"] is False


def test_a_malformed_failure_file_is_not_read_as_success():
    with pytest.raises(ReadingResultInvalid) as raised:
        collect_reading(
            _sandbox({FAILURE_FILE: {"code": "x"}, CONTRACT_FILE: {}, AGENT_FILE: {}})
        )

    assert raised.value.path == FAILURE_FILE


def test_a_reading_returns_the_raw_contract_and_the_agent_document():
    contract = {"base_environment": {"rows": [1, 2]}, "secret_like": "kept"}
    agent = {"schema_version": "1.0", "extension": {"framework": {"name": "none"}}}

    reading = collect_reading(_sandbox({CONTRACT_FILE: contract, AGENT_FILE: agent}))

    assert reading.failure is None
    assert reading.contract == contract
    assert reading.agent == agent


@pytest.mark.parametrize(
    ("files", "code", "path"),
    [
        ({AGENT_FILE: {}}, "reading_file_missing", CONTRACT_FILE),
        ({CONTRACT_FILE: {}}, "reading_file_missing", AGENT_FILE),
        ({CONTRACT_FILE: b"", AGENT_FILE: {}}, "reading_file_missing", CONTRACT_FILE),
        (
            {CONTRACT_FILE: b"[1, 2]", AGENT_FILE: {}},
            "reading_file_invalid",
            CONTRACT_FILE,
        ),
        (
            {CONTRACT_FILE: b"not json", AGENT_FILE: {}},
            "reading_file_invalid",
            CONTRACT_FILE,
        ),
        (
            {CONTRACT_FILE: b" " * (CONTRACT_MAX_BYTES + 1), AGENT_FILE: {}},
            "reading_file_too_large",
            CONTRACT_FILE,
        ),
    ],
    ids=["no_contract", "no_agent", "empty", "not_an_object", "not_json", "too_large"],
)
def test_missing_or_broken_reading_files_are_retryable_failures(files, code, path):
    with pytest.raises(ReadingResultInvalid) as raised:
        collect_reading(_sandbox(files))

    assert (raised.value.code, raised.value.path) == (code, path)


def test_a_scan_with_no_agent_list_is_a_retryable_failure():
    with pytest.raises(ReadingResultInvalid) as raised:
        collect_scan(_sandbox({}))

    assert (raised.value.code, raised.value.path) == (
        "reading_file_missing",
        AGENTS_FILE,
    )


def test_an_oversized_file_is_refused_before_it_is_read_in_full():
    read = []
    oversized = b" " * (CONTRACT_MAX_BYTES * 4)

    with pytest.raises(ReadingResultInvalid) as raised:
        collect_reading(_sandbox({CONTRACT_FILE: oversized, AGENT_FILE: {}}, read))

    assert raised.value.code == "reading_file_too_large"
    assert len(read) * CHUNK <= CONTRACT_MAX_BYTES + CHUNK


@pytest.mark.parametrize(
    ("files", "path"),
    [
        ({FAILURE_FILE: SandboxProviderError("timed out")}, FAILURE_FILE),
        ({AGENTS_FILE: SandboxProviderError("timed out")}, AGENTS_FILE),
    ],
    ids=["failure_file", "result_file"],
)
def test_a_read_that_times_out_is_unreadable_not_invalid(files, path):
    with pytest.raises(ReadingResultInvalid) as raised:
        collect_scan(_sandbox(files))

    assert (raised.value.code, raised.value.path) == ("reading_file_unreadable", path)


def test_reading_required_names_excludes_runner_reserved_env_names():
    from simulate.services.harness_agent_versions import reading_required_names

    contract = {
        "runtime": {
            "required_environment": {
                "agent": [
                    "OPENAI_API_KEY",
                    "FI_API_KEY",
                    "FI_SECRET_KEY",
                    "FI_BASE_URL",
                    "HARNESS_OBSERVABILITY_API_KEY",
                    "harness_platform_url",
                    "SIMULATOR_OPENAI_API_KEY",
                    "simulator_token",
                    "ALK_HARNESS_MODEL",
                    "alk_internal",
                    "DB_URL",
                ]
            }
        }
    }

    assert reading_required_names(contract, {}) == [
        "DB_URL",
        "FI_API_KEY",
        "FI_BASE_URL",
        "FI_SECRET_KEY",
        "OPENAI_API_KEY",
    ]


def test_scan_body_strips_reserved_env_names_from_stored_reports(monkeypatch):
    from simulate.views import agent_connect as views

    monkeypatch.setattr(
        views.agent_connect,
        "existing_connected_agents",
        lambda *_args, **_kwargs: [None],
    )
    scan = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        organization_id=1,
        workspace_id=1,
        status="found",
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
        report=_agent(
            env_names=[
                "OPENAI_API_KEY",
                "FI_API_KEY",
                "FI_SECRET_KEY",
                "HARNESS_OBSERVABILITY_API_KEY",
                "harness_platform_url",
                "SIMULATOR_KEY",
                "alk_internal",
            ]
        ),
        failure=None,
    )

    body = views._scan_body(scan)

    assert body["agents"][0]["env_names"] == [
        "OPENAI_API_KEY",
        "FI_API_KEY",
        "FI_SECRET_KEY",
    ]
    assert body["agents"][0]["required_env_names"] == []


def test_collect_scan_preserves_sanitized_required_env_names_and_subset_invariant():
    payload = _agent(
        env_names=[
            "LOG_LEVEL",
            "OPENAI_API_KEY",
            "FI_API_KEY",
            "HARNESS_OBSERVABILITY_URL",
        ],
        required_env_names=[
            "OPENAI_API_KEY",
            "SUPPORT_DB_URL",
            "FI_SECRET_KEY",
            "HARNESS_OBSERVABILITY_API_KEY",
            "SIMULATOR_TOKEN",
            "simulator_token",
            "ALK_HARNESS_MODEL",
            "alk_internal",
        ],
    )
    result = collect_scan(_sandbox({AGENTS_FILE: payload}))
    assert result.failure is None
    assert result.scan is not None
    agent = result.scan["agents"][0]
    assert agent["required_env_names"] == [
        "OPENAI_API_KEY",
        "SUPPORT_DB_URL",
        "FI_SECRET_KEY",
    ]
    assert agent["env_names"] == [
        "OPENAI_API_KEY",
        "SUPPORT_DB_URL",
        "FI_SECRET_KEY",
        "LOG_LEVEL",
        "FI_API_KEY",
    ]
    assert set(agent["required_env_names"]).issubset(set(agent["env_names"]))


def test_required_names_survive_the_env_name_cap():
    payload = _agent(
        env_names=[f"ENV_{i}" for i in range(200)],
        required_env_names=["MUST_HAVE_KEY"],
    )

    result = collect_scan(_sandbox({AGENTS_FILE: payload}))

    agent = result.scan["agents"][0]
    assert agent["required_env_names"] == ["MUST_HAVE_KEY"]
    assert "MUST_HAVE_KEY" in agent["env_names"]
    assert len(agent["env_names"]) == 200


def test_scan_body_sanitizes_required_env_names_and_merges_into_env_names(monkeypatch):
    from simulate.views import agent_connect as views

    monkeypatch.setattr(
        views.agent_connect,
        "existing_connected_agents",
        lambda *_args, **_kwargs: [None],
    )
    scan = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000002",
        organization_id=1,
        workspace_id=1,
        status="found",
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
        report=_agent(
            env_names=["LOG_LEVEL", "FI_API_KEY", "HARNESS_OBSERVABILITY_API_KEY"],
            required_env_names=[
                "OPENAI_API_KEY",
                "DATABASE_URL",
                "FI_SECRET_KEY",
                "harness_platform_url",
                "alk_internal",
            ],
        ),
        failure=None,
    )

    body = views._scan_body(scan)
    agent = body["agents"][0]
    assert agent["required_env_names"] == [
        "OPENAI_API_KEY",
        "DATABASE_URL",
        "FI_SECRET_KEY",
    ]
    assert agent["env_names"] == [
        "OPENAI_API_KEY",
        "DATABASE_URL",
        "FI_SECRET_KEY",
        "LOG_LEVEL",
        "FI_API_KEY",
    ]


def test_collect_scan_keeps_the_choices_of_usable_names_outside_the_required():
    payload = _agent(
        env_names=["AGENTCC_API_KEY", "OPENAI_API_KEY", "DB_URL"],
        required_env_names=["DB_URL"],
        required_env_choices=[
            ["OPENAI_API_KEY", "AGENTCC_API_KEY"],
            ["DB_URL", "OPENAI_API_KEY"],
            ["HARNESS_OBSERVABILITY_API_KEY", "OPENAI_API_KEY"],
            ["harness_platform_url", "OPENAI_API_KEY"],
        ],
    )

    result = collect_scan(_sandbox({AGENTS_FILE: payload}))

    agent = result.scan["agents"][0]
    assert agent["required_env_choices"] == [["AGENTCC_API_KEY", "OPENAI_API_KEY"]]


def test_a_scan_without_choices_reads_as_none():
    result = collect_scan(_sandbox({AGENTS_FILE: _agent(env_names=["DB_URL"])}))

    assert result.scan["agents"][0]["required_env_choices"] == []


def test_scan_body_answers_the_stored_choices(monkeypatch):
    from simulate.views import agent_connect as views

    monkeypatch.setattr(
        views.agent_connect,
        "existing_connected_agents",
        lambda *_args, **_kwargs: [None],
    )
    scan = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000003",
        organization_id=1,
        workspace_id=1,
        status="found",
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
        report=_agent(
            env_names=["AGENTCC_API_KEY", "OPENAI_API_KEY"],
            required_env_choices=[["OPENAI_API_KEY", "AGENTCC_API_KEY"]],
        ),
        failure=None,
    )

    body = views._scan_body(scan)

    assert body["agents"][0]["required_env_choices"] == [
        ["AGENTCC_API_KEY", "OPENAI_API_KEY"]
    ]


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("traceai", "traceai"),
        ("opentelemetry", "opentelemetry"),
        ("none", "none"),
        (None, "none"),
    ],
    ids=["traceai", "opentelemetry", "none", "omitted"],
)
def test_collect_scan_accepts_and_defaults_instrumentation(raw_value, expected):
    payload = _agent(instrumentation=raw_value) if raw_value is not None else _agent()

    result = collect_scan(_sandbox({AGENTS_FILE: payload}))

    assert result.failure is None
    assert result.scan["agents"][0]["instrumentation"] == expected


@pytest.mark.parametrize(
    ("stored_agent", "expected"),
    [
        (_agent(instrumentation="traceai")["agents"][0], "traceai"),
        (_agent(instrumentation="opentelemetry")["agents"][0], "opentelemetry"),
        (copy.deepcopy(SUPPORT), "none"),
    ],
    ids=["traceai", "opentelemetry", "legacy_missing"],
)
def test_scan_body_preserves_instrumentation_and_defaults_legacy_rows(
    monkeypatch, stored_agent, expected
):
    from simulate.serializers.response.agent_connect import (
        AgentScanResponseSerializer,
    )
    from simulate.views import agent_connect as views

    monkeypatch.setattr(
        views.agent_connect,
        "existing_connected_agents",
        lambda *_args, **_kwargs: [None],
    )
    scan = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000004",
        organization_id=1,
        workspace_id=1,
        status="found",
        source={"kind": "archive", "archive_artifact_id": "arch-1"},
        report=_scan(commit_sha=None, agents=[stored_agent]),
        failure=None,
    )

    body = views._scan_body(scan)

    assert body["agents"][0]["instrumentation"] == expected
    serialized = AgentScanResponseSerializer(body).data
    assert serialized["agents"][0]["instrumentation"] == expected


OPTIONS = [
    {"path": "agents/support/server.py", "reason": "start_command"},
    {"path": "agents/support/main.py", "reason": "runnable"},
]


def test_collect_scan_keeps_the_entry_options_offered():
    result = collect_scan(_sandbox({AGENTS_FILE: _agent(entry_options=OPTIONS)}))

    assert result.scan["agents"][0]["entry_options"] == OPTIONS


def test_collect_scan_drops_entry_options_outside_the_format():
    offered = [
        {"path": "server.ts", "reason": "serves"},
        {"path": "../outside.ts", "reason": "runnable"},
        {"path": "/abs/main.ts", "reason": "runnable"},
        {"path": "src/main.ts", "reason": "unknown"},
        {"path": 7, "reason": "runnable"},
        "src/app.ts",
        {"path": "server.ts", "reason": "picked"},
        *({"path": f"src/file{n}.ts", "reason": "runnable"} for n in range(12)),
    ]

    result = collect_scan(_sandbox({AGENTS_FILE: _agent(entry_options=offered)}))

    options = result.scan["agents"][0]["entry_options"]
    assert options[0] == {"path": "server.ts", "reason": "serves"}
    assert [option["path"] for option in options[1:]] == [
        f"src/file{n}.ts" for n in range(9)
    ]


def test_a_scan_entry_options_that_are_not_a_list_read_as_none():
    result = collect_scan(
        _sandbox({AGENTS_FILE: _agent(entry_options={"path": "server.ts"})})
    )

    assert result.failure is None
    assert result.scan["agents"][0]["entry_options"] == []


def test_a_scan_without_entry_options_is_read_as_before():
    result = collect_scan(_sandbox({AGENTS_FILE: FOUND}))

    assert result.failure is None
    assert "entry_options" not in result.scan["agents"][0]
    assert result.scan["agents"][0]["entry"] == "agents/support/main.py"


def _stored_scan(report):
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000004",
        organization_id=1,
        workspace_id=1,
        status="found",
        source={"kind": "archive", "archive_artifact_id": "a-1"},
        report=report,
        failure=None,
    )


def test_scan_body_answers_the_stored_entry_options(monkeypatch):
    from simulate.serializers.response.agent_connect import (
        AgentScanResponseSerializer,
    )
    from simulate.views import agent_connect as views

    monkeypatch.setattr(
        views.agent_connect,
        "existing_connected_agents",
        lambda *_args, **_kwargs: [None],
    )

    body = AgentScanResponseSerializer(
        views._scan_body(
            _stored_scan(
                _agent(
                    entry_options=[
                        *OPTIONS,
                        {"path": "../x.py", "reason": "runnable"},
                    ]
                )
            )
        )
    ).data

    assert body["agents"][0]["entry_options"] == OPTIONS


def test_scan_body_of_a_report_without_entry_options_answers_none(monkeypatch):
    from simulate.serializers.response.agent_connect import (
        AgentScanResponseSerializer,
    )
    from simulate.views import agent_connect as views

    monkeypatch.setattr(
        views.agent_connect,
        "existing_connected_agents",
        lambda *_args, **_kwargs: [None],
    )

    body = AgentScanResponseSerializer(views._scan_body(_stored_scan(FOUND))).data

    assert body["agents"][0]["entry_options"] == []
    assert body["agents"][0]["entry"] == "agents/support/main.py"


def test_collect_scan_passes_through_estimates_required_envs_and_new_wire_fields():
    rich_agent = _agent(
        env_names=["OPENAI_API_KEY", "CEREBRAS_API_KEY", "LOG_LEVEL"],
        required_env_names=["CEREBRAS_API_KEY"],
        required_env_choices=[["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]],
        estimates={"tools": 9, "prompt_files": 2},
        tools=[
            {"name": "lookup_order", "source": "agents/support/tools.py"},
            {"name": "issue_refund", "source": "agents/support/tools.py"},
        ],
        tool_names=["lookup_order", "issue_refund"],
        prompt={
            "has_prompt": True,
            "prompt_text": "You are a support assistant.",
            "prompt_files": ["agents/support/prompts.py"],
        },
        run_mode={
            "mode": "http",
            "language": "python",
            "port": 8000,
        },
        install_command="uv sync",
        install_family="uv",
        start_command="uvicorn app:app --port 8000",
        framework_version="0.2.60",
        secondary_frameworks=["langchain"],
        verdict="warn",
        warnings=[{"code": "missing_manifest", "message": "No lockfile."}],
        field_confidence={"tools": "high", "framework": "high"},
        structured_evidence=[{"kind": "decorator", "path": "agents/support/tools.py"}],
    )
    rich_scan = {
        **rich_agent,
        "verdict": "warn",
        "warnings": [{"code": "missing_manifest", "message": "No lockfile."}],
        "blocks": [],
        "confidence": {"overall": "high"},
        "evidence": ["langgraph.json -> support"],
        "prebuild_gate": {"verdict": "warn", "agent_found": True},
        "prebuild_gate_skipped_sandbox": False,
        "estimated_compute_saved": {"sandbox_skipped": False, "sandbox_seconds": 0.0},
    }

    result = collect_scan(_sandbox({AGENTS_FILE: rich_scan}))

    assert result.failure is None
    assert result.scan is not None
    assert result.scan["verdict"] == "warn"
    assert result.scan["warnings"] == [
        {"code": "missing_manifest", "message": "No lockfile."}
    ]
    assert result.scan["blocks"] == []
    assert result.scan["prebuild_gate"] == {"verdict": "warn", "agent_found": True}
    agent = result.scan["agents"][0]
    assert agent["estimates"] == {"tools": 9, "prompt_files": 2}
    assert agent["required_env_names"] == ["CEREBRAS_API_KEY"]
    assert agent["required_env_choices"] == [["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]]
    assert agent["tool_names"] == ["lookup_order", "issue_refund"]
    assert len(agent["tools"]) == 2
    assert agent["prompt"]["has_prompt"] is True
    assert agent["run_mode"] == {"mode": "http", "language": "python", "port": 8000}
    assert agent["install_command"] == "uv sync"
    assert agent["install_family"] == "uv"
    assert agent["start_command"] == "uvicorn app:app --port 8000"
    assert agent["framework_version"] == "0.2.60"
    assert agent["secondary_frameworks"] == ["langchain"]
    assert agent["verdict"] == "warn"
    assert agent["field_confidence"] == {"tools": "high", "framework": "high"}
    assert agent["structured_evidence"] == [
        {"kind": "decorator", "path": "agents/support/tools.py"}
    ]


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, "gateway_denied"),
        (403, "gateway_denied"),
        (429, "provider_busy"),
        (500, "provider_busy"),
        (501, "provider_busy"),
        (503, "provider_busy"),
        (599, "provider_busy"),
        (400, None),
        (404, None),
        (408, None),
        (409, None),
        (425, None),
        (99, None),
        (600, None),
        (True, None),
        ("429", None),
        (None, None),
    ],
)
def test_the_provider_failure_kind_follows_the_retry_rule(status, kind):
    from simulate.services.agent_reading import gateway_failure_kind

    assert gateway_failure_kind(status) == kind


@pytest.mark.parametrize("status", [401, 403, 408, 409, 425, 429, 500, 501, 503, 599])
def test_a_status_has_a_kind_exactly_when_the_reading_stays_retryable(status):
    from simulate.services.agent_reading import gateway_failure_kind

    reading = collect_reading(_sandbox({FAILURE_FILE: _model_error(status)}))

    assert (gateway_failure_kind(status) is not None) is reading.failure["retryable"]


@pytest.mark.parametrize(
    ("status", "details", "kind"),
    [
        (403, {"code": "permission_denied"}, "gateway_denied"),
        (401, {"code": "invalid_api_key", "dispatched": False}, "gateway_denied"),
        (403, {"code": "provider_not_permitted"}, "gateway_denied"),
        (403, {"code": "reading_model_not_allowed"}, "gateway_denied"),
        (403, {"dispatched": False, "provider": ""}, "gateway_denied"),
        (401, {"reason": "gateway_refused"}, "gateway_denied"),
        (403, {"code": "provider_403"}, "provider_refused"),
        (401, {"upstream_status": 401}, "provider_refused"),
        (403, {"dispatched": True}, "provider_refused"),
        (403, {"provider": "vertex_ai"}, "provider_refused"),
        (403, {"reason": "upstream_denied"}, "provider_refused"),
    ],
)
def test_gateway_failure_kind_separates_gateway_denials_from_provider_refusals(
    status, details, kind
):
    from simulate.services.agent_reading import gateway_failure_kind

    assert gateway_failure_kind(status, details=details) == kind
