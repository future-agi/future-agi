"""Migration tests verifying stored Codex Connected Account rows become personal."""

import importlib

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tfc.tests.app_rollback import migrate_from_state, unapply_app_from

migration = importlib.import_module(
    "agentcc.migrations.0039_codex_accounts_personal_scope"
)

TARGET_MIGRATION = ("prism", "0039_codex_accounts_personal_scope")


@pytest.mark.django_db(transaction=True)
def test_codex_accounts_migration_updates_all_codex_rows_to_personal(
    organization, monkeypatch
):
    executor = MigrationExecutor(connection)
    original_targets = executor.loader.graph.leaf_nodes()
    state = None
    try:
        state = unapply_app_from(executor, TARGET_MIGRATION)
        old_record = state.apps.get_model("prism", "AgentccAccountPoolRecord")
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_codex_prov",
            owner_user_id="u1",
            provider="codex",
            oauth_provider="",
            auth_type="oauth",
            scope="workspace_pool",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_openai_codex_prov",
            owner_user_id="u2",
            provider="openai-codex",
            oauth_provider="openai-codex",
            auth_type="oauth",
            scope="workspace",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_chatgpt_oauth_prov",
            owner_user_id="u3",
            provider="openai",
            oauth_provider="ChatGPT",
            auth_type="oauth",
            scope="workspace_pool",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_blank_scope_codex",
            owner_user_id="u4",
            provider="openai-codex",
            oauth_provider="codex",
            auth_type="oauth",
            scope="",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_non_codex_anthropic",
            owner_user_id="u5",
            provider="anthropic",
            oauth_provider="anthropic",
            auth_type="oauth",
            scope="workspace_pool",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_openai_empty_oauth_prov",
            owner_user_id="u6",
            provider="openai",
            oauth_provider="",
            auth_type="oauth",
            scope="workspace_pool",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_non_codex_openai_api_key",
            owner_user_id="u7",
            provider="openai",
            oauth_provider="",
            auth_type="api_key",
            scope="workspace_pool",
        )
        old_record._base_manager.create(
            organization_id=organization.id,
            gateway_account_id="mig_non_codex_openai_custom_oidc",
            owner_user_id="u8",
            provider="openai",
            oauth_provider="custom-oidc",
            auth_type="oauth",
            scope="workspace_pool",
        )

        # Exercise multi-batch keyset pagination with small batch size.
        monkeypatch.setattr(migration, "BATCH_SIZE", 2)
        executor.loader.build_graph()
        step_state, state = state, None
        state = migrate_from_state(executor, [TARGET_MIGRATION], step_state)
        migrated_record = state.apps.get_model("prism", "AgentccAccountPoolRecord")

        scopes_by_id = dict(
            migrated_record._base_manager.filter(
                organization_id=organization.id
            ).values_list("gateway_account_id", "scope")
        )
        assert scopes_by_id["mig_codex_prov"] == "personal"
        assert scopes_by_id["mig_openai_codex_prov"] == "personal"
        assert scopes_by_id["mig_chatgpt_oauth_prov"] == "personal"
        assert scopes_by_id["mig_blank_scope_codex"] == "personal"
        assert scopes_by_id["mig_non_codex_anthropic"] == "workspace_pool"
        assert scopes_by_id["mig_openai_empty_oauth_prov"] == "personal"
        assert scopes_by_id["mig_non_codex_openai_api_key"] == "workspace_pool"
        assert scopes_by_id["mig_non_codex_openai_custom_oidc"] == "workspace_pool"

        # Data migration is idempotent on re-run.
        with connection.schema_editor() as editor:
            migration.enforce_codex_personal_scope(state.apps, editor)
        assert (
            dict(
                migrated_record._base_manager.filter(
                    organization_id=organization.id
                ).values_list("gateway_account_id", "scope")
            )
            == scopes_by_id
        )
    finally:
        executor.loader.build_graph()
        migrate_from_state(executor, original_targets, state)
        executor.loader.build_graph()
