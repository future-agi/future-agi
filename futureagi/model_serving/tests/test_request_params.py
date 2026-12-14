import errno
import gc
import hashlib
import json
import os
import runpy
import shutil
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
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
        repo = tmp_path / f"models--{repo_id.replace('/', '--')}"
        return repo / "snapshots" / revision

    def fetch(repo_id, filename, revision=None, cache_dir=None):
        # Lays the file out the way the Hub cache does: the content in
        # <repo>/blobs/<etag>, and <snapshot>/<filename> a relative symlink
        # to it (../../blobs/<etag> for a root file).
        data = contents.get(filename, "{}" if filename.endswith(".json") else "")
        etag = hashlib.sha256(f"{filename}\0{data}".encode()).hexdigest()
        blob = snapshot(repo_id, revision).parent.parent / "blobs" / etag
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_text(data)
        path = snapshot(repo_id, revision) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        depth = len(PurePosixPath(filename).parts)
        path.symlink_to(Path(*[".."] * (depth + 1), "blobs", etag))
        return str(path)

    download = Mock(side_effect=fetch)
    deps = {
        "sentence_transformers": SimpleNamespace(SentenceTransformer=Loader),
        "openai": Mock(),
        "structlog": Mock(),
        "huggingface_hub": SimpleNamespace(
            HfApi=lambda: api,
            hf_hub_download=download,
            constants=SimpleNamespace(HF_HUB_OFFLINE=False),
        ),
        "huggingface_hub.utils": SimpleNamespace(
            RepositoryNotFoundError=LookupError,
            _http=SimpleNamespace(
                _GLOBAL_BACKEND_FACTORY=None, configure_http_backend=Mock()
            ),
        ),
        "transformers.utils": SimpleNamespace(
            hub=SimpleNamespace(_is_offline_mode=False)
        ),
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


def test_hub_wrapper_loads_only_the_checked_files_from_an_isolated_directory(
    hub_wrapper,
):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 10))
    )
    instance = wrapper("org/model")
    lookup.assert_called_once_with("org/model", files_metadata=True)
    assert fetched(wrapper.download) == {"model.safetensors"}
    load.assert_called_once()
    assert load.call_args.kwargs == {
        "local_files_only": True,
        "trust_remote_code": False,
    }
    staged = Path(load.call_args.args[0])
    assert staged != wrapper.snapshot("org/model", "abc")
    assert {
        path.relative_to(staged).as_posix()
        for path in staged.rglob("*")
        if path.is_file()
    } == {"model.safetensors"}
    assert staged.is_dir()
    del instance
    gc.collect()
    assert not staged.exists()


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
    instance = wrapper("model")
    assert lookup.call_args_list[-1].args == ("sentence-transformers/model",)
    assert {call.args[0] for call in wrapper.download.call_args_list} == {
        "sentence-transformers/model"
    }
    load.assert_called_once()
    assert load.call_args.kwargs == {
        "local_files_only": True,
        "trust_remote_code": False,
    }
    assert Path(load.call_args.args[0]) != wrapper.snapshot(
        "sentence-transformers/model", "abc"
    )
    del instance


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
        ('[{"idx": 0, "path": ""}, {"idx": 1, "path": "1_Pooling"}]', {"1_Pooling"}),
        (
            '[{"idx": 1, "path": "1_Pooling"}, {"idx": 2, "path": "a/b"}]',
            {"1_Pooling", "a/b"},
        ),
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
    instance = wrapper("all-mpnet-base-v2")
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
    load.assert_called_once()
    staged = Path(load.call_args.args[0])
    assert staged != wrapper.snapshot("sentence-transformers/all-mpnet-base-v2", "abc")
    assert {
        path.relative_to(staged).as_posix()
        for path in staged.rglob("*")
        if path.is_file()
    } == counted
    assert load.call_args.kwargs == {
        "local_files_only": True,
        "trust_remote_code": False,
    }
    del instance


