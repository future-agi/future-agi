"""Tests for client registry, User-Agent usage recording, selector, and GET /accounts/clients/."""

from __future__ import annotations

import threading
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import DatabaseError
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import client_registry
from accounts.client_registry import (
    UNIDENTIFIED_CLIENT_ID,
    ClientSpec,
    MigrationRow,
    format_import_notice,
    match_user_agent,
    registry,
    status,
    validate_registry,
)
from accounts.models.client_usage import ClientUsage
from accounts.models.workspace import Workspace
from accounts.selectors.client_usage import client_libraries_for
from accounts.services import client_usage as client_usage_service
from accounts.services.client_usage import record_client_seen
from accounts.tests._api_key_tenant import (
    add_user,
    make_key,
    make_organization,
    user_key_tenant,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context


@pytest.fixture(autouse=True)
def _clear_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


_SAMPLE_MIGRATION = (
    MigrationRow(
        label="Read a dataset",
        old="Dataset.get_dataset_config(name)",
        new="client.datasets.get(dataset_id)",
    ),
)


def _deprecated_registry(
    *,
    deprecated_on: date = date(2026, 12, 1),
    unsupported_from: date = date(2027, 6, 15),
    removed_in: str | None = None,
    second_deprecated_unsupported_from: date | None = None,
) -> tuple[ClientSpec, ...]:
    """Return a copy of the registry with python-handwritten deprecated for tests."""
    updated: list[ClientSpec] = []
    for spec in registry():
        if spec.id == "python-handwritten":
            updated.append(
                ClientSpec(
                    id=spec.id,
                    name=spec.name,
                    package=spec.package,
                    language=spec.language,
                    ua_product=spec.ua_product,
                    lifecycle=spec.lifecycle,
                    import_patterns=spec.import_patterns,
                    replacement_id="python-sdk",
                    deprecated_on=deprecated_on,
                    unsupported_from=unsupported_from,
                    removed_in=removed_in,
                    guide_url="https://docs.futureagi.com/docs/sdk/migrate/python-modules",
                    migration=_SAMPLE_MIGRATION,
                    rollback_pin="futureagi<1.0",
                )
            )
        elif (
            spec.id == "typescript-handwritten"
            and second_deprecated_unsupported_from is not None
        ):
            updated.append(
                ClientSpec(
                    id=spec.id,
                    name=spec.name,
                    package=spec.package,
                    language=spec.language,
                    ua_product=spec.ua_product,
                    lifecycle=spec.lifecycle,
                    import_patterns=spec.import_patterns,
                    replacement_id="typescript-sdk",
                    deprecated_on=deprecated_on,
                    unsupported_from=second_deprecated_unsupported_from,
                    guide_url="https://docs.futureagi.com/docs/sdk/migrate/typescript-modules",
                    migration=(
                        MigrationRow(
                            label="Create client",
                            old="new Dataset()",
                            new="new Client()",
                        ),
                    ),
                    rollback_pin="@future-agi/sdk<1.0",
                )
            )
        else:
            updated.append(spec)
    result = tuple(updated)
    validate_registry(result)
    return result


# ---------------------------------------------------------------------------
# Registry invariants and status date boundaries
# ---------------------------------------------------------------------------


def test_v1_registry_valid_and_nothing_deprecated():
    entries = registry()
    validate_registry(entries)
    assert [spec.id for spec in entries] == [
        "python-sdk",
        "typescript-sdk",
        "python-handwritten",
        "typescript-handwritten",
        "cli",
        "traceai",
        "alk",
        "gateway-python",
        "gateway-typescript",
    ]
    today = date(2026, 12, 4)
    for spec in entries:
        assert status(spec, today) in ("current", "maintained")
        assert spec.deprecated_on is None
        assert spec.unsupported_from is None
        assert spec.removed_in is None


@pytest.mark.parametrize("maintained_id", ["traceai", "alk"])
def test_maintained_clients_cannot_be_marked_deprecated(maintained_id: str):
    base = [s for s in registry() if s.id != maintained_id]
    target = next(s for s in registry() if s.id == maintained_id)
    assert target.lifecycle == "maintained"

    bad = ClientSpec(
        id=target.id,
        name=target.name,
        package=target.package,
        language=target.language,
        ua_product=target.ua_product,
        lifecycle="maintained",
        replacement_id="python-sdk",
        deprecated_on=date(2026, 12, 1),
        unsupported_from=date(2027, 6, 15),
        guide_url="https://docs.futureagi.com/docs/sdk/client-lifecycle",
        migration=_SAMPLE_MIGRATION,
    )
    with pytest.raises(ValueError, match="Maintained client"):
        validate_registry((*base, bad))


def test_registry_invariants_reject_incomplete_or_invalid_entries():
    replacement = ClientSpec(
        id="python-sdk",
        name="Python SDK",
        package="futureagi",
        language="python",
        ua_product="futureagi-python",
        lifecycle="platform",
    )

    # Missing migration row
    with pytest.raises(ValueError, match="MigrationRow"):
        validate_registry(
            (
                replacement,
                ClientSpec(
                    id="python-handwritten",
                    name="Python SDK modules",
                    package="futureagi",
                    language="python",
                    ua_product="futureagi-python-handwritten",
                    lifecycle="platform",
                    replacement_id="python-sdk",
                    deprecated_on=date(2026, 12, 1),
                    unsupported_from=date(2027, 6, 15),
                    guide_url="https://docs.futureagi.com/docs/sdk/migrate/python",
                    migration=(),
                ),
            )
        )

    # unsupported_from <= deprecated_on
    with pytest.raises(ValueError, match="after deprecated_on"):
        validate_registry(
            (
                replacement,
                ClientSpec(
                    id="python-handwritten",
                    name="Python SDK modules",
                    package="futureagi",
                    language="python",
                    ua_product="futureagi-python-handwritten",
                    lifecycle="platform",
                    replacement_id="python-sdk",
                    deprecated_on=date(2027, 6, 15),
                    unsupported_from=date(2027, 6, 15),
                    guide_url="https://docs.futureagi.com/docs/sdk/migrate/python",
                    migration=_SAMPLE_MIGRATION,
                ),
            )
        )

    # removed_in requires unsupported_from
    with pytest.raises(ValueError, match="removed_in requires unsupported_from"):
        validate_registry(
            (
                replacement,
                ClientSpec(
                    id="python-handwritten",
                    name="Python SDK modules",
                    package="futureagi",
                    language="python",
                    ua_product="futureagi-python-handwritten",
                    lifecycle="platform",
                    removed_in="1.0.0",
                ),
            )
        )

    # Duplicate id
    with pytest.raises(ValueError, match="Duplicate client registry id"):
        validate_registry((replacement, replacement))

    # Duplicate non-empty ua_product
    with pytest.raises(ValueError, match="Duplicate client registry ua_product"):
        validate_registry(
            (
                replacement,
                ClientSpec(
                    id="other-client",
                    name="Other",
                    package="other",
                    language="python",
                    ua_product="futureagi-python",
                    lifecycle="platform",
                ),
            )
        )

    # Unknown replacement_id
    with pytest.raises(ValueError, match="unknown replacement_id"):
        validate_registry(
            (
                ClientSpec(
                    id="python-handwritten",
                    name="Python SDK modules",
                    package="futureagi",
                    language="python",
                    ua_product="futureagi-python-handwritten",
                    lifecycle="platform",
                    replacement_id="does-not-exist",
                    deprecated_on=date(2026, 12, 1),
                    unsupported_from=date(2027, 6, 15),
                    guide_url="https://docs.futureagi.com/docs/sdk/migrate/python",
                    migration=_SAMPLE_MIGRATION,
                ),
            )
        )


def test_status_transitions_across_date_boundaries():
    spec = ClientSpec(
        id="python-handwritten",
        name="Python SDK modules",
        package="futureagi",
        language="python",
        ua_product="futureagi-python-handwritten",
        lifecycle="platform",
        replacement_id="python-sdk",
        deprecated_on=date(2027, 1, 1),
        unsupported_from=date(2027, 6, 15),
        guide_url="https://docs.futureagi.com/docs/sdk/migrate/python",
        migration=_SAMPLE_MIGRATION,
    )
    assert status(spec, date(2026, 12, 31)) == "current"
    assert status(spec, date(2027, 1, 1)) == "deprecated"
    assert status(spec, date(2027, 6, 14)) == "deprecated"
    assert status(spec, date(2027, 6, 15)) == "unsupported"
    assert status(spec, date(2028, 1, 1)) == "unsupported"

    removed = ClientSpec(**{**spec.__dict__, "removed_in": "1.0.0"})
    assert status(removed, date(2027, 6, 15)) == "removed"

    alk = next(s for s in registry() if s.id == "alk")
    assert status(alk, date(2030, 1, 1)) == "maintained"


# ---------------------------------------------------------------------------
# User-Agent matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ua", "expected"),
    [
        ("futureagi-python/0.9.0", ("python-sdk", "0.9.0")),
        ("futureagi-typescript/0.4.0", ("typescript-sdk", "0.4.0")),
        ("futureagi-python-handwritten/0.9.1", ("python-handwritten", "0.9.1")),
        (
            "futureagi-typescript-handwritten/0.4.1",
            ("typescript-handwritten", "0.4.1"),
        ),
        ("fi/0.12.0", ("cli", "0.12.0")),
        ("fi/v0.12.0 (update)", ("cli", "0.12.0")),
        ("agent-learning-kit/0.6.1", ("alk", "0.6.1")),
        (
            "futureagi-python-handwritten/0.9.1 (python 3.13; secret-host /internal)",
            ("python-handwritten", "0.9.1"),
        ),
        (
            "futureagi-python/0.9.1+acmecorp-prodhost",
            ("python-sdk", "0.9.1"),
        ),
        (
            "futureagi-python/1.0.0-rc1",
            ("python-sdk", "1.0.0rc1"),
        ),
        ("futureagi-python-handwritten/not-a-version", ("python-handwritten", None)),
        (
            "futureagi-python-handwritten/" + "1." * 20,
            ("python-handwritten", None),
        ),
        ("python-requests/2.32.3", (UNIDENTIFIED_CLIENT_ID, None)),
        ("@future-agi/sdk", (UNIDENTIFIED_CLIENT_ID, None)),
        ("", (UNIDENTIFIED_CLIENT_ID, None)),
        (None, (UNIDENTIFIED_CLIENT_ID, None)),
        ("   ", (UNIDENTIFIED_CLIENT_ID, None)),
        ("x" * 500, (UNIDENTIFIED_CLIENT_ID, None)),
    ],
)
def test_match_user_agent(ua: str | None, expected: tuple[str, str | None]):
    assert match_user_agent(ua) == expected


