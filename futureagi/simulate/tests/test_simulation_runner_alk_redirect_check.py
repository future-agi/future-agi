"""Unit tests for the simulation-runner ALK redirect build-time check."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.alk_redirect_check import (
    check_http_wrapper_source,
    check_no_redirect_handler,
    check_vapi_endpoint_source,
    verify_installed_alk,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PROD_DOCKERFILE = REPO_ROOT / "Dockerfile.simulation-runner"
DEV_DOCKERFILE = REPO_ROOT / "Dockerfile.simulation-runner.dev"

VALID_HTTP_SOURCE = """
import urllib.request
import httpx


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_clients():
    c1 = httpx.Client(follow_redirects=False)
    c2 = httpx.AsyncClient(follow_redirects=False)
    opener = urllib.request.build_opener(_NoRedirect())
    return c1, c2, opener
"""

VALID_VAPI_SOURCE = """
class VapiEndpoint:
    def fetch(self):
        self._client.get("https://api.example.invalid", follow_redirects=False)
        self._client.post("https://api.example.invalid", follow_redirects=False)
        self._client.stream(
            "GET", "https://api.example.invalid", follow_redirects=False
        )
"""


def test_dockerfiles_bind_mount_and_run_shared_alk_redirect_check() -> None:
    expected_mount = (
        "RUN --mount=type=bind,"
        "source=futureagi/simulate/alk_redirect_check.py,"
        "target=/opt/alk_redirect_check.py"
    )
    for dockerfile in (PROD_DOCKERFILE, DEV_DOCKERFILE):
        text = dockerfile.read_text(encoding="utf-8")
        assert expected_mount in text
        assert "/opt/alk-venv/bin/python -I /opt/alk_redirect_check.py" in text
        assert "/tmp/alk_redirect_check.py" not in text
        assert '"ortools==9.15.6755"' in text
        assert '"highspy>=1.9,<2"' in text
        for line in text.splitlines():
            assert len(line) < 400, (
                f"Overlong line in {dockerfile.name}: {len(line)} chars"
            )
    dev_text = DEV_DOCKERFILE.read_text(encoding="utf-8")
    assert (
        '/opt/alk-venv/bin/python -c '
        '"import ortools, highspy, fi.alk.synth.materialize, fi.alk.harness.design.materialization"'
        in dev_text
    )


def test_http_wrapper_check_accepts_valid_source() -> None:
    check_http_wrapper_source(VALID_HTTP_SOURCE)


@pytest.mark.parametrize(
    ("bad_source", "expected_match"),
    [
        # Missing follow_redirects=False on httpx.Client
        (
            VALID_HTTP_SOURCE.replace(
                "httpx.Client(follow_redirects=False)", "httpx.Client()"
            ),
            "Client/AsyncClient calls must set follow_redirects=False",
        ),
        # Name-form AsyncClient without follow_redirects=False alongside a compliant
        # attribute-form client so removing Name-form matching would miss this case.
        (
            """
import urllib.request
import httpx
from httpx import AsyncClient


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_clients():
    safe = httpx.AsyncClient(follow_redirects=False)
    unsafe = AsyncClient()
    opener = urllib.request.build_opener(_NoRedirect())
    return safe, unsafe, opener
