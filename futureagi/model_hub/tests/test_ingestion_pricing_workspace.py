"""Offline async-ingestion regression, not a Django/Temporal integration test.

AST compiles production task, parser, adapters, converters and pricing definitions
without rewriting their bodies. Real ContextVars/normalization/alias resolution
execute. Only service/persistence boundaries (including the scoped ORM and catalog
rate reader) are doubles. Stop at the first trace-write boundary, after conversion;
no broker, SQL, migrations, activity wrapper or ClickHouse is exercised here.
"""
import ast
import base64
import json
import math
import re
import traceback
from abc import ABC, abstractmethod
from contextlib import nullcontext
from datetime import datetime, timezone as dt_timezone
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest
from django.db import DatabaseError, InterfaceError
from django.utils import timezone

from tfc.middleware.workspace_context import (
    clear_workspace_context, get_current_organization, get_current_user,
    get_current_workspace, set_workspace_context, workspace_context,
    workspace_scope_is_empty,
)
from tracer.utils.normalization import CONTRACT, normalize_span, requires_immutable_admission
from tracer.utils.normalization.details import store_details
from tracer.utils.semantic_conventions import AttributeRegistry, detect_semconv, get_attribute

ROOT = Path(__file__).resolve().parents[2]
ORG = UUID("00000000-0000-0000-0000-000000000001")
MODEL = "workspace-priced-v1"


def payload(project="project", **attributes):
    attrs = {"gen_ai.request.model": MODEL, "gen_ai.usage.input_tokens": 1_000_000,
             "gen_ai.usage.output_tokens": 0, **attributes}
    def kv(key, value):
        return {"key": key, "value": {"intValue" if isinstance(value, int) else "stringValue": value}}
    return {"resource_spans": [{
        "resource": {"attributes": [kv("project_name", project), kv("project_type", "observe")]},
        "scope_spans": [{"scope": {"name": "workspace-regression"}, "spans": [{
            "trace_id": "1" * 32, "span_id": "2" * 16, "name": "priced span",
            "start_time_unix_nano": 1_000_000_000, "end_time_unix_nano": 2_000_000_000,
            "attributes": [kv(k, v) for k, v in attrs.items()],
        }]}],
    }]}


def load_definitions(relative, namespace, names=None, module_body=False):
    path = ROOT / relative
    tree = ast.parse(path.read_text())
    if module_body:
        # Adapter registration and constants execute too; imports are supplied
        # explicitly to avoid bootstrapping unrelated application dependencies.
        body = [n for n in tree.body if not isinstance(n, (ast.Import, ast.ImportFrom))
                and not (isinstance(n, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "logger" for t in n.targets))]
    else:
        body = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))
                and (names is None or n.name in names)]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)


class Rows(list):
    def filter(self, **kwargs):
        return Rows(r for r in self if all(str(getattr(r, k)) == str(v) for k, v in kwargs.items()))

    def exclude(self, **kwargs):
        return Rows(r for r in self if not all(getattr(r, k) == v for k, v in kwargs.items()))


class Converted(Exception):
    """Stop at persistence, leaving the complete production conversion intact."""

    def __init__(self, rows):
        self.rows = rows


