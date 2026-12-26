"""Column eligibility shared by authorized live reads and selection writes."""

from model_hub.models.choices import DatasetSourceChoices, SourceChoices
from model_hub.models.develop_dataset import Column


def readable_columns(dataset, columns=None):
    # The caller authorizes the dataset first; retain any additional request scope.
    if columns is None:
        columns = Column.objects.all()
    columns = columns.filter(dataset=dataset, deleted=False)
    if dataset.source != DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value:
        columns = columns.exclude(
            source__in=[
                SourceChoices.EXPERIMENT.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            ]
        )
    return columns
