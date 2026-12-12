from unittest.mock import patch

from django.test import override_settings

from accounts.services import webauthn_service
from tfc.settings import settings as settings_module


class TestWebAuthnOriginResolution:
    def test_defaults_to_localhost_3000_when_unconfigured(self, monkeypatch):
        for var in (
            "WEBAUTHN_ORIGIN",
            "WEBAUTHN_RP_ID",
            "WEBAUTHN_ALLOWED_ORIGINS",
            "FRONTEND_URL",
            "APP_URL",
        ):
            monkeypatch.delenv(var, raising=False)

        rp_id, origin, allowed = settings_module._resolve_webauthn_settings()

        assert origin == "http://localhost:3000"
        assert rp_id == "localhost"
        assert allowed == ["http://localhost:3000"]

    def test_derives_origin_and_rp_id_from_frontend_url(self, monkeypatch):
        monkeypatch.delenv("WEBAUTHN_ORIGIN", raising=False)
        monkeypatch.delenv("WEBAUTHN_RP_ID", raising=False)
        monkeypatch.delenv("WEBAUTHN_ALLOWED_ORIGINS", raising=False)
        monkeypatch.delenv("APP_URL", raising=False)
        monkeypatch.setenv("FRONTEND_URL", "https://app.example.com/dashboard")

        rp_id, origin, allowed = settings_module._resolve_webauthn_settings()

        assert origin == "https://app.example.com"
        assert rp_id == "app.example.com"
        assert allowed == ["https://app.example.com"]

    def test_derives_origin_from_app_url_when_frontend_url_unset(self, monkeypatch):
        monkeypatch.delenv("WEBAUTHN_ORIGIN", raising=False)
        monkeypatch.delenv("WEBAUTHN_RP_ID", raising=False)
        monkeypatch.delenv("WEBAUTHN_ALLOWED_ORIGINS", raising=False)
        monkeypatch.delenv("FRONTEND_URL", raising=False)
        monkeypatch.setenv("APP_URL", "https://console.acme.io/")

        rp_id, origin, allowed = settings_module._resolve_webauthn_settings()

        assert origin == "https://console.acme.io"
        assert rp_id == "console.acme.io"
        assert allowed == ["https://console.acme.io"]

    def test_includes_allowed_proxy_origins(self, monkeypatch):
        monkeypatch.delenv("WEBAUTHN_ORIGIN", raising=False)
        monkeypatch.delenv("WEBAUTHN_RP_ID", raising=False)
        monkeypatch.setenv("FRONTEND_URL", "https://app.acme.io")
        monkeypatch.setenv(
            "WEBAUTHN_ALLOWED_ORIGINS",
            "https://proxy.acme.io/, https://app.acme.io",
        )

        rp_id, origin, allowed = settings_module._resolve_webauthn_settings()

        assert origin == "https://app.acme.io"
        assert rp_id == "app.acme.io"
        assert allowed == ["https://app.acme.io", "https://proxy.acme.io"]

    @override_settings(
        WEBAUTHN_RP_ID="app.acme.io",
        WEBAUTHN_ORIGIN="https://app.acme.io",
        WEBAUTHN_ALLOWED_ORIGINS=["https://app.acme.io", "https://proxy.acme.io"],
    )
    def test_verify_registration_passes_allowed_origins_list(self):
        with (
            patch(
                "accounts.services.webauthn_service.verify_registration_response"
            ) as mock_verify,
            patch(
                "accounts.services.webauthn_service.WebAuthnCredential.objects.create"
            ) as mock_create,
            patch("accounts.services.webauthn_service.cache.delete"),
        ):
            mock_verify.return_value.credential_id = b"cred-id"
            mock_verify.return_value.credential_public_key = b"pub-key"
            mock_verify.return_value.sign_count = 0
            mock_verify.return_value.aaguid = ""
            mock_verify.return_value.credential_backed_up = False
            user = type("UserStub", (), {"id": "user-1"})()

            webauthn_service.verify_registration(user, {"id": "x"}, b"challenge")

            kwargs = mock_verify.call_args.kwargs
            assert kwargs["expected_rp_id"] == "app.acme.io"
            assert kwargs["expected_origin"] == [
                "https://app.acme.io",
                "https://proxy.acme.io",
            ]
            assert mock_create.called
