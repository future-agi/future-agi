"""Runtime API file breakdown and file picker: names come only from stored versions.

ClickHouse is replaced by a recorder so each test pins the statements sent and
the rows mapped. Live SQL behaviour is covered in tracer's
test_skill_file_filters.
"""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.services.skills_hub import runtime_api, runtime_files, runtime_reads
from model_hub.services.skills_hub.runtime_files import version_file_index
from model_hub.tests.skills_hub.test_runtime_usage import END, START
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

EXTRA = {
    "B.md": "Upper-case first in code-point order.\n",
    "a.md": "Lower-case after every upper-case letter.\n",
    "references/api.md": "Reference notes.\n",
}
# Values an emitter might send that must never reach a response.
FOREIGN_SHA = "f" * 64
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


@pytest.fixture
def files(version):
    """(path, sha256) by ordinal, as the server maps them."""
    return version_file_index([version])[str(version.pk)]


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


def load_row(project, version, *, ordinals=(), hashes=(), **changes):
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
        "files_read_sha256": list(hashes),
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
        if "AS skill_version_ids" in sql:
            kind = "spans"
            rows = [root_span(load) for load in state.loads]
        elif "AS error_type" in sql:
            kind, rows = "failed", []
        elif "NOT IN (SELECT identity.1" in sql:
            kind, rows = "mismatch", []
        else:
            kind, rows = "loads", state.loads
        state.statements.append((kind, sql))
        return [dict(row) for row in rows]

    class Unused:
        def execute_ch_query(self, *args, **kwargs):
            pytest.fail("runtime reads go through read_runtime_statement")

    monkeypatch.setattr(runtime_api, "read_runtime_statement", read)
    monkeypatch.setattr(runtime_api, "V2AnalyticsQueryService", Unused)
    monkeypatch.setattr(
        runtime_api.runtime_cohorts,
        "cohort_filter",
        lambda project, trace_ids, latency_window=None: {"cohort": len(trace_ids)},
    )
    return state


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


def test_other_groupings_never_read_files(
    user, organization, workspace, hub_skill, version, files, project, ch
):
    ch.loads = [load_row(project, version, ordinals=[0], hashes=[files[0][1]])]
    response = get(user, organization, workspace, usage_query(hub_skill))
    assert response.status_code == 200, response.data
    assert all("files_read" not in sql for _, sql in ch.statements)
    assert "files_read" not in response.data["result"]["summary"]
    assert all("file" not in row for row in response.data["result"]["rows"])


def test_rows_name_published_files_and_count_the_rest(
    user, organization, workspace, hub_skill, version, files, project, ch
):
    b_md, skill_md, a_md = files[0][1], files[1][1], files[2][1]
    ch.loads = [
        # Two files read, one twice; one entry with a foreign hash.
        load_row(
            project,
            version,
            ordinals=[2, 0, 2, 1],
            hashes=[a_md, b_md, a_md, FOREIGN_SHA],
            files_read_unmanaged=2.0,
        ),
        load_row(project, version, ordinals=[2], hashes=[a_md], files_read_dropped=3),
        # Unequal arrays map nothing.
        load_row(project, version, ordinals=[0, 1], hashes=[b_md]),
        load_row(project, version),
    ]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    rows = {row["file"]["path"]: row for row in result["rows"]}
    assert set(rows) == {"a.md", "B.md"}
    assert rows["a.md"]["file"] == {"ordinal": 2, "path": "a.md"}
    assert (rows["a.md"]["loads"], rows["a.md"]["traces"]) == (2, 2)
    assert (rows["B.md"]["loads"], rows["B.md"]["traces"]) == (1, 1)
    assert rows["B.md"]["version_id"] == str(version.pk)
    assert rows["B.md"]["version"] == version.number
    assert result["summary"]["files_read"] == {
        "loads_with_evidence": 3,
        "unmanaged_reads": 2,
        "dropped_reads": 3,
        "unmatched_entries": 1,
        "malformed_loads": 1,
    }
    # Only the loads statement reads per-file evidence.
    [loads] = statements(ch, "loads")
    assert "AS files_read_ordinals" in loads
    for kind in ("failed", "mismatch", "spans"):
        assert all("files_read" not in sql for sql in statements(ch, kind))
    body = json.dumps(response.data, default=str)
    assert FOREIGN_SHA not in body
    assert skill_md not in body and b_md not in body and a_md not in body
    assert "SKILL.md" not in body  # read only by an unmatched entry


