"""Unit tests for ephemeral TLS fixture and RS256 EE license generation."""

from __future__ import annotations

import socket
import ssl
import stat
import sys
import threading
from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import ExtensionOID

SCALE_DIR = Path(__file__).resolve().parent
if str(SCALE_DIR) not in sys.path:
    sys.path.insert(0, str(SCALE_DIR))

import generate_scale_certs


def test_generate_ca_and_server_cert_creates_valid_tls_bundle(tmp_path: Path) -> None:
    extra_ca = tmp_path / "mock-google-ca.pem"
    extra_bundle = generate_scale_certs.generate_ca_and_server_cert(
        tmp_path / "google-src", san_dns=("mock-google",)
    )
    extra_ca.write_bytes(extra_bundle.ca_cert_path.read_bytes())

    out_dir = tmp_path / "scale-tls"
    bundle = generate_scale_certs.generate_ca_and_server_cert(
        out_dir,
        san_dns=("mock-daytona", "localhost"),
        google_ca_path=extra_ca,
    )

    assert bundle.ca_cert_path.is_file()
    assert bundle.server_cert_path.is_file()
    assert bundle.server_key_path.is_file()
    assert bundle.ca_bundle_path.is_file()

    # CA private key must never be persisted to disk.
    written_names = {p.name for p in out_dir.iterdir()}
    assert written_names == {
        "scale-ca.pem",
        "mock-daytona.crt",
        "mock-daytona.key",
        "ca-bundle.pem",
    }

    key_mode = stat.S_IMODE(bundle.server_key_path.stat().st_mode)
    assert key_mode == 0o600
    assert stat.S_IMODE(bundle.ca_cert_path.stat().st_mode) == 0o644
    assert stat.S_IMODE(bundle.server_cert_path.stat().st_mode) == 0o644
    assert stat.S_IMODE(bundle.ca_bundle_path.stat().st_mode) == 0o644

    server_cert = x509.load_pem_x509_certificate(bundle.server_cert_path.read_bytes())
    san = server_cert.extensions.get_extension_for_oid(
        ExtensionOID.SUBJECT_ALTERNATIVE_NAME
    ).value
    assert set(san.get_values_for_type(x509.DNSName)) == {"mock-daytona", "localhost"}

    bundle_pem = bundle.ca_bundle_path.read_text(encoding="utf-8")
    assert bundle_pem.count("-----BEGIN CERTIFICATE-----") == 2

    # Prove real TLS verification succeeds against ca-bundle.pem.
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(
        certfile=str(bundle.server_cert_path), keyfile=str(bundle.server_key_path)
    )
    client_ctx = ssl.create_default_context(cafile=str(bundle.ca_bundle_path))

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def _serve_one() -> None:
        conn, _ = listener.accept()
        try:
            with server_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                tls_conn.recv(16)
                tls_conn.sendall(b"ok")
        finally:
            listener.close()

    server_thread = threading.Thread(target=_serve_one, daemon=True)
    server_thread.start()
    try:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=5.0) as raw_sock,
            client_ctx.wrap_socket(
                raw_sock, server_hostname="mock-daytona"
            ) as tls_client,
        ):
            tls_client.sendall(b"ping")
            assert tls_client.recv(16) == b"ok"
    finally:
        server_thread.join(timeout=5.0)


def test_generated_ephemeral_ee_license_rs256_signature_and_claims() -> None:
    import jwt

    ephemeral = generate_scale_certs.generate_ephemeral_ee_license(
        features=("error_feed",),
        validity_days=7,
    )
    header = jwt.get_unverified_header(ephemeral.license_key)
    assert header["alg"] == "RS256"
    assert header["kid"] == "default"

    decoded = jwt.decode(
        ephemeral.license_key,
        ephemeral.public_key_pem,
        algorithms=["RS256"],
        audience=generate_scale_certs.LICENSE_AUDIENCE,
        issuer=generate_scale_certs.LICENSE_ISSUER,
    )
    assert decoded["typ"] == generate_scale_certs.LICENSE_TYPE_MARKER
    assert decoded["schema_version"] == generate_scale_certs.LICENSE_SCHEMA_VERSION
    assert decoded["band"] == "enterprise"
    assert "error_feed" in decoded["features"]


def test_cli_writes_tls_files_and_license_env(tmp_path: Path) -> None:
    out_dir = tmp_path / "tls"
    license_env = tmp_path / "license.env"
    exit_code = generate_scale_certs.main(
        [
            "--out-dir",
            str(out_dir),
            "--san",
            "mock-daytona,localhost",
            "--write-license-env",
            str(license_env),
            "--features",
            "error_feed",
        ]
    )
    assert exit_code == 0
    assert (out_dir / "ca-bundle.pem").is_file()
    assert license_env.is_file()
    assert stat.S_IMODE(license_env.stat().st_mode) == 0o600
    content = license_env.read_text(encoding="utf-8")
    assert "EE_LICENSE_KEY=" in content
    assert "EE_LICENSE_PUBLIC_KEY=-----BEGIN PUBLIC KEY-----\\n" in content


def test_generate_ca_and_server_cert_rejects_empty_sans(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(ValueError, match="DNS SAN"):
        generate_scale_certs.generate_ca_and_server_cert(tmp_path, san_dns=("", "  "))


def test_write_license_env_file_refuses_path_inside_git_checkout(
    tmp_path: Path,
) -> None:
    import pytest

    fake_repo = tmp_path / "repo"
    (fake_repo / ".git").mkdir(parents=True)
    ephemeral = generate_scale_certs.generate_ephemeral_ee_license()

    with pytest.raises(ValueError, match="git checkout"):
        generate_scale_certs.write_license_env_file(fake_repo / "x.env", ephemeral)
