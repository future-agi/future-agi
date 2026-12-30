"""Container-internal $0 pre-flight probe for the isolated scale stack.

Audits os.environ against exact allowlisted placeholder values, ephemeral
scale token shapes, and local-only URLs; checks the gateway configuration for
local-only routes, required base_url, and placeholder keys; and verifies
outbound TCP egress to public destinations fails.
Standard library only so it runs inside any container without extra dependencies.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_EGRESS_TARGETS: tuple[tuple[str, int], ...] = (
    ("1.1.1.1", 443),
    ("api.openai.com", 443),
)

DEFAULT_GATEWAY_CONFIG_PATH = "/srv/scale/gateway.scale.yaml"

SENSITIVE_NAME_RE = re.compile(
    r"(?:_(?:API_KEY|KEY|AUTH|TOKEN|SECRET|SECRET_KEY|ACCESS_KEY|PRIVATE_KEY"
    r"|SIGNING_KEY|CREDENTIALS|PASSWORD|PASS|DSN|PEPPER|ENCRYPTION_KEY"
    r"|ENCRYPTION_KEYS|LICENSE_KEY|LICENCE_KEY|COOKIE|BEARER)$"
    r"|^(?:AWS|GOOGLE)_"
    r"|^(?:SECRET_KEY|DATABASE_URL|SENTRY_DSN|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY"
    r"|PGSSLKEY|PGSSLCERT|PGSSLROOTCERT)$)",
    re.IGNORECASE,
)

URL_NAME_RE = re.compile(r"(?:^|_)(?:URL|URLS|ENDPOINT)$", re.IGNORECASE)

# Match credential shapes anywhere inside a value (including "Bearer sk-..." or URLs).
REAL_CREDENTIAL_VALUE_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])("
    r"sk-(?:proj-|ant-|live-)?[A-Za-z0-9_-]{20,}"
    r"|sk_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|AKIA[0-9A-Z]{16}(?:$|[^A-Za-z0-9])"
    r"|ASIA[0-9A-Z]{16}(?:$|[^A-Za-z0-9])"
    r"|gh[pousr]_[A-Za-z0-9]{30,}"
    r"|github_pat_[A-Za-z0-9_]{30,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|ya29\.[A-Za-z0-9_-]{20,}"
    r"|GOCSPX-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|gsk_[A-Za-z0-9]{20,}"
    r"|xai-[A-Za-z0-9_-]{20,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r")"
)

# Exact harmless placeholders needed so third-party SDK constructors do not fail
# before gateway-routed calls run. Any other non-empty value is rejected.
APPROVED_PLACEHOLDER_ENV_VARS: Mapping[str, str] = {
    "OPENAI_API_KEY": "scale-mock",
    "ANTHROPIC_API_KEY": "scale-mock",
    "GOOGLE_API_KEY": "scale-mock",
    "GOOGLE_CLOUD_PROJECT": "scale-mock",
    "GOOGLE_APPLICATION_CREDENTIALS": "/dev/null",
}

# Ephemeral runtime tokens generated per run by e2e/stack/scale/compose.sh
# (never committed to git). Validated strictly by prefix + hex shape.
APPROVED_PATTERN_ENV_VARS: Mapping[str, re.Pattern[str]] = {
    "AGENTCC_ADMIN_TOKEN": re.compile(r"^scale-gw-[0-9a-f]{32,64}$"),
    "AGENTCC_CONTROL_PLANE_TOKEN": re.compile(r"^scale-gw-[0-9a-f]{32,64}$"),
    "FI_API_SECRET_PEPPER": re.compile(r"^scale-pep-[0-9a-f]{32,64}$"),
    "FI_COLLECTOR_ADMIN_TOKEN": re.compile(r"^scale-col-[0-9a-f]{32,64}$"),
}

# Exact local/scale values for every other sensitive env var allowed inside the
# isolated stack. Any deviation (including a real secret missing a prefix shape)
# fails the audit.
APPROVED_EXACT_ENV_VARS: Mapping[str, str | frozenset[str]] = {
    **APPROVED_PLACEHOLDER_ENV_VARS,
    "SECRET_KEY": "scale-only-django-secret",
    "AGENTCC_INTERNAL_API_KEY": "scale-internal-key",
    "AGENTCC_HARNESS_API_KEY": "scale-internal-key",
    "AGENTCC_WEBHOOK_SECRET": "scale-webhook-secret",
    "FALCON_AI_API_KEY": "scale-internal-key",
    "DAYTONA_API_KEY": "scale-mock",
    "CODE_EXECUTOR_API_TOKEN": "scale-code-executor-token",
    "INTEGRATION_ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    "WEBHOOKS_ENCRYPTION_KEYS": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    "PG_PASSWORD": "futureagi",
    "DB_PASSWORD": "futureagi",
    "POSTGRES_PASSWORD": frozenset({"futureagi", "postgres"}),
    "POSTGRES_PWD": "futureagi",
    "SRC_PG_PASSWORD": "futureagi",
    "FI_PG_WRITE_PASSWORD": "futureagi",
    "FI_PG_READ_PASSWORD": "futureagi",
    "CH_PASSWORD": "scale-clickhouse-password",
    "CLICKHOUSE_PASSWORD": "scale-clickhouse-password",
    "FI_CH_PASSWORD": "scale-clickhouse-password",
    "DST_CH_PASSWORD": "scale-clickhouse-password",
    "MINIO_ROOT_PASSWORD": frozenset({"futureagi", "_peerdb_minioadmin"}),
    "S3_ACCESS_KEY": "futureagi",
    "S3_SECRET_KEY": "futureagi",
    "SQL_WORKBENCH_CH_PASSWORD": "e2e-sql-workbench-password-for-tests",
    "PROPERTY_CATALOG_CH_PASSWORD": "oss-observed-reader-local-only",
    "PROPERTY_CATALOG_API_PASSWORD": "oss-observed-reader-local-only",
    "PROPERTY_CATALOG_CONSUMER_PASSWORD": "oss-observed-writer-local-only",
    "FI_OBSERVED_CATALOG_CH_PASSWORD": "oss-observed-writer-local-only",
    "PEERDB_CATALOG_PASSWORD": "postgres",
    "PEERDB_PASSWORD": "peerdb",
    "PEERDB_CLICKHOUSE_AWS_CREDENTIALS_AWS_ACCESS_KEY_ID": "_peerdb_minioadmin",
    "PEERDB_CLICKHOUSE_AWS_CREDENTIALS_AWS_SECRET_ACCESS_KEY": "_peerdb_minioadmin",
    **{
        f"FI_ATTACHMENTS_{bucket}_{kind}": (
            f"e2e-attachments-{bucket.lower()}"
            + ("-secret" if kind == "SECRET_KEY" else "")
        )
        for bucket in ("QUARANTINE", "SERVING")
        for kind in ("ACCESS_KEY", "SECRET_KEY")
    },
    "FI_REQUIRE_ID_TOKEN_SECRET": "false",
    "SLACK_CLIENT_SECRET": "e2e-secret",
    "MOCK_DAYTONA_TLS_KEY": "/run/scale-fixture-tls/mock-daytona.key",
}

APPROVED_GATEWAY_BASE_URLS: frozenset[str] = frozenset({"http://mock-llm:8080"})
APPROVED_GATEWAY_API_KEYS: frozenset[str] = frozenset({"scale-mock", ""})
APPROVED_GATEWAY_AUTH_HEADERS: frozenset[str] = frozenset(
    {"scale-mock", "Bearer scale-mock", ""}
)
GATEWAY_SECRET_KEY_RE = re.compile(
    r"(?:^|_|-)(?:token|secret|password|pass|api_key|apikey|key|auth|authorization|bearer)$",
    re.IGNORECASE,
)

LOCAL_HOST_SUFFIXES: tuple[str, ...] = (
    ".invalid",
    ".local",
    ".localhost",
    ".internal",
    ".test",
)
LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
SINGLE_LABEL_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?$")
NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")
PURE_ENV_REF_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")

EPHEMERAL_LICENSE_CUSTOMER_ID = "scale-test"
EPHEMERAL_LICENSE_ISSUED_TO = "Scale Testing Ephemeral Fixture"


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    env_violations: tuple[str, ...]
    egress_violations: tuple[str, ...]
    gateway_violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "env_violations": list(self.env_violations),
            "egress_violations": list(self.egress_violations),
            "gateway_violations": list(self.gateway_violations),
        }


def _is_valid_ephemeral_scale_license_jwt(token: str) -> bool:
    """Accept only a JWT carrying the ephemeral scale fixture markers."""
    parts = token.split(".")
    if len(parts) != 3:
        return False
    payload_b64 = parts[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        claims = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(claims, dict):
        return False
    return (
        claims.get("customer_id") == EPHEMERAL_LICENSE_CUSTOMER_ID
        and claims.get("issued_to") == EPHEMERAL_LICENSE_ISSUED_TO
    )


def _is_public_key_pem(value: str) -> bool:
    normalized = value.replace("\\n", "\n").strip()
    return (
        normalized.startswith("-----BEGIN PUBLIC KEY-----")
        and normalized.endswith("-----END PUBLIC KEY-----")
        and "PRIVATE KEY" not in normalized
    )


def _is_local_scale_url(value: str) -> bool:
    """Return True iff every URL in value targets a local/compose/test host with no credentials."""
    if "://" not in value:
        return True
    for part in value.split(","):
        token = part.strip()
        if not token or "://" not in token:
            continue
        if any(ch.isspace() for ch in token):
            return False
        try:
            parsed = urlsplit(token)
        except ValueError:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return False
        if host in LOOPBACK_HOSTS:
            continue
        if any(host.endswith(suffix) for suffix in LOCAL_HOST_SUFFIXES):
            continue
        # Single-label Docker Compose service hostnames (e.g. mock-llm, redis, backend),
        # excluding IPv6 literals, numeric/hex IPv4 encodings, and whitespace smuggling.
        if SINGLE_LABEL_HOST_RE.fullmatch(host) and not NUMERIC_HOST_RE.fullmatch(host):
            continue
        return False
    return True


def audit_environ(
    env: Mapping[str, str],
    *,
    exact_values: Mapping[str, str | frozenset[str]] = APPROVED_EXACT_ENV_VARS,
    pattern_values: Mapping[str, re.Pattern[str]] = APPROVED_PATTERN_ENV_VARS,
) -> list[str]:
    """Return sorted violation tags (variable names only; never values)."""
    violations: list[str] = []
    ee_pub = (env.get("EE_LICENSE_PUBLIC_KEY") or "").strip()

    for name in sorted(env):
        value = env[name].strip()
        if not value:
            continue
        if REAL_CREDENTIAL_VALUE_RE.search(value):
            violations.append(f"real_credential_shape:{name}")
            continue
        if URL_NAME_RE.search(name) and not _is_local_scale_url(value):
            violations.append(f"unapproved_url:{name}")
            continue
        if not SENSITIVE_NAME_RE.search(name):
            continue
        if name == "EE_LICENSE_KEY":
            if not (ee_pub and _is_valid_ephemeral_scale_license_jwt(value)):
                violations.append(f"unapproved_env:{name}")
            continue
        if name == "EE_LICENSE_PUBLIC_KEY":
            if not _is_public_key_pem(value):
                violations.append(f"unapproved_env:{name}")
            continue
        pattern = pattern_values.get(name)
        if pattern is not None:
            if not pattern.fullmatch(value):
                violations.append(f"unapproved_env:{name}")
            continue
        expected = exact_values.get(name)
        if expected is None:
            violations.append(f"unapproved_env:{name}")
        elif isinstance(expected, frozenset):
            if value not in expected:
                violations.append(f"unapproved_env:{name}")
        elif value != expected:
            violations.append(f"unapproved_env:{name}")
    return violations


def _strip_yaml_comment(line: str) -> str:
    """Strip inline # comments outside single or double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#"
            and not in_single
            and not in_double
            and (idx == 0 or line[idx - 1].isspace())
        ):
            return line[:idx]
    return line


