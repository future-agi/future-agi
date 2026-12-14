"""Live Postgres upgrade-safety tests for datasets and eval templates (OME-2324).

Covers:
- #5343: classify_legacy_error_text + 500-row keyset migration 0135 scrubbing
  secret-bearing failed API-column cells & reconciling Completed columns
- #7000: Tolerant EvalTemplate visibility queries preserving legacy built-ins
  with stray workspaces and null-workspace org templates without cross-tenant leaks
"""

from __future__ import annotations

import importlib
import json
import uuid
from types import SimpleNamespace

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from model_hub.models.choices import OwnerChoices
from model_hub.utils.api_column_errors import classify_legacy_error_text
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from tfc.tests.app_rollback import migrate_from_state, unapply_app_from


def test_5343_classify_legacy_error_text_never_retains_secrets():
    """Legacy raw error strings map to safe structured codes with zero secret leakage."""
    cases = [
        (
            "401 Client Error: Unauthorized for url: https://api.example.com/v1?api_key=sk-FAKE-UPG-1",
            "http_error",
            401,
        ),
        (
            "HTTP 502 Bad Gateway https://internal.local/?token=sk-FAKE-UPG-2",
            "http_error",
            502,
        ),
        (
            "HTTPSConnectionPool: Read timed out. (token=sk-FAKE-UPG-3)",
            "timeout",
            None,
        ),
        ("SSLError: CERTIFICATE_VERIFY_FAILED key=sk-FAKE-UPG-4", "tls_error", None),
        (
            "Max retries exceeded: Connection refused https://secret:sk-FAKE-UPG-5@host",
            "connection_error",
            None,
        ),
        ("JSONDecodeError: Expecting value sk-FAKE-UPG-6", "invalid_json", None),
        ("URL body exceeds 10MB sk-FAKE-UPG-7", "response_too_large", None),
        (
            "The API URL must be an http or https address with a host.",
            "request_invalid",
            None,
        ),
        (
            "The selected secret was not found.",
            "secret_unavailable",
            None,
        ),
        ("Arbitrary crash with sk-FAKE-UPG-8", "unexpected", None),
        ("", "unexpected", None),
    ]
    for raw_text, expected_code, expected_status in cases:
        err = classify_legacy_error_text(raw_text)
        assert err.code == expected_code
        assert err.status_code == expected_status
        assert "sk-FAKE-UPG" not in err.message
        payload = err.value_infos()
        assert "sk-FAKE-UPG" not in json.dumps(payload)