@pytest.fixture
def ingestion():
    clear_workspace_context()
    a = SimpleNamespace(id="A", organization_id=ORG, is_default=False)
    b = SimpleNamespace(id="B", organization_id=ORG, is_default=False)
    projects = {w.id: SimpleNamespace(id="project-" + w.id, workspace=w, organization_id=ORG)
                for w in (a, b)}
    rows = Rows(SimpleNamespace(
        id=rate, user_model_id="rule-" + w.id, match_pattern="workspace-priced-*",
        match_priority=0, created_at=1, organization_id=ORG, workspace=w, deleted=False,
        input_token_cost=rate, output_token_cost=0,
    ) for w, rate in ((a, 1), (b, 9)))
    queries = []

    class ScopedManager:
        def filter(self, **kwargs):
            workspace = get_current_workspace()
            queries.append(workspace)
            visible = Rows(r for r in rows if not r.deleted)
            if workspace_scope_is_empty():
                visible = Rows()
            elif workspace is not None:
                visible = Rows(r for r in visible if r.workspace == workspace or (
                    workspace.is_default and r.workspace is None and r.organization_id == workspace.organization_id))
            return visible.filter(**kwargs)

    cache = {}
    ns = dict(
        Any=Any, Enum=Enum, ABC=ABC, abstractmethod=abstractmethod,
        json=json, re=re, math=math, base64=base64, traceback=traceback,
        datetime=datetime, logger=Mock(),
        timezone=SimpleNamespace(make_aware=lambda value: timezone.make_aware(value, dt_timezone.utc)),
        get_current_workspace=get_current_workspace, workspace_scope_is_empty=workspace_scope_is_empty,
        workspace_context=workspace_context,
        normalize_span=normalize_span, requires_immutable_admission=requires_immutable_admission,
        CONTRACT=CONTRACT, store_details=store_details,
        AttributeRegistry=AttributeRegistry, detect_semconv=detect_semconv, get_attribute=get_attribute,
        StatusType=SimpleNamespace(NOT_STARTED=SimpleNamespace(value="not_started")),
        ObservationSpan=SimpleNamespace(OBSERVATION_SPAN_TYPES=[("llm", "LLM")]),
        DatabaseError=DatabaseError, InterfaceError=InterfaceError,
        CustomAIModel=SimpleNamespace(objects=ScopedManager()),
        model_cost={"catalog": {"litellm_provider": "openai"}},
        cost_per_token=Mock(return_value=(2, 0)),
        cache=SimpleNamespace(get=cache.get, set=lambda k, v, timeout=None: cache.update({k: v})),
        transaction=SimpleNamespace(atomic=nullcontext),
        temporal_activity=lambda **kwargs: lambda function: function,
        OTLP_STATUS_MAP={},
    )
    load_definitions("tracer/utils/otel.py", ns, {
        "SpanAttributes", "MessageContentAttributes", "AttributeDecoder", "ResourceLimitError",
        "process_attributes", "get_observation_type", "_extract_project_and_version_keys",
        "_bulk_get_or_create_projects", "_bulk_get_or_create_project_versions",
        "convert_otel_span_to_observation_span", "_convert_single_span",
        "bulk_convert_otel_spans_to_observation_spans", "_is_openrouter", "calculate_cost",
        "calculate_cost_from_tokens", "_catalog_pricing_model", "_select_custom_pricing_model",
        "_custom_price_pattern_matches", "_usage_cost_number", "_cost_is_absent", "_go_hex_float",
        "_conventional_cost",
    })
    ns["DECODER"] = ns["AttributeDecoder"]()
    load_definitions("tracer/utils/adapters/base.py", ns, module_body=True)
    for adapter in ("fi_native", "langfuse", "openinference", "openllmetry", "otel_genai"):
        load_definitions(f"tracer/utils/adapters/{adapter}.py", ns, module_body=True)
    load_definitions("tracer/utils/parsers.py", ns, {"deserialize_trace_payload"})
    load_definitions("tracer/utils/pii_scrubber.py", ns, {"_redaction_mode", "scrub_pii_in_span_batch"})
    load_definitions("tracer/utils/trace_ingestion.py", ns, {
        "bulk_create_observation_span_task", "_parse_otel_request", "_convert_attributes",
        "_format_id", "_format_if_needed", "_is_hex",
    })
    ns["get_or_create_project_version"] = Mock(return_value=None)
    ns["get_or_create_project"] = lambda name, org, kind, user, workspace: projects[workspace]
    resolutions = []

    def resolve(names, org, *, workspace_id, user_id, resolved_projects, **kwargs):
        resolutions.append((workspace_id, get_current_workspace()))
        resolved_projects.update({key: projects[workspace_id] for key in names})
        return {}  # These projects have privacy scrubbing disabled.

    ns["get_pii_settings_for_projects"] = resolve
    at_persistence = []

    def capture(converted):
        at_persistence.append(get_current_workspace())
        raise Converted(converted)

    ns["_fetch_or_create_traces"] = capture

    def run(workspace="B", route="activity", *, observation=False, **attrs):
        request = payload(**attrs)
        if route in ("single", "native"):
            span = ns["_parse_otel_request"](request)[0]
            if route == "single":
                ns["normalize_span_attributes"]([span])
            else:
                # Native REST supplies a flat dict without invoking an adapter.
                # A client's top-level hint is not trusted parser metadata here.
                span["_pricing_model"] = "response-model"
            converted = ns["convert_otel_span_to_observation_span"](span, str(ORG), "user", workspace)
        else:
            ns["payload_storage"] = SimpleNamespace(retrieve=lambda key: json.dumps(request).encode())
            with pytest.raises(Converted) as captured:
                ns["bulk_create_observation_span_task"]("payload", str(ORG), "user", workspace)
            converted = captured.value.rows[0]
        span = converted["observation_span"]
        return span if observation else span["cost"]

    yield SimpleNamespace(run=run, ns=ns, a=a, b=b, projects=projects, rows=rows,
                          cache=cache, queries=queries, resolutions=resolutions,
                          at_persistence=at_persistence)
    clear_workspace_context()


