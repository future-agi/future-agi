"""Unit and DB-backed API tests for atomic add/remove project tag updates."""

from __future__ import annotations

import itertools
import json
import time
import uuid

import pytest
from django.db import connection
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.utils.project_tags import (
    EXISTING_TAGS_NOT_LIST,
    MAX_TAG_OPS_ITEMS,
    TAG_MAX_NESTING_DEPTH,
    TOO_MANY_TAG_OPS,
    apply_project_tag_ops,
    prepare_project_tag_ops,
    tag_identity,
)


@pytest.fixture
def tag_endpoint(organization, workspace, user, settings):
    assert connection.vendor == "postgresql"
    settings.DEBUG = False
    settings.DEBUG_PROPAGATE_EXCEPTIONS = False
    project = Project.objects.create(
        name="Atomic tags project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        tags=["alpha", "beta"],
    )
    key = OrgApiKey.objects.create(
        name="Atomic tags key",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
        api_key=uuid.uuid4().hex,
        secret_key=uuid.uuid4().hex,
    )
    client = APIClient(raise_request_exception=False)
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    clear_workspace_context()
    return client, project, f"/tracer/project/{project.id}/tags/"


def test_apply_project_tag_ops_preserves_order_removes_and_deduplicates() -> None:
    result = apply_project_tag_ops(
        ["alpha", "beta", "gamma"],
        add=["beta", "delta", "delta"],
        remove=["alpha"],
    )
    assert result == ["beta", "gamma", "delta"]


def test_apply_project_tag_ops_distinguishes_booleans_from_numbers() -> None:
    result = apply_project_tag_ops(
        [1, True, 0, False, {"a": 1}, {"a": True}, [1], [True]],
        add=[1, 0, {"a": 1}, [1]],
        remove=[True, {"a": True}, [True]],
    )
    assert result == [1, 0, False, {"a": 1}, [1]]
    assert apply_project_tag_ops(
        [1, 0, {"a": 1}, [1]],
        add=[True, False, {"a": True}, [True]],
    ) == [1, 0, {"a": 1}, [1], True, False, {"a": True}, [True]]


def test_apply_project_tag_ops_rejects_non_list_existing_tags() -> None:
    with pytest.raises(ValueError, match=EXISTING_TAGS_NOT_LIST):
        apply_project_tag_ops({"env": "prod"}, add=["x"])


def _reference_tags_equal(left: object, right: object) -> bool:
    """The pairwise comparison the keyed implementation replaced; kept as the oracle."""
    pending: list[tuple[object, object]] = [(left, right)]
    while pending:
        a, b = pending.pop()
        if isinstance(a, bool) != isinstance(b, bool):
            return False
        if isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b, strict=True))
        elif isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((a[k], b[k]) for k in a)
        elif a != b:
            return False
    return True


_IDENTITY_CORPUS: list[object] = [
    None,
    True,
    False,
    0,
    1,
    0.0,
    -0.0,
    1.0,
    1.5,
    2**53 + 1,
    float(2**53),
    "",
    "1",
    "true",
    "null",
    "a",
    "b",
    [],
    {},
    [1],
    [1.0],
    [True],
    ["1"],
    [None],
    [[]],
    [[], []],
    [[[]]],
    ["a", "b"],
    ["b", "a"],
    [["a", "b"]],
    [["a"], "b"],
    ["a", ["b"]],
    {"a": 1},
    {"a": 1.0},
    {"a": True},
    {"a": "1"},
    {"a": None},
    {"a": [1]},
    {"a": [True]},
    {"a": {}},
    {"a": 1, "b": 2},
    {"b": 2, "a": 1},
    {"a": 2, "b": 1},
    {"a": {"b": 1}},
    {"a": {"b": True}},
    {"ab": 1},
    [{"a": 1}, {"b": 2}],
    [{"a": 1, "b": 2}],
    [{"b": 2, "a": 1}],
    {"a": ["b"]},
    ["a", "b", {"c": [1, False, None]}],
    1e16,
    10**16,
    1e300,
    int(1e300),
    0.1,
    [1e16],
    [10**16],
    [0.1, 1],
    [0.1, 1.0],
    {"a": -0.0},
    {"a": 0},
    {"a": 0.5},
    ["1.0"],
    ["1e16"],
    [1, "1"],
    ["\u00e9", "e.e"],
    ["\u00e9", "e.e", 2.0],
    ["\u00e9", "e.e", 2],
    {"k.e": [1.0, {"z": 2.5, "y": True}]},
    {"k.e": [1, {"y": True, "z": 2.5}]},
    {"k.e": [1, {"y": 1, "z": 2.5}]},
]


