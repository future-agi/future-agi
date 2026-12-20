"""Guard against ambient cloud credential env vars read by LiteLLM in deploy manifests."""

import re
from pathlib import Path

FORBIDDEN_LITELLM_AMBIENT_ENV_VARS = frozenset(
    {
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ROLE_NAME",
        "AWS_PROFILE_NAME",
        "AWS_PROFILE",
        "AWS_WEB_IDENTITY_TOKEN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_SESSION_TOKEN",
        "AWS_ROLE_ARN",
        "AWS_BEDROCK_RUNTIME_ENDPOINT",
        "AZURE_AD_TOKEN",
        "AZURE_USERNAME",
        "AZURE_PASSWORD",
        "AZURE_CLIENT_ID",
        "VERTEXAI_CREDENTIALS",
    }
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _manifest_files() -> list[Path]:
    files: list[Path] = []
    files.extend(sorted(REPO_ROOT.glob("docker-compose*.yml")))
    helm_templates = REPO_ROOT / "deploy" / "helm" / "futureagi" / "templates"
    if helm_templates.is_dir():
        files.extend(sorted(helm_templates.rglob("*.yaml")))
        files.extend(sorted(helm_templates.rglob("*.yml")))
    return files


def _find_env_var_assignments(text: str) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    pattern = re.compile(
        r"""(?:^\s*-\s*name:\s*["']?|^\s*-\s*|^\s*)([A-Z][A-Z0-9_]+)(?:["']?\s*$|\s*[:=])"""
    )
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = pattern.match(line)
        if match and match.group(1) in FORBIDDEN_LITELLM_AMBIENT_ENV_VARS:
            hits.append((lineno, match.group(1)))
    return hits


def test_deploy_manifests_do_not_set_litellm_ambient_credential_env_vars():
    manifests = _manifest_files()
    assert manifests, "Expected compose or Helm manifests under repository root"

    violations: list[str] = []
    for path in manifests:
        rel = path.relative_to(REPO_ROOT)
        for lineno, var_name in _find_env_var_assignments(path.read_text()):
            violations.append(f"{rel}:{lineno}: {var_name}")

    assert violations == [], (
        "Forbidden LiteLLM ambient credential env vars found in deploy manifests: "
        + ", ".join(violations)
    )


def test_env_var_guard_catches_forbidden_assignment():
    sample_yaml = """
services:
  backend:
    environment:
      - AWS_BEARER_TOKEN_BEDROCK=should-be-caught
      - name: AZURE_AD_TOKEN
        value: should-be-caught
      # AWS_ROLE_ARN=comment-only
"""
    hits = _find_env_var_assignments(sample_yaml)
    assert [name for _, name in hits] == [
        "AWS_BEARER_TOKEN_BEDROCK",
        "AZURE_AD_TOKEN",
    ]
