"""Hosted runs reach the platform only through the configured public URL, never
through the Host a request arrives with."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from simulate.models import HostedHarnessJob
from simulate.serializers.harness_release import HarnessDesignRequestSerializer
from simulate.services.harness_designs import design_base_url
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _hostname_from_url
from simulate.tests.test_harness_provider import _v1_payload

CONFIGURED = "https://platform.example"
OTHER_HOST = "other.example"
UNUSABLE = [
    ("", "public_base_url_missing"),
    ("http://platform.example", "public_base_url_invalid"),
    ("https:///no-host", "public_base_url_invalid"),
]


class _Job:
    id = "11111111-1111-1111-1111-111111111111"
    # Past "received" and with no design review, so dispatch starts the workflow.
    state = "queued"
    payload = {
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
        }
    }


@pytest.fixture
def hosted(settings):
    settings.HARNESS_PROVIDER = "daytona"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.HARNESS_VERSIONING_ENABLED = False
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    settings.ALLOWED_HOSTS = ["testserver", OTHER_HOST]
    return settings


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _post(client, workspace, key, host):
    return client.post(
        "/simulate/api/harness-jobs/",
        _v1_payload(),
        format="json",
        HTTP_HOST=host,
        HTTP_IDEMPOTENCY_KEY=key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _other_host_request(**fields):
    return SimpleNamespace(
        headers={},
        get_host=lambda: OTHER_HOST,
        build_absolute_uri=lambda _path: f"https://{OTHER_HOST}/",
        **fields,
    )


def _design_request(user, workspace, key):
    serializer = HarnessDesignRequestSerializer(
        data={
            "name": "Orders",
            "requirements": "Handle purchase inquiries",
            "idempotency_key": key,
        }
    )
    serializer.is_valid(raise_exception=True)
    return _other_host_request(
        user=user,
        organization=user.organization,
        workspace=workspace,
        validated_data=serializer.validated_data,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_start_with_other_host_is_refused_without_an_https_public_url(
    hosted, user, workspace, configured, error
):
    hosted.HARNESS_PUBLIC_BASE_URL = configured

    with (
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch(
            "simulate.services.harness_provider._validate_known_hosted_egress"
        ) as egress,
        patch("simulate.services.harness_usage.require_harness_run_usage"),
    ):
        response = _post(_client(user), workspace, "no-public-url", OTHER_HOST)

    assert response.status_code == 500
    assert response.json()["error"] == error
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    egress.assert_not_called()
    start.assert_not_called()


@pytest.mark.django_db
def test_callback_url_and_allowed_host_ignore_the_request_host(hosted, user, workspace):
    hosted.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"
    client = _client(user)

    with (
        patch(
            "simulate.services.hosted_harness.create_hosted_job",
            return_value=(_Job(), True),
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch(
            "simulate.services.harness_provider._validate_known_hosted_egress"
        ) as egress,
        patch("simulate.services.harness_provider.serialize_job", return_value={}),
        patch("simulate.services.harness_provider._validate_required_credential_files"),
        patch("simulate.services.harness_usage.require_harness_run_usage"),
    ):
        for key, host in (("own-host", "testserver"), ("other-host", OTHER_HOST)):
            response = _post(client, workspace, key, host)
            assert response.status_code == 202

    assert [call.args[1] for call in start.call_args_list] == [CONFIGURED] * 2
    assert [call.args[1] for call in egress.call_args_list] == [CONFIGURED] * 2
    # The sandbox's allowed platform host is read from the workflow's base URL.
    assert _hostname_from_url(start.call_args.args[1]) == "platform.example"


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_preflight_is_refused_without_an_https_public_url(settings, configured, error):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    request = _other_host_request(validated_data=_v1_payload())

    with patch(
        "simulate.services.harness_provider._validate_known_hosted_egress"
    ) as egress:
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 500
    assert response.data["error"] == error
    egress.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_design_start_is_refused_without_an_https_public_url(
    user, workspace, settings, storage, monkeypatch, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    launches = []
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda org: None
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launches.append(args),
    )

    response = HostedHarnessProvider().create_design(
        _design_request(user, workspace, "design-no-url")
    )

    assert response.status_code == 500
    assert response.data["error"] == error
    assert not HostedHarnessJob.no_workspace_objects.filter(
        idempotency_key="design-no-url"
    ).exists()
    assert launches == []


@pytest.mark.django_db
def test_design_start_uses_the_configured_url_whatever_the_host(
    user, workspace, settings, storage, monkeypatch
):
    settings.HARNESS_PUBLIC_BASE_URL = CONFIGURED
    launches = []
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda org: None
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launches.append(args),
    )

    response = HostedHarnessProvider().create_design(
        _design_request(user, workspace, "design-configured")
    )

    assert response.status_code == 202, response.data
    job = HostedHarnessJob.no_workspace_objects.get(idempotency_key="design-configured")
    assert [(args[0], args[1]) for args in launches] == [(str(job.id), CONFIGURED)]


def test_design_base_url_ignores_the_request_host(settings):
    settings.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"

    assert design_base_url(_other_host_request()) == CONFIGURED


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_design_base_url_refuses_a_missing_or_plain_http_url(
    settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured

    with pytest.raises(HostedHarnessError) as refused:
        design_base_url(_other_host_request())

    assert refused.value.code == error


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_reruns_are_refused_without_an_https_public_url(settings, configured, error):
    from simulate.services.hosted_harness import rerun_calls_in_run

    settings.HARNESS_PUBLIC_BASE_URL = configured
    with pytest.raises(HostedHarnessError) as saved:
        HostedHarnessProvider().rerun_saved(
            "job", organization=None, workspace=None, environment_values={}
        )
    with pytest.raises(HostedHarnessError) as calls:
        rerun_calls_in_run(None, [])

    assert saved.value.code == error
    assert calls.value.code == error
