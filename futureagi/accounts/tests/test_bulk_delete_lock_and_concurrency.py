import threading
import uuid
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, connections
from django.test.utils import CaptureQueriesContext

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.views import signup as signup_views
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _make_org_user(
    org: Organization, email: str, level: int, *, pk: uuid.UUID | None = None
) -> User:
    org_role = Level.to_org_string(level)
    kwargs: dict[str, object] = {
        "email": email,
        "name": email.split("@")[0],
        "organization": org,
        "organization_role": org_role,
        "is_active": True,
    }
    if pk is not None:
        kwargs["pk"] = pk
    user = User.objects.create(**kwargs)
    OrganizationMembership.no_workspace_objects.create(
        organization=org,
        user=user,
        role=org_role,
        level=level,
        is_active=True,
    )
    return user


@pytest.mark.parametrize("actor_first", [True, False])
def test_delete_organization_user_locks_actor_with_for_no_key_update(actor_first):
    """Actor row lock uses FOR NO KEY UPDATE while target uses FOR UPDATE in pk order."""
    org = Organization.objects.create(name=f"Lock Mode Org {actor_first}")
    low_pk = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high_pk = uuid.UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
    actor_pk, target_pk = (low_pk, high_pk) if actor_first else (high_pk, low_pk)

    actor = _make_org_user(
        org, f"owner-{actor_first}@example.com", Level.OWNER, pk=actor_pk
    )
    target = _make_org_user(
        org, f"member-{actor_first}@example.com", Level.MEMBER, pk=target_pk
    )

    with (
        patch.object(signup_views, "clear_user_redis_cache"),
        CaptureQueriesContext(connection) as queries,
    ):
        error, _ = signup_views._delete_organization_user(
            str(actor.pk), str(target.pk), org
        )

    assert error is None
    assert not User.objects.filter(pk=target.pk).exists()
    assert User.objects.filter(pk=actor.pk).exists()

    user_table = User._meta.db_table
    lock_queries = [
        q["sql"]
        for q in queries
        if f'"{user_table}"' in q["sql"] and "FOR " in q["sql"] and "UPDATE" in q["sql"]
    ]
    assert len(lock_queries) >= 2
    first_sql, second_sql = lock_queries[0], lock_queries[1]
    if actor_first:
        assert "FOR NO KEY UPDATE" in first_sql
        assert "FOR UPDATE" in second_sql and "FOR NO KEY UPDATE" not in second_sql
    else:
        assert "FOR UPDATE" in first_sql and "FOR NO KEY UPDATE" not in first_sql
        assert "FOR NO KEY UPDATE" in second_sql


@pytest.mark.django_db(transaction=True)
def test_concurrent_mutual_owner_delete_allows_one_and_refuses_other():
    """Two concurrent mutual deletes serialize: one succeeds and the other is refused with no partial delete."""
    org = Organization.objects.create(name="Concurrent Mutual Owner Delete Org")
    low_pk = uuid.UUID("10000000-0000-4000-8000-000000000001")
    high_pk = uuid.UUID("20000000-0000-4000-8000-000000000002")
    owner_a = _make_org_user(org, "owner-a-race@example.com", Level.OWNER, pk=low_pk)
    owner_b = _make_org_user(org, "owner-b-race@example.com", Level.OWNER, pk=high_pk)

    barrier = threading.Barrier(2)
    results: dict[str, tuple[str | None, list[dict[str, str]]]] = {}
    errors: list[BaseException] = []

    def worker(name: str, actor_id: str, target_id: str) -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            results[name] = signup_views._delete_organization_user(
                actor_id, target_id, org
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)
        finally:
            connections.close_all()

    t1 = threading.Thread(
        target=worker, args=("a_deletes_b", str(owner_a.pk), str(owner_b.pk))
    )
    t2 = threading.Thread(
        target=worker, args=("b_deletes_a", str(owner_b.pk), str(owner_a.pk))
    )
    with patch.object(signup_views, "clear_user_redis_cache"):
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert len(results) == 2

    outcome_errors = [err for err, _ in results.values()]
    assert outcome_errors.count(None) == 1
    assert sum(1 for err in outcome_errors if err is not None) == 1

    remaining_users = list(User.objects.filter(pk__in=[owner_a.pk, owner_b.pk]))
    assert len(remaining_users) == 1
    survivor = remaining_users[0]
    assert OrganizationMembership.no_workspace_objects.filter(
        organization=org,
        user=survivor,
        is_active=True,
        deleted=False,
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_mutual_admin_delete_refuses_both_without_deadlock():
    """Two peer Admins racing to delete each other are both refused cleanly with no partial delete."""
    org = Organization.objects.create(name="Concurrent Mutual Admin Delete Org")
    low_pk = uuid.UUID("30000000-0000-4000-8000-000000000001")
    high_pk = uuid.UUID("40000000-0000-4000-8000-000000000002")
    admin_a = _make_org_user(org, "admin-a-race@example.com", Level.ADMIN, pk=low_pk)
    admin_b = _make_org_user(org, "admin-b-race@example.com", Level.ADMIN, pk=high_pk)

    barrier = threading.Barrier(2)
    results: dict[str, tuple[str | None, list[dict[str, str]]]] = {}
    errors: list[BaseException] = []

    def worker(name: str, actor_id: str, target_id: str) -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            results[name] = signup_views._delete_organization_user(
                actor_id, target_id, org
            )
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)
        finally:
            connections.close_all()

    t1 = threading.Thread(
        target=worker, args=("a_deletes_b", str(admin_a.pk), str(admin_b.pk))
    )
    t2 = threading.Thread(
        target=worker, args=("b_deletes_a", str(admin_b.pk), str(admin_a.pk))
    )
    with patch.object(signup_views, "clear_user_redis_cache"):
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert len(results) == 2
    assert all(err is not None for err, _ in results.values())
    assert User.objects.filter(pk__in=[admin_a.pk, admin_b.pk]).count() == 2
    assert (
        OrganizationMembership.no_workspace_objects.filter(
            organization=org,
            user_id__in=[admin_a.pk, admin_b.pk],
            is_active=True,
            deleted=False,
        ).count()
        == 2
    )
