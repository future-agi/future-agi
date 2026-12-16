"""Tests for optional chromadb guard in ee.experiments.src.agent.tags and vectordb-chroma exclusion."""

from __future__ import annotations

import builtins
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.requires_ee

FUTUREAGI_DIR = Path(__file__).resolve().parents[4]


def test_tags_module_imports_without_chromadb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Module import must succeed even when chromadb is absent."""
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "chromadb" or name.startswith("chromadb."):
            raise ModuleNotFoundError("No module named 'chromadb'", name="chromadb")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.delitem(sys.modules, "chromadb", raising=False)
    monkeypatch.delitem(sys.modules, "ee.experiments.src.agent.tags", raising=False)
    with patch.object(builtins, "__import__", side_effect=fake_import):
        module = importlib.import_module("ee.experiments.src.agent.tags")

    assert hasattr(module, "Tags")


def test_tags_init_raises_actionable_importerror_when_chromadb_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Instantiating Tags without chromadb raises ImportError naming the vectordb-chroma extra."""
    from ee.experiments.src.agent import tags

    real_import_module = importlib.import_module

    def fake_import_module(name: str, package: str | None = None):
        if name == "chromadb" or name.startswith("chromadb."):
            raise ModuleNotFoundError("No module named 'chromadb'", name="chromadb")
        return real_import_module(name, package)

    monkeypatch.delitem(sys.modules, "chromadb", raising=False)
    with (
        patch.object(importlib, "import_module", side_effect=fake_import_module),
        patch.object(tags, "OpenAI") as openai_cls,
        patch.object(tags, "get_embedding_model") as get_embed,
        pytest.raises(ImportError, match="vectordb-chroma"),
    ):
        tags.Tags({"id": "metric_1", "eval_instructions": "Be concise."})

    openai_cls.assert_not_called()
    get_embed.assert_not_called()


def test_tags_init_uses_chromadb_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When chromadb is present, Tags initializes its client and collection cleanly."""
    from ee.experiments.src.agent import tags

    collection = MagicMock()
    chroma_client = MagicMock()
    chroma_client.get_or_create_collection.return_value = collection
    fake_chromadb = SimpleNamespace(Client=MagicMock(return_value=chroma_client))

    monkeypatch.setitem(sys.modules, "chromadb", fake_chromadb)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    with (
        patch.object(tags, "OpenAI") as openai_cls,
        patch.object(tags, "get_embedding_model", return_value=MagicMock()),
    ):
        instance = tags.Tags({"id": "metric_1", "eval_instructions": "Be concise."})

    fake_chromadb.Client.assert_called_once_with()
    chroma_client.get_or_create_collection.assert_called_once_with("metric_1_tags")
    openai_cls.assert_called_once()
    assert instance.tag_db is collection


def _ee_pinned_names() -> set[str]:
    ee_req = (FUTUREAGI_DIR / "ee" / "requirements.txt").read_text(encoding="utf-8")
    return {
        line.split("==", 1)[0].strip().lower().replace("_", "-")
        for line in ee_req.splitlines()
        if "==" in line and not line.lstrip().startswith("#")
    }


def test_ee_requirements_excludes_chromadb() -> None:
    """EE requirements export excludes chromadb via --no-extra vectordb-chroma."""
    ee_req = (FUTUREAGI_DIR / "ee" / "requirements.txt").read_text(encoding="utf-8")
    assert "--no-extra vectordb-chroma" in ee_req
    assert "chromadb" not in _ee_pinned_names()


def test_ee_requirements_keeps_vectordb_clients() -> None:
    """EE requirements export retains pinecone, qdrant-client, and weaviate-client."""
    pinned_names = _ee_pinned_names()
    for pkg in ("pinecone", "qdrant-client", "weaviate-client"):
        assert pkg in pinned_names, f"{pkg} missing from ee/requirements.txt"
