"""Deepgram speech-to-text checks the certificate and the host name of the server.

The WebSocket request carries the API key and the audio, so neither may leave the
process until the server has proved who it is. The handshake tests talk to a TLS
server on the loopback address; no test reaches a network.
"""

import ipaddress
import socket
import ssl
import threading
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import websocket
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from agentic_eval.core_evals.run_prompt.other_services.deepgram_response import (
    _transcribe_via_websocket,
)

LOOPBACK = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
OTHER_HOST = x509.DNSName("other.example.test")
API_KEY = "test-api-key"


def _self_signed_certificate(folder, host):
    """A certificate for ``host`` that signs itself, in one file with its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "speech.example.test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([host]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = folder / "server.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    return str(path)


@contextmanager
def _tls_server(certificate):
    """Refuse one request with a 403 and keep the bytes sent after the handshake."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    received = []

    def serve():
        # A client that rejects the certificate ends the handshake with an SSLError,
        # which is an OSError.
        with suppress(OSError):
            connection, _ = listener.accept()
            connection.settimeout(10)
            with context.wrap_socket(connection, server_side=True) as tls:
                received.append(tls.recv(65536))
                tls.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(10)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield f"wss://127.0.0.1:{listener.getsockname()[1]}/v2/listen", received
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_connection_requires_a_certificate_and_a_matching_host_name():
    with (
        patch.object(
            websocket, "create_connection", side_effect=ConnectionError
        ) as connect,
        pytest.raises(ConnectionError),
    ):
        _transcribe_via_websocket("wss://api.deepgram.com/v2/listen", b"", API_KEY)

    context = connect.call_args.kwargs["sslopt"]["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize(
    ("host", "trusted"),
    [
        pytest.param(LOOPBACK, False, id="untrusted-issuer"),
        pytest.param(OTHER_HOST, True, id="other-host-name"),
    ],
)
def test_nothing_is_sent_to_a_server_that_fails_the_check(
    host, trusted, tmp_path, monkeypatch
):
    certificate = _self_signed_certificate(tmp_path, host)
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", certificate)
    else:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)

    with (
        _tls_server(certificate) as (url, received),
        pytest.raises(ssl.SSLCertVerificationError),
    ):
        _transcribe_via_websocket(url, b"", API_KEY)

    assert received == []


def test_a_ca_named_by_ssl_cert_file_is_trusted(tmp_path, monkeypatch):
    certificate = _self_signed_certificate(tmp_path, LOOPBACK)
    monkeypatch.setenv("SSL_CERT_FILE", certificate)

    # The 403 comes after the handshake, so it shows that the certificate passed.
    with (
        _tls_server(certificate) as (url, received),
        pytest.raises(websocket.WebSocketBadStatusException),
    ):
        _transcribe_via_websocket(url, b"", API_KEY)

    assert f"Authorization: Token {API_KEY}".encode() in received[0]
