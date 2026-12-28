"""Tests for OME-1590, OME-1603, OME-1660, and OME-2052 retention enforcement & self-host guards."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError

from ee.usage.services import retention_policy as rp


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off: test_retention_counts_before_it_deletes."""
    settings.RETENTION_DELETES_DATA = True


def test_stricter_of_org_policy_and_privacy_request_log_days_wins():
    assert rp.effective_gateway_log_retention_days(180, 30) == 30
    assert rp.effective_gateway_log_retention_days(90, 365) == 90
    assert rp.effective_gateway_log_retention_days(90, None) == 90
    assert rp.effective_gateway_log_retention_days(None, 45) == 45
    assert rp.effective_gateway_log_retention_days(None, None) is None


def test_paid_org_retention_never_falls_to_14_days():
    assert rp.effective_paid_org_retention_floor("developer", None) == 14
    assert rp.effective_paid_org_retention_floor("team", None) == 30
    assert rp.effective_paid_org_retention_floor("team", 14) == 30
    assert rp.effective_paid_org_retention_floor("business", 14) == 90
    assert rp.effective_paid_org_retention_floor("enterprise", 30) == 90
    assert rp.effective_paid_org_retention_floor("business", 180) == 180


def test_single_retention_confirmation_field():
    assert rp.normalize_retention_confirmation({"confirm_shorten": True}) is True
    assert (
        rp.normalize_retention_confirmation({"confirm_shorten": False, "confirm": True})
        is False
    )
    assert rp.normalize_retention_confirmation({"confirm": True}) is True
    assert rp.normalize_retention_confirmation({}) is False


def test_scrub_expired_recording_urls_deletes_audio_and_clears_fields():
    deleted = []
    saved = []

    class _FakeCall:
        def __init__(self, cid, rec, stereo=""):
            self.id = cid
            self.recording_url = rec
            self.stereo_recording_url = stereo

        def save(self, update_fields=None):
            saved.append((self.id, tuple(update_fields or ())))

    c1 = _FakeCall("c1", "s3://bucket/r1.wav", "s3://bucket/r1-stereo.wav")
    c2 = _FakeCall("c2", "", "")
    summary = rp.scrub_expired_recording_urls([c1, c2], delete_object_fn=deleted.append)
    assert summary == {"scrubbed_rows": 1, "deleted_objects": 2}
    assert deleted == ["s3://bucket/r1.wav", "s3://bucket/r1-stereo.wav"]
    assert c1.recording_url == ""
    assert c1.stereo_recording_url == ""
    assert saved == [("c1", ("recording_url", "stereo_recording_url"))]


def test_unstubbed_retention_deletion_worker_probe_and_admin_guard(monkeypatch):
    # Real UNSTUBBED probe on OSS/self-hosted checkout where ee.cloud is absent (OME-1660).
    import sys

    import ee.usage.tasks as _usage_tasks

    # setitem/setattr first record what was there (or that nothing was), so the
    # OSS fallback module this probe imports is undone afterwards instead of
    # leaking into later tests that run the real Cloud retention alias.
    monkeypatch.setitem(sys.modules, "ee.usage.tasks.retention", None)
    monkeypatch.delitem(sys.modules, "ee.usage.tasks.retention")
    monkeypatch.setattr(_usage_tasks, "retention", None, raising=False)
    monkeypatch.delattr(_usage_tasks, "retention")
    monkeypatch.setitem(sys.modules, "ee.cloud.tasks.retention", None)
    # An earlier test in this process may have imported the cloud module: then
    # `from ee.cloud.tasks import retention` reads the package attribute and never
    # consults sys.modules, so hide that attribute too.
    _cloud_tasks = sys.modules.get("ee.cloud.tasks")
    if _cloud_tasks is not None:
        monkeypatch.delattr(_cloud_tasks, "retention", raising=False)
    assert rp._retention_deletion_worker_available() is False
    readonly = rp.get_retention_admin_readonly_fields(("created_at", "updated_at"))
    assert "retention_days" in readonly
    assert "pending_days" in readonly
    with pytest.raises(ValidationError, match="ee.cloud"):
        rp.assert_retention_deletion_worker_available()