@pytest.mark.django_db(transaction=True)
def test_0135_scrubs_legacy_api_cells_in_500_row_batches_and_reconciles_columns():
    """#5343: 0135 scrubs >500 legacy cells (both JSON-string & dict fingerprints) and reconciles columns."""
    from accounts.models import Organization

    mig0135 = importlib.import_module(
        "model_hub.migrations.0135_backfill_api_column_failed_cells"
    )
    uid = uuid.uuid4().hex[:10]
    org = Organization.objects.create(
        name=f"ds-org-{uid}",
        display_name=f"DS Org {uid}",
    )

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    assert not executor.loader.detect_conflicts()

    state = unapply_app_from(
        executor, ("model_hub", "0135_backfill_api_column_failed_cells")
    )
    try:
        old_apps = state.apps
        OldDataset = old_apps.get_model("model_hub", "Dataset")
        OldColumn = old_apps.get_model("model_hub", "Column")
        OldRow = old_apps.get_model("model_hub", "Row")
        OldCell = old_apps.get_model("model_hub", "Cell")

        dataset = OldDataset._base_manager.create(
            name=f"upg-5343-{uid}",
            organization_id=org.pk,
        )
        col_partial = OldColumn._base_manager.create(
            name="api_partial",
            data_type="text",
            dataset_id=dataset.pk,
            source="api_call",
            status="Completed",
        )
        col_failed = OldColumn._base_manager.create(
            name="cond_failed",
            data_type="text",
            dataset_id=dataset.pk,
            source="conditional",
            status="Completed",
        )
        col_running = OldColumn._base_manager.create(
            name="api_running",
            data_type="text",
            dataset_id=dataset.pk,
            source="api_call",
            status="Running",
        )

        rows = [
            OldRow(id=uuid.uuid4(), dataset_id=dataset.pk, order=idx)
            for idx in range(565)
        ]
        OldRow._base_manager.bulk_create(rows, batch_size=200)

        cells = []
        for idx in range(520):
            fingerprint = (
                json.dumps({"response_status": 400})
                if idx % 2 == 0
                else {"response_status": 400}
            )
            cells.append(
                OldCell(
                    id=uuid.uuid4(),
                    dataset_id=dataset.pk,
                    column_id=col_partial.pk,
                    row_id=rows[idx].id,
                    status="pass",
                    value=f"500 Server Error: https://api.example.com?key=sk-FAKE-UPG-{idx}",
                    value_infos=fingerprint,
                )
            )
        r1_id = uuid.uuid4()
        cells.append(
            OldCell(
                id=r1_id,
                dataset_id=dataset.pk,
                column_id=col_partial.pk,
                row_id=rows[520].id,
                status="pass",
                value="healthy-result",
                value_infos={"response_status": 200},
            )
        )
        r4_id = uuid.uuid4()
        cells.append(
            OldCell(
                id=r4_id,
                dataset_id=dataset.pk,
                column_id=col_partial.pk,
                row_id=rows[521].id,
                status="error",
                value=None,
                value_infos={"reason": "existing"},
            )
        )
        r5_id = uuid.uuid4()
        cells.append(
            OldCell(
                id=r5_id,
                dataset_id=dataset.pk,
                column_id=col_partial.pk,
                row_id=rows[522].id,
                status="pass",
                value="redirected-body",
                value_infos={"response_status": 302},
            )
        )
        for idx in range(35):
            cells.append(
                OldCell(
                    id=uuid.uuid4(),
                    dataset_id=dataset.pk,
                    column_id=col_failed.pk,
                    row_id=rows[523 + idx].id,
                    status="pass",
                    value=f"Read timed out (token=sk-FAKE-UPG-cond-{idx})",
                    value_infos=json.dumps({"response_status": 400}),
                )
            )
        for idx in range(5):
            cells.append(
                OldCell(
                    id=uuid.uuid4(),
                    dataset_id=dataset.pk,
                    column_id=col_running.pk,
                    row_id=rows[558 + idx].id,
                    status="pass",
                    value=f"SSLError: CERTIFICATE_VERIFY_FAILED sk-FAKE-UPG-run-{idx}",
                    value_infos={"response_status": 400},
                )
            )
        OldCell._base_manager.bulk_create(cells, batch_size=200)

        executor.loader.build_graph()
        state = migrate_from_state(
            executor,
            [("model_hub", "0135_backfill_api_column_failed_cells")],
            state,
        )
        NewCell = state.apps.get_model("model_hub", "Cell")
        NewColumn = state.apps.get_model("model_hub", "Column")

        assert (
            NewCell._base_manager.filter(
                dataset_id=dataset.pk, value__contains="sk-FAKE-UPG"
            ).count()
            == 0
        )
        assert (
            NewCell._base_manager.filter(dataset_id=dataset.pk, status="error").count()
            == 561
        )
        sample_migrated = NewCell._base_manager.get(pk=cells[0].id)
        assert sample_migrated.status == "error"
        assert sample_migrated.value is None
        parsed_info = json.loads(sample_migrated.value_infos)
        assert parsed_info["error_code"] == "http_error"
        assert parsed_info["response_status"] == 500
        assert parsed_info["migrated"] == "legacy_pass_error"

        r1 = NewCell._base_manager.get(pk=r1_id)
        assert r1.status == "pass" and r1.value == "healthy-result"
        r4 = NewCell._base_manager.get(pk=r4_id)
        assert r4.status == "error" and r4.value_infos == {"reason": "existing"}
        r5 = NewCell._base_manager.get(pk=r5_id)
        assert r5.status == "pass" and r5.value == "redirected-body"

        assert (
            NewColumn._base_manager.get(pk=col_partial.pk).status == "PartialCompleted"
        )
        assert NewColumn._base_manager.get(pk=col_failed.pk).status == "Failed"
        assert NewColumn._base_manager.get(pk=col_running.pk).status == "Running"

        with connection.schema_editor() as editor:
            mig0135.backfill_api_column_failed_cells(state.apps, editor)
        assert (
            NewColumn._base_manager.get(pk=col_partial.pk).status == "PartialCompleted"
        )
        assert NewColumn._base_manager.get(pk=col_failed.pk).status == "Failed"
        assert NewColumn._base_manager.get(pk=col_running.pk).status == "Running"
    finally:
        executor.loader.build_graph()
        executor.migrate(latest)


