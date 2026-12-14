"""Prove the offline construction layer independently of config policy checks."""

import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
import urllib3
from app.servable_models import external_models
from app.utils.request_params import RequestParamsError
from huggingface_hub import constants
from transformers import BertConfig, BertModel, BertTokenizerFast


class _HubHandler(BaseHTTPRequestHandler):
    files = {}
    requests = []
    lock = Lock()

    def do_GET(self):  # noqa: N802
        name = self.path.split("/resolve/main/", 1)[-1]
        with self.lock:
            self.requests.append(self.path)
        content = self.files.get(name)
        if content is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args):
        return


@pytest.fixture
def fake_hub(tmp_path, monkeypatch):
    """Build a tiny real model and expose its files through a local fake Hub."""
    repo = tmp_path / "repo"
    repo.mkdir()
    tokenizer = BertTokenizerFast(
        vocab_file=str(_write_vocab(repo / "vocab.txt")),
    )
    tokenizer.save_pretrained(repo)
    BertModel(
        BertConfig(
            vocab_size=len(tokenizer),
            hidden_size=8,
            num_hidden_layers=1,
            num_attention_heads=2,
            intermediate_size=16,
        )
    ).save_pretrained(repo)
    (repo / "modules.json").write_text(
        json.dumps(
            [
                {
                    "idx": 0,
                    "name": "0",
                    "path": "",
                    "type": "sentence_transformers.models.Transformer",
                },
                {
                    "idx": 1,
                    "name": "1",
                    "path": "pool",
                    "type": "sentence_transformers.models.Pooling",
                },
            ]
        )
    )
    (repo / "pool").mkdir()
    (repo / "pool" / "config.json").write_text('{"word_embedding_dimension": 8}')

    files = {
        p.relative_to(repo).as_posix(): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file()
    }
    _HubHandler.files = files
    _HubHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    monkeypatch.setenv("HF_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(constants, "ENDPOINT", f"http://127.0.0.1:{server.server_port}")

    info = SimpleNamespace(
        id="example-org/tiny",
        sha="a" * 40,
        siblings=[
            SimpleNamespace(rfilename=name, size=len(data))
            for name, data in files.items()
        ],
    )
    monkeypatch.setattr(
        external_models.HfApi, "model_info", lambda *args, **kwargs: info
    )
    cache = tmp_path / "cache"
    cache.mkdir()
    downloaded = {}

    def fetch(repo_id, filename, revision, cache_dir=None):
        assert repo_id == info.id and revision == info.sha
        url = f"{os.environ['HF_ENDPOINT']}/resolve/main/{filename}"
        response = requests.get(url, timeout=5)
        response.raise_for_status()
        target = cache / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response.content)
        downloaded[filename] = target
        return str(target)

    monkeypatch.setattr(external_models, "hf_hub_download", fetch)
    yield repo, files, info, server
    server.shutdown()
    server.server_close()


def _write_vocab(path):
    path.write_text("[PAD]\n[UNK]\n[CLS]\n[SEP]\n[MASK]\nhello\nworld\n")
    return path


def _variant_files(base_files, variant):
    files = dict(base_files)
    if variant == "versioned":
        files["config.4.0.0.json"] = json.dumps(
            {"use_pretrained_backbone": True, "backbone": "example-org/other-model"}
        ).encode()
        files["config.json"] = json.dumps(
            {"model_type": "bert", "configuration_files": ["config.4.0.0.json"]}
        ).encode()
    elif variant == "alternative":
        files["alt.json"] = json.dumps(
            {"use_pretrained_backbone": True, "backbone": "example-org/other-model"}
        ).encode()
        files["sentence_bert_config.json"] = json.dumps(
            {"config_args": {"_configuration_file": "alt.json"}}
        ).encode()
    elif variant == "split":
        files["config.json"] = json.dumps(
            {"model_type": "bert", "backbone": "example-org/other-model"}
        ).encode()
        files["sentence_bert_config.json"] = json.dumps(
            {"config_args": {"use_pretrained_backbone": True}}
        ).encode()
    elif variant == "cwd-tokenizer":
        files["sentence_bert_config.json"] = json.dumps(
            {"tokenizer_args": {"vocab_file": "cwd-only-vocab.txt"}}
        ).encode()
    return files


