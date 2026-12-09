"""Per-project OTLP forwarding settings API, SSRF guard and test ping."""

import ipaddress
import json
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

PUBLIC_IP = "93.184.216.34"
SERVICE = "tracer.services.otlp_forwarding"


def addrinfo(*ips):
    def _resolve(host, port, *args, **kwargs):
        try:  # like the real resolver, a literal IP resolves to itself
            ipaddress.ip_address(host)
            resolved = (host,)
        except ValueError:
            resolved = ips
        return [
            (2 if ":" not in ip else 10, 1, 6, "", (ip, port or 443)) for ip in resolved
        ]

    return _resolve


@pytest.fixture(autouse=True)
def key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def public_dns():
    with patch(f"{SERVICE}.socket.getaddrinfo", addrinfo(PUBLIC_IP)):
        yield


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name="otlp project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )


def url_for(project, suffix=""):
    return f"/tracer/project/{project.id}/otlp-forwarding/{suffix}"


BODY = {
    "endpoint_url": "https://otel.customer.example/v1/traces",
    "headers": {"Authorization": "Bearer super-secret-token"},
    "enabled": True,
    "sampling_ratio": 0.25,
}


def put(auth_client, project, **overrides):
    return auth_client.put(url_for(project), {**BODY, **overrides}, format="json")


def test_get_defaults_when_unconfigured(auth_client, project):
    response = auth_client.get(url_for(project))
    assert response.status_code == 200
    assert response.json() == {
        "endpoint_url": "",
        "enabled": False,
        "sampling_ratio": 1.0,
        "has_headers": False,
    }


def test_put_then_get_round_trip(auth_client, project):
    response = put(auth_client, project)
    assert response.status_code == 200
    expected = {
        "endpoint_url": BODY["endpoint_url"],
        "enabled": True,
        "sampling_ratio": 0.25,
        "has_headers": True,
    }
    assert response.json() == expected
    assert auth_client.get(url_for(project)).json() == expected


def test_headers_encrypted_at_rest_and_never_returned(auth_client, project):
    from integrations.services.credentials import CredentialManager
    from tracer.models.otlp_forwarding import ProjectOtlpForwarding

    put_resp = put(auth_client, project)
    get_resp = auth_client.get(url_for(project))
    for resp in (put_resp, get_resp):
        assert "super-secret-token" not in resp.content.decode()
        assert "Authorization" not in resp.content.decode()
    row = ProjectOtlpForwarding.objects.get(project=project)
    blob = bytes(row.headers_encrypted)
    assert b"super-secret-token" not in blob
    assert b"Authorization" not in blob
    assert CredentialManager.decrypt(blob) == BODY["headers"]


def test_omitted_headers_keep_existing_and_empty_clears(auth_client, project):
    from integrations.services.credentials import CredentialManager
    from tracer.models.otlp_forwarding import ProjectOtlpForwarding

    put(auth_client, project)
    body = {k: v for k, v in BODY.items() if k != "headers"}
    resp = auth_client.put(url_for(project), {**body, "enabled": False}, format="json")
    assert resp.json()["has_headers"] is True
    assert resp.json()["enabled"] is False
    row = ProjectOtlpForwarding.objects.get(project=project)
    assert CredentialManager.decrypt(bytes(row.headers_encrypted)) == BODY["headers"]

    resp = put(auth_client, project, headers={})
    assert resp.json()["has_headers"] is False
    row.refresh_from_db()
    assert not row.headers_encrypted


def test_delete_removes_configuration(auth_client, project):
    from tracer.models.otlp_forwarding import ProjectOtlpForwarding

    put(auth_client, project)
    assert auth_client.delete(url_for(project)).status_code in (200, 204)
    assert not ProjectOtlpForwarding.objects.filter(project=project).exists()
    assert auth_client.get(url_for(project)).json()["endpoint_url"] == ""


def test_other_organization_gets_404(project):
    from accounts.models import User

    other_org = Organization.objects.create(name="Other Org")
    intruder = User.objects.create_user(
        email="intruder-otlp@futureagi.com",
        password="testpassword123",
        name="Intruder",
        organization=other_org,
    )
    other_ws = Workspace.objects.create(
        name="Other WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=intruder,
    )
    client = APIClient()
    client.force_authenticate(user=intruder)
    client.workspace = other_ws
    for call in (
        lambda: client.get(url_for(project)),
        lambda: client.put(url_for(project), BODY, format="json"),
        lambda: client.delete(url_for(project)),
        lambda: client.post(url_for(project, "test/"), {}, format="json"),
    ):
        assert call().status_code == 404


def test_unauthenticated_refused(api_client, project):
    assert api_client.get(url_for(project)).status_code in (401, 403)


