"""Regression tests for organization-scoped V2 Jev pricing."""

from types import SimpleNamespace

import pytest


def test_ee_boundary_forwards_the_organization_to_metering(monkeypatch):
    metering = pytest.importorskip("ee.jev.metering")
    from ee.usage.deployment import DeploymentMode
    from tracer import ee_boundary

    organization = SimpleNamespace(id="org-123")
    seen = []
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    monkeypatch.setattr(
        metering,
        "credits_per_answer",
        lambda org: seen.append(org) or 0.1,
    )

    assert ee_boundary.jev_credits_per_answer(organization) == pytest.approx(0.1)
    assert seen == [organization]


def test_ask_credit_quote_passes_the_organization(monkeypatch):
    from simulate.services import ask_selection
    from tracer.services import instant_eval_run

    organization = SimpleNamespace(id="org-123")
    seen = []
    monkeypatch.setattr(
        instant_eval_run,
        "credits_per_answer_for_org",
        lambda org: seen.append(org) or 0.1,
    )

    assert ask_selection._credits(25, organization) == pytest.approx(2.5)
    assert seen == [organization]


def test_instant_eval_org_quote_uses_the_ee_boundary(monkeypatch):
    from tracer.services import instant_eval_run

    organization = SimpleNamespace(id="org-123")
    seen = []
    monkeypatch.setattr(
        "tracer.ee_boundary.jev_credits_per_answer",
        lambda org: seen.append(org) or 0.1,
    )

    assert instant_eval_run.credits_per_answer_for_org(organization) == pytest.approx(
        0.1
    )
    assert seen == [organization]


def test_ask_credit_check_refuses_when_the_org_quote_cannot_be_read(monkeypatch):
    from simulate.services import ask_selection
    from tracer.services import instant_eval_run

    organization = SimpleNamespace(id="org-123")

    def unavailable(_organization):
        raise instant_eval_run.CreditCheckUnavailable()

    monkeypatch.setattr(instant_eval_run, "credits_per_answer_for_org", unavailable)
    with pytest.raises(ask_selection.LaunchRefused, match="Credits can't be checked"):
        ask_selection._check_credits(organization, 25)
