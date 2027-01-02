"""File evidence at the runtime, picker and Observe limits on real ClickHouse."""

from uuid import uuid4

import pytest

from model_hub.serializers.skills_hub_runtime import RuntimeUsageQuery
from model_hub.services.skills_hub import runtime_api, runtime_reads
from model_hub.services.skills_hub.runtime_files import MAX_INDEX_FILES
from model_hub.tests.skills_hub import test_runtime_api_http as runtime_fixtures
from model_hub.tests.skills_hub import test_runtime_files_http as file_fixtures
from model_hub.tests.skills_hub.test_runtime_api_http import get, load, params
from model_hub.tests.skills_hub.test_runtime_usage import builder, execute
from tracer.services.clickhouse.query_builders.filters import (
    resolve_skill_file_keys,
    skill_file_cohort_labels,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.tests.test_skill_filters import insert_rows, matching_traces, skill
from tracer.utils.skill_files_read import DROPPED_COUNT_KEY, MAX_ENTRIES, ORDINAL_KEY

pytestmark = [pytest.mark.django_db, pytest.mark.integration]
live_service = runtime_fixtures.live_service
project = runtime_fixtures.project
runtime_ch = runtime_fixtures.runtime_ch
picker_query = file_fixtures.picker_query


def path(number, ordinal):
    return f"references/v{number}/{ordinal:03d}.md" if ordinal else "SKILL.md"


@pytest.fixture
def publish_versions(hub_skill, publish_skill, make_skill_files):
    def publish(count, size):
        versions = []
        for number in range(1, count + 1):
            files = make_skill_files(
                hub_skill.name,
                body=f"Instructions for version {number}.",
                extra=[
                    {"path": path(number, i), "content": "Reference notes.\n"}
                    for i in range(size - 1, 0, -1)
                ],
            )
            versions.append(publish_skill(hub_skill, files=files).version)
        return versions

    return publish


def file_load(project, version, ordinals, **changes):
    row = load(project, version, **changes)
    row["span_attributes"][ORDINAL_KEY] = list(ordinals)
    return row


@pytest.fixture
def file_usage(user, organization, workspace, hub_skill, live_service):
    def read(**changes):
        query = params(hub_skill, group_by="file", **changes)
        return get(user, organization, workspace, query)

    return read


@pytest.fixture
def picker(user, organization, workspace, picker_query, live_service, monkeypatch):
    # The picker imports its own service; use the same isolated database as usage.
    monkeypatch.setattr(
        runtime_reads, "V2AnalyticsQueryService", runtime_api.V2AnalyticsQueryService
    )

    def read(**changes):
        query = {**picker_query, **changes}
        return get(user, organization, workspace, query, route="filter-values")

    return read


def page(response):
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["truncated"] is False
    return result


def two_pages(read, field, **query):
    first = page(read(limit=100, **query))
    assert first["next_cursor"]
    second = page(read(limit=100, cursor=first["next_cursor"], **query))
    assert second["next_cursor"] is None
    assert len(first[field]) == len(second[field]) == 100
    return first[field] + second[field]


def assert_too_large(response):
    assert response.status_code == 503, response.data
    assert response.data["code"] == "runtime_read_too_large"
    assert "Choose a version to narrow this read." in str(response.data)


# The read must finish inside its 3 s deadline at the limit; run it alone.
@pytest.mark.exclusive
def test_file_usage_counts_batches_before_deduplication(
    publish_versions, project, live_service, file_usage
):
    [version] = publish_versions(1, MAX_ENTRIES)
    traces = [str(uuid4()) for _ in range(64)]
    assert 4096 * MAX_ENTRIES == runtime_api.FILE_ENTRY_LIMIT == 131_072

    def batch(i):
        row = file_load(
            project,
            version,
            range(MAX_ENTRIES),
            trace=traces[i % len(traces)],
            id=f"{i + 1:08x}",
        )
        # Count every physical batch even though each file gets one vote per load.
        row["span_attributes"][DROPPED_COUNT_KEY] = 1
        return row

    insert_rows(live_service, (batch(i) for i in range(4096)))
    result = page(file_usage())
    assert result["next_cursor"] is None
    assert result["summary"]["loads"] == result["summary"]["traces"] == len(traces)
    assert result["summary"]["files_read"] == {
        "loads_with_evidence": len(traces),
        "unmanaged_reads": 0,
        "dropped_reads": 4096,
        "unmatched_entries": 0,
        "malformed_loads": 0,
    }
    assert sorted(
        (row["file"]["ordinal"], row["loads"], row["traces"]) for row in result["rows"]
    ) == [(i, len(traces), len(traces)) for i in range(MAX_ENTRIES)]

    insert_rows(live_service, [file_load(project, version, [0], trace=traces[0])])
    assert_too_large(file_usage())


def test_file_picker_resolves_full_index_and_rejects_one_extra_pair(
    hub_skill, publish_versions, project, live_service, picker
):
    versions = publish_versions(100, 200)
    insert_rows(
        live_service,
        (
            file_load(project, version, range(start, min(start + MAX_ENTRIES, 200)))
            for version in versions
            for start in range(0, 200, MAX_ENTRIES)
        ),
    )
    statement = builder(str(project.pk)).build_observed_files(
        verified_identities=[(str(v.skill_id), str(v.pk), v.digest) for v in versions],
        limit=MAX_INDEX_FILES,
    )
    pairs = execute(live_service, statement)
    keys = {f"{row['value']}:{row['ordinal']}" for row in pairs}
    assert len(keys) == len(pairs) == 20_000
    assert skill_file_cohort_labels([str(project.pk)], keys) == {
        f"{v.pk}:{i}": f"{hub_skill.name} v{v.number} / {path(v.number, i)}"
        for v in versions
        for i in range(200)
    }

    # Search after mapping: ordinals 99 and 199 of every version span two pages.
    values = two_pages(picker, "values", q="99.md")
    assert [(item["value"], item["label"]) for item in values] == [
        (f"{v.pk}:{i}", path(v.number, i))
        for v in reversed(versions)
        for i in (99, 199)
    ]

    # One more observed pair, not another published file or loaded version.
    insert_rows(live_service, [file_load(project, versions[0], [200])])
    assert_too_large(picker(q="99.md"))


def test_file_picker_limits_loaded_versions_not_catalogue_size(
    publish_versions, project, live_service, picker
):
    versions = publish_versions(101, 1)
    insert_rows(live_service, (file_load(project, v, [0]) for v in versions[:-1]))
    result = page(picker())
    assert result["next_cursor"] is None
    assert [item["value"] for item in result["values"]] == [
        f"{v.pk}:0" for v in reversed(versions[:-1])
    ]
    insert_rows(live_service, [file_load(project, versions[-1], [0])])
    assert_too_large(picker())


def test_usage_and_filter_bound_the_complete_index_for_sparse_reads(
    hub_skill, publish_skill, publish_versions, project, live_service, file_usage
):
    versions = publish_versions(100, 200)
    extra = publish_skill(hub_skill).version
    insert_rows(live_service, (file_load(project, v, [0, 199]) for v in versions))

    assert RuntimeUsageQuery().fields["limit"].max_value == 100
    response = file_usage(limit=101)
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_runtime_query"

    rows = two_pages(file_usage, "rows")
    actual = [
        (row["version_id"], row["file"]["ordinal"], row["file"]["path"]) for row in rows
    ]
    assert actual == sorted(
        (str(v.pk), i, path(v.number, i)) for v in versions for i in (0, 199)
    )
    projects = [str(project.pk)]
    values = [f"{v.pk}:199" for v in versions]
    assert len(resolve_skill_file_keys(values, projects)) == 100

    # Usage has no picker version cap; only the 20,001st indexed path is excess.
    insert_rows(live_service, [file_load(project, extra, [0])])
    assert_too_large(file_usage())
    with pytest.raises(UnsupportedFilterShapeError, match="Choose fewer skill files"):
        resolve_skill_file_keys([*values, f"{extra.pk}:0"], projects)


def test_observe_file_filter_accepts_512_keys_and_rejects_513(
    publish_versions, project, live_service
):
    versions = publish_versions(3, 171)
    values = [f"{v.pk}:{i}" for v in versions for i in range(171)]
    rows = [file_load(project, v, [i]) for v in versions for i in range(171)]
    insert_rows(live_service, rows)
    selected = [skill("file", values[:512], "in")]
    assert matching_traces(live_service, str(project.pk), selected) == {
        row["trace_id"] for row in rows[:512]
    }
    with pytest.raises(UnsupportedFilterShapeError, match="Choose fewer skill files"):
        matching_traces(live_service, str(project.pk), [skill("file", values, "in")])