@pytest.mark.parametrize("route", ["activity", "native"])
@pytest.mark.parametrize("explicit_fi", [False, True])
def test_ingestion_prices_raw_model_alias_order_without_changing_display(ingestion, route, explicit_fi):
    h = ingestion
    for rate, name in ((2, "request-model"), (8, "response-model"), (4, "fi-model")):
        h.rows.append(SimpleNamespace(**{**vars(h.rows[1]), "id": name, "user_model_id": name,
                                         "match_pattern": "", "input_token_cost": rate}))
    attrs = {"gen_ai.request.model": "request-model", "gen_ai.response.model": "response-model"}
    if explicit_fi:
        attrs["llm.model_name"] = "fi-model"
    result = h.run("B", route, observation=True, **attrs)
    raw_model = "fi-model" if explicit_fi else "request-model"
    assert result["model"] == ("response-model" if route == "activity" else raw_model)
    assert result["span_attributes"]["gen_ai.request.model"] == "request-model"
    assert result["cost"] == (4 if explicit_fi else 2)


@pytest.mark.parametrize("route", ["activity", "single"])
@pytest.mark.parametrize("first", ["A", "B"])
def test_resolved_project_prices_cold_and_warm_without_ambient_context(ingestion, route, first):
    h = ingestion
    assert get_current_workspace() is None
    for i, workspace in enumerate((first, "B", "A", "B", "A")):
        if i == 3:
            h.rows[1].input_token_cost = 8  # Later spans see the newly saved B rate only in B.
        assert h.run(workspace, route) == (1 if workspace == "A" else (8 if i >= 3 else 9))
        assert get_current_workspace() is None
    assert {w.id for w in h.queries} == {"A", "B"}
    if route == "activity":
        assert h.resolutions == [(w, None) for w in (first, "B", "A", "B", "A")]
        assert h.at_persistence == [None] * 5  # Binding is pricing-only.


@pytest.mark.parametrize("route", ["activity", "single"])
def test_project_scope_overrides_and_restores_callers_full_context(ingestion, route):
    h = ingestion
    caller_org, caller_user = object(), object()
    set_workspace_context(workspace=h.a, organization=caller_org, user=caller_user, require_workspace=True)
    assert h.run("B", route) == 9
    assert get_current_workspace() is h.a
    assert get_current_organization() is caller_org
    assert get_current_user() is caller_user
    assert not workspace_scope_is_empty()
    if route == "activity":
        assert h.at_persistence == [h.a]


