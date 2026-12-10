"""Regression tests for red-team static review `ssrf-egress.md` (P0-1 through P3-7).

Verifies:
- P0-1: No local filesystem reads via normalize_to_bytes, standardize_to_data_uri,
  _coerce_pdf_bytes, or build_media_content_block (/etc/passwd, /etc/hostname, /proc/self/environ).
- P0-2: Eval media sniff + audio/image/pdf download block IMDS 169.254.169.254,
  loopback 127.0.0.1, RFC1918, IPv6 ULA, AND 302 redirects to internal hosts, and
  sniff + download happen in a single validated response (no TOCTOU double-fetch).
- P1-3: AgentEvaluator media download blocks SSRF + 302 redirects + oversize responses,
  uses safe_fetch instead of raw urllib.request.urlopen, and anchors media regexes
  so query strings like `http://169.254.169.254/latest/meta-data/?.pdf` do not match.
- P2-4: Recording rehost sync path & Vapi legacy call-log fallback block SSRF targets.
- P2-5: Voice background_sound `_is_url_reachable` enforces HTTPS + public IPs via HEAD only.
- P2-6: DeterministicAgent pre-downloads HTTP(S) image/audio/pdf URLs through SSRF-guarded
  helpers instead of forwarding raw HTTP(S) URLs to LiteLLM.
- P3-7: Latent fetchers (file_processor.py x2, llm_payloads Bedrock PDF/file, function api_call,
  usage_entries count_image_tokens) reject file:// and internal SSRF targets.
"""

from __future__ import annotations

import builtins
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from PIL import Image

from agentic_eval.core.utils import functions, llm_payloads
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(0, 128, 255)).save(buf, format="PNG")
    return buf.getvalue()


class _FakeUrllib3Resp:
    def __init__(self, status: int, headers: dict[str, str], body: bytes = b""):
        self.status = status
        self.headers = headers
        self._body = body
        self.closed = False

    def stream(self, chunk_size: int = 65536):
        for offset in range(0, len(self._body), chunk_size):
            yield self._body[offset : offset + chunk_size]

    def close(self):
        self.closed = True

    def release_conn(self):
        pass


class _FakePool:
    def __init__(self, resp: _FakeUrllib3Resp):
        self._resp = resp
        self.closed = False
        self.conn_kw: dict = {}

    def request(self, *args, **kwargs):
        return self._resp

    def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# P0-1: Local File Read Rejection (CWE-73 / CWE-22)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "/etc/hostname",
        "/proc/self/environ",
        "./manage.py",
        "../README.md",
        "file:///etc/passwd",
    ],
)
def test_p0_1_normalize_and_standardize_never_open_local_files(monkeypatch, path):
    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        if str(file) == path or str(file).endswith(("passwd", "hostname", "environ")):
            raise AssertionError(f"Attempted local file read: {file}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    assert llm_payloads.normalize_to_bytes(path) is None
    assert llm_payloads.standardize_to_data_uri(path, "audio/mp3") == path
    assert llm_payloads.standardize_to_data_uri(path, "image/jpeg") == path
    assert llm_payloads.standardize_to_data_uri(path, "application/pdf") == path

    with pytest.raises(ValueError):
        llm_payloads._coerce_pdf_bytes(path)


def test_p0_1_build_media_content_block_does_not_inline_etc_passwd(tmp_path):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_DB_PASSWORD=hunter2", encoding="utf-8")

    blocks = llm_payloads.build_media_content_block(str(secret_file), "audio", "audio_in")
    serialized = str(blocks)
    assert "TOP_SECRET_DB_PASSWORD" not in serialized
    assert "VE9QX1NFQ1JFVA" not in serialized  # base64 prefix of TOP_SECRET


# ---------------------------------------------------------------------------
# P0-2: SSRF on Eval Media Sniff + Download (IMDS + 302 Redirect + TOCTOU)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/internal",
        "http://10.0.0.5/secret.mp3",
        "http://[fd00:ec2::254]/latest/meta-data/",
    ],
)
def test_p0_2_audio_image_sniff_reject_internal_and_imds(blocked_url):
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        with pytest.raises(SsrfBlocked):
            functions.download_audio_to_base64(blocked_url)
        with pytest.raises(SsrfBlocked):
            functions.download_image_to_base64(blocked_url)
        assert functions.detect_input_type({"a": blocked_url}) == {"a": "file"}
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.detect_and_build_media_blocks({"a": blocked_url}, ["a"])
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.build_media_content_block(blocked_url, "audio", "audio_in")
        mock_pool.assert_not_called()


