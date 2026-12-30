"""Credentials of HTTP experiment sources: refused in the clear, hidden on reads."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from rest_framework import status

from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.serializers.experiment_http_configs import (
    HttpExperimentEntrySerializer,
    HttpExperimentHeaderSerializer,
    HttpExperimentSettingsSerializer,
)
from model_hub.serializers.experiments import PromptConfigEntrySerializer
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.http_experiment_source import (
    REDACTED_CREDENTIAL,
    _restore_credentials,
    build_request,
    is_credential_query_name,
    persist_http_source,
    public_http_source,
)
from tfc.middleware.workspace_context import workspace_context

BASE = "https://endpoint.example/score"
STORED_URL = BASE + "?mode=fast&api_key=url-secret&q={{ question }}&sig={{ sig }}"
SHOWN_URL = STORED_URL.replace("url-secret", REDACTED_CREDENTIAL)
SECRETS = ("url-secret", "header-secret", "constant-secret")
EDITABLE_KEYS = ("target_type", "http", "variable_mapping")


def _stored_config():
    """A source saved with literal credentials in each place one can sit."""
    return {
        "target_type": "http",
        "http": {
            "url": STORED_URL,
            "method": "POST",
            "headers": [
                {"name": "Authorization", "value": "Bearer header-secret"},
                {"name": "Content-Type", "value": "application/json"},
                {"name": "X-Api-Key", "secret_ref": "ACME_KEY"},
            ],
            "body_template": '{"q": "{{ question }}"}',
            "output_path": "$.reply",
            "streaming": False,
            "audio": "text",
        },
        "variable_mapping": {
            "question": {"kind": "constant", "value": "hello"},
            "sig": {"kind": "constant", "value": "constant-secret"},
        },
        "order": 0,
    }


def _read(config):
    source = SimpleNamespace(pk="source-1", name="Endpoint")
    source.legacy_prompt_config = config
    return public_http_source(source)


def _entry(url=BASE, headers=(), mapping=None):
    return {
        "target_type": "http",
        "http": {"url": url, "headers": list(headers)},
        "variable_mapping": mapping or {},
    }


# Writes


@pytest.mark.parametrize(
    "query",
    [
        "api_key=tenant-secret",
        "API_KEY=tenant-secret",
        "apiKey=tenant-secret",
        "api%5Fkey=tenant-secret",
        "%61ccess_token=tenant-secret",
        "accessKey=tenant-secret",
        "token=tenant-secret",
        "client_secret=tenant-secret",
        "password=tenant-secret",
        "key=tenant-secret",
        "sig=tenant-secret",
        "X-Amz-Signature=tenant-secret",
        "mode=fast&auth=tenant-secret",
        "mode=fast;token=tenant-secret",
        "token=tenant-{{ question }}",
    ],
)
def test_credential_query_parameter_is_refused(query):
    serializer = HttpExperimentSettingsSerializer(data={"url": f"{BASE}?{query}"})

    assert not serializer.is_valid()
    assert set(serializer.errors) == {"url"}
    assert serializer.errors["url"][0].code == "credential_query"
    assert "tenant-secret" not in str(serializer.errors)


@pytest.mark.parametrize(
    "query",
    [
        "env=staging",
        "version=2&mode=fast",
        "max_tokens=100&keyword=shoes&author=ann",
        "sort_key=name&idempotencyKey=7",
        "token=",
        "token={{ token }}",
        "q=token=abc",
    ],
)
def test_other_query_parameters_are_saved_as_sent(query):
    url = f"{BASE}?{query}"
    serializer = HttpExperimentSettingsSerializer(data={"url": url})

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["url"] == url


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "authorization",
        "Cookie",
        "X-Api-Key",
        "Api-Key",
        "X-Auth-Token",
        "X-Access-Token",
        "X-Secret-Key",
    ],
)
def test_credential_header_takes_a_secret_reference_only(name):
    literal = HttpExperimentHeaderSerializer(
        data={"name": name, "value": "tenant-secret"}
    )
    assert not literal.is_valid()
    assert "workspace secret" in str(literal.errors)
    assert "tenant-secret" not in str(literal.errors)

    for reference in ({"secret_ref": "ACME_KEY"}, {"secret": "ACME_KEY"}):
        serializer = HttpExperimentHeaderSerializer(data={"name": name, **reference})
        assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Content-Type", "application/json"),
        ("Accept", "application/json"),
        ("X-Request-Source", "experiments"),
        ("Idempotency-Key", "run-1"),
        ("Authorization", ""),
    ],
)
def test_other_header_values_are_accepted(name, value):
    serializer = HttpExperimentHeaderSerializer(data={"name": name, "value": value})

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["value"] == value


def test_secret_picked_for_a_hidden_header_replaces_its_value():
    header = {"name": "Authorization", "value": REDACTED_CREDENTIAL, "secret": "KEY"}
    serializer = HttpExperimentHeaderSerializer(data=header)

    assert serializer.is_valid(), serializer.errors
    assert dict(serializer.validated_data) == {"name": "Authorization", "secret": "KEY"}


def test_text_constant_cannot_fill_a_credential_query_parameter():
    mapping = {"k": {"kind": "constant", "value": "tenant-secret"}}
    refused = HttpExperimentEntrySerializer(
        data=_entry(BASE + "?api_key={{ k }}", mapping=mapping)
    )
    assert not refused.is_valid()
    assert set(refused.errors) == {"variable_mapping"}
    assert "tenant-secret" not in str(refused.errors)

    accepted = HttpExperimentEntrySerializer(
        data=_entry(BASE + "?q={{ k }}", mapping=mapping)
    )
    assert accepted.is_valid(), accepted.errors


@pytest.mark.parametrize(
    "entry",
    [
        {
            "target_type": "mcp_tool",
            "mcp_tool": {
                "server": {"url": "https://tools.example/mcp?api_key=tenant-secret"},
                "tool": "search",
            },
        },
        {
            "target_type": "a2a",
            "a2a": {
                "card": {"url": "https://agent.example/a2a?token=tenant-secret"},
                "text_column": "6f0f4ad5-5f8e-4d0c-9a39-0d6b2f0c1a11",
            },
        },
    ],
)
def test_mcp_and_a2a_entries_name_the_credential_in_the_url(entry):
    serializer = PromptConfigEntrySerializer(data=entry)

    assert not serializer.is_valid()
    assert "Remove the credential from the URL query." in str(serializer.errors)
    assert "tenant-secret" not in str(serializer.errors)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entry",
    [
        _entry(f"{BASE}?api_key={REDACTED_CREDENTIAL}"),
        _entry(headers=[{"name": "Authorization", "value": REDACTED_CREDENTIAL}]),
    ],
)
def test_new_source_cannot_be_saved_with_a_hidden_credential(entry, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="HTTP dataset",
        organization=user.organization,
        workspace=workspace,
        user=user,
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="HTTP experiment", dataset=dataset, user=user
    )

    with pytest.raises(ValueError, match="hidden credential"):
        persist_http_source(experiment, entry)
    assert not ExperimentDatasetTable.no_workspace_objects.filter(
        experiment=experiment
    ).exists()


# Reads


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("api_key", True),
        ("X-Goog-Credential", True),
        ("subscription-key", True),
        ("jwt", True),
        ("monkey", False),
        ("tokenizer", False),
        ("version", False),
    ],
)
def test_credential_query_names(name, expected):
    assert is_credential_query_name(name) is expected


def test_read_hides_stored_credentials_and_keeps_the_rest():
    config = _stored_config()

    public = _read(config)

    assert not any(secret in str(public) for secret in SECRETS)
    expected = _stored_config()
    expected["http"]["url"] = SHOWN_URL
    expected["http"]["headers"][0]["value"] = REDACTED_CREDENTIAL
    expected["variable_mapping"]["sig"]["value"] = REDACTED_CREDENTIAL
    assert public == {"id": "source-1", "name": "Endpoint", **expected}
    assert config == _stored_config()


def test_read_without_credentials_is_the_stored_config():
    config = _stored_config()
    config["http"]["url"] = BASE + "?version=2&mode=fast&q={{ question }}"
    config["http"]["headers"] = config["http"]["headers"][1:]

    public = _read(config)

    assert public["http"] == config["http"]
    assert public["variable_mapping"] == config["variable_mapping"]


def test_requests_send_the_stored_credentials():
    config = _stored_config()
    _read(config)

    request = build_request(config, values={})

    query = "mode=fast&api_key=url-secret&q=hello&sig=constant-secret"
    assert request["url"] == f"{BASE}?{query}"
    assert request["headers"][0] == {
        "name": "Authorization",
        "value": "Bearer header-secret",
    }


# Edits


def test_edit_that_returns_what_was_read_keeps_the_stored_credentials():
    config = _stored_config()
    shown = _read(config)
    data = {key: deepcopy(shown[key]) for key in EDITABLE_KEYS}
    data["http"]["output_path"] = "$.answer"

    restored = _restore_credentials(data, config)

    config["http"]["output_path"] = "$.answer"
    assert restored == {key: config[key] for key in EDITABLE_KEYS}


def test_unchanged_url_keeps_each_repeated_credential_in_order():
    query = "api_key={}&mode=fast&api_key={}&API_KEY={}&Api_Key={}"
    config = _stored_config()
    config["http"]["url"] = f"{BASE}?" + query.format(
        "first", "second", "third", "fourth"
    )
    stored = deepcopy(config)
    shown = _read(config)
    data = {key: deepcopy(shown[key]) for key in EDITABLE_KEYS}
    sent = deepcopy(data)

    restored = _restore_credentials(data, config)

    assert shown["http"]["url"] == f"{BASE}?" + query.format(*[REDACTED_CREDENTIAL] * 4)
    assert restored["http"]["url"] == stored["http"]["url"]
    assert data == sent
    assert config == stored


def _config_with_repeated_header():
    config = _stored_config()
    config["http"]["headers"] = [
        {"name": "Authorization", "value": "Bearer first"},
        {"name": "Content-Type", "value": "application/json"},
        {"name": "authorization", "value": "Bearer second"},
        {"name": "Authorization", "value": "Bearer third"},
    ]
    return config


def test_unchanged_headers_keep_each_repeated_credential_in_order():
    config = _config_with_repeated_header()
    shown = _read(config)
    data = {key: deepcopy(shown[key]) for key in EDITABLE_KEYS}

    restored = _restore_credentials(data, config)

    assert restored["http"]["headers"] == config["http"]["headers"]
    assert config == _config_with_repeated_header()


def test_removing_a_repeated_header_does_not_shift_hidden_credentials():
    config = _config_with_repeated_header()
    shown = _read(config)
    data = {key: deepcopy(shown[key]) for key in EDITABLE_KEYS}
    data["http"]["headers"].pop(0)

    with pytest.raises(ValueError, match="hidden credential"):
        _restore_credentials(data, config)


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://other.example/score"},
        {"url": SHOWN_URL.replace("endpoint", "other")},
        {"headers": [{"name": "X-Auth-Token", "value": REDACTED_CREDENTIAL}]},
    ],
)
def test_hidden_credential_does_not_move_to_another_url_or_header(change):
    config = _stored_config()
    shown = _read(config)
    data = {key: deepcopy(shown[key]) for key in EDITABLE_KEYS}
    data["http"].update(change)

    with pytest.raises(ValueError, match="hidden credential"):
        _restore_credentials(data, config)


# Detail endpoint


@pytest.fixture
def stored_source(user, workspace):
    organization = user.organization
    with workspace_context(workspace, organization=organization, user=user):
        dataset = Dataset.no_workspace_objects.create(
            name="HTTP dataset",
            organization=organization,
            workspace=workspace,
            user=user,
        )
        column = Column.no_workspace_objects.create(
            dataset=dataset,
            name="question",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        row = Row.no_workspace_objects.create(dataset=dataset, order=0)
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=column, value="hello"
        )
        DatasetVersion.no_workspace_objects.create(
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            content_hash="http-credentials",
            created_by=user,
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name="HTTP experiment", dataset=dataset, user=user
        )
        create_dataset_snapshot(dataset, experiment, native_identity=True)
        return ExperimentDatasetTable.no_workspace_objects.create(
            name="Endpoint",
            experiment=experiment,
            legacy_prompt_config=_stored_config(),
        )


@pytest.mark.django_db
def test_detail_hides_credentials_and_an_unchanged_save_keeps_them(
    auth_client, stored_source
):
    path = f"/model-hub/experiments/v2/{stored_source.experiment_id}/"

    response = auth_client.get(path)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert not any(secret in response.content.decode() for secret in SECRETS)
    [shown] = response.json()["result"]["http_configs"]
    assert shown["http"]["url"] == SHOWN_URL
    assert shown["http"]["headers"][0]["value"] == REDACTED_CREDENTIAL
    assert shown["http"]["headers"][1]["value"] == "application/json"
    stored_source.refresh_from_db()
    assert stored_source.legacy_prompt_config == _stored_config()

    shown.pop("order")
    response = auth_client.put(path, {"prompt_config": [shown]}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert not any(secret in response.content.decode() for secret in SECRETS)
    stored_source.refresh_from_db()
    saved = stored_source.legacy_prompt_config
    assert saved["http"] == _stored_config()["http"]
    assert saved["variable_mapping"] == _stored_config()["variable_mapping"]


@pytest.mark.django_db
def test_edit_to_another_url_is_refused_and_saves_nothing(auth_client, stored_source):
    path = f"/model-hub/experiments/v2/{stored_source.experiment_id}/"
    [shown] = auth_client.get(path).json()["result"]["http_configs"]
    shown.pop("order")
    shown["http"]["url"] = "https://other.example/score"

    response = auth_client.put(path, {"prompt_config": [shown]}, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    stored_source.refresh_from_db()
    assert stored_source.legacy_prompt_config == _stored_config()
