import runpy
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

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


def test_model_size_limit_is_inclusive():
    request_params.check_model_size([4, 6], 10)
    request_params.check_model_size([0], 10)
    with pytest.raises(RequestParamsError, match="exceeds"):
        request_params.check_model_size([4, 7], 10)


@pytest.mark.parametrize("sizes", [None, [], [1, None], [-1], [True], ["10"]])
def test_unknown_model_size_is_refused(sizes):
    with pytest.raises(RequestParamsError, match="determine"):
        request_params.check_model_size(sizes, 10)


@pytest.fixture
def hub_wrapper(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.delenv("SENTENCE_TRANSFORMERS_HOME", raising=False)
    api = Mock()
    load = Mock()

    class Loader:
        def __init__(self, *args, **kwargs):
            load(*args, **kwargs)

    # Repository file contents; other JSON files hold "{}", the rest are empty.
    contents = {"modules.json": DEFAULT_MODULES_JSON}

    def snapshot(repo_id, revision):
        return tmp_path / repo_id.replace("/", "--") / "snapshots" / revision

    def fetch(repo_id, filename, revision=None, cache_dir=None):
        # Lays the file out the way the Hub cache does: <snapshot>/<filename>.
        path = snapshot(repo_id, revision) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            contents.get(filename, "{}" if filename.endswith(".json") else "")
        )
        return str(path)

    download = Mock(side_effect=fetch)
    deps = {
        "sentence_transformers": SimpleNamespace(SentenceTransformer=Loader),
        "openai": Mock(),
        "structlog": Mock(),
        "huggingface_hub": SimpleNamespace(HfApi=lambda: api, hf_hub_download=download),
        "huggingface_hub.utils": SimpleNamespace(RepositoryNotFoundError=LookupError),
    }
    with patch.dict(sys.modules, deps):
        wrapper = runpy.run_module("app.servable_models.external_models")[
            "HuggingFaceEmbeddingModel"
        ]
        wrapper.download = download
        wrapper.contents = contents
        wrapper.snapshot = snapshot
        yield wrapper, api.model_info, load


def fetched(download):
    """The file names hf_hub_download fetched, each checked to be at "abc"."""
    for call in download.call_args_list:
        assert call.kwargs["revision"] == "abc"
    return {call.args[1] for call in download.call_args_list}


def listing(*files):
    return [SimpleNamespace(rfilename=name, size=size) for name, size in files]


@pytest.mark.parametrize(
    "failure", ["oversize", "missing size", "no metadata", "lookup"]
)
def test_hub_wrapper_refuses_before_loading(hub_wrapper, failure):
    wrapper, lookup, load = hub_wrapper
    if failure == "lookup":
        lookup.side_effect = OSError("offline")
    else:
        size = 10**15 if failure == "oversize" else None
        siblings = None if failure == "no metadata" else listing(("model.bin", size))
        lookup.return_value = SimpleNamespace(
            id="org/model", siblings=siblings, sha="abc"
        )
    with pytest.raises(RequestParamsError, match="exceeds|determine"):
        wrapper("org/model")
    lookup.assert_called_once_with("org/model", files_metadata=True)
    wrapper.download.assert_not_called()
    load.assert_not_called()


def test_hub_wrapper_loads_checked_snapshot(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 10))
    )
    wrapper("org/model")
    lookup.assert_called_once_with("org/model", files_metadata=True)
    assert fetched(wrapper.download) == {"model.safetensors"}
    load.assert_called_once_with(
        str(wrapper.snapshot("org/model", "abc")),
        local_files_only=True,
        trust_remote_code=False,
    )


