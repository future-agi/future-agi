"""HTTP contracts for reviewed Upload plans: preview, review again, publish one item.

Responses carry paths, hashes and sizes, never retained file text.
"""

from rest_framework import serializers as s

from model_hub.serializers import skills_hub as legacy
from model_hub.serializers import skills_hub_v11 as v11
from model_hub.serializers import skills_hub_v12 as v12
from model_hub.serializers.skills_workflows import IntakeFile, IntakeFinding
from model_hub.services.skills_hub import limits


class UploadRename(v12.ContextSerializer):
    def get_fields(self):
        return {**super().get_fields(), "from": s.CharField(), "to": s.CharField()}


class UploadItem(v12.ContextSerializer):
    key = s.CharField()
    root = s.CharField(allow_blank=True)  # type: ignore[assignment]
    name = s.CharField()
    filename = s.CharField()
    upload_source = s.CharField()
    file_count = v11.Integer(min_value=0)
    total_bytes = v11.Integer(min_value=0)
    files = IntakeFile(many=True)
    digest = v12.Digest()
    status = s.ChoiceField(choices=["new", "changed", "unchanged", "invalid"])
    destination_id = s.UUIDField(allow_null=True)
    destination_name = s.CharField(allow_null=True)
    expected_head_version = v11.Integer(allow_null=True)
    expected_head_digest = v12.Digest(allow_null=True)
    checks = legacy.ChecksResult()
    blockers = IntakeFinding(many=True)
    rename = UploadRename(required=False)
    parent_plan_id = s.UUIDField(required=False)


class UploadInventory(v12.ContextSerializer):
    items = UploadItem(many=True)
    rejected = IntakeFinding(many=True)
    skipped = s.ListField(child=s.CharField())


class UploadPlan(v12.ContextSerializer):
    id = s.UUIDField()
    fingerprint = v12.Digest()
    inventory = UploadInventory()
    expires_at = s.DateTimeField()


class UploadPublishInput(v12.ContextSerializer):
    item_key = s.CharField(max_length=255)
    expected_fingerprint = v12.Digest()
    expected_head_version = v11.Integer(min_value=1, allow_null=True)
    expected_head_digest = v12.Digest(allow_null=True)
    expected_digest = v12.Digest()
    acknowledge_warnings = s.BooleanField(default=False)
    labels = s.ListField(
        child=s.RegexField(limits.LABEL_RE), max_length=limits.MAX_LABELS, default=list
    )
    expected_release_revision = v11.Integer(min_value=0, required=False)


class UploadPublishResult(v12.ContextSerializer):
    item_key = s.CharField()
    status = s.ChoiceField(choices=["created", "updated", "unchanged"])
    resource_id = s.UUIDField()
    name = s.CharField()
    version = v11.Integer(min_value=1)
    version_id = s.UUIDField()
    digest = v12.Digest()
    labels_moved = s.ListField(child=s.CharField())


class UploadReviseItem(v12.ContextSerializer):
    item_key = s.CharField(max_length=255)
    # Checked by the service so a bad name is invalid_name, not a generic error.
    name = s.CharField(required=False, max_length=255, trim_whitespace=False)


class UploadReviseInput(v12.ContextSerializer):
    expected_fingerprint = v12.Digest()
    items: s.ListSerializer = s.ListSerializer(
        child=UploadReviseItem(), min_length=1, max_length=limits.MAX_IMPORT_SKILLS
    )
