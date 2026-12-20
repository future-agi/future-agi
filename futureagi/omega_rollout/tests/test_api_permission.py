"""Who may use the rollout API over HTTP (`IsRolloutStaff`, admin_api.py).

The rule is the CLI's: a change needs `is_operator`, which is `has_perm("omega_rollout.operate_rollout")`
on an active user, so an active superuser counts as an operator without a direct grant
(test_operator_grants.py). `is_staff` alone lets a person read the rollout and change nothing.
Anonymous callers and ordinary members get neither.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from omega_rollout import products as p
from omega_rollout.models import ProductRollout, RolloutAuditEvent
from omega_rollout.tests.conftest import client_for, make_person
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

READS = [
    ("omega_rollout:admin-products", {}),
    ("omega_rollout:admin-access", {"product": p.CONSOLE}),
    ("omega_rollout:admin-waitlist", {}),
    ("omega_rollout:admin-audit", {}),
]

CHANGES = [
    ("patch", "omega_rollout:admin-product", {"stage": "S1", "reason": "r"}),
    ("post", "omega_rollout:admin-kill", {"reason": "r"}),
    ("post", "omega_rollout:admin-restore", {"reason": "r"}),
]


def _url(name, kwargs=None):
    return reverse(name, kwargs={"product": p.CONSOLE} if kwargs is None else kwargs)


@pytest.fixture
def superuser():
    """An active superuser in an organization, with no direct operate_rollout grant."""
    person = make_person("rollout-superuser", org_level=Level.OWNER)
    person.user.is_superuser = True
    person.user.is_staff = False
    person.user.save(update_fields=["is_superuser", "is_staff"])
    assert not person.user.user_permissions.exists()
    assert not person.user.groups.exists()
    return person


@pytest.fixture
def staff_only():
    """Staff without operate_rollout."""
    person = make_person("rollout-staff-only", org_level=Level.OWNER)
    person.user.is_staff = True
    person.user.save(update_fields=["is_staff"])
    assert not person.user.has_perm("omega_rollout.operate_rollout")
    return person


class TestSuperuserCountsAsOperator:
    @pytest.mark.parametrize("name,kwargs", READS)
    def test_reads(self, superuser, name, kwargs):
        response = client_for(superuser).get(reverse(name, kwargs=kwargs))
        assert response.status_code == 200, response.data

    def test_kill_and_restore_are_applied_and_audited_under_the_superuser(
        self, superuser
    ):
        client = client_for(superuser)
        killed = client.post(
            _url("omega_rollout:admin-kill"),
            {"reason": "superuser kill"},
            format="json",
        )
        assert killed.status_code == 200, killed.data
        assert ProductRollout.objects.get(product=p.CONSOLE).paused is True

        restored = client.post(
            _url("omega_rollout:admin-restore"),
            {"reason": "superuser restore"},
            format="json",
        )
        assert restored.status_code == 200, restored.data
        assert ProductRollout.objects.get(product=p.CONSOLE).paused is False

        events = RolloutAuditEvent.objects.filter(product=p.CONSOLE).order_by(
            "created_at"
        )
        assert [(e.reason, e.actor_id) for e in events] == [
            ("superuser kill", superuser.user.pk),
            ("superuser restore", superuser.user.pk),
        ]

    def test_an_inactive_superuser_is_not_an_operator(self, superuser):
        from omega_rollout.authority import is_operator

        superuser.user.is_active = False
        assert is_operator(superuser.user) is False


class TestStaffWithoutTheGrant:
    def test_reads(self, staff_only):
        response = client_for(staff_only).get(_url("omega_rollout:admin-products", {}))
        assert response.status_code == 200, response.data

    @pytest.mark.parametrize("method,name,body", CHANGES)
    def test_cannot_change(self, staff_only, method, name, body):
        response = getattr(client_for(staff_only), method)(
            _url(name), body, format="json"
        )
        assert response.status_code == 403, response.data
        assert not RolloutAuditEvent.objects.exists()
        assert not ProductRollout.objects.filter(
            product=p.CONSOLE, paused=True
        ).exists()


class TestAnonymousAndMembers:
    @pytest.mark.parametrize("name,kwargs", READS)
    def test_anonymous_cannot_read(self, name, kwargs):
        response = APIClient().get(reverse(name, kwargs=kwargs))
        assert response.status_code == 401, response.status_code

    @pytest.mark.parametrize("method,name,body", CHANGES)
    def test_anonymous_cannot_change(self, method, name, body):
        response = getattr(APIClient(), method)(_url(name), body, format="json")
        assert response.status_code == 401, response.status_code
        assert not RolloutAuditEvent.objects.exists()

    @pytest.mark.parametrize("name,kwargs", READS)
    def test_a_plain_member_cannot_read(self, tenants, name, kwargs):
        response = client_for(tenants.member_b).get(reverse(name, kwargs=kwargs))
        assert response.status_code == 403, response.data

    @pytest.mark.parametrize("method,name,body", CHANGES)
    def test_a_plain_member_cannot_change(self, tenants, method, name, body):
        response = getattr(client_for(tenants.member_b), method)(
            _url(name), body, format="json"
        )
        assert response.status_code == 403, response.data
        assert not RolloutAuditEvent.objects.exists()
