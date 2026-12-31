"""Django admin pages of a usage summary, with and without the cloud worker."""

import uuid

import pytest
from django.test import Client
from django.utils import timezone

from accounts.models.user import User
from ee.usage.models.usage import UsageSummary


@pytest.mark.django_db
@pytest.mark.parametrize("cloud_worker", [False, True])
def test_usage_summary_pages_open(organization, monkeypatch, cloud_worker):
    monkeypatch.setattr(
        "ee.usage.services.retention_policy._retention_deletion_worker_available",
        lambda: cloud_worker,
    )
    summary = UsageSummary.objects.create(
        organization=organization,
        dimension="storage",
        period="2026-12",
        total_usage=1,
        last_flushed_at=timezone.now(),
    )
    client = Client()
    client.force_login(
        User.objects.create(
            email=f"root-{uuid.uuid4().hex[:8]}@futureagi.com",
            name="Root",
            organization=organization,
            is_staff=True,
            is_superuser=True,
        )
    )

    for page in ("", f"{summary.pk}/change/", "add/"):
        response = client.get(f"/admin/usage/usagesummary/{page}")
        assert response.status_code == 200, page
