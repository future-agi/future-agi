"""Strict-contract parity (Capability contract(b)).

Dev answers 400 to a request that sends a top-level field its serializer does
not declare; some views preserve a custom error envelope. Every route tested is
validated_request(..., reject_unknown_fields=True). Which routes those are is
read from the backend here, never listed by hand:

1. the routes in frontend/src/api/contracts/strictRoutes.generated.js are
   exactly the routes this branch's URL resolver serves with such a handler
   (every swagger path and body method, resolved and introspected). A new or
   removed strict route fails this test until the file is regenerated:
   DSX_WRITE_STRICT_ROUTES=1 pytest model_hub/tests/test_dsx_contract_parity.py
2. every strict route the frontend calls (its path is in utils/axios.js)
   rejects an unknown field before the view runs;
3. each such route's request serializer declares exactly the fields of the
   swagger definition the frontend reads (no stale contract).

The frontend sweep (frontend/src/api/contracts/__tests__/dsxRequestSweep.test.js)
then checks every call site of every route in that file against the contract.

It also pins the two request shapes L2 changed against the real views, with
two organizations: an experiment delete is DELETE (POST is 405), and an
experiment stop takes only an empty body; org B can neither delete nor stop
org A's experiment.
"""

import json
import os
import re
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import Resolver404, resolve
from rest_framework import serializers as drf_serializers
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.experiments import ExperimentsTable
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

REPO = Path(__file__).resolve().parents[3]
STRICT_ROUTES_JS = (
    REPO / "frontend" / "src" / "api" / "contracts" / "strictRoutes.generated.js"
)
AXIOS_JS = REPO / "frontend" / "src" / "utils" / "axios.js"
SWAGGER = REPO / "api_contracts" / "openapi" / "swagger.json"
PROBE = "dsx_l2_probe_field"
BODY_METHODS = ("post", "put", "patch", "delete")
PAIR_RE = re.compile(r'\[\s*"(\w+)",\s*"([^"]+)"\s*,?\s*\]')


def _frontend_strict_routes():
    text = STRICT_ROUTES_JS.read_text()
    pairs = PAIR_RE.findall(text)
    assert pairs, "no routes in strictRoutes.generated.js"
    return sorted(set(pairs))


STRICT_ROUTES = _frontend_strict_routes()
SWAGGER_DOC = json.loads(SWAGGER.read_text())
AXIOS_TEXT = AXIOS_JS.read_text()
# The strict routes a frontend call site can reach: utils/axios.js names
# every URL the UI builds.
CALLED_ROUTES = [(m, p) for m, p in STRICT_ROUTES if f'"{p}"' in AXIOS_TEXT]


def _concrete(path, filler=None):
    return re.sub(r"\{[^}]+\}", lambda _m: filler or str(uuid.uuid4()), path)


def _resolve_url(path):
    """(match, concrete url) of a swagger path, or (None, None)."""
    for filler in (None, "1", "a"):
        url = _concrete(path, filler)
        try:
            return resolve(url), url
        except Resolver404:
            continue
    return None, None


def _resolve(path):
    return _resolve_url(path)[0]


def _handler(match, method):
    func = match.func
    view_cls = getattr(func, "view_class", None) or getattr(func, "cls", None)
    if view_cls is None:
        return None
    actions = getattr(func, "actions", None) or {}
    name = actions.get(method, method) if actions else method
    return getattr(view_cls, name, None)


def _cells(fn):
    names = getattr(getattr(fn, "__code__", None), "co_freevars", ()) or ()
    cells = getattr(fn, "__closure__", None) or ()
    out = {}
    for name, cell in zip(names, cells, strict=True):
        try:
            out[name] = cell.cell_contents
        except ValueError:
            continue
    return out


def _rejects_unknown_body(handler, method):
    """True when validated_request answers an unknown body field with 400.

    validated_request keeps its options in the closure of the
    ``prepare_request`` its wrapper calls; decorators above it keep the
    wrapper reachable through ``__wrapped__``.
    """
    fn = handler
    for _ in range(8):
        if fn is None:
            return False
        prep = _cells(fn).get("prepare_request")
        if prep is not None:
            opts = _cells(prep)
            methods = opts.get("request_method_set")
            if opts.get("read_post") and method == "post":
                return True
            return bool(
                opts.get("request_serializer") is not None
                and opts.get("reject_unknown_fields")
                and opts.get("strict_request_validation", True)
                and (methods is None or method.upper() in methods)
            )
        fn = getattr(fn, "__wrapped__", None)
    return False


