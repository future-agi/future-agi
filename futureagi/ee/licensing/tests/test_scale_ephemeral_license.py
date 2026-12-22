"""End-to-end validation of ephemeral RS256 scale licenses against ee.licensing."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from django.test import override_settings

from ee.licensing.keyring import load_keyring_from_settings
from ee.licensing.state import LicenseState
from ee.licensing.validator import validate

_CERT_SCRIPT = (
    Path(__file__).resolve().parents[4]
    / "e2e"
    / "stack"
    / "scale"
    / "generate_scale_certs.py"
)


def _load_cert_module():
    spec = importlib.util.spec_from_file_location("generate_scale_certs", _CERT_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_generated_ephemeral_ee_license_validates_against_ee_licensing() -> None:
    generate_scale_certs = _load_cert_module()
    ephemeral = generate_scale_certs.generate_ephemeral_ee_license(
        features=("error_feed",),
        validity_days=7,
    )

    try:
        with override_settings(
            EE_LICENSE_PUBLIC_KEY=ephemeral.public_key_pem,
            EE_LICENSE_PUBLIC_KEYS="",
        ):
            load_keyring_from_settings()
            snapshot = validate(ephemeral.license_key)
    finally:
        load_keyring_from_settings()

    assert snapshot.state == LicenseState.ACTIVE
    assert snapshot.is_usable is True
    assert "error_feed" in snapshot.features
