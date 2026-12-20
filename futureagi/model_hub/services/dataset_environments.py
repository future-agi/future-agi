from django.utils import timezone
from rest_framework.exceptions import ValidationError

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionTag

ENVIRONMENTS = {"production", "staging"}


def is_environment(dataset, name):
    return name in ENVIRONMENTS or name in (
        (dataset.dataset_config or {}).get("environment_labels", [])
    )


def assign_tag(dataset, version, name, note, actor):
    from model_hub.serializers.dataset_versions import dataset_version_order

    if name is None:
        version.tags.all().delete()
        return None
    tag = DatasetVersionTag.objects.filter(dataset=dataset, name=name).first()
    if tag and tag.version_id == version.id:
        return None
    environment = is_environment(dataset, name)
    note = (note or "").strip()
    if environment and not note:
        raise ValidationError("Add a note to move an environment")
    moved_from = tag.version_id if tag else None
    numbers = dict(
        DatasetVersion.all_objects.filter(  # type: ignore[misc]
            dataset=dataset,
            id__in=[version.id, moved_from],
        )
        .annotate(**dataset_version_order())
        .values_list("id", "number")
    )
    DatasetVersionTag.objects.update_or_create(
        dataset=dataset,
        name=name,
        defaults={
            "version": version,
            "note": note,
            "created_by": actor,
        },
    )
    config = dict(dataset.dataset_config or {})
    config["label_moves"] = [
        *config.get("label_moves", []),
        {
            "label": name,
            "kind": "environment" if environment else "tag",
            "from": numbers.get(moved_from),
            "to": numbers[version.id],
            "note": note or None,
            "actor": actor.name or "Member",
            "at": timezone.now().isoformat(),
        },
    ]
    dataset.dataset_config = config
    dataset.save(update_fields=["dataset_config", "updated_at"])
    version.dataset = dataset
    return moved_from
