"""A usage record says which call was made, not what somebody wrote in it."""

import hashlib
import json
from copy import deepcopy
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async

from mcp_server import mcp_app
from mcp_server.api_executor import APIExecutionError, executor
from mcp_server.generated_registry import registry
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.tests.test_streamable_transport import (  # noqa: F401 - fixture
    protocol_client,
)
from mcp_server.usage_helpers import record_usage

CANARY = "canary-7f3a the customer said my card was charged twice"
FIXED_ERROR = "Tool call failed; details omitted from audit log"

# Where a tool takes a text that somebody said, wrote or stored. A dot goes into a
# map or into each item of a list.
CONTENT = {
    "accept_environment_actor_unresolved": ["policy"],
    "add_annotation_queue_items": ["items.metadata"],
    "add_dataset_prompt": ["messages"],
    "add_dataset_rows": ["rows"],
    "amend_environment_scenarios": ["changes.value", "changes.persona"],
    "archive_environment_scenario": ["reason"],
    "change_agent_version": ["prompt"],
    "create_agent": ["system_prompt"],
    "create_annotation_queue": ["instructions"],
    "create_environment_actor": ["changes.facts", "changes.private", "changes.goal"],
    "create_environment_agent_version": ["prompt"],
    "create_environment_build": ["test_focus", "openapi_spec"],
    "create_eval_template": ["instructions", "code", "messages"],
    "create_evidence_import": ["transcripts"],
    "create_experiment": ["prompt_config.messages"],
    "create_prompt_with_text": ["prompt_config", "variable_names"],
    "edit_environment_design": ["text"],
    "edit_scratch_design": ["text"],
    "preflight_environment_build": ["test_focus", "openapi_spec"],
    "run_evaluation": ["mapping", "params"],
    "run_issue_epoch": ["diagnosis_override"],
    "run_prompt": ["messages", "variable_names"],
    "start_issue_epoch": ["diagnosis_override"],
    "submit_annotation": ["annotations.value", "notes", "item_notes"],
    "submit_epoch_attempt": ["summary", "files.content"],
    "submit_skill_release_request": ["text"],
    "test_evaluation": ["config", "criteria"],
    "update_dataset_cell": ["new_value"],
    "update_dataset_prompt": ["messages"],
    "update_environment_actor": ["changes.facts", "changes.goal"],
    "update_eval_template": ["instructions", "code", "messages"],
    "validate_environment_actor": ["changes.facts", "changes.private", "changes.goal"],
}
# The shapes a text arrives in: the expected ones, and what clients send instead.
SHAPES = [
    CANARY,
    [CANARY],
    [{"role": "user", "content": CANARY}],
    {"question": CANARY},
    [{"cells": {"question": [CANARY]}}],
    json.dumps([{"role": "user", "content": CANARY}]),
]
CASES = [(tool, path) for tool, paths in CONTENT.items() for path in paths]


@pytest.fixture(autouse=True)
def every_tool_is_switched_on(settings):
    for name in {
        name for tool in registry.list_all() for name in tool.requires_settings
    }:
        setattr(settings, name, True)


def _call(tool_name, path, value):
    """Arguments with an ID, and ``value`` at ``path``."""
    schema = registry.get(tool_name).input_schema["properties"]
    head, _, rest = path.partition(".")
    for name in reversed(rest.split(".") if rest else []):
        value = {name: value}
    if rest and "array" in json.dumps(schema[head])[:200]:
        value = [value]
    arguments = {head: value}
    readable = next((name for name in schema if name.endswith("id")), None)
    if readable and readable != head:
        arguments[readable] = str(uuid4())
    return arguments


@pytest.fixture
def last_record(mcp_session):
    def record(tool_name, arguments, error="", **kwargs):
        record_usage(
            session=mcp_session,
            tool_name=tool_name,
            tool_group="test",
            params=arguments,
            status="error" if error else "success",
            error_msg=error,
            latency_ms=1,
            **kwargs,
        )
        row = MCPUsageRecord.objects.order_by("-called_at", "-pk").first()
        assert row.tool_name == tool_name
        return row

    return record


