"""Per-file read evidence maps to published names only on an exact match.

The ordinal is the index into the version's paths in Unicode code-point order
(the manifest_digest order), never the database collation. A pair names a
file only when the stored version has that hash at that ordinal.
"""

import json

import pytest

from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.packages import file_sha256
from model_hub.services.skills_hub.runtime_files import (
    LoadFiles,
    map_load_files,
    version_file_index,
)
from tracer.models.project import Project
from tracer.services.clickhouse.query_builders.filters import resolve_skill_file_keys
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)

VERSION = "11111111-1111-4111-8111-111111111111"
HASH = {name: name[0] * 64 for name in ("aa", "bb", "cc")}
INDEX = {
    VERSION: (
        ("B.md", HASH["aa"]),
        ("SKILL.md", HASH["bb"]),
        ("a.md", HASH["cc"]),
    )
}
# Code-point order differs from common database collations ("B" before "a")
# and from UTF-16 order (U+FF5E before U+1F600).
EXTRA = {
    "B.md": "Upper-case first in code-point order.\n",
    "a.md": "Lower-case after every upper-case letter.\n",
    "references/api.md": "Reference notes.\n",
    "z/～.md": "A BMP character above the surrogate range.\n",
    "z/\U0001f600.md": "A character outside the BMP.\n",
}
CODE_POINT_ORDER = [
    "B.md",
    "SKILL.md",
    "a.md",
    "references/api.md",
    "z/～.md",
    "z/\U0001f600.md",
]


def load(ordinals, hashes, version=VERSION, **counts):
    return {
        "skill_version_id": version,
        "files_read_ordinals": ordinals,
        "files_read_sha256": hashes,
        **counts,
    }


def test_exact_pairs_map_in_first_read_order_and_dedup_on_ordinal():
    row = load([2, 0, 2], [HASH["cc"], HASH["aa"], HASH["cc"]])
    assert map_load_files(row, INDEX) == LoadFiles(ordinals=(2, 0))


@pytest.mark.parametrize(
    "ordinal,sha256",
    [
        (0, HASH["bb"]),  # the hash of another file
        (0, HASH["aa"][:-1] + "b"),  # one hex character away
        (0, HASH["aa"].upper()),
        (3, HASH["aa"]),  # out of range
        (-1, HASH["cc"]),  # Python would index from the end
        (True, HASH["bb"]),
        (0, ""),
    ],
)
def test_mismatched_entries_are_counted_never_mapped(ordinal, sha256):
    result = map_load_files(load([1, ordinal], [HASH["bb"], sha256]), INDEX)
    assert result == LoadFiles(ordinals=(1,), unmatched=1)


@pytest.mark.parametrize(
    "row",
    [
        load([0], [HASH["aa"]], version="22222222-2222-4222-8222-222222222222"),
        load([0, 1], [HASH["aa"]]),
        load([0] * 65, [HASH["aa"]] * 65),
    ],
)
def test_unknown_versions_and_malformed_arrays_map_nothing(row):
    result = map_load_files(row, INDEX)
    assert result.ordinals == () and result.malformed


@pytest.mark.parametrize(
    "value,expected",
    [
        (3, 3),
        (3.0, 3),
        (None, 0),
        (-1, 0),
        (1.5, 0),
        (float("inf"), 0),
        (float("nan"), 0),
        (True, 0),
        ("2", 2),
        ("x", 0),
        (2**31, 0),
    ],
)
def test_counts_are_finite_whole_and_non_negative(value, expected):
    row = load([], [], files_read_unmanaged=value, files_read_dropped=value)
    result = map_load_files(row, INDEX)
    assert (result.unmanaged, result.dropped) == (expected, expected)
    assert result.ordinals == () and not result.malformed


def test_no_evidence_is_not_evidence():
    assert not map_load_files(load([], []), INDEX).has_evidence
    assert not map_load_files({"skill_version_id": VERSION}, INDEX).has_evidence
    assert map_load_files(load([], [], files_read_unmanaged=1), INDEX).has_evidence


def test_mapping_keeps_no_emitter_value():
    secret = "f" * 64
    result = map_load_files(load([0, 9], [secret, secret]), INDEX)
    assert secret not in repr(result) and result.unmatched == 2


