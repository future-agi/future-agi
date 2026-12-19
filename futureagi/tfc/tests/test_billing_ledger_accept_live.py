"""Unit tests for BILLING_LEDGER_ACCEPT_LIVE settings wiring and the
claim_auto_topup live-mode gate.
"""

from __future__ import annotations

import ast
import importlib
import pathlib
import sys
import types
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


class _ImproperlyConfiguredStub(Exception):
    pass


class _LiveModeRefusedStub(Exception):
    pass


def _load_modules():
    """Import real modules when Django is configured, or with minimal in-memory
    stubs when running standalone without a live Django stack."""
    try:
        from django.conf import settings as dj_settings

        if dj_settings.configured:
            from django.core.exceptions import ImproperlyConfigured

            from ee.usage.services import auto_topup, managed_credits
            from tfc.settings import stripe_billing

            return (
                stripe_billing,
                auto_topup,
                managed_credits.LiveModeRefused,
                ImproperlyConfigured,
                False,
            )
    except Exception:
        pass

    def _pkg(name: str, pkg_path: list[str] | None = None):
        mod = sys.modules.get(name)
        if mod is None:
            mod = types.ModuleType(name)
            mod.__path__ = pkg_path if pkg_path is not None else []
            sys.modules[name] = mod
        return mod

    futureagi_dir = pathlib.Path(__file__).resolve().parents[2]
    if str(futureagi_dir) not in sys.path:
        sys.path.insert(0, str(futureagi_dir))

    _pkg("django")
    dj_conf = _pkg("django.conf")
    dj_conf.settings = SimpleNamespace(
        STRIPE_LIVE=False,
        STRIPE_SECRET_KEY="",
        BILLING_LEDGER_ACCEPT_LIVE=False,
    )
    dj_core = _pkg("django.core")
    dj_exc = _pkg("django.core.exceptions")
    dj_exc.ImproperlyConfigured = _ImproperlyConfiguredStub
    dj_core.exceptions = dj_exc
    dj_db = _pkg("django.db")
    dj_db.transaction = SimpleNamespace(atomic=lambda *a, **kw: nullcontext())
    dj_db_models = _pkg("django.db.models")
    dj_db_models.Sum = MagicMock()
    _pkg("django.utils")
    dj_tz = _pkg("django.utils.timezone")
    dj_tz.now = MagicMock()

    _pkg("tfc", [str(futureagi_dir / "tfc")])
    _pkg("tfc.settings", [str(futureagi_dir / "tfc" / "settings")])
    stripe_billing = importlib.import_module("tfc.settings.stripe_billing")

    _pkg("accounts")
    _pkg("accounts.models")
    acc_org = _pkg("accounts.models.organization")
    acc_org.Organization = object
    acc_user = _pkg("accounts.models.user")
    acc_user.User = object

    _pkg("agentcc")
    _pkg("agentcc.services")
    arc = _pkg("agentcc.services.auto_reload_consent")
    arc.has_current_auto_reload_consent = lambda _account: False

    _pkg("ee", [str(futureagi_dir / "ee")])
    _pkg("ee.usage", [str(futureagi_dir / "ee" / "usage")])
    _pkg("ee.usage.models")
    mc_models = _pkg("ee.usage.models.managed_credits")
    mc_models.ManagedCreditAccount = SimpleNamespace(objects=MagicMock())
    mc_models.ManagedCreditEntry = SimpleNamespace(
        Kind=SimpleNamespace(TOPUP="topup"),
        objects=MagicMock(),
    )
    _pkg("ee.usage.services", [str(futureagi_dir / "ee" / "usage" / "services")])
    mf = _pkg("ee.usage.services.money_freeze")
    mf.freeze_reason_for = lambda *_a, **_kw: None

    mc = _pkg("ee.usage.services.managed_credits")
    mc.LiveModeRefused = _LiveModeRefusedStub
    mc.AutoTopupClaim = SimpleNamespace
    mc.StripeMode = SimpleNamespace(LIVE="live", TEST="test")

    def _require_mode_allowed(mode):
        if mode == mc.StripeMode.LIVE and not getattr(
            dj_conf.settings, "BILLING_LEDGER_ACCEPT_LIVE", False
        ):
            raise _LiveModeRefusedStub(
                "a live Stripe object reached a ledger that does not accept live "
                "money (BILLING_LEDGER_ACCEPT_LIVE is off)"
            )

    mc._require_mode_allowed = _require_mode_allowed

    auto_topup = importlib.import_module("ee.usage.services.auto_topup")
    return (
        stripe_billing,
        auto_topup,
        _LiveModeRefusedStub,
        _ImproperlyConfiguredStub,
        True,
    )


SB, AT, LiveModeRefusedCls, ImproperlyConfiguredCls, _STANDALONE = _load_modules()


