"""safe_fetch with methods other than HEAD/GET and with a request body."""

import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from requests.utils import DEFAULT_CA_BUNDLE_PATH, extract_zipped_paths

from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, safe_fetch


def _upstream(status, body=b"", headers=None):
    """A urllib3-like response from the pinned connection pool."""
    response = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


@pytest.fixture
def pinned_pool():
    """Resolve to a checked address and hand out a fake pool; no network."""
    with (
        patch(
            "tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="203.0.113.10"
        ) as resolve,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        yield resolve, open_pool


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_body_is_sent_to_the_checked_address(pinned_pool, method):
    resolve, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(201, b'{"id": 7}')

    response = safe_fetch(
        "https://api.example.com/items?x=1",
        method=method,
        body=b'{"name": "a"}',
        headers={"Content-Type": "application/json"},
        follow_redirects=False,
    )

    resolve.assert_called_once_with("api.example.com")
    open_pool.assert_called_once_with(
        "https", "203.0.113.10", "api.example.com", 443, 5
    )
    call = open_pool.return_value.request.call_args
    assert call.args == (method, "/items?x=1")
    assert call.kwargs["body"] == b'{"name": "a"}'
    assert call.kwargs["headers"]["Host"] == "api.example.com"
    assert call.kwargs["redirect"] is False
    assert response.status_code == 201
    assert response.content == b'{"id": 7}'


def test_caller_host_header_preserves_the_url_identity_for_tls():
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
        patch("tfc.utils.ssrf_guard.urllib3.HTTPSConnectionPool") as pool,
    ):
        resolve.return_value = [(socket.AF_INET, 1, 6, "", ("1.1.1.1", 0))]
        request = pool.return_value.request
        request.return_value = _upstream(200)

        safe_fetch(
            "https://service.example.invalid/check",
            headers={"Host": "route.example.invalid"},
            follow_redirects=False,
        )

    assert pool.call_count == 1
    assert pool.call_args.args == ("1.1.1.1",)
    assert pool.call_args.kwargs["assert_hostname"] == "service.example.invalid"
    assert pool.call_args.kwargs["server_hostname"] == "service.example.invalid"
    assert pool.call_args.kwargs["cert_reqs"] == "CERT_REQUIRED"
    assert request.call_args.kwargs["headers"] == {"Host": "route.example.invalid"}


def _proxy_identity(directory: Path) -> tuple[ssl.SSLContext, Path]:
    hostname = "proxy.example.invalid"
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, hostname)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), False)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "proxy.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = directory / "key.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context, cert_path


@pytest.mark.parametrize("variable", ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
def test_https_proxy_trusts_the_selected_bundle(monkeypatch, tmp_path, variable):
    context, bundle = _proxy_identity(tmp_path)
    for name in (
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    if variable == "REQUESTS_CA_BUNDLE":
        monkeypatch.setenv("CURL_CA_BUNDLE", str(tmp_path / "unused.pem"))
    monkeypatch.setenv(variable, str(bundle))
    monkeypatch.setenv("https_proxy", "https://proxy.example.invalid:8443")
    monkeypatch.setenv("no_proxy", "other.example.invalid")
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 0))]
    client, peer = socket.socketpair()

    def receive_connect() -> bytes:
        with (
            context.wrap_socket(peer, server_side=True) as conn,
            conn.makefile("rb") as reader,
        ):
            target: bytes = reader.readline()
            # CONNECT proves the proxy handshake succeeded; no origin is needed.
            conn.sendall(b"HTTP/1.0 503 Service Unavailable\r\n\r\n")
            return target

    with (
        client,
        peer,
        patch.object(socket, "getaddrinfo", return_value=answers),
        patch.object(
            urllib3.connection.HTTPConnection,
            "_new_conn",
            return_value=client,
        ),
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        peer.settimeout(5)
        received = worker.submit(receive_connect)
        with pytest.raises(ValueError, match="503"):
            safe_fetch(
                "https://voice.example.invalid/",
                use_https_proxy=True,
                total_timeout=5,
            )
        assert received.result().startswith(b"CONNECT 1.1.1.1:443 HTTP/")


@pytest.mark.parametrize("use_https_proxy", [True, False])
def test_default_ca_matches_transport_mode(monkeypatch, tmp_path, use_https_proxy):
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    ssl_bundle = str(tmp_path / "deployment.pem")
    monkeypatch.setenv("SSL_CERT_FILE", ssl_bundle)
    monkeypatch.setenv("no_proxy", "*")
    with (
        patch("tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="1.1.1.1"),
        patch.object(urllib3.HTTPSConnectionPool, "request", autospec=True) as send,
    ):
        send.return_value = _upstream(200)
        safe_fetch("https://voice.example.invalid/", use_https_proxy=use_https_proxy)

    send.assert_called_once()
    pool = send.call_args.args[0]
    default_bundle = extract_zipped_paths(DEFAULT_CA_BUNDLE_PATH)
    assert pool.ca_certs == (default_bundle if use_https_proxy else ssl_bundle)
    assert pool.cert_reqs == "CERT_REQUIRED"


def test_socks_route_dials_the_checked_address_within_the_budget(monkeypatch):
    socks = pytest.importorskip("socks")
    monkeypatch.setenv("https_proxy", "socks5h://proxy.example.invalid:1080")
    monkeypatch.setenv("no_proxy", "other.example.invalid")
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 0))]
    with (
        patch.object(socket, "getaddrinfo", return_value=answers),
        patch.object(socks, "create_connection", side_effect=OSError) as dial,
        patch.object(urllib3.connection.HTTPConnection, "_new_conn") as direct,
        pytest.raises(ValueError),
    ):
        safe_fetch(
            "https://voice.example.invalid/",
            use_https_proxy=True,
            total_timeout=3,
        )

    direct.assert_not_called()
    dial.assert_called_once()
    assert dial.call_args.args == (("1.1.1.1", 443),)
    assert dial.call_args.kwargs["proxy_addr"] == "proxy.example.invalid"
    assert dial.call_args.kwargs["proxy_port"] == 1080
    assert 0 < dial.call_args.kwargs["timeout"] <= 3


