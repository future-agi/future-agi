"""Published file ordinal mapping, workspace isolation and bounds."""

from collections import defaultdict
from types import SimpleNamespace

import pytest

from model_hub.services.skills_hub import runtime_api
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.runtime_files import (
    LoadFiles,
    map_load_files,
    version_file_index,
)
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.filters import (
    resolve_skill_file_keys,
    skill_file_cohort_labels,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)

VERSION = "11111111-1111-4111-8111-111111111111"
INDEX = {VERSION: ("B.md", "SKILL.md", "a.md")}
# Case and a non-BMP character distinguish this from locale and UTF-16 order.
PATHS = ["B.md", "SKILL.md", "a.md", "references/api.md", "z/～.md", "z/\U0001f600.md"]


def load(ordinals, version=VERSION, **counts):
    return {"skill_version_id": version, "files_read_ordinals": ordinals, **counts}


def test_ordinals_map_in_first_read_order_and_repeat_reads_count_once():
    assert map_load_files(load([2, 0, 2, 5]), INDEX) == LoadFiles(
        ordinals=(2, 0), unmatched=1
    )


@pytest.mark.parametrize(
    "row",
    [
        load([0], version="unknown"),
        load([0] * 33),
        load([True]),
        load([-1]),
        load(["path"]),
    ],
)
def test_missing_version_or_malformed_batch_maps_nothing(row):
    assert map_load_files(row, INDEX) == LoadFiles(malformed=True)


@pytest.mark.parametrize(
    "value,expected",
    [(3.0, 3), (1.5, 0), (float("inf"), 0), (True, 0), ("2", 0), (-1, 0), (2**31, 0)],
)
def test_counts_are_bounded_whole_numbers(value, expected):
    assert map_load_files(load([], files_read_unmanaged=value), INDEX) == LoadFiles(
        unmanaged=expected
    )


def test_batch_limit_is_not_a_logical_load_limit(monkeypatch):
    first = {
        **load(list(range(32))),
        "project_id": "project",
        "trace_id": "trace",
        "span_id": "a",
        "start_time": 1,
        "evidence": "agent_read",
        "root_file": False,
    }
    second = {
        **first,
        "span_id": "b",
        "root_file": True,
        "files_read_ordinals": [31, 32],
        "start_time": 2,
    }
    facts = SimpleNamespace(
        loads=[second, first],
        versions={VERSION: object()},
        unmanaged_only_reads=0,
        unmanaged_only_dropped=0,
    )
    paths = tuple(f"{i:02d}.md" for i in range(33))
    monkeypatch.setattr(runtime_api, "version_file_index", lambda _: {VERSION: paths})
    groups = defaultdict(list)
    _, summary, times = runtime_api.file_groups(facts, groups)
    assert times[VERSION, 0]["project"] == (1, 1)
    assert times[VERSION, 31]["project"] == (1, 2)
    assert times[VERSION, 32]["project"] == (2, 2)
    assert summary["loads_with_evidence"] == 1
    assert len(groups) == 33
    for (row,) in groups.values():
        assert row["span_id"] == "a" and row["root_file"]


@pytest.fixture
def version(hub_skill, publish_skill, make_skill_files):
    files = make_skill_files(
        hub_skill.name,
        extra=[
            {"path": p, "content": "Notes.\n"}
            for p in reversed(PATHS)
            if p != "SKILL.md"
        ],
    )
    return publish_skill(hub_skill, files=files).version


@pytest.mark.django_db
def test_index_is_complete_and_in_code_point_order(version):
    assert version_file_index([version]) == {str(version.pk): tuple(PATHS)}
    with pytest.raises(SkillsHubError, match="Choose a version"):
        version_file_index([version], limit=version.file_count - 1)
    version.file_count += 1
    with pytest.raises(SkillsHubError, match="Published files are unavailable"):
        version_file_index([version])


@pytest.fixture
def make_project(organization):
    def make(name, workspace):
        return Project.objects.create(
            organization=organization,
            workspace=workspace,
            name=name,
            trace_type="observe",
            model_type="GenerativeLLM",
        )

    return make


@pytest.mark.django_db
def test_keys_require_a_published_file_in_the_project_workspace(
    version, workspace, hub_other_workspace, make_project
):
    own = make_project("Own", workspace)
    foreign = make_project("Foreign", hub_other_workspace)
    orphan = make_project("No workspace", workspace)
    Project.no_workspace_objects.filter(pk=orphan.pk).update(workspace=None)
    projects = [str(own.pk), str(foreign.pk), str(orphan.pk)]
    values = [f"{version.pk}:0", f"{version.pk}:2", f"{version.pk}:99", f"{VERSION}:0"]
    identity = (str(own.pk), str(version.skill_id), str(version.pk), version.digest)
    assert resolve_skill_file_keys(values, projects) == [
        (*identity, "0"),
        (*identity, "2"),
    ]
    assert resolve_skill_file_keys(values, projects[1:]) == []
    labels = skill_file_cohort_labels(projects, set(values))
    assert labels == {
        f"{version.pk}:{i}": f"{version.skill.name} v{version.number} / {PATHS[i]}"
        for i in (0, 2)
    }
    assert skill_file_cohort_labels(projects[1:], set(values)) == {}
    # Archiving keeps recorded loads in cohorts.
    version.skill.deleted = True
    version.skill.save(update_fields=["deleted"])
    assert resolve_skill_file_keys(values, projects) == [
        (*identity, "0"),
        (*identity, "2"),
    ]
    assert skill_file_cohort_labels(projects, set(values)) == labels


@pytest.mark.django_db
@pytest.mark.parametrize("inconsistent", ["project", "skill"])
def test_file_key_requires_consistent_organization(
    version, workspace, make_project, hub_other_organization, inconsistent
):
    project = make_project("Own", workspace)
    obj = project if inconsistent == "project" else version.skill
    type(obj)._base_manager.filter(pk=obj.pk).update(
        organization=hub_other_organization
    )
    assert resolve_skill_file_keys([f"{version.pk}:0"], [str(project.pk)]) == []


@pytest.mark.django_db
@pytest.mark.parametrize("limit", ["SKILL_FILE_INDEX_LIMIT", "SKILL_FILE_KEY_LIMIT"])
def test_file_key_resolution_is_bounded(
    version, workspace, make_project, monkeypatch, limit
):
    from tracer.services.clickhouse.query_builders import filters

    own = make_project("Own", workspace)
    values = [f"{version.pk}:0", f"{version.pk}:1"]
    monkeypatch.setattr(filters, limit, 1)
    with pytest.raises(UnsupportedFilterShapeError, match="Choose fewer skill files"):
        resolve_skill_file_keys(values, [str(own.pk)])
