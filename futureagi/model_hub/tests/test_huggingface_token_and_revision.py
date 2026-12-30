"""Hugging Face imports use only the organization's own token and one commit.

No external Hub calls: the Hub client, the datasets library, the dataset
viewer HTTP calls, usage accounting and the Temporal dispatch are stubbed at
their module boundaries. Serializers, views, import_revision and database
writes run for real.
"""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from rest_framework import status

from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.services import huggingface_access, huggingface_revision
from model_hub.services.huggingface_access import (
    ACCESS_TOKEN_NEEDED_MESSAGE,
    HubAccessTokenNeeded,
    organization_hub_token,
)

CONFIG_URL = "/model-hub/develops/get-huggingface-dataset-config/"
CREATE_URL = "/model-hub/develops/create-dataset-from-huggingface/"
DETAIL_URL = "/model-hub/datasets/huggingface/detail/"
CREATE_MODULE = "model_hub.views.datasets.create.huggingface"
ADD_MODULE = "model_hub.views.datasets.add_rows.huggingface"
REPO = "fixture-org/pinned-rows"
COMMIT = "c" * 40
ORG_KEY = "hf_fixture_org_key"


def _add_url(dataset):
    return f"/model-hub/develops/{dataset.id}/add_rows_from_huggingface/"


class _SuccessfulResourceCallLog:
    status = "created"

    def save(self):
        return None


def _http_response(status_code, body=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = body if body is not None else {}
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            f"{status_code}", response=response
        )
    else:
        response.raise_for_status.return_value = None
    return response


@pytest.fixture
def org_key(organization, workspace):
    return ApiKey.no_workspace_objects.create(
        provider="huggingface",
        organization=organization,
        workspace=workspace,
        key=ORG_KEY,
    )


@pytest.fixture
def hub(monkeypatch):
    """Stub the Hub client and datasets metadata used by import_revision."""
    calls = {"dataset_info": [], "infos": [], "config_names": [], "config_info": []}
    state = {"splits": {"default": {"train": 5}}, "fail": None}

    class FakeHfApi:
        def dataset_info(self, repo_id, **kwargs):
            calls["dataset_info"].append((repo_id, kwargs))
            if state["fail"] is not None:
                raise state["fail"]
            return SimpleNamespace(sha=COMMIT)

    def info_of(splits):
        return SimpleNamespace(
            splits={
                split: SimpleNamespace(num_examples=count)
                for split, count in splits.items()
            }
        )

    def get_dataset_infos(path, **kwargs):
        calls["infos"].append((path, kwargs))
        return {config: info_of(splits) for config, splits in state["splits"].items()}

    def get_dataset_config_names(path, **kwargs):
        calls["config_names"].append((path, kwargs))
        return list(state["splits"])

    def get_dataset_config_info(path, config_name, **kwargs):
        calls["config_info"].append((path, config_name, kwargs))
        return info_of(state["splits"][config_name])

    monkeypatch.setattr(huggingface_revision, "HfApi", FakeHfApi)
    monkeypatch.setattr(
        huggingface_revision,
        "load_extra",
        lambda module, extra: SimpleNamespace(
            get_dataset_infos=get_dataset_infos,
            get_dataset_config_names=get_dataset_config_names,
            get_dataset_config_info=get_dataset_config_info,
        ),
    )
    return SimpleNamespace(calls=calls, state=state)


@pytest.fixture
def import_boundary(monkeypatch):
    """Stub usage accounting, the preview read and the Temporal dispatch."""
    recorded = {"preview": [], "activity": [], "usage": []}

    def record_usage(*args, **kwargs):
        recorded["usage"].append((args, kwargs))
        return _SuccessfulResourceCallLog()

    def preview(*args, **kwargs):
        recorded["preview"].append((args, kwargs))
        return {"features": [{"name": "text", "type": {"dtype": "string"}}]}

    def start_activity(name, args, queue):
        recorded["activity"].append((name, args, queue))
        return "activity-id"

    for module in (CREATE_MODULE, ADD_MODULE):
        monkeypatch.setattr(
            f"{module}.log_and_deduct_cost_for_resource_request", record_usage
        )
        monkeypatch.setattr(f"{module}.load_hf_dataset_with_retries", preview)
        monkeypatch.setattr(f"{module}.huggingface_import_available", lambda: True)
    monkeypatch.setattr("tfc.temporal.drop_in.start_activity", start_activity)
    return recorded


