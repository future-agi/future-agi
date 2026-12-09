"""Iteration HTTP contracts: immutable runs and durable, tenant-scoped drafts.

Only workflow dispatch is replaced; routes, validation, authorization, native
run creation and PostgreSQL persistence must remain real.
"""

from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import pytest

from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.models.run_prompt import PromptVersion
from model_hub.tests import test_experiment_v2_results_tenancy as tenancy
from model_hub.tests.test_experiment_append_variant import prompt
from model_hub.tests.test_native_run_binding import bind, make_native_world
from tfc.middleware.workspace_context import workspace_context

tenants = tenancy.tenants

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
START = "tfc.temporal.experiments.start_experiment_v2_workflow"
SUBSET_START = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"
DRAFT = {
    "scope": "rows",
    "rows": [],
    "messages": ["Answer briefly."],
    "model": {"id": "gpt-4o-mini", "temperature": 0.4, "maxTokens": 128},
    "trials": 1,
    "carryOver": False,
    "quickTest": False,
    "tab": "prompt",
}


@pytest.fixture
def world(tenants):
    actor = tenants["a"]
    with workspace_context(
        actor["workspace"], organization=actor["org"], user=actor["user"]
    ):
        _, version = prompt(actor, "Original prompt")
        world = make_native_world(
            actor["org"], actor["workspace"], actor["user"], version
        )
        parent = bind(world)
        ExperimentRun.no_workspace_objects.filter(pk=parent.pk).update(
            status="completed"
        )
        parent.refresh_from_db()
    return {**world, "actor": actor, "parent": parent}


def runs_url(world, experiment_id=None):
    experiment_id = experiment_id or world["experiment"].pk
    return f"/model-hub/experiments/v2/{experiment_id}/runs/"


def session_url(world, run_id=None, experiment_id=None):
    return f"{runs_url(world, experiment_id)}{run_id or world['parent'].pk}/session/"


def iteration(world, **overrides):
    return {
        "parent_run_id": str(world["parent"].pk),
        "kind": "iteration",
        "scope": {"type": "all"},
        "trials": 1,
        "carry_over": False,
        "changes": [],
        **overrides,
    }


def stored_runs(world):
    return list(
        ExperimentRun.no_workspace_objects.filter(experiment=world["experiment"])
        .order_by("id")
        .values()
    )


def post_iteration(world, body, client=None):
    with (
        patch(START, return_value="iterate-workflow") as full,
        patch(SUBSET_START, return_value="iterate-subset") as subset,
    ):
        response = (client or world["actor"]["client"]).post(
            runs_url(world), body, format="json"
        )
    return response, full, subset


def assert_no_dispatch(full, subset):
    full.assert_not_called()
    subset.assert_not_called()


def test_iteration_creates_a_new_run_in_the_same_experiment(world):
    before = stored_runs(world)
    experiment_count = ExperimentsTable.no_workspace_objects.count()
    response, full, subset = post_iteration(world, iteration(world))
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["experiment_id"] == str(world["experiment"].pk)
    assert result["run_id"] != str(world["parent"].pk)
    child = ExperimentRun.no_workspace_objects.get(pk=result["run_id"])
    assert child.experiment_id == world["experiment"].pk
    assert child.dataset_version_id == world["parent"].dataset_version_id
    assert child.status == "queued"
    assert child.model_config == world["parent"].model_config
    assert NativeRunBinding.objects.filter(run=child).count() == 1
    assert full.call_count + subset.call_count == 1
    assert ExperimentsTable.no_workspace_objects.count() == experiment_count
    assert [
        row for row in stored_runs(world) if row["id"] == world["parent"].pk
    ] == before