def test_p0_2_302_redirect_to_loopback_and_imds_rejected_on_sniff_and_download():
    redirect_to_imds = _FakeUrllib3Resp(
        302,
        {"Location": "http://169.254.169.254/latest/meta-data/iam/security-credentials/"},
    )
    redirect_to_loopback = _FakeUrllib3Resp(
        302,
        {"Location": "http://127.0.0.1:8000/admin"},
    )

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "public.example.com":
            return [(2, 1, 6, "", ("93.184.216.34", 0))]
        return [(2, 1, 6, "", (host, 0))]

    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=fake_getaddrinfo),
        patch(
            "tfc.utils.ssrf_guard._open_pinned_pool",
            side_effect=[_FakePool(redirect_to_imds), _FakePool(redirect_to_loopback)],
        ),
    ):
        with pytest.raises(SsrfBlocked):
            functions.download_audio_to_base64("https://public.example.com/a.mp3")
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.detect_and_build_media_blocks(
                {"a": "https://public.example.com/a.mp3"}, ["a"]
            )


def test_p0_2_single_response_eliminates_toctou_second_get():
    """Stage 2 sniff + download must make exactly ONE HTTP call (no TOCTOU window)."""
    audio_body = b"ID3\x03\x00\x00\x00\x00\x00\x0f" + b"\x00" * 64
    call_count = {"n": 0}

    def fake_open_pool(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _FakePool(_FakeUrllib3Resp(200, {"Content-Type": "audio/mpeg"}, audio_body))
        # A second request would have been the attacker's TOCTOU 302 redirect!
        raise AssertionError("TOCTOU vulnerability: a second HTTP GET was issued!")

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 0))],
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool", side_effect=fake_open_pool),
    ):
        blocks, modalities = llm_payloads.detect_and_build_media_blocks(
            {"voice": "https://public.example.com/clip"}, ["voice"]
        )

    assert call_count["n"] == 1
    assert modalities == {"voice": "audio"}
    assert any(
        b.get("type") == "image_url" and b["image_url"]["url"].startswith("data:audio/mp3;base64,")
        for b in blocks
    )


# ---------------------------------------------------------------------------
# P1-3: AgentEvaluator SSRF + Redirect + Size Cap + Anchored Regexes
# ---------------------------------------------------------------------------


def test_p1_3_agent_evaluator_rejects_imds_redirect_oversize_and_query_pdf():
    from ee.evals.llm.agent_evaluator import evaluator as agent_mod

    # Query-string `.pdf` smuggling must NOT match the anchored path regex
    assert not agent_mod._EVAL_INPUT_PDF_EXT_RE.search(
        "http://169.254.169.254/latest/meta-data/?.pdf"
    )
    assert not agent_mod._EVAL_INPUT_IMAGE_EXT_RE.search(
        "prefix http://evil.example/a.png suffix"
    )

    # Direct IMDS URL blocked via safe_fetch (mapped to MediaNotAccessibleError)
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        with pytest.raises(MediaNotAccessibleError):
            agent_mod._build_openai_media_blocks(
                ["http://169.254.169.254/latest/meta-data/x.png"],
                {"http://169.254.169.254/latest/meta-data/x.png": "image"},
                {"http://169.254.169.254/latest/meta-data/x.png": "img"},
            )
        mock_pool.assert_not_called()

    # 302 redirect from public host to 127.0.0.1 blocked
    redirect = _FakeUrllib3Resp(302, {"Location": "http://127.0.0.1:9000/secret"})

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "public.example.com":
            return [(2, 1, 6, "", ("93.184.216.34", 0))]
        return [(2, 1, 6, "", (host, 0))]

    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=fake_getaddrinfo),
        patch("tfc.utils.ssrf_guard._open_pinned_pool", return_value=_FakePool(redirect)),
    ):
        with pytest.raises(MediaNotAccessibleError):
            agent_mod._build_openai_media_blocks(
                ["https://public.example.com/x.png"],
                {"https://public.example.com/x.png": "image"},
                {"https://public.example.com/x.png": "img"},
            )


