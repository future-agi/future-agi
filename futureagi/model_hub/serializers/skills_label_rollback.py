"""Wire contracts for rolling a skill label back to its previous version.

Kept apart from serializers.skills_hub: the release packet serializers import
that module, so it cannot import them back.
"""

from __future__ import annotations

from rest_framework import serializers as s

from model_hub.serializers import skills_hub_r3 as r3
from model_hub.serializers import skills_hub_v12 as ctx
from model_hub.serializers.skills_hub import HubSerializer, LabelConsequence, LabelOut
from model_hub.serializers.skills_release_requests import RequestReceipt


class LabelRollbackQuery(HubSerializer):
    event_id = s.UUIDField()


class LabelRollbackRequest(HubSerializer):
    event_id = s.UUIDField()
    expected_version = s.IntegerField(min_value=1)
    expected_release_revision = s.IntegerField(min_value=0)
    expected_digest = s.RegexField(r"^sha256:[0-9a-f]{64}$")
    # Kept on the label move. A protected rollback is a release request, which
    # has no note: a non-empty note there is rejected with 400.
    note = s.CharField(max_length=500, allow_blank=True, default="")
    # Only for a protected label: the exact packet the preview returned, its
    # fingerprint and the reviewers. The Idempotency-Key header is required then.
    packet = r3.ReleasePacket(required=False)
    expected_fingerprint = ctx.Digest(required=False)
    recipient_ids = s.ListField(
        child=s.UUIDField(), min_length=1, max_length=20, required=False
    )


class LabelRollbackVersion(HubSerializer):
    class Meta:
        ref_name = None

    version = s.IntegerField()
    version_id = s.UUIDField()
    digest = s.CharField()


class LabelRollbackRelease(HubSerializer):
    class Meta:
        ref_name = None

    packet = r3.ReleasePacket()
    fingerprint = ctx.Digest()


class LabelRollbackPreview(HubSerializer):
    event_id = s.UUIDField()
    label = s.CharField()  # type: ignore[assignment]
    is_protected = s.BooleanField()
    path = s.ChoiceField(choices=["label_move", "release_request"])
    expected_version = s.IntegerField()
    release_revision = s.IntegerField()
    consequence = LabelConsequence(allow_null=True)
    can_rollback = s.BooleanField()
    reason = s.CharField(allow_null=True)
    release = LabelRollbackRelease(allow_null=True)

    def get_fields(self):
        # "from" is a Python keyword; bind both sides here, as CompareResult does.
        return {
            **super().get_fields(),
            "from": LabelRollbackVersion(),
            "to": LabelRollbackVersion(),
        }


class LabelRollbackResult(HubSerializer):
    path = s.ChoiceField(choices=["label_move", "release_request"])
    # Omitted on an exact replay: the label may have moved on since.
    label = LabelOut(required=False)  # type: ignore[assignment]
    event_id = s.UUIDField(required=False)
    request = RequestReceipt(required=False)


class LabelRollbackReceipt(HubSerializer):
    """What one keyed rollback send recorded, read by the principal that sent it."""

    path = s.ChoiceField(choices=["label_move", "release_request"])
    operation_key = s.UUIDField()
    rolled_back_event_id = s.UUIDField()
    # The label move the rollback wrote (direct path only).
    event_id = s.UUIDField(required=False)
    # The release request it created, with its live status (review path only).
    request = RequestReceipt(required=False)
    recipient_ids = s.ListField(child=s.UUIDField(), required=False)
