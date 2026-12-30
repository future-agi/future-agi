"""Generate ephemeral TLS fixtures and self-signed RS256 EE test licenses for scale runs.

All keys are generated at runtime and never committed to git. The CA private key
and license signing private key stay in memory only and are discarded on exit.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

LICENSE_ISSUER = "https://licenses.futureagi.com"
LICENSE_AUDIENCE = "futureagi-self-hosted"
LICENSE_TYPE_MARKER = "futureagi-enterprise-license"
LICENSE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ScaleTlsBundle:
    ca_cert_path: Path
    server_cert_path: Path
    server_key_path: Path
    ca_bundle_path: Path


@dataclass(frozen=True)
class EphemeralLicense:
    license_key: str
    public_key_pem: str


def generate_ca_and_server_cert(
    out_dir: str | Path,
    *,
    san_dns: Sequence[str] = ("mock-daytona", "localhost"),
    google_ca_path: str | Path | None = None,
    validity_days: int = 7,
    ca_common_name: str = "scale-fixture-tls CA",
) -> ScaleTlsBundle:
    """Mint an ephemeral CA + server certificate and write the combined CA bundle."""
    cleaned_sans = [s.strip() for s in san_dns if s and s.strip()]
    if not cleaned_sans:
        raise ValueError("at least one DNS SAN is required")
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ca_common_name)])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=validity_days))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=0),
            critical=True,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ca_ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cn = cleaned_sans[0]
    server_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(server_subject)
        .issuer_name(ca_subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=validity_days))
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None),
            critical=True,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name) for name in cleaned_sans]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    server_pem = server_cert.public_bytes(serialization.Encoding.PEM)
    server_key_pem = server_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    ca_cert_path = target / "scale-ca.pem"
    server_cert_path = target / "mock-daytona.crt"
    server_key_path = target / "mock-daytona.key"
    ca_bundle_path = target / "ca-bundle.pem"

    ca_cert_path.write_bytes(ca_pem)
    ca_cert_path.chmod(0o644)
    server_cert_path.write_bytes(server_pem)
    server_cert_path.chmod(0o644)
    key_fd = os.open(
        server_key_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    try:
        os.fchmod(key_fd, 0o600)
        fh = os.fdopen(key_fd, "wb")
    except Exception:
        os.close(key_fd)
        raise
    with fh:
        fh.write(server_key_pem)

    bundle_parts: list[bytes] = []
    if google_ca_path is not None:
        google_ca = Path(google_ca_path)
        if google_ca.is_file():
            bundle_parts.append(google_ca.read_bytes().strip() + b"\n")
    bundle_parts.append(ca_pem.strip() + b"\n")
    ca_bundle_path.write_bytes(b"".join(bundle_parts))
    ca_bundle_path.chmod(0o644)

    return ScaleTlsBundle(
        ca_cert_path=ca_cert_path,
        server_cert_path=server_cert_path,
        server_key_path=server_key_path,
        ca_bundle_path=ca_bundle_path,
    )


def generate_ephemeral_ee_license(
    *,
    features: Sequence[str] = ("error_feed",),
    validity_days: int = 7,
    license_id: str = "scale-test-license",
    kid: str = "default",
) -> EphemeralLicense:
    """Mint an ephemeral RS256 keypair and signed EE license JWT granting `features`."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key_pem = (
        private_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    now = datetime.now(UTC)
    now_ts = int(now.timestamp())
    payload = {
        "iss": LICENSE_ISSUER,
        "aud": LICENSE_AUDIENCE,
        "typ": LICENSE_TYPE_MARKER,
        "schema_version": LICENSE_SCHEMA_VERSION,
        "license_id": license_id,
        "customer_id": "scale-test",
        "issued_to": "Scale Testing Ephemeral Fixture",
        "band": "enterprise",
        "license_type": "production",
        "features": list(features),
        "limits": {},
        "max_instances": 100,
        "grace_days": 0,
        "iat": now_ts,
        "nbf": now_ts - 60,
        "exp": int((now + timedelta(days=validity_days)).timestamp()),
    }
    token = jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})
    return EphemeralLicense(license_key=token, public_key_pem=public_key_pem)


def _inside_git_checkout(path: Path) -> bool:
    resolved = path.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            return True
    return False


def write_license_env_file(path: str | Path, license_bundle: EphemeralLicense) -> Path:
    """Write single-line EE_LICENSE_KEY / EE_LICENSE_PUBLIC_KEY entries for compose."""
    out = Path(path)
    if _inside_git_checkout(out):
        raise ValueError(
            "refusing to write ephemeral license env file inside a git checkout"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    escaped_pub = license_bundle.public_key_pem.strip().replace("\n", "\\n")
    content = (
        f"EE_LICENSE_KEY={license_bundle.license_key}\n"
        f"EE_LICENSE_PUBLIC_KEY={escaped_pub}\n"
    )
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        fh.write(content)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir", required=True, help="Output directory for TLS files"
    )
    parser.add_argument(
        "--google-ca",
        default=None,
        help="Optional mock-google CA PEM to combine into ca-bundle.pem",
    )
    parser.add_argument(
        "--san",
        default="mock-daytona,localhost",
        help="Comma-separated DNS SANs for the mock-daytona server cert",
    )
    parser.add_argument(
        "--write-license-env",
        default=None,
        help="Optional output path for ephemeral EE_LICENSE_KEY / EE_LICENSE_PUBLIC_KEY env file",
    )
    parser.add_argument(
        "--features",
        default="error_feed",
        help="Comma-separated EE features to grant in the ephemeral license",
    )
    args = parser.parse_args(argv)

    sans = tuple(part.strip() for part in args.san.split(",") if part.strip())
    generate_ca_and_server_cert(
        args.out_dir,
        san_dns=sans,
        google_ca_path=args.google_ca,
    )
    if args.write_license_env:
        features = tuple(
            part.strip() for part in args.features.split(",") if part.strip()
        )
        write_license_env_file(
            args.write_license_env,
            generate_ephemeral_ee_license(features=features),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
