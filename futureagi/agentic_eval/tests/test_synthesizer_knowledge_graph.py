"""Unit tests for the standalone synthesizer knowledge graph module."""

from __future__ import annotations

import pytest
from agentic_eval.synthesizer.knowledge_graph import (
    KGEdge,
    KGNode,
    KnowledgeGraph,
    KnowledgeGraphBuilder,
    KnowledgeGraphConfig,
    NodeType,
    RelationType,
    chunk_text,
    extract_entities,
    extract_keyphrases,
)


class TestConfigAndChunking:
    """Validate configuration bounds and deterministic chunking."""

    def test_invalid_config_raises(self) -> None:
        with pytest.raises(ValueError, match="chunk_size"):
            KnowledgeGraphConfig(chunk_size=0)
        with pytest.raises(ValueError, match="chunk_overlap"):
            KnowledgeGraphConfig(chunk_size=100, chunk_overlap=100)
        with pytest.raises(ValueError, match="min_lexical_similarity"):
            KnowledgeGraphConfig(min_lexical_similarity=0.0)
        with pytest.raises(ValueError, match="max_nodes"):
            KnowledgeGraphConfig(max_nodes=0)

    def test_chunk_text_deterministic_with_overlap(self) -> None:
        text = (
            "Aurora Engine manages distributed indexing. "
            "Vector Cache accelerates repeated lookups. "
            "Query Planner optimizes multi-stage filters."
        )
        chunks = chunk_text(text, chunk_size=75, chunk_overlap=15)
        assert len(chunks) >= 2
        assert all(len(c) <= 75 for c in chunks)
        assert chunk_text("   ", chunk_size=50, chunk_overlap=10) == []


class TestEntityAndKeyphraseExtraction:
    """Validate stdlib entity and keyphrase extraction helpers."""

    def test_extracts_named_phrases_and_acronyms(self) -> None:
        text = (
            "OpenAI API integrates with ClickHouse Cloud via OTLP streams "
            "and VectorStore connectors."
        )
        entities = extract_entities(text)
        assert "OpenAI API" in entities
        assert "ClickHouse Cloud" in entities
        assert "OTLP" in entities
        assert "VectorStore" in entities

    def test_extracts_ranked_keyphrases(self) -> None:
        text = (
            "retrieval pipeline retrieval accuracy evaluation retrieval "
            "latency monitoring pipeline"
        )
        phrases = extract_keyphrases(text, max_phrases=3)
        assert phrases[0] == "retrieval"
        assert "pipeline" in phrases
        assert len(phrases) == 3