def test_prompt_and_model_edits_are_pinned_without_rewriting_the_parent(world):
    before = stored_runs(world)
    original_version = deepcopy(world["config"].prompt_version.prompt_config_snapshot)
    response, full, subset = post_iteration(
        world,
        iteration(
            world,
            changes=[
                {"axis": "prompt", "field": "messages.0", "value": "Answer briefly."},
                {"axis": "model", "field": "id", "value": "gpt-4o-mini"},
                {"axis": "params", "field": "temperature", "value": 0.4},
                {"axis": "params", "field": "max_tokens", "value": 128},
            ],
        ),
    )
    assert response.status_code == 200, response.content
    child = ExperimentRun.no_workspace_objects.get(
        pk=response.json()["result"]["run_id"]
    )
    assert child.experiment_id == world["experiment"].pk
    assert child.model_config["model"]["name"] == "gpt-4o-mini"
    assert child.model_config["model"]["params"]["temperature"] == 0.4
    assert child.model_config["model"]["params"]["max_tokens"] == 128
    assert child.prompt_version_id != world["parent"].prompt_version_id
    version = PromptVersion.no_workspace_objects.get(pk=child.prompt_version_id)
    assert version.prompt_config_snapshot["messages"] == [
        {"role": "user", "content": "Answer briefly."}
    ]
    world["config"].prompt_version.refresh_from_db()
    assert world["config"].prompt_version.prompt_config_snapshot == original_version
    assert [
        row for row in stored_runs(world) if row["id"] == world["parent"].pk
    ] == before
    assert full.call_count + subset.call_count == 1


def test_selected_rows_resolve_example_ids_into_the_existing_subset_runner(world):
    example = world["parent"].dataset_version.items.order_by("id").first()
    response, full, subset = post_iteration(
        world,
        iteration(world, scope={"type": "rows", "row_ids": [str(example.example_id)]}),
    )
    assert response.status_code == 200, response.content
    full.assert_not_called()
    subset.assert_called_once()
    child = ExperimentRun.no_workspace_objects.get(
        pk=response.json()["result"]["run_id"]
    )
    assert child.metadata["_futureagi_run_write"]["plan"]["identities"] == [
        {"example_id": str(example.example_id), "trial_number": 1}
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"organization_id": str(uuid4())},
        {"workspace_id": str(uuid4())},
        {"unexpected": True},
        {"scope": {"type": "all", "unexpected": True}},
        {
            "changes": [
                {
                    "axis": "params",
                    "field": "temperature",
                    "value": 0.2,
                    "unexpected": True,
                }
            ]
        },
        {"trials": 0},
        {"trials": 4},
        {"scope": {"type": "rows", "row_ids": []}},
        {"changes": [{"axis": "params", "field": "temperature", "value": "warm"}]},
        {
            "changes": [
                {"axis": "prompt", "field": "messages.999", "value": "Invalid index"}
            ]
        },
        {"changes": [{"axis": "agent", "field": "max_iterations", "value": 2}]},
        {"save_as": {"name": "Do not pretend to publish"}},
    ],
    ids=[
        "organization",
        "workspace",
        "unknown",
        "nested-scope",
        "nested-change",
        "zero-trials",
        "many-trials",
        "empty-selection",
        "invalid-param",
        "invalid-message",
        "unsupported-agent",
        "unsupported-save",
    ],
)
def test_invalid_iteration_is_rejected_before_any_write(world, extra):
    before = stored_runs(world)
    response, full, subset = post_iteration(world, iteration(world, **extra))
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False
    assert_no_dispatch(full, subset)
    assert stored_runs(world) == before


def test_session_default_and_saved_draft_have_the_exact_wire_shape(world):
    client = world["actor"]["client"]
    expected_ids = {
        "experiment_id": str(world["experiment"].pk),
        "run_id": str(world["parent"].pk),
    }
    empty = client.get(session_url(world))
    assert empty.status_code == 200, empty.content
    assert empty.json() == {"status": True, "result": {**expected_ids, "draft": {}}}
    draft = deepcopy(DRAFT)
    draft["rows"] = [str(world["parent"].dataset_version.items.first().example_id)]
    response = client.post(session_url(world), {"draft": draft}, format="json")
    assert response.status_code == 200, response.content
    expected = {"status": True, "result": {**expected_ids, "draft": draft}}
    assert response.json() == expected
    world["parent"].refresh_from_db()
    assert world["parent"].metadata["iterate_session"] == draft

    # A different client/DRF request cannot recover this from request-local state.
    fresh = WorkspaceAwareAPIClient()
    fresh.force_authenticate(user=world["actor"]["user"])
    fresh.set_workspace(world["actor"]["workspace"])
    try:
        assert fresh.get(session_url(world)).json() == expected
    finally:
        fresh.stop_workspace_injection()


