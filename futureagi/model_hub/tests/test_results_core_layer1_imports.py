"""The results and runs engine's leaf modules import on their own.

These modules are shared by the experiment results and run routes. Each one
must import with only the models and helpers already on this branch: anything
that would close an import cycle is imported inside the function that needs it.
"""

import importlib
from decimal import Decimal

import pytest

LAYER_1_MODULES = (
    "evaluations.run_settings",
    "model_hub.serializers.experiment_run_traces",
    "model_hub.serializers.results_runs",
    "model_hub.services.dataset_audit_writes",
    "model_hub.services.dataset_failed_filters",
    "model_hub.services.dataset_quick_tests",
    "model_hub.services.dataset_version_service",
    "model_hub.services.eval_version_actions",
    "model_hub.services.eval_version_definition",
    "model_hub.services.experiment_analysis",
    "model_hub.services.experiment_defaults",
    "model_hub.services.experiment_output_diff",
    "model_hub.services.experiment_run_traces",
    "model_hub.services.experiment_spend_cap",
    "model_hub.services.experiment_split_scope",
    "model_hub.services.experiment_target_admission",
    "model_hub.services.http_experiment_source",
    "model_hub.services.model_route",
    "model_hub.services.rescore_preview",
    "model_hub.services.results_filter_expression",
    "model_hub.services.results_group_values",
    "model_hub.services.results_root_causes",
    "model_hub.services.row_failures",
    "model_hub.services.run_metadata_public",
    "model_hub.services.voice_experiment_source",
    "model_hub.utils.json_parser",
    "model_hub.utils.snapshot_scope",
    "tfc.utils.outbound_destination",
)


@pytest.mark.parametrize("module", LAYER_1_MODULES)
def test_layer_1_module_imports(module):
    assert importlib.import_module(module).__name__ == module


def test_model_not_in_catalog_is_an_unavailable_model_error():
    import pickle

    from agentic_eval.core_evals.run_prompt.litellm_models import (
        ModelNotInCatalog,
        UnavailableModelError,
    )

    error = ModelNotInCatalog("retired-model")
    assert isinstance(error, UnavailableModelError)
    assert error.model_name == "retired-model"
    assert "retired-model" in str(error)
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is ModelNotInCatalog
    assert copy.model_name == "retired-model"


def test_spend_cap_refuses_invalid_caps():
    from model_hub.services.experiment_spend_cap import parse_spend_cap_usd

    assert parse_spend_cap_usd("1.50") == Decimal("1.50")
    for bad in (0, -1, True, "abc", float("nan"), float("inf")):
        with pytest.raises(ValueError):
            parse_spend_cap_usd(bad)


def test_dataset_audit_writer_actions_exist():
    from accounts.models.audit_log import AuditAction

    assert AuditAction.DATASET_VERSION_SAVED == "dataset.version_saved"
    assert AuditAction.DATASET_LABEL_MOVED == "dataset.label_moved"


def _manager(model_name="gpt-4o"):
    from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager

    return LiteLLMModelManager(model_name)


def test_stored_credential_lookup_found_returns_the_credential(monkeypatch):
    manager = _manager()

    def fake_get_api_key(organization_id, workspace_id=None, provider=None):
        manager.credential_provider = "openai"
        return "stored-value"

    monkeypatch.setattr(manager, "get_api_key", fake_get_api_key)
    lookup = manager.stored_credential_lookup("org", "ws")
    assert (lookup.found, lookup.value, lookup.provider, lookup.workspace_id) == (
        True,
        "stored-value",
        "openai",
        "ws",
    )
    assert "stored-value" not in repr(lookup)


def test_stored_credential_lookup_missing_key_is_not_found(monkeypatch):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )

    manager = _manager()

    def missing(organization_id, workspace_id=None, provider=None):
        raise MissingProviderKeyError("anthropic")

    monkeypatch.setattr(manager, "get_api_key", missing)
    monkeypatch.setattr(
        manager, "_resolve_default_workspace_id", lambda organization_id: "default-ws"
    )
    lookup = manager.stored_credential_lookup("org")
    assert (lookup.found, lookup.value, lookup.provider, lookup.workspace_id) == (
        False,
        None,
        "anthropic",
        "default-ws",
    )


def test_stored_credential_lookup_still_raises_unusable_credentials(monkeypatch):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidProviderKeyError,
    )

    manager = _manager()

    def invalid(organization_id, workspace_id=None, provider=None):
        raise InvalidProviderKeyError("openai", "The saved key is blank.")

    monkeypatch.setattr(manager, "get_api_key", invalid)
    with pytest.raises(InvalidProviderKeyError):
        manager.stored_credential_lookup("org", "ws")


def test_model_mode_reads_the_catalog_mode():
    manager = _manager()
    manager.models = [
        {"model_name": "gpt-4o", "mode": "chat"},
        {"model_name": "tts-1", "mode": "audio_speech"},
    ]
    assert manager.model_mode() == "chat"
    assert manager.model_mode("tts-1") == "audio_speech"
    assert manager.model_mode("unknown") is None