# --- token: the organization's own key or none -----------------------------


@pytest.mark.parametrize(
    "module_path",
    [
        "model_hub.utils.utils",
        "model_hub.views.utils.hugginface",
        "model_hub.views.datasets.create.huggingface",
        "model_hub.views.datasets.add_rows.huggingface",
        "model_hub.services.dataset_service",
        "model_hub.views.develop_dataset",
    ],
)
def test_import_code_never_reads_the_platform_token(module_path):
    import importlib

    source = inspect.getsource(importlib.import_module(module_path))
    code_lines = [
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    ]
    assert not any("HUGGINGFACE_API_TOKEN" in line for line in code_lines)


@pytest.mark.django_db
def test_organization_token_is_its_saved_key_or_none(organization, org_key):
    assert organization_hub_token(organization.id) == ORG_KEY
    org_key.delete()
    assert organization_hub_token(organization.id) is None
    assert organization_hub_token(None) is None


def test_client_token_is_false_without_a_key():
    # None would let the Hub libraries pick up a login saved on the worker.
    assert huggingface_access.hub_client_token(None) is False
    assert huggingface_access.hub_client_token("") is False
    assert huggingface_access.hub_client_token("k") == "k"
    assert huggingface_access.hub_headers(None) == {}
    assert huggingface_access.hub_headers("k") == {"Authorization": "Bearer k"}


