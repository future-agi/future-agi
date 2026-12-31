"""What long work writes into a dataset that people organize meanwhile."""

from django.db import transaction

from model_hub.models.develop_dataset import Dataset


def save_from_job(dataset_id, settings=None, *, touch=True, **columns):
    """Merge ``settings`` into the stored dataset and write only ``columns``.

    A file import or a generation reads the dataset minutes or hours before it
    writes. Its copy never goes back whole: that would undo the name, folder,
    metadata and agents saved since. Returns the stored dataset, or None when it
    was deleted; long work never brings a dataset back. Without ``touch`` the
    dataset does not count as updated.
    """
    with transaction.atomic():
        dataset = (
            Dataset.no_workspace_objects.select_for_update(of=("self",), no_key=True)
            .filter(pk=dataset_id)
            .first()
        )
        if dataset is None:
            return None
        if settings:
            stored = dataset.dataset_config
            columns["dataset_config"] = {
                **(stored if isinstance(stored, dict) else {}),
                **settings,
            }
        for column, value in columns.items():
            setattr(dataset, column, value)
        dataset.save(update_fields=[*columns, *(["updated_at"] if touch else [])])
    return dataset
