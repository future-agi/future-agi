"""Unit tests for the remote-scorer example server and request format."""

import hashlib
import hmac
import importlib.util
import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from model_hub.services.remote_eval import call_scorer
from tfc.utils.ssrf_post import PostResult

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_DIR = REPO_ROOT / "examples" / "evals" / "remote-scorer"
SERVER_PATH = EXAMPLE_DIR / "server.py"
SAMPLE_REQUEST_PATH = EXAMPLE_DIR / "sample_request.json"
README_PATH = EXAMPLE_DIR / "README.md"

CURRENT_SECRET = "fixture-signing-secret-current"
PREVIOUS_SECRET = "fixture-signing-secret-previous"
OTHER_SECRET = "fixture-signing-secret-other"
SERVICE = "model_hub.services.remote_eval"


def _load_server_module():
    spec = importlib.util.spec_from_file_location(
        "remote_scorer_example_server", SERVER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = _load_server_module()


@contextmanager
def _running_server(secrets, answer=None, fail_first=0):
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), server.make_handler(secrets, answer, fail_first)
    )
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/score"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _post_json(url, body, signature=None):
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-FutureAGI-Signature"] = signature
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_verify_accepts_single_sha256_signature():
    body = b'{"inputs":{"question":"status?"},"output":"Order A-1234 shipped"}'
    signature = server.sign(CURRENT_SECRET, body)
    expected_hex = hmac.new(
        CURRENT_SECRET.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    assert signature == f"sha256={expected_hex}"
    with patch.object(
        server.hmac, "compare_digest", wraps=hmac.compare_digest
    ) as compare:
        assert server.verify(signature, body, [CURRENT_SECRET]) is None
    assert compare.called


def test_verify_accepts_comma_separated_rotation_signatures():
    body = b'{"inputs":{},"output":"Order A-1234"}'
    current_sig = server.sign(CURRENT_SECRET, body)
    previous_sig = server.sign(PREVIOUS_SECRET, body)
    for header in (f"{current_sig},{previous_sig}", f"{current_sig}, {previous_sig}"):
        assert server.verify(header, body, [CURRENT_SECRET]) is None
        assert server.verify(header, body, [PREVIOUS_SECRET]) is None
        assert server.verify(header, body, [CURRENT_SECRET, PREVIOUS_SECRET]) is None


def test_verify_rejects_invalid_tampered_and_non_ascii_signatures():
    body = b'{"inputs":{},"output":"Order A-1234"}'
    valid = server.sign(CURRENT_SECRET, body)
    wrong = server.sign(OTHER_SECRET, body)
    assert server.verify(wrong, body, [CURRENT_SECRET]) == "signature does not match"
    assert (
        server.verify(valid, body.replace(b"A-1234", b"B-9999"), [CURRENT_SECRET])
        == "signature does not match"
    )
    assert (
        server.verify(f"{wrong},{wrong}", body, [CURRENT_SECRET, PREVIOUS_SECRET])
        == "signature does not match"
    )
    assert server.verify(valid, body, []) == "signature does not match"
    assert (
        server.verify("sha256=non-ascii-\u00e9", body, [CURRENT_SECRET])
        == "signature does not match"
    )


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "   ",
        "sha256=",
        "t=1700000000,v1=" + "0" * 64,
    ],
)
def test_verify_rejects_missing_and_legacy_timestamp_signatures(header):
    body = b'{"inputs":{},"output":"Order A-1234"}'
    assert server.verify(header, body, [CURRENT_SECRET]) == "missing signature"


def test_http_handler_enforces_signatures_and_scores():
    sample_bytes = SAMPLE_REQUEST_PATH.read_bytes()
    no_order_bytes = json.dumps(
        {"inputs": {"question": "hi"}, "output": "no order number here"}
    ).encode("utf-8")
    current_sig = server.sign(CURRENT_SECRET, sample_bytes)
    other_sig = server.sign(OTHER_SECRET, sample_bytes)

    with _running_server([CURRENT_SECRET]) as url:
        status, data = _post_json(url, sample_bytes, current_sig)
        assert status == 200
        assert data == {"score": 0.7, "reason": "names order id A-1234"}

        status, data = _post_json(
            url, no_order_bytes, server.sign(CURRENT_SECRET, no_order_bytes)
        )
        assert status == 200
        assert data == {"score": 0.2, "reason": "names no order id"}

        for rotated in (f"{other_sig},{current_sig}", f"{current_sig},{other_sig}"):
            status, data = _post_json(url, sample_bytes, rotated)
            assert status == 200
            assert data["score"] == 0.7

        status, _ = _post_json(url, sample_bytes, other_sig)
        assert status == 401

        tampered = sample_bytes.replace(b"A-1234", b"A-0000")
        status, _ = _post_json(url, tampered, current_sig)
        assert status == 401

        status, _ = _post_json(url, sample_bytes, None)
        assert status == 401

        legacy_hex = hmac.new(
            CURRENT_SECRET.encode("utf-8"),
            b"1700000000." + sample_bytes,
            hashlib.sha256,
        ).hexdigest()
        status, _ = _post_json(url, sample_bytes, f"t=1700000000,v1={legacy_hex}")
        assert status == 401

        non_object = b"[]"
        status, _ = _post_json(url, non_object, server.sign(CURRENT_SECRET, non_object))
        assert status == 400


