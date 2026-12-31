"""Runtime API file breakdown and file picker: names come only from stored versions.

TrajectDB is replaced by a recorder so each test pins the statements sent and
the rows mapped. Live SQL behaviour is covered in tracer's
test_skill_file_filters.
"""

import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.services.skills_hub import runtime_api, runtime_files, runtime_reads
from model_hub.tests.skills_hub.test_runtime_usage import END, START
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

EXTRA = {
    "B.md": "Upper-case first in code-point order.\n",
    "a.md": "Lower-case after every upper-case letter.\n",
    "references/api.md": "Reference notes.\n",
}
PRIVATE_PATH = "/Users/alice/acme/skills/help-desk/SKILL.md"


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Runtime files",
        trace_type="observe",
        model_type="GenerativeLLM",
    )


@pytest.fixture
def version(hub_skill, publish_skill, make_skill_files):
    files = make_skill_files(
        hub_skill.name,
        extra=[{"path": path, "content": content} for path, content in EXTRA.items()],
    )
    return publish_skill(hub_skill, files=files).version


def get(user, organization, workspace, query, route="usage"):
    url = f"/model-hub/skills/{route}/"
    request = APIRequestFactory().get(url, query)
    force_authenticate(request, user=user)
    request.organization, request.workspace = organization, workspace
    return resolve(url).func(request)


def usage_query(skill, **changes):
    return {
        "resource_id": str(skill.pk),
        "from": START.isoformat(),
        "to": END.isoformat(),
        **changes,
    }


def file_usage(user, organization, workspace, skill):
    return get(user, organization, workspace, usage_query(skill, group_by="file"))


def load_row(project, version, *, ordinals=(), **changes):
    trace = str(uuid4())
    return {
        "project_id": str(project.pk),
        "trace_id": trace,
        "span_id": uuid4().hex[:16],
        "start_time": START,
        "skill_id": str(version.skill_id),
        "skill_version_id": str(version.pk),
        "skill_name": version.skill.name,
        "skill_version": version.number,
        "skill_digest": version.digest,
        "requested_label": "",
        "requested_version": 0,
        "load_via": "sdk.read_file",
        "evidence": "agent_read",
        "cached": 0,
        "root_file": 1,
        "status": "OK",
        "service_name": "support",
        "agent_name": "worker",
        "context_id": "",
        "context_version_id": "",
        "via_context_version_id": "",
        "binding_id": "",
        "files_read_ordinals": list(ordinals),
        "files_read_unmanaged": 0.0,
        "files_read_dropped": 0.0,
        **changes,
    }


def root_span(load):
    return {
        "project_id": load["project_id"],
        "trace_id": load["trace_id"],
        "id": "root",
        "parent_span_id": "",
        "status": "OK",
        "latency_ms": 10,
        "cost": 0.1,
        "total_tokens": 1,
        "skill_version_ids": [load["skill_version_id"]],
        "start_time": START,
        "context_version_id": "",
    }


@pytest.fixture
def ch(monkeypatch):
    """Record each runtime statement and answer it from ``ch.loads``."""
    state = SimpleNamespace(loads=[], statements=[])

    def read(session, statement, *, max_rows=None):
        sql = " ".join(statement[0].split())
        # Every load statement reads the same inner relation; what it returns
        # is in its own column list.
        if "AS skill_version_ids" in sql:
            kind = "spans"
            rows = [root_span(load) for load in state.loads]
        elif "error_type" in returned(sql):
            kind, rows = "failed", []
        elif "identity_key NOT IN {verified:Array(String)}" in sql:
            kind, rows = "mismatch", []
        else:
            kind, rows = "loads", state.loads
        state.statements.append((kind, sql))
        return [dict(row) for row in rows]

    class Unused:
        def execute(self, *args, **kwargs):
            pytest.fail("runtime reads go through read_runtime_statement")

    monkeypatch.setattr(runtime_api, "read_runtime_statement", read)
    monkeypatch.setattr(runtime_api, "TrajectDbQueryService", Unused)
    monkeypatch.setattr(
        runtime_api.runtime_cohorts,
        "cohort_filter",
        lambda project, trace_ids, latency_window=None: {"cohort": len(trace_ids)},
    )
    return state


