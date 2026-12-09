"""Retained columns use real routes, scoped datasets and immutable results."""

import json
from uuid import UUID

import pytest

from model_hub.models.develop_dataset import Dataset
from model_hub.tests.test_results_launch_reads import record, result, run_for, seed

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def url(dataset, values=False):
    suffix = "values/" if values else ""
    return f"/model-hub/datasets/{dataset.id}/result-columns/{suffix}"


def save(client, dataset, columns):
    return client.put(url(dataset), {"columns": columns}, format="json")


def definition(name="answer", **extra):
    return {"name": name, "kind": "path", "path": "output.text", **extra}


def test_configuration_survives_readback_and_preserves_attribution(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, _, _ = seed(organization, workspace, user)
    Dataset.no_workspace_objects.filter(pk=ds.pk).update(metadata={"kept": 7})
    assert result(auth_client.get(url(ds))) == {"columns": []}
    columns = result(save(auth_client, ds, [definition()]))["columns"]
    saved = columns[0]
    assert str(UUID(saved["id"])) == saved["id"]
    assert saved == {
        "id": saved["id"],
        "name": "answer",
        "kind": "path",
        "path": "output.text",
        "applies_to": "run",
        "type": "text",
        "created_by": str(user.pk),
        "created_at": saved["created_at"],
    }
    assert saved["created_at"]
    assert result(auth_client.get(url(ds))) == {"columns": columns}
    renamed = {**saved, "name": "renamed", "created_by": "forged"}
    updated = result(save(auth_client, ds, [renamed]))["columns"]
    assert updated == [{**saved, "name": "renamed"}]
    ds.refresh_from_db()
    assert ds.metadata["kept"] == 7
    assert result(save(auth_client, ds, [])) == {"columns": []}
    assert result(auth_client.get(url(ds))) == {"columns": []}


@pytest.mark.parametrize(
    "columns",
    [
        [definition("1bad")],
        [definition("same"), definition("SAME")],
        [definition(path="output[")],
        [definition(kind="expression", expr="")],
        [definition(kind="expression", expr="__import__('os')")],
        [definition(kind="expression", expr="col.answer + 1")],
        [definition(unexpected=True)],
        [definition()] * 101,
    ],
)
def test_invalid_replacement_does_not_change_saved_columns(
    auth_client,
    organization,
    workspace,
    user,
    columns,
):
    ds, _, _ = seed(organization, workspace, user)
    before = result(save(auth_client, ds, [definition()]))
    assert save(auth_client, ds, columns).status_code == 400
    assert result(auth_client.get(url(ds))) == before


def test_other_workspace_and_other_tenant_are_not_found(
    auth_client,
    organization,
    workspace,
    user,
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    ds, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    other_org = Organization.objects.create(name="Other columns tenant")
    other_ws = Workspace.no_workspace_objects.create(
        organization=organization,
        name="Other columns workspace",
        created_by=user,
    )
    for change in ({"workspace": other_ws}, {"organization": other_org}):
        Dataset.no_workspace_objects.filter(pk=ds.pk).update(**change)
        assert auth_client.get(url(ds)).status_code == 404
        assert save(auth_client, ds, []).status_code == 404
        assert (
            auth_client.get(
                url(ds, True),
                {
                    "runs": str(run.pk),
                    "baseline": "none",
                },
            ).status_code
            == 404
        )
        Dataset.no_workspace_objects.filter(pk=ds.pk).update(
            organization=organization,
            workspace=workspace,
        )


def test_viewer_can_read_but_cannot_replace(
    auth_client,
    organization,
    workspace,
    user,
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    ds, _, _ = seed(organization, workspace, user)
    OrganizationMembership.no_workspace_objects.filter(
        user=user,
        organization=organization,
    ).update(level=Level.VIEWER, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=user,
        workspace=workspace,
    ).update(level=Level.WORKSPACE_VIEWER, role="workspace_viewer")
    assert result(auth_client.get(url(ds))) == {"columns": []}
    refused = save(auth_client, ds, [definition()])
    assert refused.status_code == 403
    assert refused.json()["result"] == (
        "Viewers can look at columns but not change them."
    )
    assert result(auth_client.get(url(ds))) == {"columns": []}


def test_values_preview_filter_sort_and_grid_share_one_evaluation(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    rid = str(run.pk)
    for index, example in enumerate(examples):
        record(run, example, latency_ms=index + 1)
    defs = result(
        save(
            auth_client,
            ds,
            [
                definition(),
                {"name": "elapsed", "kind": "expression", "expr": "latency_ms * 2"},
            ],
        )
    )["columns"]
    answer, elapsed = defs
    assert elapsed["type"] == "number"
    query = {
        "runs": rid,
        "baseline": "none",
        "filters": json.dumps([{"type": "expression", "expr": "col.elapsed > 2"}]),
        "sort": f"custom:{elapsed['id']}:{rid}:desc",
    }
    values = result(auth_client.get(url(ds, True), query))
    ids = [str(e.example_id) for e in reversed(examples[1:])]
    assert set(values) == {
        "columns",
        "example_ids",
        "row_orders",
        "values",
        "cell_errors",
        "errors",
    }
    assert values["example_ids"] == ids
    assert values["row_orders"] == {ids[0]: 2, ids[1]: 1}
    assert values["values"] == {
        ids[0]: {rid: {answer["id"]: "actual output", elapsed["id"]: 6}},
        ids[1]: {rid: {answer["id"]: "actual output", elapsed["id"]: 4}},
    }
    assert values["cell_errors"] == values["errors"] == {}
    grid_url = f"/model-hub/datasets/{ds.id}/results/"
    grid = result(auth_client.get(grid_url, {**query, "page_size": 1}))
    assert grid["total"] == 2
    assert grid["summary"]["custom_columns"] == defs
    assert grid["rows"][0]["results"][rid]["custom"] == values["values"][ids[0]][rid]
    draft = {"name": "preview", "kind": "expression", "expr": "1 / 0"}
    preview = result(
        auth_client.get(
            url(ds, True),
            {
                **query,
                "draft": json.dumps(draft),
            },
        )
    )
    assert preview["values"][ids[0]][rid] == {"draft": None}
    assert preview["cell_errors"][ids[0]][rid] == {
        "draft": "The expression could not be computed.",
    }
    assert result(auth_client.get(url(ds))) == {"columns": defs}
    changed = [{**answer, "path": "output.missing"}, elapsed]
    result(save(auth_client, ds, changed))
    after = result(auth_client.get(grid_url, {**query, "page_size": 1}))
    assert after["scope"]["selection_id"] != grid["scope"]["selection_id"]


def test_draft_and_missing_values_are_explicit(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user, 1)
    run = run_for(version, examples)
    query = {"runs": str(run.id), "baseline": "none"}
    assert auth_client.get(url(ds, True), {**query, "draft": "{"}).status_code == 400
    draft = definition(path="output.no_such_key")
    preview = result(
        auth_client.get(
            url(ds, True),
            {
                **query,
                "draft": json.dumps(draft),
            },
        )
    )
    eid, rid = str(examples[0].example_id), str(run.id)
    assert preview["values"] == {eid: {rid: {"draft": None}}}
    assert preview["cell_errors"] == {
        eid: {rid: {"draft": "No value at output.no_such_key."}},
    }
    assert result(auth_client.get(url(ds))) == {"columns": []}


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1 + 2 * 3", 7),
        ('lower("HELLO") contains "ell"', True),
        ('upper("hello") startswith "HE"', True),
        ("2 in (1, 2, 3)", True),
        ("not (2 > 3) and true", True),
        ("null is empty", True),
        ("coalesce(null, 4)", 4),
        ("max(1, abs(-3))", 3),
        ("round(1.234, 2)", 1.23),
    ],
)
def test_scalar_expression_values(text, expected):
    from model_hub.services.result_column_expressions import evaluate, parse

    assert evaluate(parse(text), lambda parts: None) == expected


@pytest.mark.parametrize(
    "text",
    [
        "1e999",
        "__import__('os')",
        "output.__class__()",
        "[x for x in y]",
        "1 ** 999",
        "x" * 2049,
        "(" * 30 + "1" + ")" * 30,
    ],
)
def test_invalid_expressions_are_refused(text):
    from model_hub.services.result_column_expressions import parse
    from model_hub.services.results_catalog import ResultsReadError

    with pytest.raises(ResultsReadError) as exc:
        parse(text)
    assert exc.value.status == 400


def test_unknown_draft_field_reports_error_without_saving(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user, 1)
    run = run_for(version, examples)
    draft = {"name": "preview", "kind": "expression", "expr": "unknown_field"}
    values = result(
        auth_client.get(
            url(ds, True),
            {
                "runs": str(run.id),
                "baseline": "none",
                "draft": json.dumps(draft),
            },
        )
    )
    refused = auth_client.get(
        f"/model-hub/datasets/{ds.id}/results/",
        {
            "runs": str(run.id),
            "baseline": "none",
            "filters": json.dumps([{"type": "expression", "expr": "unknown_field"}]),
        },
    )
    assert refused.status_code == 400
    assert refused.json()["result"] == "Unknown field “unknown_field”."
    assert values["errors"] == {"draft": "Unknown field “unknown_field”."}
    assert values["values"] == {
        str(examples[0].example_id): {str(run.id): {"draft": None}},
    }
    assert result(auth_client.get(url(ds))) == {"columns": []}


def test_values_refuse_runs_from_another_dataset(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, _, _ = seed(organization, workspace, user, 1)
    _, version, examples = seed(organization, workspace, user, 1)
    run = run_for(version, examples)
    response = auth_client.get(
        url(ds, True),
        {
            "runs": str(run.id),
            "baseline": "none",
        },
    )
    assert response.status_code == 404


def test_row_path_dependencies_and_null_last_sort(
    auth_client,
    organization,
    workspace,
    user,
):
    ds, version, examples = seed(organization, workspace, user)
    run = run_for(version, examples)
    rid = str(run.id)
    record(run, examples[0], latency_ms=1)
    record(run, examples[1], latency_ms=2)
    defs = result(
        save(
            auth_client,
            ds,
            [
                {"name": "bucket", "kind": "path", "path": "metadata.bucket"},
                {
                    "name": "label",
                    "kind": "expression",
                    "expr": "col.bucket + 1",
                    "applies_to": "row",
                },
                {"name": "elapsed", "kind": "expression", "expr": "latency_ms"},
            ],
        )
    )["columns"]
    bucket, label, elapsed = defs
    for direction, order in (("asc", [0, 1, 2]), ("desc", [1, 0, 2])):
        values = result(
            auth_client.get(
                url(ds, True),
                {
                    "runs": rid,
                    "baseline": "none",
                    "sort": f"custom:{elapsed['id']}:{rid}:{direction}",
                },
            )
        )
        assert values["example_ids"] == [str(examples[i].example_id) for i in order]
        for example in examples:
            assert values["values"][str(example.example_id)]["row"] == {
                bucket["id"]: example.metadata["bucket"],
                label["id"]: example.metadata["bucket"] + 1,
            }