def test_staging_directory_is_cleaned_when_loading_fails(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 10))
    )

    def fail_loading(directory, **kwargs):
        assert Path(directory).is_dir()
        raise RuntimeError("loader failed")

    load.side_effect = fail_loading
    with pytest.raises(RuntimeError, match="loader failed"):
        wrapper("org/model")

    staged = Path(load.call_args.args[0])
    assert not staged.exists()
    assert (wrapper.snapshot("org/model", "abc") / "model.safetensors").is_file()


def test_stale_tensorflow_weight_is_not_visible_to_the_checked_load(hub_wrapper):
    # Even for a valid config, an old, uncounted file must not be visible to
    # the constructor. The separate loader-policy test covers refusal of from_tf.
    wrapper, lookup, load = hub_wrapper
    wrapper.contents["sentence_bert_config.json"] = '{"max_seq_length": 128}'
    shared_snapshot = wrapper.snapshot("org/model", "abc")
    shared_snapshot.mkdir(parents=True, exist_ok=True)
    stale_weight = shared_snapshot / "tf_model.h5"
    stale_blob = shared_snapshot.parent.parent / "blobs" / "stale-tf-model.h5"
    stale_blob.parent.mkdir(parents=True, exist_ok=True)
    stale_blob.write_text("stale uncounted TensorFlow weights")
    stale_weight.symlink_to(stale_blob)
    checked_names = {
        "modules.json",
        "sentence_bert_config.json",
        "config.json",
        "model.safetensors",
        "1_Pooling/config.json",
    }
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("sentence_bert_config.json", 60),
            ("config.json", 1),
            ("model.safetensors", 10),
            ("1_Pooling/config.json", 10),
            ("tf_model.h5", 10**15),
        ),
    )

    def inspect_loader_directory(directory, **kwargs):
        staged = Path(directory)
        assert staged != shared_snapshot
        assert {
            path.relative_to(staged).as_posix()
            for path in staged.rglob("*")
            if path.is_file()
        } == checked_names
        assert not (staged / "tf_model.h5").exists()
        with pytest.raises(FileNotFoundError):
            (staged / "tf_model.h5").read_bytes()
        assert kwargs["local_files_only"] is True
        assert kwargs["trust_remote_code"] is False

    load.side_effect = inspect_loader_directory
    instance = wrapper("org/model")
    assert fetched(wrapper.download) == checked_names
    staged = Path(load.call_args.args[0])
    del instance
    gc.collect()
    assert not staged.exists()
    assert stale_weight.is_symlink()
    assert stale_blob.read_text() == "stale uncounted TensorFlow weights"


@pytest.mark.parametrize(
    "path", ["*", "1_Pooling*", "blob/[ab]", "x?", "a/./b", ".", "1_Pooling/", "a//b"]
)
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


def modules_json(*paths):
    return json.dumps(
        [
            {"idx": idx, "name": str(idx), "path": path, "type": "x"}
            for idx, path in enumerate(paths)
        ]
    )


@pytest.mark.parametrize(
    "path",
    [
        "/1_Pooling",
        "/etc",
        "..",
        "../other-model",
        "1_Pooling/../..",
        "C:/models",
        "C:models",
        "//server/share",
        "\\\\server\\share",
        "1_Pooling\\..\\..",
    ],
)
def test_a_module_path_outside_the_repository_is_refused_not_normalised(path):
    with pytest.raises(RequestParamsError, match="outside the model repository"):
        request_params.module_dirs(modules_json("", path))


def test_hub_wrapper_refuses_an_absolute_module_path(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    wrapper.contents["modules.json"] = modules_json("", "/1_Pooling")
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("model.safetensors", 10),
            ("1_Pooling/config.json", 10),
        ),
    )
    with pytest.raises(RequestParamsError, match="outside the model repository"):
        wrapper("org/model")
    assert fetched(wrapper.download) == {"modules.json"}
    load.assert_not_called()