def _stored(row):
    return json.dumps(row.request_params) + (row.error_message or "")


@pytest.mark.django_db
@pytest.mark.parametrize(("tool_name", "path"), CASES)
def test_texts_are_not_stored_on_success_or_refusal(last_record, tool_name, path):
    for value in SHAPES:
        arguments = _call(tool_name, path, value)
        sent = deepcopy(arguments)
        done = last_record(tool_name, arguments)
        refused = last_record(tool_name, arguments, f"This is wrong: {CANARY}")
        for row in (done, refused):
            assert "canary" not in _stored(row), (value, _stored(row))
            for name, item in arguments.items():
                if name != path.partition(".")[0]:
                    assert row.request_params[name] == item
        assert arguments == sent
        assert refused.error_message.startswith(FIXED_ERROR)


@pytest.mark.django_db
@pytest.mark.parametrize("tool_name", sorted(CONTENT))
def test_texts_in_the_wrong_place_are_not_stored(last_record, tool_name):
    head = CONTENT[tool_name][0].partition(".")[0]
    for arguments in (
        {"mesage": CANARY},
        {"extra": [{"deep": {"er": CANARY}}]},
        {head: {"mesage": CANARY}},
        {head: [CANARY]},
        {head: json.dumps({"mesage": CANARY})},
    ):
        row = last_record(tool_name, arguments, f"Unknown argument: {CANARY}")
        assert "canary" not in _stored(row), arguments