def test_tag_identity_matches_pairwise_equality_on_every_pair() -> None:
    for left, right in itertools.product(_IDENTITY_CORPUS, repeat=2):
        assert (tag_identity(left) == tag_identity(right)) is _reference_tags_equal(
            left, right
        ), (left, right)


def test_apply_project_tag_ops_treats_equal_numbers_as_one_tag() -> None:
    assert apply_project_tag_ops([1, 2.5], add=[1.0, 2, 2.0], remove=[2.5]) == [1, 2]
    assert apply_project_tag_ops([{"n": 1}], add=[{"n": 1.0}, {"n": True}]) == [
        {"n": 1},
        {"n": True},
    ]


def test_apply_project_tag_ops_keeps_existing_duplicates_and_readds_removed() -> None:
    assert apply_project_tag_ops(
        ["a", "a", "b", "c"], add=["b", "c", "d"], remove=["c"]
    ) == ["a", "a", "b", "c", "d"]


def test_apply_project_tag_ops_prepared_matches_raw_arguments() -> None:
    existing = ["alpha", {"k": [1, True]}, 3, "beta"]
    add = ["beta", {"k": [1, True]}, {"k": [True, 1]}, 3.0, "gamma", "gamma"]
    remove = ["alpha", 3]
    prepared = prepare_project_tag_ops(add=add, remove=remove)
    assert apply_project_tag_ops(existing, prepared=prepared) == apply_project_tag_ops(
        existing, add=add, remove=remove
    )
    with pytest.raises(TypeError):
        apply_project_tag_ops(existing, add=add, prepared=prepared)