@pytest.mark.parametrize(
    "planted",
    [
        # A module directory that holds a fetched file: refused before any
        # file is written through the link.
        "1_Pooling",
        # A module directory with no fetched files: refused by the check of
        # every module path after staging.
        "2_Normalize",
    ],
)
def test_a_symlink_in_the_staged_tree_pointing_outside_is_refused(
    hub_wrapper, tmp_path, monkeypatch, planted
):
    wrapper, lookup, load = hub_wrapper
    outside = tmp_path / "outside"
    outside.mkdir()
    staged_dirs = []
    real_temporary_directory = tempfile.TemporaryDirectory

    class PlantedTemporaryDirectory(real_temporary_directory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            staged_dirs.append(Path(self.name))
            os.symlink(outside, os.path.join(self.name, planted))

    monkeypatch.setattr(tempfile, "TemporaryDirectory", PlantedTemporaryDirectory)
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("model.safetensors", 10),
            ("1_Pooling/config.json", 10),
        ),
    )
    with pytest.raises(RequestParamsError, match="outside the model repository"):
        wrapper("org/model")
    load.assert_not_called()
    assert list(outside.iterdir()) == []
    assert len(staged_dirs) == 1 and not staged_dirs[0].exists()


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        ({"model_args": {"subfolder": "../snapshots/x"}}, "subfolder"),
        ({"model_args": {"weights_name": "/etc/model.bin"}}, "outside"),
        ({"model_args": {"weights_name": "C:model.bin"}}, "outside"),
        ({"model_args": {"weights_name": ".."}}, "outside"),
        ({"model_args": {"weights_name": "a\\b"}}, "outside"),
        ({"tokenizer_args": {"vocab": "http://example.com/vocab.txt"}}, "outside"),
        ({"config_args": {"extra": {"deep": ["ok", "x/../../y"]}}}, "outside"),
        ({"model_args": {"adapter_kwargs": {"revision": "main"}}}, "revision"),
        ({"cache_dir": "x"}, "cache_dir"),
    ]
    + [
        ({"model_args": {key: True}}, key)
        for key in sorted(request_params.DENIED_SBERT_CONFIG_KEYS)
    ],
)
def test_a_sentence_config_pointing_the_loader_elsewhere_is_refused(config, reason):
    with pytest.raises(RequestParamsError, match=reason):
        request_params.check_sbert_config(json.dumps(config))


def test_an_ordinary_sentence_config_is_accepted(tmp_path):
    request_params.check_sbert_config(
        json.dumps(
            {
                "max_seq_length": 384,
                "do_lower_case": False,
                "backend": "torch",
                "model_args": {},
                "tokenizer_args": {},
                "config_args": {},
            }
        ),
        tmp_path,
    )


@pytest.mark.parametrize(
    "config",
    [
        {"model_args": {"from_tf": True}},
        {"model_args": {"from_tf": False}},
        {"model_args": {"device_map": "cuda:0"}},
        {
            "model_args": {
                "quantization_config": {
                    "bnb_4bit_compute_dtype": "torch.bfloat16",
                    "llm_int8_skip_modules": ["lm_head", "v1.5"],
                }
            }
        },
        {"config_args": {"id2label": {"0": "NEG"}}},
    ],
)
def test_loader_selection_and_nested_loader_arguments_are_refused(config):
    with pytest.raises(RequestParamsError, match="unsupported loader argument"):
        request_params.check_sbert_config(json.dumps(config))


def test_a_sentence_config_value_resolving_outside_the_staged_tree_is_refused(
    tmp_path,
):
    root = tmp_path / "staged"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    (root / "escape").symlink_to(tmp_path / "outside")
    text = json.dumps({"model_args": {"weights_name": "escape"}})
    with pytest.raises(RequestParamsError, match="outside"):
        request_params.check_sbert_config(text, root)