def test_bare_sentence_transformer_name(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    lookup.side_effect = [
        LookupError(),
        SimpleNamespace(
            id="sentence-transformers/model",
            sha="abc",
            siblings=listing(("model.safetensors", 1)),
        ),
    ]
    wrapper("model")
    assert lookup.call_args_list[-1].args == ("sentence-transformers/model",)
    assert {call.args[0] for call in wrapper.download.call_args_list} == {
        "sentence-transformers/model"
    }
    load.assert_called_once_with(
        str(wrapper.snapshot("sentence-transformers/model", "abc")),
        local_files_only=True,
        trust_remote_code=False,
    )


def test_offline_hub_loads_from_the_local_cache_without_a_lookup(
    hub_wrapper, monkeypatch
):
    wrapper, lookup, load = hub_wrapper
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    wrapper(model="owner/name")
    lookup.assert_not_called()
    wrapper.download.assert_not_called()
    assert load.call_args.args[0] == "owner/name"
    assert load.call_args.kwargs.get("revision") is None
    assert "local_files_only" not in load.call_args.kwargs


# modules.json of sentence-transformers/all-mpnet-base-v2.
DEFAULT_MODULES_JSON = (
    '[{"idx": 0, "name": "0", "path": "", '
    '"type": "sentence_transformers.models.Transformer"}, '
    '{"idx": 1, "name": "1", "path": "1_Pooling", '
    '"type": "sentence_transformers.models.Pooling"}, '
    '{"idx": 2, "name": "2", "path": "2_Normalize", '
    '"type": "sentence_transformers.models.Normalize"}]'
)

# The file listing of sentence-transformers/all-mpnet-base-v2, the product's
# default vector-DB embedding model (Hub API, files_metadata).
DEFAULT_EMBEDDING_MODEL_FILES = [
    (".gitattributes", 1229),
    ("1_Pooling/config.json", 190),
    ("README.md", 11612),
    ("config.json", 571),
    ("config_sentence_transformers.json", 116),
    ("data_config.json", 39265),
    ("model.safetensors", 437971872),
    ("modules.json", 349),
    ("onnx/model.onnx", 435826548),
    ("onnx/model_O1.onnx", 435730180),
    ("onnx/model_O2.onnx", 435666661),
    ("onnx/model_O3.onnx", 435666516),
    ("onnx/model_O4.onnx", 217894954),
    ("onnx/model_qint8_arm64.onnx", 110124379),
    ("onnx/model_qint8_avx512.onnx", 110124379),
    ("onnx/model_qint8_avx512_vnni.onnx", 110124379),
    ("onnx/model_quint8_avx2.onnx", 110207323),
    ("openvino/openvino_model.bin", 435583684),
    ("openvino/openvino_model.xml", 432773),
    ("openvino/openvino_model_qint8_quantized.bin", 109974792),
    ("openvino/openvino_model_qint8_quantized.xml", 741875),
    ("pytorch_model.bin", 438011953),
    ("sentence_bert_config.json", 53),
    ("special_tokens_map.json", 239),
    ("tokenizer.json", 466021),
    ("tokenizer_config.json", 363),
    ("train_script.py", 13123),
    ("vocab.txt", 231536),
]


def test_the_default_embedding_model_fits_the_default_limit():
    whole_repo = sum(size for _, size in DEFAULT_EMBEDDING_MODEL_FILES)
    assert whole_repo > request_params.MAX_MODEL_BYTES
    request_params.check_model_size(
        request_params.loaded_file_sizes(
            DEFAULT_EMBEDDING_MODEL_FILES,
            request_params.module_dirs(DEFAULT_MODULES_JSON),
        )
    )


def test_only_files_a_torch_load_fetches_are_counted():
    files = [
        ("config.json", 1),
        ("model.safetensors", 10),
        ("pytorch_model.bin", 100),
        ("tf_model.h5", 1000),
        ("flax_model.msgpack", 1000),
        ("rust_model.ot", 1000),
        ("model.onnx", 1000),
        ("onnx/model.onnx", 1000),
        ("openvino/openvino_model.bin", 1000),
        ("2_Dense/model.safetensors", 7),
        ("2_Dense/pytorch_model.bin", 70),
        ("2_Dense/extra/blob.onnx", 700),
    ]
    # A module directory downloads whole; a directory no module names is not fetched.
    assert sorted(request_params.loaded_file_sizes(files, frozenset({"2_Dense"}))) == [
        1,
        7,
        10,
        70,
        700,
    ]


def test_a_module_directory_counts_every_file_it_holds():
    files = [("modules.json", 1), ("model.safetensors", 4), ("2_Dense/big.bin", 11)]
    with pytest.raises(RequestParamsError, match="exceeds"):
        request_params.check_model_size(
            request_params.loaded_file_sizes(files, frozenset({"2_Dense"})), 10
        )
    # The same file outside any module directory is never downloaded.
    request_params.check_model_size(request_params.loaded_file_sizes(files), 10)


@pytest.mark.parametrize(
    ("text", "dirs"),
    [
        ('[{"idx": 0, "path": ""}, {"idx": 1, "path": "1_Pooling/"}]', {"1_Pooling"}),
        ("[]", set()),
    ],
)
def test_module_dirs_come_from_modules_json(text, dirs):
    assert request_params.module_dirs(text) == dirs


@pytest.mark.parametrize("text", ["not json", "{}", '[{"idx": 0}]', "[1]"])
def test_unreadable_modules_json_is_refused(text):
    with pytest.raises(RequestParamsError, match="determine"):
        request_params.module_dirs(text)


def test_torch_weights_count_when_there_is_no_safetensors_file():
    files = [("config.json", 1), ("pytorch_model.bin", 100)]
    assert sorted(request_params.loaded_file_sizes(files)) == [1, 100]
    sharded = [
        ("model.safetensors.index.json", 1),
        ("model-00001-of-00002.safetensors", 5),
        ("pytorch_model-00001-of-00002.bin", 50),
    ]
    assert sorted(request_params.loaded_file_sizes(sharded)) == [1, 5]


def test_oversized_loaded_weights_are_still_refused():
    files = [("config.json", 1), ("model.safetensors", 11), ("onnx/model.onnx", 1)]
    with pytest.raises(RequestParamsError, match="exceeds"):
        request_params.check_model_size(request_params.loaded_file_sizes(files), 10)


def test_hub_wrapper_fetches_exactly_the_counted_files(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="sentence-transformers/all-mpnet-base-v2",
        sha="abc",
        siblings=listing(*DEFAULT_EMBEDDING_MODEL_FILES),
    )
    wrapper("all-mpnet-base-v2")
    counted = {
        name
        for name, _ in request_params.files_to_fetch(
            DEFAULT_EMBEDDING_MODEL_FILES,
            request_params.module_dirs(DEFAULT_MODULES_JSON),
        )
    }
    assert fetched(wrapper.download) == counted
    assert "model.safetensors" in counted and "1_Pooling/config.json" in counted
    assert not {"pytorch_model.bin", "onnx/model.onnx"} & counted
    load.assert_called_once_with(
        str(wrapper.snapshot("sentence-transformers/all-mpnet-base-v2", "abc")),
        local_files_only=True,
        trust_remote_code=False,
    )


def test_a_config_selected_weight_format_is_not_fetched(hub_wrapper):
    # sentence_bert_config.json asks the loader for the TensorFlow weights,
    # which the count leaves out; the load reads only the fetched files.
    wrapper, lookup, load = hub_wrapper
    wrapper.contents["sentence_bert_config.json"] = (
        '{"max_seq_length": 128, "model_args": {"from_tf": true}}'
    )
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("sentence_bert_config.json", 60),
            ("config.json", 1),
            ("model.safetensors", 10),
            ("tf_model.h5", 10**15),
        ),
    )
    wrapper("org/model")
    assert "tf_model.h5" not in fetched(wrapper.download)
    assert load.call_args.args == (str(wrapper.snapshot("org/model", "abc")),)
    assert load.call_args.kwargs["local_files_only"] is True


