"""An Agent harness variant: its recipe is kept with the experiment.

The harness runs in the user's own environment, so Future AGI never executes
it. The variant is one experiment dataset table row whose saved config says
``target_type: harness``. Its results arrive through an external run created
with this experiment's id (``POST experiment-runs/`` then
``experiment-runs/{run_id}/results/``), which scopes and scores them.
"""

from copy import deepcopy

HARNESS_KEYS = ("target_type", "harness_config", "variable_mapping", "r4")


def persist_harness_source(experiment, data, *, order=0):
    """Save a validated harness entry as a variant of `experiment`."""
    from django.db import transaction

    from model_hub.models.experiments import ExperimentDatasetTable

    stored = {key: deepcopy(data[key]) for key in HARNESS_KEYS if key in data}
    stored["order"] = order
    with transaction.atomic():
        source = ExperimentDatasetTable.objects.create(
            name=data.get("name")
            or stored["harness_config"].get("name")
            or "Agent harness",
            experiment=experiment,
            legacy_prompt_config=stored,
        )
        experiment.experiments_datasets.add(source)
    return source


def public_harness_source(source):
    config = source.legacy_prompt_config or {}
    return {
        "id": str(source.pk),
        "name": source.name,
        "target_type": "harness",
        "harness_config": deepcopy(config.get("harness_config", {})),
        "variable_mapping": deepcopy(config.get("variable_mapping", {})),
        "order": config.get("order", 0),
    }
