"""The service-state entries of GET /api/capabilities/: huggingface_import
says whether this install can import the datasets package, custom_code_evals
follows the deployment's custom code pause, observe_exports whether its file
storage can keep an export private. None is a license grant."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.test import override_settings
from rest_framework.test import APIRequestFactory

from tfc.capabilities import views
from tfc.capabilities.contracts import CapabilitiesResponseSerializer
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation, LicenseState
from tfc.utils import lazy_extras


@pytest.fixture
def oss_view(monkeypatch):
    monkeypatch.setattr(views, "FEATURE_REGISTRY", {})
    monkeypatch.setattr(views.CapabilitiesView, "_rollout_admissions", lambda *args: {})
    monkeypatch.setattr(
        views.service, "get_deployment_flavor", lambda: DeploymentFlavor.OSS
    )
    monkeypatch.setattr(
        views.service, "get_deployment_location", lambda: DeploymentLocation.SELF_HOSTED
    )
    monkeypatch.setattr(
        views.CapabilitiesView, "_get_license_state", lambda self: LicenseState.MISSING
    )


def _get():
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)
    return views.CapabilitiesView().get(request)


@pytest.mark.parametrize("available", [True, False])
def test_huggingface_import_capability_matches_package_import(
    oss_view, monkeypatch, available
):
    load = Mock(return_value=SimpleNamespace())
    if not available:
        load.side_effect = ImportError("datasets is unavailable")
    monkeypatch.setattr(lazy_extras, "load_extra", load)

    response = _get()

    assert response.status_code == 200
    feature = response.data["features"]["huggingface_import"]
    assert feature["kind"] == "service"
    assert feature["display_name"] == "Hugging Face import"
    assert feature["allowed"] is available
    assert feature["reason_code"] == (None if available else "SERVICE_UNAVAILABLE")
    assert feature["requires_network"] is True
    assert feature["oss_baseline"] is True
    if available:
        assert "reason" not in feature
    else:
        assert feature["reason"] == (
            "This install lacks the datasets package needed for Hugging Face import."
        )
    load.assert_called_once_with("datasets", "ml")
    assert response["Cache-Control"] == "private, no-store"


@override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=11)
def test_service_entries_keep_existing_fields_and_advertise_nothing_unbuilt(oss_view):
    response = _get()

    data = response.data
    assert CapabilitiesResponseSerializer(data=data).is_valid()
    assert data["run_limits"] == {"max_executions_per_run": 11}
    assert "metrics_enabled" in data
    assert "coding_agent_attempts_enabled" in data
    assert "voice_provider_import_enabled" in data
    # A request with no workspace can run nothing, and says so.
    report = data["experiment_run_sources"]
    assert report["workspace_id"] is None
    assert not any(source["available"] for source in report["sources"].values())


@pytest.mark.parametrize("stars", [True, False])
def test_dataset_stars_and_metadata_are_reported_as_the_server_keeps_them(
    oss_view, stars
):
    with override_settings(DSX_DATASET_STARS_ENABLED=stars):
        response = _get()

    assert CapabilitiesResponseSerializer(data=response.data).is_valid()
    features = response.data["features"]
    # The star route answers 404 while its switch is off.
    assert features["dataset_stars"]["allowed"] is stars
    assert features["dataset_stars"]["reason_code"] == (
        None if stars else "SERVICE_UNAVAILABLE"
    )
    assert features["dataset_metadata"]["allowed"] is True
    for feature in ("dataset_stars", "dataset_metadata"):
        assert features[feature]["kind"] == "service"


def test_dataset_stars_are_on_unless_turned_off(oss_view):
    assert _get().data["features"]["dataset_stars"]["allowed"] is True


@pytest.mark.parametrize("paused", [False, True])
def test_custom_code_evals_capability_follows_the_pause(oss_view, monkeypatch, paused):
    monkeypatch.setattr(views, "custom_code_paused", lambda: paused)

    response = _get()

    assert response.status_code == 200
    assert CapabilitiesResponseSerializer(data=response.data).is_valid()
    feature = response.data["features"]["custom_code_evals"]
    assert feature["kind"] == "service"
    assert feature["display_name"] == "Custom code evaluations"
    assert feature["allowed"] is not paused
    assert feature["reason_code"] == ("SERVICE_UNAVAILABLE" if paused else None)
    assert feature["requires_network"] is False
    assert feature["oss_baseline"] is True
    if paused:
        assert feature["reason"] == (
            "Custom code evaluations are temporarily unavailable on Future AGI Cloud."
        )
    else:
        assert "reason" not in feature


@pytest.mark.parametrize("paused", [False, True])
def test_custom_code_evals_capability_reads_the_deployment_setting(oss_view, paused):
    with override_settings(CUSTOM_CODE_EVALS_PAUSED=paused):
        response = _get()

    assert response.data["features"]["custom_code_evals"]["allowed"] is not paused


@pytest.mark.parametrize(
    ("backend", "private_bucket", "available"),
    [
        ("s3", "", True),
        ("minio", "", True),
        ("gcs", "content-private", True),
        ("gcs", "", False),
        ("gcs", "content", False),
    ],
)
def test_observe_exports_capability_follows_the_file_storage(
    oss_view, backend, private_bucket, available
):
    with override_settings(
        STORAGE_BACKEND=backend,
        UPLOAD_BUCKET_NAME="content",
        PRIVATE_STORAGE_BUCKET=private_bucket,
        # Shares the public upload bucket: never enough for an export.
        ALLOW_INSECURE_GCS_SINGLE_BUCKET=True,
    ):
        response = _get()

    assert response.status_code == 200
    assert CapabilitiesResponseSerializer(data=response.data).is_valid()
    feature = response.data["features"]["observe_exports"]
    assert feature["kind"] == "service"
    assert feature["display_name"] == "Observe exports"
    assert feature["allowed"] is available
    assert feature["reason_code"] == (None if available else "SERVICE_UNAVAILABLE")
    assert feature["requires_network"] is False
    assert feature["oss_baseline"] is True
    if available:
        assert "reason" not in feature
    else:
        assert feature["reason"] == (
            "This installation cannot store private export files. Exports need a "
            "private storage bucket (PRIVATE_STORAGE_BUCKET) that is separate from "
            "the upload bucket."
        )


def test_feature_serializer_rejects_unknown_kind():
    entry = {
        "kind": "license",
        "display_name": "x",
        "allowed": True,
        "reason_code": None,
        "requires_network": False,
        "oss_baseline": True,
    }
    from tfc.capabilities.contracts import CapabilityFeatureSerializer

    assert not CapabilityFeatureSerializer(data=entry).is_valid()
    entry.pop("kind")
    assert CapabilityFeatureSerializer(data=entry).is_valid()


def test_custom_code_pause_refusal_is_a_setup_error_with_its_code():
    from agentic_eval.core_evals.fi_utils.custom_code_pause import PAUSED_MESSAGE
    from agentic_eval.core_evals.fi_utils.exceptions import (
        CodeEvalSetupError,
        CustomCodeEvalPausedError,
    )

    error = CustomCodeEvalPausedError(PAUSED_MESSAGE)

    assert isinstance(error, CodeEvalSetupError)
    assert error.error_code == "CUSTOM_CODE_EVALS_PAUSED"
    assert str(error) == PAUSED_MESSAGE
