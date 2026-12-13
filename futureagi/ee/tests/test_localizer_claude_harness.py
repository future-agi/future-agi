"""Localization contracts plus the real SDK/CLI against a loopback gateway.

No provider credentials, database, S3, or running backend are used.
"""

import base64
import json
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
import pytest
from aiohttp import web

from ee.evals.localizer.agentcc_transport import (
    MODEL,
    WIRE_MODEL,
    AgentCCTransport,
    GatewayConfig,
    MediaRegistry,
)
from ee.evals.localizer.claude_harness import (
    ClaudeAgentLocalizer,
    LocalizationCase,
    create_localizer,
)
from ee.evals.localizer.error_localizer import ErrorLocalizer

pytestmark = pytest.mark.unit


def localizer(data=None, types=None):
    return ClaudeAgentLocalizer(
        eval_name="Accuracy",
        rule_prompt="The response {{output}} must agree with {{expected}}.",
        input=data
        or {
            "output": "It was delivered. It arrives Friday.",
            "expected": "It arrives Monday.",
        },
        input_type=types or {"output": "text", "expected": "text"},
        evaluation_result="Failed",
        evaluation_explanation="The delivery date is incorrect.",
        choices=[],
    )


def finding(key="sentence_2", rank="1"):
    return {
        "unit_key": key,
        "rank": rank,
        "reason": "The stated date contradicts the order record.",
        "improvement": "Use the correct delivery date.",
        "rank_reason": "This explains the failed accuracy check.",
    }


def submission(key="output", entries=None, outcome="localized"):
    return {
        "selected_input_key": key,
        "outcome": outcome,
        "entries": entries if entries is not None else [finding()],
        "explanation": "The date is wrong.",
    }


async def test_sentences_attach_exact_original_offsets():
    case = LocalizationCase(localizer(), MediaRegistry())
    await case.inspect_input({"key": "expected"})
    await case.inspect_input({"key": "output"})
    await case.submit_findings(submission())
    item = case.result.analysis["input_1"][0]
    org = item["orgSen"]
    assert (
        case.localizer.input["output"][org["start_idx"] : org["end_idx"]]
        == "It arrives Friday."
    )
    assert case.result.selected_key == "output"
    assert item["rank"] == "1"


@pytest.mark.parametrize(
    "entries",
    [
        [finding("sentence_999")],
        [finding(rank="2")],
        [finding(), finding()],
        [finding(rank="0")],
    ],
)
async def test_rejects_unknown_units_and_invalid_ranks(entries):
    case = LocalizationCase(localizer(), MediaRegistry())
    await case.inspect_input({"key": "output"})
    with pytest.raises(ValueError):
        await case.submit_findings(submission(entries=entries))
    assert case.result is None


async def test_missing_evidence_is_explicit_not_a_generic_failure_finding():
    case = LocalizationCase(localizer(), MediaRegistry())
    with pytest.raises(ValueError):
        await case.submit_findings(submission())
    await case.submit_findings(submission(entries=[], outcome="unlocalizable"))
    assert case.result.analysis == {}
    assert case.result.skip_reason


async def test_whole_input_requires_inspection_and_attaches_full_text():
    case = LocalizationCase(localizer(), MediaRegistry())
    value = submission(entries=[finding("whole_text")], outcome="whole_input")
    with pytest.raises(ValueError):
        await case.submit_findings(value)
    await case.inspect_input({"key": "output"})
    await case.submit_findings(value)
    assert (
        case.result.analysis["input_1"][0]["orgSen"]["text"]
        == case.localizer.input["output"]
    )


def media_units(modality):
    if modality == "audio":
        return (
            {
                "segment_1": {
                    "audio_bytes": base64.b64encode(
                        b"raw-audio-not-a-transcript"
                    ).decode(),
                    "url": "https://storage.invalid/clip.mp3",
                    "start_time": 0,
                    "end_time": 5,
                    "duration": 5,
                }
            },
            [],
            None,
        )
    coords = {
        "top_left": [0, 0],
        "top_right": [20, 0],
        "bottom_left": [0, 20],
        "bottom_right": [20, 20],
    }
    return (
        {
            "patch_1": {
                "image_b64": base64.b64encode(b"image-bytes").decode(),
                "coordinates": coords,
            }
        },
        [],
        (20, 20),
    )


