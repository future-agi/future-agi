"""Follow-up regression tests: org and workspace mutexes take FOR NO KEY UPDATE.

Foreign keys in Django are DEFERRABLE INITIALLY DEFERRED, so PostgreSQL checks
them at COMMIT with FOR KEY SHARE on the referenced parent row. A plain
SELECT ... FOR UPDATE on ``accounts_organization`` or ``accounts_workspace``
conflicts with FOR KEY SHARE, so two concurrent transactions — one holding the
organization row while inserting a workspace-owned row, and one holding the
workspace row while inserting an organization-owned row — deadlock at COMMIT.

Switching non-key-mutating, non-deleting parent row locks to
``select_for_update(no_key=True)`` keeps full write serialization while
allowing concurrent COMMIT foreign-key checks to proceed without deadlocking.
"""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views.workspace import WorkspaceManagementView
from agentcc.services.deployment_grants import revoke_workspace_grants
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.usage.models.custom_billing import (
    CustomContractInvoice,
    OrganizationBillingContract,
)
from ee.usage.services.scoped_credits import (
    consume_scoped_credits,
    mark_contract_invoice_paid,
)
from integrations.models import IntegrationConnection
from integrations.services import github_app
from model_hub.models.api_key import ApiKey
from model_hub.models.dataset_folders import DatasetFolder
from model_hub.services import dataset_folders
from model_hub.views.dataset_share import _workspace as dataset_share_workspace
from model_hub.views.run_prompt import ApiKeyViewSet
from simulate.services.rl_sessions import _lock_organization_claims
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.feed_escalation import FeedEscalationPolicy
from tracer.services.feed_escalation_settings import lock_policy

pytestmark = pytest.mark.django_db(transaction=True)


