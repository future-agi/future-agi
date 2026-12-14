"""Regression tests for media URL redaction and audio download host guards."""

import importlib.util
import socket
import sys
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import urllib3
from structlog.testing import capture_logs

from agentic_eval.core.llm import audio_utils
from agentic_eval.core.utils import llm_payloads
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import (
    file_processor as core_file_processor,
)
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from evaluations.engine import preprocessing
from tfc.utils.media_url_redaction import (
    REDACTED_URL,
    redact_media_error,
    redact_media_url,
)
from tfc.utils.ssrf_guard import (
    SsrfBlocked,
    SsrfResponse,
    assert_url_host_public,
    safe_fetch,
)
from tfc.utils.storage import (
    convert_image_from_url_to_base64,
    download_audio_from_url,
    download_document_from_url,
    download_image_from_url,
)

_VAPI_DOWNLOAD_SYNC = (
    "tracer.utils.vapi_recording.VapiRecordingService.download_artifact_sync"
)
_MODEL_SERVING_ROOT = Path(__file__).resolve().parents[3] / "model_serving"
_MODEL_SERVING_UTILS_PATH = _MODEL_SERVING_ROOT / "app" / "utils" / "utils.py"


def _load_model_serving_utils():
    root_str = str(_MODEL_SERVING_ROOT)
    added = root_str not in sys.path
    if added:
        sys.path.insert(0, root_str)
    try:
        spec = importlib.util.spec_from_file_location(
            "model_serving_audio_utils_under_test",
            _MODEL_SERVING_UTILS_PATH,
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if added:
            with suppress(ValueError):
                sys.path.remove(root_str)


def _assert_no_secrets_in_logs(logs: list[dict], secrets: tuple[str, ...]) -> None:
    rendered = str(logs)
    for secret in secrets:
        assert secret not in rendered, f"Leaked {secret!r} in logs: {rendered}"


# ---------------------------------------------------------------------------
# Unit tests for redact_media_url / redact_media_error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://user:s3cret@media.example.test/priv/tok-1/clip.mp3"
            "?X-Amz-Signature=sig99#frag",
            "https://media.example.test/[redacted]",
        ),
        (
            "https://media.example.test:8443/priv/file.png?token=abc",
            "https://media.example.test:8443/[redacted]",
        ),
        ("https://media.example.test/", "https://media.example.test"),
        ("data:audio/mp3;base64,SUQzAAA", "data:[redacted]"),
        ("https://media.example.test:supersecret_port/a.mp3", REDACTED_URL),
        ("http://[bad:ipv6_secret]/a.mp3?sig=1", REDACTED_URL),
        ("", ""),
        (None, ""),
    ],
)
def test_redact_media_url_strips_sensitive_parts_and_malformed_text(raw, expected):
    assert redact_media_url(raw) == expected


def test_redact_media_error_scrubs_parser_and_urllib3_url_leaks():
    malformed = "https://user:pass99@media.example.test:bad_port_secret/a.mp3?sig=q99"
    port_err = ValueError(
        "Port could not be cast to integer value as 'bad_port_secret'"
    )
    redacted_port = redact_media_error(port_err, raw_url=malformed)
    assert "bad_port_secret" not in redacted_port
    assert "pass99" not in redacted_port
    assert "q99" not in redacted_port

    urllib3_err = ValueError(
        "HTTPSConnectionPool(host='media.example.test', port=443): "
        "Max retries exceeded with url: /secret-dir/clip.mp3?X-Amz-Signature=sig88"
    )
    redacted_u3 = redact_media_error(
        urllib3_err,
        raw_url="https://media.example.test/secret-dir/clip.mp3?X-Amz-Signature=sig88",
    )
    assert "sig88" not in redacted_u3
    assert "secret-dir" not in redacted_u3


