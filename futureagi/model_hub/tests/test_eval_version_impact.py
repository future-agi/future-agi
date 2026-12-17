"""Read-only impact uses persisted pins, never today's template or new judges."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_writes import _digest, _identities
from model_hub.tests.eval_version_rewrite import allow_content_rewrites

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

SNAPSHOT_FIELDS = (
    "prompt_messages",
    "config_snapshot",
    "criteria",
    "model",
    "output_type_normalized",
    "pass_threshold",
    "choice_scores",
)


@pytest.fixture
def impact(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Version preview",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    dataset_version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=dataset_version,
            example_id=UUID(int=i + 1),
            input={"question": f"Example {i + 1}"},
        )
        for i in range(3)
    ]
    template = EvalTemplate.no_workspace_objects.create(
        name="quality",
        owner="user",
        eval_type="llm",
        organization=organization,
        workspace=workspace,
        criteria="Current mutable rubric",
        pass_threshold=0.99,
    )
    definition = {
        "prompt_messages": [{"role": "system", "content": "Check quality"}],
        "config_snapshot": {"external": {"higher_is_better": True}},
        "criteria": "Saved rubric",
        "model": "judge-a",
        "output_type_normalized": "percentage",
        "choice_scores": {},
    }
    old = EvalTemplateVersion.objects.create(
        eval_template=template,
        organization=organization,
        workspace=workspace,
        version_number=1,
        pass_threshold=0.5,
        **definition,
    )
    target = EvalTemplateVersion.objects.create(
        eval_template=template,
        organization=organization,
        workspace=workspace,
        version_number=2,
        pass_threshold=0.75,
        is_default=True,
        **definition,
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        template=template,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        name="quality",
        user=user,
        pinned_version=target,
    )
    pin = {
        "metric_id": str(metric.id),
        "template_id": str(template.id),
        "evaluator_version_id": str(old.id),
        "version_number": 1,
        "binding_config": {},
        "binding_model": None,
        **{field: getattr(old, field) for field in SNAPSHOT_FIELDS},
    }
    pairs = [(examples[0], 1), (examples[0], 2), (examples[1], 1), (examples[2], 1)]
    identities = _identities(
        [
            {"example_id": str(example.example_id), "trial_number": trial}
            for example, trial in pairs
        ]
    )
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=dataset_version,
        task_kind="external",
        status="completed",
        ordinal=1,
        evaluator_versions=[pin],
        metadata={
            "_futureagi_run_write": {
                "plan": {
                    "identities": identities,
                    "plan_hash": _digest(identities),
                }
            },
        },
    )
    items = [
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=trial,
            status="completed",
            output="Stored output",
            score_refs=[
                {
                    "metric_id": str(metric.id),
                    "evaluator_version_id": str(old.id),
                    "status": "assessed",
                    "value": value,
                }
            ],
        )
        for (example, trial), value in zip(pairs, [0.6, 0.7, 0.8, 0.4], strict=True)
    ]
    return SimpleNamespace(
        dataset=dataset,
        dataset_version=dataset_version,
        examples=examples,
        template=template,
        old=old,
        target=target,
        metric=metric,
        pin=pin,
        run=run,
        items=items,
    )


def read(client, world, version="v2", **query):
    return client.get(
        f"/model-hub/eval-templates/{world.template.id}/versions/{version}/preview/",
        {"run_id": str(world.run.id), **query},
    )


def result(response):
    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    return response.json()["result"]


def test_preview_exact_response_and_no_persisted_changes(auth_client, impact):
    w = impact
    before_run = deepcopy(w.run.evaluator_versions)
    before_refs = [deepcopy(item.score_refs) for item in w.items]
    with CaptureQueriesContext(connection) as queries:
        body = result(read(auth_client, w))
    assert body == {
        "template_id": str(w.template.id),
        "eval_key": str(w.metric.id),
        "eval_name": "quality",
        "version": "v2",
        "run_id": str(w.run.id),
        "run_label": "#1",
        "run_version": "v1",
        "changes": [
            {"field": "threshold", "label": "Pass bar", "from": "0.5", "to": "0.75"}
        ],
        "would_flip": [str(w.examples[0].example_id)],
        "would_flip_rows": [1],
        "fail_to_pass": 0,
        "pass_to_fail": 2,
        "cells": 4,
        "kept": 4,
        "judge_calls": None,
        "by_model": [],
        "estimate_usd": None,
        "preview_complete": True,
        "definition_complete": True,
        "uncomputed_cells": 0,
        "unassessed_cells": 0,
        "preview_message": None,
        "version_action": {
            "kind": None,
            "metric_id": str(w.metric.id),
            "experiment_id": None,
            "reason": "This run did not record executable stored-input mappings.",
        },
    }
    assert [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}
    ] == []
    w.run.refresh_from_db()
    w.template.refresh_from_db()
    w.metric.refresh_from_db()
    assert w.run.evaluator_versions == before_run
    assert w.template.pass_threshold == 0.99
    assert w.metric.pinned_version_id == w.target.id
    for item, refs in zip(w.items, before_refs, strict=True):
        item.refresh_from_db()
        assert item.score_refs == refs
    assert result(read(auth_client, w)) == body
    assert (
        ExperimentRun.no_workspace_objects.filter(
            dataset_version=w.dataset_version,
        ).count()
        == 1
    )


@pytest.mark.parametrize("version", ["2", "V2", "uuid"])
def test_target_identity_aliases(auth_client, impact, version):
    selector = str(impact.target.id) if version == "uuid" else version
    assert result(read(auth_client, impact, selector))["version"] == "v2"


@pytest.mark.parametrize("version", ["v0", "v2.1", "v999", "latest", "bad"])
def test_unknown_version_is_not_found(auth_client, impact, version):
    response = read(auth_client, impact, version)
    assert response.status_code == 404
    assert response.json()["message"] == "Version not found"


@pytest.mark.parametrize(
    "query",
    [
        {"run_id": "bad"},
        {"run_id": ""},
        {"unexpected": "true"},
    ],
)
def test_query_validation(auth_client, impact, query):
    assert read(auth_client, impact, **query).status_code == 400


def test_missing_run_parameter_is_refused(auth_client, impact):
    response = auth_client.get(
        f"/model-hub/eval-templates/{impact.template.id}/versions/v2/preview/"
    )
    assert response.status_code == 400


def test_missing_run_is_not_found(auth_client, impact):
    response = read(auth_client, impact, run_id=str(uuid4()))
    assert response.status_code == 404
    assert response.json()["message"] == "Run not found"


@pytest.mark.parametrize("scope", ["organization", "workspace"])
@pytest.mark.parametrize("resource", ["template", "target", "dataset"])
def test_foreign_resources_are_not_found(
    auth_client,
    impact,
    organization,
    user,
    scope,
    resource,
):
    org = (
        Organization.objects.create(name="Other")
        if scope == "organization"
        else organization
    )
    ws = Workspace.no_workspace_objects.create(
        organization=org,
        name="Other",
        is_active=True,
        created_by=user,
    )
    obj = getattr(impact, resource)
    with allow_content_rewrites():
        type(obj)._base_manager.filter(pk=obj.pk).update(
            organization=org,
            workspace=ws,
        )
    response = read(auth_client, impact)
    assert response.status_code == 404
    assert not isinstance(response.json()["result"], (list, dict))


@pytest.mark.parametrize("resource", ["template", "target", "run", "dataset"])
def test_deleted_resources_are_not_found(auth_client, impact, resource):
    obj = getattr(impact, resource)
    type(obj)._base_manager.filter(pk=obj.pk).update(deleted=True)
    assert read(auth_client, impact).status_code == 404


def test_template_not_used_by_run_is_refused(auth_client, impact):
    ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
        evaluator_versions=[],
    )
    response = read(auth_client, impact)
    assert response.status_code == 400
    assert response.json()["message"] == "#1 is not scored by quality"


def test_new_rubric_is_explicitly_uncomputed(auth_client, impact):
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(
            criteria="A different rubric",
        )
    body = result(read(auth_client, impact))
    assert body["changes"] == [
        {
            "field": "instructions",
            "label": "Rubric / prompt",
            "from": "Saved rubric",
            "to": "A different rubric",
        },
        {"field": "threshold", "label": "Pass bar", "from": "0.5", "to": "0.75"},
    ]
    assert body["would_flip"] == []
    assert body["fail_to_pass"] == body["pass_to_fail"] == body["kept"] == 0
    assert body["uncomputed_cells"] == 4
    assert body["preview_complete"] is False
    assert body["definition_complete"] is True
    assert body["judge_calls"] is None
    assert body["estimate_usd"] is None
    assert body["by_model"] == []
    assert body["preview_message"] == (
        "The scoring definition changed. Re-score to determine which rows flip; "
        "this preview did not run an evaluation."
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("model", "judge-b"),
        ("prompt_messages", []),
        ("choice_scores", {"yes": 0.25}),
        ("config_snapshot", {"external": {"higher_is_better": False}}),
        ("output_type_normalized", "pass_fail"),
    ],
)
def test_execution_changes_never_reuse_old_scores(auth_client, impact, field, value):
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(
            **{field: value},
        )
    body = result(read(auth_client, impact))
    assert body["uncomputed_cells"] == 4
    assert body["preview_complete"] is False
    assert body["would_flip"] == []


def test_opaque_historical_definition_is_not_inferred(auth_client, impact):
    pin = {
        key: value
        for key, value in impact.pin.items()
        if key not in {"model", "criteria", "prompt_messages", "config_snapshot"}
    }
    pin["binding_config"] = {"sha256": "a" * 64}
    ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
        evaluator_versions=[pin],
    )
    body = result(read(auth_client, impact))
    assert body["run_version"] == "v1"
    assert body["definition_complete"] is False
    assert body["preview_complete"] is False
    assert body["uncomputed_cells"] == 4
    assert body["would_flip"] == []
    assert body["preview_message"] == (
        "The run did not store a complete evaluation definition. "
        "No missing historical fields or new scores were inferred."
    )


def test_missing_and_errored_scores_are_not_failures(auth_client, impact):
    ExperimentRunItem.no_workspace_objects.filter(pk=impact.items[0].pk).update(
        score_refs=[],
    )
    ExperimentRunItem.no_workspace_objects.filter(pk=impact.items[1].pk).update(
        status="failed",
        error={"kind": "evaluation"},
    )
    body = result(read(auth_client, impact))
    assert body["would_flip"] == []
    assert body["unassessed_cells"] == 2
    assert body["kept"] == 2
    assert body["cells"] == 4
    assert body["preview_complete"] is False


def test_score_version_mismatch_is_not_reinterpreted(auth_client, impact):
    refs = deepcopy(impact.items[0].score_refs)
    refs[0]["evaluator_version_id"] = str(impact.target.id)
    ExperimentRunItem.no_workspace_objects.filter(pk=impact.items[0].pk).update(
        score_refs=refs,
    )
    assert read(auth_client, impact).status_code == 409


def test_lower_is_better_and_boundary_are_exact(auth_client, impact):
    pin = deepcopy(impact.pin)
    pin["config_snapshot"]["external"]["higher_is_better"] = False
    ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
        evaluator_versions=[pin],
    )
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(
            config_snapshot=pin["config_snapshot"],
            pass_threshold=0.7,
        )
    body = result(read(auth_client, impact))
    assert body["fail_to_pass"] == 2
    assert body["pass_to_fail"] == 0
    assert body["would_flip"] == [str(impact.examples[0].example_id)]


def test_unknown_direction_does_not_invent_a_verdict(auth_client, impact):
    pin = deepcopy(impact.pin)
    pin["config_snapshot"] = {}
    ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
        evaluator_versions=[pin],
    )
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(
            config_snapshot={},
        )
    body = result(read(auth_client, impact))
    assert body["uncomputed_cells"] == 4
    assert body["would_flip"] == []
    assert body["preview_complete"] is False


def test_unauthenticated_preview_is_refused(api_client, impact):
    assert read(api_client, impact).status_code in {401, 403}


def test_preview_has_no_mutation_method(auth_client, impact):
    path = f"/model-hub/eval-templates/{impact.template.id}/versions/v2/preview/"
    assert auth_client.post(path, {"run_id": str(impact.run.id)}).status_code == 405


def test_historical_snapshot_does_not_follow_live_definition(auth_client, impact):
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.old.pk).update(
            criteria="Edited old row",
            pass_threshold=0.95,
            deleted=True,
        )
    body = result(read(auth_client, impact))
    assert body["run_version"] == "v1"
    assert body["changes"] == [
        {"field": "threshold", "label": "Pass bar", "from": "0.5", "to": "0.75"},
    ]
    assert body["pass_to_fail"] == 2


def test_pinned_plan_must_be_intact(auth_client, impact):
    metadata = deepcopy(impact.run.metadata)
    metadata["_futureagi_run_write"]["plan"]["plan_hash"] = "invalid"
    ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
        metadata=metadata,
    )
    response = read(auth_client, impact)
    assert response.status_code == 409
    assert response.json()["message"] == "Stored evaluation provenance is incomplete"


def test_unrecorded_tries_remain_unknown(auth_client, impact):
    ExperimentRunItem.no_workspace_objects.filter(pk=impact.items[0].pk).update(
        deleted=True,
    )
    body = result(read(auth_client, impact))
    assert body["cells"] == 4
    assert body["unassessed_cells"] == 1
    assert body["pass_to_fail"] == 1
    assert body["would_flip"] == [str(impact.examples[0].example_id)]
    assert body["preview_complete"] is False


def test_duplicate_query_parameters_are_refused(auth_client, impact):
    path = (
        f"/model-hub/eval-templates/{impact.template.id}/versions/v2/preview/"
        f"?run_id={impact.run.id}&run_id={impact.run.id}"
    )
    assert auth_client.get(path).status_code == 400


def test_target_uuid_must_belong_to_template(auth_client, impact):
    assert read(auth_client, impact, str(uuid4())).status_code == 404


def test_same_definition_has_no_flips(auth_client, impact):
    body = result(read(auth_client, impact, "v1"))
    assert body["version"] == body["run_version"] == "v1"
    assert body["changes"] == []
    assert body["would_flip"] == body["would_flip_rows"] == []
    assert body["fail_to_pass"] == body["pass_to_fail"] == 0
    assert body["preview_complete"] is True


def test_response_serializer_matches_wire_fields():
    from model_hub.serializers.eval_version_impact import (
        EvalVersionImpactChangeSerializer,
    )

    serializer = EvalVersionImpactChangeSerializer(
        data={
            "field": "threshold",
            "label": "Pass bar",
            "from": "0.5",
            "to": "0.75",
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert dict(serializer.data) == {
        "field": "threshold",
        "label": "Pass bar",
        "from": "0.5",
        "to": "0.75",
    }


def catalog(client, world):
    response = client.get(f"/model-hub/datasets/{world.dataset.id}/runs/")
    return result(response)["metric_defs"][0]


def test_catalog_exposes_preview_identity_without_replacing_uuid(auth_client, impact):
    definition = catalog(auth_client, impact)
    run_id = str(impact.run.id)
    assert definition["template_id"] == str(impact.template.id)
    assert definition["versions"] == {run_id: str(impact.old.id)}
    assert definition["version_labels"] == {run_id: "v1"}
    assert definition["latest_version"] == "v2"
    assert definition["latest_version_id"] == str(impact.target.id)
    assert definition["outdated_runs"] == [run_id]
    assert definition["versions_differ"] is False
    response = auth_client.get(
        f"/model-hub/eval-templates/{definition['template_id']}/versions/"
        f"{definition['latest_version']}/preview/",
        {"run_id": definition["outdated_runs"][0]},
    )
    preview = result(response)
    assert preview["run_version"] == definition["version_labels"][run_id]
    assert preview["pass_to_fail"] == 2
    impact.run.refresh_from_db()
    assert impact.run.evaluator_versions == [impact.pin]


def test_catalog_labels_do_not_follow_changed_version_rows(auth_client, impact):
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.old.pk).update(
            version_number=8,
            deleted=True,
        )
    definition = catalog(auth_client, impact)
    assert definition["versions"] == {str(impact.run.id): str(impact.old.id)}
    assert definition["version_labels"] == {str(impact.run.id): "v1"}
    assert definition["latest_version"] == "v2"
    assert definition["outdated_runs"] == [str(impact.run.id)]


def test_catalog_uses_newest_visible_version_not_default(auth_client, impact):
    EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(
        is_default=False,
    )
    EvalTemplateVersion._base_manager.filter(pk=impact.old.pk).update(
        is_default=True,
    )
    assert catalog(auth_client, impact)["latest_version"] == "v2"


def test_identical_new_version_does_not_announce_drift(auth_client, impact):
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(
            pass_threshold=impact.old.pass_threshold,
        )
    definition = catalog(auth_client, impact)
    assert definition["latest_version"] == "v2"
    assert definition["outdated_runs"] == []
    assert definition["version_labels"] == {str(impact.run.id): "v1"}


@pytest.mark.parametrize("scope", ["organization", "workspace", "deleted"])
def test_catalog_never_advertises_invisible_target(
    auth_client,
    impact,
    organization,
    user,
    scope,
):
    if scope == "deleted":
        changes = {"deleted": True}
    else:
        org = (
            Organization.objects.create(name="Other")
            if scope == "organization"
            else organization
        )
        ws = Workspace.no_workspace_objects.create(
            organization=org,
            name="Other",
            is_active=True,
            created_by=user,
        )
        changes = {"organization": org, "workspace": ws}
    with allow_content_rewrites():
        EvalTemplateVersion._base_manager.filter(pk=impact.target.pk).update(**changes)
    definition = catalog(auth_client, impact)
    assert definition["latest_version"] == "v1"
    assert definition["latest_version_id"] == str(impact.old.id)
    assert definition["outdated_runs"] == []
    assert read(auth_client, impact).status_code == 404


@pytest.mark.parametrize("number", [None, True, "1", 0, -1])
def test_catalog_does_not_invent_missing_historical_labels(auth_client, impact, number):
    pin = {**impact.pin, "version_number": number}
    ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
        evaluator_versions=[pin],
    )
    definition = catalog(auth_client, impact)
    assert definition["version_labels"] == {
        str(impact.run.id): str(impact.old.id),
    }
    assert definition["outdated_runs"] == []
    assert result(read(auth_client, impact))["run_version"] == str(impact.old.id)


def test_catalog_keeps_each_run_label_after_binding_adoption(auth_client, impact):
    pin = {
        **impact.pin,
        "evaluator_version_id": str(impact.target.id),
        "version_number": 2,
        "pass_threshold": impact.target.pass_threshold,
    }
    second = ExperimentRun.no_workspace_objects.create(
        dataset_version=impact.dataset_version,
        task_kind="external",
        status="completed",
        ordinal=2,
        evaluator_versions=[pin],
        metadata=deepcopy(impact.run.metadata),
    )
    definition = catalog(auth_client, impact)
    assert definition["versions"] == {
        str(impact.run.id): str(impact.old.id),
        str(second.id): str(impact.target.id),
    }
    assert definition["version_labels"] == {
        str(impact.run.id): "v1",
        str(second.id): "v2",
    }
    assert definition["outdated_runs"] == [str(impact.run.id)]
    assert definition["versions_differ"] is True


def test_native_catalog_reaches_preview_and_adoption_preserves_history(
    auth_client,
    organization,
    workspace,
    user,
    prompt_version,
):
    from model_hub.tests.test_native_run_binding import (
        add_native_eval,
        bind,
        make_native_world,
    )

    world = make_native_world(organization, workspace, user, prompt_version)
    metric, old = add_native_eval(world)
    run = bind(world)
    before = deepcopy(run.evaluator_versions)
    target = EvalTemplateVersion.objects.create(
        eval_template=metric.template,
        organization=organization,
        workspace=workspace,
        version_number=2,
        criteria="New rubric",
    )
    wrapper = SimpleNamespace(dataset=world["dataset"])
    definition = catalog(auth_client, wrapper)
    assert definition["template_id"] == str(metric.template_id)
    assert definition["uem_ids"] == {str(run.id): str(metric.id)}
    assert definition["version_labels"] == {str(run.id): "v1"}
    assert definition["outdated_runs"] == [str(run.id)]
    preview = result(
        auth_client.get(
            f"/model-hub/eval-templates/{metric.template_id}/versions/v2/preview/",
            {"run_id": str(run.id)},
        )
    )
    assert preview["run_version"] == "v1"
    assert preview["preview_complete"] is False
    assert preview["would_flip"] == []
    response = auth_client.post(
        f"/model-hub/develops/{world['dataset'].id}/"
        f"edit_and_run_user_eval/{metric.id}/",
        {
            "experiment_id": str(world["experiment"].id),
            "run": False,
            "pinned_version_id": definition["latest_version_id"],
            "config": {},
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    metric.refresh_from_db()
    run.refresh_from_db()
    assert metric.pinned_version_id == target.id
    assert run.evaluator_versions == before
    assert run.evaluator_versions[0]["evaluator_version_id"] == str(old.id)
    assert (
        ExperimentRun.no_workspace_objects.filter(
            experiment=world["experiment"],
        ).count()
        == 1
    )
    assert catalog(auth_client, wrapper)["version_labels"] == {str(run.id): "v1"}


def test_two_bindings_of_one_template_have_independent_previews(auth_client, impact):
    w = impact
    other = UserEvalMetric.no_workspace_objects.create(
        template=w.template,
        dataset=w.dataset,
        organization=w.metric.organization,
        workspace=w.metric.workspace,
        user=w.metric.user,
        name="strict quality",
        config={"mapping": {"output": "alternative"}},
        pinned_version=w.old,
    )
    pin = {
        **deepcopy(w.pin),
        "metric_id": str(other.id),
        "binding_config": deepcopy(other.config),
    }
    ExperimentRun.no_workspace_objects.filter(pk=w.run.pk).update(
        evaluator_versions=[w.pin, pin],
    )
    for item in w.items:
        item.score_refs.append(
            {
                "metric_id": str(other.id),
                "evaluator_version_id": str(w.old.id),
                "status": "assessed",
                "value": 0.6,
            }
        )
        item.save(update_fields=["score_refs"])
    response = auth_client.get(f"/model-hub/datasets/{w.dataset.id}/runs/")
    definitions = result(response)["metric_defs"]
    assert {d["name"] for d in definitions} == {"quality", "strict quality"}
    previews = {
        d["name"]: result(
            read(
                auth_client,
                w,
                metric_id=d["local_metric_ids"][str(w.run.id)],
            )
        )
        for d in definitions
    }
    assert previews["quality"]["eval_key"] == str(w.metric.id)
    assert previews["quality"]["pass_to_fail"] == 2
    assert previews["quality"]["fail_to_pass"] == 0
    assert previews["strict quality"]["eval_key"] == str(other.id)
    assert previews["strict quality"]["pass_to_fail"] == 4
    assert previews["strict quality"]["fail_to_pass"] == 0
    assert previews["strict quality"]["changes"] == [
        {
            "field": "threshold",
            "label": "Pass bar",
            "from": "0.5",
            "to": "0.75",
        }
    ]
    assert read(auth_client, w).status_code == 409
    w.run.refresh_from_db()
    other.refresh_from_db()
    assert w.run.evaluator_versions == [w.pin, pin]
    assert other.config == {"mapping": {"output": "alternative"}}


@pytest.mark.parametrize("mismatch", ["absent", "other-template"])
def test_binding_must_belong_to_the_run_and_template(auth_client, impact, mismatch):
    metric_id = str(uuid4())
    if mismatch == "other-template":
        template = EvalTemplate.no_workspace_objects.create(
            name="other_template",
            owner="user",
            organization=impact.metric.organization,
            workspace=impact.metric.workspace,
        )
        version = EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=1,
            organization=impact.metric.organization,
            workspace=impact.metric.workspace,
        )
        metric = UserEvalMetric.no_workspace_objects.create(
            template=template,
            dataset=impact.dataset,
            name="Other binding",
            organization=impact.metric.organization,
            workspace=impact.metric.workspace,
            user=impact.metric.user,
            pinned_version=version,
        )
        metric_id = str(metric.id)
        pin = {
            **deepcopy(impact.pin),
            "metric_id": metric_id,
            "template_id": str(template.id),
            "evaluator_version_id": str(version.id),
        }
        ExperimentRun.no_workspace_objects.filter(pk=impact.run.pk).update(
            evaluator_versions=[impact.pin, pin],
        )
    response = read(auth_client, impact, metric_id=metric_id)
    assert response.status_code == 404
    assert response.json()["message"] == "Evaluation binding not found"


@pytest.mark.parametrize("value", ["", "invalid", [str(uuid4()), str(uuid4())]])
def test_binding_query_must_be_one_uuid(auth_client, impact, value):
    assert read(auth_client, impact, metric_id=value).status_code == 400
