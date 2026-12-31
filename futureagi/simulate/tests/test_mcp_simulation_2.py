"""What an agent reads about an environment's versions, readiness and drafts stays small and
says as much as the web app's answer; the web app's answer does not change."""

from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from django.db import connection
from django.test.utils import CaptureQueriesContext

import mcp_server
from accounts.models import Organization, Workspace
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from simulate.serializers.harness_environment import (
    HarnessAgentVersionCreateSerializer,
)
from simulate.serializers.harness_job import HarnessRunCreateSerializer
from simulate.services.agent_version_answers import compact_review
from simulate.services.harness_versioning.versions import record_authoring
from simulate.tests.test_agent_overview_api import (
    _agent,
    _environment,
    _tested_environment,
)
from simulate.tests.test_harness_actors import CRM_CONTRACT, MANAGER, _add, _built
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_versioning_api import (  # noqa: F401 - a fixture
    _add_members,
    _agent_version,
    _definition,
    _versioned,
    storage,
)
from simulate.tests.test_harness_versioning_record import _authoring

pytestmark = pytest.mark.django_db

ENVIRONMENTS = "/simulate/api/harness-environments/"
SCENARIOS = 300
PROMPT = "You are a refund agent. Never refund after 30 days. " * 100
GUIDE = yaml.safe_load(
    (Path(mcp_server.__file__).parent / "catalog/guide/simulation_2.yaml").read_text()
)


@pytest.fixture(autouse=True)
def features_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_ACTORS_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def ask(user, workspace):
    def call(name, **arguments):
        return executor.execute_sync(
            registry.get(name),
            arguments,
            MCPRequestContext(user, user.organization, workspace),
        )

    return call


def _size(value):
    return len(json.dumps(value, default=str).encode())


def _web(auth_client, environment, path):
    response = auth_client.get(f"{ENVIRONMENTS}{environment.id}/{path}")
    assert response.status_code == 200, response.content
    return response.json()


@pytest.fixture
def grown(user, workspace, storage):  # noqa: F811
    """An environment a team worked on: 20 versions of each piece and 300 scenarios."""
    definition = _definition(user, workspace)
    for _ in range(20):
        _agent_version(definition, description=PROMPT)
    environment = _versioned(user, workspace, "grown", storage, definition=definition)
    _add_members(
        environment,
        [
            (
                f"refund_after_partial_delivery_{number:03d}",
                number + 10,
                f"Refund asked after a partial delivery {number}",
                "Handle refunds for damaged or late orders",
            )
            for number in range(SCENARIOS)
        ],
    )
    for version in (environment.suite_version, environment.environment_version):
        for number in range(20):
            version.pk = uuid4()
            version.version_number = 50 + number
            version.hash = "sha256:" + uuid4().hex * 2
            version._state.adding = True
            version.save(force_insert=True)
    environment.refresh_from_db()
    return environment


def test_a_long_version_history_fits_and_keeps_every_version(auth_client, ask, grown):
    web = _web(auth_client, grown, "versions/")
    answer = ask("list_environment_versions", id=str(grown.id))

    assert _size(web) > 64 * 1024
    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 36 * 1024
    for piece in ("agent", "environment", "suite"):
        assert len(answer[piece]) == len(web[piece]) >= 20
        for short, whole in zip(answer[piece], web[piece], strict=True):
            assert None not in short.values()
            left_out = {name for name in whole if name not in short}
            assert all(whole[name] is None for name in left_out - {"hash"})
            for name in ("id", "label", "is_default", "status", "created_at"):
                assert short[name] == whole[name]
    default = next(one for one in web["agent"] if one["is_default"])
    short = next(one for one in answer["agent"] if one["is_default"])
    assert short.get("prompt") == default["prompt"]
    # The web app draws one shape for the three pieces, nulls included.
    assert None in web["suite"][0].values()
    assert "hash" in web["suite"][0]


def test_readiness_of_a_large_suite_gives_counts_and_the_first_scenarios(
    auth_client, ask, grown
):
    web = _web(auth_client, grown, "capabilities/")
    answer = ask("get_environment_readiness", id=str(grown.id))

    assert _size(web) > 48 * 1024
    assert "_mcp" not in answer
    assert _size(answer) < 20 * 1024
    assert [one["id"] for one in answer["rows"]] == [one["id"] for one in web["rows"]]
    held = next(one for one in web["rows"] if one["affected"]["count"] > 10)
    short = next(one for one in answer["rows"] if one["id"] == held["id"])
    assert short["affected"] == {
        **held["affected"],
        "keys": held["affected"]["keys"][:10],
        "truncated": True,
    }
    assert short["status"] == held["status"]
    assert short["reason"] == held["reason"]
    assert short["fix"] == held["fix"]
    for name in ("requested", "eligible", "blocked", "stale", "untested"):
        assert answer["selection"][name] == web["selection"][name]
    assert len(answer["selection"]["lists"]["untested"]["keys"]) == 10
    assert answer["selection"]["lists"]["untested"]["truncated"] is True
    # The scenarios left out are a page away.
    page = ask("list_environment_readiness_cases", id=str(grown.id), bucket="untested")
    assert len(page["items"]) == 50
    # A text, while the input is a number: the guide says to convert it.
    assert page["next"].isdigit()


