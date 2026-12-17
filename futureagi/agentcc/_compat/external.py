"""Compatibility fallbacks for optional accounts/tfc symbols on dev."""

from __future__ import annotations

AUDIENCE = "omega-squad"
CLOCK_SKEW_MARGIN_SECONDS = 1
PURPOSE_CONSOLE_MODELS = "console_models"


class DelegationUnavailable(ValueError):
    """Raised when host assertion delegation signing is not configured."""


class HostAssertionSigner:
    """Fail-closed fallback when accounts.omega_session is not present."""

    @classmethod
    def from_environment(cls):
        raise DelegationUnavailable("Host assertion signer is not configured.")

    @classmethod
    def from_settings(cls):
        raise DelegationUnavailable("Host assertion signer is not configured.")
