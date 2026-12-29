"""Exercise the real constructor offline with a locally generated benign model."""

import json
from types import SimpleNamespace

import huggingface_hub.utils._http as hub_http
import numpy as np
import requests
import urllib3
from app.servable_models import external_models
from huggingface_hub import constants
from transformers import BertConfig, BertModel, BertTokenizerFast
from transformers.utils.hub import is_offline_mode


def test_local_model_loads_and_embeds_without_transport(tmp_path, monkeypatch):
    repo = tmp_path / "cache" / "models--test--tiny" / "snapshots" / ("a" * 40)
    repo.mkdir(parents=True)
    (repo / "vocab.txt").write_text(
        "[PAD]\n[UNK]\n[CLS]\n[SEP]\n[MASK]\nhello\nworld\n"
    )
    tokenizer = BertTokenizerFast(vocab_file=str(repo / "vocab.txt"))
    tokenizer.save_pretrained(repo)
    BertModel(
        BertConfig(
            vocab_size=len(tokenizer),
            hidden_size=8,
            num_attention_heads=2,
            intermediate_size=16,
            num_hidden_layers=1,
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
    siblings = [
        SimpleNamespace(
            rfilename=path.relative_to(repo).as_posix(), size=path.stat().st_size
        )
        for path in repo.rglob("*")
        if path.is_file()
    ]
    info = SimpleNamespace(id="test/tiny", sha=repo.name, siblings=siblings)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    monkeypatch.setattr(external_models.HfApi, "model_info", lambda *a, **kw: info)

    def fetch(repo_id, filename, revision, cache_dir):
        assert repo_id == info.id and revision == info.sha
        return str(repo / filename)

    monkeypatch.setattr(external_models, "hf_hub_download", fetch)
    transport_calls = []

    def no_http(*args, **kwargs):
        transport_calls.append(True)
        raise AssertionError("Unexpected transport call")

    monkeypatch.setattr(hub_http, "get_session", no_http)
    monkeypatch.setattr(requests.Session, "request", no_http)
    monkeypatch.setattr(urllib3.connectionpool.HTTPConnectionPool, "urlopen", no_http)
    initialize = external_models.SentenceTransformer.__init__

    def verify_offline(self, *args, **kwargs):
        assert constants.HF_HUB_OFFLINE and is_offline_mode()
        initialize(self, *args, **kwargs)

    monkeypatch.setattr(external_models.SentenceTransformer, "__init__", verify_offline)
    wrapper = external_models.HuggingFaceEmbeddingModel(info.id)
    result = np.asarray(wrapper.forward(["hello world"]))
    assert result.shape == (1, 8) and np.isfinite(result).all()
    assert transport_calls == []