class TestKnowledgeGraphBuilderAndSampling:
    """Validate graph construction, single-hop, and multi-hop extraction."""

    def test_builds_nodes_edges_and_single_hop_samples(self) -> None:
        docs = [
            {
                "id": "policy",
                "content": (
                    "Acme Cloud enforces TLS encryption for every OTLP collector "
                    "endpoint in production."
                ),
                "metadata": {"source": "security-guide"},
            },
            {
                "id": "ops",
                "content": (
                    "Operators rotate OTLP collector keys every 90 days inside "
                    "Acme Cloud workspaces."
                ),
                "metadata": {"source": "runbook"},
            },
        ]
        builder = KnowledgeGraphBuilder(
            config=KnowledgeGraphConfig(chunk_size=500, chunk_overlap=50)
        )
        graph = builder.build_from_documents(docs)

        summary = graph.summary()
        assert summary["nodes_document"] == 2
        assert summary["nodes_chunk"] == 2
        assert summary["nodes_entity"] >= 2
        assert summary["edges_contains"] == 2
        assert summary["edges_entity_overlap"] == 1

        single_hop = graph.extract_single_hop_samples(require_entities=True)
        assert len(single_hop) == 2
        assert single_hop[0].to_context_list() == [single_hop[0].content]
        assert single_hop[0].metadata["doc_id"] in {"policy", "ops"}

        pairs = graph.extract_multi_hop_pairs()
        assert len(pairs) == 1
        pair = pairs[0]
        assert pair.hop_count == 1
        assert set(pair.node_ids) == {"policy:chunk:0", "ops:chunk:0"}
        assert "Acme Cloud" in pair.connecting_entities
        assert "OTLP" in pair.connecting_entities
        assert len(pair.to_context_list()) == 2

    def test_multi_hop_clusters_bridge_three_documents(self) -> None:
        docs = [
            {
                "id": "doc_a",
                "content": (
                    "Service Alpha writes billing ledger entries to "
                    "ClickHouse Cloud."
                ),
            },
            {
                "id": "doc_b",
                "content": (
                    "ClickHouse Cloud replicates partitions into "
                    "Glacier Vault backups."
                ),
            },
            {
                "id": "doc_c",
                "content": (
                    "Glacier Vault retention policies require immutable "
                    "audit locks."
                ),
            },
        ]
        builder = KnowledgeGraphBuilder(
            config=KnowledgeGraphConfig(
                chunk_size=500,
                chunk_overlap=50,
                min_lexical_similarity=0.8,
            )
        )
        graph = builder.build_from_documents(docs)

        pairs = graph.extract_multi_hop_pairs()
        assert len(pairs) == 2

        clusters = graph.extract_multi_hop_clusters(max_hops=2)
        two_hop = [c for c in clusters if c.hop_count == 2]
        assert len(two_hop) == 1
        bridge = two_hop[0]
        assert set(bridge.node_ids) == {
            "doc_a:chunk:0",
            "doc_b:chunk:0",
            "doc_c:chunk:0",
        }
        assert "ClickHouse Cloud" in bridge.connecting_entities
        assert "Glacier Vault" in bridge.connecting_entities
        assert len(bridge.to_context_list()) == 3

    def test_lexical_similarity_links_chunks_without_named_entities(self) -> None:
        docs = [
            "token bucket rate limiting protects gateway upstream latency",
            "gateway upstream latency spikes trigger token bucket throttling",
        ]
        builder = KnowledgeGraphBuilder(
            config=KnowledgeGraphConfig(
                chunk_size=400,
                chunk_overlap=20,
                min_lexical_similarity=0.3,
            ),
            entity_extractor=lambda _: (),
        )
        graph = builder.build_from_documents(docs)
        pairs = graph.extract_multi_hop_pairs()
        assert len(pairs) == 1
        assert pairs[0].relations == (RelationType.LEXICAL_SIMILARITY,)
        assert pairs[0].score >= 0.3

    def test_max_edges_per_node_cap_is_respected(self) -> None:
        docs = [
            f"Shared Gateway cluster node {idx} runs Acme Cloud checks."
            for idx in range(5)
        ]
        builder = KnowledgeGraphBuilder(
            config=KnowledgeGraphConfig(max_edges_per_node=2)
        )
        graph = builder.build_from_documents(docs)
        for node_id in (f"doc:{i}:chunk:0" for i in range(5)):
            semantic_neighbors = graph.neighbors(
                node_id,
                relations=(
                    RelationType.ENTITY_OVERLAP,
                    RelationType.LEXICAL_SIMILARITY,
                ),
            )
            assert len(semantic_neighbors) <= 2

    def test_graph_invariants_and_serialization(self) -> None:
        graph = KnowledgeGraph(max_nodes=2)
        n1 = KGNode(node_id="c1", node_type=NodeType.CHUNK, content="First")
        n2 = KGNode(node_id="c2", node_type=NodeType.CHUNK, content="Second")
        graph.add_node(n1)
        graph.add_node(n2)

        with pytest.raises(ValueError, match="max_nodes"):
            graph.add_node(
                KGNode(node_id="c3", node_type=NodeType.CHUNK, content="Third")
            )
        with pytest.raises(ValueError, match="self-loop"):
            KGEdge(
                source_id="c1",
                target_id="c1",
                relation=RelationType.ENTITY_OVERLAP,
            )
        with pytest.raises(KeyError, match="Unknown target"):
            graph.add_edge(
                KGEdge(
                    source_id="c1",
                    target_id="missing",
                    relation=RelationType.ENTITY_OVERLAP,
                )
            )

        graph.add_edge(
            KGEdge(
                source_id="c1",
                target_id="c2",
                relation=RelationType.ENTITY_OVERLAP,
                weight=0.75,
                shared_entities=("Alpha",),
            )
        )
        serialized = graph.to_dict()
        assert len(serialized["nodes"]) == 2
        assert len(serialized["edges"]) == 1
        assert serialized["summary"]["total_nodes"] == 2
        assert serialized["summary"]["total_edges"] == 1