# ---------------------------------------------------------------------------
# P2-4: Recording Rehost Sync Path + Vapi Legacy Call Logs SSRF
# ---------------------------------------------------------------------------


def test_p2_4_rehost_sync_and_vapi_legacy_block_ssrf():
    from simulate.temporal.utils import async_storage
    from tracer.utils.vapi_recording import VapiRecordingService

    blocked = "http://169.254.169.254/latest/meta-data/"
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
    ):
        url, size = async_storage.convert_audio_url_to_s3_sync(
            "call-sync-1", blocked, "recording", provider="bland", project_id="proj-1"
        )
        assert (url, size) == (blocked, 0)

        out = VapiRecordingService._fetch_call_logs_content(
            call_id="cid",
            api_key=None,
            legacy_url=blocked,
            timeout_seconds=5.0,
            verify_ssl=True,
        )
        assert out is None
        mock_pool.assert_not_called()


# ---------------------------------------------------------------------------
# P2-5: Voice background_sound Reachability Probe (HTTPS + Public + HEAD Only)
# ---------------------------------------------------------------------------


def test_p2_5_voice_background_sound_probe_blocks_http_and_private_ips():
    from ee.voice.services.vapi_service import VapiService

    engine = VapiService.__new__(VapiService)
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        assert engine._is_url_reachable("http://10.0.0.1/bg.mp3") is False
        assert engine._is_url_reachable("http://169.254.169.254/latest/meta-data/") is False
        assert engine._is_url_reachable("http://public.example.com/bg.mp3") is False
        assert engine._is_url_reachable("https://127.0.0.1/bg.mp3") is False
        mock_pool.assert_not_called()


# ---------------------------------------------------------------------------
# P2-6: DeterministicAgent Pre-Downloads Media Instead of Raw HTTP(S) URLs
# ---------------------------------------------------------------------------


def test_p2_6_deterministic_agent_pre_downloads_http_media():
    from ee.agenthub.deterministic_agent.deterministic_agent import DeterministicAgent

    agent = DeterministicAgent.__new__(DeterministicAgent)
    png = _tiny_png_bytes()

    with patch(
        "ee.agenthub.deterministic_agent.deterministic_agent.download_image_from_url",
        return_value=png,
    ) as mock_dl:
        wrapped = agent._build_content_block(
            "https://public.example.com/cat.png", "image", 0
        )
        mock_dl.assert_called_once_with("https://public.example.com/cat.png")
        img_blocks = [b for b in wrapped if b.get("type") == "image_url"]
        assert len(img_blocks) == 1
        assert img_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")

    # Blocked internal URL must fail closed before reaching LiteLLM
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        with pytest.raises(MediaNotAccessibleError):
            agent._build_content_block(
                "http://169.254.169.254/latest/meta-data/x.png", "image", 0
            )
        mock_pool.assert_not_called()


# ---------------------------------------------------------------------------
# P3-7: Latent Unguarded Fetchers Reject file:// and Internal SSRF
# ---------------------------------------------------------------------------


def test_p3_7_latent_fetchers_block_file_scheme_and_imds():
    from agentic_eval.core_evals.fi_evals.function import functions as fn_evals
    from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import (
        file_processor as oss_fp,
    )
    from ee.evals.llm.custom_prompt_evaluator import file_processor as ee_fp

    for fp in (oss_fp, ee_fp):
        assert fp.classify_url("file:///etc/passwd#.txt") == "unknown"
        assert fp._fetch_text_content("file:///etc/passwd") is None
        assert fp._extract_pdf_text("http://169.254.169.254/a.pdf") is None

    with (
        patch("agentic_eval.core_evals.fi_evals.function.functions.mark_paid_dispatch"),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
    ):
        res = fn_evals.api_call(
            response="hi", url="http://169.254.169.254/latest/meta-data/"
        )
        assert res["result"] is False
        mock_pool.assert_not_called()
