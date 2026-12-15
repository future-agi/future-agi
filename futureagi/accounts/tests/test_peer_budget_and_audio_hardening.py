"""Regression tests for routable-peer budgets and org-scoped audio storage reads."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import RequestFactory

from accounts.authentication import AuthMonitoringMiddleware
from accounts.services import auth_security_rate
from accounts.views.two_factor_views import TOTPRateThrottle
from agentic_eval.core.llm.llm import LLM
from tfc.utils.storage import _verify_own_storage_key_owner


def test_peer_budget_routable_direct_client_and_private_skip():
    with patch.object(
        auth_security_rate, "trusted_proxies_configured", return_value=False
    ):
        assert auth_security_rate._peer_budget_applies("203.0.113.42") is True
        assert auth_security_rate._peer_budget_applies("2001:db8::/64") is True
        assert auth_security_rate._peer_budget_applies("10.0.0.5") is False
        assert auth_security_rate._peer_budget_applies("192.168.1.10") is False
        assert auth_security_rate._peer_budget_applies("127.0.0.1") is False

    with patch.object(
        auth_security_rate, "trusted_proxies_configured", return_value=True
    ):
        assert auth_security_rate._peer_budget_applies("10.0.0.5") is True


def test_refuse_throttled_and_totp_throttle_skip_private_addr_when_proxy_unset():
    factory = RequestFactory()
    private_req = factory.post("/accounts/login/", REMOTE_ADDR="10.0.0.8")
    private_req.user = SimpleNamespace(is_authenticated=False)

    middleware = AuthMonitoringMiddleware(lambda r: r)
    throttle = TOTPRateThrottle()

    with (
        patch("tfc.utils.client_ip.trusted_proxies_configured", return_value=False),
        patch(
            "accounts.views.two_factor_views.trusted_proxies_configured",
            return_value=False,
        ),
        patch("accounts.authentication.cache.get", return_value=True),
    ):
        assert middleware._refuse_throttled(private_req) is None
        assert throttle.get_cache_key(private_req, None) is None


def test_transcribe_audio_raises_on_audio_read_failure_instead_of_standin_text():
    llm = LLM.__new__(LLM)
    with patch.object(
        llm, "_process_audio_input", side_effect=OSError("storage read refused")
    ):
        with pytest.raises(OSError, match="storage read refused"):
            llm.transcribe_audio("https://example.test/audio.mp3")

    with (
        patch.object(llm, "_process_audio_input", return_value=b"RIFF...."),
        patch.object(
            llm, "_try_groq_transcription", side_effect=RuntimeError("groq down")
        ),
        patch.object(
            llm, "_try_openai_transcription", side_effect=RuntimeError("openai down")
        ),
    ):
        result = llm.transcribe_audio("https://example.test/audio.mp3")
        assert result.startswith("[Transcription failed:")


def test_verify_own_storage_key_owner_enforces_organization_scope():
    org_a = str(uuid4())
    org_b = str(uuid4())
    _verify_own_storage_key_owner(f"tempaudio/{org_a}/clip.mp3", org_a)
    with pytest.raises(PermissionError):
        _verify_own_storage_key_owner(f"tempaudio/{org_b}/clip.mp3", org_a)
    with pytest.raises(PermissionError):
        _verify_own_storage_key_owner("unscoped.mp3", org_a)
    with pytest.raises(PermissionError):
        _verify_own_storage_key_owner(f"tempaudio/{org_a}/../{org_b}/clip.mp3", org_a)
    with pytest.raises(PermissionError):
        _verify_own_storage_key_owner(f"tempaudio/{org_a}/./clip.mp3", org_a)
    with pytest.raises(PermissionError):
        _verify_own_storage_key_owner(f"tempaudio\\{org_a}\\clip.mp3", org_a)
