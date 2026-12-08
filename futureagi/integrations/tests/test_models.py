"""Tests for integrations model invariants.

Covers the platform category map (single source of truth for "data sync"
vs "action only" platforms) and the partial unique constraint that pins
action-only platforms to one live row per (organization, workspace,
platform).
"""

import pytest
from django.db import IntegrityError, transaction

from integrations.models import (
    ACTION_ONLY_PLATFORMS,
    ORG_SCOPED_PLATFORMS,
    PLATFORM_CATEGORY,
    SINGLE_WORKSPACE_ACTION_PLATFORMS,
    ConnectionStatus,
    IntegrationCategory,
    IntegrationConnection,
    IntegrationPlatform,
)

# ---------------------------------------------------------------------------
# Platform category map
# ---------------------------------------------------------------------------


class TestPlatformCategoryMap:
    """`PLATFORM_CATEGORY` is the single source of truth — every member of
    `IntegrationPlatform` must have a category. Forgetting to register a
    new platform here is a footgun the sync orchestrator and uniqueness
    rules can't recover from."""

    def test_every_platform_has_a_category(self):
        for platform in IntegrationPlatform:
            assert platform.value in PLATFORM_CATEGORY, (
                f"{platform.value} missing from PLATFORM_CATEGORY — "
                "add an entry when introducing a new platform."
            )

    def test_every_category_value_is_an_enum_member(self):
        valid_categories = {c.value for c in IntegrationCategory}
        for platform, category in PLATFORM_CATEGORY.items():
            assert category.value in valid_categories, (
                f"{platform} -> {category} is not a valid IntegrationCategory."
            )

    def test_linear_is_action_only(self):
        assert (
            PLATFORM_CATEGORY[IntegrationPlatform.LINEAR.value]
            == IntegrationCategory.ACTION_ONLY
        )

    @pytest.mark.parametrize(
        "platform",
        [
            IntegrationPlatform.LANGFUSE,
            IntegrationPlatform.DATADOG,
            IntegrationPlatform.POSTHOG,
            IntegrationPlatform.MIXPANEL,
            IntegrationPlatform.CLOUD_STORAGE,
            IntegrationPlatform.MESSAGE_QUEUE,
        ],
    )
    def test_data_sync_platforms_have_data_sync_category(self, platform):
        assert PLATFORM_CATEGORY[platform.value] == IntegrationCategory.DATA_SYNC

    def test_action_only_platforms_derived_from_map(self):
        """`ACTION_ONLY_PLATFORMS` is derived; it must match the map."""
        expected = frozenset(
            p
            for p, cat in PLATFORM_CATEGORY.items()
            if cat == IntegrationCategory.ACTION_ONLY
        )
        assert ACTION_ONLY_PLATFORMS == expected

    def test_github_is_org_scoped_and_allows_multiple_installations(self):
        assert ORG_SCOPED_PLATFORMS == frozenset({IntegrationPlatform.GITHUB.value})
        assert IntegrationPlatform.GITHUB.value in ACTION_ONLY_PLATFORMS
        assert IntegrationPlatform.GITHUB.value not in SINGLE_WORKSPACE_ACTION_PLATFORMS
        assert SINGLE_WORKSPACE_ACTION_PLATFORMS == frozenset(
            {IntegrationPlatform.LINEAR.value, IntegrationPlatform.SLACK.value}
        )


# ---------------------------------------------------------------------------
# Partial unique constraint
# ---------------------------------------------------------------------------


def _make_linear(organization, workspace, **overrides):
    """Helper — minimal IntegrationConnection row for Linear."""
    defaults = {
        "organization": organization,
        "workspace": workspace,
        "platform": IntegrationPlatform.LINEAR.value,
        "display_name": "Linear",
        "host_url": "https://linear.app",
        "encrypted_credentials": b"fake",
        "external_project_name": "Engineering",
        "status": ConnectionStatus.ACTIVE,
    }
    defaults.update(overrides)
    return IntegrationConnection.no_workspace_objects.create(**defaults)


@pytest.mark.django_db(transaction=True)
class TestActionOnlyUniqueConstraint:
    """`uq_intconn_org_ws_action_only_active` — partial unique on
    (organization, workspace, platform) WHERE platform in action-only set
    AND deleted=False."""

    def test_second_live_linear_raises_integrity_error(self, organization, workspace):
        _make_linear(organization, workspace)
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                _make_linear(organization, workspace, display_name="dup")

    def test_soft_deleted_row_does_not_block_new_insert(self, organization, workspace):
        first = _make_linear(organization, workspace)
        first.deleted = True
        first.save(update_fields=["deleted"])

        # Should not raise — partial index excludes deleted=True rows.
        second = _make_linear(organization, workspace, display_name="rotated")
        assert second.pk != first.pk

    def test_different_workspaces_can_each_have_linear(
        self, organization, workspace, user
    ):
        """Constraint is per-workspace, not per-org."""
        from accounts.models.workspace import Workspace

        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

        _make_linear(organization, workspace)
        # No raise — different workspace.
        _make_linear(organization, other_workspace, display_name="ws2")