def _make_tenant():
    tag = uuid4().hex[:8]
    org = Organization.objects.create(name=f"lock-fu-org-{tag}")
    default_ws = Workspace.objects.create(
        name=f"lock-fu-default-{tag}",
        organization=org,
        is_active=True,
        is_default=True,
    )
    ws = Workspace.objects.create(
        name=f"lock-fu-ws-{tag}",
        organization=org,
        is_active=True,
        is_default=False,
    )
    user = User.objects.create_user(
        email=f"lock-fu-{tag}@example.com",
        password="test-password-123",
        name="Lock Followup Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    org_mem = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    for target_ws in (default_ws, ws):
        WorkspaceMembership.no_workspace_objects.create(
            workspace=target_ws,
            user=user,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=org_mem,
            is_active=True,
        )
    return org, default_ws, ws, user


def _pause_after_insert(table, barrier):
    """Hold the transaction open right after its first INSERT into ``table``."""
    paused = []

    def wrapper(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not paused and sql.startswith(f'INSERT INTO "{table}"'):
            paused.append(True)
            barrier.wait(timeout=15)
        return result

    return wrapper


def _outcome(call, table, barrier):
    close_old_connections()
    try:
        with connection.execute_wrapper(_pause_after_insert(table, barrier)):
            call()
        return "committed"
    except Exception as error:  # Report a deadlock or other DB failure as data.
        return f"failed: {type(error).__name__}: {error}".splitlines()[0]
    finally:
        close_old_connections()


def _parent_locks(captured, table):
    return [
        query["sql"]
        for query in captured
        if f'FROM "{table}"' in query["sql"] and " FOR " in query["sql"]
    ]


def _in_transaction(call):
    with transaction.atomic():
        return call()


def test_github_save_and_dataset_folder_create_commit_concurrently():
    """Two real PostgreSQL connections lock org vs workspace and cross-reference
    each other's parent at COMMIT without deadlocking."""
    assert connection.vendor == "postgresql", "requires PostgreSQL row locks"

    org, _default_ws, ws, user = _make_tenant()
    barrier = Barrier(2)
    installation_id = f"inst-{uuid4().hex[:8]}"
    folder_path = f"lock-fu-folder-{uuid4().hex[:8]}"

    def save_github_connection():
        github_app._save_connection(
            organization=org,
            workspace=ws,
            user=user,
            installation_id=installation_id,
            account="lock-fu-acct",
            suspended=False,
        )

    def create_dataset_folder():
        req = SimpleNamespace(organization=org, workspace=ws, user=user)
        with transaction.atomic():
            dataset_folders.create_folder(req, folder_path)

    with (
        patch("integrations.services.github_app.forget_repositories"),
        patch(
            "integrations.services.github_app.CredentialManager.encrypt",
            return_value=b"synthetic-encrypted",
        ),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        # _save_connection locks accounts_organization and inserts an
        # IntegrationConnection referencing accounts_workspace; create_folder
        # locks accounts_workspace and inserts a DatasetFolder referencing
        # accounts_organization. Both pause after INSERT, then both COMMIT.
        github_done = pool.submit(
            _outcome,
            save_github_connection,
            IntegrationConnection._meta.db_table,
            barrier,
        )
        folder_done = pool.submit(
            _outcome,
            create_dataset_folder,
            DatasetFolder._meta.db_table,
            barrier,
        )
        outcomes = [github_done.result(timeout=60), folder_done.result(timeout=60)]

    assert outcomes == ["committed", "committed"]
    assert IntegrationConnection.no_workspace_objects.filter(
        organization=org, external_project_name=installation_id
    ).exists()
    assert DatasetFolder.objects.filter(
        organization=org, workspace=ws, path=folder_path
    ).exists()


def test_followup_org_and_workspace_mutexes_take_no_key_update():
    """Converted org and workspace mutexes emit FOR NO KEY UPDATE (never plain
    FOR UPDATE) so concurrent foreign-key checks are never blocked."""
    assert connection.vendor == "postgresql", "requires PostgreSQL row locks"

    org, _default_ws, ws, user = _make_tenant()
    org_table = Organization._meta.db_table
    ws_table = Workspace._meta.db_table
    factory = APIRequestFactory()

    # 1. integrations/services/github_app.py: _save_connection & disconnect
    installation_id = f"inst-{uuid4().hex[:8]}"
    with (
        patch("integrations.services.github_app.forget_repositories"),
        patch("integrations.services.github_app.release_installation"),
        patch(
            "integrations.services.github_app.CredentialManager.encrypt",
            return_value=b"synthetic-encrypted",
        ),
    ):
        with CaptureQueriesContext(connection) as captured:
            github_app._save_connection(
                organization=org,
                workspace=ws,
                user=user,
                installation_id=installation_id,
                account="lock-fu-acct",
                suspended=False,
            )
        locks = _parent_locks(captured, org_table)
        assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

        with CaptureQueriesContext(connection) as captured:
            github_app.disconnect_org_github_connections(org)
        locks = _parent_locks(captured, org_table)
        assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 2. model_hub/services/dataset_folders.py: scope(lock=True)
    req = SimpleNamespace(organization=org, workspace=ws, user=user)
    with CaptureQueriesContext(connection) as captured:
        _in_transaction(
            lambda: dataset_folders.create_folder(req, f"folder-{uuid4().hex[:8]}")
        )
    locks = _parent_locks(captured, ws_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 3. model_hub/views/dataset_share.py: _workspace(lock=True)
    share_req = factory.put(f"/model-hub/workspaces/{ws.pk}/sharing-policy/")
    share_req.user = user
    share_req.organization = org
    share_req.workspace = ws
    with CaptureQueriesContext(connection) as captured:
        _in_transaction(lambda: dataset_share_workspace(share_req, ws.pk, lock=True))
    locks = _parent_locks(captured, ws_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 4. ee/usage/services/scoped_credits.py: consume_scoped_credits
    with CaptureQueriesContext(connection) as captured:
        consume_scoped_credits(
            org,
            category="evaluate",
            amount_usd=Decimal("1.00"),
            idempotency_key=f"lock-fu-{uuid4().hex}",
        )
    locks = _parent_locks(captured, org_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 5. ee/usage/services/scoped_credits.py: mark_contract_invoice_paid does
    #    not take FOR UPDATE on accounts_organization via select_related.
    contract = OrganizationBillingContract.objects.create(
        organization=org,
        plan_display_name=f"lock-fu-contract-{uuid4().hex[:6]}",
    )
    invoice = CustomContractInvoice.objects.create(
        contract=contract,
        organization=org,
        invoice_number=f"INV-{uuid4().hex[:8]}",
        amount_usd=Decimal("100.00"),
    )
    with CaptureQueriesContext(connection) as captured:
        mark_contract_invoice_paid(invoice, actor=user)
    org_locks = [
        q["sql"]
        for q in captured
        if org_table in q["sql"]
        and "FOR UPDATE" in q["sql"]
        and 'FOR UPDATE OF "usage_customcontractinvoice"' not in q["sql"]
    ]
    assert not org_locks, org_locks

    # 6. simulate/services/rl_sessions.py: _lock_organization_claims
    with CaptureQueriesContext(connection) as captured:
        _in_transaction(lambda: _lock_organization_claims(org.id))
    locks = _parent_locks(captured, org_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 7. tracer/services/feed_escalation_settings.py: lock_policy (missing row)
    FeedEscalationPolicy.no_workspace_objects.filter(workspace=ws).delete()
    with CaptureQueriesContext(connection) as captured:
        _in_transaction(lambda: lock_policy(ws.id))
    locks = _parent_locks(captured, ws_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 8. agentcc/services/deployment_grants.py: revoke_workspace_grants
    with CaptureQueriesContext(connection) as captured:
        revoke_workspace_grants(ws)
    locks = _parent_locks(captured, ws_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 9. ee/falcon_ai/consumers.py: _lock_run_access_rows
    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = org
    consumer.organization_id = str(org.id)
    consumer.workspace = ws
    consumer.scope = {}
    with CaptureQueriesContext(connection) as captured:
        _in_transaction(consumer._lock_run_access_rows)
    locks = _parent_locks(captured, ws_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 10. model_hub/views/run_prompt.py: ApiKeyViewSet.create
    key_req = factory.post(
        "/model-hub/api-keys/",
        {"provider": "openai", "key": "synthetic-lock-test-key"},
        format="json",
    )
    force_authenticate(key_req, user=user)
    key_req.organization = org
    key_req.workspace = ws
    with (
        patch(
            "model_hub.utils.provider_key_probe.validate_provider_api_key",
            return_value="verified",
        ),
        patch.object(ApiKeyViewSet, "_refresh_model_discovery"),
        CaptureQueriesContext(connection) as captured,
    ):
        resp = ApiKeyViewSet.as_view({"post": "create"})(key_req)
    assert resp.status_code == 200, getattr(resp, "data", resp.content)
    assert ApiKey.no_workspace_objects.filter(organization=org, workspace=ws).exists()
    locks = _parent_locks(captured, org_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks

    # 11. accounts/views/workspace.py: workspace create (org lock) & delete (ws lock)
    created_ws_name = f"lock-fu-created-{uuid4().hex[:6]}"
    create_req = factory.post(
        "/accounts/workspaces/",
        {"name": created_ws_name},
        format="json",
    )
    force_authenticate(create_req, user=user)
    create_req.organization = org
    create_req.workspace = ws
    with CaptureQueriesContext(connection) as captured:
        create_resp = WorkspaceManagementView.as_view()(create_req)
    assert create_resp.status_code == 201, getattr(
        create_resp, "data", create_resp.content
    )
    locks = _parent_locks(captured, org_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks
    created_ws_id = str(
        Workspace.no_workspace_objects.get(organization=org, name=created_ws_name).pk
    )

    delete_req = factory.delete(f"/accounts/workspaces/{created_ws_id}/")
    force_authenticate(delete_req, user=user)
    delete_req.organization = org
    delete_req.workspace = ws
    with (
        patch("agentcc.services.auth_bridge.retire_workspace_keys"),
        CaptureQueriesContext(connection) as captured,
    ):
        delete_resp = WorkspaceManagementView.as_view()(
            delete_req, workspace_id=created_ws_id
        )
    assert delete_resp.status_code == 200, getattr(
        delete_resp, "data", delete_resp.content
    )
    locks = _parent_locks(captured, ws_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks
