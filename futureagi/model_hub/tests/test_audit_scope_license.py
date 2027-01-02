"""The Audit Logs license at GET /model-hub/audit/.

Workspace and organization history need it. The history of one dataset or
experiment does not, and events are recorded with or without it.
"""

from datetime import timedelta
from typing import Any
from unittest.mock import Mock

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditAction, AuditScope
from accounts.models.user import OrgApiKey, User
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.serializers.dataset_audit import SCOPE_ERROR
from model_hub.tests.dataset_collab_tenants import make_tenant
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.constants.levels import Level
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
)
from tfc.tests.sign_in import SignedInClient, sign_in
from tfc.utils.audit import log_audit

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
preserve_capability_service = capability_testing.preserve_capability_service

URL = "/model-hub/audit/"
ORGANIZATION_READER_URL = "/accounts/organization/audit-logs/"


def _install_license(*features: str, missing: bool = False) -> None:
    """Run as a self-hosted EE install whose license has ``features``, or with
    no license at all."""
    now = timezone.now()
    snapshot = (
        LicenseSnapshot(state=LicenseState.MISSING)
        if missing
        else LicenseSnapshot(
            state=LicenseState.ACTIVE,
            features=frozenset(features),
            issued_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=30),
            grace_ends_at=now + timedelta(days=60),
            validated_at=now,
        )
    )
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=Mock(get_snapshot=Mock(return_value=snapshot)),
    )


@pytest.fixture(autouse=True)
def _no_license(preserve_capability_service: None) -> None:
    _install_license(missing=True)


@pytest.fixture
def tenant() -> dict[str, Any]:
    """An organization with one saved version, one experiment run and one
    organization event, all recorded without a license."""
    tenant: dict[str, Any] = make_tenant("audit-license")
    tenant["version"] = DatasetVersion.all_objects.create(
        dataset=tenant["dataset"],
        organization=tenant["org"],
        workspace=tenant["workspace"],
        created_by=tenant["user"],
        description="Saved snapshot",
    )
    tenant["experiment"] = ExperimentsTable.objects.create(
        name="audit experiment", dataset=tenant["dataset"], user=tenant["user"]
    )
    tenant["run"] = ExperimentRun.all_objects.create(
        experiment=tenant["experiment"],
        dataset_version=tenant["version"],
        started_at=timezone.now(),
        ordinal=1,
    )
    tenant["event"] = log_audit(
        organization=tenant["org"],
        actor=tenant["user"],
        action=AuditAction.GATEWAY_KEY_REVOKED,
        scope=AuditScope.ORGANIZATION,
        target_id=tenant["dataset"].pk,
        changes={"status": "revoked"},
    )
    assert tenant["event"] is not None
    return tenant


def _scope(tenant: dict[str, Any], kind: str) -> str:
    return f"{kind}:{tenant['org' if kind == 'organization' else kind].pk}"


def _read(client: APIClient, scope: str, **params: str | int) -> Any:
    return client.get(URL, {"scope": scope, **params})


def _workspace_user(tenant: dict[str, Any], role: str) -> User:
    """An organization Member with ``role`` in the tenant's workspace."""
    user = add_user(tenant["org"], level=Level.MEMBER)
    create_workspace_membership(
        workspace=tenant["workspace"],
        user=user,
        role=role,
        level=Level.STRING_TO_LEVEL[role],
    )
    return user


def _key_client(tenant: dict[str, Any], *, workspace_bound: bool) -> APIClient:
    key = OrgApiKey.no_workspace_objects.create(
        name="Audit key",
        organization=tenant["org"],
        workspace=tenant["workspace"],
        type="user",
        user=tenant["user"],
    )
    if not workspace_bound:
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _client(tenant: dict[str, Any], reader: str) -> APIClient:
    if reader == "workspace key":
        return _key_client(tenant, workspace_bound=True)
    if reader == "organization key":
        return _key_client(tenant, workspace_bound=False)
    users = {
        "owner": lambda: tenant["user"],
        "admin": lambda: add_user(tenant["org"], level=Level.ADMIN),
        "workspace admin": lambda: _workspace_user(tenant, "workspace_admin"),
        "workspace member": lambda: _workspace_user(tenant, "workspace_member"),
    }
    return sign_in(users[reader](), workspace=tenant["workspace"])


def _assert_refused(response: Any, code: str = "LICENSE_MISSING") -> None:
    assert response.status_code == 402, response.content
    body = response.json()
    assert body["upgrade_required"] is True
    assert body["code"] == code
    assert body["error"]["detail"]["feature"] == "audit_logs"
    assert "entries" not in body


@pytest.mark.parametrize(
    "reader,kind",
    [
        ("owner", "workspace"),
        ("admin", "workspace"),
        ("workspace admin", "workspace"),
        ("workspace key", "workspace"),
        ("owner", "organization"),
        ("admin", "organization"),
        ("organization key", "organization"),
    ],
)
def test_events_recorded_without_a_license_are_listed_once_it_is_installed(
    tenant: dict[str, Any], reader: str, kind: str
) -> None:
    client = _client(tenant, reader)

    _assert_refused(_read(client, _scope(tenant, kind)))

    _install_license("audit_logs")
    response = _read(client, _scope(tenant, kind))
    assert response.status_code == 200, response.content
    recorded = {
        "workspace": f"version:{tenant['version'].pk}",
        "organization": f"log:{tenant['event'].pk}",
    }[kind]
    assert recorded in [entry["id"] for entry in response.json()["entries"]]


@pytest.mark.parametrize("kind", ["workspace", "organization"])
def test_the_refusal_matches_the_organization_audit_log(
    tenant: dict[str, Any], kind: str
) -> None:
    client = _client(tenant, "owner")

    response = _read(client, _scope(tenant, kind))

    _assert_refused(response)
    assert response.json() == client.get(ORGANIZATION_READER_URL).json()


@pytest.mark.parametrize("reader", ["owner", "workspace member", "workspace key"])
@pytest.mark.parametrize("kind,record", [("dataset", "version"), ("experiment", "run")])
def test_the_history_of_one_dataset_or_experiment_needs_no_license(
    tenant: dict[str, Any], reader: str, kind: str, record: str
) -> None:
    response = _read(_client(tenant, reader), _scope(tenant, kind))

    assert response.status_code == 200, response.content
    assert f"{record}:{tenant[record].pk}" in [
        entry["id"] for entry in response.json()["entries"]
    ]


@pytest.mark.parametrize("kind", ["workspace", "organization"])
def test_the_pages_of_a_csv_export_need_the_license(
    tenant: dict[str, Any], kind: str
) -> None:
    # The export reads this endpoint page by page; it has no route of its own.
    client = _client(tenant, "owner")
    scope = _scope(tenant, kind)
    # The workspace has two events already; this gives the organization two.
    log_audit(
        organization=tenant["org"],
        actor=tenant["user"],
        action=AuditAction.GATEWAY_KEY_CREATED,
        scope=AuditScope.ORGANIZATION,
        target_id=tenant["dataset"].pk,
    )
    _assert_refused(_read(client, scope, page_size=100))

    _install_license("audit_logs")
    first = _read(client, scope, page_size=1)
    assert first.status_code == 200, first.content
    cursor = first.json()["next_cursor"]
    assert cursor

    _install_license(missing=True)
    _assert_refused(_read(client, scope, page_size=1, cursor=cursor))


@pytest.mark.parametrize(
    "reader,kind",
    [
        ("workspace member", "workspace"),
        ("workspace member", "organization"),
        ("workspace admin", "organization"),
        ("workspace key", "organization"),
    ],
)
def test_the_role_is_checked_before_the_license(
    tenant: dict[str, Any], reader: str, kind: str
) -> None:
    response = _read(_client(tenant, reader), _scope(tenant, kind))

    assert response.status_code == 403, response.content


@pytest.mark.parametrize("kind", ["workspace", "organization"])
def test_another_tenant_is_not_found_before_the_license_is_checked(
    tenant: dict[str, Any], kind: str
) -> None:
    other = make_tenant("audit-license-other")

    response = _read(_client(tenant, "owner"), _scope(other, kind))

    assert response.status_code == 404, response.content


@pytest.mark.parametrize("kind", ["workspace", "organization"])
def test_no_other_spelling_of_a_scope_passes_the_license_check(
    tenant: dict[str, Any], kind: str
) -> None:
    client = _client(tenant, "owner")
    scope = _scope(tenant, kind)
    identifier = scope.partition(":")[2]

    for spelling in (f"  {scope} ", f"{kind}:{identifier.upper()}"):
        _assert_refused(_read(client, spelling))
    assert _read(client, f"{kind}:*").status_code == 404
    for unknown in (scope.title(), f"{kind} :{identifier}", kind, "*", ""):
        response = _read(client, unknown)
        assert response.status_code == 400, unknown
        assert response.json()["error"] == SCOPE_ERROR
    assert client.get(URL).status_code == 400


def test_a_prompt_is_not_a_scope_of_this_endpoint(tenant: dict[str, Any]) -> None:
    response = _read(_client(tenant, "owner"), f"prompt:{tenant['dataset'].pk}")

    assert response.status_code == 400, response.content
    assert response.json()["error"] == SCOPE_ERROR


def test_a_license_without_audit_logs_and_the_open_source_image_are_refused(
    tenant: dict[str, Any],
) -> None:
    client = _client(tenant, "owner")
    scope = _scope(tenant, "workspace")

    _install_license("scim")
    _assert_refused(_read(client, scope), code="LICENSE_FEATURE_MISSING")

    service.configure(
        flavor=DeploymentFlavor.OSS, location=DeploymentLocation.SELF_HOSTED
    )
    _assert_refused(_read(client, scope), code="EE_CODE_UNAVAILABLE")


def test_cloud_reads_workspace_history_by_the_organizations_plan(
    tenant: dict[str, Any],
) -> None:
    client = _client(tenant, "owner")
    entitled: set[str] = set()
    resolver = Mock(spec=service.CloudPlanResolver)
    resolver.has_feature.side_effect = lambda org, feature: org in entitled
    resolver.get_upgrade_cta.return_value = None
    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        cloud_plan_resolver=resolver,
    )

    for kind in ("workspace", "organization"):
        _assert_refused(
            _read(client, _scope(tenant, kind)), code="PLAN_FEATURE_MISSING"
        )
    assert _read(client, _scope(tenant, "dataset")).status_code == 200

    entitled.add(str(tenant["org"].pk))
    assert _read(client, _scope(tenant, "workspace")).status_code == 200