# ---------------------------------------------------------------------------
# Path 1: Model server audio downloader enforces metadata-host check & safe logs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "named_metadata"),
    [
        ("http://metadata.google.internal/computeMetadata/v1/token", True),
        ("http://metadata.google.internal./computeMetadata/v1/token", True),
        ("http://metadata.goog/computeMetadata/v1/", True),
        ("http://metadata/latest/meta-data/", True),
        ("http://instance-data.ec2.internal/latest/meta-data/", True),
        ("http://169.254.169.254/latest/meta-data/?token=meta_secret", False),
        ("http://[fd00:ec2::254]/latest/meta-data/", False),
    ],
)
def test_model_serving_audio_downloader_blocks_metadata_hosts(url, named_metadata):
    ms_utils = _load_model_serving_utils()

    def _forbid_dns(host, *args, **kwargs):
        if named_metadata:
            raise AssertionError(f"DNS lookup attempted for metadata host {host!r}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host.strip("[]"), 0))]

    with (
        patch.object(
            ms_utils.outbound_guard.socket, "getaddrinfo", side_effect=_forbid_dns
        ),
        patch.object(
            ms_utils.outbound_guard.urllib3, "HTTPConnectionPool"
        ) as http_pool,
        patch.object(
            ms_utils.outbound_guard.urllib3, "HTTPSConnectionPool"
        ) as https_pool,
        patch("requests.Session.request") as req_send,
        patch.object(ms_utils.time, "sleep") as mock_sleep,
        capture_logs() as logs,
    ):
        with pytest.raises(ms_utils.AudioFetchBlockedError):
            ms_utils.download_audio_from_url(url, max_retries=3)

    http_pool.assert_not_called()
    https_pool.assert_not_called()
    req_send.assert_not_called()
    mock_sleep.assert_not_called()
    _assert_no_secrets_in_logs(logs, (url, "meta_secret"))


def test_model_serving_audio_downloader_blocks_redirect_to_metadata_host():
    ms_utils = _load_model_serving_utils()
    redirect_resp = Mock()
    redirect_resp.status = 302
    redirect_resp.headers = urllib3.HTTPHeaderDict(
        {"Location": "http://metadata.google.internal/computeMetadata/v1/"}
    )
    redirect_resp.stream.return_value = iter([])

    def _resolve(host, *args, **kwargs):
        if host == "cdn.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        if "metadata" in host:
            raise AssertionError(f"Unexpected DNS lookup for {host!r}")
        raise socket.gaierror(f"synthetic unknown host: {host}")

    with (
        patch.object(
            ms_utils.outbound_guard.socket, "getaddrinfo", side_effect=_resolve
        ),
        patch.object(
            ms_utils.outbound_guard, "_storage_endpoint_addresses", return_value=set()
        ),
        patch.object(ms_utils.outbound_guard, "_open_pinned_pool") as open_pool,
        patch.object(ms_utils.time, "sleep") as mock_sleep,
    ):
        open_pool.return_value.request.return_value = redirect_resp
        with pytest.raises(ms_utils.AudioFetchBlockedError):
            ms_utils.download_audio_from_url(
                "https://cdn.example.test/start.mp3",
                max_retries=3,
            )

    open_pool.assert_called_once()
    mock_sleep.assert_not_called()


def test_model_serving_audio_downloader_redacts_malformed_and_retry_logs():
    ms_utils = _load_model_serving_utils()
    malformed = "https://cdn.example.test:ms_port_secret/clip.mp3?sig=ms_sig_1"
    with (
        patch.object(ms_utils.time, "sleep") as mock_sleep,
        capture_logs() as logs,
    ):
        with pytest.raises(ValueError) as exc_info:
            ms_utils.download_audio_from_url(malformed, max_retries=3)

    mock_sleep.assert_not_called()
    assert "ms_port_secret" not in str(exc_info.value)
    assert "ms_sig_1" not in str(exc_info.value)
    _assert_no_secrets_in_logs(logs, (malformed, "ms_port_secret", "ms_sig_1"))

    signed = "https://cdn.example.test/secret-rec/clip.mp3?X-Amz-Signature=ms_sig_2"
    transport_err = urllib3.exceptions.HTTPError(
        "HTTPSConnectionPool(host='cdn.example.test', port=443): "
        "Max retries exceeded with url: /secret-rec/clip.mp3?X-Amz-Signature=ms_sig_2"
    )

    def _resolve_cdn(host, *args, **kwargs):
        if host == "cdn.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        raise socket.gaierror(f"synthetic unknown host: {host}")

    with (
        patch.object(
            ms_utils.outbound_guard.socket, "getaddrinfo", side_effect=_resolve_cdn
        ),
        patch.object(ms_utils.outbound_guard, "_open_pinned_pool") as open_pool,
        patch.object(ms_utils.time, "sleep"),
        capture_logs() as retry_logs,
    ):
        open_pool.return_value.request.side_effect = transport_err
        with pytest.raises(ValueError, match="Max retries exceeded"):
            ms_utils.download_audio_from_url(signed, max_retries=2)

    assert any(ev.get("event") == "audio_download_attempt_failed" for ev in retry_logs)
    _assert_no_secrets_in_logs(retry_logs, (signed, "ms_sig_2", "secret-rec"))


# ---------------------------------------------------------------------------
# Path 2: Eval failure handlers log only redacted media URLs
# ---------------------------------------------------------------------------


def test_llm_payloads_failure_handlers_redact_media_urls(monkeypatch):
    img_url = "https://media.example.test/priv-img/shot.png?X-Amz-Signature=img_sig_1"
    aud_url = "https://media.example.test/priv-aud/clip.mp3?X-Amz-Signature=aud_sig_2"
    s2_url = "https://media.example.test/priv-s2/file.bin?token=stage2_tok_3"

    monkeypatch.setattr(
        llm_payloads,
        "download_image_from_url",
        Mock(side_effect=ValueError(f"failed for {img_url}")),
    )

    with (
        patch(
            "agentic_eval.core.llm.audio_utils.download_audio_url_to_base64",
            side_effect=ValueError(f"failed for {aud_url}"),
        ),
        patch(
            "agentic_eval.core.utils.functions.detect_input_type",
            return_value={"clip": "file"},
        ),
        capture_logs() as logs,
    ):
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.build_media_content_block(img_url, "image", "picture")
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.build_media_content_block(aud_url, "audio", "recording")
        with pytest.raises(MediaNotAccessibleError):
            llm_payloads.detect_and_build_media_blocks({"clip": s2_url}, ["clip"])

    failed_events = [
        ev
        for ev in logs
        if ev.get("event") in ("media_download_failed", "media_unreachable_stage2")
    ]
    assert len(failed_events) == 3
    assert all(
        ev.get("url") == "https://media.example.test/[redacted]" for ev in failed_events
    )
    _assert_no_secrets_in_logs(
        logs,
        (
            img_url,
            aud_url,
            s2_url,
            "img_sig_1",
            "aud_sig_2",
            "stage2_tok_3",
            "priv-img",
            "priv-aud",
            "priv-s2",
        ),
    )


def test_eval_preprocessing_failure_handlers_redact_media_urls():
    img_url = "https://media.example.test/pre-img/p.png?X-Amz-Signature=pre_sig_1"
    aud_url = "https://media.example.test/pre-aud/a.mp3?X-Amz-Signature=pre_sig_2"

    with capture_logs() as logs:
        with patch.object(
            preprocessing,
            "safe_fetch",
            return_value=SsrfResponse(
                403, {"Content-Type": "text/plain"}, b"", img_url
            ),
        ):
            assert preprocessing._fetch_url_bytes(img_url) is None

        with patch.object(
            preprocessing,
            "safe_fetch",
            return_value=SsrfResponse(
                200, {"Content-Type": "image/svg+xml"}, b"<svg/>", img_url
            ),
        ):
            assert preprocessing._fetch_url_bytes(img_url) is None

        with patch.object(
            preprocessing,
            "safe_fetch",
            side_effect=RuntimeError(f"network boom for {img_url}"),
        ):
            assert preprocessing._fetch_url_bytes(img_url) is None

        with patch(
            "tfc.utils.storage.audio_bytes_from_url_or_base64",
            side_effect=ValueError(f"audio failed for {aud_url}"),
        ):
            preprocessing.preprocess_inputs(
                "dead_air_detection", {"input_audio": aud_url}
            )
            preprocessing.preprocess_inputs(
                "audio_signal_metrics", {"input_audio": aud_url}
            )

    img_events = [
        ev
        for ev in logs
        if ev.get("event")
        in (
            "image_preprocess_bad_status",
            "image_preprocess_rejected_content_type",
            "image_preprocess_fetch_failed",
        )
    ]
    assert len(img_events) == 3
    assert all(
        ev.get("url") == "https://media.example.test/[redacted]" for ev in img_events
    )
    _assert_no_secrets_in_logs(
        logs,
        (img_url, aud_url, "pre_sig_1", "pre_sig_2", "pre-img", "pre-aud"),
    )


def test_core_eval_file_processor_and_audio_utils_redact_failure_logs():
    pdf_url = "https://media.example.test/fp-pdf/doc.pdf?token=fp_tok_2"
    txt_url = "https://media.example.test/fp-txt/doc.txt?token=fp_tok_3"
    aud_url = "https://media.example.test/au-aud/c.mp3?token=au_tok_4"

    with capture_logs() as logs:
        with patch.object(
            core_file_processor,
            "safe_fetch",
            side_effect=OSError(f"fetch error for {pdf_url}"),
        ):
            assert core_file_processor._extract_pdf_text(pdf_url) is None
        with patch.object(
            core_file_processor,
            "safe_fetch",
            side_effect=OSError(f"fetch error for {txt_url}"),
        ):
            assert core_file_processor._fetch_text_content(txt_url) is None

        with patch.object(
            audio_utils,
            "download_audio_url_to_base64",
            side_effect=RuntimeError(f"download failed for {aud_url}"),
        ):
            audio_utils.preprocess_messages_for_provider(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "audio_content", "audio_content": {"url": aud_url}}
                        ],
                    }
                ],
                "openai",
            )

    url_events = [
        ev
        for ev in logs
        if ev.get("event") in ("pdf_extraction_failed", "text_fetch_failed")
    ]
    assert len(url_events) == 2
    assert all(
        ev.get("url") == "https://media.example.test/[redacted]" for ev in url_events
    )
    _assert_no_secrets_in_logs(
        logs,
        (
            pdf_url,
            txt_url,
            aud_url,
            "fp_tok_2",
            "fp_tok_3",
            "au_tok_4",
            "fp-pdf",
            "fp-txt",
            "au-aud",
        ),
    )