@pytest.mark.parametrize("path", ["*", "1_Pooling*", "blob/[ab]", "x?", "..", "a/./b"])
def test_a_module_path_that_is_not_one_directory_is_refused(path):
    text = f'[{{"idx": 0, "path": ""}}, {{"idx": 1, "path": "{path}"}}]'
    with pytest.raises(RequestParamsError, match="determine"):
        request_params.module_dirs(text)


def test_hub_wrapper_refuses_a_glob_module_path(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    wrapper.contents["modules.json"] = (
        '[{"idx": 0, "name": "0", "path": "", '
        '"type": "sentence_transformers.models.Transformer"}, '
        '{"idx": 1, "name": "1", "path": "bl*", '
        '"type": "sentence_transformers.models.Pooling"}]'
    )
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("model.safetensors", 10),
            ("blob/huge.bin", 10**15),
        ),
    )
    with pytest.raises(RequestParamsError, match="determine"):
        wrapper("org/model")
    assert fetched(wrapper.download) == {"modules.json"}
    load.assert_not_called()


def test_a_tokenizer_from_another_repository_is_refused(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    wrapper.contents["1_Pooling/sentence_bert_config.json"] = (
        '{"tokenizer_name_or_path": "other/repo"}'
    )
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("model.safetensors", 10),
            ("1_Pooling/sentence_bert_config.json", 40),
        ),
    )
    with pytest.raises(RequestParamsError, match="tokenizer"):
        wrapper("org/model")
    load.assert_not_called()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("sentence_bert_config.json", True),
        ("2_Dense/sentence_xlm-roberta_config.json", True),
        ("config_sentence_transformers.json", False),
        ("config.json", False),
    ],
)
def test_sbert_config_names(name, expected):
    assert request_params.is_sbert_config(name) is expected


def test_files_without_a_name_are_refused():
    with pytest.raises(RequestParamsError, match="determine"):
        request_params.files_to_fetch([("", 1), ("config.json", 1)])


def test_a_model_refusal_keeps_its_reason_in_the_422_answer():
    refusal = SimpleNamespace(
        status_code=422, detail="Hub model size 11 exceeds the 10-byte limit"
    )
    assert request_params.validation_error_detail(refusal) == refusal.detail
    assert (
        request_params.validation_error_detail(
            SimpleNamespace(status_code=422, detail=[{"loc": ["body"]}])
        )
        == "Validation error"
    )
    assert request_params.validation_error_detail(ValueError("x")) == "Validation error"


def test_transformers_offline_alone_loads_from_the_local_cache(
    hub_wrapper, monkeypatch
):
    wrapper, lookup, load = hub_wrapper
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    wrapper(model="owner/name")
    lookup.assert_not_called()
    wrapper.download.assert_not_called()
    assert load.call_args.args[0] == "owner/name"
    assert load.call_args.kwargs.get("revision") is None


def test_an_oversized_module_directory_refuses_before_loading(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=[
            SimpleNamespace(rfilename="modules.json", size=300),
            SimpleNamespace(rfilename="model.safetensors", size=10),
            SimpleNamespace(rfilename="1_Pooling/huge.bin", size=10**15),
        ],
    )
    with pytest.raises(RequestParamsError, match="exceeds"):
        wrapper("org/model")
    assert fetched(wrapper.download) == {"modules.json"}
    load.assert_not_called()