def _backend_strict_routes():
    found = set()
    for path, ops in SWAGGER_DOC["paths"].items():
        methods = [m for m in BODY_METHODS if m in ops]
        if not methods:
            continue
        match = _resolve(path)
        if match is None:
            continue
        for method in methods:
            if _rejects_unknown_body(_handler(match, method), method):
                found.add((method, path))
    return sorted(found)


def _generated_text(routes):
    lines = [
        "// GENERATED by futureagi/model_hub/tests/test_dsx_contract_parity.py",
        "// (DSX_WRITE_STRICT_ROUTES=1). Do not edit: every [method, path] whose",
        "// handler on this branch is validated_request(..., reject_unknown_fields=",
        "// True), read from the URL resolver over every swagger path. Dev answers an",
        '// unknown top-level field on these with 400 "Unknown field.".',
        "export const STRICT_ROUTES = Object.freeze([",
    ]
    lines += [f'  ["{m}", "{p}"],' for m, p in routes]
    lines.append("]);")
    return "\n".join(lines) + "\n"


def test_frontend_strict_routes_are_the_backend_strict_routes():
    backend = _backend_strict_routes()
    if os.environ.get("DSX_WRITE_STRICT_ROUTES") == "1":
        STRICT_ROUTES_JS.write_text(_generated_text(backend))
    frontend = _frontend_strict_routes()
    missing = sorted(set(backend) - set(frontend))
    stale = sorted(set(frontend) - set(backend))
    assert not missing and not stale, (
        f"strictRoutes.generated.js is stale: missing {missing}, not strict "
        f"{stale}; regenerate with DSX_WRITE_STRICT_ROUTES=1"
    )
    # The derivation finds the routes L2 is known to have changed.
    assert ("post", "/model-hub/experiments/v2/") in backend
    assert ("post", "/model-hub/columns/{column_id}/rerun-operation/") in backend


def test_some_body_routes_are_not_strict():
    # A control for the introspection: dev's loose routes stay out.
    assert (
        "put",
        "/model-hub/develops/{dataset_id}/edit_dataset_behavior/",
    ) not in set(_backend_strict_routes())


def _definition_of(path, method):
    op = SWAGGER_DOC["paths"][path][method]
    body = [p for p in op.get("parameters", []) if p.get("in") == "body"]
    assert body, f"{method} {path} has no body parameter in swagger.json"
    return body[0]["schema"]["$ref"].rsplit("/", 1)[-1]


def _request_serializer(path, method):
    handler = _handler(_resolve(path), method)
    overrides = getattr(handler, "_swagger_auto_schema", {}) or {}
    if method in overrides and isinstance(overrides[method], dict):
        overrides = overrides[method]
    body = overrides.get("request_body")
    assert body is not None, f"{method} {path}: no request serializer declared"
    if isinstance(body, type) and issubclass(body, drf_serializers.BaseSerializer):
        return body()
    return body


@pytest.mark.parametrize("method,path", CALLED_ROUTES)
def test_contract_definition_matches_the_serializer(method, path):
    definition = _definition_of(path, method)
    props = set(SWAGGER_DOC["definitions"][definition].get("properties", {}))
    fields = set(_request_serializer(path, method).fields)
    assert fields == props, (
        f"{method} {path}: serializer fields {sorted(fields)} != "
        f"swagger {definition} {sorted(props)} (regenerate the contract)"
    )


def test_row_runs_aggregate_verdict_is_required_and_nullable():
    definition = SWAGGER_DOC["definitions"]["DatasetRowRunsEval"]
    assert (
        "passed" in definition["required"],
        definition["properties"]["passed"],
    ) == (True, {"title": "Passed", "type": "boolean", "x-nullable": True})