def test_http_scheme_refused(auth_client, project):
    resp = put(
        auth_client, project, endpoint_url="http://otel.customer.example/v1/traces"
    )
    assert resp.status_code == 400


def test_private_ip_refused(auth_client, project):
    assert (
        put(auth_client, project, endpoint_url="https://10.1.2.3/v1/traces").status_code
        == 400
    )


def test_loopback_ip_refused(auth_client, project):
    assert (
        put(
            auth_client, project, endpoint_url="https://127.0.0.1/v1/traces"
        ).status_code
        == 400
    )
    assert (
        put(auth_client, project, endpoint_url="https://[::1]/v1/traces").status_code
        == 400
    )


def test_link_local_ip_refused(auth_client, project):
    assert (
        put(auth_client, project, endpoint_url="https://169.254.10.10/").status_code
        == 400
    )


def test_metadata_ip_refused(auth_client, project):
    assert (
        put(
            auth_client, project, endpoint_url="https://169.254.169.254/latest"
        ).status_code
        == 400
    )


@pytest.mark.parametrize(
    "host",
    [
        "0.0.0.0",
        "224.0.0.1",
        "100.64.0.1",
        "192.168.1.1",
        "172.16.0.5",
        "[fc00::1]",
        "[fe80::1]",
        "[::]",
    ],
)
def test_other_blocked_ranges_refused(auth_client, project, host):
    assert (
        put(auth_client, project, endpoint_url=f"https://{host}/v1").status_code == 400
    )


def test_hostname_resolving_to_private_refused_if_any_record_private(
    auth_client, project
):
    with patch(f"{SERVICE}.socket.getaddrinfo", addrinfo(PUBLIC_IP, "10.0.0.7")):
        resp = put(auth_client, project)
    assert resp.status_code == 400


def test_unresolvable_host_refused(auth_client, project):
    import socket

    with patch(f"{SERVICE}.socket.getaddrinfo", side_effect=socket.gaierror("nope")):
        assert put(auth_client, project).status_code == 400


@pytest.mark.parametrize("ratio", [-0.01, 1.01, 5])
def test_sampling_ratio_bounds_refused(auth_client, project, ratio):
    assert put(auth_client, project, sampling_ratio=ratio).status_code == 400


@pytest.mark.parametrize("ratio", [0, 0.0, 1, 1.0])
def test_sampling_ratio_edges_accepted(auth_client, project, ratio):
    assert put(auth_client, project, sampling_ratio=ratio).status_code == 200


def test_test_ping_sends_one_span_with_decrypted_headers(auth_client, project):
    put(auth_client, project)
    with patch(f"{SERVICE}._http_post", return_value=200) as post:
        resp = auth_client.post(url_for(project, "test/"), {}, format="json")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "status_code": 200}
    assert post.call_count == 1
    sent = post.call_args
    flat = repr(sent)
    assert "otel.customer.example" in flat
    assert "Bearer super-secret-token" in flat
    payload = json.loads(sent.kwargs["body"])
    spans = [
        s
        for rs in payload["resourceSpans"]
        for ss in rs["scopeSpans"]
        for s in ss["spans"]
    ]
    assert len(spans) == 1
    assert sent.kwargs["ip"] == PUBLIC_IP
    assert "super-secret-token" not in resp.content.decode()


def test_test_ping_reports_upstream_failure_without_secrets(auth_client, project):
    put(auth_client, project)
    with patch(f"{SERVICE}._http_post", return_value=401):
        resp = auth_client.post(url_for(project, "test/"), {}, format="json")
    body = resp.json()
    assert body["ok"] is False and body["status_code"] == 401
    assert "super-secret-token" not in resp.content.decode()


def test_test_ping_network_error_has_no_secret(auth_client, project):
    put(auth_client, project)
    with patch(
        f"{SERVICE}._http_post", side_effect=OSError("boom Bearer super-secret-token")
    ):
        resp = auth_client.post(url_for(project, "test/"), {}, format="json")
    body = resp.json()
    assert body["ok"] is False and body["error"]
    assert "super-secret-token" not in resp.content.decode()


def test_test_ping_refuses_when_dns_now_private(auth_client, project):
    put(auth_client, project)
    with (
        patch(f"{SERVICE}.socket.getaddrinfo", addrinfo("169.254.169.254")),
        patch(f"{SERVICE}._http_post") as post,
    ):
        resp = auth_client.post(url_for(project, "test/"), {}, format="json")
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    post.assert_not_called()


def test_test_ping_without_configuration(auth_client, project):
    with patch(f"{SERVICE}._http_post") as post:
        resp = auth_client.post(url_for(project, "test/"), {}, format="json")
    assert resp.status_code == 400
    post.assert_not_called()