def test_hub_wrapper_refuses_a_sentence_config_with_a_subfolder(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    wrapper.contents["sentence_bert_config.json"] = json.dumps(
        {"model_args": {"subfolder": "../snapshots/x"}}
    )
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(("sentence_bert_config.json", 60), ("model.safetensors", 10)),
    )
    with pytest.raises(RequestParamsError, match="subfolder"):
        wrapper("org/model")
    load.assert_not_called()


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (
            {"use_pretrained_backbone": True, "backbone": "microsoft/resnet-50"},
            "backbone",
        ),
        ({"use_pretrained_backbone": True, "backbone": None}, "backbone"),
        (
            {"use_pretrained_backbone": False, "backbone": "microsoft/resnet-50"},
            "backbone",
        ),
        ({"trust_remote_code": True}, "code"),
        ({"auto_map": {"AutoModel": "modeling.Model"}}, "code"),
        ({"text_config": {"auto_map": {"AutoModel": "modeling.Model"}}}, "code"),
    ],
)
def test_a_model_config_asking_for_outside_code_or_weights_is_refused(config, reason):
    with pytest.raises(RequestParamsError, match=reason):
        request_params.check_model_config(json.dumps(config))


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"model_type": "bert", "trust_remote_code": False},
        {"model_type": "not-a-known-type"},
    ],
)
def test_an_ordinary_model_config_is_accepted(config):
    request_params.check_model_config(json.dumps(config))


@pytest.mark.parametrize("text", ["not json", "[1]", '"x"'])
def test_a_malformed_model_config_is_refused(text):
    with pytest.raises(RequestParamsError, match="Cannot determine"):
        request_params.check_model_config(text)


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        ("config.json", '{"auto_map": {"AutoModel": "m.M"}}', "code"),
        ("1_Pooling/config.json", '{"trust_remote_code": true}', "code"),
        (
            "config.json",
            '{"use_pretrained_backbone": true, "backbone": "other/repo"}',
            "backbone",
        ),
        ("config.json", "not json", "Cannot determine"),
        pytest.param(
            "config.json",
            "{" + " " * request_params.MAX_MODULES_JSON_BYTES + "}",
            "Cannot determine",
            id="oversized-config.json",
        ),
    ],
)
def test_hub_wrapper_checks_every_fetched_config_json(hub_wrapper, name, text, reason):
    wrapper, lookup, load = hub_wrapper
    wrapper.contents[name] = text
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("config.json", 1),
            ("model.safetensors", 10),
            ("1_Pooling/config.json", 10),
        ),
    )
    with pytest.raises(RequestParamsError, match=reason):
        wrapper("org/model")
    load.assert_not_called()


def _age(path, hours):
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def test_stale_staging_directories_are_swept_once_per_process(hub_wrapper, tmp_path):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 10))
    )
    repo = wrapper.snapshot("org/model", "abc").parent.parent
    repo.mkdir(parents=True)
    stale = repo / ".model-serving-load-stale"
    (stale / "1_Pooling").mkdir(parents=True)
    (stale / "1_Pooling" / "config.json").write_text("{}")
    _age(stale, 48)
    fresh = repo / ".model-serving-load-fresh"
    fresh.mkdir()
    _age(fresh, 1)
    unrelated = repo / "not-a-staging-dir"
    unrelated.mkdir()
    _age(unrelated, 48)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = repo / ".model-serving-load-link"
    link.symlink_to(outside)
    _age(link, 48)
    plain_file = repo / ".model-serving-load-file"
    plain_file.write_text("x")
    _age(plain_file, 48)
    other_root = tmp_path / ".model-serving-load-cache-root"
    other_root.mkdir()
    _age(other_root, 48)

    first = wrapper("org/model")
    assert not stale.exists()
    assert fresh.is_dir() and unrelated.is_dir() and other_root.is_dir()
    assert link.is_symlink() and (outside / "keep.txt").read_text() == "keep"
    assert plain_file.is_file()

    # The sweep runs once per folder per process, not on every load.
    later = repo / ".model-serving-load-later"
    later.mkdir()
    _age(later, 48)
    second = wrapper("org/model")
    assert later.is_dir()
    del first, second