def test_session_replaces_and_clears_the_draft_without_mutating_run_evidence(world):
    client = world["actor"]["client"]
    before = stored_runs(world)
    for draft in (DRAFT, {**DRAFT, "messages": ["Revised prompt."]}, {}):
        response = client.post(session_url(world), {"draft": draft}, format="json")
        assert response.status_code == 200, response.content
        assert response.json()["result"]["draft"] == draft
        read = client.get(session_url(world))
        assert read.status_code == 200
        assert read.json()["result"]["draft"] == draft
        world["parent"].refresh_from_db()
        assert world["parent"].metadata["iterate_session"] == draft
    after = stored_runs(world)
    # Draft storage may touch updated_at, never execution evidence or its journal.
    for record in after:
        record["metadata"].pop("iterate_session", None)
    for record in [*before, *after]:
        record.pop("updated_at", None)
    assert after == before


@pytest.mark.parametrize(
    "payload",
    [
        {"draft": {}, "organization_id": str(uuid4())},
        {"draft": {}, "workspace_id": str(uuid4())},
        {"draft": {"unknown": True}},
        {"draft": {"model": {"unknown": True}}},
        {"draft": {"trials": 0}},
        {"draft": {"trials": 4}},
        {"draft": {"rows": ["not-a-uuid"]}},
        {"draft": {"messages": "not-a-list"}},
        {"draft": {"agent": {"node": "unsupported"}}},
        {"action": "start"},
    ],
    ids=[
        "organization",
        "workspace",
        "unknown-draft",
        "unknown-model",
        "zero-trials",
        "many-trials",
        "invalid-row",
        "invalid-messages",
        "unsupported-agent",
        "unsupported-action",
    ],
)
def test_invalid_session_write_cannot_replace_the_saved_draft(world, payload):
    client = world["actor"]["client"]
    saved = client.post(session_url(world), {"draft": DRAFT}, format="json")
    assert saved.status_code == 200, saved.content
    response = client.post(session_url(world), payload, format="json")
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False
    assert client.get(session_url(world)).json() == saved.json()


@pytest.mark.parametrize("boundary", ["organization", "workspace"])
def test_other_scope_cannot_read_or_replace_session_or_start_a_run(
    world, tenants, boundary
):
    actor = world["actor"]
    client = actor["client"]
    saved = client.post(session_url(world), {"draft": DRAFT}, format="json")
    assert saved.status_code == 200, saved.content
    other = tenants["b"]["client"]
    if boundary == "workspace":
        sibling = Workspace.no_workspace_objects.create(
            organization=actor["org"],
            created_by=actor["user"],
            name="Sibling workspace",
            is_default=False,
            is_active=True,
        )
        other = WorkspaceAwareAPIClient()
        other.force_authenticate(user=actor["user"])
        other.set_workspace(sibling)
    before = stored_runs(world)
    try:
        read = other.get(session_url(world))
        write = other.post(session_url(world), {"draft": {}}, format="json")
        rerun, full, subset = post_iteration(world, iteration(world), client=other)
        assert [read.status_code, write.status_code, rerun.status_code] == [
            404,
            404,
            404,
        ]
        for response in (read, write, rerun):
            assert b"Answer briefly." not in response.content
        assert_no_dispatch(full, subset)
        assert stored_runs(world) == before
        assert client.get(session_url(world)).json() == saved.json()
    finally:
        if boundary == "workspace":
            other.stop_workspace_injection()


