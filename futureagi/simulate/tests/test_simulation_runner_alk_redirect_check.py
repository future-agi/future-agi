"""Unit tests for the simulation-runner ALK redirect build-time check."""

from __future__ import annotations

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
        self._client.stream("GET", "https://api.example.invalid", follow_redirects=False)
"""


def test_dockerfiles_copy_and_run_shared_alk_redirect_check() -> None:
    for dockerfile in (PROD_DOCKERFILE, DEV_DOCKERFILE):
        text = dockerfile.read_text(encoding="utf-8")
        assert (
            "COPY futureagi/simulate/alk_redirect_check.py /tmp/alk_redirect_check.py"
            in text
        )
        assert "/opt/alk-venv/bin/python /tmp/alk_redirect_check.py" in text
        assert "rm -f /tmp/alk_redirect_check.py" in text
        for line in text.splitlines():
            assert len(line) < 400, (
                f"Overlong line in {dockerfile.name}: {len(line)} chars"
            )


def test_http_wrapper_check_accepts_valid_source() -> None:
    check_http_wrapper_source(VALID_HTTP_SOURCE)


@pytest.mark.parametrize(
    "bad_source",
    [
        # Missing follow_redirects=False on httpx.Client
        VALID_HTTP_SOURCE.replace(
            "httpx.Client(follow_redirects=False)", "httpx.Client()"
        ),
        # Name-form AsyncClient without follow_redirects=False
        """
import urllib.request
from httpx import AsyncClient

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def make_clients():
    opener = urllib.request.build_opener(_NoRedirect())
    return AsyncClient(), opener
""",
        # Non-False follow_redirects keyword in http wrapper
        VALID_HTTP_SOURCE.replace("follow_redirects=False", "follow_redirects=True", 1),
        # Non-False allow_redirects keyword in http wrapper
        VALID_HTTP_SOURCE + "\ndef extra(): return dict(allow_redirects=True)\n",
        # Direct urllib.request.urlopen call
        VALID_HTTP_SOURCE
        + "\ndef leak(): return urllib.request.urlopen('https://example.invalid')\n",
        # Imported bare urlopen call
        VALID_HTTP_SOURCE
        + "\nfrom urllib.request import urlopen\ndef leak(): return urlopen('https://example.invalid')\n",
        # build_opener without _NoRedirect()
        VALID_HTTP_SOURCE.replace(
            "urllib.request.build_opener(_NoRedirect())",
            "urllib.request.build_opener()",
        ),
    ],
)
def test_http_wrapper_check_rejects_redirect_regressions(bad_source: str) -> None:
    with pytest.raises(SystemExit):
        check_http_wrapper_source(bad_source)


def test_no_redirect_handler_check_accepts_none_and_rejects_non_none() -> None:
    class GoodHandler:
        def redirect_request(self, *args):
            return None

    class BadHandler:
        def redirect_request(self, *args):
            return "https://redirected.invalid"

    check_no_redirect_handler(SimpleNamespace(_NoRedirect=GoodHandler))
    with pytest.raises(SystemExit):
        check_no_redirect_handler(SimpleNamespace(_NoRedirect=BadHandler))
    with pytest.raises(SystemExit):
        check_no_redirect_handler(SimpleNamespace())


def test_vapi_endpoint_check_accepts_valid_source() -> None:
    check_vapi_endpoint_source(VALID_VAPI_SOURCE)


@pytest.mark.parametrize(
    "bad_source",
    [
        # Missing follow_redirects=False on stream verb
        VALID_VAPI_SOURCE.replace(
            'self._client.stream("GET", "https://api.example.invalid", follow_redirects=False)',
            'self._client.stream("GET", "https://api.example.invalid")',
        ),
        # Missing follow_redirects=False on head verb
        VALID_VAPI_SOURCE
        + '\n    def check(self): self._client.head("https://api.example.invalid")\n',
        # Missing follow_redirects=False on options verb
        VALID_VAPI_SOURCE
        + '\n    def opts(self): self._client.options("https://api.example.invalid")\n',
        # Enabling follow_redirects=True
        VALID_VAPI_SOURCE.replace("follow_redirects=False", "follow_redirects=True", 1),
        # Enabling allow_redirects=True
        VALID_VAPI_SOURCE + "\n    def alt(self): return dict(allow_redirects=True)\n",
    ],
)
def test_vapi_endpoint_check_rejects_redirect_regressions(bad_source: str) -> None:
    with pytest.raises(SystemExit):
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
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "follow_redirects=False" in proc.stderr
