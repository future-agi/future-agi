"""Standalone knowledge graph builder and hop sampler for RAG synthesis.

Builds an entity/chunk knowledge graph from source documents and extracts
single-hop contexts, multi-hop node pairs, and multi-hop clusters for
grounded question-answer test-data synthesis.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

EntityExtractor = Callable[[str], Sequence[str]]

_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "however",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "may",
        "me",
        "might",
        "more",
        "most",
        "must",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    }
)

_ENTITY_PHRASE_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]+(?:\s+[A-Z][a-z0-9]+)+|[A-Z]{2,}(?:-[A-Z0-9]+)*"
    r"|[A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b"
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{1,}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


class NodeType(str, Enum):
    """Supported node types in a synthesis knowledge graph."""

    DOCUMENT = "document"
    CHUNK = "chunk"
    ENTITY = "entity"
    CONCEPT = "concept"


class RelationType(str, Enum):
    """Supported edge relation types in a synthesis knowledge graph."""

    CONTAINS = "contains"
    MENTIONS = "mentions"
    ENTITY_OVERLAP = "entity_overlap"
    LEXICAL_SIMILARITY = "lexical_similarity"
    CO_OCCURS = "co_occurs"
    NEXT_CHUNK = "next_chunk"


SEMANTIC_CHUNK_RELATIONS = frozenset(
    {
        RelationType.ENTITY_OVERLAP,
        RelationType.LEXICAL_SIMILARITY,
        RelationType.CO_OCCURS,
    }
)


@dataclass(frozen=True)
class KnowledgeGraphConfig:
    """Configuration controlling chunking, linking, and graph bounds."""

    chunk_size: int = 800
    chunk_overlap: int = 100
    min_entity_overlap: int = 1
    min_lexical_similarity: float = 0.2
    link_adjacent_chunks: bool = True
    max_nodes: int = 10_000
    max_edges_per_node: int = 64

    def __post_init__(self) -> None:
        if self.chunk_size < 1:
            raise ValueError("chunk_size must be >= 1")
        if self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_size:
            raise ValueError(
                "chunk_overlap must be >= 0 and strictly less than chunk_size"
            )
        if self.min_entity_overlap < 1:
            raise ValueError("min_entity_overlap must be >= 1")
        if not (0.0 < self.min_lexical_similarity <= 1.0):
            raise ValueError("min_lexical_similarity must be in (0.0, 1.0]")
        if self.max_nodes < 1:
            raise ValueError("max_nodes must be >= 1")
        if self.max_edges_per_node < 1:
            raise ValueError("max_edges_per_node must be >= 1")


@dataclass(frozen=True)
class KGNode:
    """Single node in the knowledge graph."""

    node_id: str
    node_type: NodeType
    content: str
    entities: tuple[str, ...] = ()
    keyphrases: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.node_id or not self.node_id.strip():
            raise ValueError("node_id must be a non-empty string")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this node."""
        return {
            "node_id": self.node_id,
            "node_type": self.node_type.value,
            "content": self.content,
            "entities": list(self.entities),
            "keyphrases": list(self.keyphrases),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class KGEdge:
    """Weighted relation edge between two knowledge graph nodes."""

    source_id: str
    target_id: str
    relation: RelationType
    weight: float = 1.0
    shared_entities: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.source_id or not self.target_id:
            raise ValueError("source_id and target_id must be non-empty")
        if self.source_id == self.target_id:
            raise ValueError("self-loop edges are not allowed")
        if not math.isfinite(self.weight) or self.weight < 0.0:
            raise ValueError("edge weight must be a finite non-negative float")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this edge."""
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "relation": self.relation.value,
            "weight": self.weight,
            "shared_entities": list(self.shared_entities),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SingleHopSample:
    """Single-chunk context extracted for single-hop question synthesis."""

    node_id: str
    content: str
    entities: tuple[str, ...] = ()
    keyphrases: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_context_list(self) -> list[str]:
        """Return the synthesis context list for this single-hop sample."""
        return [self.content]


@dataclass(frozen=True)
class MultiHopCluster:
    """Connected multi-chunk cluster extracted for multi-hop synthesis."""

    node_ids: tuple[str, ...]
    contents: tuple[str, ...]
    connecting_entities: tuple[str, ...]
    relations: tuple[RelationType, ...]
    hop_count: int
    score: float

    def to_context_list(self) -> list[str]:
        """Return ordered chunk contents for multi-hop synthesis prompts."""
        return list(self.contents)


def _normalize_entity(raw: str) -> str:
    return " ".join(raw.strip().split())


def extract_entities(text: str) -> tuple[str, ...]:
    """Deterministically extract named phrases, acronyms, and identifiers."""
    if not text or not text.strip():
        return ()
    seen: dict[str, str] = {}
    for match in _ENTITY_PHRASE_RE.finditer(text):
        cleaned = _normalize_entity(match.group(0))
        key = cleaned.lower()
        if not cleaned or key in _STOPWORDS:
            continue
        if key not in seen:
            seen[key] = cleaned
    return tuple(seen.values())


def _informative_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        if len(raw) < 3 or raw in _STOPWORDS or raw.isdigit():
            continue
        tokens.append(raw)
    return tokens


def extract_keyphrases(text: str, *, max_phrases: int = 8) -> tuple[str, ...]:
    """Extract frequency-ranked informative terms from text."""
    if max_phrases < 1 or not text or not text.strip():
        return ()
    counts = Counter(_informative_tokens(text))
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return tuple(term for term, _ in ranked[:max_phrases])


def chunk_text(
    text: str,
    *,
    chunk_size: int = 800,
    chunk_overlap: int = 100,
) -> list[str]:
    """Split text into deterministic, sentence-aware overlapping chunks."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError("chunk_overlap must be >= 0 and < chunk_size")
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    chunks: list[str] = []
    current = ""

    for sentence in sentences:
        if len(sentence) > chunk_size:
            if current:
                chunks.append(current)
                current = ""
            step = chunk_size - chunk_overlap
            start = 0
            while start < len(sentence):
                piece = sentence[start : start + chunk_size].strip()
                if piece:
                    chunks.append(piece)
                if start + chunk_size >= len(sentence):
                    break
                start += step
            continue

        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if chunk_overlap > 0 and current:
                tail = current[-chunk_overlap:].lstrip()
                combined = f"{tail} {sentence}".strip()
                current = combined if len(combined) <= chunk_size else sentence
            else:
                current = sentence

    if current:
        chunks.append(current)
    return chunks


def _cosine_token_similarity(tokens_a: Sequence[str], tokens_b: Sequence[str]) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    counts_a = Counter(tokens_a)
    counts_b = Counter(tokens_b)
    shared = set(counts_a) & set(counts_b)
    if not shared:
        return 0.0
    dot = sum(counts_a[tok] * counts_b[tok] for tok in shared)
    norm_a = math.sqrt(sum(val * val for val in counts_a.values()))
    norm_b = math.sqrt(sum(val * val for val in counts_b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return min(1.0, dot / (norm_a * norm_b))


class KnowledgeGraph:
    """In-memory knowledge graph supporting single-hop and multi-hop sampling."""

    def __init__(self, *, max_nodes: int = 10_000) -> None:
        if max_nodes < 1:
            raise ValueError("max_nodes must be >= 1")
        self._max_nodes = max_nodes
        self._nodes: dict[str, KGNode] = {}
        self._edges: dict[tuple[str, str, RelationType], KGEdge] = {}
        self._adjacency: dict[str, list[KGEdge]] = defaultdict(list)

    @property
    def nodes(self) -> dict[str, KGNode]:
        """Return a shallow copy of nodes keyed by node_id."""
        return dict(self._nodes)

    @property
    def edges(self) -> list[KGEdge]:
        """Return all graph edges in insertion order."""
        return list(self._edges.values())

    def add_node(self, node: KGNode) -> KGNode:
        """Add or replace a node while enforcing max_nodes."""
        if node.node_id not in self._nodes and len(self._nodes) >= self._max_nodes:
            raise ValueError(
                f"KnowledgeGraph exceeded max_nodes limit ({self._max_nodes})"
            )
        self._nodes[node.node_id] = node
        return node

    def get_node(self, node_id: str) -> KGNode | None:
        """Look up a node by ID."""
        return self._nodes.get(node_id)

    def add_edge(self, edge: KGEdge) -> KGEdge:
        """Add a weighted edge between two existing nodes."""
        if edge.source_id not in self._nodes:
            raise KeyError(f"Unknown source node: {edge.source_id}")
        if edge.target_id not in self._nodes:
            raise KeyError(f"Unknown target node: {edge.target_id}")

        key = (edge.source_id, edge.target_id, edge.relation)
        existing = self._edges.get(key)
        if existing is not None:
            if edge.weight <= existing.weight:
                return existing
            self._remove_from_adjacency(existing)

        self._edges[key] = edge
        self._adjacency[edge.source_id].append(edge)
        self._adjacency[edge.target_id].append(edge)
        return edge

    def _remove_from_adjacency(self, edge: KGEdge) -> None:
        for endpoint in (edge.source_id, edge.target_id):
            adj = self._adjacency.get(endpoint)
            if adj is not None:
                self._adjacency[endpoint] = [e for e in adj if e != edge]

    def neighbors(
        self,
        node_id: str,
        *,
        relations: Collection[RelationType] | None = None,
        min_weight: float = 0.0,
    ) -> list[tuple[KGNode, KGEdge]]:
        """Return adjacent (node, edge) pairs sorted by weight descending."""
        allowed = set(relations) if relations is not None else None
        results: list[tuple[KGNode, KGEdge]] = []
        for edge in self._adjacency.get(node_id, ()):
            if allowed is not None and edge.relation not in allowed:
                continue
            if edge.weight < min_weight:
                continue
            other_id = (
                edge.target_id if edge.source_id == node_id else edge.source_id
            )
            other = self._nodes.get(other_id)
            if other is not None:
                results.append((other, edge))
        results.sort(
            key=lambda item: (
                -item[1].weight,
                item[0].node_id,
                item[1].relation.value,
            )
        )
        return results

    def extract_single_hop_samples(
        self,
        *,
        max_samples: int | None = None,
        require_entities: bool = False,
    ) -> list[SingleHopSample]:
        """Extract deterministic single-hop synthesis samples from chunk nodes."""
        if max_samples is not None and max_samples < 0:
            raise ValueError("max_samples must be >= 0")
        chunks = [
            node
            for node in self._nodes.values()
            if node.node_type == NodeType.CHUNK
            and (not require_entities or len(node.entities) > 0)
        ]
        chunks.sort(
            key=lambda n: (-len(n.entities), -len(n.keyphrases), n.node_id)
        )
        if max_samples is not None:
            chunks = chunks[:max_samples]
        return [
            SingleHopSample(
                node_id=node.node_id,
                content=node.content,
                entities=node.entities,
                keyphrases=node.keyphrases,
                metadata=dict(node.metadata),
            )
            for node in chunks
        ]

    def extract_multi_hop_pairs(
        self,
        *,
        max_pairs: int | None = None,
        min_weight: float = 0.0,
        relations: Collection[RelationType] | None = None,
    ) -> list[MultiHopCluster]:
        """Extract deduplicated connected chunk pairs for 2-chunk synthesis."""
        if max_pairs is not None and max_pairs < 0:
            raise ValueError("max_pairs must be >= 0")
        allowed = (
            set(relations) if relations is not None else set(SEMANTIC_CHUNK_RELATIONS)
        )
        best_by_pair: dict[tuple[str, str], MultiHopCluster] = {}

        for edge in self._edges.values():
            if edge.relation not in allowed or edge.weight < min_weight:
                continue
            src = self._nodes.get(edge.source_id)
            dst = self._nodes.get(edge.target_id)
            if (
                src is None
                or dst is None
                or src.node_type != NodeType.CHUNK
                or dst.node_type != NodeType.CHUNK
            ):
                continue
            ordered = (src, dst) if src.node_id < dst.node_id else (dst, src)
            pair_key = (ordered[0].node_id, ordered[1].node_id)
            cluster = MultiHopCluster(
                node_ids=pair_key,
                contents=(ordered[0].content, ordered[1].content),
                connecting_entities=edge.shared_entities,
                relations=(edge.relation,),
                hop_count=1,
                score=round(edge.weight, 6),
            )
            prev = best_by_pair.get(pair_key)
            if prev is None or cluster.score > prev.score:
                best_by_pair[pair_key] = cluster

        pairs = sorted(
            best_by_pair.values(),
            key=lambda c: (-c.score, c.node_ids),
        )
        if max_pairs is not None:
            return pairs[:max_pairs]
        return pairs

    def extract_multi_hop_clusters(
        self,
        *,
        max_hops: int = 2,
        max_clusters: int | None = None,
        min_weight: float = 0.0,
        relations: Collection[RelationType] | None = None,
    ) -> list[MultiHopCluster]:
        """Extract connected multi-hop chunk paths up to max_hops edges."""
        if max_hops < 1 or max_hops > 4:
            raise ValueError("max_hops must be between 1 and 4")
        if max_clusters is not None and max_clusters < 0:
            raise ValueError("max_clusters must be >= 0")
        if max_clusters == 0:
            return []

        allowed = (
            set(relations) if relations is not None else set(SEMANTIC_CHUNK_RELATIONS)
        )
        chunk_ids = sorted(
            nid
            for nid, node in self._nodes.items()
            if node.node_type == NodeType.CHUNK
        )
        best_by_set: dict[tuple[str, ...], MultiHopCluster] = {}

        for start_id in chunk_ids:
            queue: deque[
                tuple[list[str], list[RelationType], list[float], set[str]]
            ] = deque([([start_id], [], [], set())])

            while queue:
                path, rels, weights, entities = queue.popleft()
                if len(rels) >= max_hops:
                    continue
                current_id = path[-1]
                for neighbor, edge in self.neighbors(
                    current_id, relations=allowed, min_weight=min_weight
                ):
                    if neighbor.node_type != NodeType.CHUNK:
                        continue
                    if neighbor.node_id in path:
                        continue

                    next_path = [*path, neighbor.node_id]
                    next_rels = [*rels, edge.relation]
                    next_weights = [*weights, edge.weight]
                    next_entities = entities | set(edge.shared_entities)

                    canonical = tuple(sorted(next_path))
                    avg_score = round(sum(next_weights) / len(next_weights), 6)
                    cluster = MultiHopCluster(
                        node_ids=tuple(next_path),
                        contents=tuple(
                            self._nodes[nid].content for nid in next_path
                        ),
                        connecting_entities=tuple(sorted(next_entities)),
                        relations=tuple(next_rels),
                        hop_count=len(next_rels),
                        score=avg_score,
                    )
                    prev = best_by_set.get(canonical)
                    if prev is None or (cluster.hop_count, cluster.score) > (
                        prev.hop_count,
                        prev.score,
                    ):
                        best_by_set[canonical] = cluster

                    if len(next_rels) < max_hops:
                        queue.append(
                            (next_path, next_rels, next_weights, next_entities)
                        )

        clusters = sorted(
            best_by_set.values(),
            key=lambda c: (-c.hop_count, -c.score, c.node_ids),
        )
        if max_clusters is not None:
            return clusters[:max_clusters]
        return clusters

    def summary(self) -> dict[str, int]:
        """Return node and edge counts grouped by type."""
        counts: dict[str, int] = {
            "total_nodes": len(self._nodes),
            "total_edges": len(self._edges),
        }
        for node_type in NodeType:
            counts[f"nodes_{node_type.value}"] = sum(
                1 for n in self._nodes.values() if n.node_type == node_type
            )
        for relation in RelationType:
            counts[f"edges_{relation.value}"] = sum(
                1 for e in self._edges.values() if e.relation == relation
            )
        return counts

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full graph to a JSON-compatible dictionary."""
        return {
            "nodes": [
                self._nodes[nid].to_dict() for nid in sorted(self._nodes)
            ],
            "edges": [
                edge.to_dict()
                for edge in sorted(
                    self._edges.values(),
                    key=lambda e: (e.source_id, e.target_id, e.relation.value),
                )
            ],
            "summary": self.summary(),
        }


class KnowledgeGraphBuilder:
    """Builds a KnowledgeGraph from raw documents or structured records."""

    def __init__(
        self,
        *,
        config: KnowledgeGraphConfig | None = None,
        entity_extractor: EntityExtractor | None = None,
    ) -> None:
        self._config = config or KnowledgeGraphConfig()
        self._entity_extractor = entity_extractor or extract_entities

    @property
    def config(self) -> KnowledgeGraphConfig:
        """Return the active builder configuration."""
        return self._config

    def build_from_documents(
        self,
        documents: Sequence[str | Mapping[str, Any]],
    ) -> KnowledgeGraph:
        """Chunk documents, extract entities, and link semantic chunk relations."""
        graph = KnowledgeGraph(max_nodes=self._config.max_nodes)
        chunk_nodes: list[KGNode] = []
        chunk_entity_sets: dict[str, dict[str, str]] = {}
        chunk_tokens: dict[str, list[str]] = {}

        for doc_idx, raw_doc in enumerate(documents):
            doc_id, content, metadata = self._coerce_document(raw_doc, doc_idx)
            if not content.strip():
                continue

            doc_node = KGNode(
                node_id=doc_id,
                node_type=NodeType.DOCUMENT,
                content=content,
                metadata=metadata,
            )
            graph.add_node(doc_node)

            pieces = chunk_text(
                content,
                chunk_size=self._config.chunk_size,
                chunk_overlap=self._config.chunk_overlap,
            )
            prev_chunk_id: str | None = None
            for chunk_idx, piece in enumerate(pieces):
                chunk_id = f"{doc_id}:chunk:{chunk_idx}"
                raw_entities = self._entity_extractor(piece)
                normalized_map: dict[str, str] = {}
                for ent in raw_entities:
                    cleaned = _normalize_entity(str(ent))
                    if cleaned and cleaned.lower() not in normalized_map:
                        normalized_map[cleaned.lower()] = cleaned
                entities = tuple(normalized_map.values())
                keyphrases = extract_keyphrases(piece)

                chunk_meta = {
                    **metadata,
                    "doc_id": doc_id,
                    "chunk_index": chunk_idx,
                }
                chunk_node = KGNode(
                    node_id=chunk_id,
                    node_type=NodeType.CHUNK,
                    content=piece,
                    entities=entities,
                    keyphrases=keyphrases,
                    metadata=chunk_meta,
                )
                graph.add_node(chunk_node)
                graph.add_edge(
                    KGEdge(
                        source_id=doc_id,
                        target_id=chunk_id,
                        relation=RelationType.CONTAINS,
                        weight=1.0,
                    )
                )
                if self._config.link_adjacent_chunks and prev_chunk_id is not None:
                    graph.add_edge(
                        KGEdge(
                            source_id=prev_chunk_id,
                            target_id=chunk_id,
                            relation=RelationType.NEXT_CHUNK,
                            weight=1.0,
                        )
                    )
                prev_chunk_id = chunk_id

                for ent_lower, ent_label in normalized_map.items():
                    ent_id = self._entity_node_id(ent_lower)
                    if graph.get_node(ent_id) is None:
                        graph.add_node(
                            KGNode(
                                node_id=ent_id,
                                node_type=NodeType.ENTITY,
                                content=ent_label,
                            )
                        )
                    graph.add_edge(
                        KGEdge(
                            source_id=chunk_id,
                            target_id=ent_id,
                            relation=RelationType.MENTIONS,
                            weight=1.0,
                        )
                    )

                chunk_nodes.append(chunk_node)
                chunk_entity_sets[chunk_id] = normalized_map
                chunk_tokens[chunk_id] = _informative_tokens(piece)

        self._link_semantic_chunks(
            graph=graph,
            chunk_nodes=chunk_nodes,
            chunk_entity_sets=chunk_entity_sets,
            chunk_tokens=chunk_tokens,
        )
        return graph

    def _link_semantic_chunks(
        self,
        *,
        graph: KnowledgeGraph,
        chunk_nodes: Sequence[KGNode],
        chunk_entity_sets: Mapping[str, Mapping[str, str]],
        chunk_tokens: Mapping[str, Sequence[str]],
    ) -> None:
        candidates: list[KGEdge] = []
        total = len(chunk_nodes)

        for i in range(total):
            node_a = chunk_nodes[i]
            ents_a = chunk_entity_sets[node_a.node_id]
            toks_a = chunk_tokens[node_a.node_id]
            for j in range(i + 1, total):
                node_b = chunk_nodes[j]
                ents_b = chunk_entity_sets[node_b.node_id]

                shared_keys = sorted(set(ents_a) & set(ents_b))
                if len(shared_keys) >= self._config.min_entity_overlap:
                    union_size = len(set(ents_a) | set(ents_b))
                    weight = len(shared_keys) / union_size if union_size else 0.0
                    shared_labels = tuple(ents_a[k] for k in shared_keys)
                    candidates.append(
                        KGEdge(
                            source_id=node_a.node_id,
                            target_id=node_b.node_id,
                            relation=RelationType.ENTITY_OVERLAP,
                            weight=round(weight, 6),
                            shared_entities=shared_labels,
                        )
                    )
                    continue

                sim = _cosine_token_similarity(toks_a, chunk_tokens[node_b.node_id])
                if sim >= self._config.min_lexical_similarity:
                    candidates.append(
                        KGEdge(
                            source_id=node_a.node_id,
                            target_id=node_b.node_id,
                            relation=RelationType.LEXICAL_SIMILARITY,
                            weight=round(sim, 6),
                        )
                    )

        candidates.sort(
            key=lambda e: (-e.weight, e.source_id, e.target_id, e.relation.value)
        )
        degree: dict[str, int] = defaultdict(int)
        limit = self._config.max_edges_per_node
        for edge in candidates:
            if degree[edge.source_id] >= limit or degree[edge.target_id] >= limit:
                continue
            graph.add_edge(edge)
            degree[edge.source_id] += 1
            degree[edge.target_id] += 1

    @staticmethod
    def _coerce_document(
        raw_doc: str | Mapping[str, Any],
        index: int,
    ) -> tuple[str, str, dict[str, Any]]:
        if isinstance(raw_doc, str):
            return f"doc:{index}", raw_doc, {}
        doc_id = str(raw_doc.get("id") or f"doc:{index}").strip()
        if not doc_id:
            doc_id = f"doc:{index}"
        content = str(raw_doc.get("content") or "")
        meta = raw_doc.get("metadata")
        metadata = dict(meta) if isinstance(meta, Mapping) else {}
        return doc_id, content, metadata

    @staticmethod
    def _entity_node_id(normalized_lower: str) -> str:
        digest = hashlib.sha256(normalized_lower.encode("utf-8")).hexdigest()[:12]
        return f"entity:{digest}"


__all__ = [
    "EntityExtractor",
    "KGEdge",
    "KGNode",
    "KnowledgeGraph",
    "KnowledgeGraphBuilder",
    "KnowledgeGraphConfig",
    "MultiHopCluster",
    "NodeType",
    "RelationType",
    "SEMANTIC_CHUNK_RELATIONS",
    "SingleHopSample",
    "chunk_text",
    "extract_entities",
    "extract_keyphrases",
]
