import io
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from evaluations.engine.preprocessing import preprocess_inputs


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["dead_air_detection", "audio_signal_metrics"])
def test_audio_storage_uses_only_callers_organization(name, organization, monkeypatch):
    other = Organization.objects.create(name="Other")
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://localhost:9000")
    monkeypatch.setattr("tfc.utils.storage.UPLOAD_BUCKET_NAME", "uploads")
    root = "http://localhost:9000/uploads/"
    with patch("tfc.utils.storage.get_storage_client") as client:
        read = client.return_value.get_object
        read.side_effect = lambda *args: io.BytesIO(b"synthetic")
        for key in (
            f"tempcust/{other.id}/call.wav",
            f"call-recordings/{other.id}/call.wav",
        ):
            preprocess_inputs(
                name, {"input_audio": root + key, "organization_id": str(other.id)}
            )
            read.assert_not_called()
            for mapped in (
                {},
                {"organization_id": str(other.id)},
                {"_organization_id": str(other.id)},
            ):
                for value in (root + key, {"url": root + key}):
                    preprocess_inputs(
                        name,
                        {"input_audio": value, **mapped},
                        organization_id=organization.id,
                    )
                    read.assert_not_called()
        for key in (
            f"tempcust/{organization.id}/call.wav",
            f"call-recordings/{organization.id}/call.wav",
            "tempcust/55555555-5555-4555-8555-555555555555.wav",
            "call-recordings/provider-123/mono.wav",
        ):
            preprocess_inputs(
                name,
                {"input_audio": root + key, "organization_id": str(other.id)},
                organization_id=organization.id,
            )
            read.assert_called_once_with("uploads", key)
            read.reset_mock()