def test_the_staging_age_limit_comes_from_the_environment(hub_wrapper, monkeypatch):
    wrapper, lookup, load = hub_wrapper
    monkeypatch.setenv("MODEL_SERVING_STAGING_MAX_AGE_HOURS", "0.5")
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 10))
    )
    repo = wrapper.snapshot("org/model", "abc").parent.parent
    hour_old = repo / ".model-serving-load-hour-old"
    hour_old.mkdir(parents=True)
    _age(hour_old, 1)
    instance = wrapper("org/model")
    assert not hour_old.exists()
    del instance


def test_a_failed_sweep_does_not_fail_the_load(hub_wrapper, monkeypatch):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 10))
    )
    repo = wrapper.snapshot("org/model", "abc").parent.parent
    stale = repo / ".model-serving-load-stale"
    stale.mkdir(parents=True)
    _age(stale, 48)

    real_rmtree = shutil.rmtree

    def refuse_stale(path, *args, **kwargs):
        if Path(path).name == stale.name:
            raise PermissionError(errno.EACCES, "denied", path)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", refuse_stale)
    instance = wrapper("org/model")
    load.assert_called_once()
    assert stale.is_dir()
    del instance


def _no_hardlinks(monkeypatch):
    def link(source, destination, *args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", link)


@pytest.mark.parametrize("hardlinks", [True, False])
def test_a_staged_name_collision_is_refused_not_overwritten(
    hub_wrapper, monkeypatch, hardlinks
):
    wrapper, lookup, load = hub_wrapper
    if not hardlinks:
        _no_hardlinks(monkeypatch)
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(("model.safetensors", 10), ("model.safetensors", 10)),
    )
    with pytest.raises(RequestParamsError, match="collide"):
        wrapper("org/model")
    load.assert_not_called()


def _staged_files(load):
    staged = Path(load.call_args.args[0])
    return staged, {
        path.relative_to(staged).as_posix(): path
        for path in staged.rglob("*")
        if path.is_file()
    }


def test_staged_files_are_hardlinks_to_the_resolved_hub_blobs(hub_wrapper):
    wrapper, lookup, load = hub_wrapper
    lookup.return_value = SimpleNamespace(
        id="org/model",
        sha="abc",
        siblings=listing(
            ("modules.json", 300),
            ("model.safetensors", 10),
            ("1_Pooling/config.json", 10),
        ),
    )
    instance = wrapper("org/model")
    snapshot = wrapper.snapshot("org/model", "abc")
    assert os.readlink(snapshot / "model.safetensors").startswith("../../blobs/")
    assert os.readlink(snapshot / "1_Pooling" / "config.json").startswith(
        "../../../blobs/"
    )
    staged, files = _staged_files(load)
    assert set(files) == {"modules.json", "model.safetensors", "1_Pooling/config.json"}
    for name, path in files.items():
        assert not path.is_symlink()
        assert os.path.samefile(path, snapshot / name)
    blob = (snapshot / "model.safetensors").resolve()
    del instance
    gc.collect()
    assert not staged.exists()
    assert blob.is_file() and (snapshot / "model.safetensors").is_symlink()


def test_staged_files_are_copied_where_hardlinks_are_unsupported(
    hub_wrapper, monkeypatch
):
    wrapper, lookup, load = hub_wrapper
    _no_hardlinks(monkeypatch)
    wrapper.contents["model.safetensors"] = "weights"
    lookup.return_value = SimpleNamespace(
        id="org/model", sha="abc", siblings=listing(("model.safetensors", 7))
    )
    instance = wrapper("org/model")
    snapshot = wrapper.snapshot("org/model", "abc")
    staged, files = _staged_files(load)
    copy = files["model.safetensors"]
    assert not copy.is_symlink()
    assert not os.path.samefile(copy, snapshot / "model.safetensors")
    assert copy.read_text() == "weights"
    blob = (snapshot / "model.safetensors").resolve()
    del instance
    gc.collect()
    assert not staged.exists()
    assert blob.read_text() == "weights"