@pytest.mark.parametrize(
    "modality,unit,org",
    [("audio", "segment_1", "orgSegment"), ("image", "patch_1", "orgPatch")],
)
async def test_media_requires_inspection_and_preserves_locations(modality, unit, org):
    case = LocalizationCase(
        localizer({"output": "asset"}, {"output": modality}), MediaRegistry()
    )
    with patch(
        "ee.evals.localizer.claude_harness._chunk", return_value=media_units(modality)
    ):
        await case.inspect_input({"key": "output"})
        with pytest.raises(ValueError):
            await case.submit_findings(submission(entries=[finding(unit)]))
        content = await case.inspect_units({"key": "output", "unit_keys": [unit]})
        assert content["content"][0]["text"] in case.media.blocks
        await case.submit_findings(submission(entries=[finding(unit)]))
    assert org in case.result.analysis["input_1"][0]


def test_media_expansion_preserves_audio_mime_and_only_expands_tool_results():
    registry = MediaRegistry()
    raw = base64.b64encode(b"native audio").decode()
    ref = registry.register("clip at 0-5s", raw, "audio/mpeg")
    source = {
        "model": WIRE_MODEL,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": ref}]},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": ref}],
                    }
                ],
            },
        ],
    }
    expanded = registry.expand(source)
    assert expanded["model"] == MODEL
    assert expanded["messages"][0] == source["messages"][0]
    assert len(source["messages"][1]["content"]) == 1
    audio = expanded["messages"][1]["content"][-1]["source"]
    assert audio == {"type": "base64", "media_type": "audio/mpeg", "data": raw}
    assert MediaRegistry().expand(source)["messages"][1] == source["messages"][1]


def test_gateway_credentials_match_alk_and_clear_direct_provider_routes(monkeypatch):
    for name in (
        "ERROR_LOCALIZER_AGENTCC_URL",
        "ERROR_LOCALIZER_AGENTCC_API_KEY",
        "AGENTCC_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "http://gateway.invalid/v1/")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-test-secret")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-test-secret")
    config = GatewayConfig.from_env()
    assert config.url == "http://gateway.invalid"
    assert config.key == "harness-test-secret"
    assert "harness-test-secret" not in repr(config)
    transport = AgentCCTransport(config, MediaRegistry())
    transport.url = "http://127.0.0.1:9999"
    env = transport.sdk_env("/tmp/localizer-test")
    assert env["ANTHROPIC_BASE_URL"] == transport.url
    assert env["ANTHROPIC_AUTH_TOKEN"] == transport.token
    assert env["CLAUDE_CODE_USE_VERTEX"] == env["CLAUDE_CODE_USE_BEDROCK"] == "0"
    assert env["ANTHROPIC_API_KEY"] == ""


def test_gateway_defaults_to_agentcc_container_port(monkeypatch):
    for name in (
        "ERROR_LOCALIZER_AGENTCC_URL",
        "AGENTCC_BASE_URL",
        "AGENTCC_INTERNAL_URL",
        "AGENTCC_GATEWAY_URL",
        "ERROR_LOCALIZER_AGENTCC_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-test-secret")

    config = GatewayConfig.from_env()

    assert config.url == "http://agentcc-gateway:8080"
    assert config.key == "internal-test-secret"


def test_factory_uses_sdk_by_default_and_supports_explicit_rollback(monkeypatch):
    kwargs = {
        "eval_name": "eval",
        "rule_prompt": "rule",
        "input": {},
        "input_type": {},
        "evaluation_result": 0,
        "evaluation_explanation": "failed",
        "choices": [],
    }
    monkeypatch.delenv("ERROR_LOCALIZER_BACKEND", raising=False)
    assert isinstance(create_localizer(**kwargs), ClaudeAgentLocalizer)
    monkeypatch.setenv("ERROR_LOCALIZER_BACKEND", "legacy")
    assert type(create_localizer(**kwargs)) is ErrorLocalizer
    monkeypatch.setenv("ERROR_LOCALIZER_BACKEND", "typo")
    with pytest.raises(ValueError):
        create_localizer(**kwargs)


@asynccontextmanager
async def server(handler, ssl_context=None):
    app = web.Application()
    app.router.add_post("/{tail:.*}", handler)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_context).start()
    scheme = "https" if ssl_context else "http"
    try:
        yield f"{scheme}://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