def returned(sql):
    """The columns a statement returns, without the relation it reads."""
    return sql.split(" FROM ", 1)[0]


def statements(ch, kind):
    return [sql for found, sql in ch.statements if found == kind]


@pytest.mark.parametrize(
    "changes",
    [
        {"resource_id": None},
        {"kind": "agent_context"},
    ],
)
def test_file_breakdown_needs_one_skill_before_any_read(
    user, organization, workspace, hub_skill, ch, changes
):
    query = usage_query(hub_skill, group_by="file", **changes)
    query = {key: value for key, value in query.items() if value is not None}
    response = get(user, organization, workspace, query)
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_runtime_query"
    assert ch.statements == []


def test_other_groupings_do_not_project_file_evidence(
    user, organization, workspace, hub_skill, version, project, ch
):
    ch.loads = [load_row(project, version, ordinals=[0])]
    response = get(user, organization, workspace, usage_query(hub_skill))
    assert response.status_code == 200, response.data
    assert all("files_read" not in returned(sql) for _, sql in ch.statements)
    assert "files_read" not in response.data["result"]["summary"]
    assert all("file" not in row for row in response.data["result"]["rows"])


def test_rows_name_published_files_and_count_the_rest(
    user, organization, workspace, hub_skill, version, project, ch
):
    first = load_row(project, version, ordinals=[2, 2, 99], span_id="a", cached=1)
    ch.loads = [
        first,
        {
            **first,
            "span_id": "b",
            "start_time": START + timedelta(minutes=1),
            "cached": 0,
            "files_read_ordinals": [0, 2, 99],
        },
        {**first, "span_id": "c", "cached": 0, "evidence": "delivered"},
        load_row(project, version, files_read_unmanaged=2.0, files_read_dropped=3),
        load_row(project, version, ordinals=list(range(33))),
    ]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    rows = {row["file"]["path"]: row for row in result["rows"]}
    assert set(rows) == {"a.md", "B.md"}
    assert rows["a.md"]["file"] == {"ordinal": 2, "path": "a.md"}
    assert (rows["a.md"]["loads"], rows["a.md"]["traces"]) == (2, 1)
    assert rows["a.md"]["cached_share"] == 0.5
    assert result["summary"]["loads"] == 3
    assert result["summary"]["traces"] == 2
    assert result["summary"]["cached_share"] == pytest.approx(1 / 3)
    assert (rows["B.md"]["loads"], rows["B.md"]["traces"]) == (1, 1)
    assert rows["B.md"]["last_seen"] == rows["B.md"]["first_seen"]
    assert rows["B.md"]["first_seen"] > rows["a.md"]["first_seen"]
    assert rows["B.md"]["last_seen"] == rows["a.md"]["last_seen"]
    assert rows["B.md"]["cached_share"] == 1
    assert rows["B.md"]["version_id"] == str(version.pk)
    assert rows["B.md"]["version"] == version.number
    assert result["summary"]["files_read"] == {
        "loads_with_evidence": 3,
        "unmanaged_reads": 2,
        "dropped_reads": 3,
        "unmatched_entries": 2,
        "malformed_loads": 1,
    }
    # Only the loads statement reads per-file evidence.
    [loads] = statements(ch, "loads")
    assert "files_read_dropped" in returned(loads)
    for kind in ("failed", "mismatch", "spans"):
        assert statements(ch, kind)
        assert all("files_read" not in returned(sql) for sql in statements(ch, kind))


def test_unmanaged_only_trace_has_no_load_or_file_row(
    user, organization, workspace, hub_skill, version, project, ch
):
    ch.loads = [load_row(project, version, files_read_unmanaged=5)]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["rows"] == []
    summary = result["summary"]
    assert summary["loads"] == summary["traces"] == 0
    assert summary["cached_share"] is None
    assert summary["files_read"]["unmanaged_reads"] == 5
    assert summary["files_read"]["loads_with_evidence"] == 0
    assert not statements(ch, "spans")