@pytest.mark.django_db
def test_preview_without_a_key_sends_no_token_even_after_a_retry(
    organization, monkeypatch
):
    from model_hub.utils import utils

    sent = []
    replies = [_http_response(503), _http_response(200, {"features": []})]

    def fake_get(url, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return replies.pop(0)

    monkeypatch.setattr(utils.requests, "get", fake_get)
    monkeypatch.setattr(utils.time, "sleep", lambda seconds: None)

    result = utils.load_hf_dataset_with_retries(
        REPO, "default", "train", str(organization.id), streaming=False
    )

    assert result == {"features": []}
    assert sent == [{}, {}]


@pytest.mark.django_db
def test_preview_with_a_key_sends_only_that_key(organization, org_key, monkeypatch):
    from model_hub.utils import utils

    sent = []

    def fake_get(url, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return _http_response(200, {"features": []})

    monkeypatch.setattr(utils.requests, "get", fake_get)

    utils.load_hf_dataset_with_retries(
        REPO, "default", "train", str(organization.id), streaming=False
    )

    assert sent == [{"Authorization": f"Bearer {ORG_KEY}"}]


@pytest.mark.django_db
def test_gated_dataset_without_a_key_asks_for_a_token(organization, monkeypatch):
    from model_hub.utils import utils

    sent = []

    def fake_get(url, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return _http_response(401)

    monkeypatch.setattr(utils.requests, "get", fake_get)
    monkeypatch.setattr(utils.time, "sleep", lambda seconds: None)

    with pytest.raises(HubAccessTokenNeeded) as error:
        utils.load_hf_dataset_with_retries(
            REPO, "default", "train", str(organization.id), streaming=False
        )

    assert str(error.value) == ACCESS_TOKEN_NEEDED_MESSAGE
    assert sent == [{}]


@pytest.mark.django_db
def test_streaming_load_without_a_key_passes_token_false(organization, monkeypatch):
    calls = []

    def load_dataset(*args, **kwargs):
        calls.append((args, kwargs))
        return iter([])

    monkeypatch.setattr(
        "tfc.utils.lazy_extras.load_extra",
        lambda module, extra: SimpleNamespace(load_dataset=load_dataset),
    )
    from model_hub.utils import utils

    utils.load_hf_dataset_with_retries(REPO, "default", "train", str(organization.id))

    assert calls[0][1]["token"] is False
    assert "revision" not in calls[0][1]


@pytest.mark.django_db
def test_pinned_preview_reads_the_schema_at_the_commit(organization, monkeypatch):
    calls = []

    class Features:
        def to_dict(self):
            return {"text": {"dtype": "string", "_type": "Value"}}

    def load_dataset(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(features=Features())

    monkeypatch.setattr(
        "tfc.utils.lazy_extras.load_extra",
        lambda module, extra: SimpleNamespace(load_dataset=load_dataset),
    )
    from model_hub.utils import utils

    preview = utils.load_hf_dataset_with_retries(
        REPO,
        "default",
        "train",
        str(organization.id),
        streaming=False,
        revision=COMMIT,
    )

    assert preview == {
        "features": [{"name": "text", "type": {"dtype": "string", "_type": "Value"}}]
    }
    assert calls[0][1]["revision"] == COMMIT
    assert calls[0][1]["streaming"] is True
    assert calls[0][1]["token"] is False


@pytest.mark.django_db
def test_pinned_preview_infers_an_undeclared_schema_from_the_same_commit(
    organization, monkeypatch
):
    # CSV and JSON repos often declare no schema: a stream then has no features.
    calls = []
    rows = [{"text": "a", "score": 1}]
    inferred = {
        "text": {"dtype": "string", "_type": "Value"},
        "score": {"dtype": "int64", "_type": "Value"},
    }

    def load_dataset(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(features=None, take=lambda count: iter(rows[:count]))

    class FakeDataset:
        @staticmethod
        def from_list(sample):
            assert sample == rows
            return SimpleNamespace(features=SimpleNamespace(to_dict=lambda: inferred))

    monkeypatch.setattr(
        "tfc.utils.lazy_extras.load_extra",
        lambda module, extra: SimpleNamespace(
            load_dataset=load_dataset, Dataset=FakeDataset
        ),
    )
    from model_hub.utils import utils

    preview = utils.load_hf_dataset_with_retries(
        REPO,
        "default",
        "train",
        str(organization.id),
        streaming=False,
        revision=COMMIT,
    )

    assert preview == {
        "features": [
            {"name": "text", "type": inferred["text"]},
            {"name": "score", "type": inferred["score"]},
        ]
    }
    assert [call["revision"] for call in calls] == [COMMIT]


@pytest.mark.django_db
def test_dataset_detail_without_a_key_sends_no_token(auth_client, monkeypatch):
    sent = []

    def fake_get(url, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return _http_response(200, [{"id": REPO}])

    monkeypatch.setattr("model_hub.views.develop_dataset.requests.get", fake_get)

    response = auth_client.post(DETAIL_URL, {"dataset_id": REPO}, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert sent == [{}]


@pytest.mark.django_db
def test_dataset_size_lookup_uses_the_organization_key(
    organization, org_key, monkeypatch
):
    from model_hub.views.datasets.create.huggingface import (
        CreateDatasetFromHuggingFaceView,
    )

    sent = []

    def fake_get(url, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return _http_response(
            200, {"size": {"splits": [{"split": "train", "num_rows": 3}]}}
        )

    monkeypatch.setattr(f"{CREATE_MODULE}.requests.get", fake_get)

    info = CreateDatasetFromHuggingFaceView().get_huggingface_dataset_info(
        REPO, "train", organization.id
    )

    assert info["num_rows"] == 3
    assert sent == [{"Authorization": f"Bearer {ORG_KEY}"}]


# --- size: the requested subset's own row count ------------------------------

SUBSET_SIZES = [
    {"config": "ParaphraseRC", "split": "train", "num_rows": 5},
    {"config": "SelfRC", "split": "train", "num_rows": 3},
]


def _size_reply(monkeypatch, splits):
    def fake_get(url, headers=None, timeout=None):
        return _http_response(200, {"size": {"splits": splits}})

    monkeypatch.setattr(f"{CREATE_MODULE}.requests.get", fake_get)


def _subset_request(**overrides):
    return {
        "name": "Subset import",
        "model_type": "GenerativeLLM",
        "huggingface_dataset_name": REPO,
        "huggingface_dataset_config": "SelfRC",
        "huggingface_dataset_split": "train",
        **overrides,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "splits",
    [SUBSET_SIZES, SUBSET_SIZES[::-1]],
    ids=["larger-first", "smaller-first"],
)
@pytest.mark.parametrize(
    ("subset", "num_rows"),
    [("ParaphraseRC", 5), ("SelfRC", 3), (" SelfRC ", 3)],
    ids=["paraphrase", "self", "padded"],
)
def test_size_lookup_matches_the_subset_and_the_split(
    organization, monkeypatch, subset, num_rows, splits
):
    from model_hub.views.datasets.create.huggingface import (
        CreateDatasetFromHuggingFaceView,
    )

    _size_reply(monkeypatch, splits)

    info = CreateDatasetFromHuggingFaceView().get_huggingface_dataset_info(
        REPO, "train", organization.id, subset
    )

    assert info == {
        "config": subset.strip(),
        "split": "train",
        "num_rows": num_rows,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "subset_args",
    [(), (None,), ("",), ("  ",)],
    ids=["omitted", "none", "empty", "spaces"],
)
def test_size_lookup_without_a_subset_matches_the_split_only(
    organization, monkeypatch, subset_args
):
    from model_hub.views.datasets.create.huggingface import (
        CreateDatasetFromHuggingFaceView,
    )

    _size_reply(monkeypatch, SUBSET_SIZES)

    info = CreateDatasetFromHuggingFaceView().get_huggingface_dataset_info(
        REPO, "train", organization.id, *subset_args
    )

    assert info == SUBSET_SIZES[0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("subset", "split"),
    [("Unknown", "train"), ("SelfRC", "validation")],
    ids=["unknown-subset", "split-of-another-subset"],
)
def test_size_lookup_never_falls_back_to_another_subset(
    organization, monkeypatch, subset, split
):
    from model_hub.views.datasets.create.huggingface import (
        CreateDatasetFromHuggingFaceView,
    )

    other_split = {"config": "ParaphraseRC", "split": "validation", "num_rows": 2}
    _size_reply(monkeypatch, [*SUBSET_SIZES, other_split])

    response = CreateDatasetFromHuggingFaceView().get_huggingface_dataset_info(
        REPO, split, organization.id, subset
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR


@pytest.mark.django_db
@pytest.mark.parametrize(
    "splits",
    [SUBSET_SIZES, SUBSET_SIZES[::-1]],
    ids=["larger-first", "smaller-first"],
)
@pytest.mark.parametrize(
    ("subset", "num_rows"),
    [("ParaphraseRC", 5), ("SelfRC", 3)],
    ids=["paraphrase", "self"],
)
def test_create_without_a_row_count_uses_the_requested_subset(
    auth_client, import_boundary, monkeypatch, subset, num_rows, splits
):
    _size_reply(monkeypatch, splits)

    response = auth_client.post(
        CREATE_URL,
        _subset_request(huggingface_dataset_config=subset),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    dataset = Dataset.no_workspace_objects.get(
        id=response.json()["result"]["dataset_id"]
    )
    rows = Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
    assert rows.count() == num_rows
    _, usage_kwargs = import_boundary["usage"][0]
    assert usage_kwargs["config"] == {"total_rows": num_rows}
    _, args, _ = import_boundary["activity"][0]
    assert args[1:4] == (REPO, subset, "train")
    assert args[5] == num_rows
    assert len(args[7]) == num_rows


@pytest.mark.django_db
def test_create_with_an_unknown_subset_returns_the_lookup_error(
    auth_client, organization, import_boundary, monkeypatch
):
    _size_reply(monkeypatch, SUBSET_SIZES)

    response = auth_client.post(
        CREATE_URL,
        _subset_request(huggingface_dataset_config="Unknown"),
        format="json",
    )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert "Unable to load dataset from Hugging Face" in str(response.json())
    assert import_boundary == {"preview": [], "activity": [], "usage": []}
    assert not Dataset.no_workspace_objects.filter(organization=organization).exists()
    assert not Row.no_workspace_objects.filter(
        dataset__organization=organization
    ).exists()


def _size_failure(monkeypatch, failure):
    def fake_get(url, headers=None, timeout=None):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(f"{CREATE_MODULE}.requests.get", fake_get)


SIZE_LOOKUP_FAILURES = pytest.mark.parametrize(
    "failure",
    [
        requests.exceptions.ConnectionError("size service unreachable"),
        _http_response(503),
        _http_response(200, {"size": {"splits": SUBSET_SIZES[:1]}}),
    ],
    ids=["unreachable", "server-error", "subset-not-listed"],
)


@pytest.mark.django_db
@SIZE_LOOKUP_FAILURES
def test_create_with_a_row_count_continues_when_the_size_lookup_fails(
    auth_client, import_boundary, monkeypatch, failure
):
    _size_failure(monkeypatch, failure)

    response = auth_client.post(CREATE_URL, _subset_request(num_rows=2), format="json")

    assert response.status_code == status.HTTP_200_OK, response.json()
    dataset = Dataset.no_workspace_objects.get(
        id=response.json()["result"]["dataset_id"]
    )
    rows = Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
    assert rows.count() == 2
    _, usage_kwargs = import_boundary["usage"][0]
    assert usage_kwargs["config"] == {"total_rows": 2}
    _, args, _ = import_boundary["activity"][0]
    assert args[1:4] == (REPO, "SelfRC", "train")
    assert args[5] == 2
    assert len(args[7]) == 2


@pytest.mark.django_db
@SIZE_LOOKUP_FAILURES
def test_create_without_a_row_count_stops_when_the_size_lookup_fails(
    auth_client, organization, import_boundary, monkeypatch, failure
):
    _size_failure(monkeypatch, failure)

    response = auth_client.post(CREATE_URL, _subset_request(), format="json")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert import_boundary == {"preview": [], "activity": [], "usage": []}
    assert not Dataset.no_workspace_objects.filter(organization=organization).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("size", [{}, {"num_rows": None}], ids=["omitted", "null"])
def test_create_without_any_row_count_is_refused(
    auth_client, organization, import_boundary, monkeypatch, size
):
    _size_reply(monkeypatch, [{"config": "SelfRC", "split": "train", **size}])

    response = auth_client.post(CREATE_URL, _subset_request(), format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Unable to create dataset from Hugging Face" in str(response.json())
    assert import_boundary == {"preview": [], "activity": [], "usage": []}
    assert not Dataset.no_workspace_objects.filter(organization=organization).exists()


# --- configuration: one resolved commit -------------------------------------


def _config_reply(monkeypatch, reply):
    sent = []

    def fake_get(url, headers=None, timeout=None):
        sent.append(dict(headers or {}))
        return reply

    monkeypatch.setattr("model_hub.views.utils.hugginface.requests.get", fake_get)
    return sent


@pytest.mark.django_db
def test_config_pins_the_commit_it_describes(auth_client, hub, monkeypatch):
    sent = _config_reply(
        monkeypatch,
        _http_response(
            200, {"dataset_info": {"default": {"splits": {"train": {}, "test": {}}}}}
        ),
    )
    monkeypatch.setattr(f"{CREATE_MODULE}.huggingface_import_available", lambda: True)

    response = auth_client.post(CONFIG_URL, {"dataset_path": REPO}, format="json")

    assert response.status_code == status.HTTP_200_OK
    info = response.json()["result"]["dataset_info"]
    assert info["splits"] == {"default": ["train", "test"]}
    assert info["revision"] == COMMIT
    assert sent == [{}]
    repo, kwargs = hub.calls["dataset_info"][0]
    assert repo == REPO
    assert kwargs["revision"] == "main"
    assert kwargs["token"] is False


@pytest.mark.django_db
def test_config_without_the_import_extra_stays_unpinned(auth_client, hub, monkeypatch):
    _config_reply(
        monkeypatch,
        _http_response(200, {"dataset_info": {"default": {"splits": {"train": {}}}}}),
    )
    monkeypatch.setattr(f"{CREATE_MODULE}.huggingface_import_available", lambda: False)

    response = auth_client.post(CONFIG_URL, {"dataset_path": REPO}, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert "revision" not in response.json()["result"]["dataset_info"]
    assert hub.calls["dataset_info"] == []


@pytest.mark.django_db
def test_config_stays_available_when_the_commit_cannot_be_read(
    auth_client, hub, monkeypatch
):
    _config_reply(
        monkeypatch,
        _http_response(200, {"dataset_info": {"default": {"splits": {"train": {}}}}}),
    )
    monkeypatch.setattr(f"{CREATE_MODULE}.huggingface_import_available", lambda: True)
    hub.state["fail"] = ConnectionError("hub unreachable")

    response = auth_client.post(CONFIG_URL, {"dataset_path": REPO}, format="json")

    assert response.status_code == status.HTTP_200_OK
    info = response.json()["result"]["dataset_info"]
    assert info["splits"] == {"default": ["train"]}
    assert "revision" not in info


@pytest.mark.django_db
def test_config_for_a_named_revision_answers_at_that_commit(
    auth_client, org_key, hub, monkeypatch
):
    monkeypatch.setattr(f"{CREATE_MODULE}.huggingface_import_available", lambda: True)

    response = auth_client.post(
        CONFIG_URL, {"dataset_path": REPO, "revision": "v2"}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK
    info = response.json()["result"]["dataset_info"]
    assert info == {
        "revision": COMMIT,
        "splits": {"default": ["train"]},
        "num_rows": {"default": {"train": 5}},
    }
    _, kwargs = hub.calls["dataset_info"][0]
    assert kwargs["revision"] == "v2"
    assert kwargs["token"] == ORG_KEY
    _, info_kwargs = hub.calls["infos"][0]
    assert info_kwargs["revision"] == COMMIT


@pytest.mark.django_db
def test_config_for_a_gated_dataset_without_a_key_asks_for_a_token(
    auth_client, monkeypatch
):
    _config_reply(monkeypatch, _http_response(401))

    response = auth_client.post(CONFIG_URL, {"dataset_path": REPO}, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert ACCESS_TOKEN_NEEDED_MESSAGE in str(response.json())


# --- create and add-rows read the pinned commit ------------------------------


@pytest.mark.django_db
def test_create_previews_and_imports_the_pinned_commit(
    auth_client, organization, hub, import_boundary
):
    response = auth_client.post(
        CREATE_URL,
        {
            "name": "Pinned import",
            "model_type": "GenerativeLLM",
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "num_rows": 50,
            "revision": COMMIT,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    dataset = Dataset.no_workspace_objects.get(
        id=response.json()["result"]["dataset_id"]
    )
    # The request asked for more rows than the commit's split holds.
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 5
    (_, preview_kwargs) = import_boundary["preview"][0]
    assert preview_kwargs["revision"] == COMMIT
    name, args, queue = import_boundary["activity"][0]
    assert name == "process_huggingface_dataset_activity"
    assert args[1:4] == (REPO, "default", "train")
    assert args[5] == 5
    assert args[8] == COMMIT
    assert queue == "tasks_l"


@pytest.mark.django_db
def test_create_without_a_revision_keeps_the_unpinned_request(
    auth_client, import_boundary, monkeypatch
):
    monkeypatch.setattr(
        f"{CREATE_MODULE}.CreateDatasetFromHuggingFaceView.get_huggingface_dataset_info",
        lambda *args, **kwargs: {"num_rows": 2, "split": "train"},
    )

    response = auth_client.post(
        CREATE_URL,
        {
            "name": "Unpinned import",
            "model_type": "GenerativeLLM",
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "num_rows": 2,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    (_, preview_kwargs) = import_boundary["preview"][0]
    assert "revision" not in preview_kwargs
    _, args, _ = import_boundary["activity"][0]
    assert len(args) == 8


@pytest.mark.django_db
def test_create_refuses_a_split_missing_at_the_commit(
    auth_client, organization, hub, import_boundary
):
    response = auth_client.post(
        CREATE_URL,
        {
            "name": "Missing split",
            "model_type": "GenerativeLLM",
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "validation",
            "num_rows": 2,
            "revision": COMMIT,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "does not exist at this revision" in str(response.json())
    assert import_boundary["usage"] == []
    assert import_boundary["preview"] == []
    assert import_boundary["activity"] == []
    assert not Dataset.no_workspace_objects.filter(
        name="Missing split", organization=organization
    ).exists()


@pytest.mark.django_db
def test_add_rows_previews_and_imports_the_pinned_commit(
    auth_client, organization, workspace, user, hub, import_boundary
):
    dataset = Dataset.no_workspace_objects.create(
        name="Pinned add rows",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )

    response = auth_client.post(
        _add_url(dataset),
        {
            "num_rows": 3,
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "revision": COMMIT,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 3
    (_, preview_kwargs) = import_boundary["preview"][0]
    assert preview_kwargs["revision"] == COMMIT
    _, args, _ = import_boundary["activity"][0]
    assert args[5] == 3
    assert args[8] == COMMIT


@pytest.mark.django_db
def test_add_rows_for_a_gated_dataset_without_a_key_asks_for_a_token(
    auth_client, organization, workspace, user, hub, import_boundary
):
    dataset = Dataset.no_workspace_objects.create(
        name="Gated add rows",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    response_401 = _http_response(401)
    hub.state["fail"] = requests.exceptions.HTTPError("401", response=response_401)

    response = auth_client.post(
        _add_url(dataset),
        {
            "num_rows": 3,
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "revision": COMMIT,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert ACCESS_TOKEN_NEEDED_MESSAGE in str(response.json())
    assert import_boundary["activity"] == []
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 0


@pytest.mark.django_db
def test_import_sizes_only_the_requested_subset(organization, org_key, hub):
    hub.state["splits"] = {f"subset_{n}": {"train": n + 1} for n in range(60)}

    result = huggingface_revision.import_revision(
        REPO, "subset_7", "train", organization.id, COMMIT, None
    )

    assert result == (COMMIT, "subset_7", 8)
    assert hub.calls["infos"] == []
    options = {"revision": COMMIT, "token": ORG_KEY}
    assert hub.calls["config_names"] == [(REPO, options)]
    assert hub.calls["config_info"] == [(REPO, "subset_7", options)]


@pytest.mark.django_db
def test_import_sizing_without_a_key_sends_no_token(organization, hub):
    huggingface_revision.import_revision(
        REPO, "default", "train", organization.id, COMMIT, 2
    )

    assert hub.calls["config_names"][0][1]["token"] is False
    assert hub.calls["config_info"][0][2]["token"] is False


@pytest.mark.django_db
def test_import_needs_a_row_count_when_the_split_size_is_unknown(organization, hub):
    hub.state["splits"] = {"default": {"train": 0}}
    arguments = (REPO, "default", "train", organization.id, COMMIT)

    assert huggingface_revision.import_revision(*arguments, 4) == (COMMIT, "default", 4)
    with pytest.raises(huggingface_revision.RevisionImportError, match="row count"):
        huggingface_revision.import_revision(*arguments, None)


# --- the background import reads the same commit ----------------------------


def test_activity_passes_the_commit_to_the_import(monkeypatch):
    from tfc.temporal.background_tasks.activities import (
        process_huggingface_dataset_activity,
    )

    calls = []
    monkeypatch.setattr(
        "model_hub.views.utils.hugginface.process_huggingface_dataset",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    process_huggingface_dataset_activity._original_func(
        "ds", REPO, "default", "train", "org", 2, ["c"], {"0": "r"}, COMMIT
    )

    assert calls[0][1] == {"revision": COMMIT}


def test_import_loads_rows_at_the_commit(monkeypatch):
    from model_hub.views.utils import hugginface

    loads = []

    def load(*args, **kwargs):
        loads.append((args, kwargs))
        raise RuntimeError("stop after the load call")

    monkeypatch.setattr(hugginface, "load_hf_dataset_with_retries", load)
    monkeypatch.setattr(hugginface.Column.objects, "filter", lambda **kw: [])

    hugginface.process_huggingface_dataset(
        "ds", REPO, "default", "train", "org", 0, [], {}, revision=COMMIT
    )

    assert loads[0][1] == {"revision": COMMIT}


@pytest.mark.django_db
def test_add_rows_with_a_commit_the_hub_cannot_read_is_a_client_error(
    auth_client, organization, workspace, user, hub, import_boundary
):
    dataset = Dataset.no_workspace_objects.create(
        name="Unknown commit add rows",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    hub.state["fail"] = RuntimeError("revision not found")

    response = auth_client.post(
        _add_url(dataset),
        {
            "num_rows": 3,
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "revision": "f" * 40,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert import_boundary["usage"] == []
    assert import_boundary["activity"] == []
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 0


@pytest.mark.django_db
def test_add_rows_refuses_a_split_missing_at_the_commit(
    auth_client, organization, workspace, user, hub, import_boundary
):
    dataset = Dataset.no_workspace_objects.create(
        name="Missing split add rows",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )

    response = auth_client.post(
        _add_url(dataset),
        {
            "num_rows": 3,
            "huggingface_dataset_name": REPO,
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "validation",
            "revision": COMMIT,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "does not exist at this revision" in str(response.json())
    assert import_boundary["activity"] == []
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 0
