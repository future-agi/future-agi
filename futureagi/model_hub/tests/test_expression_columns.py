"""Expression previews and persisted columns share the authorized dataset rows."""

import hashlib
import json
import uuid

import pytest
from django.core.exceptions import ValidationError

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    Row,
    validate_column_metadata,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
    workspace_context,
)

PASSWORD = "synthetic-expression-password"


def _tenant(label):
    """A new organization with its own owner, default workspace and dataset."""
    clear_workspace_context()
    org = Organization.objects.create(name=f"Expression Org {label}")
    set_workspace_context(organization=org)
    user = User.objects.create_user(
        email=f"{label}-{uuid.uuid4().hex[:8]}@example.test",
        password=PASSWORD,
        name=f"Expression {label}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name=f"Expression Workspace {label}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    set_workspace_context(workspace=workspace, organization=org, user=user)
    dataset = Dataset.objects.create(
        name=f"{label}-only-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
    cells = [
        Cell.objects.create(
            dataset=dataset, row=row, column=column, value=f"{label}-value-{i}"
        )
        for i, row in enumerate(rows)
    ]
    clear_workspace_context()
    return {
        "org": org,
        "user": user,
        "workspace": workspace,
        "dataset": dataset,
        "column": column,
        "rows": rows,
        "cells": cells,
    }


def _client(tenant):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=tenant["user"])
    client.set_workspace(tenant["workspace"])
    return client


def _member(tenant, label, org_level, workspace_level, workspace_role):
    """A user of the tenant's organization with the given workspace level."""
    set_workspace_context(workspace=tenant["workspace"], organization=tenant["org"])
    org_role = OrganizationRoles.MEMBER if org_level >= Level.MEMBER else "Viewer"
    user = User.objects.create_user(
        email=f"expression-{label}-{uuid.uuid4().hex[:8]}@example.test",
        password=PASSWORD,
        name=label,
        organization=tenant["org"],
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=tenant["org"],
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=tenant["workspace"],
        defaults={
            "role": workspace_role,
            "level": workspace_level,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    clear_workspace_context()
    return user


@pytest.fixture
def scopes(db):
    a, b = _tenant("views-a"), _tenant("views-b")
    actors = {"owner": a, "foreign": b}
    for name, level in (("member", Level.MEMBER), ("viewer", Level.VIEWER)):
        user = _member(a, name, level, level, f"workspace_{name}")
        actors[name] = {**a, "user": user}
    clients = {key: _client(value) for key, value in actors.items()}
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


def path(tenant):
    return f"/model-hub/develops/{tenant['dataset'].id}/add_expression_column/"


def body(**extra):
    return {"new_column_name": "Length", "expr": "len(question)", **extra}


def post(client, tenant, **extra):
    return client.post(path(tenant), body(**extra), format="json")


def result(response):
    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    return response.json()["result"]


def cells(tenant, column_id):
    return list(
        Cell.no_workspace_objects.filter(
            dataset=tenant["dataset"], column_id=column_id, deleted=False
        )
        .order_by("row__order")
        .values_list("value", flat=True)
    )


@pytest.mark.django_db
class TestExpressionColumns:
    def test_preview_has_exact_shape_and_never_writes(self, scopes):
        a, _, clients = scopes
        before = Dataset.no_workspace_objects.get(pk=a["dataset"].pk)
        preview = result(post(clients["member"], a, dry_run=True))
        assert preview == {
            "data_type": "integer",
            "preview_results": [
                {
                    "row_id": str(row.id),
                    "row_number": index + 1,
                    "output": "15",
                    "status": "pass",
                    "error": None,
                }
                for index, row in enumerate(a["rows"])
            ],
        }
        after = Dataset.no_workspace_objects.get(pk=a["dataset"].pk)
        assert after.updated_at == before.updated_at
        assert after.column_order == before.column_order
        assert after.column_config == before.column_config
        assert Column.no_workspace_objects.filter(dataset=after).count() == 1
        assert Cell.no_workspace_objects.filter(dataset=after).count() == 2

    def test_create_persists_cells_config_order_and_config_readback(self, scopes):
        a, _, clients = scopes
        created = result(post(clients["member"], a, reads=[]))
        column = Column.no_workspace_objects.get(pk=created["column_id"])
        assert created == {
            "message": "Column added successfully",
            "column_id": str(column.id),
            "cells": 2,
            "data_type": "integer",
        }
        assert column.name == "Length"
        assert column.data_type == "integer"
        assert cells(a, column.id) == ["15", "15"]
        expected_config = {
            "kind": "expression",
            "new_column_name": "Length",
            "expr": "len(question)",
            "reads": [str(a["column"].id)],
        }
        assert column.metadata == expected_config
        a["dataset"].refresh_from_db()
        assert a["dataset"].column_order[-1] == str(column.id)
        assert a["dataset"].column_config[str(column.id)] == {
            "is_visible": True,
            "is_frozen": None,
        }
        config = result(
            clients["member"].get(f"/model-hub/columns/{column.id}/operation-config/")
        )
        assert config == {"column_id": str(column.id), "metadata": expected_config}
        table = result(
            clients["member"].get(
                f"/model-hub/develops/{a['dataset'].id}/get-dataset-table/",
                {"page_size": 100},
            )
        )
        projected = next(c for c in table["column_config"] if c["id"] == str(column.id))
        assert projected["metadata"]["kind"] == "expression"
        assert [row[str(column.id)]["cell_value"] for row in table["table"]] == [
            "15",
            "15",
        ]

    def test_materialized_cells_validate_and_support_annotation_saves(self, scopes):
        from model_hub.models.develop_annotations import Annotations

        a, _, clients = scopes
        created = result(post(clients["owner"], a))
        column_id = created["column_id"]
        fingerprint = hashlib.sha256(
            json.dumps(
                ["len(question)", {str(a["column"].id): "views-a-value-0"}],
                sort_keys=True,
                ensure_ascii=True,
            ).encode()
        ).hexdigest()
        with workspace_context(a["workspace"], organization=a["org"], user=a["user"]):
            cell = Cell.objects.get(column_id=column_id, row=a["rows"][0])
            assert cell.column_metadata == {"expression_input": fingerprint}
            cell.full_clean()
            cell.save(update_fields=["value"])
            annotation = Annotations.objects.create(
                name="Review expression output",
                organization=a["org"],
                workspace=a["workspace"],
                dataset=a["dataset"],
                responses=1,
                response_fields=[
                    {
                        "column_id": column_id,
                        "type": "plain_text",
                        "view": "default_open",
                        "edit": "editable",
                    }
                ],
            )
            annotation.assigned_users.add(a["user"])
        response = clients["owner"].post(
            f"/model-hub/annotations/{annotation.id}/update_cells/",
            {
                "response_field_values": [
                    {
                        "row_id": str(cell.row_id),
                        "column_id": column_id,
                        "value": "17",
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json() == {
            "status": True,
            "result": {"message": "Cells updated successfully"},
        }
        cell.refresh_from_db()
        assert cell.value == "17"
        assert cell.column_metadata == {"expression_input": fingerprint}
        Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="abc")
        rerun = result(post(clients["owner"], a, column_id=column_id, scope="changed"))
        assert rerun["cells"] == 1
        cell.refresh_from_db()
        assert cell.value == "3"
        updated = hashlib.sha256(
            json.dumps(
                ["len(question)", {str(a["column"].id): "abc"}],
                sort_keys=True,
                ensure_ascii=True,
            ).encode()
        ).hexdigest()
        assert cell.column_metadata == {"expression_input": updated}
        with workspace_context(a["workspace"], organization=a["org"], user=a["user"]):
            cell.full_clean()
            cell.save(update_fields=["value"])

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_other_tenant_cannot_read_or_write_expression_rows(self, scopes, dry_run):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        response = post(clients["foreign"], a, dry_run=dry_run)
        assert response.status_code == 404
        assert response.json() == {"status": False, "result": "Dataset not found"}
        assert Column.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1

    def test_viewer_can_preview_but_not_persist(self, scopes):
        a, _, clients = scopes
        preview = result(post(clients["viewer"], a, dry_run=True))
        assert preview["data_type"] == "integer"
        response = post(clients["viewer"], a)
        assert response.status_code == 403
        assert Column.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1

    @pytest.mark.parametrize(
        "expr,message",
        [
            ("", "Type an expression."),
            ("missing_column", "Unknown column “missing_column”"),
            ("question +", "Unexpected “+” at the end."),
            ("1 < 2 < 3", "Unexpected “<”. Join conditions with and / or."),
            (
                "sqrt(4)",
                "Unknown function “sqrt”. Functions: "
                "len, lower, upper, abs, round, min, max, coalesce.",
            ),
            ("question > 2", "“>” needs a number; question is text."),
            ("len()", "len() takes 1 value."),
            ("question[0]", "Unexpected “[”."),
            (
                "(" * 33 + "1" + ")" * 33,
                "Expression is nested too deeply (32 levels at most).",
            ),
        ],
    )
    def test_invalid_expression_refuses_without_partial_writes(
        self, scopes, expr, message
    ):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        response = post(clients["member"], a, expr=expr)
        assert response.status_code == 400
        assert response.json() == {"status": False, "result": message}
        assert Column.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1
        assert Cell.no_workspace_objects.filter(dataset=a["dataset"]).count() == 2

    @pytest.mark.parametrize(
        "extra",
        [
            {"unexpected": True},
            {"scope": "selected"},
            {"first_n_rows": 0},
            {"first_n_rows": 101},
            {"expr": "1" * 2001},
            {"column_id": "invalid"},
            {"reads": ["invalid"]},
        ],
    )
    def test_request_schema_is_strict(self, scopes, extra):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        response = post(clients["member"], a, **extra)
        assert response.status_code == 400
        assert response.json() == {
            "status": False,
            "result": "Invalid expression column request.",
        }

    def test_names_are_required_and_unique(self, scopes):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        for name, message in (
            ("", "Column name is required"),
            ("question", "A column named “question” already exists."),
        ):
            response = post(clients["member"], a, new_column_name=name)
            assert response.status_code == 400
            assert response.json() == {"status": False, "result": message}
        assert Column.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1

    @pytest.mark.parametrize(
        "expr,kind,output",
        [
            ("upper(question)", "text", "VIEWS-A-VALUE-0"),
            ('question contains "VALUE"', "boolean", "true"),
            (
                'question startswith "views" and not question is empty',
                "boolean",
                "true",
            ),
            ('question in ("views-a-value-0", "other")', "boolean", "true"),
            ("len(question) / 2", "float", "7.5"),
            ('coalesce(null, "", question)', "text", "views-a-value-0"),
            ("round(-1.5)", "integer", "-1"),
            ("1 / 0", "text", "null"),
            ('null != "a"', "boolean", "false"),
            ('null not contains "a"', "boolean", "false"),
            ('null not in ("a")', "boolean", "false"),
            ("min(3, 1, 2) + max(1, 2)", "integer", "3"),
            ("len(question) >= 15", "boolean", "true"),
        ],
    )
    def test_grid_language_values_match_preview(self, scopes, expr, kind, output):
        a, _, clients = scopes
        preview = result(
            post(clients["member"], a, expr=expr, dry_run=True, first_n_rows=1)
        )
        assert preview["data_type"] == kind
        assert preview["preview_results"] == [
            {
                "row_id": str(a["rows"][0].id),
                "row_number": 1,
                "output": output,
                "status": "pass",
                "error": None,
            }
        ]

    def test_deleted_rows_and_columns_are_never_inputs(self, scopes):
        a, _, clients = scopes
        a["rows"][1].deleted = True
        a["rows"][1].save(update_fields=["deleted"])
        created = result(post(clients["member"], a))
        assert created["cells"] == 1
        assert cells(a, created["column_id"]) == ["15"]
        Column.no_workspace_objects.filter(pk=a["column"].pk).update(deleted=True)
        response = post(clients["member"], a, dry_run=True)
        assert response.status_code == 400
        assert response.json()["result"] == "Unknown column “question”"

    def test_changed_and_failed_scopes_preserve_unselected_cells(self, scopes):
        a, _, clients = scopes
        created = result(post(clients["member"], a))
        column_id = created["column_id"]
        unchanged = result(
            post(clients["member"], a, column_id=column_id, scope="changed")
        )
        assert unchanged == {
            "message": "No rows match that scope",
            "column_id": column_id,
            "scope": "changed",
            "rows": 0,
            "cells": 0,
            "name": "Length",
            "data_type": "integer",
        }
        Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="abc")
        changed = result(
            post(clients["member"], a, column_id=column_id, scope="changed")
        )
        assert changed["cells"] == 1
        assert changed["message"] == "Re-running 1 row"
        assert cells(a, column_id) == ["3", "15"]
        Cell.no_workspace_objects.filter(column_id=column_id, row=a["rows"][1]).update(
            status="error", value=None
        )
        failed = result(
            post(
                clients["member"],
                a,
                column_id=column_id,
                scope="failed",
                expr="len(question) + 1",
                new_column_name="New length",
            )
        )
        assert failed["cells"] == 1
        assert failed["name"] == "New length"
        assert cells(a, column_id) == ["3", "16"]
        all_rows = result(
            post(
                clients["member"],
                a,
                column_id=column_id,
                scope="all",
                expr="len(question) + 1",
                new_column_name="New length",
            )
        )
        assert all_rows["cells"] == 2
        assert cells(a, column_id) == ["4", "16"]

    def test_edit_rejects_foreign_static_and_self_references(self, scopes):
        a, b, clients = scopes
        created = result(post(clients["member"], a))
        for column_id in (str(a["column"].id), str(b["column"].id), str(uuid.uuid4())):
            response = post(clients["member"], a, column_id=column_id)
            assert response.status_code == 404
            assert response.json()["result"] == "Expression column not found"
        response = post(
            clients["member"],
            a,
            column_id=created["column_id"],
            expr="Length + 1",
            dry_run=True,
        )
        assert response.status_code == 400
        assert response.json()["result"] == "Unknown column “Length”"
        assert cells(a, created["column_id"]) == ["15", "15"]

    def test_empty_dataset_validates_names_and_returns_text_type(self, scopes):
        a, _, clients = scopes
        Row.no_workspace_objects.filter(dataset=a["dataset"]).update(deleted=True)
        preview = result(post(clients["member"], a, dry_run=True))
        assert preview == {"data_type": "text", "preview_results": []}
        created = result(post(clients["member"], a))
        assert created["cells"] == 0
        assert created["data_type"] == "text"

    def test_quoted_names_and_json_paths_read_only_cell_values(self, scopes):
        a, _, clients = scopes
        with workspace_context(a["workspace"], organization=a["org"], user=a["user"]):
            column = Column.objects.create(
                dataset=a["dataset"],
                name="Data object",
                data_type="json",
                source="OTHERS",
            )
            Cell.objects.create(
                dataset=a["dataset"],
                row=a["rows"][0],
                column=column,
                value='{"items": ["hello"]}',
            )
        preview = result(
            post(
                clients["member"],
                a,
                expr="len(`Data object`.items.0)",
                dry_run=True,
                first_n_rows=1,
            )
        )
        assert preview["preview_results"][0]["output"] == "5"
        assert preview["data_type"] == "integer"

    def test_deleted_dataset_is_not_found(self, scopes):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
        response = post(clients["member"], a)
        assert response.status_code == 404
        assert response.json() == {"status": False, "result": "Dataset not found"}

    def test_output_limit_rolls_back_the_column_and_cells(self, scopes):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(
            value="a" * (1024 * 1024 + 1)
        )
        before = Dataset.no_workspace_objects.get(pk=a["dataset"].pk)
        response = post(clients["member"], a, expr="question")
        assert response.status_code == 400
        assert response.json() == {
            "status": False,
            "result": "Expression output exceeds 1 MiB.",
        }
        assert Column.no_workspace_objects.filter(dataset=before).count() == 1
        assert Cell.no_workspace_objects.filter(dataset=before).count() == 2
        after = Dataset.no_workspace_objects.get(pk=before.pk)
        assert after.column_config == before.column_config
        assert after.column_order == before.column_order

    def test_role_aliases_derive_dependencies_on_the_server(self, scopes):
        a, b, clients = scopes
        Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
            column_config={str(a["column"].id): {"role": "input"}}
        )
        created = result(
            post(
                clients["member"],
                a,
                expr="len(input.question)",
                reads=[str(b["column"].id)],
            )
        )
        column = Column.no_workspace_objects.get(pk=created["column_id"])
        assert column.metadata["reads"] == [str(a["column"].id)]
        assert cells(a, column.id) == ["15", "15"]

    def test_workspace_viewer_with_organization_membership_cannot_write(self, scopes):
        a, _, clients = scopes
        result(post(clients["member"], a, dry_run=True))
        user = _member(
            a,
            "expression-reader",
            Level.MEMBER,
            Level.WORKSPACE_VIEWER,
            "workspace_viewer",
        )
        assert user.can_write_to_workspace(a["workspace"]) is False
        client = _client({**a, "user": user})
        try:
            assert result(post(client, a, dry_run=True))["data_type"] == "integer"
            response = post(client, a)
            assert response.status_code == 403
            assert response.json() == {
                "status": False,
                "result": "Workspace write access required.",
            }
        finally:
            client.stop_workspace_injection()
        assert Column.no_workspace_objects.filter(dataset=a["dataset"]).count() == 1

    @pytest.mark.parametrize(
        "expr,output",
        [
            ("row", "1"),
            ("row + 10", "11"),
            ("len(tags)", "0"),
            ("split is empty", "true"),
            ("QUESTION = question", "true"),
            ('tags not in ("urgent")', "true"),
            ("coalesce(pass, 1)", "1"),
            ('"a" in "CAT"', "true"),
            ('"a" not in "CAT"', "false"),
            ('"Passed" = pass', "false"),
            ('"PASS" = pass', "true"),
        ],
    )
    def test_row_fields_and_word_values(self, scopes, expr, output):
        a, _, clients = scopes
        preview = result(post(clients["member"], a, expr=expr, dry_run=True))
        assert preview["preview_results"][0]["output"] == output

    @pytest.mark.parametrize(
        "expr,message",
        [
            ("question and", "Unexpected “and” at the end."),
            ("and", "Expected a value, found “and”."),
            ("len(", "Missing “)”."),
            ("(row", "Missing “)”."),
            ("question is", "Unexpected “is” at the end."),
            ("question is not", "Unexpected “is not” at the end."),
            ("question is true", "Write “is empty” or “is not empty”."),
            ("question in ()", "Expected a value after “in”."),
            ("question in (len(question))", "Expected “)” or “,”, found “(”."),
            ("question in (unknown)", 'Text goes in quotes: "unknown".'),
            (
                "question = unknown",
                'Unknown field “unknown”. Text goes in quotes: "unknown".',
            ),
            ("min()", "min() takes at least 1 value."),
            ("12abc", "“12abc” is not a number or a name."),
            ("`question", "Missing closing back quote (`)."),
            ("question.", "Expected a field name after “question.”."),
            ("question.+", "Expected a field name after “.”, found “+”."),
            ("len(,)", "Expected a value, found “,”."),
            ("row > pass", "“>” needs a number; “pass” is a word."),
            ("#2B.question", "“question” is a row field; remove the run before it."),
            ("queston", "Unknown column “queston”. Did you mean question?"),
        ],
    )
    def test_frontend_parser_error_messages(self, scopes, expr, message):
        a, _, clients = scopes
        response = post(clients["member"], a, expr=expr, dry_run=True)
        assert response.status_code == 400
        assert response.json() == {"status": False, "result": message}

    @pytest.mark.parametrize(
        "source",
        [
            SourceChoices.EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.OPTIMISATION_EVALUATION.value,
        ],
    )
    def test_eval_verdicts_are_not_execution_status(self, scopes, source):
        a, _, clients = scopes
        if source == SourceChoices.EXPERIMENT_EVALUATION.value:
            # Experiment results are readable on snapshots, not build grids.
            Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
                source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value
            )
        Column.no_workspace_objects.filter(pk=a["column"].pk).update(
            source=source, data_type="boolean"
        )
        Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="Failed")
        Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(value="true")
        for index, (expr, expected) in enumerate(
            (
                ("question = fail", ["true", "false"]),
                ("question = pass", ["false", "true"]),
                ("question.verdict", ["fail", "pass"]),
                ("question in (fail, error)", ["true", "false"]),
                ('question.verdict = "pass"', ["false", "true"]),
                ("question >= 0.5", ["false", "true"]),
            )
        ):
            preview = result(post(clients["member"], a, expr=expr, dry_run=True))
            assert [c["output"] for c in preview["preview_results"]] == expected
            created = result(
                post(
                    clients["member"], a, expr=expr, new_column_name=f"Verdict {index}"
                )
            )
            assert cells(a, created["column_id"]) == expected
        response = post(clients["member"], a, expr="question > fail", dry_run=True)
        assert response.status_code == 400
        assert response.json()["result"] == (
            "“>” needs a number; question is pass / fail. Try question = fail."
        )
        Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(status="error")
        preview = result(
            post(clients["member"], a, expr="question = fail", dry_run=True)
        )
        assert [c["output"] for c in preview["preview_results"]] == ["false", "false"]

    def test_builtin_dependencies_rerun_after_tags_and_splits_change(self, scopes):
        a, _, clients = scopes
        created = result(post(clients["member"], a, expr="len(tags) + len(split)"))
        Row.no_workspace_objects.filter(pk=a["rows"][0].pk).update(
            metadata={"tags": "urgent, review"}
        )
        train = DatasetSplit.objects.create(dataset=a["dataset"], name="train")
        DatasetSplitMembership.objects.create(split=train, row=a["rows"][0])
        updated = result(
            post(
                clients["member"],
                a,
                expr="len(tags) + len(split)",
                column_id=created["column_id"],
                scope="changed",
            )
        )
        assert updated["cells"] == 1
        assert cells(a, created["column_id"]) == ["3", "0"]
        preview = result(post(clients["member"], a, expr="id", dry_run=True))
        assert [c["output"] for c in preview["preview_results"]] == [
            str(row.id) for row in a["rows"]
        ]


@pytest.mark.parametrize(
    "metadata",
    [
        {"expression_input": "a" * 64},
        {"audio_duration_seconds": 0.0},
        {"expression_input": "a" * 64, "audio_duration_seconds": 1.5},
    ],
)
@pytest.mark.parametrize("as_json", [False, True])
def test_cell_metadata_accepts_expression_and_audio_shapes(metadata, as_json):
    value = json.dumps(metadata) if as_json else metadata
    assert validate_column_metadata(value) is None


@pytest.mark.parametrize(
    "metadata",
    [
        {"expression_input": ""},
        {"expression_input": "g" * 64},
        {"expression_input": "a" * 63},
        {"expression_input": 123},
        {"expression_input": None},
        {"expression_input": "a" * 64, "audio_duration_seconds": -1},
        {"expression_input": "a" * 64, "audio_duration_seconds": None},
        {"audio_duration_seconds": -1},
    ],
)
def test_cell_metadata_rejects_invalid_fingerprints_and_audio(metadata):
    with pytest.raises(ValidationError, match="Invalid column_metadata format"):
        validate_column_metadata(metadata)