def test_same_ordinal_in_two_versions_resolves_independently(
    user,
    organization,
    workspace,
    hub_skill,
    version,
    project,
    publish_skill,
    make_skill_files,
    ch,
):
    newer = publish_skill(
        hub_skill,
        files=make_skill_files(
            hub_skill.name,
            body="Different instructions.",
            extra=[{"path": "A.md", "content": "Changed.\n"}],
        ),
    ).version
    older = load_row(project, version, ordinals=[0])
    ch.loads = [
        older,
        load_row(project, newer, ordinals=[0], trace_id=older["trace_id"]),
    ]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert {(row["version_id"], row["file"]["path"]) for row in result["rows"]} == {
        (str(version.pk), "B.md"),
        (str(newer.pk), "A.md"),
    }
    assert result["summary"]["loads"] == 2


def test_emitter_strings_are_never_echoed(
    user, organization, workspace, hub_skill, version, project, ch
):
    ch.loads = [
        load_row(
            project,
            version,
            ordinals=[0, PRIVATE_PATH],
            files_read_unmanaged=PRIVATE_PATH,
        )
    ]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    assert PRIVATE_PATH not in json.dumps(response.data, default=str)
    assert response.data["result"]["rows"] == []
    assert response.data["result"]["summary"]["files_read"]["malformed_loads"] == 1


@pytest.mark.parametrize("limit", ["index", "entries"])
def test_oversized_file_reads_fail_closed(
    user,
    organization,
    workspace,
    hub_skill,
    version,
    project,
    ch,
    monkeypatch,
    limit,
):
    if limit == "index":
        monkeypatch.setattr(runtime_files, "MAX_INDEX_FILES", version.file_count - 1)
    else:
        monkeypatch.setattr(runtime_api, "FILE_ENTRY_LIMIT", 1)
    ch.loads = [load_row(project, version, ordinals=[0, 2])]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 503, response.data
    assert response.data["code"] == "runtime_read_too_large"
    assert "Choose a version to narrow this read." in str(response.data)


def test_file_cursor_is_bound_to_the_grouping(
    user, organization, workspace, hub_skill, version, project, ch
):
    ch.loads = [load_row(project, version, ordinals=[0, 2])]
    query = usage_query(hub_skill, group_by="file", limit=1)
    first = get(user, organization, workspace, query).data["result"]
    assert len(first["rows"]) == 1 and first["next_cursor"]
    second = get(
        user, organization, workspace, {**query, "cursor": first["next_cursor"]}
    ).data["result"]
    assert {first["rows"][0]["file"]["path"], second["rows"][0]["file"]["path"]} == {
        "B.md",
        "a.md",
    }
    assert second["next_cursor"] is None
    moved = {**query, "group_by": "version", "cursor": first["next_cursor"]}
    response = get(user, organization, workspace, moved)
    assert response.status_code == 400, response.data


# File picker (filter values for skill.file).


@pytest.fixture
def picker_query(project, hub_skill):
    return {
        "project_id": str(project.pk),
        "field": "skill.file",
        "skill_id": str(hub_skill.pk),
        "from": START.isoformat(),
        "to": END.isoformat(),
    }


def picker_service(monkeypatch, rows):
    sent = []

    class Service:
        def execute(self, sql, params, **kwargs):
            sent.append((sql, params))
            return SimpleNamespace(as_dicts=lambda: [dict(row) for row in rows])

    monkeypatch.setattr(runtime_reads, "TrajectDbQueryService", Service)
    return sent


@pytest.mark.parametrize(
    "changes",
    [{"skill_id": None}, {"load_result": "failed"}],
)
def test_file_picker_needs_a_skill_and_loaded_results(
    user, organization, workspace, picker_query, monkeypatch, changes
):
    monkeypatch.setattr(
        runtime_reads,
        "TrajectDbQueryService",
        lambda: pytest.fail("invalid read reached TrajectDB"),
    )
    query = {**picker_query, **changes}
    query = {key: value for key, value in query.items() if value is not None}
    response = get(user, organization, workspace, query, route="filter-values")
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_runtime_query"


def test_file_picker_denies_a_foreign_skill(
    user, organization, workspace, picker_query, monkeypatch
):
    monkeypatch.setattr(
        runtime_reads,
        "TrajectDbQueryService",
        lambda: pytest.fail("foreign read reached TrajectDB"),
    )
    query = {**picker_query, "skill_id": str(uuid4())}
    response = get(user, organization, workspace, query, route="filter-values")
    assert response.status_code == 404