@pytest.fixture
def version(hub_skill, publish_skill, make_skill_files):
    files = make_skill_files(
        hub_skill.name,
        extra=[{"path": path, "content": content} for path, content in EXTRA.items()],
    )
    return publish_skill(hub_skill, files=files).version


@pytest.mark.django_db
def test_index_order_is_code_point_order_with_published_hashes(version):
    index = version_file_index([version])
    paths = [path for path, _ in index[str(version.pk)]]
    assert paths == CODE_POINT_ORDER
    # The same canonical order manifest_digest sorts by.
    assert paths == sorted(paths)
    hashes = dict(index[str(version.pk)])
    for path, content in EXTRA.items():
        assert hashes[path] == file_sha256(content)


@pytest.mark.django_db
def test_index_is_bounded_before_and_while_reading(version):
    with pytest.raises(SkillsHubError) as error:
        version_file_index([version], limit=version.file_count - 1)
    assert error.value.code == "runtime_read_too_large"
    assert error.value.status == 503
    assert version_file_index([]) == {}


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
def test_file_keys_resolve_only_inside_the_skill_workspace(
    version, workspace, hub_other_workspace, make_project
):
    own = make_project("Own", workspace)
    foreign = make_project("Foreign", hub_other_workspace)
    orphan = make_project("No workspace", workspace)
    Project.no_workspace_objects.filter(pk=orphan.pk).update(workspace=None)
    projects = [str(own.pk), str(foreign.pk), str(orphan.pk)]
    files = dict(version_file_index([version])[str(version.pk)])
    values = [f"{version.pk}:0", f"{version.pk}:2", f"{version.pk}:99"]
    keys = resolve_skill_file_keys(values, projects)
    assert keys == [
        f"{own.pk}:{version.pk}:0:{files['B.md']}",
        f"{own.pk}:{version.pk}:2:{files['a.md']}",
    ]
    assert resolve_skill_file_keys(values, [str(foreign.pk), str(orphan.pk)]) == []
    # No path is ever part of a key.
    assert not any(path in json.dumps(keys) for path in EXTRA)


@pytest.mark.django_db
def test_file_keys_ignore_foreign_deleted_and_unknown_versions(
    version,
    workspace,
    hub_other_workspace,
    make_project,
    actor_for_workspace,
    publish_skill,
):
    from model_hub.services.skills_hub.versions import create_skill

    own = make_project("Own", workspace)
    other = create_skill(
        organization=workspace.organization,
        workspace=hub_other_workspace,
        actor=actor_for_workspace(hub_other_workspace),
        name="other-desk",
        description="Use when a support request needs a clear and verifiable next step.",
        tags=[],
    )
    foreign_version = publish_skill(
        other, actor=actor_for_workspace(hub_other_workspace)
    ).version
    projects = [str(own.pk)]
    assert resolve_skill_file_keys([f"{foreign_version.pk}:0"], projects) == []
    assert resolve_skill_file_keys(["not-a-value", "references/api.md"], projects) == []
    version.skill.deleted = True
    version.skill.save(update_fields=["deleted"])
    assert resolve_skill_file_keys([f"{version.pk}:0"], projects) == []


@pytest.mark.django_db
@pytest.mark.parametrize("limit", ["SKILL_FILE_INDEX_LIMIT", "SKILL_FILE_KEY_LIMIT"])
def test_file_key_resolution_is_bounded(
    version, workspace, make_project, monkeypatch, limit
):
    from tracer.services.clickhouse.query_builders import filters

    own = make_project("Own", workspace)
    values = [f"{version.pk}:0", f"{version.pk}:1"]
    assert len(resolve_skill_file_keys(values, [str(own.pk)])) == 2
    bound = version.file_count - 1 if limit == "SKILL_FILE_INDEX_LIMIT" else 1
    monkeypatch.setattr(filters, limit, bound)
    with pytest.raises(UnsupportedFilterShapeError) as error:
        resolve_skill_file_keys(values, [str(own.pk)])
    assert str(error.value) == "Choose fewer skill files to filter on."
