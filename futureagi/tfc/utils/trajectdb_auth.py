"""TrajectDB credentials: static keys, rotating key files and project tokens.

Every credential travels as ``Authorization: Bearer``. TrajectDB checks
``X-API-Key`` first, so a request that carried both a project token and a key
would run as the key's role and skip the token's row filter. One header makes
the two exclusive.

No Django import, so any layer can use it. Error messages never include a
credential.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import jwt

Credential = Callable[[], str]

# Must match the server's --oidc-issuer / --oidc-audience, and the tenant claim
# its --oidc-tenant-claim and --oidc-tenant-column.
OIDC_ISSUER = "futureagi"
OIDC_AUDIENCE = "trajectdb-sqlbench"
OIDC_TENANT_CLAIM = "project_id"
SQL_WORKBENCH_ROLE = "ro_sql_workbench"
PROJECT_TOKEN_TTL_SECONDS = 60
_MIN_HS256_SECRET_BYTES = 32

_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "x-clickhouse-key",
    }
)


def read_key_file(path: str | os.PathLike[str]) -> str:
    """The key in ``path``, read on every call so a rotated mount takes effect."""
    try:
        key = Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read the TrajectDB key file ({type(exc).__name__})."
        ) from None
    if not key:
        raise ValueError("The TrajectDB key file is empty.")
    return key


def credential_from(
    key: str | None = None, key_file: str | os.PathLike[str] | None = None
) -> Credential | None:
    """A credential from a key file (preferred, it can rotate) or a static key.

    ``None`` when neither is set, for a server that runs without auth.
    """
    if key_file and os.fspath(key_file).strip():
        path = os.fspath(key_file).strip()
        return lambda: read_key_file(path)
    if key and key.strip():
        static = key.strip()
        return lambda: static
    return None


def authorization_header(token: str) -> dict[str, str]:
    """The one header a credential is sent in."""
    if not token or any(ch.isspace() for ch in token) or not token.isascii():
        raise ValueError("A TrajectDB credential must be non-empty printable ASCII.")
    return {"Authorization": f"Bearer {token}"}


def mint_project_token(
    project_id: object,
    *,
    secret: str,
    role: str = SQL_WORKBENCH_ROLE,
    subject: str = "sql_workbench",
    ttl_seconds: int = PROJECT_TOKEN_TTL_SECONDS,
    issuer: str = OIDC_ISSUER,
    audience: str = OIDC_AUDIENCE,
) -> str:
    """A short-lived HS256 token that limits one request to one project.

    TrajectDB then adds ``project_id = '<id>'`` to every table the request
    reads. It takes one project per token, and a table without a
    ``project_id`` column returns no rows. Authorize the user for the project
    before minting.
    """
    tenant = str(project_id).strip() if project_id is not None else ""
    if not tenant:
        raise ValueError("A TrajectDB project token needs a project id.")
    if len(secret.encode("utf-8")) < _MIN_HS256_SECRET_BYTES:
        raise ValueError(
            "TRAJECTDB_OIDC_HS256_SECRET must be at least "
            f"{_MIN_HS256_SECRET_BYTES} bytes."
        )
    if ttl_seconds <= 0:
        raise ValueError("A TrajectDB project token needs a positive lifetime.")
    now = int(time.time())
    return jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "role": role,
            OIDC_TENANT_CLAIM: tenant,
            "iat": now,
            "exp": now + int(ttl_seconds),
        },
        secret,
        algorithm="HS256",
    )


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """``headers`` with credential values masked, for logs and diagnostics."""
    return {
        name: "***" if name.lower() in _CREDENTIAL_HEADERS else value
        for name, value in headers.items()
    }


__all__ = [
    "Credential",
    "OIDC_AUDIENCE",
    "OIDC_ISSUER",
    "OIDC_TENANT_CLAIM",
    "PROJECT_TOKEN_TTL_SECONDS",
    "SQL_WORKBENCH_ROLE",
    "authorization_header",
    "credential_from",
    "mint_project_token",
    "read_key_file",
    "redact_headers",
]