def test_file_picker_does_not_read_an_unscoped_project(hub_skill):
    project = SimpleNamespace(
        workspace_id=None, organization_id=hub_skill.organization_id
    )
    result = runtime_reads.file_filter_values(
        project=project, resource=hub_skill, query={}, identity="", after=None
    )
    assert result == {"values": [], "next_cursor": None, "truncated": False}


def test_file_picker_lists_published_names_without_sending_paths(
    user, organization, workspace, picker_query, hub_skill, version, monkeypatch
):
    sent = picker_service(monkeypatch, [{"value": str(version.pk), "ordinal": 0}])
    response = get(user, organization, workspace, picker_query, route="filter-values")
    assert response.status_code == 200, response.data
    values = response.data["result"]["values"]
    assert [value["label"] for value in values] == ["B.md"]
    assert values[0] == {
        "value": f"{version.pk}:0",
        "label": "B.md",
        "version_id": str(version.pk),
        "version": version.number,
        "skill_name": hub_skill.name,
    }
    [(sql, params)] = sent
    wire = sql + json.dumps(params, default=str)
    for path in [*EXTRA, "SKILL.md"]:
        assert path not in wire
    assert "arrayJoin(files_read_ordinals)" in sql
    assert params["verified"] == [
        "\n".join([str(hub_skill.pk), str(version.pk), version.digest])
    ]


def test_file_picker_searches_paths_and_pages(
    user, organization, workspace, picker_query, version, monkeypatch
):
    sent = picker_service(
        monkeypatch, [{"value": str(version.pk), "ordinal": i} for i in range(4)]
    )
    query = {**picker_query, "q": "MD", "limit": 2}
    first = get(user, organization, workspace, query, route="filter-values")
    assert first.status_code == 200, first.data
    page = first.data["result"]
    assert [value["label"] for value in page["values"]] == ["B.md", "SKILL.md"]
    second = get(
        user,
        organization,
        workspace,
        {**query, "cursor": page["next_cursor"]},
        route="filter-values",
    ).data["result"]
    assert [value["label"] for value in second["values"]] == [
        "a.md",
        "references/api.md",
    ]
    assert second["next_cursor"] is None
    query = {**picker_query, "q": "API"}
    searched = get(user, organization, workspace, query, route="filter-values")
    searched = searched.data["result"]
    assert [value["label"] for value in searched["values"]] == ["references/api.md"]
    # The search text never reaches TrajectDB.
    assert all("search" not in params for _, params in sent)
    assert not any("API" in str(value) for _, params in sent for value in params.values())


def test_file_picker_rejects_a_foreign_version_from_telemetry(
    user, organization, workspace, picker_query, version, monkeypatch
):
    picker_service(monkeypatch, [{"value": str(uuid4())}])
    response = get(user, organization, workspace, picker_query, route="filter-values")
    assert response.status_code == 503
    assert response.data["code"] == "runtime_scope_mismatch"


def test_file_picker_bounds_loaded_versions(
    user, organization, workspace, picker_query, version, monkeypatch
):
    monkeypatch.setattr(runtime_reads, "FILE_PICKER_VERSION_LIMIT", 1)
    picker_service(monkeypatch, [{"value": str(version.pk)}, {"value": str(uuid4())}])
    response = get(user, organization, workspace, picker_query, route="filter-values")
    assert response.status_code == 503
    assert response.data["code"] == "runtime_read_too_large"


def test_file_picker_newest_version_first(
    user,
    organization,
    workspace,
    picker_query,
    hub_skill,
    version,
    publish_skill,
    make_skill_files,
    monkeypatch,
):
    newer = publish_skill(
        hub_skill, files=make_skill_files(hub_skill.name, body="Newer.")
    ).version
    picker_service(
        monkeypatch,
        [{"value": str(version.pk), "ordinal": i} for i in range(4)]
        + [{"value": str(newer.pk), "ordinal": 0}],
    )
    response = get(user, organization, workspace, picker_query, route="filter-values")
    values = response.data["result"]["values"]
    assert values[0] == {
        "value": f"{newer.pk}:0",
        "label": "SKILL.md",
        "version_id": str(newer.pk),
        "version": newer.number,
        "skill_name": hub_skill.name,
    }
    assert [value["version"] for value in values[1:]] == [version.number] * 4
