"""Recording preferences and immutable per-run start-from provenance."""

from model_hub.models.experiments import ExperimentsTable
from model_hub.services.run_metadata_public import RUN_WRITE_METADATA_KEY
from model_hub.utils.workspace_scope import scoped_dataset_queryset

RECORDING_FIELDS = frozenset({"record", "start_from_experiment_id"})
QUICK_TEST_REFUSED = (
    "A quick test stays off the leaderboard. "
    "Run the change on the dataset to record it."
)


def recording_settings(data):
    policy = {key: data[key] for key in RECORDING_FIELDS if key in data}
    if policy.get("start_from_experiment_id") is not None:
        policy["start_from_experiment_id"] = str(policy["start_from_experiment_id"])
    return policy


def recording_preferences(experiment):
    """Read private preferences, falling back to legacy execution-policy fields.

    Never rewrite the legacy policy: active bindings may pin its entire hash.
    New preferences override those values without changing execution identity.
    """
    if experiment is None:
        return {}
    legacy = recording_settings(experiment.run_policy or {})
    metadata = experiment.run_metadata or {}
    envelope = metadata.get(RUN_WRITE_METADATA_KEY, {})
    return {**legacy, **recording_settings(envelope.get("recording", {}))}


def recording_metadata(metadata, preferences):
    """Use the existing reserved namespace, protected from public metadata edits."""
    metadata = dict(metadata or {})
    settings = recording_settings(preferences)
    # Omitted preferences neither create nor clear private recording state.
    if not settings:
        return metadata
    envelope = dict(metadata.get(RUN_WRITE_METADATA_KEY, {}))
    envelope["recording"] = settings
    return {**metadata, RUN_WRITE_METADATA_KEY: envelope}


def source_available(request, dataset, source_id, *, experiment_id=None):
    if source_id is None:
        return True
    if str(source_id) == str(experiment_id):
        return False
    return ExperimentsTable.no_workspace_objects.filter(
        pk=source_id,
        dataset=dataset,
        deleted=False,
        dataset__in=scoped_dataset_queryset(request),
    ).exists()


def recording_snapshot(experiment):
    policy = recording_preferences(experiment)
    return {
        "recorded": policy.get("record") is not False,
        "start_from_experiment_id": policy.get("start_from_experiment_id"),
    }


def recording_state(run):
    metadata = run.metadata if isinstance(run.metadata, dict) else {}
    envelope = metadata.get(RUN_WRITE_METADATA_KEY, {})
    state = envelope.get("recording", {}) if isinstance(envelope, dict) else {}
    state = state if isinstance(state, dict) else {}
    return {
        "recorded": state.get("recorded") is not False,
        "expires_at": None,
        "start_from_experiment_id": state.get("start_from_experiment_id"),
    }