@pytest.mark.parametrize("route", ["activity", "single"])
@pytest.mark.parametrize("invalid", ["missing", "workspace_org", "project_org", "denied"])
def test_invalid_project_scope_never_uses_custom_prices_but_keeps_fallbacks(ingestion, route, invalid):
    h = ingestion
    # Seed an org-wide entry as well as another workspace's cache.
    assert h.ns["calculate_cost_from_tokens"](1_000_000, 0, MODEL, str(ORG)) == 1
    with workspace_context(h.a):
        assert h.ns["calculate_cost_from_tokens"](1_000_000, 0, MODEL, str(ORG)) == 1
    if invalid == "missing":
        h.projects["B"].workspace = None
    elif invalid == "workspace_org":
        h.b.organization_id = "different-org"
    elif invalid == "project_org":
        h.projects["B"].organization_id = "different-org"
    else:
        set_workspace_context(workspace=None, require_workspace=True)
    queries_before = len(h.queries)
    for _ in range(2):
        assert h.run("B", route) == 0
        assert h.run("B", route, **{"gen_ai.request.model": "openai/catalog"}) == 2
        assert h.run("B", route, **{"gen_ai.cost.total": "7.5"}) == 7.5
        assert h.run("B", route, **{"gen_ai.cost.total": 0}) == 0
    assert len(h.queries) == queries_before  # Not merely a filtered org-wide lookup.
    assert get_current_workspace() is None
    assert workspace_scope_is_empty() == (invalid == "denied")


@pytest.mark.parametrize("route", ["activity", "single"])
def test_default_workspace_preserves_legacy_null_rule_visibility(ingestion, route):
    h = ingestion
    h.a.is_default = True
    h.rows[0].workspace = None
    assert h.run("A", route) == 1
    assert h.run("B", route) == 9
    assert h.run("A", route) == 1


@pytest.mark.parametrize("route", ["activity", "single"])
def test_pricing_exception_restores_context(ingestion, route):
    h = ingestion
    def explode(*args, **kwargs):
        assert get_current_workspace() is h.b
        raise RuntimeError("catalog unavailable")
    h.ns["cost_per_token"] = explode
    set_workspace_context(workspace=h.a, organization="caller-org", user="caller-user", require_workspace=True)
    with pytest.raises(ValueError, match="catalog unavailable"):
        h.run("B", route, **{"gen_ai.request.model": "catalog"})
    assert get_current_workspace() is h.a
    assert get_current_organization() == "caller-org"
    assert get_current_user() == "caller-user"


def _proto_cost(h, workspace="B", **attributes):
    """Send typed OTLP values through MessageToDict, as views/otlp.py does."""
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    req = ExportTraceServiceRequest()
    resource = req.resource_spans.add()
    for key, value in (("project_name", "project"), ("project_type", "observe")):
        resource.resource.attributes.add(key=key).value.string_value = value
    scope = resource.scope_spans.add()
    scope.scope.name = "workspace-regression"
    span = scope.spans.add(
        trace_id=bytes.fromhex("1" * 32), span_id=bytes.fromhex("2" * 16), name="priced span",
        start_time_unix_nano=1_000_000_000, end_time_unix_nano=2_000_000_000,
    )
    attrs = {"gen_ai.request.model": MODEL, "gen_ai.usage.input_tokens": 1_000_000,
             "gen_ai.usage.output_tokens": 0, **attributes}
    for key, value in attrs.items():
        kind, raw = value if isinstance(value, tuple) else (
            "int_value" if isinstance(value, int) else "string_value", value)
        typed = span.attributes.add(key=key).value
        if kind == "bytes_value":
            typed.bytes_value = raw
        else:
            setattr(typed, kind, raw)
    request = MessageToDict(req, preserving_proto_field_name=True)
    h.ns["payload_storage"] = SimpleNamespace(retrieve=lambda key: json.dumps(request).encode())
    with pytest.raises(Converted) as captured:
        h.ns["bulk_create_observation_span_task"]("payload", str(ORG), "user", workspace)
    return captured.value.rows[0]["observation_span"]["cost"]