@pytest.mark.requires_ee
def test_ee_eval_media_failure_handlers_redact_urls():
    from ee.evals.llm.agent_evaluator.evaluator import _build_openai_media_blocks
    from ee.evals.llm.custom_prompt_evaluator import file_processor as ee_file_processor

    img_url = "https://media.example.test/ae-img/x.png?token=ae_tok_1"
    pdf_url = "https://media.example.test/ee-pdf/doc.pdf?token=ee_tok_2"
    txt_url = "https://media.example.test/ee-txt/doc.txt?token=ee_tok_3"

    with capture_logs() as logs:
        with patch(
            "urllib.request.urlopen",
            side_effect=OSError(f"cannot open {img_url}"),
        ):
            with pytest.raises(MediaNotAccessibleError):
                _build_openai_media_blocks(
                    [img_url],
                    {img_url: "image"},
                    {img_url: "image_input"},
                )

        with patch.object(
            ee_file_processor,
            "safe_fetch",
            side_effect=OSError(f"fetch error for {pdf_url}"),
        ) as guarded_fetch:
            assert ee_file_processor._extract_pdf_text(pdf_url) is None
        assert guarded_fetch.call_args.args == (pdf_url,)
        with patch.object(
            ee_file_processor,
            "safe_fetch",
            side_effect=OSError(f"fetch error for {txt_url}"),
        ) as guarded_fetch:
            assert ee_file_processor._fetch_text_content(txt_url) is None
        assert guarded_fetch.call_args.args == (txt_url,)

    url_events = [
        ev
        for ev in logs
        if ev.get("event")
        in ("media_download_failed", "pdf_extraction_failed", "text_fetch_failed")
    ]
    assert len(url_events) == 3
    assert all(
        ev.get("url") == "https://media.example.test/[redacted]" for ev in url_events
    )
    _assert_no_secrets_in_logs(
        logs,
        (
            img_url,
            pdf_url,
            txt_url,
            "ae_tok_1",
            "ee_tok_2",
            "ee_tok_3",
            "ae-img",
            "ee-pdf",
            "ee-txt",
        ),
    )


