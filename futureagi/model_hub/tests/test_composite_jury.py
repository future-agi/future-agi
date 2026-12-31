"""Jury configuration, execution and readback through real composite routes."""

from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.models.evaluation import Evaluation
from model_hub.serializers.composite_jury import JuryReportResponseSerializer
from tfc.middleware.workspace_context import clear_workspace_context


@pytest.fixture(autouse=True)
def _build_from_saved_versions(settings):
    # Dev runs a binding's model pin only with build-from-version on, the
    # rollout these jury tests cover; the switch-off path keeps its own tests.
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1


@pytest.fixture
def jury(db, organization, workspace, user):
    parent = EvalTemplate.no_workspace_objects.create(
        name="jury-parent",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={},
        aggregation_enabled=True,
        aggregation_function="avg",
        pass_threshold=0.5,
    )
    child = EvalTemplate.no_workspace_objects.create(
        name="jury-child",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "score"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    yield parent, child, client
    client.stop_workspace_injection()
    clear_workspace_context()


def config_url(parent):
    return f"/model-hub/eval-templates/{parent.id}/composite/jury/config/"


def report_url(parent):
    return f"/model-hub/eval-templates/{parent.id}/composite/jury/"


def assert_report_contract(response):
    assert response.status_code == 200, response.content
    payload = response.json()
    serializer = JuryReportResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    # Validate types above; render the original snapshot without input trimming.
    # DRF represents omitted optional nullable fields as null.
    expected = {
        "result": {
            "aggregate_score": None,
            "aggregate_pass": None,
            **payload["result"],
        }
    }
    assert JuryReportResponseSerializer(payload).data == expected
    return payload["result"]


def test_report_contract_rejects_an_unstructured_result():
    serializer = JuryReportResponseSerializer(data={"result": {"seats": "invalid"}})
    assert not serializer.is_valid()
    assert "seats" in serializer.errors["result"]


@pytest.mark.django_db
def test_empty_report_matches_the_contract(jury):
    parent, _, client = jury
    report = assert_report_contract(client.get(report_url(parent)))
    assert report == {"runs": [], "run_id": None, "seats": []}


def definition(child, **overrides):
    return {
        "seats": [
            {
                "id": "judge-a",
                "kind": "eval",
                "child_id": str(child.id),
                "model": "fixture-model-a",
                "level": "row",
                "weight": 1,
                **overrides,
            }
        ]
    }


def save(client, parent, body):
    response = client.put(config_url(parent), body, format="json")
    assert response.status_code == 200, response.content
    return response.json()["result"]


def execute(client, parent, mapping):
    response = client.post(
        f"/model-hub/eval-templates/{parent.id}/composite/execute/",
        {"mapping": mapping},
        format="json",
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert_report_contract(
        client.get(report_url(parent), {"run_id": result["evaluation_id"]})
    )
    return result


@pytest.mark.django_db
def test_round_trip_two_seats_for_same_child(jury):
    parent, child, client = jury
    body = definition(child)
    body["seats"].append(
        {**body["seats"][0], "id": "judge-b", "model": "fixture-model-b"}
    )
    result = save(client, parent, body)
    assert result["seats"] == body["seats"]
    response = client.get(config_url(parent))
    assert response.status_code == 200
    assert response.json()["result"] == result
    parent.refresh_from_db()
    assert parent.config["jury"] == result


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body.update(seats=[]),
        lambda body: body["seats"].append(body["seats"][0].copy()),
        lambda body: body["seats"][0].update(weight=-1),
        lambda body: body["seats"][0].update(level="unknown"),
        lambda body: body["seats"][0].update(level="step", step_kind="unknown"),
        lambda body: body["seats"][0].update(reduce="execute_python"),
        lambda body: body["seats"][0].update(url="https://example.com"),
    ],
)
def test_invalid_definitions_do_not_write(jury, mutate):
    parent, child, client = jury
    body = definition(child)
    mutate(body)
    response = client.put(config_url(parent), body, format="json")
    assert response.status_code == 400, response.content
    parent.refresh_from_db()
    assert parent.config == {}