def test_http_handler_fail_first_and_fixed_answer():
    body = b'{"inputs":{},"output":"Order A-1234"}'
    sig = server.sign(CURRENT_SECRET, body)
    with _running_server([CURRENT_SECRET], answer=1.4, fail_first=2) as url:
        assert _post_json(url, body, sig)[0] == 503
        assert _post_json(url, body, sig)[0] == 503
        status, data = _post_json(url, body, sig)
        assert status == 200
        assert data == {"score": 1.4, "reason": "fixed answer (--answer)"}


def test_call_scorer_interoperates_with_example_server():
    def _forward(url):
        def _fake_safe_post(*, headers, body, **_kwargs):
            req = urllib.request.Request(url, data=body, method="POST")
            for key, value in headers:
                req.add_header(key, value)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return PostResult(
                        status=resp.status,
                        headers=dict(resp.headers.items()),
                        body=resp.read(),
                    )
            except urllib.error.HTTPError as exc:
                return PostResult(
                    status=exc.code,
                    headers=dict(exc.headers.items()),
                    body=exc.read(),
                )

        return _fake_safe_post

    remote = {
        "url": "https://scorer.example.com/score",
        "auth": {"kind": "hmac"},
        "output": {"type": "score"},
        "timeout_ms": 5000,
        "retries": 0,
        "send": "row",
    }
    sample = json.loads(SAMPLE_REQUEST_PATH.read_text(encoding="utf-8"))

    with (
        _running_server([CURRENT_SECRET]) as url,
        patch(f"{SERVICE}.resolve_all", return_value=["93.184.216.34"]),
        patch(f"{SERVICE}.safe_post", side_effect=_forward(url)),
    ):
        single = call_scorer(
            remote,
            {"signing_secret": CURRENT_SECRET},
            sample["inputs"],
            sample["output"],
        )
        assert single["verdict"] == {
            "value": 0.7,
            "passed": True,
            "reason": "names order id A-1234",
        }

        with_trace = call_scorer(
            {**remote, "send": "trace"},
            {"signing_secret": CURRENT_SECRET},
            sample["inputs"],
            sample["output"],
            trace=[{"name": "lookup_order", "output": "A-1234"}],
        )
        assert with_trace["verdict"]["value"] == 0.7

        wrong_secret = call_scorer(
            remote,
            {"signing_secret": OTHER_SECRET},
            sample["inputs"],
            sample["output"],
        )
        assert wrong_secret["verdict"] == {"error": "Remote scorer returned HTTP 401"}

    rotated_credentials = {
        "signing_secret": CURRENT_SECRET,
        "previous_secret": PREVIOUS_SECRET,
        "previous_valid_until": time.time() + 3600,
    }
    for server_secrets in ([PREVIOUS_SECRET], [CURRENT_SECRET]):
        with (
            _running_server(server_secrets) as url,
            patch(f"{SERVICE}.resolve_all", return_value=["93.184.216.34"]),
            patch(f"{SERVICE}.safe_post", side_effect=_forward(url)),
        ):
            rotated = call_scorer(
                remote,
                rotated_credentials,
                sample["inputs"],
                sample["output"],
            )
            assert rotated["verdict"]["value"] == 0.7
            sent_header = rotated["request"]["headers"]["X-FutureAGI-Signature"]
            assert sent_header.count("sha256=") == 2


def test_server_self_test_passes(capsys):
    server.self_test()
    assert "self-test ok" in capsys.readouterr().out


def test_sample_request_and_readme_match_current_format():
    sample = json.loads(SAMPLE_REQUEST_PATH.read_text(encoding="utf-8"))
    assert set(sample) == {"inputs", "output"}
    assert server.score(sample)["score"] == 0.7

    readme = README_PATH.read_text(encoding="utf-8")
    assert "Do not use this example yet" not in readme
    assert "t=<unix>,v1=<hex>" not in readme
    assert "X-FutureAGI-Signature" in readme
    assert "sha256=<hex>" in readme