def _nested_tag(leaf: object) -> object:
    # Each step adds two levels (an object and a list), so the result sits at
    # the deepest nesting the endpoint accepts.
    value = leaf
    for _ in range(TAG_MAX_NESTING_DEPTH // 2):
        value = {"k": [value]}
    return value


def test_tag_identity_handles_maximum_nesting_without_recursion() -> None:
    deep = _nested_tag(1)
    assert tag_identity(deep) == tag_identity(_nested_tag(1.0))
    assert tag_identity(deep) != tag_identity(_nested_tag(True))
    assert apply_project_tag_ops([deep], add=[_nested_tag(1.0)]) == [deep]


def test_apply_project_tag_ops_keys_stored_containers_only_when_shapes_match(
    monkeypatch,
) -> None:
    from tracer.utils import project_tags

    keyed: list[object] = []
    original = project_tags._container_identity

    def counting(tag):
        keyed.append(tag)
        return original(tag)

    monkeypatch.setattr(project_tags, "_container_identity", counting)
    stored_list = [1.0, 2.0, 3.0]
    stored_dict = {"a": 1, "b": 2}
    existing = [stored_list, stored_dict, "plain"]

    assert apply_project_tag_ops(existing, add=["new"], remove=["plain"]) == [
        stored_list,
        stored_dict,
        "new",
    ]
    assert keyed == []

    assert apply_project_tag_ops(existing, add=[[1, 2, 3], {"b": 2, "a": 1.0}]) == [
        stored_list,
        stored_dict,
        "plain",
    ]
    assert any(tag is stored_list for tag in keyed)
    assert any(tag is stored_dict for tag in keyed)

    keyed.clear()
    assert apply_project_tag_ops(existing, add=[[1, 2]], remove=[{"a": 1}]) == [
        *existing,
        [1, 2],
    ]
    assert not any(tag is stored_list or tag is stored_dict for tag in keyed)


def test_apply_project_tag_ops_runs_in_linear_time() -> None:
    # A pairwise comparison takes seconds here and grows with existing x added;
    # the keyed version takes milliseconds.
    count = 5000
    existing: list[object] = [f"existing-{i}" for i in range(count)]
    add: list[object] = [{"add": i, "tags": [i, str(i)]} for i in range(count)]
    remove: list[object] = [f"existing-{i}" for i in range(0, count, 2)]
    started = time.perf_counter()
    result = apply_project_tag_ops(existing, add=add + add, remove=remove)
    elapsed = time.perf_counter() - started
    assert len(result) == count // 2 + count
    assert result[0] == "existing-1"
    assert result[-1] == add[-1]
    assert elapsed < 1.0, f"apply_project_tag_ops took {elapsed:.2f} s"


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_add_and_remove_persist_atomically(tag_endpoint) -> None:
    client, project, tags_url = tag_endpoint

    add_resp = client.patch(
        tags_url,
        data=json.dumps({"add": ["beta", "gamma", "gamma"]}),
        content_type="application/json",
    )
    assert add_resp.status_code == 200, add_resp.content[:300]
    assert add_resp.json()["result"]["tags"] == ["alpha", "beta", "gamma"]
    project.refresh_from_db()
    assert project.tags == ["alpha", "beta", "gamma"]

    remove_resp = client.patch(
        tags_url,
        data=json.dumps({"remove": ["alpha"], "add": ["delta"]}),
        content_type="application/json",
    )
    assert remove_resp.status_code == 200, remove_resp.content[:300]
    assert remove_resp.json()["result"]["tags"] == ["beta", "gamma", "delta"]
    project.refresh_from_db()
    assert project.tags == ["beta", "gamma", "delta"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_rejects_mixed_tags_and_ops_payload(tag_endpoint) -> None:
    client, project, tags_url = tag_endpoint

    resp = client.patch(
        tags_url,
        data=json.dumps({"tags": ["full"], "add": ["extra"]}),
        content_type="application/json",
    )
    assert resp.status_code == 400
    project.refresh_from_db()
    assert project.tags == ["alpha", "beta"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_add_rejects_non_list_stored_tags_without_overwriting(
    tag_endpoint,
) -> None:
    client, project, tags_url = tag_endpoint
    Project.no_workspace_objects.filter(pk=project.pk).update(tags={"env": "prod"})

    resp = client.patch(
        tags_url,
        data=json.dumps({"add": ["x"]}),
        content_type="application/json",
    )
    assert resp.status_code == 400
    body = resp.json()
    assert EXISTING_TAGS_NOT_LIST in body["message"]
    assert EXISTING_TAGS_NOT_LIST in body["detail"]
    project.refresh_from_db()
    assert project.tags == {"env": "prod"}


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_ops_over_the_item_cap_are_rejected_before_any_change(
    tag_endpoint,
) -> None:
    client, project, tags_url = tag_endpoint

    too_many_adds = [f"tag-{i}" for i in range(MAX_TAG_OPS_ITEMS + 1)]
    # The cap is checked before per-tag validation: the invalid last tag is
    # never reached.
    too_many_adds[-1] = "bad\u0000tag"
    split = MAX_TAG_OPS_ITEMS // 2
    for payload in (
        {"add": too_many_adds},
        {"remove": [f"tag-{i}" for i in range(MAX_TAG_OPS_ITEMS + 1)]},
        {
            "add": [f"add-{i}" for i in range(split + 1)],
            "remove": [f"remove-{i}" for i in range(MAX_TAG_OPS_ITEMS - split)],
        },
    ):
        resp = client.patch(
            tags_url, data=json.dumps(payload), content_type="application/json"
        )
        assert resp.status_code == 400, resp.content[:300]
        body = resp.json()
        assert TOO_MANY_TAG_OPS in body["message"]
        assert TOO_MANY_TAG_OPS in body["detail"]
        project.refresh_from_db()
        assert project.tags == ["alpha", "beta"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_ops_at_the_item_cap_are_applied(tag_endpoint) -> None:
    client, project, tags_url = tag_endpoint
    split = MAX_TAG_OPS_ITEMS // 2
    adds = [f"tag-{i}" for i in range(split)]
    removes = ["alpha"] + [f"missing-{i}" for i in range(MAX_TAG_OPS_ITEMS - split - 1)]

    resp = client.patch(
        tags_url,
        data=json.dumps({"add": adds, "remove": removes}),
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content[:300]
    assert resp.json()["result"]["tags"] == ["beta", *adds]
    project.refresh_from_db()
    assert project.tags == ["beta", *adds]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_patch_tags_ops_add_deepest_accepted_tag_once(tag_endpoint) -> None:
    client, project, tags_url = tag_endpoint

    def deepest(leaf: object) -> object:
        # The add list is level 1, so a tag may use the remaining levels.
        value = leaf
        for _ in range((TAG_MAX_NESTING_DEPTH - 1) // 2):
            value = {"k": [value]}
        return value

    for leaf in (1, 1.0):
        resp = client.patch(
            tags_url,
            data=json.dumps({"add": [deepest(leaf)]}),
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content[:300]
    project.refresh_from_db()
    assert project.tags == ["alpha", "beta", deepest(1)]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_project_update_rejects_tags_on_patch_and_put(tag_endpoint) -> None:
    client, project, _ = tag_endpoint
    detail_url = f"/tracer/project/{project.id}/"

    patch_resp = client.patch(
        detail_url,
        data=json.dumps({"tags": ["replaced"]}),
        content_type="application/json",
    )
    assert patch_resp.status_code == 400
    assert f"/tracer/project/{project.id}/tags/" in patch_resp.json()["message"]

    null_resp = client.patch(
        detail_url,
        data=json.dumps({"tags": None}),
        content_type="application/json",
    )
    assert null_resp.status_code == 400
    assert f"/tracer/project/{project.id}/tags/" in null_resp.json()["message"]

    multipart_resp = client.patch(
        detail_url,
        data={"tags": '["replaced"]'},
        format="multipart",
    )
    assert multipart_resp.status_code == 400
    assert f"/tracer/project/{project.id}/tags/" in multipart_resp.json()["message"]

    put_resp = client.put(
        detail_url,
        data=json.dumps(
            {
                "name": project.name,
                "model_type": "GenerativeLLM",
                "trace_type": "observe",
                "tags": ["replaced"],
            }
        ),
        content_type="application/json",
    )
    assert put_resp.status_code == 400
    assert f"/tracer/project/{project.id}/tags/" in put_resp.json()["message"]

    project.refresh_from_db()
    assert project.tags == ["alpha", "beta"]

    rename_resp = client.patch(
        detail_url,
        data=json.dumps({"name": "Renamed atomic project"}),
        content_type="application/json",
    )
    assert rename_resp.status_code == 200, rename_resp.content[:300]
    project.refresh_from_db()
    assert project.name == "Renamed atomic project"
    assert project.tags == ["alpha", "beta"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_project_create_still_accepts_tags(tag_endpoint) -> None:
    client, _, _ = tag_endpoint

    resp = client.post(
        "/tracer/project/",
        data=json.dumps(
            {
                "name": f"Created with tags {uuid.uuid4().hex[:8]}",
                "model_type": "GenerativeLLM",
                "trace_type": "observe",
                "tags": ["created-tag"],
            }
        ),
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content[:300]
    created_id = resp.json()["result"]["project_id"]
    created = Project.no_workspace_objects.get(pk=created_id)
    assert created.tags == ["created-tag"]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_stale_read_add_ops_both_survive_while_full_replace_loses_one(
    tag_endpoint,
) -> None:
    client, project, tags_url = tag_endpoint

    # Two operation requests built from the same stale read both survive.
    resp_a = client.patch(
        tags_url,
        data=json.dumps({"add": ["from-a"]}),
        content_type="application/json",
    )
    resp_b = client.patch(
        tags_url,
        data=json.dumps({"add": ["from-b"]}),
        content_type="application/json",
    )
    assert resp_a.status_code == 200, resp_a.content[:300]
    assert resp_b.status_code == 200, resp_b.content[:300]
    assert resp_b.json()["result"]["tags"] == ["alpha", "beta", "from-a", "from-b"]
    project.refresh_from_db()
    assert project.tags == ["alpha", "beta", "from-a", "from-b"]

    # Contrast: two full-list replacements built from the same stale read lose one.
    stale_snapshot = list(project.tags)
    full_a = client.patch(
        tags_url,
        data=json.dumps({"tags": [*stale_snapshot, "lost-tag"]}),
        content_type="application/json",
    )
    full_b = client.patch(
        tags_url,
        data=json.dumps({"tags": [*stale_snapshot, "kept-tag"]}),
        content_type="application/json",
    )
    assert full_a.status_code == 200, full_a.content[:300]
    assert full_b.status_code == 200, full_b.content[:300]
    project.refresh_from_db()
    assert "lost-tag" not in project.tags
    assert "kept-tag" in project.tags