# ---------------------------------------------------------------------------
# Path 3: Vapi recording persistence redacts URLs on success and failure
# ---------------------------------------------------------------------------


@pytest.mark.requires_ee
def test_vapi_persist_audio_to_s3_redacts_urls_on_success_and_failure():
    from ee.voice.services.types.voice import PersistAudioInput
    from ee.voice.services.vapi_service import VapiService

    with patch.dict(
        "os.environ",
        {"VAPI_API_KEY": "test-key", "VAPI_API_BASE_URL": "https://api.vapi.ai"},
    ):
        service = VapiService(api_key="test-key")

    vapi_url = (
        "https://storage.vapi.ai/secret-call-path/rec.mp3?X-Amz-Signature=vapi_sig_1"
    )
    s3_dest = (
        "https://bucket.s3.amazonaws.com/call-recordings/cid/out.mp3"
        "?X-Amz-Signature=dest_sig_2"
    )
    already_s3 = (
        "https://bucket.s3.amazonaws.com/secret-existing/a.mp3"
        "?X-Amz-Signature=exist_sig_3"
    )
    other_url = "https://other.example.test/secret-other/a.mp3?token=other_tok_4"
    fail_url = (
        "https://storage.vapi.ai/secret-fail-path/rec.mp3?X-Amz-Signature=fail_sig_5"
    )
    bad_url = "https://storage.vapi.ai:vapi_bad_port/rec.mp3?token=bad_tok_6"

    with capture_logs() as logs:
        with (
            patch(
                _VAPI_DOWNLOAD_SYNC,
                return_value=b"mp3-bytes",
            ),
            patch(
                "ee.voice.services.vapi_service.upload_audio_to_s3",
                return_value=s3_dest,
            ),
        ):
            out = service.persist_audio_to_s3(
                PersistAudioInput(
                    audio_url=vapi_url,
                    url_type="mono_combined",
                    call_id="cid-1",
                )
            )
            assert out == s3_dest

        assert (
            service.persist_audio_to_s3(
                PersistAudioInput(
                    audio_url=already_s3,
                    url_type="mono_combined",
                    call_id="cid-2",
                )
            )
            == already_s3
        )
        assert (
            service.persist_audio_to_s3(
                PersistAudioInput(
                    audio_url=other_url,
                    url_type="mono_combined",
                    call_id="cid-3",
                )
            )
            == other_url
        )

        with (
            patch(
                _VAPI_DOWNLOAD_SYNC,
                side_effect=RuntimeError(f"auth err {fail_url}"),
            ),
            patch(
                "ee.voice.services.vapi_service.download_audio_from_url",
                side_effect=ValueError(f"download err {fail_url}"),
            ),
        ):
            assert (
                service.persist_audio_to_s3(
                    PersistAudioInput(
                        audio_url=fail_url,
                        url_type="mono_combined",
                        call_id="cid-4",
                    )
                )
                == fail_url
            )

        assert (
            service.persist_audio_to_s3(
                PersistAudioInput(
                    audio_url=bad_url,
                    url_type="mono_combined",
                    call_id="cid-5",
                )
            )
            == bad_url
        )

    assert logs, "Expected persistence log entries to be emitted"
    rendered = str(logs)
    assert "https://storage.vapi.ai/[redacted]" in rendered
    assert "https://bucket.s3.amazonaws.com/[redacted]" in rendered
    _assert_no_secrets_in_logs(
        logs,
        (
            vapi_url,
            s3_dest,
            already_s3,
            other_url,
            fail_url,
            bad_url,
            "vapi_sig_1",
            "dest_sig_2",
            "exist_sig_3",
            "other_tok_4",
            "fail_sig_5",
            "vapi_bad_port",
            "bad_tok_6",
            "secret-call-path",
            "secret-existing",
            "secret-other",
            "secret-fail-path",
        ),
    )