@pytest.mark.django_db
def test_foreign_org_and_workspace_ids_are_refused(jury):
    parent, child, client = jury
    other_org = Organization.objects.create(name="foreign-jury-org")
    other_user = User.objects.create_user(
        email="foreign-jury@example.com",
        password="fixture-password",
        name="Foreign jury",
        organization=other_org,
    )
    foreign_workspace = Workspace.objects.create(
        name="foreign-jury-workspace",
        organization=other_org,
        created_by=other_user,
        is_default=True,
    )
    same_org_workspace = Workspace.objects.create(
        name="other-jury-workspace",
        organization=parent.organization,
        created_by=client.handler._force_user,
        is_default=False,
    )
    for org, ws in [
        (other_org, foreign_workspace),
        (parent.organization, same_org_workspace),
    ]:
        foreign = EvalTemplate.no_workspace_objects.create(
            name=f"foreign-{ws.id}",
            organization=org,
            workspace=ws,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
        )
        for method in ("get", "put"):
            response = getattr(client, method)(
                config_url(foreign), definition(child), format="json"
            )
            assert response.status_code == 404, response.content
        assert client.get(report_url(foreign)).status_code == 404
        foreign_child = EvalTemplate.no_workspace_objects.create(
            name=f"foreign-child-{ws.id}",
            organization=org,
            workspace=ws,
            owner=OwnerChoices.USER.value,
            config={},
        )
        response = client.put(
            config_url(parent), definition(foreign_child), format="json"
        )
        assert response.status_code == 400, response.content


@pytest.mark.django_db
def test_two_seats_score_independently_and_report_is_read_only(jury):
    parent, child, client = jury
    body = definition(child)
    body["seats"].append(
        {**body["seats"][0], "id": "judge-b", "model": "fixture-model-b"}
    )
    save(client, parent, body)
    with patch(
        "model_hub.views.utils.evals.run_eval_func",
        side_effect=[
            {"output": 1.0, "reason": "first verdict"},
            {"output": 0.0, "reason": "second verdict"},
        ],
    ) as judge:
        result = execute(client, parent, {"output": "sample"})
    assert judge.call_count == 2
    assert [call.kwargs["model"] for call in judge.call_args_list] == [
        "fixture-model-a",
        "fixture-model-b",
    ]
    assert result["aggregate_score"] == 0.5
    evaluation = Evaluation.objects.get(id=result["evaluation_id"])
    assert [seat["score"] for seat in evaluation.data["jury"]["seats"]] == [1.0, 0.0]
    with patch(
        "model_hub.views.utils.evals.run_eval_func",
        side_effect=AssertionError("read called a judge"),
    ):
        response = client.get(report_url(parent), {"run_id": result["evaluation_id"]})
    assert response.status_code == 200, response.content
    report = response.json()["result"]
    assert report["run_id"] == result["evaluation_id"]
    assert report["seats"][0]["id"] == "judge-a"
    assert report["disagreement"] is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("reducer", "expected"), [("all_pass", 0.0), ("mean", 0.5), ("min", 0.0)]
)
def test_steps_reduce_only_matching_kind(jury, reducer, expected):
    parent, child, client = jury
    save(
        client, parent, definition(child, level="step", step_kind="llm", reduce=reducer)
    )
    with patch(
        "model_hub.views.utils.evals.run_eval_func",
        side_effect=[
            {"output": 1.0},
            {"output": 0.0},
        ],
    ) as judge:
        result = execute(
            client,
            parent,
            {
                "steps": [
                    {"kind": "llm", "mapping": {"output": "one"}},
                    {"kind": "tool", "mapping": {"output": "ignored"}},
                    {"kind": "llm", "mapping": {"output": "two"}},
                ]
            },
        )
    assert judge.call_count == 2
    assert [call.args[1]["output"] for call in judge.call_args_list] == ["one", "two"]
    assert result["aggregate_score"] == expected


@pytest.mark.django_db
def test_missing_steps_and_checks_cannot_silently_pass(jury):
    parent, child, client = jury
    body = definition(child, level="step", step_kind="llm", reduce="all_pass")
    body["seats"].append(
        {"id": "check-safe", "kind": "check", "check_key": "safe", "weight": 1}
    )
    save(client, parent, body)
    with patch("model_hub.views.utils.evals.run_eval_func") as judge:
        result = execute(client, parent, {"output": "no steps or checks"})
    judge.assert_not_called()
    assert result["aggregate_score"] is None
    assert result["aggregate_pass"] is None
    assert result["failed_children"] == 2