async def test_adapter_forwards_only_authorized_requests_and_captures_usage():
    received = []

    async def upstream(request):
        received.append((await request.json(), dict(request.headers)))
        return web.json_response(
            {"model": MODEL, "usage": {"input_tokens": 20, "output_tokens": 5}}
        )

    async with server(upstream) as url:
        bridge = AgentCCTransport(
            GatewayConfig(url, "upstream-test-key"), MediaRegistry()
        )
        async with bridge.serve(), httpx.AsyncClient(trust_env=False) as client:
            assert (
                await client.post(bridge.url + "/v1/messages", json={})
            ).status_code == 401
            result = await client.post(
                bridge.url + "/v1/messages",
                json={"model": WIRE_MODEL},
                headers={"Authorization": f"Bearer {bridge.token}"},
            )
            assert result.json()["model"] == WIRE_MODEL
    assert len(received) == 1
    assert received[0][0]["model"] == MODEL
    assert received[0][1]["Authorization"] == "Bearer upstream-test-key"
    assert bridge.usage == {"prompt_tokens": 20, "completion_tokens": 5}


# The gateway reports a provider's cached prompt tokens apart from
# input_tokens, as Anthropic does; the prompt count is the two together.


async def _usage_through_bridge(upstream, payload):
    async with server(upstream) as url:
        bridge = AgentCCTransport(
            GatewayConfig(url, "upstream-test-key"), MediaRegistry()
        )
        async with bridge.serve(), httpx.AsyncClient(trust_env=False) as client:
            result = await client.post(
                bridge.url + "/v1/messages",
                json={"model": WIRE_MODEL, **payload},
                headers={"Authorization": f"Bearer {bridge.token}"},
            )
            assert result.status_code == 200
            await result.aread()
    return bridge.usage


async def test_adapter_counts_cached_input_in_the_prompt():
    async def upstream(request):
        return web.json_response(
            {
                "model": MODEL,
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 5,
                },
            }
        )

    usage = await _usage_through_bridge(upstream, {})
    assert usage == {"prompt_tokens": 50, "completion_tokens": 5}


async def test_adapter_counts_cached_input_in_a_streamed_prompt():
    async def upstream(request):
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL,
                    "content": [],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 5,
                },
            },
            {"type": "message_stop"},
        ]
        return web.Response(
            text="".join(
                f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
            ),
            content_type="text/event-stream",
        )

    usage = await _usage_through_bridge(upstream, {"stream": True})
    assert usage == {"prompt_tokens": 50, "completion_tokens": 5}


def private_ca_server_context(directory):
    """A test CA file and a server context whose 127.0.0.1 leaf it issued."""
    import datetime
    import ipaddress
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)

    def issue(subject, issuer, public_key, signing_key, ca, sans=None):
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
        )
        if sans:
            builder = builder.add_extension(x509.SubjectAlternativeName(sans), False)
        return builder.sign(signing_key, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue(
        "synthetic gateway CA",
        "synthetic gateway CA",
        ca_key.public_key(),
        ca_key,
        True,
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = issue(
        "agentcc-gateway",
        "synthetic gateway CA",
        leaf_key.public_key(),
        ca_key,
        False,
        [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))],
    )
    ca_file = directory / "ca.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file = directory / "tls.crt"
    key_file = directory / "tls.key"
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert_file, key_file)
    return ca_file, context


