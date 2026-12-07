"""The evaluations an ask over a run can use, listed for the run page.

``GET .../asks/evaluations/`` lists an evaluation exactly when the check would accept
it as a configured question (the same function decides both), with every input it
declares and the kind that input starts on. The ones applied to the run's environment
come first. Nothing is called and nothing is written.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from structlog.testing import capture_logs

from accounts.tests.test_rbac_regressions import _viewer_client
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from simulate.models import AgentDefinition
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from simulate.services import ask_engine
from simulate.services.ask_selection import LaunchRefused
from simulate.services.call_evidence import Kind
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_run_asks_view as view

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

# Fixtures of the run page's tests, bound here by name so pytest finds them.
agent_definition = view.agent_definition
agent_version = view.agent_version
simulator_agent = view.simulator_agent
scenario = view.scenario
run = view.run
calls = view.calls
gate_passes = view.gate_passes
_settle_not_queued = view._settle_not_queued

LISTING = "/simulate/v3/test-executions/{}/asks/evaluations/"
CRITERIA = "Judge {{agent_prompt}}. Answer Yes or No."


def _eval(organization, workspace, user, name, **options):
    """An evaluation of the organisation under its own name (the helper's names come
    from the type and the output alone, so two would be one)."""
    choices = options.pop("choices", None)
    template = configured._agent_template(organization, workspace, user, **options)
    changes = {"name": name} if choices is None else {"name": name, "choices": choices}
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(**changes)
    template.refresh_from_db()
    return template


def _apply(run, template, **fields):
    return SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        mapping={"agent_prompt": "agent_prompt"},
        **fields,
    )


def _list(client, run):
    return client.get(LISTING.format(run.id))


def _names(response):
    return [one["name"] for one in response.data["evaluations"]]


@pytest.fixture
def agent_evals_allowed():
    allowed = type("Check", (), {"allowed": True})()
    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch("simulate.services.ask_selection._usage_check", return_value=allowed),
    ):
        yield


# --- which evaluations, and in what order -------------------------------------------


@pytest.mark.django_db
def test_the_listing_has_the_agreed_shape(
    auth_client, organization, workspace, user, run
):
    configured._agent_template(organization, workspace, user, keys=("agent_prompt",))

    response = _list(auth_client, run)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert set(response.data) == {"evaluations", "unavailable"}
    assert response.data["unavailable"] is None
    (one,) = response.data["evaluations"]
    assert set(one) == {"name", "description", "eval_config_id", "inputs"}
    assert one["description"] == ""
    assert one["eval_config_id"] is None
    assert set(one["inputs"][0]) == {"key", "label", "kind"}


@pytest.mark.django_db
def test_a_description_is_given_as_it_is_and_as_empty_text_when_there_is_none(
    auth_client, organization, workspace, user, run
):
    described = _eval(organization, workspace, user, "described", criteria=CRITERIA)
    bare = _eval(organization, workspace, user, "bare", criteria=CRITERIA)
    EvalTemplate.no_workspace_objects.filter(id=described.id).update(
        description="Checks the refund limit."
    )
    EvalTemplate.no_workspace_objects.filter(id=bare.id).update(description=None)

    listed = _list(auth_client, run).data["evaluations"]

    assert {one["name"]: one["description"] for one in listed} == {
        "described": "Checks the refund limit.",
        "bare": "",
    }


@pytest.mark.django_db
def test_the_applied_ones_come_first_and_the_rest_by_name(
    auth_client, organization, workspace, user, run
):
    names = ["delta", "alpha", "charlie", "bravo"]
    made = {
        name: _eval(organization, workspace, user, name, criteria=CRITERIA)
        for name in names
    }
    on_charlie = _apply(run, made["charlie"])
    on_delta = _apply(run, made["delta"])

    response = _list(auth_client, run)

    # The applied ones are ordered by name too, and carry their config's id.
    assert _names(response) == ["charlie", "delta", "alpha", "bravo"]
    by_name = {
        one["name"]: one["eval_config_id"] for one in response.data["evaluations"]
    }
    assert by_name == {
        "charlie": str(on_charlie.id),
        "delta": str(on_delta.id),
        "alpha": None,
        "bravo": None,
    }


@pytest.mark.django_db
def test_an_evaluation_applied_to_another_run_or_removed_is_not_marked_applied(
    auth_client, organization, workspace, user, run
):
    template = _eval(organization, workspace, user, "alpha", criteria=CRITERIA)
    other_run = RunTest.objects.create(
        name="Other",
        description="Another run test",
        agent_definition=run.agent_definition,
        simulator_agent=run.simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    SimulateEvalConfig.objects.create(
        eval_template=template, run_test=other_run, mapping={"agent_prompt": "x"}
    )
    removed = _apply(run, template)
    SimulateEvalConfig.objects.filter(id=removed.id).update(deleted=True)

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["eval_config_id"] is None


@pytest.mark.django_db
def test_an_evaluation_applied_twice_is_listed_once_with_the_first_config(
    auth_client, organization, workspace, user, run
):
    template = _eval(organization, workspace, user, "alpha", criteria=CRITERIA)
    first = _apply(run, template)
    _apply(run, template)

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["eval_config_id"] == str(first.id)


def _by_name_alone(client, run, template):
    """What the check answers to the name sent with no config id."""
    keys = list((template.config or {}).get("required_keys") or [])
    return view._check(
        client,
        run,
        questions=[
            {
                "configured_eval": {"name": template.name},
                "mapping": dict.fromkeys(keys, "transcript"),
            }
        ],
    )


def _described(template, text):
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(description=text)


@pytest.mark.django_db
def test_a_system_and_an_organisation_evaluation_of_one_name_list_the_one_the_check_takes(
    auth_client,
    organization,
    workspace,
    user,
    run,
    calls,
    gate_passes,
    agent_evals_allowed,
):
    # The system one is made last, so it is the newest: templates are read newest
    # first, and the organisation's must win by being the organisation's, not by
    # coming first. An organisation can't hold two of one name, so its own is
    # renamed while the other is made, then named back.
    templates = EvalTemplate.no_workspace_objects
    own = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    _described(own, "organisation")
    templates.filter(id=own.id).update(name="shared-aside")
    system = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    templates.filter(id=system.id).update(
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        description="system",
    )
    templates.filter(id=own.id).update(name="shared")

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["description"] == "organisation"
    assert _by_name_alone(auth_client, run, own).status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_of_one_name_the_applied_evaluation_is_listed_with_its_config_id(
    auth_client, organization, workspace, user, run
):
    applied = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    _described(applied, "applied")
    config = _apply(run, applied)
    newer = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    _described(newer, "newer")

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["description"] == "applied"
    assert one["eval_config_id"] == str(config.id)


@pytest.mark.django_db
def test_of_one_name_the_not_applied_evaluation_is_the_checks_winner_with_no_config_id(
    auth_client, organization, workspace, user, run
):
    older = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    _described(older, "older")
    newer = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    _described(newer, "newer")

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["description"] == "newer"
    assert one["eval_config_id"] is None


@pytest.mark.django_db
def test_when_the_applied_evaluation_is_refused_the_one_the_check_takes_is_listed(
    auth_client,
    organization,
    workspace,
    user,
    run,
    calls,
    gate_passes,
    agent_evals_allowed,
):
    refused = _eval(organization, workspace, user, "shared", criteria="  ")
    _described(refused, "refused")
    _apply(run, refused)
    accepted = _eval(organization, workspace, user, "shared", criteria=CRITERIA)
    _described(accepted, "accepted")

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["description"] == "accepted"
    assert one["eval_config_id"] is None
    assert _by_name_alone(auth_client, run, accepted).status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_a_config_with_an_empty_or_null_mapping_does_not_make_an_evaluation_applied(
    auth_client, organization, workspace, user, run
):
    empty = _eval(organization, workspace, user, "alpha", criteria=CRITERIA)
    null = _eval(organization, workspace, user, "bravo", criteria=CRITERIA)
    real = _eval(organization, workspace, user, "charlie", criteria=CRITERIA)
    for template, mapping in ((empty, {}), (null, None)):
        SimulateEvalConfig.objects.create(
            eval_template=template, run_test=run.run_test, mapping=mapping
        )
    config = _apply(run, real)

    listed = _list(auth_client, run).data["evaluations"]

    assert [(one["name"], one["eval_config_id"]) for one in listed] == [
        ("charlie", str(config.id)),
        ("alpha", None),
        ("bravo", None),
    ]


@pytest.mark.django_db
def test_a_template_whose_check_raises_is_left_out_and_the_rest_are_listed(
    auth_client, organization, workspace, user, run
):
    broken = _eval(
        organization, workspace, user, "broken", criteria=CRITERIA, versioned=False
    )
    # Criteria that are not text reach the check's own string handling.
    EvalTemplate.no_workspace_objects.filter(id=broken.id).update(
        config={**broken.config, "rule_prompt": 123}
    )
    _eval(organization, workspace, user, "fine", criteria=CRITERIA)

    with capture_logs() as logs:
        response = _list(auth_client, run)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _names(response) == ["fine"]
    # It is not left out silently: the failure is logged with the template's id
    # and nothing it holds.
    failed = [
        one for one in logs if one["event"] == "simulate_ask_listing_template_failed"
    ]
    assert [one["template_id"] for one in failed] == [str(broken.id)]
    assert "123" not in str(failed)


@pytest.mark.django_db
def test_another_organisations_and_a_draft_evaluation_are_not_listed(
    auth_client, organization, workspace, user, run
):
    from accounts.models.organization import Organization

    _eval(organization, workspace, user, "mine", criteria=CRITERIA)
    draft = _eval(organization, workspace, user, "draft", criteria=CRITERIA)
    EvalTemplate.no_workspace_objects.filter(id=draft.id).update(visible_ui=False)
    theirs = _eval(organization, workspace, user, "theirs", criteria=CRITERIA)
    EvalTemplate.no_workspace_objects.filter(id=theirs.id).update(
        organization=Organization.objects.create(name="Another organisation")
    )

    assert _names(_list(auth_client, run)) == ["mine"]


# --- the check's own rule ------------------------------------------------------------

# Each is one a configured question accepts, or refuses for a reason of its own.
VARIANTS = {
    "accepted": {},
    "not an agent evaluator": {"eval_type_id": "CustomPrompt"},
    "pass or fail": {"output": "Pass/Fail"},
    "a label with no score": {"choices": ["Yes", "Maybe"]},
    "no inputs": {"keys": ()},
    "no criteria": {"criteria": "  "},
    "reads the call's context": {"criteria": "Judge {{call.id}} and {{agent_prompt}}."},
    "a decision model": {"model": "jev-latest"},
    # The criteria are the version's own and name one of the two inputs only.
    "an input the criteria leave unnamed": {
        "keys": ("agent_prompt", "tool_calls"),
        "prompt_messages": [
            {"role": "user", "name": "eval_prompt", "content": CRITERIA}
        ],
    },
    # The template's own text is not what the evaluator reads, so the step adds a
    # block naming the input the text leaves out.
    "an input the criteria leave unnamed and no version holds": {
        "criteria": CRITERIA,
        "keys": ("agent_prompt", "tool_calls"),
    },
    "an input no kind fills": {
        "criteria": "Judge {{agent_prompt}} {{something_else}}. Yes or No.",
        "keys": ("agent_prompt", "something_else"),
    },
    "inputs only an ask fills": {
        "criteria": "{{tool_calls}} {{world_changes}} {{world_state_end}} Yes or No.",
        "keys": ("tool_calls", "world_changes", "world_state_end"),
    },
    "no version of its own": {"versioned": False},
}
ACCEPTED = {
    "accepted",
    "an input the criteria leave unnamed and no version holds",
    "an input no kind fills",
    "inputs only an ask fills",
    "no version of its own",
}


@pytest.mark.django_db
@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_an_evaluation_is_listed_exactly_when_the_check_accepts_it(
    auth_client,
    organization,
    workspace,
    user,
    run,
    calls,
    gate_passes,
    agent_evals_allowed,
    variant,
):
    template = _eval(organization, workspace, user, "under-test", **VARIANTS[variant])
    keys = list((template.config or {}).get("required_keys") or [])

    listed = _list(auth_client, run).data["evaluations"]
    checked = view._check(
        auth_client,
        run,
        questions=[
            {
                "configured_eval": {"name": template.name},
                "mapping": dict.fromkeys(keys, "transcript"),
            }
        ],
    )

    assert bool(listed) == (checked.status_code == status.HTTP_200_OK), (
        variant,
        checked.data,
    )
    # Neither side passes by refusing everything.
    assert bool(listed) == (variant in ACCEPTED), variant
    if listed:
        assert [one["key"] for one in listed[0]["inputs"]] == keys


@pytest.mark.django_db
def test_an_evaluation_over_the_ask_only_inputs_is_listed_with_their_kinds(
    auth_client, organization, workspace, user, run
):
    _eval(
        organization,
        workspace,
        user,
        "world",
        criteria="{{tool_calls}} {{world_changes}} {{world_state_end}} Yes or No.",
        keys=("tool_calls", "world_changes", "world_state_end"),
    )

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["inputs"] == [
        {"key": "tool_calls", "label": "Tool calls", "kind": "tool_calls"},
        {"key": "world_changes", "label": "World changes", "kind": "world_changes"},
        {
            "key": "world_state_end",
            "label": "World state at the end",
            "kind": "world_state_end",
        },
    ]


# --- the inputs ----------------------------------------------------------------------


@pytest.mark.django_db
def test_the_inputs_come_in_the_order_the_evaluation_declares_them(
    auth_client, organization, workspace, user, run
):
    _eval(
        organization,
        workspace,
        user,
        "ordered",
        criteria="{{transcript}} {{agent_prompt}} {{input}} Yes or No.",
        keys=("transcript", "input", "agent_prompt"),
    )

    (one,) = _list(auth_client, run).data["evaluations"]

    assert [each["key"] for each in one["inputs"]] == [
        "transcript",
        "input",
        "agent_prompt",
    ]


@pytest.mark.django_db
def test_a_label_falls_back_to_the_key_and_a_kind_to_null(
    auth_client, organization, workspace, user, run
):
    _eval(
        organization,
        workspace,
        user,
        "unknown-input",
        criteria="{{agent_prompt}} {{refund_policy}} Yes or No.",
        keys=("agent_prompt", "refund_policy"),
    )

    (one,) = _list(auth_client, run).data["evaluations"]

    assert one["inputs"] == [
        {
            "key": "agent_prompt",
            "label": "Agent instructions",
            "kind": "agent_instructions",
        },
        {"key": "refund_policy", "label": "refund_policy", "kind": None},
    ]


@pytest.mark.django_db
def test_the_suggested_kind_is_the_check_s_own_table_for_the_run_s_modality(
    auth_client, organization, workspace, user, run
):
    _eval(
        organization,
        workspace,
        user,
        "spoken",
        criteria="{{conversation}} {{input}} {{context}} Yes or No.",
        keys=("conversation", "input", "context"),
    )

    voice = _list(auth_client, run).data["evaluations"][0]["inputs"]
    AgentDefinition.objects.filter(id=run.agent_definition_id).update(
        agent_type=AgentDefinition.AgentTypeChoices.TEXT
    )
    text = _list(auth_client, run).data["evaluations"][0]["inputs"]

    assert {each["key"]: each["kind"] for each in voice} == {
        # A voice run's conversation is the recording, which an ask never reads.
        "conversation": None,
        "input": "scenario",
        "context": "agent_instructions",
    }
    assert {each["key"]: each["kind"] for each in text} == {
        "conversation": "transcript",
        "input": "scenario",
        "context": "agent_instructions",
    }


@pytest.mark.django_db
def test_no_input_is_ever_suggested_the_recording(
    auth_client, organization, workspace, user, run
):
    _eval(
        organization,
        workspace,
        user,
        "audio",
        criteria="{{input_audio}} {{audio}} {{conversation}} Yes or No.",
        keys=("input_audio", "audio", "conversation"),
    )

    (one,) = _list(auth_client, run).data["evaluations"]

    assert [each["kind"] for each in one["inputs"]] == [None, None, None]
    kinds = {each.value for each in ask_engine.SENDABLE_KINDS}
    assert Kind.AUDIO.value not in kinds
    for key in ("input_audio", "audio", "conversation"):
        assert ask_engine.suggested_kind(key, "voice") is None


# --- without the agent evaluator -----------------------------------------------------


@pytest.mark.django_db
def test_without_the_agent_evaluator_nothing_is_listed_and_the_check_s_refusal_is_given(
    auth_client, organization, workspace, user, run, calls, gate_passes
):
    template = _eval(organization, workspace, user, "alpha", criteria=CRITERIA)

    with patch("simulate.ee_boundary.agent_evaluator_present", return_value=False):
        response = _list(auth_client, run)
        checked = view._check(
            auth_client,
            run,
            questions=[
                {
                    "configured_eval": {"name": template.name},
                    "mapping": {"agent_prompt": "transcript"},
                }
            ],
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["evaluations"] == []
    assert response.data["unavailable"] == {
        "code": "AGENT_EVALUATOR_UNAVAILABLE",
        "message": checked.data["message"],
    }
    assert checked.data["code"] == "AGENT_EVALUATOR_UNAVAILABLE"
    with patch("simulate.ee_boundary.agent_evaluator_present", return_value=False):
        with pytest.raises(LaunchRefused) as refused:
            ask_engine.refuse_without_agent_evaluator()
    assert response.data["unavailable"]["message"] == refused.value.message


@pytest.mark.django_db
def test_without_the_agent_evaluator_a_run_of_another_organisation_is_still_not_found(
    auth_client, organization, run
):
    from accounts.models.organization import Organization

    RunTest.objects.filter(id=run.run_test_id).update(
        organization=Organization.objects.create(name="Another organisation")
    )

    with patch("simulate.ee_boundary.agent_evaluator_present", return_value=False):
        response = _list(auth_client, run)

    assert response.status_code == status.HTTP_404_NOT_FOUND


# --- who may read it -----------------------------------------------------------------


@pytest.mark.django_db
def test_a_run_of_another_organisation_a_workspace_or_nothing_is_not_found(
    auth_client, organization, workspace, user, run
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    _eval(organization, workspace, user, "alpha", criteria=CRITERIA)
    missing = auth_client.get(LISTING.format(uuid.uuid4()))
    elsewhere = Workspace.objects.create(
        name=f"ws-{uuid.uuid4().hex[:6]}", organization=organization, created_by=user
    )
    RunTest.objects.filter(id=run.run_test_id).update(workspace=elsewhere)
    other_workspace = _list(auth_client, run)
    RunTest.objects.filter(id=run.run_test_id).update(
        workspace=workspace, organization=Organization.objects.create(name="Another")
    )
    other_organisation = _list(auth_client, run)

    for response in (missing, other_workspace, other_organisation):
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.data
        assert "alpha" not in response.content.decode()


@pytest.mark.django_db
def test_a_viewer_reads_the_listing(organization, workspace, user, run):
    _eval(organization, workspace, user, "alpha", criteria=CRITERIA)
    viewer = _viewer_client(organization, workspace)

    response = _list(viewer, run)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _names(response) == ["alpha"]


@pytest.mark.django_db
def test_an_unauthenticated_request_is_refused(run):
    from rest_framework.test import APIClient

    response = APIClient().get(LISTING.format(run.id))

    assert response.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    )


# --- one request is bounded ----------------------------------------------------------


def _queries(client, run):
    _list(client, run)  # the first request warms what the sign-in caches
    with CaptureQueriesContext(connection) as queries:
        response = _list(client, run)
    assert response.status_code == status.HTTP_200_OK, response.data
    return len(queries), len(response.data["evaluations"])


# What one request reads, whatever the number of evaluations: the run and its
# workspace and the viewer (auth), the offered templates, the run's configs, and
# every current version at once.
QUERIES = 5


@pytest.mark.django_db
def test_the_queries_of_one_request_do_not_grow_with_the_evaluations(
    auth_client, organization, workspace, user, run
):
    for index in range(2):
        template = _eval(
            organization, workspace, user, f"few-{index:02d}", criteria=CRITERIA
        )
    _apply(run, template)
    few = _queries(auth_client, run)

    for index in range(12):
        template = _eval(
            organization, workspace, user, f"many-{index:02d}", criteria=CRITERIA
        )
        if index % 3 == 0:
            _apply(run, template)
    many = _queries(auth_client, run)

    assert few[1] == 2 and many[1] == 14
    assert many[0] == few[0] == QUERIES


# --- the bulk read of current versions -----------------------------------------------


def _version(template, number, *, default, deleted=False):
    return EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=number,
        is_default=default,
        deleted=deleted,
        prompt_messages=[],
        config_snapshot={},
        criteria="",
        model="turing_large",
        organization=template.organization,
        workspace=template.workspace,
    )


@pytest.mark.django_db
def test_the_bulk_read_of_current_versions_agrees_with_the_one_at_a_time_read(
    organization, workspace
):
    def template(name):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            visible_ui=True,
        )

    flagged, unflagged, flagged_gone, none = (
        template(name) for name in ("flagged", "unflagged", "flagged-gone", "none")
    )
    _version(flagged, 1, default=True)
    _version(flagged, 2, default=False)
    _version(unflagged, 1, default=False)
    _version(unflagged, 2, default=False)
    _version(flagged_gone, 1, default=False)
    _version(flagged_gone, 2, default=True, deleted=True)
    everyone = [flagged, unflagged, flagged_gone, none]

    bulk = EvalTemplateVersion.objects.get_defaults(everyone)

    for one in everyone:
        alone = EvalTemplateVersion.objects.get_default(one)
        assert (bulk.get(one.id) and bulk[one.id].id) == (alone and alone.id), one.name
    assert bulk[flagged.id].version_number == 1
    assert bulk[unflagged.id].version_number == 2
    assert bulk[flagged_gone.id].version_number == 1
    assert none.id not in bulk
    assert EvalTemplateVersion.objects.get_defaults([]) == {}


@pytest.mark.django_db
def test_an_evaluation_is_judged_on_the_criteria_its_current_version_holds(
    auth_client, organization, workspace, user, run
):
    # The template's own text names its input; the current version's text, which is
    # what the evaluator reads, does not. It is refused, as the check refuses it.
    _eval(
        organization,
        workspace,
        user,
        "held",
        keys=("agent_prompt", "tool_calls"),
        criteria="Judge {{agent_prompt}} and {{tool_calls}}. Yes or No.",
        prompt_messages=[
            {
                "role": "user",
                "name": "eval_prompt",
                "content": "Judge the call. Answer Yes or No.",
            }
        ],
    )
    _eval(organization, workspace, user, "plain", criteria=CRITERIA)

    assert _names(_list(auth_client, run)) == ["plain"]
