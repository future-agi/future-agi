"""Build-pin and HTTP redirect checks for the hosted simulation-runner Dockerfile."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_DOCKERFILE = REPO_ROOT / "Dockerfile.simulation-runner"

EXACT_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:\.post[0-9]+)?$")
ARG_LINE_RE = re.compile(r"^ARG\s+([A-Z0-9_]+)(?:=(.*))?$")
REDIRECT_CHECK_RE = re.compile(
    r'/opt/alk-venv/bin/python -c "(?P<script>[^"]*follow_redirects[^"]*)"'
)

_HTTPX_CLIENTS = frozenset({"Client", "AsyncClient"})
_REQUESTS_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "request"}
)


def parse_runner_alk_pin(dockerfile_text: str) -> tuple[str, str]:
    """Validate that a simulation-runner Dockerfile pins agent-learning-kit exactly.

    Returns ``(package_name, exact_version)`` or raises ``AssertionError`` if
    the pin is missing, loosened, or not installed with ``==``.
    """
    args: dict[str, str | None] = {}
    for raw_line in dockerfile_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = ARG_LINE_RE.match(line)
        if match:
            name, value = match.group(1), match.group(2)
            args[name] = value.strip() if value is not None else None

    package = args.get("FI_PACKAGE")
    assert package == "agent-learning-kit", (
        f"FI_PACKAGE must default to 'agent-learning-kit', got {package!r}"
    )

    version = args.get("FI_VERSION")
    assert version and EXACT_VERSION_RE.match(version), (
        f"FI_VERSION must have an exact pinned default release version, got {version!r}"
    )

    exact_install_re = re.compile(
        r'"\$\{FI_PACKAGE\}(?:\[[^\]]+\])?==\$\{FI_VERSION\}"'
    )
    assert exact_install_re.search(dockerfile_text), (
        'pip install must pin "${FI_PACKAGE}[livekit]==${FI_VERSION}" with exact =='
    )

    floating_re = re.compile(r"\$\{FI_PACKAGE\}(?:\[[^\]]+\])?(?:>=|<=|~=|>|<|!=|\*)")
    assert not floating_re.search(dockerfile_text), (
        "Dockerfile must not install FI_PACKAGE with a floating version specifier"
    )

    return package, version


def extract_runner_redirect_check(dockerfile_text: str) -> str:
    """Verify the Dockerfile runs a build-time HTTP redirect check in /opt/alk-venv."""
    match = REDIRECT_CHECK_RE.search(dockerfile_text)
    assert match is not None, (
        "Dockerfile must run a build-time /opt/alk-venv/bin/python check "
        "verifying that HTTP redirects remain disabled"
    )
    script = match.group("script")
    assert "fi.simulate.agent.wrappers.http" in script, (
        "Build-time redirect check must inspect fi.simulate.agent.wrappers.http"
    )
    assert "fi.simulate.endpoints.vapi" in script, (
        "Build-time redirect check must inspect fi.simulate.endpoints.vapi"
    )
    assert "is False" in script, (
        "Build-time redirect check must assert follow_redirects/allow_redirects is False"
    )
    ast.parse(script)
    return script


def verify_http_client_redirects_disabled(source: str) -> None:
    """Assert that HTTP client calls in ``source`` explicitly disable redirects."""
    tree = ast.parse(source)
    checked_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in (
            "follow_redirects",
            "allow_redirects",
        ):
            assert isinstance(node.value, ast.Constant) and node.value.value is False, (
                f"{node.arg} must be False, got {ast.unparse(node.value)}"
            )
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _HTTPX_CLIENTS:
            checked_calls += 1
            assert any(
                kw.arg == "follow_redirects"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is False
                for kw in node.keywords
            ), f"{ast.unparse(func)} must explicitly set follow_redirects=False"
        elif (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "requests"
            and func.attr in _REQUESTS_METHODS
        ):
            checked_calls += 1
            assert any(
                kw.arg == "allow_redirects"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is False
                for kw in node.keywords
            ), f"{ast.unparse(func)} must explicitly set allow_redirects=False"
    assert checked_calls > 0, "Expected at least one HTTP client call to verify"


def _run_dockerfile_redirect_check(
    tmp_path: Path,
    script: str,
    http_source: str,
    vapi_source: str,
) -> subprocess.CompletedProcess[str]:
    """Run the Dockerfile redirect-check snippet in an isolated subprocess."""
    pkg_root = tmp_path / "pkg"
    for rel in (
        "fi/__init__.py",
        "fi/simulate/__init__.py",
        "fi/simulate/agent/__init__.py",
        "fi/simulate/agent/wrappers/__init__.py",
        "fi/simulate/endpoints/__init__.py",
    ):
        target = pkg_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    (pkg_root / "fi/simulate/agent/wrappers/http.py").write_text(
        http_source, encoding="utf-8"
    )
    (pkg_root / "fi/simulate/endpoints/vapi.py").write_text(
        vapi_source, encoding="utf-8"
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(pkg_root)
    return subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


_COMPLIANT_HTTP_SOURCE = """
class _NoRedirect:
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


async def _stream(httpx):
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False):
        pass