async def forward_once(url):
    async with httpx.AsyncClient(trust_env=False) as client:
        bridge = AgentCCTransport(
            GatewayConfig(url, "upstream-test-key"), MediaRegistry()
        )
        async with bridge.serve():
            return await client.post(
                bridge.url + "/v1/messages",
                json={"model": WIRE_MODEL},
                headers={"Authorization": f"Bearer {bridge.token}"},
            )


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
async def test_adapter_trusts_the_ca_bundle_for_an_https_gateway(
    tmp_path, monkeypatch, variable
):
    """global.caBundle reaches pods as SSL_CERT_FILE: an HTTPS-only gateway
    with a private-CA certificate must be trusted through it."""
    import subprocess

    async def upstream(request):
        return web.json_response({"model": MODEL, "usage": {}})

    ca_file, context = private_ca_server_context(tmp_path)
    if variable == "SSL_CERT_DIR":
        # OpenSSL looks CA files up by subject hash in a CA directory.
        ca_dir = tmp_path / "certs"
        ca_dir.mkdir()
        subject_hash = subprocess.run(
            ["openssl", "x509", "-hash", "-noout", "-in", str(ca_file)],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not subject_hash:
            pytest.skip("openssl is needed to name a CA directory entry")
        (ca_dir / f"{subject_hash}.0").write_bytes(ca_file.read_bytes())
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.setenv("SSL_CERT_DIR", str(ca_dir))
    else:
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    # The gateway hop still ignores proxy settings.
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    async with server(upstream, context) as url:
        result = await forward_once(url)
    assert result.status_code == 200, result.text
    assert result.json()["model"] == WIRE_MODEL


async def test_adapter_still_verifies_an_https_gateway_without_a_ca_bundle(
    tmp_path, monkeypatch
):
    async def upstream(request):
        return web.json_response({"model": MODEL, "usage": {}})

    _, context = private_ca_server_context(tmp_path)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    async with server(upstream, context) as url:
        result = await forward_once(url)
    assert result.status_code == 502
    assert result.json()["error"]["message"] == "AgentCC transport failed"


def ca_bundle_offenders(source, label="<source>"):
    """Calls that turn httpx's trust_env off without choosing verify themselves.

    With trust_env=False, httpx ignores SSL_CERT_FILE/SSL_CERT_DIR, where the
    chart's global.caBundle lands, so verify must be an expression that reads
    them (verify=True falls back to certifi; verify=False checks nothing).
    """
    import ast

    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        trust = keywords.get("trust_env")
        if not (isinstance(trust, ast.Constant) and trust.value is False):
            continue
        verify = keywords.get("verify")
        if verify is None or isinstance(verify, ast.Constant):
            offenders.append(f"{label}:{node.lineno}")
    return offenders


def test_ca_bundle_guard_flags_constant_verify():
    def flagged(call):
        return bool(ca_bundle_offenders(f"import httpx\n{call}\n"))

    assert flagged("httpx.AsyncClient(trust_env=False)")
    assert flagged("httpx.AsyncClient(trust_env=False, verify=True)")
    assert flagged("httpx.Client(timeout=5, trust_env=False, verify=False)")
    assert not flagged(
        "httpx.AsyncClient(trust_env=False, verify=gateway_tls_verify())"
    )
    assert not flagged("httpx.AsyncClient(verify=True)")
    assert not flagged("httpx.AsyncClient()")


def test_no_backend_http_client_drops_the_ca_bundle():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    skipped = {"node_modules", "site-packages", "tests", "migrations"}
    offenders = []
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        if (
            skipped.intersection(relative.parts)
            or any(part.startswith(".") for part in relative.parts)
            or path.name.startswith("test_")
        ):
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        if "trust_env" in source:
            offenders += ca_bundle_offenders(source, str(relative))
    assert not offenders, offenders


async def test_real_sdk_cli_transports_native_audio_and_calls_tools():
    """Exercise SDK -> CLI -> adapter -> fake AgentCC, including MCP callbacks."""
    pytest.importorskip("claude_agent_sdk")
    received = []

    async def upstream(request):
        payload = await request.json()
        if request.path.endswith("count_tokens"):
            return web.json_response({"input_tokens": 30})
        received.append(payload)
        assert payload["model"] == MODEL
        prior = sum(1 for m in payload.get("messages", []) if m["role"] == "assistant")
        calls = [
            ("inspect_input", {"key": "output"}),
            ("inspect_units", {"key": "output", "unit_keys": ["segment_1"]}),
            ("submit_findings", submission(entries=[finding("segment_1")])),
        ]
        if prior < len(calls):
            name, args = calls[prior]
            block = {
                "type": "tool_use",
                "id": f"call_{prior}",
                "name": f"mcp__localizer__{name}",
                "input": args,
            }
            stop = "tool_use"
        else:
            block = {"type": "text", "text": "Done."}
            stop = "end_turn"
        message = {
            "id": f"msg_{len(received)}",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [block],
            "stop_reason": stop,
            "usage": {"input_tokens": 30, "output_tokens": 10},
        }
        if not payload.get("stream"):
            return web.json_response(message)
        start = {
            **message,
            "content": [],
            "stop_reason": None,
            "usage": {"input_tokens": 30, "output_tokens": 0},
        }
        empty = (
            {**block, "input": {}}
            if block["type"] == "tool_use"
            else {"type": "text", "text": ""}
        )
        delta = (
            {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            if block["type"] == "tool_use"
            else {"type": "text_delta", "text": block["text"]}
        )
        events = [
            {"type": "message_start", "message": start},
            {"type": "content_block_start", "index": 0, "content_block": empty},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 10},
            },
            {"type": "message_stop"},
        ]
        return web.Response(
            text="".join(
                f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
            ),
            content_type="text/event-stream",
        )

    el = localizer({"output": "audio"}, {"output": "audio"})
    async with server(upstream) as url:
        with patch(
            "ee.evals.localizer.claude_harness._chunk",
            return_value=media_units("audio"),
        ):
            result = await el._run(GatewayConfig(url, "fake-key", timeout=40))
    assert result.analysis["input_1"][0]["orgSegment"]["end_time"] == 5
    sources = [
        b["source"]
        for p in received
        for m in p.get("messages", [])
        for b in m.get("content", [])
        if isinstance(b, dict) and b.get("type") == "image"
    ]
    assert any(
        s["media_type"] == "audio/mpeg"
        and base64.b64decode(s["data"]) == b"raw-audio-not-a-transcript"
        for s in sources
    )
    assert result.cost["model"] == MODEL
    assert result.cost["token_usage"]["completion_tokens"] >= 30