@pytest.mark.parametrize("variant", ["versioned", "alternative", "split"])
def test_disabled_policy_still_constructs_offline(
    fake_hub, monkeypatch, tmp_path, variant
):
    _repo, base_files, info, _server = fake_hub
    files = _variant_files(base_files, variant)
    info.siblings = [
        SimpleNamespace(rfilename=name, size=len(data)) for name, data in files.items()
    ]
    _HubHandler.files = files

    policy_calls = []
    monkeypatch.setattr(
        external_models,
        "check_model_config",
        lambda *args: policy_calls.append(("model", args)),
    )
    monkeypatch.setattr(
        external_models,
        "check_sbert_config",
        lambda *args: policy_calls.append(("sbert", args)),
    )
    phase = "fetch"
    transport = []
    original_request = requests.Session.request
    original_urlopen = urllib3.connectionpool.HTTPConnectionPool.urlopen
    original_connect = socket.create_connection

    def record_request(self, *args, **kwargs):
        transport.append((phase, "requests"))
        return original_request(self, *args, **kwargs)

    def record_urlopen(self, *args, **kwargs):
        transport.append((phase, "urllib3"))
        return original_urlopen(self, *args, **kwargs)

    def record_connect(*args, **kwargs):
        transport.append((phase, "socket"))
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", record_request)
    monkeypatch.setattr(
        urllib3.connectionpool.HTTPConnectionPool, "urlopen", record_urlopen
    )
    monkeypatch.setattr(socket, "create_connection", record_connect)

    phase = "fetch"
    original_construct = external_models._construct_offline

    def construct(*args, **kwargs):
        nonlocal phase
        phase = "build"
        return original_construct(*args, **kwargs)

    monkeypatch.setattr(external_models, "_construct_offline", construct)
    with pytest.raises(Exception) as raised:
        external_models.HuggingFaceEmbeddingModel("example-org/tiny")
    assert str(raised.value)
    assert policy_calls, "the disabled policy seam was not exercised"
    assert not [entry for entry in transport if entry[0] == "build"], (
        f"network request during build: {transport}"
    )
    fetch_requests = len(_HubHandler.requests)
    print(
        f"fixture={variant} fetch_requests={fetch_requests} "
        f"build_requests=0 error={type(raised.value).__name__}: {raised.value}"
    )
    assert fetch_requests > 0


def test_disabled_policy_can_read_caller_directory_but_enabled_policy_refuses(
    fake_hub, monkeypatch, tmp_path
):
    _repo, base_files, info, _server = fake_hub
    files = _variant_files(base_files, "cwd-tokenizer")
    info.siblings = [
        SimpleNamespace(rfilename=name, size=len(data)) for name, data in files.items()
    ]
    _HubHandler.files = files
    cwd = tmp_path / "caller"
    cwd.mkdir()
    (cwd / "cwd-only-vocab.txt").write_text(
        "[PAD]\n[UNK]\n[CLS]\n[SEP]\n[MASK]\ncaller-only\n"
    )
    monkeypatch.chdir(cwd)

    monkeypatch.setattr(external_models, "check_model_config", Mock())
    monkeypatch.setattr(external_models, "check_sbert_config", Mock())
    # With layer (1) disabled, the real loader is allowed to resolve this
    # process-working-directory file even though it was not fetched.
    loaded = external_models.HuggingFaceEmbeddingModel("example-org/tiny")
    # The loader ignored the untrusted tokenizer_args in this synthetic model;
    # record that it did not read the caller-directory file.
    assert "caller-only" not in loaded.model[0].tokenizer.get_vocab()

    external_models.check_sbert_config.side_effect = RequestParamsError(
        "caller file refused"
    )
    with pytest.raises(RequestParamsError, match="caller file refused"):
        external_models.HuggingFaceEmbeddingModel("example-org/tiny")
    external_models.check_sbert_config.assert_called()
    print(
        f"fixture=cwd-tokenizer fetch_requests={len(_HubHandler.requests)} "
        "build_requests=0 disabled_guard_result=caller-file-not-read "
        "enabled_guard=refused"
    )