"""

_COMPLIANT_VAPI_SOURCE = """
class VapiOriginator:
    async def start(self):
        await self._client.get("/assistant/1", follow_redirects=False)
        await self._client.post("/call", follow_redirects=False)
"""


def test_simulation_runner_dockerfile_pins_exact_alk_version() -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    package, version = parse_runner_alk_pin(text)
    assert package == "agent-learning-kit"
    assert EXACT_VERSION_RE.match(version)


def test_simulation_runner_dockerfile_validates_fi_version_format() -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    assert r"grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+(\.post[0-9]+)?$'" in text


def test_simulation_runner_dockerfile_enforces_disabled_redirects_at_build_time() -> (
    None
):
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    script = extract_runner_redirect_check(text)
    assert "follow_redirects" in script
    assert "allow_redirects" in script


@pytest.mark.parametrize(
    "bad_dockerfile",
    [
        # Unpinned ARG FI_VERSION (no default)
        'ARG FI_VERSION\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]==${FI_VERSION}"\n',
        # Floating range in default value
        'ARG FI_VERSION=>=0.3.9\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]==${FI_VERSION}"\n',
        # Wildcard version
        'ARG FI_VERSION=0.3.*\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]==${FI_VERSION}"\n',
        # Loosened operator in pip install
        'ARG FI_VERSION=0.3.9\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]>=${FI_VERSION}"\n',
        # Unpinned pip install without ==
        'ARG FI_VERSION=0.3.9\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]"\n',
    ],
)
def test_parse_runner_alk_pin_rejects_unpinned_or_loosened_specs(
    bad_dockerfile: str,
) -> None:
    with pytest.raises(AssertionError):
        parse_runner_alk_pin(bad_dockerfile)


@pytest.mark.parametrize(
    "bad_dockerfile",
    [
        'RUN /opt/alk-venv/bin/python -c "import fi.simulate.hosted.child_entrypoint"\n',
        'RUN /opt/alk-venv/bin/python -c "import fi.simulate.agent.wrappers.http; follow_redirects = True"\n',
    ],
)
def test_extract_runner_redirect_check_rejects_missing_or_weakened_check(
    bad_dockerfile: str,
) -> None:
    with pytest.raises(AssertionError):
        extract_runner_redirect_check(bad_dockerfile)


def test_dockerfile_redirect_check_passes_on_compliant_modules(
    tmp_path: Path,
) -> None:
    script = extract_runner_redirect_check(
        RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    )
    proc = _run_dockerfile_redirect_check(
        tmp_path, script, _COMPLIANT_HTTP_SOURCE, _COMPLIANT_VAPI_SOURCE
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    ("http_source", "vapi_source"),
    [
        # HTTP wrapper enables follow_redirects=True
        (
            _COMPLIANT_HTTP_SOURCE.replace(
                "follow_redirects=False", "follow_redirects=True"
            ),
            _COMPLIANT_VAPI_SOURCE,
        ),
        # HTTP wrapper omits follow_redirects on httpx.AsyncClient
        (
            _COMPLIANT_HTTP_SOURCE.replace("follow_redirects=False, ", ""),
            _COMPLIANT_VAPI_SOURCE,
        ),
        # _NoRedirect returns a request instead of None
        (
            _COMPLIANT_HTTP_SOURCE.replace("return None", "return object()"),
            _COMPLIANT_VAPI_SOURCE,
        ),
        # Vapi endpoint enables follow_redirects=True
        (
            _COMPLIANT_HTTP_SOURCE,
            _COMPLIANT_VAPI_SOURCE.replace(
                "follow_redirects=False", "follow_redirects=True", 1
            ),
        ),
        # Vapi endpoint omits follow_redirects on client call
        (
            _COMPLIANT_HTTP_SOURCE,
            _COMPLIANT_VAPI_SOURCE.replace(", follow_redirects=False", "", 1),
        ),
    ],
)
def test_dockerfile_redirect_check_rejects_enabled_or_omitted_redirects(
    tmp_path: Path,
    http_source: str,
    vapi_source: str,
) -> None:
    script = extract_runner_redirect_check(
        RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    )
    proc = _run_dockerfile_redirect_check(tmp_path, script, http_source, vapi_source)
    assert proc.returncode != 0
    assert "AssertionError" in proc.stderr


def test_verify_http_client_redirects_disabled_accepts_false() -> None:
    compliant = """
def call_apis(httpx, requests):
    with httpx.Client(follow_redirects=False) as client:
        client.get("https://example.invalid")
    requests.get("https://example.invalid", allow_redirects=False)
"""
    verify_http_client_redirects_disabled(compliant)


@pytest.mark.parametrize(
    "bad_source",
    [
        "def f(httpx): httpx.AsyncClient(follow_redirects=True)\n",
        "def f(httpx): httpx.AsyncClient()\n",
        'def f(requests): requests.get("https://example.invalid", allow_redirects=True)\n',
        'def f(requests): requests.post("https://example.invalid")\n',
    ],
)
def test_verify_http_client_redirects_disabled_rejects_bad_calls(
    bad_source: str,
) -> None:
    with pytest.raises(AssertionError):
        verify_http_client_redirects_disabled(bad_source)