@pytest.mark.parametrize(
    "case, code",
    [
        ("no_terminal", "missing_terminal"),
        ("no_findings", "missing_findings"),
        ("api_error", "api_error"),
        ("max_turns", "max_turns"),
        ("budget", "budget_exhausted"),
        ("terminal_error", "terminal_error"),
        ("unknown_subtype", "unexpected_subtype"),
        ("unknown_reason", "unexpected_terminal_reason"),
        ("timeout", "timeout"),
    ],
)
async def test_incomplete_sdk_runs_fail_instead_of_synthesizing_findings(
    case, code, monkeypatch
):
    import asyncio
    from types import SimpleNamespace

    claude_agent_sdk = pytest.importorskip("claude_agent_sdk")

    class Client:
        def __init__(self, options):
            self.options = options

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def query(self, prompt):
            pass

        async def receive_response(self):
            if case == "timeout":
                await asyncio.sleep(10)
            if case == "no_terminal":
                return
            yield SimpleNamespace(
                is_error=case in ("api_error", "terminal_error"),
                subtype={
                    "max_turns": "error_max_turns",
                    "budget": "error_max_budget_usd",
                    "unknown_subtype": "private case data",
                }.get(case, "success"),
                terminal_reason={
                    "api_error": "api_error",
                    "unknown_reason": "private provider body",
                }.get(case, "completed"),
                result="private prompt and token",
            )

    @asynccontextmanager
    async def no_network(self):
        yield self

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(claude_agent_sdk, "ResultMessage", SimpleNamespace)
    monkeypatch.setattr(AgentCCTransport, "serve", no_network)
    el = localizer()
    from model_hub.services.localization_errors import LocalizationFailure

    with pytest.raises(RuntimeError) as raised:
        await el._run(GatewayConfig("http://unused.invalid", "fake", timeout=0.05))
    assert isinstance(raised.value, LocalizationFailure)
    assert raised.value.code.value == code
    assert str(raised.value) == f"Error localization failed ({code})."
    assert "private" not in str(raised.value)
    assert el.cost["total_cost"] == 0