def test_format_import_notice_includes_surface_date_and_url():
    spec = next(s for s in _deprecated_registry() if s.id == "python-handwritten")
    rendered = format_import_notice(spec)
    assert "futureagi" in rendered
    assert "fi.datasets" in rendered
    assert "15 Jun 2027" in rendered
    assert "https://docs.futureagi.com/docs/sdk/migrate/python-modules" in rendered


# ---------------------------------------------------------------------------
# Service recording, throttling, allowlist, fail-open, and auth hook
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_record_client_seen_upserts_and_throttles_without_storing_raw_ua():
    cache.clear()
    key, _ = user_key_tenant(key_type="user", active=True)
    workspace = key.workspace
    assert workspace is not None

    raw_ua = (
        "futureagi-python-handwritten/0.9.1 secret-host-token /private/route 10.0.0.1"
    )
    record_client_seen(workspace, raw_ua, api_key_type="user")

    rows = list(ClientUsage.objects.filter(workspace=workspace))
    assert len(rows) == 1
    row = rows[0]
    assert row.client_id == "python-handwritten"
    assert row.version == "0.9.1"
    assert "secret-host-token" not in f"{row.client_id} {row.version}"
    first_seen = row.first_seen_at
    initial_last_seen = row.last_seen_at

    # Second call within the 600s cache throttle window does not hit the DB.
    with patch.object(ClientUsage.objects, "bulk_create") as mock_bulk_create:
        record_client_seen(workspace, raw_ua, api_key_type="user")
    mock_bulk_create.assert_not_called()

    # After cache clears, last_seen_at updates while first_seen_at stays unchanged.
    cache.clear()
    later = timezone.now() + timedelta(minutes=15)
    with patch.object(client_usage_service.timezone, "now", return_value=later):
        record_client_seen(workspace, raw_ua, api_key_type="user")

    row.refresh_from_db()
    assert row.first_seen_at == first_seen
    assert row.last_seen_at == later
    assert row.last_seen_at > initial_last_seen


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_record_client_seen_skips_none_workspace_and_non_client_key_types():
    cache.clear()
    key, _ = user_key_tenant(key_type="user", active=True)
    workspace = key.workspace

    record_client_seen(None, "futureagi-python/0.9.0", api_key_type="user")
    for skipped_type in ("mcp", "ingest", "coding_agent", "platform_emit"):
        record_client_seen(
            workspace, "python-requests/2.32.3", api_key_type=skipped_type
        )
    assert ClientUsage.objects.count() == 0

    record_client_seen(workspace, "futureagi-python/0.9.0", api_key_type="system")
    assert ClientUsage.objects.filter(
        workspace=workspace, client_id="python-sdk", version="0.9.0"
    ).exists()


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_record_client_seen_cache_outage_falls_back_to_upsert_and_logs_once(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(client_usage_service, "_cache_outage_logged", threading.Event())
    key, _ = user_key_tenant(key_type="user", active=True)
    workspace = key.workspace

    with (
        patch.object(
            client_usage_service.cache, "add", side_effect=RuntimeError("redis down")
        ),
        patch.object(client_usage_service.logger, "warning") as warn_mock,
    ):
        record_client_seen(workspace, "futureagi-python/0.9.0", api_key_type="user")
        record_client_seen(workspace, "futureagi-python/0.9.0", api_key_type="user")

    assert ClientUsage.objects.filter(
        workspace=workspace, client_id="python-sdk", version="0.9.0"
    ).exists()
    cache_warnings = [
        call
        for call in warn_mock.call_args_list
        if call.args and call.args[0] == "client_usage_cache_unavailable"
    ]
    assert len(cache_warnings) == 1


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_api_key_auth_records_usage_and_fails_open_on_db_error():
    cache.clear()
    key, _ = user_key_tenant(key_type="user", active=True)
    client = APIClient()
    resp = client.get(
        "/accounts/clients/",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_USER_AGENT="futureagi-python-handwritten/0.9.1",
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["window_days"] == 30
    assert body["notice"] is None
    assert len(body["clients"]) == 1
    assert body["clients"][0]["id"] == "python-handwritten"
    assert body["clients"][0]["name"] == "Python SDK modules"
    assert body["clients"][0]["version"] == "0.9.1"
    assert body["clients"][0]["status"] == "current"

    # Unidentified UA (requests) records as unidentified with empty version.
    cache.clear()
    resp_req = client.get(
        "/accounts/clients/",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_USER_AGENT="python-requests/2.32.3",
    )
    assert resp_req.status_code == 200
    ids = {c["id"]: c for c in resp_req.json()["clients"]}
    assert ids[UNIDENTIFIED_CLIENT_ID]["name"] == "Unidentified client"
    assert ids[UNIDENTIFIED_CLIENT_ID]["version"] == ""
    assert ids[UNIDENTIFIED_CLIENT_ID]["status"] == "unidentified"

    # DB failure in record_client_seen never breaks authentication.
    cache.clear()
    with (
        patch.object(
            ClientUsage.objects, "bulk_create", side_effect=DatabaseError("db down")
        ),
        patch.object(client_usage_service.logger, "warning") as warn_mock,
    ):
        resp_fail_open = client.get(
            "/accounts/clients/",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
            HTTP_USER_AGENT="futureagi-python/0.9.0",
        )
    assert resp_fail_open.status_code == 200
    assert any(
        call.args and call.args[0] == "client_usage_record_failed"
        for call in warn_mock.call_args_list
    )


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_api_key_auth_skips_recording_for_mcp_keys():
    cache.clear()
    key, _ = user_key_tenant(key_type="mcp", active=True)
    client = APIClient()
    resp = client.get(
        "/accounts/clients/",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_USER_AGENT="futureagi-python/0.9.0",
    )
    assert resp.status_code == 200
    assert ClientUsage.objects.filter(workspace=key.workspace).count() == 0
    assert resp.json()["clients"] == []


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_alk_traffic_is_maintained_and_never_triggers_banner():
    cache.clear()
    key, _ = user_key_tenant(key_type="user", active=True)
    client = APIClient()

    with patch.object(client_registry, "registry", return_value=_deprecated_registry()):
        resp = client.get(
            "/accounts/clients/",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
            HTTP_USER_AGENT="agent-learning-kit/0.6.1",
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["notice"] is None
    assert len(body["clients"]) == 1
    assert body["clients"][0]["id"] == "alk"
    assert body["clients"][0]["status"] == "maintained"
    assert body["clients"][0]["version"] == "0.6.1"


# ---------------------------------------------------------------------------
# Selector: 30-day window, latest version, notice priority, lifecycle states
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_selector_window_latest_version_and_notice_ordering():
    key, _ = user_key_tenant(key_type="user", active=True)
    workspace = key.workspace
    assert workspace is not None
    now = timezone.now()

    # Two versions of python-handwritten: 0.9.1 is more recent than 0.9.0.
    ClientUsage.objects.create(
        workspace=workspace,
        client_id="python-handwritten",
        version="0.9.0",
        first_seen_at=now - timedelta(days=5),
        last_seen_at=now - timedelta(days=2),
    )
    ClientUsage.objects.create(
        workspace=workspace,
        client_id="python-handwritten",
        version="0.9.1",
        first_seen_at=now - timedelta(hours=3),
        last_seen_at=now - timedelta(hours=1),
    )
    # Stale client (> 30 days) must be excluded from clients and notice.
    ClientUsage.objects.create(
        workspace=workspace,
        client_id="cli",
        version="0.1.0",
        first_seen_at=now - timedelta(days=40),
        last_seen_at=now - timedelta(days=31),
    )
    # Second deprecated client with an EARLIER unsupported_from date.
    ClientUsage.objects.create(
        workspace=workspace,
        client_id="typescript-handwritten",
        version="0.4.1",
        first_seen_at=now - timedelta(hours=2),
        last_seen_at=now - timedelta(hours=2),
    )

    patched = _deprecated_registry(
        deprecated_on=date(2026, 12, 1),
        unsupported_from=date(2027, 6, 15),
        second_deprecated_unsupported_from=date(2027, 4, 1),
    )
    with patch.object(client_registry, "registry", return_value=patched):
        result = client_libraries_for(workspace, today=date(2027, 1, 15), now=now)

    assert [c["id"] for c in result["clients"]] == [
        "python-handwritten",
        "typescript-handwritten",
    ]
    py_row = next(c for c in result["clients"] if c["id"] == "python-handwritten")
    assert py_row["version"] == "0.9.1"
    assert py_row["status"] == "deprecated"
    assert py_row["unsupported_from"] == date(2027, 6, 15)
    assert py_row["replacement"] is not None
    assert py_row["replacement"]["id"] == "python-sdk"

    # Notice selects the earliest unsupported_from date first (2027-04-01 < 2027-06-15).
    assert result["notice"] is not None
    assert result["notice"]["client_id"] == "typescript-handwritten"
    assert result["notice"]["unsupported_from"] == date(2027, 4, 1)
    assert result["notice"]["status"] == "deprecated"


@pytest.mark.django_db
def test_selector_hides_notice_when_deprecated_client_is_stale_or_unused():
    key, _ = user_key_tenant(key_type="user", active=True)
    workspace = key.workspace
    assert workspace is not None
    now = timezone.now()

    # Deprecated client last seen 31 days ago: must not show and must not trigger notice.
    ClientUsage.objects.create(
        workspace=workspace,
        client_id="python-handwritten",
        version="0.9.1",
        first_seen_at=now - timedelta(days=45),
        last_seen_at=now - timedelta(days=31),
    )
    # Current client seen today.
    ClientUsage.objects.create(
        workspace=workspace,
        client_id="python-sdk",
        version="0.9.1",
        first_seen_at=now - timedelta(hours=1),
        last_seen_at=now - timedelta(hours=1),
    )

    with patch.object(client_registry, "registry", return_value=_deprecated_registry()):
        result = client_libraries_for(workspace, today=date(2027, 1, 15), now=now)

    assert [c["id"] for c in result["clients"]] == ["python-sdk"]
    assert result["notice"] is None


@pytest.mark.django_db
def test_selector_unsupported_and_removed_states():
    key, _ = user_key_tenant(key_type="user", active=True)
    workspace = key.workspace
    assert workspace is not None
    now = timezone.now()

    ClientUsage.objects.create(
        workspace=workspace,
        client_id="python-handwritten",
        version="0.9.1",
        first_seen_at=now,
        last_seen_at=now,
    )

    with patch.object(
        client_registry,
        "registry",
        return_value=_deprecated_registry(
            deprecated_on=date(2026, 12, 1), unsupported_from=date(2027, 6, 15)
        ),
    ):
        past = client_libraries_for(workspace, today=date(2027, 6, 15), now=now)
    assert past["clients"][0]["status"] == "unsupported"
    assert past["notice"] is not None
    assert past["notice"]["status"] == "unsupported"

    with patch.object(
        client_registry,
        "registry",
        return_value=_deprecated_registry(
            deprecated_on=date(2026, 12, 1),
            unsupported_from=date(2027, 6, 15),
            removed_in="1.0.0",
        ),
    ):
        removed = client_libraries_for(workspace, today=date(2027, 7, 1), now=now)
    assert removed["clients"][0]["status"] == "removed"
    assert removed["clients"][0]["removed_in"] == "1.0.0"
    assert removed["notice"] is not None
    assert removed["notice"]["status"] == "removed"
    assert removed["notice"]["removed_in"] == "1.0.0"


# ---------------------------------------------------------------------------
# View: auth required, workspace isolation, and no UA refusal past date
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_clients_view_requires_authentication():
    resp = APIClient().get("/accounts/clients/")
    assert resp.status_code == 401


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_clients_view_isolates_workspaces():
    cache.clear()
    org_a = make_organization()
    user_a = add_user(org_a, level=Level.OWNER)
    key_a = make_key(org_a, user_a, key_type="user", user=user_a)

    org_b = make_organization()
    user_b = add_user(org_b, level=Level.OWNER)
    key_b = make_key(org_b, user_b, key_type="user", user=user_b)

    now = timezone.now()
    assert key_a.workspace is not None
    assert key_b.workspace is not None
    ClientUsage.objects.create(
        workspace=key_a.workspace,
        client_id="python-sdk",
        version="0.9.0",
        first_seen_at=now,
        last_seen_at=now,
    )
    ClientUsage.objects.create(
        workspace=key_b.workspace,
        client_id="typescript-sdk",
        version="0.4.0",
        first_seen_at=now,
        last_seen_at=now,
    )

    client = APIClient()
    resp_a = client.get(
        "/accounts/clients/",
        HTTP_X_API_KEY=key_a.api_key,
        HTTP_X_SECRET_KEY=key_a.secret_key,
        HTTP_USER_AGENT="futureagi-python/0.9.0",
    )
    assert resp_a.status_code == 200
    assert [c["id"] for c in resp_a.json()["clients"]] == ["python-sdk"]

    # tfc.settings.test omits WorkspaceContextMiddleware, so clear thread-local
    # context between separate tenant requests (matching test_api_key_user.py).
    clear_workspace_context()

    resp_b = client.get(
        "/accounts/clients/",
        HTTP_X_API_KEY=key_b.api_key,
        HTTP_X_SECRET_KEY=key_b.secret_key,
        HTTP_USER_AGENT="futureagi-typescript/0.4.0",
    )
    assert resp_b.status_code == 200
    assert [c["id"] for c in resp_b.json()["clients"]] == ["typescript-sdk"]


@pytest.mark.django_db
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
def test_clients_view_serves_calls_even_when_client_unsupported_or_removed():
    cache.clear()
    key, _ = user_key_tenant(key_type="user", active=True)
    client = APIClient()

    patched = _deprecated_registry(
        deprecated_on=date(2025, 1, 1),
        unsupported_from=date(2025, 6, 1),
        removed_in="1.0.0",
    )
    with patch.object(client_registry, "registry", return_value=patched):
        resp = client.get(
            "/accounts/clients/",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
            HTTP_USER_AGENT="futureagi-python-handwritten/0.9.1",
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["clients"][0]["status"] == "removed"
    assert body["notice"]["status"] == "removed"
    assert body["notice"]["migration"] == [
        {
            "label": "Read a dataset",
            "old": "Dataset.get_dataset_config(name)",
            "new": "client.datasets.get(dataset_id)",
        }
    ]
    assert body["notice"]["rollback_pin"] == "futureagi<1.0"
    assert any(
        r["id"] == "traceai" and r["status"] == "maintained" for r in body["registry"]
    )
    assert all(r["id"] != UNIDENTIFIED_CLIENT_ID for r in body["registry"])


@pytest.mark.django_db
def test_selector_workspace_none_returns_empty_clients_and_registry():
    result = client_libraries_for(None)
    assert result["window_days"] == 30
    assert result["clients"] == []
    assert result["notice"] is None
    assert len(result["registry"]) == len(registry())


@pytest.mark.django_db
def test_workspace_isolation_across_two_workspaces_in_same_org():
    org = make_organization()
    owner = add_user(org, level=Level.OWNER)
    ws_a = Workspace.no_workspace_objects.create(
        name="Alpha",
        organization=org,
        created_by=owner,
        is_active=True,
        is_default=True,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Beta",
        organization=org,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    now = timezone.now()
    ClientUsage.objects.create(
        workspace=ws_a,
        client_id="python-sdk",
        version="0.9.0",
        first_seen_at=now,
        last_seen_at=now,
    )
    ClientUsage.objects.create(
        workspace=ws_b,
        client_id="cli",
        version="0.12.0",
        first_seen_at=now,
        last_seen_at=now,
    )

    assert [c["id"] for c in client_libraries_for(ws_a)["clients"]] == ["python-sdk"]
    assert [c["id"] for c in client_libraries_for(ws_b)["clients"]] == ["cli"]