def test_a_change_to_every_scenario_does_not_name_each_of_them(
    auth_client,
    ask,
    user,
    workspace,
    storage,  # noqa: F811
):
    environment = _built(user, workspace, "review")
    assert _add(auth_client, environment, MANAGER).status_code == 200
    web = _web(auth_client, environment, "drafts/review/")
    answer = ask("review_environment_drafts", id=str(environment.id))

    [change] = web["changes"]
    assert "revalidate" in change
    assert answer["changes"] == [
        {name: value for name, value in change.items() if name != "revalidate"}
    ]
    assert answer["review_digest"] == web["review_digest"]

    decided = ask(
        "decide_environment_draft_changes",
        id=str(environment.id),
        expected_revisions={"environment": 1},
        decisions=[{"id": change["id"], "decision": "accepted"}],
    )
    assert decided["counts"]["accepted"] == 1
    assert "revalidate" not in decided["changes"][0]


def test_a_review_of_many_changes_stays_small():
    keys = [f"refund_after_partial_delivery_{number:03d}" for number in range(200)]
    review = {
        "changes": [
            {"id": str(one), "affects": "all", "graded": True, "revalidate": keys}
            for one in range(12)
        ],
        "counts": {"total": 12},
    }

    answer = compact_review(review)

    assert _size(review) > 64 * 1024
    assert _size(answer) < 2 * 1024
    assert answer["changes"][0] == {"id": "0", "affects": "all", "graded": True}
    assert review["changes"][0]["revalidate"] == keys


def test_an_environment_never_run_still_names_its_test(
    auth_client, ask, organization, workspace
):
    environment = _environment(_agent(organization, workspace, "Support"), 1)

    [row] = ask("list_harness_environments")["results"]

    assert row["last_run"] is None
    assert row["run_test_id"] == str(environment.run_test_id)
    runs = ask("list_environment_runs", run_test_id=row["run_test_id"])
    assert runs["results"] == []
    [web] = auth_client.get(ENVIRONMENTS).json()["results"]
    assert "run_test_id" not in web


def test_ten_environments_fit_and_take_no_query_per_row(ask, organization, workspace):
    agent = _agent(organization, workspace, "Northwind")
    for minutes in (1, 2):
        _tested_environment(agent, minutes * 100)
    ask("list_harness_environments")  # what the first call keeps in caches
    with CaptureQueriesContext(connection) as two:
        ask("list_harness_environments")
    for minutes in range(3, 11):
        _tested_environment(agent, minutes * 100)
    ask("list_harness_environments")
    with CaptureQueriesContext(connection) as ten:
        answer = ask("list_harness_environments")

    rows = answer["results"]
    assert len(rows) == 10
    assert all(row["run_test_id"] == row["last_run"]["run_test_id"] for row in rows)
    assert len(ten.captured_queries) == len(two.captured_queries)
    assert "_mcp" not in answer
    assert _size(answer) < 32 * 1024


def test_another_tenants_environment_is_never_read(ask, user, workspace, storage):  # noqa: F811
    """The short answers come after the same tenant check: another workspace of the same
    organization, and another organization."""
    mine = _versioned(user, workspace, "tenant", storage)
    other_workspace = Workspace.objects.create(
        name="Other",
        organization=user.organization,
        created_by=user,
    )
    other_organization = Organization.objects.create(name="Elsewhere")
    for changed in (
        {"workspace_id": other_workspace.id},
        {"organization_id": other_organization.id},
    ):
        type(mine).no_workspace_objects.filter(id=mine.id).update(**changed)
        assert ask("list_harness_environments")["results"] == []
        for name in (
            "get_harness_environment",
            "list_environment_versions",
            "get_environment_readiness",
            "review_environment_drafts",
        ):
            with pytest.raises(APIExecutionError) as refused:
                ask(name, id=str(mine.id))
            assert refused.value.status_code == 404, name


# The examples of the guide


def _examples(tool, param):
    """Every quoted text and JSON value in the words of one input."""
    text = GUIDE[tool]["params"][param]
    found = []
    decoder = json.JSONDecoder()
    position = 0
    while match := re.compile(r'[\[{"]').search(text, position):
        value, position = decoder.raw_decode(text, match.start())
        found.append(value)
    assert found, text
    return found


def test_the_run_examples_pass_the_run_form():
    [keys] = _examples("run_environment", "scenario_ids")
    [seed] = _examples("run_environment", "seed")
    body = {"idempotency_key": "one", "scenario_ids": keys, "seed": seed}
    form = HarnessRunCreateSerializer(data=body)
    assert form.is_valid(), form.errors
    assert registry.get("run_environment").validator.is_valid(
        {"id": str(uuid4()), **body}
    )


