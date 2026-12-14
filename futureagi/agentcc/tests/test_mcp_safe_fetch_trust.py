"""The certificates the SSRF-guarded MCP fetcher trusts: the public roots
(certifi) always, and the operator's own CA bundle named by SSL_CERT_FILE in
addition, the variable the gateway in the same deployment already honours.
Without it an MCP server behind a private CA is never discovered.

No test reaches a network: each opens the pinned pool and reads the trust
store of its TLS context.
"""

import datetime

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from agentcc.services import mcp_safe_fetch as safe

PRIVATE_CN = "mcp.private-ca.test"


def _self_signed_ca(path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, PRIVATE_CN)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


def _context(pool):
    return pool.conn_kw.get("ssl_context")


def _trusted_subjects(pool):
    return [
        dict(part[0] for part in ca["subject"]).get("commonName")
        for ca in _context(pool).get_ca_certs()
    ]


def _certifi_count():
    import ssl

    return len(ssl.create_default_context(cafile=certifi.where()).get_ca_certs())


def test_pinned_pool_trusts_the_public_roots_by_default(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    pool = safe._open_pool("https", "93.184.215.14", "mcp.example.com", 443, 5.0)
    assert _context(pool) is not None
    subjects = _trusted_subjects(pool)
    assert PRIVATE_CN not in subjects
    assert len(subjects) == _certifi_count()


def test_pinned_pool_adds_the_operator_ca_named_by_ssl_cert_file(monkeypatch, tmp_path):
    ca = _self_signed_ca(tmp_path / "ca.pem")
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    pool = safe._open_pool("https", "11.88.0.13", "mcp.private-ca.test", 8443, 5.0)
    subjects = _trusted_subjects(pool)
    assert PRIVATE_CN in subjects
    # In addition to the public roots, never instead of them.
    assert len(subjects) == _certifi_count() + 1


def test_pinned_pool_ignores_an_ssl_cert_file_that_does_not_exist(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    pool = safe._open_pool("https", "93.184.215.14", "mcp.example.com", 443, 5.0)
    assert len(_trusted_subjects(pool)) == _certifi_count()


def test_pinned_pool_still_checks_the_certificate_and_the_host_name(monkeypatch):
    import ssl

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    pool = safe._open_pool("https", "93.184.215.14", "mcp.example.com", 443, 5.0)
    assert _context(pool).verify_mode == ssl.CERT_REQUIRED
    assert pool.assert_hostname == "mcp.example.com"
    assert pool.conn_kw.get("server_hostname") == "mcp.example.com"


@pytest.mark.parametrize("scheme", ["http"])
def test_plain_http_pool_has_no_tls_context(scheme, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    pool = safe._open_pool(scheme, "11.88.0.13", "mcp.private-ca.test", 8080, 5.0)
    assert "ssl_context" not in pool.conn_kw