# ---------------------------------------------------------------------------
# Path 4: Malformed URLs & parser error text never reach retry logs
# ---------------------------------------------------------------------------


def test_safe_fetch_blocks_metadata_host_without_dns_and_hides_parser_errors():
    def _no_dns(*args, **kwargs):
        raise AssertionError("DNS lookup must not run for metadata hostnames")

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_no_dns):
        with pytest.raises(SsrfBlocked, match="private/internal address"):
            safe_fetch("http://metadata.google.internal/computeMetadata/v1/")
        with pytest.raises(SsrfBlocked, match="private/internal address"):
            assert_url_host_public("http://metadata.google.internal./computeMetadata/")

    malformed = "https://cdn.example.test:parser_secret_port/a.mp3?token=tok_q1"
    with pytest.raises(SsrfBlocked) as exc_info:
        safe_fetch(malformed, method="GET")
    assert "parser_secret_port" not in str(exc_info.value)
    assert "tok_q1" not in str(exc_info.value)


def test_storage_downloaders_keep_malformed_urls_and_parser_errors_out_of_logs():
    malformed = "https://cdn.example.test:bad_port_secret_42/clip.mp3?sig=mal_sig_42"
    with (
        patch("tfc.utils.storage.time.sleep") as mock_sleep,
        capture_logs() as malformed_logs,
    ):
        for fn in (
            download_image_from_url,
            download_audio_from_url,
            download_document_from_url,
            convert_image_from_url_to_base64,
        ):
            with pytest.raises(ValueError) as exc_info:
                fn(malformed, max_retries=3)
            assert "bad_port_secret_42" not in str(exc_info.value)
            assert "mal_sig_42" not in str(exc_info.value)

    mock_sleep.assert_not_called()
    _assert_no_secrets_in_logs(
        malformed_logs,
        (malformed, "bad_port_secret_42", "mal_sig_42"),
    )

    signed_img = "https://cdn.example.test/priv-img/x.png?X-Amz-Signature=img_retry_7"
    signed_aud = "https://cdn.example.test/priv-aud/x.mp3?X-Amz-Signature=aud_retry_8"
    parser_err = ValueError(
        "Port could not be cast to integer value as 'retry_parser_secret_9'"
    )

    with (
        patch("tfc.utils.storage.safe_fetch", side_effect=parser_err),
        patch("tfc.utils.storage.time.sleep"),
        capture_logs() as retry_logs,
    ):
        with pytest.raises(ValueError, match="Max retries exceeded"):
            download_image_from_url(signed_img, max_retries=2)
        with pytest.raises(ValueError, match="Max retries exceeded"):
            download_audio_from_url(signed_aud, max_retries=2)

    assert retry_logs, "Expected retry log entries to be emitted"
    _assert_no_secrets_in_logs(
        retry_logs,
        (
            signed_img,
            signed_aud,
            "img_retry_7",
            "aud_retry_8",
            "priv-img",
            "priv-aud",
            "retry_parser_secret_9",
        ),
    )

    with (
        patch(
            "tfc.utils.storage.safe_fetch",
            return_value=SsrfResponse(
                403,
                {"Set-Cookie": "session=cookie_secret_77"},
                b"",
                signed_img,
            ),
        ),
        capture_logs() as status_logs,
    ):
        with pytest.raises(ValueError, match="Status Code: 403"):
            download_image_from_url(signed_img, max_retries=1)

    _assert_no_secrets_in_logs(
        status_logs,
        (signed_img, "img_retry_7", "priv-img", "cookie_secret_77"),
    )