def test_a_rerun_without_trials_is_not_offered_a_default():
    """Left out, a rerun takes the trials of the run it repeats; a copied 1 would win."""
    rerun = {"source_run_id": str(uuid4()), "only": "failed"}
    given = {}
    for trials in ({}, {"trials": 1}):
        form = HarnessRunCreateSerializer(data={**rerun, **trials})
        assert form.is_valid(), form.errors
        given[bool(trials)] = form.validated_data["trials_given"]
    assert given == {False: False, True: True}
    assert "trials" in GUIDE["run_environment"].get("no_default", [])


def test_the_examples_of_the_reads_are_taken(ask, grown):
    environment = str(grown.id)
    _add_members(
        grown,
        [
            ("refund-late", 1000, "Late refund", "Refunds"),
            ("refund-partial", 1001, "Partial refund", "Refunds"),
        ],
    )
    [keys] = _examples("get_environment_run_plan", "scenario_keys")
    plan = ask("get_environment_run_plan", id=environment, scenario_keys=keys)
    assert plan["calls"] == 2

    [state] = _examples("list_environment_nudges", "state")
    assert ask("list_environment_nudges", id=environment, state=state) == []

    [search] = _examples("list_harness_scenarios", "search")
    flat = {"id": environment, "group_by": "", "ordering": "-number"}
    assert "results" in ask("list_harness_scenarios", **flat, search=search)
    assert "-number" in GUIDE["list_harness_scenarios"]["params"]["ordering"]

    text, number = "50", 50
    assert (
        f'"{text}" becomes {number}'
        in GUIDE["list_environment_readiness_cases"]["params"]["cursor"]
    )
    second = ask(
        "list_environment_readiness_cases",
        id=environment,
        bucket="untested",
        row="start",
        cursor=number,
    )
    assert len(second["items"]) == 50


def test_the_examples_of_the_draft_flow_are_taken(
    auth_client,
    ask,
    user,
    workspace,
    storage,  # noqa: F811
):
    environment = _built(user, workspace, "examples")
    assert _add(auth_client, environment, MANAGER).status_code == 200
    ident = str(environment.id)

    [limits] = _examples("set_environment_actor_limits", "limits")
    ask("set_environment_actor_limits", id=ident, limits=limits, expected_revision=1)
    draft = ask("list_environment_drafts", id=ident)["environment"]
    assert draft["revision"] == 2

    [revisions] = _examples("validate_environment_drafts", "expected_revisions")
    assert set(revisions) == {"environment", "suite"}
    with pytest.raises(APIExecutionError) as refused:
        ask("validate_environment_drafts", id=ident, expected_revisions=revisions)
    # Its form was taken: the environment is at another revision than the example.
    assert refused.value.status_code == 409, refused.value.data

    [[piece]] = _examples("save_environment_drafts", "drafts")
    assert set(piece) == {"piece", "expected_parent_id", "expected_revision"}


def test_the_save_example_saves_and_answers_with_the_short_versions(
    auth_client,
    ask,
    user,
    workspace,
    settings,
    storage,  # noqa: F811
):
    settings.HARNESS_REQUIRE_VALIDATE_BEFORE_SAVE = False
    # With an agent runtime, so the save can prepare the environment's bundle.
    environment = _versioned(user, workspace, "save", storage)
    record_authoring(
        environment,
        _authoring(names=NAMES[:1], contract=CRM_CONTRACT),
        origin="manual",
        user=user,
    )
    environment.refresh_from_db()
    assert _add(auth_client, environment, MANAGER, revision=0).status_code == 200
    ident = str(environment.id)
    draft = ask("list_environment_drafts", id=ident)["environment"]
    [[example]] = _examples("save_environment_drafts", "drafts")
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True

    saved = ask(
        "save_environment_drafts",
        id=ident,
        drafts=[
            {
                **example,
                "piece": "environment",
                "expected_parent_id": draft["parent_id"],
                "expected_revision": draft["revision"],
            }
        ],
        idempotency_key="save-1",
    )

    versions = saved["versions"]["environment"]
    assert (
        next(one for one in versions if one["is_default"])["id"] != (draft["parent_id"])
    )
    for one in versions:
        assert None not in one.values()
        assert "hash" not in one


def test_the_settings_example_passes_the_form_of_a_new_version():
    [payload] = _examples("create_environment_agent_version", "agent_payload")
    form = HarnessAgentVersionCreateSerializer(data={"agent_payload": payload})
    assert form.is_valid(), form.errors
    assert set(form.validated_data["agent_payload"]["config"]) == set(payload["config"])


def test_every_scenario_of_a_large_suite_version_is_a_page_away(ask, grown):
    arguments = {"id": str(grown.id), "version_id": str(grown.suite_version_id)}
    keys, cursor = [], {}
    while True:
        page = ask("list_suite_version_members", **arguments, **cursor, limit=200)
        assert "_mcp" not in page
        keys += [one["scenario_key"] for one in page["items"]]
        if page["next"] is None:
            break
        cursor = {"cursor": int(page["next"])}

    assert len(set(keys)) == len(keys) == page["total"] == SCENARIOS + 1