@pytest.mark.django_db
def test_0135_interrupted_run_never_leaves_converted_cells_under_completed_column(
    monkeypatch,
):
    """#5343: 0135 is non-atomic; a run that dies mid-walk and is re-run still
    ends with every affected Completed column PartialCompleted or Failed."""
    from django.apps import apps as live_apps

    from accounts.models import Organization
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

    mig0135 = importlib.import_module(
        "model_hub.migrations.0135_backfill_api_column_failed_cells"
    )
    uid = uuid.uuid4().hex[:10]
    org = Organization.objects.create(name=f"ds-int-{uid}", display_name=uid)
    dataset = Dataset._base_manager.create(
        name=f"upg-5343-int-{uid}", organization_id=org.pk
    )

    def make_column(name, source="api_call"):
        return Column._base_manager.create(
            name=name,
            data_type="text",
            dataset_id=dataset.pk,
            source=source,
            status="Completed",
        )

    # All-legacy column whose cells all land in the first committed batch.
    col_a = make_column("all_legacy_first_batch")
    # All-legacy column whose cells span two batches.
    col_c = make_column("all_legacy_two_batches", source="conditional")
    # Legacy cells plus a healthy pass cell with NULL / [] value_infos.
    col_b = make_column("legacy_plus_null_infos_pass")
    col_d = make_column("legacy_plus_empty_list_infos_pass")

    def ordered_id(prefix, n):
        return uuid.UUID(f"{prefix}-0000-4000-8000-{n:012d}")

    legacy = json.dumps({"response_status": 400})
    plan = [
        (ordered_id("00000000", 1), col_a, legacy),
        (ordered_id("00000000", 2), col_a, {"response_status": 400}),
        (ordered_id("10000000", 1), col_c, legacy),
        (ordered_id("10000000", 2), col_c, legacy),
        (ordered_id("10000000", 3), col_c, {"response_status": 400}),
        (ordered_id("f0000000", 1), col_b, legacy),
        (ordered_id("f0000000", 2), col_b, legacy),
        (ordered_id("f1000000", 1), col_d, {"response_status": 400}),
    ]
    healthy = [(col_b, None), (col_d, [])]
    rows = [
        Row(id=uuid.uuid4(), dataset_id=dataset.pk, order=idx)
        for idx in range(len(plan) + len(healthy))
    ]
    Row._base_manager.bulk_create(rows)
    cells = [
        Cell(
            id=cell_id,
            dataset_id=dataset.pk,
            column_id=col.pk,
            row_id=rows[idx].id,
            status="pass",
            value=f"401 Client Error: https://api.example.com?key=sk-FAKE-UPG-int-{idx}",
            value_infos=infos,
        )
        for idx, (cell_id, col, infos) in enumerate(plan)
    ]
    healthy_ids = []
    for offset, (col, infos) in enumerate(healthy):
        healthy_ids.append(uuid.uuid4())
        cells.append(
            Cell(
                id=healthy_ids[-1],
                dataset_id=dataset.pk,
                column_id=col.pk,
                row_id=rows[len(plan) + offset].id,
                status="pass",
                value="healthy-result",
                value_infos=infos,
            )
        )
    Cell._base_manager.bulk_create(cells)
    editor = SimpleNamespace(connection=connection)

    def status(col):
        return Column._base_manager.get(pk=col.pk).status

    # Batches of 2 cells: [a1 a2] [c1 c2] [c3 b1] [b2 d1]. Die inside the
    # second batch, after its cell update and before its commit.
    original_reconcile = mig0135._reconcile_completed_columns
    calls = {"n": 0}

    def reconcile_then_crash(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated interruption")
        return original_reconcile(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(mig0135, "BATCH_SIZE", 2)
        patch.setattr(mig0135, "_reconcile_completed_columns", reconcile_then_crash)
        with pytest.raises(RuntimeError, match="simulated interruption"):
            mig0135.backfill_api_column_failed_cells(live_apps, editor)

    # First batch committed with its column status; the second rolled back whole.
    assert set(
        Cell._base_manager.filter(dataset_id=dataset.pk, status="error").values_list(
            "id", flat=True
        )
    ) == {plan[0][0], plan[1][0]}
    assert status(col_a) == "Failed"
    assert status(col_c) == "Completed"
    for col in (col_a, col_b, col_c, col_d):
        if status(col) == "Completed":
            assert not Cell._base_manager.filter(
                column_id=col.pk, status="error"
            ).exists()

    with monkeypatch.context() as patch:
        patch.setattr(mig0135, "BATCH_SIZE", 2)
        mig0135.backfill_api_column_failed_cells(live_apps, editor)

    assert Cell._base_manager.filter(
        dataset_id=dataset.pk, status="error"
    ).count() == len(plan)
    assert not Cell._base_manager.filter(
        dataset_id=dataset.pk, value__contains="sk-FAKE-UPG"
    ).exists()
    assert set(
        Cell._base_manager.filter(dataset_id=dataset.pk, status="pass").values_list(
            "id", flat=True
        )
    ) == set(healthy_ids)
    assert status(col_a) == "Failed"
    assert status(col_c) == "Failed"
    assert status(col_b) == "PartialCompleted"
    assert status(col_d) == "PartialCompleted"


@pytest.mark.django_db
def test_7000_eval_template_visibility_matrix_preserves_legacy_shapes():
    """#7000: Legacy built-ins with stray workspace and null-workspace org rows remain visible without tenant leaks."""
    from accounts.models import Organization, User, Workspace
    from model_hub.models.evals_metric import EvalTemplate

    uid = uuid.uuid4().hex[:10]
    user = User.objects.create(
        email=f"et-{uid}@example.com", name=f"et-{uid}", password="!"
    )
    org1 = Organization.objects.create(name=f"et-org1-{uid}", display_name="Org 1")
    org2 = Organization.objects.create(name=f"et-org2-{uid}", display_name="Org 2")
    ws1a = Workspace.objects.create(
        name=f"ws1a-{uid}",
        display_name="WS 1A",
        description="ws1a",
        organization=org1,
        created_by=user,
    )
    ws1b = Workspace.objects.create(
        name=f"ws1b-{uid}",
        display_name="WS 1B",
        description="ws1b",
        organization=org1,
        created_by=user,
    )
    ws2 = Workspace.objects.create(
        name=f"ws2-{uid}",
        display_name="WS 2",
        description="ws2",
        organization=org2,
        created_by=user,
    )

    t_builtin_clean = EvalTemplate.objects.create(
        name=f"builtin-clean-{uid}",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
    )
    t_builtin_stray_ws = EvalTemplate.objects.create(
        name=f"builtin-stray-ws-{uid}",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=ws2,
    )
    t_org1_ws1a = EvalTemplate.objects.create(
        name=f"org1-ws1a-{uid}",
        owner=OwnerChoices.USER.value,
        organization=org1,
        workspace=ws1a,
    )
    t_org1_null_ws = EvalTemplate.objects.create(
        name=f"org1-null-ws-{uid}",
        owner=OwnerChoices.USER.value,
        organization=org1,
        workspace=None,
    )
    t_org1_ws1b = EvalTemplate.objects.create(
        name=f"org1-ws1b-{uid}",
        owner=OwnerChoices.USER.value,
        organization=org1,
        workspace=ws1b,
    )
    t_org2_ws2 = EvalTemplate.objects.create(
        name=f"org2-ws2-{uid}",
        owner=OwnerChoices.USER.value,
        organization=org2,
        workspace=ws2,
    )
    t_org2_null_ws = EvalTemplate.objects.create(
        name=f"org2-null-ws-{uid}",
        owner=OwnerChoices.USER.value,
        organization=org2,
        workspace=None,
    )
    t_orphan_user = EvalTemplate.objects.create(
        name=f"orphan-user-{uid}",
        owner=OwnerChoices.USER.value,
        organization=None,
        workspace=None,
    )

    seeded_ids = {
        t_builtin_clean.id,
        t_builtin_stray_ws.id,
        t_org1_ws1a.id,
        t_org1_null_ws.id,
        t_org1_ws1b.id,
        t_org2_ws2.id,
        t_org2_null_ws.id,
        t_orphan_user.id,
    }
    base = EvalTemplate.objects.filter(id__in=seeded_ids)

    visible_1a = set(
        base.filter(visible_eval_template_q(org1.id, ws1a.id)).values_list(
            "id", flat=True
        )
    )
    assert visible_1a == {
        t_builtin_clean.id,
        t_builtin_stray_ws.id,
        t_org1_ws1a.id,
        t_org1_null_ws.id,
    }

    visible_1_null = set(
        base.filter(visible_eval_template_q(org1.id, None)).values_list("id", flat=True)
    )
    assert visible_1_null == {
        t_builtin_clean.id,
        t_builtin_stray_ws.id,
        t_org1_null_ws.id,
    }

    visible_anon = set(
        base.filter(visible_eval_template_q(None, None)).values_list("id", flat=True)
    )
    assert visible_anon == {t_builtin_clean.id, t_builtin_stray_ws.id}
