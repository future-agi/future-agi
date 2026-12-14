"""TH-11282 inputs validate the same fields Swagger declares."""

import pytest

from simulate.views.harness_environment import HarnessEnvironmentViewSet
from simulate.views.harness_job import HarnessJobViewSet


@pytest.mark.parametrize(
    "view, action",
    [
        (HarnessJobViewSet, "bundle_upload"),
        (HarnessJobViewSet, "secret_file_upload"),
        (HarnessJobViewSet, "create"),
        (HarnessEnvironmentViewSet, "secret_compare"),
    ],
)
def test_mutations_have_runtime_input_and_response_contracts(view, action):
    contract = getattr(view, action)._swagger_auto_schema
    assert contract.get("runtime_request_validation") is True
    assert contract.get("runtime_response_validation") is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "route, data, format",
    [
        ("harness-jobs/bundles", {}, "multipart"),
        ("harness-jobs/secret-files", {"environment_name": "TOKEN"}, "multipart"),
        (
            "harness-environments/00000000-0000-0000-0000-000000000001/secrets/compare",
            {"values": {}},
            "json",
        ),
    ],
)
def test_upload_and_compare_reject_unknown_fields(
    organization, workspace, route, data, format
):
    from accounts.tests.test_rbac_regressions import _member_client

    response = _member_client(organization, workspace).post(
        f"/simulate/api/{route}/",
        {**data, "unexpected": "private-value"},
        format=format,
    )
    assert response.status_code == 400
    assert b"Unknown field" in response.content
    assert b"private-value" not in response.content


def test_compare_response_accepts_only_statuses():
    from simulate.serializers.harness_environment import (
        HarnessSecretCompareResponseSerializer,
    )

    response = HarnessSecretCompareResponseSerializer(
        data={"A": "new", "B": "unchanged", "C": "different"},
    )
    assert response.is_valid(), response.errors
    assert response.data == {"A": "new", "B": "unchanged", "C": "different"}
    assert not HarnessSecretCompareResponseSerializer(
        data={"A": "private-value"}
    ).is_valid()


@pytest.mark.parametrize(
    ("alias", "valid"),
    [
        ("TOKEN_FILE", True),
        ("GOOGLE_APPLICATION_CREDENTIALS_JSON", True),
        ("SIMULATOR_TOKEN", False),
        ("PATH", False),
        ("1TOKEN", False),
        ("TOKEN-FILE", False),
        ("", False),
    ],
)
def test_stored_file_and_request_share_credential_name_rules(alias, valid):
    from simulate.serializers.harness_environment import HarnessSecretCompareSerializer
    from simulate.services.harness_credentials import (
        decode_credential_file,
        encode_credential_file,
    )
    from simulate.services.hosted_harness import HostedHarnessError

    serializer = HarnessSecretCompareSerializer(data={"values": {alias: ""}})
    assert serializer.is_valid() is valid
    envelope = encode_credential_file(alias, b"\x00\xff")
    if valid:
        assert decode_credential_file(envelope) == (alias, b"\x00\xff")
    else:
        with pytest.raises(HostedHarnessError) as error:
            decode_credential_file(envelope)
        assert (error.value.code, error.value.status_code) == (
            "credential_file_invalid",
            422,
        )


def test_generated_upload_and_compare_contracts():
    import json
    from pathlib import Path

    schema = json.loads(
        (
            Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
        ).read_text()
    )
    for route in [
        "/simulate/api/harness-jobs/bundles/",
        "/simulate/api/harness-jobs/secret-files/",
        "/simulate/api/harness-environments/{id}/secrets/compare/",
    ]:
        operation = schema["paths"][route]["post"]
        assert operation["x-runtime-request-validation"] is True
        assert operation["x-runtime-response-validation"] is True
    upload = schema["paths"]["/simulate/api/harness-jobs/bundles/"]["post"]
    assert any(
        parameter["name"] == "file"
        and parameter["in"] == "formData"
        and parameter["type"] == "file"
        and parameter["required"]
        for parameter in upload["parameters"]
    )
    assert schema["definitions"]["HarnessSecretCompareResponse"][
        "additionalProperties"
    ] == {
        "type": "string",
        "enum": ["new", "unchanged", "different"],
    }