def _make_github(organization, installation_id="42", **overrides):
    """Helper — minimal org-scoped IntegrationConnection row for GitHub."""
    defaults = {
        "organization": organization,
        "workspace": None,
        "platform": IntegrationPlatform.GITHUB.value,
        "display_name": f"org-{installation_id}",
        "host_url": "https://github.com",
        "encrypted_credentials": b"fake",
        "external_project_name": installation_id,
        "status": ConnectionStatus.ACTIVE,
        "backfill_completed": True,
    }
    defaults.update(overrides)
    return IntegrationConnection.no_workspace_objects.create(**defaults)


@pytest.mark.django_db(transaction=True)
class TestGitHubOrgScopedUniqueConstraint:
    """`uq_intconn_org_plat_extproj_org_scoped` allows multiple GitHub
    installations per organization while preventing duplicate installations."""

    def test_multiple_github_installations_allowed_in_same_org(self, organization):
        first = _make_github(organization, installation_id="42", display_name="acme")
        second = _make_github(organization, installation_id="99", display_name="beta")
        assert first.pk != second.pk
        assert first.workspace_id is None
        assert second.workspace_id is None

    def test_duplicate_github_installation_in_same_org_raises_integrity_error(
        self, organization
    ):
        _make_github(organization, installation_id="42")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                _make_github(organization, installation_id="42", display_name="dup")

    def test_soft_deleted_github_installation_does_not_block_reconnect(
        self, organization
    ):
        first = _make_github(organization, installation_id="42")
        first.deleted = True
        first.save(update_fields=["deleted"])

        second = _make_github(organization, installation_id="42")
        assert second.pk != first.pk


class TestGitHubBackfillMigration:
    """Pure unit test for 0007_github_org_level_multi_org backfill helper."""

    def test_promotes_live_rows_to_org_level_and_deduplicates_per_installation(self):
        import importlib
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        migration = importlib.import_module(
            "integrations.migrations.0007_github_org_level_multi_org"
        )
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

        class _Row:
            def __init__(
                self,
                row_id,
                organization_id,
                workspace_id,
                external_project_name,
                status,
                created_at,
            ):
                self.id = row_id
                self.organization_id = organization_id
                self.workspace_id = workspace_id
                self.external_project_name = external_project_name
                self.status = status
                self.created_at = created_at
                self.deleted = False
                self.deleted_at = None
                self.saved_fields = []

            def save(self, update_fields=None):
                self.saved_fields.append(tuple(update_fields or ()))

        # Same org + same installation across two workspaces (paused newer vs active older):
        # active row should survive and have workspace_id cleared; paused duplicate soft-deleted.
        active_older = _Row("r1", "org-1", "ws-1", "42", "active", t0)
        paused_newer = _Row(
            "r2", "org-1", "ws-2", "42", "paused", t0 + timedelta(hours=1)
        )
        # Distinct installation in the same org: survives and has workspace_id cleared.
        second_org_inst = _Row("r3", "org-1", "ws-2", "99", "active", t0)
        # Already org-level row: untouched.
        already_org = _Row("r4", "org-2", None, "77", "active", t0)

        rows = [active_older, paused_newer, second_org_inst, already_org]

        class _QS:
            def order_by(self, *_args):
                return rows

        fake_model = SimpleNamespace(
            objects=SimpleNamespace(filter=lambda **_kw: _QS())
        )
        fake_apps = SimpleNamespace(get_model=lambda _app, _name: fake_model)

        migration._backfill_github_connections_to_org_level(fake_apps, None)

        assert active_older.workspace_id is None
        assert active_older.deleted is False
        assert active_older.saved_fields == [("workspace",)]

        assert paused_newer.deleted is True
        assert paused_newer.deleted_at is not None
        assert paused_newer.saved_fields == [("deleted", "deleted_at")]

        assert second_org_inst.workspace_id is None
        assert second_org_inst.deleted is False
        assert second_org_inst.saved_fields == [("workspace",)]

        assert already_org.workspace_id is None
        assert already_org.deleted is False
        assert already_org.saved_fields == []