def test_a_run_must_belong_to_the_experiment_in_the_url(world):
    actor = world["actor"]
    other_experiment = actor["exp"]["experiment"]
    client = actor["client"]
    before = stored_runs(world)
    url = session_url(world, experiment_id=other_experiment.pk)
    assert client.get(url).status_code == 404
    assert client.post(url, {"draft": DRAFT}, format="json").status_code == 404
    with patch(START) as full, patch(SUBSET_START) as subset:
        response = client.post(
            runs_url(world, other_experiment.pk), iteration(world), format="json"
        )
    assert response.status_code == 404, response.content
    assert_no_dispatch(full, subset)
    assert stored_runs(world) == before


def test_session_get_rejects_unknown_query_fields(world):
    response = world["actor"]["client"].get(
        session_url(world), {"workspace_id": str(uuid4())}
    )
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False


def first_example(world):
    return str(world["parent"].dataset_version.items.order_by("id").first().example_id)


# The bodies the Iterate dock sent before its body was cut to
# IterateRequestSerializer (frontend/src/api/develop/r2.js toIterateBody). Each
# is refused before any write, with the reason the server gives today.
@pytest.mark.parametrize(
    "case",
    [
        "client-only-fields",
        "scope-label",
        "dock-scope-name",
        "failed-scope-carry-over",
        "documented-vars",
    ],
)
def test_bodies_the_dock_used_to_send_are_refused_exactly(world, case):
    example = first_example(world)
    body, details = {
        # buildIterateBody's cause_id / from rode along to the server.
        "client-only-fields": (
            iteration(world, cause_id="RC_PREFIX", **{"from": "data"}),
            {"cause_id": ["Unknown field."], "from": ["Unknown field."]},
        ),
        # The `Selection: 1 rows` label is a dock caption, not a scope field.
        "scope-label": (
            iteration(
                world,
                scope={
                    "type": "rows",
                    "row_ids": [example],
                    "label": "Selection: 1 rows",
                },
            ),
            {"scope": ["label: Unknown field."]},
        ),
        # The dock's Flaky / Regressed / Current filter / This row scopes.
        "dock-scope-name": (
            iteration(world, scope={"type": "flaky", "row_ids": [example]}),
            {"scope": ['type: "flaky" is not a valid choice.']},
        ),
        # A Failed scope that is every row still asked to carry the rest.
        "failed-scope-carry-over": (
            iteration(
                world,
                scope={"type": "failed", "row_ids": [example]},
                carry_over=True,
            ),
            {
                "non_field_errors": [
                    "Carrying unselected results into a new run is not supported."
                ]
            },
        ),
        # useIterate's documented vars (rowIds, change, cause), which the old
        # toIterateBody passed through as given.
        "documented-vars": (
            {
                "parent_run_id": str(world["parent"].pk),
                "kind": "iteration",
                "scope": {"type": "rows", "row_ids": [example]},
                "trials": 1,
                "carry_over": False,
                "changes": [],
                "row_ids": [example],
                "change": "tighten_prompt",
                "cause": "c1",
            },
            {
                "change": ["Unknown field."],
                "cause": ["Unknown field."],
                "row_ids": ["Unknown field."],
            },
        ),
    }[case]
    before = stored_runs(world)
    response, full, subset = post_iteration(world, body)
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False
    assert response.json()["details"] == details
    assert_no_dispatch(full, subset)
    assert stored_runs(world) == before


def test_the_body_the_dock_sends_now_starts_the_selected_rows(world):
    example = first_example(world)
    # toIterateBody's output for a selection, Flaky, Regressed, Current filter
    # or This row scope with a prompt edit: the counted rows as `rows`, and
    # carry_over off.
    response, full, subset = post_iteration(
        world,
        {
            "parent_run_id": str(world["parent"].pk),
            "kind": "iteration",
            "scope": {"type": "rows", "row_ids": [example]},
            "trials": 1,
            "carry_over": False,
            "changes": [
                {"axis": "prompt", "field": "messages.0", "value": "Answer briefly."}
            ],
        },
    )
    assert response.status_code == 200, response.content
    full.assert_not_called()
    subset.assert_called_once()
    child = ExperimentRun.no_workspace_objects.get(
        pk=response.json()["result"]["run_id"]
    )
    assert child.metadata["_futureagi_run_write"]["plan"]["identities"] == [
        {"example_id": example, "trial_number": 1}
    ]