def test_a_hash_from_another_version_is_not_mapped(
    user,
    organization,
    workspace,
    hub_skill,
    version,
    files,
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
            extra=[{"path": "B.md", "content": "Changed.\n"}],
        ),
    ).version
    newer_files = version_file_index([newer])[str(newer.pk)]
    assert newer_files[0][0] == "B.md" and newer_files[0][1] != files[0][1]
    # The older version's hash at the same ordinal of the newer version.
    ch.loads = [load_row(project, newer, ordinals=[0], hashes=[files[0][1]])]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["rows"] == []
    assert result["summary"]["files_read"]["unmatched_entries"] == 1


def test_emitter_strings_are_never_echoed(
    user, organization, workspace, hub_skill, version, project, ch
):
    ch.loads = [
        load_row(
            project,
            version,
            ordinals=[-1, 0],
            hashes=["", PRIVATE_PATH],
            files_read_unmanaged=PRIVATE_PATH,
        )
    ]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 200, response.data
    assert PRIVATE_PATH not in json.dumps(response.data, default=str)
    assert response.data["result"]["summary"]["files_read"]["unmatched_entries"] == 2


@pytest.mark.parametrize("limit", ["index", "entries"])
def test_oversized_file_reads_fail_closed(
    user,
    organization,
    workspace,
    hub_skill,
    version,
    files,
    project,
    ch,
    monkeypatch,
    limit,
):
    if limit == "index":
        monkeypatch.setattr(runtime_files, "MAX_INDEX_FILES", version.file_count - 1)
    else:
        monkeypatch.setattr(runtime_api, "FILE_ENTRY_LIMIT", 1)
    ch.loads = [
        load_row(project, version, ordinals=[0, 2], hashes=[files[0][1], files[2][1]])
    ]
    response = file_usage(user, organization, workspace, hub_skill)
    assert response.status_code == 503, response.data
    assert response.data["code"] == "runtime_read_too_large"
    assert "Choose a version to narrow this read." in str(response.data)


def test_file_cursor_is_bound_to_the_grouping(
    user, organization, workspace, hub_skill, version, files, project, ch
):
    ch.loads = [
        load_row(project, version, ordinals=[0, 2], hashes=[files[0][1], files[2][1]])
    ]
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
        def execute_ch_query(self, sql, params, **kwargs):
            sent.append((sql, params))
            data = rows(params) if callable(rows) else rows
            return SimpleNamespace(row_count=len(data), data=data)

    monkeypatch.setattr(runtime_reads, "V2AnalyticsQueryService", Service)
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
        "V2AnalyticsQueryService",
        lambda: pytest.fail("invalid read reached CH"),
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
        "V2AnalyticsQueryService",
        lambda: pytest.fail("foreign read reached CH"),
    )
    query = {**picker_query, "skill_id": str(uuid4())}
    response = get(user, organization, workspace, query, route="filter-values")
    assert response.status_code == 404


def test_file_picker_lists_published_names_without_sending_paths(
    user, organization, workspace, picker_query, hub_skill, version, monkeypatch
):
    sent = picker_service(monkeypatch, [{"value": str(version.pk)}])
    response = get(user, organization, workspace, picker_query, route="filter-values")
    assert response.status_code == 200, response.data
    values = response.data["result"]["values"]
    assert [value["label"] for value in values] == [
        "B.md",
        "SKILL.md",
        "a.md",
        "references/api.md",
    ]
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
    assert params["verified_identities"] == (
        (str(hub_skill.pk), str(version.pk), version.digest),
    )


def test_file_picker_searches_paths_and_pages(
    user, organization, workspace, picker_query, version, monkeypatch
):
    sent = picker_service(monkeypatch, [{"value": str(version.pk)}])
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
    # The search text never reaches ClickHouse.
    assert all(params["search"] == "" for _, params in sent)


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
    picker_service(monkeypatch, [{"value": str(version.pk)}, {"value": str(newer.pk)}])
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