""",
            "Client/AsyncClient calls must set follow_redirects=False",
        ),
        # Non-False follow_redirects keyword in http wrapper
        (
            VALID_HTTP_SOURCE.replace(
                "follow_redirects=False", "follow_redirects=True", 1
            ),
            "http wrapper must not pass follow_redirects with a non-False value",
        ),
        # Non-False allow_redirects keyword in http wrapper
        (
            VALID_HTTP_SOURCE + "\ndef extra(): return dict(allow_redirects=True)\n",
            "http wrapper must not pass allow_redirects with a non-False value",
        ),
        # Direct urllib.request.urlopen call
        (
            VALID_HTTP_SOURCE
            + "\ndef leak():"
            + " return urllib.request.urlopen('https://example.invalid')\n",
            "http wrapper must not call urlopen directly",
        ),
        # Imported bare urlopen call
        (
            VALID_HTTP_SOURCE
            + "\nfrom urllib.request import urlopen"
            + "\ndef leak(): return urlopen('https://example.invalid')\n",
            "http wrapper must not call urlopen directly",
        ),
        # build_opener without _NoRedirect()
        (
            VALID_HTTP_SOURCE.replace(
                "urllib.request.build_opener(_NoRedirect())",
                "urllib.request.build_opener()",
            ),
            "build_opener calls must include _NoRedirect",
        ),
    ],
)
def test_http_wrapper_check_rejects_redirect_regressions(
    bad_source: str, expected_match: str
) -> None:
    with pytest.raises(SystemExit, match=expected_match):
        check_http_wrapper_source(bad_source)


def test_no_redirect_handler_check_accepts_none_and_rejects_non_none() -> None:
    class GoodHandler:
        def redirect_request(self, *args):
            return None

    class BadHandler:
        def redirect_request(self, *args):
            return "https://redirected.invalid"

    check_no_redirect_handler(SimpleNamespace(_NoRedirect=GoodHandler))
    with pytest.raises(
        SystemExit, match="_NoRedirect.redirect_request must return None"
    ):
        check_no_redirect_handler(SimpleNamespace(_NoRedirect=BadHandler))
    with pytest.raises(SystemExit, match="http wrapper must define _NoRedirect"):
        check_no_redirect_handler(SimpleNamespace())


def test_vapi_endpoint_check_accepts_valid_source() -> None:
    check_vapi_endpoint_source(VALID_VAPI_SOURCE)


@pytest.mark.parametrize(
    ("bad_source", "expected_match"),
    [
        # Missing follow_redirects=False on stream verb
        (
            VALID_VAPI_SOURCE.replace(
                "self._client.stream(\n"
                '            "GET", "https://api.example.invalid",'
                " follow_redirects=False\n        )",
                'self._client.stream("GET", "https://api.example.invalid")',
            ),
            "vapi _client calls must set follow_redirects=False",
        ),
        # Missing follow_redirects=False on head verb
        (
            VALID_VAPI_SOURCE
            + "\n    def check(self):"
            + ' self._client.head("https://api.example.invalid")\n',
            "vapi _client calls must set follow_redirects=False",
        ),
        # Missing follow_redirects=False on options verb
        (
            VALID_VAPI_SOURCE
            + "\n    def opts(self):"
            + ' self._client.options("https://api.example.invalid")\n',
            "vapi _client calls must set follow_redirects=False",
        ),
        # Enabling follow_redirects=True
        (
            VALID_VAPI_SOURCE.replace(
                "follow_redirects=False", "follow_redirects=True", 1
            ),
            "vapi endpoint must not pass follow_redirects with a non-False value",
        ),
        # Enabling allow_redirects=True
        (
            VALID_VAPI_SOURCE
            + "\n    def alt(self): return dict(allow_redirects=True)\n",
            "vapi endpoint must not pass allow_redirects with a non-False value",
        ),
    ],
)
def test_vapi_endpoint_check_rejects_redirect_regressions(
    bad_source: str, expected_match: str
) -> None:
    with pytest.raises(SystemExit, match=expected_match):
        check_vapi_endpoint_source(bad_source)


def test_checker_enforces_failures_under_python_optimize() -> None:
    env = {
        **os.environ,
        "PYTHONOPTIMIZE": "1",
        "PYTHONPATH": str(REPO_ROOT / "futureagi"),
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-O",
            "-c",
            (
                "from simulate.alk_redirect_check import check_http_wrapper_source; "
                "check_http_wrapper_source('import httpx; httpx.Client()')"
            ),
        ],
        check=False,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "follow_redirects=False" in proc.stderr


def test_verify_installed_alk_fails_closed_when_absent_and_passes_with_valid_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ModuleNotFoundError):
        verify_installed_alk()

    http_path = tmp_path / "alk_http_mod.py"
    vapi_path = tmp_path / "alk_vapi_mod.py"
    http_path.write_text(VALID_HTTP_SOURCE, encoding="utf-8")
    vapi_path.write_text(VALID_VAPI_SOURCE, encoding="utf-8")

    def _load(name: str, path: Path):
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    modules = {
        "fi.simulate.agent.wrappers.http": _load("alk_http_mod", http_path),
        "fi.simulate.endpoints.vapi": _load("alk_vapi_mod", vapi_path),
    }
    monkeypatch.setattr(
        "simulate.alk_redirect_check.importlib.import_module",
        lambda name: modules[name],
    )
    verify_installed_alk()