@pytest.mark.django_db
def test_check_reads_boolean_evidence_without_judge_call(jury):
    parent, child, client = jury
    save(
        client,
        parent,
        {
            "seats": [
                {"id": "check-safe", "kind": "check", "check_key": "safe", "weight": 1}
            ]
        },
    )
    with patch("model_hub.views.utils.evals.run_eval_func") as judge:
        result = execute(client, parent, {"checks": [{"key": "safe", "passed": False}]})
    judge.assert_not_called()
    assert result["aggregate_score"] == 0.0
    assert result["aggregate_pass"] is False
    report = client.get(report_url(parent), {"run_id": result["evaluation_id"]}).json()[
        "result"
    ]
    assert report["seats"][0]["check_key"] == "safe"


def add_child(parent):
    child = EvalTemplate.no_workspace_objects.create(
        name="jury-second-child",
        organization=parent.organization,
        workspace=parent.workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "score"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=1, weight=1)
    return child


def replace_children(client, parent, *children):
    return client.patch(
        f"/model-hub/eval-templates/{parent.id}/composite/",
        {"child_template_ids": [str(child.id) for child in children]},
        format="json",
    )


def live_children(parent):
    return list(
        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
        .order_by("order")
        .values_list("child_id", flat=True)
    )


@pytest.mark.django_db
def test_removing_a_child_with_a_jury_seat_is_refused_and_writes_nothing(jury):
    parent, child, client = jury
    kept = add_child(parent)
    seat = definition(child)["seats"][0]
    kept_seat = definition(kept, id="judge-c")["seats"][0]
    saved = save(
        client, parent, {"seats": [seat, {**seat, "id": "judge-b"}, kept_seat]}
    )
    versions = EvalTemplateVersion.objects.filter(eval_template=parent)
    count = versions.count()

    response = replace_children(client, parent, kept)

    assert response.status_code == 400, response.content
    assert response.json()["result"] == (
        "Jury seats still use an evaluation you removed: judge-a, judge-b. "
        "Point each seat to another evaluation saved in this composite or remove it, "
        "save the jury, then save again."
    )
    assert live_children(parent) == [child.id, kept.id]
    assert versions.count() == count
    parent.refresh_from_db()
    assert parent.config["jury"] == saved


@pytest.mark.django_db
def test_child_is_removed_and_the_jury_runs_once_its_seat_is_moved(jury):
    parent, child, client = jury
    kept = add_child(parent)
    save(client, parent, definition(child))
    assert replace_children(client, parent, kept).status_code == 400

    # The only seat cannot be removed, but it can move to another child.
    save(client, parent, definition(kept))
    response = replace_children(client, parent, kept)

    assert response.status_code == 200, response.content
    assert live_children(parent) == [kept.id]
    with patch(
        "model_hub.views.utils.evals.run_eval_func",
        return_value={"output": 1.0, "reason": "verdict"},
    ) as judge:
        result = execute(client, parent, {"output": "sample"})
    assert judge.call_count == 1
    assert result["aggregate_score"] == 1.0


@pytest.mark.django_db
def test_child_without_a_jury_seat_can_be_removed(jury):
    parent, child, client = jury
    add_child(parent)
    body = definition(child)
    body["seats"].append(
        {"id": "check-safe", "kind": "check", "check_key": "safe", "weight": 1}
    )
    saved = save(client, parent, body)

    response = replace_children(client, parent, child)

    assert response.status_code == 200, response.content
    assert live_children(parent) == [child.id]
    parent.refresh_from_db()
    assert parent.config["jury"] == saved


@pytest.mark.django_db
def test_refusal_for_many_jury_seats_stays_short_enough_to_show(jury):
    parent, child, client = jury
    kept = add_child(parent)
    seat = definition(child)["seats"][0]
    save(
        client,
        parent,
        {"seats": [{**seat, "id": f"{index:0>64}"} for index in range(16)]},
    )

    response = replace_children(client, parent, kept)

    assert response.status_code == 400, response.content
    message = response.json()["result"]
    assert message.endswith("save the jury, then save again.")
    # SAFE_MESSAGE_MAX_LENGTH in frontend/src/utils/safeMessage.js.
    assert len(message) <= 240