@pytest.mark.live_llm
@pytest.mark.parametrize("modality", ["text", "image", "audio"])
async def test_live_gemini_localization(modality, monkeypatch):
    """Opt-in synthetic smoke test; uses ALK credentials and makes no S3 writes.

    LOCALIZER_LIVE_ENV_FILE may point to a local env file. Only the named
    AgentCC settings are read; keys and provider responses are never printed.
    """
    import io
    import os

    path = os.getenv("LOCALIZER_LIVE_ENV_FILE")
    if path:
        from dotenv import dotenv_values

        values = dotenv_values(path)
        for name in (
            "AGENTCC_BASE_URL",
            "AGENTCC_HARNESS_API_KEY",
            "AGENTCC_API_KEY",
            "AGENTCC_INTERNAL_URL",
            "AGENTCC_INTERNAL_API_KEY",
        ):
            if values.get(name):
                monkeypatch.setenv(name, values[name])
    config = GatewayConfig.from_env()
    el = localizer()
    if modality == "image":
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (100, 100), "red").save(buf, format="JPEG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        units, _, dims = media_units("image")
        units["patch_1"]["image_b64"] = b64
        for corner in ("top_right", "bottom_left", "bottom_right"):
            units["patch_1"]["coordinates"][corner] = [
                v * 5 for v in units["patch_1"]["coordinates"][corner]
            ]
        blocks = [
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        ]
        monkeypatch.setattr(
            "ee.evals.localizer.claude_harness._chunk",
            lambda *a: (units, blocks, (100, 100)),
        )
        el = localizer({"output": "synthetic-image"}, {"output": "image"})
        el.rule_prompt = "The image must be entirely blue."
        el.evaluation_explanation = (
            "The image does not meet the requested color requirement."
        )
    elif modality == "audio":
        from pydub.generators import Sine

        buf = io.BytesIO()
        Sine(440).to_audio_segment(duration=5000).export(buf, format="mp3")
        units, blocks, dims = media_units("audio")
        units["segment_1"]["audio_bytes"] = base64.b64encode(buf.getvalue()).decode()
        monkeypatch.setattr(
            "ee.evals.localizer.claude_harness._chunk", lambda *a: (units, blocks, dims)
        )
        el = localizer({"output": "synthetic-audio"}, {"output": "audio"})
        el.rule_prompt = "The audio must contain a person saying a friendly greeting."
        el.evaluation_explanation = "The audio fails the spoken greeting criterion."
    result = await el._run(config)
    assert result.selected_key == "output"
    assert result.analysis and not result.skip_reason
    entry = result.analysis["input_1"][0]
    assert {"text": "orgSen", "image": "orgPatch", "audio": "orgSegment"}[
        modality
    ] in entry
    assert result.cost["model"] == MODEL
    assert result.cost["requests"] > 0
    # Observations must come from the media; the verdict does not reveal these.
    reason = entry["reason"].lower()
    if modality == "image":
        assert "red" in reason
    elif modality == "audio":
        assert any(
            word in reason for word in ("tone", "beep", "sine", "sound", "speech")
        )