def test_http_append_selection_contract_matches_the_serializer():
    path = "/model-hub/experiments/v2/{experiment_id}/"
    definition = _definition_of(path, "put")
    assert definition == "ExperimentUpdateV2"
    props = SWAGGER_DOC["definitions"][definition]["properties"]
    assert props["http_selection"] == {"$ref": "#/definitions/HttpAppendSelection"}
    selection = _request_serializer(path, "put").fields["http_selection"]
    assert selection.required is False
    assert list(selection.fields) == ["parent_run_id", "scope", "example_ids"]
    assert [name for name, field in selection.fields.items() if field.required] == [
        "parent_run_id",
        "scope",
    ]
    assert list(selection.fields["scope"].choices) == ["rows", "failed"]
    assert selection.fields["example_ids"].max_length == 10000
    assert selection.fields["example_ids"].allow_empty is False
    assert SWAGGER_DOC["definitions"]["HttpAppendSelection"] == {
        "required": ["parent_run_id", "scope"],
        "type": "object",
        "properties": {
            "parent_run_id": {
                "title": "Parent run id",
                "type": "string",
                "format": "uuid",
            },
            "scope": {"title": "Scope", "type": "string", "enum": ["rows", "failed"]},
            "example_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "maxItems": 10000,
            },
        },
    }


@pytest.mark.django_db
@pytest.mark.parametrize("method,path", CALLED_ROUTES)
def test_route_rejects_an_unknown_top_level_field(
    auth_client, method, path, settings, monkeypatch, user, workspace
):
    if path.startswith("/agentcc/siem/"):
        settings.AGENTCC_SIEM_EXPORT_ENABLED = True
    if path in ("/tracer/instant-eval/export/", "/tracer/instant-eval/rows/"):
        # Match the licensed setup without changing any other capability decision.
        from tfc.capabilities import service as capability_service
        from tfc.capabilities.service import CapabilityDecision

        check = capability_service.check
        monkeypatch.setattr(capability_service, "_configured", True)
        monkeypatch.setattr(
            capability_service,
            "check",
            lambda feature_id, **kw: (
                CapabilityDecision(allowed=True, feature_id=feature_id)
                if feature_id == "instant_eval"
                else check(feature_id, **kw)
            ),
        )
    url = _resolve_url(path)[1]
    if path.startswith(
        (
            "/model-hub/datasets/{dataset_id}/assignments/",
            "/model-hub/datasets/{dataset_id}/result-reviews/",
        )
    ):
        # These views establish dataset visibility before inspecting the body.
        # Supply an authorized dataset; retain the exact unknown-field assertion.
        dataset = Dataset.no_workspace_objects.create(
            name="assignment contract probe",
            user=user,
            workspace=workspace,
            organization=workspace.organization,
        )
        url = path.replace("{dataset_id}", str(dataset.id)).replace(
            "{assignment_id}",
            str(uuid.uuid4()),
        )
    if path == "/tracer/project/{project_id}/traces/delete/":
        # The view answers 404 for a project outside the caller's scope before
        # the body is read. Supply a project of the caller's workspace; retain
        # the exact unknown-field assertion.
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        project = Project.no_workspace_objects.create(
            name="trace delete contract probe",
            organization=workspace.organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        url = path.replace("{project_id}", str(project.id))
    if path == "/agentcc/mcp-registry/{entry_id}/":
        # The view answers 404 for an entry outside the caller's organization
        # before the body is read. Supply an entry of the caller's
        # organization; retain the exact unknown-field assertion.
        from agentcc.models.mcp_registry import AgentccMCPRegistryEntry

        entry = AgentccMCPRegistryEntry.objects.create(
            organization=workspace.organization,
            name="io.example/contract-probe",
            version="1",
            source=AgentccMCPRegistryEntry.Source.ORG,
        )
        url = path.replace("{entry_id}", str(entry.pk))
    if path.endswith("create-dataset-from-local-file/"):
        payload = {
            "file": SimpleUploadedFile("rows.csv", b"q,a\n1,2\n", "text/csv"),
            "new_dataset_name": "dsx-l2-probe",
            PROBE: "1",
        }
        response = getattr(auth_client, method)(url, payload, format="multipart")
    else:
        payload = {PROBE: 1}
        if path.endswith("/add_expression_column/"):
            # The view intentionally returns a generic schema-error sentence.
            # Supply every required field so only the unknown field can fail.
            payload["expr"] = "1"
            serializer = type(_request_serializer(path, method))(data=payload)
            assert serializer.is_valid() is False
            assert serializer.errors == {PROBE: ["Unknown field."]}
        if path == "/model-hub/datasets/{dataset_id}/access/" and method == "post":
            payload["request"] = "view"
        response = getattr(auth_client, method)(url, payload, format="json")
        if response.status_code == status.HTTP_415_UNSUPPORTED_MEDIA_TYPE:
            response = getattr(auth_client, method)(
                url, {PROBE: "1"}, format="multipart"
            )
    if response.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ):
        pytest.skip(
            f"{method} {path}: refused before the body ({response.status_code})"
        )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, (
        method,
        path,
        response.status_code,
    )
    if path.endswith("/add_expression_column/"):
        assert response.data == {
            "status": False,
            "result": "Invalid expression column request.",
        }
    elif path in (
        "/model-hub/datasets/{dataset_id}/access/",
        "/model-hub/workspaces/{workspace_id}/sharing-policy/",
    ):
        # Sharing's validation adapter preserves its sentence-only envelope.
        assert response.data == {
            "status": False,
            "error": "Unknown field.",
            "result": "Unknown field.",
        }
    else:
        text = json.dumps(response.data, default=str)
        assert PROBE in text and "Unknown field." in text, text


