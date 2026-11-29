import pytest
from app.utils import request_params
from app.utils.request_params import (
    RequestParamsError,
    check_request_params,
    instance_key,
    is_builtin_module_ref,
    is_hub_model_id,
    is_request_instance,
    keys_to_unload,
)


@pytest.mark.parametrize(
    ("model_name", "params"),
    [
        ("huggingface", {"model": "BAAI/bge-small-en-v1.5", "api_key": "k"}),
        ("openai", {"model": "text-embedding-3-small", "api_key": "k"}),
        ("embedding", {}),
    ],
)
def test_documented_params_are_accepted(model_name, params):
    check_request_params(model_name, params)


@pytest.mark.parametrize(
    ("model_name", "params", "named"),
    [
        (
            "huggingface",
            {"model": "a/b", "trust_remote_code": True},
            "trust_remote_code",
        ),
        ("huggingface", {"model": "a/b", "cache_folder": "/tmp"}, "cache_folder"),
        ("embedding", {"model_name": "a/b"}, "model_name"),
        ("text_embedding", {"model_name": "a/b"}, "model_name"),
        ("openai", {"model": "m", "base_url": "http://x"}, "base_url"),
    ],
)
def test_other_params_are_refused(model_name, params, named):
    with pytest.raises(RequestParamsError, match=named):
        check_request_params(model_name, params)


@pytest.mark.parametrize(
    "value",
    [
        "all-mpnet-base-v2",
        "BAAI/bge-small-en-v1.5",
        "sentence-transformers/all-MiniLM-L6-v2",
    ],
)
def test_hub_model_ids_are_accepted(value):
    assert is_hub_model_id(value)


@pytest.mark.parametrize(
    "value",
    [
        "/canary",
        "./model",
        "../model",
        "a/../b",
        "a/b/c",
        "C:\\models\\m",
        "~/m",
        "https://example.com/m",
        "",
        None,
        123,
    ],
)
def test_paths_and_urls_are_not_hub_model_ids(value):
    assert not is_hub_model_id(value)


@pytest.mark.parametrize(
    "ref",
    [
        "sentence_transformers.models.Transformer",
        "sentence_transformers.models.Pooling",
        "sentence_transformers.models.Normalize",
    ],
)
def test_built_in_module_types_are_allowed(ref):
    assert is_builtin_module_ref(ref)


@pytest.mark.parametrize(
    "ref",
    [
        "json.JSONDecoder",
        "fixture_type.FixtureModule",
        "sentence_transformersx.M",
        "",
        None,
    ],
)
def test_other_module_types_are_refused(ref):
    assert not is_builtin_module_ref(ref)


def test_the_cache_key_never_contains_the_credential():
    key = instance_key("openai", {"model": "m", "api_key": "secret-value-123"})
    assert "secret-value-123" not in key
    assert key.startswith("openai#")
    assert is_request_instance(key)


def test_keys_differ_by_credential_for_openai_but_not_for_huggingface():
    assert instance_key("openai", {"model": "m", "api_key": "a"}) != instance_key(
        "openai", {"model": "m", "api_key": "b"}
    )
    assert instance_key("huggingface", {"model": "m", "api_key": "a"}) == instance_key(
        "huggingface", {"model": "m", "api_key": "b"}
    )


def test_fixed_models_keep_their_plain_key():
    assert instance_key("embedding", {}) == "embedding"
    assert not is_request_instance("embedding")


def test_the_default_cap_is_small():
    assert 1 <= request_params.MAX_REQUEST_INSTANCES <= 16


def test_the_least_recently_used_request_instances_make_room():
    last_used = {"embedding": 0.0, "a#1": 10.0, "b#2": 30.0, "c#3": 20.0}
    assert keys_to_unload(last_used, cap=3) == ["a#1"]
    assert keys_to_unload(last_used, cap=2) == ["a#1", "c#3"]
    assert keys_to_unload(last_used, cap=4) == []


def test_fixed_models_are_never_unloaded_for_room():
    last_used = {"embedding": 0.0, "text_embedding": 1.0, "a#1": 5.0}
    assert keys_to_unload(last_used, cap=1) == ["a#1"]
