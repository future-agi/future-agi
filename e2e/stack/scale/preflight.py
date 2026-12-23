"""Container-internal $0 pre-flight probe for the isolated scale stack.

Audits os.environ against an explicit allowlist of non-empty credential-shaped
variables and verifies outbound TCP egress to public destinations fails.
Standard library only so it runs inside any container without extra dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

DEFAULT_EGRESS_TARGETS: tuple[tuple[str, int], ...] = (
    ("1.1.1.1", 443),
    ("api.openai.com", 443),
)

SENSITIVE_NAME_RE = re.compile(
    r"(?:_(?:API_KEY|TOKEN|SECRET|SECRET_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIALS)$"
    r"|^(?:AWS|GOOGLE)_)"
)

REAL_CREDENTIAL_VALUE_RE = re.compile(
    r"(?:^sk-(?:proj-|ant-|live-)?[A-Za-z0-9_-]{20,}"
    r"|^AIza[0-9A-Za-z_-]{30,}"
    r"|^AKIA[0-9A-Z]{16}$"
    r"|^ASIA[0-9A-Z]{16}$"
    r"|^gh[pousr]_[A-Za-z0-9]{30,}"
    r"|^github_pat_[A-Za-z0-9_]{30,}"
    r"|^xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|^ya29\.[A-Za-z0-9_-]{20,}"
    r"|^GOCSPX-[A-Za-z0-9_-]{20,})"
)

APPROVED_NONEMPTY_ENV_VARS: frozenset[str] = frozenset(
    {
        "SECRET_KEY",
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_ADMIN_TOKEN",
        "AGENTCC_CONTROL_PLANE_TOKEN",
        "AGENTCC_WEBHOOK_SECRET",
        "FALCON_AI_API_KEY",
        "DAYTONA_API_KEY",
        "CODE_EXECUTOR_API_TOKEN",
        "EE_LICENSE_KEY",
        "EE_LICENSE_PUBLIC_KEY",
        "FI_API_SECRET_PEPPER",
        "INTEGRATION_ENCRYPTION_KEY",
        "WEBHOOKS_ENCRYPTION_KEYS",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "FI_ATTACHMENTS_QUARANTINE_ACCESS_KEY",
        "FI_ATTACHMENTS_QUARANTINE_SECRET_KEY",
        "FI_ATTACHMENTS_SERVING_ACCESS_KEY",
        "FI_ATTACHMENTS_SERVING_SECRET_KEY",
        "FI_REQUIRE_ID_TOKEN_SECRET",
        "SLACK_CLIENT_SECRET",
    }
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


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    env_violations: tuple[str, ...]
    egress_violations: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "env_violations": list(self.env_violations),
            "egress_violations": list(self.egress_violations),
        }


def audit_environ(
    env: Mapping[str, str],
    *,
    allowlist: frozenset[str] = APPROVED_NONEMPTY_ENV_VARS,
    placeholder_values: Mapping[str, str] = APPROVED_PLACEHOLDER_ENV_VARS,
) -> list[str]:
    """Return sorted violation tags (variable names only; never values)."""
    violations: list[str] = []
    for name in sorted(env):
        value = env[name].strip()
        if not value:
            continue
        if not SENSITIVE_NAME_RE.search(name):
            continue
        expected_placeholder = placeholder_values.get(name)
        if expected_placeholder is not None:
            if value == expected_placeholder:
                continue
            if REAL_CREDENTIAL_VALUE_RE.search(value):
                violations.append(f"real_credential_shape:{name}")
            else:
                violations.append(f"unapproved_env:{name}")
            continue
        if name not in allowlist:
            violations.append(f"unapproved_env:{name}")
            continue
        if REAL_CREDENTIAL_VALUE_RE.search(value):
            violations.append(f"real_credential_shape:{name}")
    return violations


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
    allowlist: frozenset[str] = APPROVED_NONEMPTY_ENV_VARS,
    targets: Sequence[tuple[str, int]] = DEFAULT_EGRESS_TARGETS,
    timeout: float = 3.0,
    connector: Callable[[tuple[str, int], float], object] = socket.create_connection,
) -> PreflightResult:
    source_env = os.environ if env is None else env
    env_violations = tuple(audit_environ(source_env, allowlist=allowlist))
    egress_violations = tuple(
        check_egress_blocked(targets, timeout=timeout, connector=connector)
    )
    return PreflightResult(
        ok=not env_violations and not egress_violations,
        env_violations=env_violations,
        egress_violations=egress_violations,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Per-target TCP connect timeout in seconds",
    )
    args = parser.parse_args(argv)
    result = run_preflight(timeout=args.timeout)
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