# ---------------------------------------------------------------- tenants


def _org_user(name):
    org = Organization.objects.create(name=name)
    user = User.objects.create_user(
        email=f"dsx-l2-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=name,
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    ws = Workspace.objects.create(
        name=f"{name} workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=ws,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return user, ws


def _client(user, ws):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return client


def _experiment(user, ws, *, state=StatusType.COMPLETED.value):
    ds = Dataset.objects.create(
        name=f"dsx-l2-{uuid.uuid4().hex[:6]}",
        organization=user.organization,
        workspace=ws,
        source=DatasetSourceChoices.BUILD.value,
    )
    col = Column.objects.create(
        name="out",
        dataset=ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
    )
    return ExperimentsTable.objects.create(
        name=f"dsx-l2-exp-{uuid.uuid4().hex[:6]}",
        dataset=ds,
        column=col,
        status=state,
    )


@pytest.fixture
def two_orgs(db):
    a_user, a_ws = _org_user("DSX L2 org A")
    b_user, b_ws = _org_user("DSX L2 org B")
    a = _client(a_user, a_ws)
    b = _client(b_user, b_ws)
    yield {"a_user": a_user, "a_ws": a_ws, "a": a, "b": b}
    a.stop_workspace_injection()
    b.stop_workspace_injection()


DELETE_URL = "/model-hub/experiments/v2/delete/"


@pytest.mark.django_db
def test_experiment_delete_is_delete_and_org_b_cannot_delete_org_a(two_orgs):
    exp = _experiment(two_orgs["a_user"], two_orgs["a_ws"])
    body = {"experiment_ids": [str(exp.id)]}

    # The UI used POST here: dev answers 405 and nothing is deleted.
    posted = two_orgs["a"].post(DELETE_URL, body, format="json")
    assert posted.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    exp.refresh_from_db()
    assert exp.deleted is False

    # Org B, with A's id, deletes nothing.
    other = two_orgs["b"].delete(DELETE_URL, body, format="json")
    assert other.status_code == status.HTTP_404_NOT_FOUND
    exp.refresh_from_db()
    assert exp.deleted is False

    # Org A's DELETE (what the UI now sends) deletes it.
    with patch("tfc.temporal.experiments.cancel_experiment_workflow"):
        mine = two_orgs["a"].delete(DELETE_URL, body, format="json")
    assert mine.status_code == status.HTTP_200_OK, mine.data
    exp.refresh_from_db()
    assert exp.deleted is True


@pytest.mark.django_db
def test_experiment_stop_takes_an_empty_body_and_is_org_scoped(two_orgs):
    exp = _experiment(
        two_orgs["a_user"], two_orgs["a_ws"], state=StatusType.RUNNING.value
    )
    url = f"/model-hub/experiments/v2/{exp.id}/stop/"

    # An unknown selected run is refused before anything stops.
    per_run = two_orgs["a"].post(url, {"run_ids": [str(uuid.uuid4())]}, format="json")
    assert per_run.status_code == status.HTTP_404_NOT_FOUND
    exp.refresh_from_db()
    assert exp.status == StatusType.RUNNING.value

    cancel = {"main_cancelled": True, "rerun_cancelled": 0}
    with patch(
        "tfc.temporal.experiments.cancel_all_experiment_workflows",
        return_value=cancel,
    ):
        # Org B cannot stop org A's experiment.
        other = two_orgs["b"].post(url, {}, format="json")
        assert other.status_code == status.HTTP_404_NOT_FOUND
        exp.refresh_from_db()
        assert exp.status == StatusType.RUNNING.value

        # Org A's `{}` (what the UI now sends) stops the whole experiment.
        mine = two_orgs["a"].post(url, {}, format="json")
    assert mine.status_code == status.HTTP_200_OK, mine.data
    exp.refresh_from_db()
    assert exp.status == StatusType.CANCELLED.value


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/model-hub/datasets/{dataset_id}/access/"),
        ("put", "/model-hub/datasets/{dataset_id}/access/"),
        ("post", "/model-hub/datasets/{dataset_id}/access/"),
        ("get", "/model-hub/datasets/{dataset_id}/best-of/"),
        ("post", "/model-hub/datasets/{dataset_id}/best-of/"),
        ("get", "/model-hub/datasets/{dataset_id}/derived-metrics/"),
        ("put", "/model-hub/datasets/{dataset_id}/derived-metrics/"),
        ("get", "/model-hub/datasets/{dataset_id}/result-columns/"),
        ("put", "/model-hub/datasets/{dataset_id}/result-columns/"),
        ("get", "/model-hub/datasets/{dataset_id}/result-columns/values/"),
        ("get", "/model-hub/datasets/{dataset_id}/task-compare/"),
        ("get", "/model-hub/datasets/{dataset_id}/task-compare/review/"),
        ("post", "/model-hub/datasets/{dataset_id}/task-compare/review/"),
        ("post", "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/"),
        ("get", "/model-hub/leaderboards/"),
        ("post", "/model-hub/leaderboards/"),
        ("get", "/model-hub/leaderboards/{leaderboard_id}/"),
        ("patch", "/model-hub/leaderboards/{leaderboard_id}/"),
        ("delete", "/model-hub/leaderboards/{leaderboard_id}/"),
        ("get", "/model-hub/r4/runs/{run_id}/paths/"),
        ("get", "/model-hub/results/match/"),
        ("get", "/model-hub/workspaces/{workspace_id}/sharing-policy/"),
        ("put", "/model-hub/workspaces/{workspace_id}/sharing-policy/"),
    ],
)
def test_error_responses_match_the_view_contract(method, path):
    handler = _handler(_resolve(path), method)
    declared = handler._swagger_auto_schema["responses"]
    codes = (400, 403, 404, 409, 500)
    expected = {
        str(code): {
            "$ref": "#/definitions/"
            + declared[code].__name__.removesuffix("Serializer"),
        }
        for code in codes
    }
    responses = SWAGGER_DOC["paths"][path][method]["responses"]
    assert {
        str(code): responses.get(str(code), {}).get("schema") for code in codes
    } == expected


def test_version_changes_has_a_concrete_response_contract():
    path = "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/"
    handler = _handler(_resolve(path), "get")
    serializer = handler._swagger_auto_schema["responses"][200]
    assert serializer.__name__ == "DatasetVersionChangesResponseSerializer"
    assert set(serializer().fields["result"].fields) == {
        "from",
        "to",
        "counts",
        "rows",
        "status_rows",
        "split_defs",
        "emptied_by_type_change",
        "has_more",
    }
    assert SWAGGER_DOC["paths"][path]["get"]["responses"]["200"]["schema"] == {
        "$ref": "#/definitions/DatasetVersionChangesResponse",
    }