NAN, INF = float("nan"), float("inf")
TOKEN_PRICE = 9  # The workspace B custom rule prices the 1M input tokens at 9 USD.


@pytest.mark.parametrize("attributes,want", [
    # MessageToDict turns typed NaN/Infinity into strings; they must not bill.
    ({"gen_ai.usage.total_cost": ("double_value", NAN),
      "gen_ai.usage.input_cost": ("double_value", 0.002),
      "gen_ai.usage.output_cost": ("double_value", 0.003)}, 0.005),
    ({"gen_ai.usage.total_cost": ("double_value", INF)}, TOKEN_PRICE),
    ({"gen_ai.usage.total_cost": ("double_value", -INF)}, TOKEN_PRICE),
    ({"gen_ai.usage.input_cost": ("double_value", NAN),
      "gen_ai.usage.output_cost": ("double_value", 0.003)}, 0.003),
    # MessageToDict turns int64 into a decimal string; keep the 2**53 guard.
    ({"gen_ai.usage.total_cost": ("int_value", 2**53 + 1)}, TOKEN_PRICE),
    ({"gen_ai.usage.total_cost": ("int_value", 7)}, 7),
    ({"gen_ai.usage.total_cost": ("double_value", 0.25)}, 0.25),
    ({"gen_ai.usage.total_cost": ("bytes_value", b"5")}, TOKEN_PRICE),
    ({"gen_ai.usage.total_cost": ("bool_value", True)}, TOKEN_PRICE),
    # Non-finite strings bill nothing either.
    ({"gen_ai.usage.total_cost": ("string_value", "NaN")}, TOKEN_PRICE),
    ({"gen_ai.usage.total_cost": ("string_value", "Infinity"),
      "gen_ai.usage.input_cost": ("string_value", "0.5")}, 0.5),
    ({"gen_ai.usage.total_cost": ("string_value", "1.5")}, 1.5),
    # Fall back to the Broadcast alias whenever no conventional alias parses.
    ({"gen_ai.cost.total": "n/a", "gen_ai.usage.total_cost": ("double_value", 0.7)}, 0.7),
    ({"llm.cost.total": ("bool_value", True), "gen_ai.usage.total_cost": 5}, 5),
    # The same typed rules decide whether a conventional alias parses.
    ({"gen_ai.cost.total": ("int_value", 2**53 + 1),
      "gen_ai.usage.total_cost": ("double_value", 0.5)}, 0.5),
    ({"llm.cost.prompt": ("double_value", INF),
      "gen_ai.usage.input_cost": ("int_value", 2)}, 2),
    ({"gen_ai.cost.total": ("int_value", 3), "gen_ai.usage.total_cost": 5}, 3),
    # A non-finite or out-of-range conventional cost is absent, as in the
    # collector: price from tokens, never NaN or ~9e15 USD.
    ({"gen_ai.cost.total": ("double_value", NAN)}, TOKEN_PRICE),
    ({"gen_ai.cost.total": ("int_value", 2**53 + 1)}, TOKEN_PRICE),
    ({"gen_ai.cost.total": ("string_value", "NaN")}, TOKEN_PRICE),
    ({"gen_ai.cost.input": ("string_value", "Infinity"),
      "gen_ai.cost.output": ("int_value", 1)}, 1),
    ({"gen_ai.cost.total": ("string_value", "n/a"), "llm.cost.total": ("int_value", 3)}, 3),
])
def test_broadcast_cost_survives_otlp_transport(ingestion, attributes, want):
    cost = _proto_cost(ingestion, **attributes)
    assert math.isfinite(cost)
    assert cost == pytest.approx(want)