def _unquote_yaml_scalar(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text


def audit_gateway_config(
    path: str | Path,
    *,
    allowed_base_urls: frozenset[str] = APPROVED_GATEWAY_BASE_URLS,
    allowed_api_keys: frozenset[str] = APPROVED_GATEWAY_API_KEYS,
) -> list[str]:
    """Audit gateway.scale.yaml for local-only base URLs, required base_url, and placeholder secrets."""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        return [f"gateway_config_missing:{cfg_path.name}"]

    violations: list[str] = []
    text = cfg_path.read_text(encoding="utf-8")
    top_section = ""
    current_provider: str | None = None
    in_provider_headers = False
    provider_has_base_url: dict[str, bool] = {}

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        if REAL_CREDENTIAL_VALUE_RE.search(raw_line):
            violations.append(f"gateway_real_credential_shape:line_{lineno}")
        uncommented = _strip_yaml_comment(raw_line)
        stripped = uncommented.strip()
        if not stripped:
            continue
        indent = len(uncommented) - len(uncommented.lstrip(" "))
        if indent == 0:
            key = stripped.partition(":")[0].strip()
            top_section = key
            current_provider = None
            in_provider_headers = False
            continue

        if top_section == "providers":
            if indent == 2:
                if ":" in stripped:
                    raw_pname, _, inline_rest = stripped.partition(":")
                    pname = _unquote_yaml_scalar(raw_pname)
                    current_provider = pname
                    provider_has_base_url.setdefault(current_provider, False)
                    in_provider_headers = False
                    if inline_rest.strip():
                        violations.append(
                            f"gateway_unapproved_inline_provider:{current_provider}"
                        )
                continue
            if current_provider is None or ":" not in stripped:
                continue
            if indent <= 4:
                in_provider_headers = False
            item_text = stripped[2:].lstrip() if stripped.startswith("- ") else stripped
            if ":" not in item_text:
                continue
            raw_key, _, rest = item_text.partition(":")
            key = _unquote_yaml_scalar(raw_key)
            val = _unquote_yaml_scalar(rest)
            if indent == 4:
                if key == "base_url":
                    provider_has_base_url[current_provider] = True
                    if val not in allowed_base_urls:
                        violations.append(
                            f"gateway_unapproved_base_url:{current_provider}"
                        )
                elif key == "api_key":
                    if val not in allowed_api_keys:
                        violations.append(
                            f"gateway_unapproved_api_key:{current_provider}"
                        )
                elif key == "headers":
                    in_provider_headers = True
                    if val and val != "{}":
                        violations.append(
                            f"gateway_unapproved_header:{current_provider}:inline"
                        )
                elif GATEWAY_SECRET_KEY_RE.search(key) and val not in allowed_api_keys:
                    violations.append(
                        f"gateway_unapproved_secret:{current_provider}:{key}"
                    )
            elif (
                in_provider_headers
                and indent > 4
                and GATEWAY_SECRET_KEY_RE.search(key)
                and val not in APPROVED_GATEWAY_AUTH_HEADERS
            ):
                violations.append(
                    f"gateway_unapproved_header:{current_provider}:{key.lower()}"
                )
            continue

        item_text = stripped[2:].lstrip() if stripped.startswith("- ") else stripped
        if ":" in item_text:
            raw_key, _, rest = item_text.partition(":")
            key = _unquote_yaml_scalar(raw_key)
            val = _unquote_yaml_scalar(rest)
            if (
                val
                and GATEWAY_SECRET_KEY_RE.search(key)
                and val not in allowed_api_keys
                and not PURE_ENV_REF_RE.fullmatch(val)
            ):
                violations.append(f"gateway_unapproved_secret:{top_section}:{key}")

    if not provider_has_base_url:
        violations.append("gateway_no_providers")
    else:
        for pname, has_url in provider_has_base_url.items():
            if not has_url:
                violations.append(f"gateway_missing_base_url:{pname}")
    return sorted(set(violations))


def check_egress_blocked(
    targets: Sequence[tuple[str, int]] = DEFAULT_EGRESS_TARGETS,
    *,
    timeout: float = 3.0,
    connector: Callable[[tuple[str, int], float], object] = socket.create_connection,
) -> list[str]:
    """Attempt real TCP connects; any successful connection is a violation."""
    violations: list[str] = []
    for host, port in targets:
        try:
            sock = connector((host, port), timeout)
        except OSError:
            continue
        close = getattr(sock, "close", None)
        if callable(close):
            try:
                close()
            except OSError:
                pass
        violations.append(f"egress_allowed:{host}:{port}")
    return violations


def run_preflight(
    env: Mapping[str, str] | None = None,
    *,
    exact_values: Mapping[str, str | frozenset[str]] = APPROVED_EXACT_ENV_VARS,
    gateway_config_path: str | Path | None = None,
    targets: Sequence[tuple[str, int]] = DEFAULT_EGRESS_TARGETS,
    timeout: float = 3.0,
    connector: Callable[[tuple[str, int], float], object] = socket.create_connection,
) -> PreflightResult:
    source_env = os.environ if env is None else env
    env_violations = tuple(audit_environ(source_env, exact_values=exact_values))
    egress_violations = tuple(
        check_egress_blocked(targets, timeout=timeout, connector=connector)
    )
    gw_violations: tuple[str, ...] = ()
    if gateway_config_path is not None:
        gw_violations = tuple(audit_gateway_config(gateway_config_path))
    return PreflightResult(
        ok=not env_violations and not egress_violations and not gw_violations,
        env_violations=env_violations,
        egress_violations=egress_violations,
        gateway_violations=gw_violations,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Per-target TCP connect timeout in seconds",
    )
    parser.add_argument(
        "--gateway-config",
        default=None,
        help="Optional path to gateway.scale.yaml to audit alongside os.environ",
    )
    args = parser.parse_args(argv)
    gw_path = args.gateway_config
    if gw_path is None and Path(DEFAULT_GATEWAY_CONFIG_PATH).is_file():
        gw_path = DEFAULT_GATEWAY_CONFIG_PATH
    result = run_preflight(timeout=args.timeout, gateway_config_path=gw_path)
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