@pytest.mark.parametrize("char", ["\\", "\t", "\r", "\n", "\x00", "\x7f"])
def test_invalid_url_characters_are_refused_before_lookup(pinned_pool, char):
    resolve, open_pool = pinned_pool

    with pytest.raises(SsrfBlocked):
        safe_fetch(f"https://service.example.invalid/a{char}b")

    resolve.assert_not_called()
    open_pool.assert_not_called()


@pytest.mark.parametrize(
    ("family", "address", "allowed"),
    [
        (socket.AF_INET, "10.0.0.5", True),
        (socket.AF_INET, "127.0.0.1", False),
        (socket.AF_INET6, "2002:7f00:1::", False),
    ],
)
def test_private_opt_in_checks_every_https_address(family, address, allowed):
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        resolve.return_value = [
            (socket.AF_INET, 1, 6, "", ("1.1.1.1", 0)),
            (family, 1, 6, "", (address, 0)),
        ]
        url = "https://service.example.invalid/check"
        if allowed:
            open_pool.return_value.request.return_value = _upstream(200)
            assert safe_fetch(url, allow_private=True).status_code == 200
            open_pool.assert_called_once()
        else:
            with pytest.raises(SsrfBlocked):
                safe_fetch(url, allow_private=True)
            open_pool.assert_not_called()

    resolve.assert_called_once()


def test_get_without_body_passes_no_body(pinned_pool):
    _, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(200, b"ok")

    response = safe_fetch("https://api.example.com/", method="GET")

    assert "body" not in open_pool.return_value.request.call_args.kwargs
    assert response.content == b"ok"


@pytest.mark.parametrize(
    ("url", "target"),
    [
        (
            "https://api.example.com/v1/items;format=json?x=1",
            "/v1/items;format=json?x=1",
        ),
        ("https://api.example.com/v1/items;?x=1", "/v1/items;?x=1"),
        ("https://api.example.com/lookup/a;", "/lookup/a;"),
    ],
)
def test_path_parameters_are_kept_in_the_request_target(pinned_pool, url, target):
    _, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(200, b"ok")

    safe_fetch(url, method="GET")

    call = open_pool.return_value.request.call_args
    assert call.args == ("GET", target)


def test_failed_lookup_raises_host_not_resolved():
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=socket.gaierror("Name or service not known"),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        pytest.raises(HostNotResolved),
    ):
        safe_fetch("https://missing.example.com/", method="GET")

    open_pool.assert_not_called()


def test_head_body_is_not_read(pinned_pool):
    _, open_pool = pinned_pool
    upstream = _upstream(200, b"ignored")
    open_pool.return_value.request.return_value = upstream

    response = safe_fetch("https://api.example.com/", method="HEAD")

    upstream.stream.assert_not_called()
    assert response.content == b""


def test_redirect_is_returned_not_followed(pinned_pool):
    resolve, open_pool = pinned_pool
    open_pool.return_value.request.return_value = _upstream(
        302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
    )

    response = safe_fetch(
        "https://api.example.com/start",
        method="POST",
        body=b"{}",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.content == b""
    resolve.assert_called_once()
    open_pool.assert_called_once()


@pytest.mark.parametrize(
    ("method", "body"),
    [("POST", None), ("DELETE", None), ("GET", b"{}")],
)
def test_redirects_must_be_off_for_requests_that_change_or_carry_data(
    pinned_pool, method, body
):
    resolve, open_pool = pinned_pool

    with pytest.raises(ValueError, match="follow_redirects=False"):
        safe_fetch("https://api.example.com/", method=method, body=body)

    resolve.assert_not_called()
    open_pool.assert_not_called()


def test_unknown_method_is_refused(pinned_pool):
    resolve, open_pool = pinned_pool

    with pytest.raises(ValueError):
        safe_fetch("https://api.example.com/", method="TRACE")

    resolve.assert_not_called()
    open_pool.assert_not_called()


def test_post_to_internal_address_never_connects():
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.5", 0))],
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        pytest.raises(SsrfBlocked),
    ):
        safe_fetch(
            "https://internal.example.com/",
            method="POST",
            body=b"{}",
            follow_redirects=False,
        )

    open_pool.assert_not_called()
