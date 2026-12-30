"""The launch matrix (fixtures/launch_matrix.json) against what the code does: on a self-hosted
install, on hosted Future AGI with no rollout row, and, for the Hub, with the proposed first hosted
audience, set through the operator's own commands in the test database."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.urls import reverse
from rest_framework.test import APIClient

from omega_rollout import ops, readiness, service
from omega_rollout import products as p
from omega_rollout.models import ProductAccess, ProductRollout, RolloutEpoch
from omega_rollout.tests.conftest import client_for, make_person
from omega_rollout.tests.test_capabilities_and_platform import features
from omega_rollout.tests.test_hide_switches import located
from tfc.licensing.types import DeploymentLocation

pytestmark = pytest.mark.django_db

MATRIX = json.loads(
    (Path(__file__).parent / "fixtures" / "launch_matrix.json").read_text()
)["products"]
CLOUD = DeploymentLocation.CLOUD
SELF_HOSTED = DeploymentLocation.SELF_HOSTED


@pytest.fixture(autouse=True)
def no_rollout_rows(db, monkeypatch, settings):
    ProductAccess.objects.all().delete()
    ProductRollout.objects.all().delete()
    monkeypatch.delenv("OMEGA_SELFHOST_DEFAULT_ADMIT", raising=False)
    settings.OMEGA_RELEASED_PARTS = ""


def rows():
    return {
        row.product: (row.stage, row.percentage, row.paused, row.installs_paused)
        for row in ProductRollout.objects.all()
    }


def epoch():
    return RolloutEpoch.objects.filter(pk=1).values_list("epoch", flat=True).first()


def audience(column):
    return {
        product: (row[column]["stage"], row[column]["percentage"])
        for product, row in MATRIX.items()
    }


def admitted(person):
    decisions = service.admissions(person.organization.pk, person.workspace.pk)
    return {product for product, decision in decisions.items() if decision.admitted}


def cli(*args):
    out = StringIO()
    call_command("omega_rollout", *args, stdout=out)
    return json.loads(out.getvalue())


def test_the_matrix_names_every_hosted_product():
    assert set(MATRIX) == set(p.HOSTED_PRODUCTS)


def test_self_hosted_every_product_opens_to_every_organization(tenants):
    with located(SELF_HOSTED):
        assert admitted(tenants.b) == set()
        assert set(service.seed_selfhost_defaults()) == set(MATRIX)
        assert {k: v[:2] for k, v in rows().items()} == audience("self_hosted")
        assert admitted(tenants.a) == admitted(tenants.b) == set(MATRIX)
        assert all(row["allowed"] is True for row in features(tenants.b).values())


def test_hosted_without_rows_admits_nobody_and_nothing_writes_a_row(tenants):
    with located(CLOUD):
        assert service.seed_selfhost_defaults() == []
        assert cli("seed-selfhost") == {"seeded": []}
        assert rows() == {}
        states = {
            product: service.product_state(product) for product in p.HOSTED_PRODUCTS
        }
        assert {k: (s.stage, s.percentage) for k, s in states.items()} == audience(
            "hosted"
        )
        for person in (tenants.a, tenants.b, tenants.operator):
            assert admitted(person) == set()
            assert (
                service.claim_set(person.organization.pk, person.workspace.pk).products
                == {}
            )
        for row in features(tenants.a).values():
            assert (row["allowed"], row["reason_code"]) == (
                False,
                "PRODUCT_NOT_ADMITTED",
            )


def test_hosted_withholds_exactly_the_products_the_matrix_names(tenants, settings):
    withheld = {
        product: row["hosted"]["withheld_until"]
        for product, row in MATRIX.items()
        if row["hosted"]["withheld_until"]
    }
    assert withheld == readiness.HOSTED_PARTS
    actor = tenants.operator.user
    for product in p.HOSTED_PRODUCTS:
        ops.set_stage(product, p.S3, actor=actor, reason="test")
        ops.set_percentage(product, 100, actor=actor, reason="test")
    with located(CLOUD):
        assert admitted(tenants.a) == set(MATRIX) - set(withheld)
        settings.OMEGA_RELEASED_PARTS = ",".join(withheld.values())
        assert admitted(tenants.a) == set(MATRIX)


def test_the_self_hosted_default_overwrites_no_operators_choice(tenants):
    with located(SELF_HOSTED):
        service.seed_selfhost_defaults()
    actor = tenants.operator.user
    ops.set_stage(p.HUB, p.S1, actor=actor, reason="partners only")
    ops.set_percentage(p.CONSOLE, 50, actor=actor, reason="half")
    ops.kill(p.DEPLOYMENTS, actor=actor, reason="not here")
    ops.set_access(
        p.STUDIO_TAB,
        tenants.b.organization,
        effect=p.EFFECT_DENY,
        actor=actor,
        reason="not for B",
    )
    # A product the install has no row for yet, as after an update that brings one.
    ProductRollout.objects.filter(product=p.SANDBOXES).delete()
    chosen = rows()
    with located(SELF_HOSTED):
        assert service.seed_selfhost_defaults() == [p.SANDBOXES]
        after, counted = rows(), epoch()
        assert after == {**chosen, p.SANDBOXES: (p.S3, 100, False, False)}
        assert p.HUB not in admitted(tenants.b)
        assert p.STUDIO_TAB in admitted(tenants.a)
        assert p.STUDIO_TAB not in admitted(tenants.b)
        assert service.seed_selfhost_defaults() == []
        assert (rows(), epoch()) == (after, counted)


@pytest.mark.parametrize("value", ["false", "0", "no", "off", " FALSE "])
def test_an_opted_out_install_stays_dark(tenants, monkeypatch, value):
    monkeypatch.setenv("OMEGA_SELFHOST_DEFAULT_ADMIT", value)
    with located(SELF_HOSTED):
        assert service.seed_selfhost_defaults() == []
        assert rows() == {}
        assert admitted(tenants.a) == set()


def test_the_proposed_hosted_hub_audience(tenants):
    proposed = MATRIX[p.HUB]["hosted_proposed"]
    by = ("--actor", tenants.operator.email, "--reason", "first region")
    invited = {
        cohort: make_person(f"{cohort}-org", organization=None) for cohort in p.COHORTS
    }

    def sees_the_hub(person):
        listed = features(person)[p.HUB]["allowed"]
        opened = client_for(person).get(reverse("omega_hub:me"))
        assert opened.status_code == (200 if listed else 404), opened.content
        if not listed:
            assert opened.json()["error"]["code"] == p.REASON_NOT_ADMITTED
        return listed

    with located(CLOUD):
        for cohort, person in invited.items():
            org = str(person.organization.pk)
            cli("allow", p.HUB, "--org", org, "--cohort", cohort, *by)
        status = cli("stage", p.HUB, proposed["stage"], *by)["products"]
        assert (status[p.HUB]["stage"], status[p.HUB]["percentage"]) == (
            proposed["stage"],
            proposed["percentage"],
        )
        assert {
            cohort for cohort, person in invited.items() if sees_the_hub(person)
        } == set(proposed["admitted_cohorts"])
        # Nobody else: not another organization, not somebody without a sign-in.
        assert not sees_the_hub(tenants.b)
        assert APIClient().get(reverse("omega_hub:entries")).status_code == 404
        # The Hub alone: every other product stays as dark as before.
        partner = invited[p.COHORT_PARTNER]
        assert admitted(partner) == {p.HUB}
        assert set(rows()) == {p.HUB}
        # And back: one organization, then everybody.
        cli("remove", p.HUB, "--org", str(partner.organization.pk), *by)
        assert not sees_the_hub(partner)
        assert sees_the_hub(invited[p.COHORT_STAFF])
        cli("remove", p.HUB, "--org", str(invited[p.COHORT_STAFF].organization.pk), *by)
        assert not any(sees_the_hub(person) for person in invited.values())
