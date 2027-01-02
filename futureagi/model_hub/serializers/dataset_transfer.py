"""Strict public contracts for copying a dataset into another workspace.

Moving a dataset in place is not supported because cross-workspace re-homing
cannot preserve concurrent workspace-scoped dependencies safely; only ``copy``
is advertised and accepted.
"""

from rest_framework import serializers

from model_hub.serializers.develop_dataset_contracts import _StrictSerializer

TRANSFER_MODES = ("copy",)


class DatasetTransferRequestSerializer(_StrictSerializer):
    to_workspace_id = serializers.UUIDField()
    mode = serializers.ChoiceField(
        choices=TRANSFER_MODES,
        help_text="Transfer mode. Only 'copy' is supported; in-place move is not supported.",
    )
    new_dataset_name = serializers.CharField(
        required=False, max_length=2000, trim_whitespace=True
    )
    dry_run = serializers.BooleanField(required=False, default=False)


class DatasetTransferWorkspaceSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class DatasetTransferPlanSerializer(serializers.Serializer):
    rows = serializers.IntegerField()
    columns = serializers.IntegerField()
    columns_left_out = serializers.IntegerField()
    leaves_folder = serializers.BooleanField()
    versions_left_out = serializers.IntegerField(
        help_text="Number of immutable dataset versions kept on the source dataset and not migrated by copy."
    )
    experiments_left_out = serializers.IntegerField(
        help_text="Number of classic experiments kept on the source dataset and not migrated by copy."
    )
    runs_left_out = serializers.IntegerField(
        help_text="Number of experiment runs kept on the source dataset and not migrated by copy."
    )
    not_migrated = serializers.ListField(
        child=serializers.CharField(),
        help_text="Dataset history and run dependency categories that remain on the source dataset and are not migrated by copy.",
    )


class DatasetTransferResultSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=TRANSFER_MODES)
    dry_run = serializers.BooleanField()
    source_dataset_id = serializers.UUIDField()
    dataset_id = serializers.UUIDField(allow_null=True)
    dataset_name = serializers.CharField()
    from_workspace = DatasetTransferWorkspaceSerializer(allow_null=True)
    to_workspace = DatasetTransferWorkspaceSerializer()
    plan = DatasetTransferPlanSerializer()


class DatasetTransferResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetTransferResultSerializer()
