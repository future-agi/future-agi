# ruff: noqa: F811 -- pytest fixtures come from test_otlp_forwarding
"""Round 2: test-ping deadline and rate limit, extra blocked ranges, header caps."""

import socket
import threading
import time
from unittest.mock import patch

import pytest
from django.core.cache import cache

from tracer.models.project import Project
from tracer.services import otlp_forwarding as svc
from tracer.tests.test_otlp_forwarding import (  # noqa: F401
    BODY,
    SERVICE,
    key,
    project,
    public_dns,
    put,
    url_for,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.mark.parametrize(
    "ip",
    [
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::1",
        "2002::1",
        "198.18.0.1",
        "198.19.255.254",
        "192.0.0.8",
        "192.0.0.170",
    ],
)
def test_extra_ranges_blocked(ip):
    assert svc.is_blocked_ip(ip) is True


def test_public_still_allowed():
    assert svc.is_blocked_ip("93.184.216.34") is False
    assert svc.is_blocked_ip("198.20.0.1") is False


def test_too_many_headers_rejected(auth_client, project):
    headers = {f"x-h{i}": "v" for i in range(33)}
    assert put(auth_client, project, headers=headers).status_code == 400
    headers = {f"x-h{i}": "v" for i in range(32)}
    assert put(auth_client, project, headers=headers).status_code == 200


def test_oversize_single_header_rejected(auth_client, project):
    resp = put(auth_client, project, headers={"x-big": "a" * 8193})
    assert resp.status_code == 400
    assert "a" * 100 not in resp.content.decode()


def test_oversize_total_headers_rejected(auth_client, project):
    headers = {f"x-h{i}": "a" * 1000 for i in range(9)}
    assert put(auth_client, project, headers=headers).status_code == 400


def test_trickling_server_hits_total_deadline():
    client_end, server_end = socket.socketpair()
    stop = threading.Event()

    def trickle():
        server_end.settimeout(5)
        try:
            server_end.recv(65536)
            for ch in b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok":
                if stop.is_set():
                    return
                server_end.sendall(bytes([ch]))
                time.sleep(0.3)
        except OSError:
            pass

    t = threading.Thread(target=trickle, daemon=True)
    t.start()

    def fake_connect(self):
        self.sock = client_end

    start = time.monotonic()
    with patch.object(svc._PinnedHTTPSConnection, "connect", fake_connect):
        with pytest.raises(Exception) as exc:
            svc._http_post(
                url="https://otel.customer.example/v1/traces",
                ip="93.184.216.34",
                headers={"Authorization": "Bearer super-secret-token"},
                body=b"{}",
                timeout=1.0,
            )
    stop.set()
    elapsed = time.monotonic() - start
    assert elapsed < 2.5
    assert "super-secret-token" not in repr(exc.value)
    server_end.close()


def test_deadline_default_is_bounded():
    assert svc.TEST_TIMEOUT_SECONDS <= 10


def test_trickle_reports_plain_error(auth_client, project):
    put(auth_client, project)
    with patch(f"{SERVICE}._http_post", side_effect=TimeoutError("deadline")):
        resp = auth_client.post(url_for(project, "test/"), {}, format="json")
    assert resp.json()["ok"] is False
    assert "TimeoutError" in resp.json()["error"]


def test_test_ping_rate_limited(auth_client, project):
    put(auth_client, project)
    with patch(f"{SERVICE}._http_post", return_value=200) as post:
        codes = [
            auth_client.post(url_for(project, "test/"), {}, format="json")
            for _ in range(6)
        ]
    assert [r.status_code for r in codes[:5]] == [200] * 5
    assert codes[5].status_code == 429
    body = codes[5].json()
    assert body["ok"] is False and body["error"]
    assert post.call_count == 5


def test_rate_limit_is_per_project(auth_client, project, organization, workspace):
    put(auth_client, project)
    other = Project.objects.create(
        name="other otlp",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    put(auth_client, other)
    with patch(f"{SERVICE}._http_post", return_value=200):
        for _ in range(5):
            auth_client.post(url_for(project, "test/"), {}, format="json")
        assert (
            auth_client.post(url_for(project, "test/"), {}, format="json").status_code
            == 429
        )
        assert (
            auth_client.post(url_for(other, "test/"), {}, format="json").status_code
            == 200
        )