@pytest.mark.django_db
def test_a_text_is_stored_as_type_count_size_and_hash(last_record):
    rows = [{"question": CANARY}, {"question": "é"}]
    row = last_record("add_dataset_rows", {"dataset_id": "d-1", "rows": rows})
    data = json.dumps(rows, sort_keys=True).encode()
    assert row.request_params == {
        "dataset_id": "d-1",
        "rows": {
            "type": "list",
            "count": 2,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    }
    row = last_record("update_dataset_cell", {"new_value": "é"})
    assert row.request_params["new_value"] == {
        "type": "string",
        "count": 1,
        "size_bytes": 2,
        "sha256": hashlib.sha256("é".encode()).hexdigest(),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("end", ["}", ""], ids=["complete", "cut off"])
def test_a_map_sent_as_json_text_keeps_no_secret(last_record, end):
    policy = '{"api_key": "sk-canary"' + end
    row = last_record("create_rl_run", {"name": "run", "policy": policy})
    assert "canary" not in _stored(row)
    assert row.request_params["policy"]["type"] == "string"


@pytest.mark.django_db
def test_files_of_an_attempt_are_stored_as_path_size_and_hash(last_record):
    text = f"# {CANARY}\n"
    row = last_record(
        "submit_epoch_attempt",
        {"id": "run-1", "files": [{"path": "app/agent.py", "content": text}]},
        f"app/agent.py does not parse: {text}",
    )
    assert "canary" not in _stored(row)
    (file,) = row.request_params["files"]
    assert file["path"] == "app/agent.py"
    assert file["sha256"] == hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.django_db
@pytest.mark.parametrize("tool", registry.list_all(), ids=lambda tool: tool.name)
def test_no_tool_stores_a_long_string(last_record, tool):
    long = CANARY.ljust(501, "x")
    for name in tool.input_schema["properties"]:
        # The publishing endpoint never quotes a file, so its errors stay readable.
        quotes = (tool.name, name) != ("publish_skill", "files")
        error = f"Wrong {name}: {long}" if quotes else "Too many files"
        for value in (long, [long], {"a": [long]}, {long: 1}, json.dumps({"a": long})):
            row = last_record(tool.name, {name: value}, error)
            assert "canary" not in _stored(row), (name, value)


@pytest.mark.django_db
def test_what_is_no_text_stays_readable(last_record):
    for tool_name, arguments in [
        ("run_sql", {"sql": "SELECT count() FROM spans"}),
        ("list_run_calls", {"rows": "scenarios", "search": "refund", "limit": 5}),
        ("get_run_trial_routes", {"tool_calls": True}),
        ("search_traces", {"filters": [{"column_id": "status", "value": "ERROR"}]}),
        (
            "configure_dataset_evaluation",
            {"name": "tone", "config": {"mapping": {"output": "answer"}}},
        ),
        ("search_tools", {"query": "delete a dataset", "limit": 3}),
    ]:
        row = last_record(tool_name, arguments, "There is no such column")
        assert row.request_params == arguments
        assert row.error_message == "There is no such column"


@pytest.mark.django_db
def test_an_error_keeps_its_code_but_never_a_code_that_is_the_text(last_record):
    arguments = {"new_value": "ORDER_4711"}
    row = last_record("update_dataset_cell", arguments, "x", error_code="cell_locked")
    assert row.error_message.endswith("Code: cell_locked.")
    row = last_record("update_dataset_cell", arguments, "x", error_code="ORDER_4711")
    assert "4711" not in row.error_message


# --- through both transports -------------------------------------------------


def _refuse(arguments):
    raise APIExecutionError(
        f"Refused: {json.dumps(arguments)}",
        status_code=400,
        data={"code": "not_accepted", "detail": arguments},
    )


async def _records():
    return await sync_to_async(
        lambda: list(MCPUsageRecord.objects.order_by("called_at"))
    )()


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("refused", [False, True])
async def test_texts_sent_over_http_are_not_stored(
    protocol_client,  # noqa: F811
    monkeypatch,
    refused,
):
    async def execute(tool, arguments, context):
        return _refuse(arguments) if refused else {"ok": True}

    monkeypatch.setattr(mcp_app.executor, "execute", execute)
    monkeypatch.setattr("mcp_server.rate_limiter.check_rate_limit", lambda *a: None)
    sent = []
    async with protocol_client() as session:
        for tool_name, path in CASES:
            arguments = _call(tool_name, path, [{"content": CANARY}])
            runner = (
                "run_read_tool"
                if registry.get(tool_name).annotations.get("readOnlyHint")
                else "run_write_tool"
            )
            for name, params in (
                (tool_name, arguments),
                (runner, {"name": tool_name, "arguments": arguments}),
                (runner, {"name": tool_name, "arguments": json.dumps(arguments)}),
            ):
                result = await session.call_tool(name, params)
                if "FORBIDDEN" in json.dumps(result.structuredContent):
                    continue  # Not in this plan or deployment.
                assert result.isError is refused, result
                sent.append(tool_name)
    rows = await _records()
    assert [row.tool_name for row in rows] == sent
    assert len(set(sent)) > 25
    for row in rows:
        assert "canary" not in _stored(row), row.tool_name
        if refused:
            assert row.error_message.endswith("Code: not_accepted.")


@pytest.mark.django_db
@pytest.mark.parametrize("refused", [False, True])
def test_texts_sent_over_stdio_are_not_stored(auth_client, monkeypatch, refused):
    def execute(tool, arguments, context):
        return _refuse(arguments) if refused else {"ok": True}

    monkeypatch.setattr(executor, "execute_sync", execute)
    monkeypatch.setattr(
        "mcp_server.views.transport.check_rate_limit", lambda *a, **k: None
    )
    ran = 0
    for tool_name, path in CASES:
        arguments = _call(tool_name, path, [{"content": CANARY}])
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": tool_name, "params": arguments},
            format="json",
        )
        ran += response.status_code != 403
    rows = list(MCPUsageRecord.objects.all())
    assert ran and len(rows) >= len(CASES) - 10
    for row in rows:
        assert "canary" not in _stored(row), row.tool_name


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
async def test_real_refusals_do_not_store_the_texts(protocol_client):  # noqa: F811
    calls = [
        ("add_dataset_rows", {"dataset_id": str(uuid4()), "rows": [{"q": CANARY}]}),
        ("add_dataset_rows", {"dataset_id": CANARY, "rows": CANARY}),
        ("create_evidence_import", {"transcripts": CANARY}),
        ("run_evaluation", {"mapping": CANARY}),
        ("submit_annotation", {"queue_id": str(uuid4()), "item_notes": [CANARY]}),
    ]
    async with protocol_client() as session:
        for name, arguments in calls:
            result = await session.call_tool(
                "run_write_tool", {"name": name, "arguments": arguments}
            )
            assert result.isError
    rows = await _records()
    assert [row.tool_name for row in rows] == [name for name, _ in calls]
    for row in rows:
        shown = {k: v for k, v in row.request_params.items() if k != "dataset_id"}
        assert "canary" not in json.dumps(shown) + row.error_message


# --- a new argument needs a decision -----------------------------------------

READABLE = set(
    """
    Idempotency-Key accent actors adapter_version add against age_group agent
    agent_name agent_type agent_version allowed_egress_domains allowed_models
    allowed_sites approved assignee attempt attribute_value_types auth_secret_alias
    authentication_method background_noise base_commit base_url billing_mode
    call_direction card_url channel chart_config checkpoint code_commit
    code_language col_type collection column_name command commit_message commit_sha
    compare config configuration_identity connection_revision contact_number
    content_search context_column conversation coverage.overlay
    coverage.overlay_intensity coverage.task created_at_after created_at_before
    created_by created_by_not credential_type credential_values cursor custom_end
    custom_start dashboard_pk data_columns dataset_name date_range decision
    decisions deleted_paths description detach digest display_name document_purposes
    email_recipients end endpoint entry entrypoint env env_name env_secret
    env_values environment_values environments error_category error_class
    eval_template eval_type eval_type_not evals evaluator_version
    execution_fingerprint expected expected_fingerprint expected_impact_fingerprint
    expected_revisions extra_origins field files filter filter_op filter_type
    filters from frontmatter_value gender group_by harness_version id ids
    instruction__contains issue_group key keys kind knowledge_base knowledge_bases
    label labels language languages lifecycle livekit_agent_name livekit_api_secret
    livekit_url locked_paths mapping mcp_tool metadata metric metric_name
    metric_type modality mode model model_type name name__contains names names_not
    new_column_name new_dataset_name node_lockfile note notification_emails
    observable_boundaries observation_type observe ordering output_format
    output_path output_type output_type_not page parent path payload_expires_at
    period period_end permitted_actions persona.accent persona.age_group
    persona.communication_style persona.gender persona.languages persona.location
    persona.name persona.personality phone_number play policy_variant
    production_project_name project prompt_folder prompt_version proposer_model
    provider python_extras python_version q quality_review query_config
    reasoning_effort recorded_by ref remove remove_names repository required_env_choices required_env_names
    reset_entrypoint response_format revision role roles run_prompt_config runs
    runtime_version scenario scenarios search search_text secret secret_ref
    secret_refs secret_values seed service sha256 share_actions shows side since
    slack_webhook_url sort sort_params source source_type split sql start
    started_after started_before state state_schema status status_code step store
    sub_goals subfolder suite surfaces table tag tags tags_not template_format
    template_type template_type_not template_version text_column
    threshold_metric_value timezone to tool tool_choice training_run unit url
    use_case variable_mapping version version_name websocket_url
    weekly_spend_limit_usd
    """.split()
)


def test_every_free_text_argument_is_content_or_known_to_be_readable():
    """A new name here: does it carry what somebody said, wrote or stored?

    Then add it to CONTENT_KEYS or TOOL_CONTENT_KEYS in usage_helpers.py,
    otherwise to READABLE above.
    """
    undecided = {}
    for tool in registry.list_all():
        for name in _free_text_names(tool):
            if name not in READABLE:
                undecided.setdefault(name, tool.name)
    assert undecided == {}


def _free_text_names(tool):
    from mcp_server.usage_helpers import _nested_schemas, _takes_text, _text_rules

    content, _, _ = _text_rules(tool.name)
    definitions = tool.input_schema.get("definitions") or {}
    return {
        name
        for name, schema in _nested_schemas(tool.input_schema, definitions)
        if name not in content
        and not name.endswith(("_id", "_ids", "_digest", "_key", "_keys"))
        and "enum" not in schema
        and (
            _takes_text(schema)
            or (schema.get("type") == "object" and not schema.get("properties"))
        )
    }