class TestResolveAcceptLiveAndSettingsWiring:
    def test_defaults_off_when_unset_blank_or_false(self):
        assert SB.resolve_accept_live({}) == (False, "")
        assert SB.resolve_accept_live({"BILLING_LEDGER_ACCEPT_LIVE": ""}) == (False, "")
        assert SB.resolve_accept_live({"BILLING_LEDGER_ACCEPT_LIVE": "false"}) == (
            False,
            "",
        )
        assert SB.resolve_accept_live({"BILLING_LEDGER_ACCEPT_LIVE": " FALSE "}) == (
            False,
            "",
        )

    def test_accepts_true_with_valid_owner_go_reference(self):
        accepted, ref = SB.resolve_accept_live(
            {
                "BILLING_LEDGER_ACCEPT_LIVE": "true",
                "BILLING_LEDGER_ACCEPT_LIVE_OWNER_GO": "owner-go/2026-12-19",
            }
        )
        assert accepted is True
        assert ref == "owner-go/2026-12-19"

    def test_refuses_true_without_valid_owner_go_reference(self):
        with pytest.raises(ImproperlyConfiguredCls) as missing_exc:
            SB.resolve_accept_live({"BILLING_LEDGER_ACCEPT_LIVE": "true"})
        assert "BILLING_LEDGER_ACCEPT_LIVE_OWNER_GO" in str(missing_exc.value)

        with pytest.raises(ImproperlyConfiguredCls) as short_exc:
            SB.resolve_accept_live(
                {
                    "BILLING_LEDGER_ACCEPT_LIVE": "true",
                    "BILLING_LEDGER_ACCEPT_LIVE_OWNER_GO": "ab",
                }
            )
        assert "BILLING_LEDGER_ACCEPT_LIVE_OWNER_GO" in str(short_exc.value)

    def test_refuses_non_boolean_accept_live_value(self):
        for bad in ("yes", "1", "0", "on"):
            with pytest.raises(ImproperlyConfiguredCls) as exc_info:
                SB.resolve_accept_live({"BILLING_LEDGER_ACCEPT_LIVE": bad})
            assert "BILLING_LEDGER_ACCEPT_LIVE" in str(exc_info.value)

    def test_settings_module_wires_resolve_accept_live(self):
        settings_path = (
            pathlib.Path(__file__).resolve().parents[1] / "settings" / "settings.py"
        )
        tree = ast.parse(settings_path.read_text(encoding="utf-8"))
        wired = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Tuple)
            ):
                names = [
                    elt.id for elt in node.targets[0].elts if isinstance(elt, ast.Name)
                ]
                if names == [
                    "BILLING_LEDGER_ACCEPT_LIVE",
                    "BILLING_LEDGER_ACCEPT_LIVE_OWNER_GO",
                ]:
                    call = node.value
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == "resolve_accept_live"
                    ):
                        wired = True
                        break
        assert wired, (
            "tfc/settings/settings.py must assign BILLING_LEDGER_ACCEPT_LIVE and "
            "BILLING_LEDGER_ACCEPT_LIVE_OWNER_GO from resolve_accept_live(os.environ)"
        )


class TestClaimAutoTopupLiveModeGate:
    def test_refuses_when_stripe_live_true_and_accept_live_false(self):
        org = SimpleNamespace(pk="org-1")
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(AT.settings, "STRIPE_LIVE", True, create=True)
            )
            stack.enter_context(
                patch.object(AT.settings, "STRIPE_SECRET_KEY", "", create=True)
            )
            stack.enter_context(
                patch.object(
                    AT.settings, "BILLING_LEDGER_ACCEPT_LIVE", False, create=True
                )
            )
            locked_mock = stack.enter_context(patch.object(AT, "_locked"))
            with pytest.raises(LiveModeRefusedCls):
                AT.claim_auto_topup(org)
            assert locked_mock.call_count == 0

    def test_refuses_when_live_secret_key_configured_and_accept_live_false(self):
        org = SimpleNamespace(pk="org-2")
        for key in ("sk_live_" + "x" * 24, "rk_live_" + "y" * 24):
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(AT.settings, "STRIPE_LIVE", False, create=True)
                )
                stack.enter_context(
                    patch.object(AT.settings, "STRIPE_SECRET_KEY", key, create=True)
                )
                stack.enter_context(
                    patch.object(
                        AT.settings, "BILLING_LEDGER_ACCEPT_LIVE", False, create=True
                    )
                )
                locked_mock = stack.enter_context(patch.object(AT, "_locked"))
                with pytest.raises(LiveModeRefusedCls):
                    AT.claim_auto_topup(org)
                assert locked_mock.call_count == 0

    def test_allows_live_mode_when_accept_live_true(self):
        org = SimpleNamespace(pk="org-3")
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(AT.settings, "STRIPE_LIVE", True, create=True)
            )
            stack.enter_context(
                patch.object(
                    AT.settings,
                    "STRIPE_SECRET_KEY",
                    "sk_live_" + "z" * 24,
                    create=True,
                )
            )
            stack.enter_context(
                patch.object(
                    AT.settings, "BILLING_LEDGER_ACCEPT_LIVE", True, create=True
                )
            )
            stack.enter_context(
                patch.object(
                    AT.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()
                )
            )
            locked_mock = stack.enter_context(
                patch.object(
                    AT,
                    "_locked",
                    return_value=SimpleNamespace(autoreload_enabled=False),
                )
            )
            stack.enter_context(
                patch(
                    "agentcc.services.auto_reload_consent.has_current_auto_reload_consent",
                    return_value=False,
                )
            )
            assert AT.claim_auto_topup(org) is None
            assert locked_mock.call_count == 1

    def test_allows_test_mode_when_accept_live_false(self):
        org = SimpleNamespace(pk="org-4")
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(AT.settings, "STRIPE_LIVE", False, create=True)
            )
            stack.enter_context(
                patch.object(
                    AT.settings,
                    "STRIPE_SECRET_KEY",
                    "sk_test_" + "t" * 24,
                    create=True,
                )
            )
            stack.enter_context(
                patch.object(
                    AT.settings, "BILLING_LEDGER_ACCEPT_LIVE", False, create=True
                )
            )
            stack.enter_context(
                patch.object(
                    AT.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()
                )
            )
            locked_mock = stack.enter_context(
                patch.object(
                    AT,
                    "_locked",
                    return_value=SimpleNamespace(autoreload_enabled=False),
                )
            )
            stack.enter_context(
                patch(
                    "agentcc.services.auto_reload_consent.has_current_auto_reload_consent",
                    return_value=False,
                )
            )
            assert AT.claim_auto_topup(org) is None
            assert locked_mock.call_count == 1
