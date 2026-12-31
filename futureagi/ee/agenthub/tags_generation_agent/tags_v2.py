"""Tag generation backed by TrajectDB custom vector tables."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Mapping
from typing import Any

from agentic_eval.core.database.tdb_vector import bounded_vector_search
from agentic_eval.core.embeddings.embeddings_v2 import get_embedding_model
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.functions import camel_or_snake_to_normal
from agentic_eval.core.utils.model_config import ModelConfigs
from ee.agenthub.tags_generation_agent.prompt import tag_for_reason_prompt_v2
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.params import identifier


class _AgentHubTagVectors:
    """Small adapter for the legacy AgentHub tag tables.

    The tables use a flat ``embedding`` column and JSON metadata. Keeping this
    adapter local lets the caller use the pooled TrajectDB client without
    reintroducing the old nested-vector driver.
    """

    _DDL = {
        "all_tags_properties": """CREATE TABLE IF NOT EXISTS all_tags_properties (
            organization_id String, metric_id String, property String,
            embedding Nullable(Vector(384)), metadata_json String DEFAULT '{}',
            _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
        ) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, metric_id, property)
        SETTINGS allow_experimental_replacing_merge_with_cleanup = 1""",
        "all_tags": """CREATE TABLE IF NOT EXISTS all_tags (
            organization_id String, metric_id String, property String, tag String,
            embedding Nullable(Vector(384)), metadata_json String DEFAULT '{}',
            _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
        ) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, metric_id, property, tag)
        SETTINGS allow_experimental_replacing_merge_with_cleanup = 1""",
    }

    def __init__(self):
        self.client = get_trajectdb_client("app")
        self._versions = 0

    def create_table(self, table_name: str) -> None:
        self.client.command(self._DDL[identifier(table_name)])

    @staticmethod
    def _metadata(row: Mapping[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(str(row.get("metadata_json") or "{}"))
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _version(self) -> int:
        self._versions = max(time.time_ns(), self._versions + 1)
        return self._versions

    def _where(self, filters: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        clauses = ["is_deleted = 0"]
        params: dict[str, Any] = {}
        for i, (key, value) in enumerate(filters.items()):
            if key not in {"organization_id", "metric_id", "property", "tag"}:
                clauses.append(
                    f"JSONExtractString(metadata_json, '{key}') = {{meta_value{i}:String}}"
                )
                params[f"meta_value{i}"] = str(value)
            else:
                clauses.append(f"{key} = {{value{i}:String}}")
                params[f"value{i}"] = str(value)
        return " AND ".join(clauses), params

    def _rows(
        self, table_name: str, filters: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        where, params = self._where(filters)
        tag_column = ", tag" if table_name == "all_tags" else ""
        result = self.client.query(
            f"SELECT organization_id, metric_id, property{tag_column}, embedding, metadata_json, _version, is_deleted FROM {identifier(table_name)} WHERE {where}",
            params,
        )
        return [dict(zip(result.columns, row, strict=True)) for row in result.rows]

    def upsert_vector(
        self,
        table_name: str,
        vector: list[float],
        metadata: Mapping[str, Any],
        unique_keys: list[str],
    ) -> str:
        table_name = identifier(table_name)
        old = self._rows(
            table_name, {key: metadata[key] for key in unique_keys if key in metadata}
        )
        if old:
            self.client.insert_rows(
                table_name,
                [
                    {
                        **row,
                        "embedding": None,
                        "_version": self._version(),
                        "is_deleted": 1,
                    }
                    for row in old
                ],
                check_columns=True,
            )
        row = {
            "organization_id": str(metadata.get("organization_id", "")),
            "metric_id": str(metadata.get("metric_id", "")),
            "property": str(metadata.get("property", "")),
            "tag": str(metadata.get("tag", "")),
            "embedding": [float(value) for value in vector],
            "metadata_json": json.dumps(
                dict(metadata), ensure_ascii=False, separators=(",", ":")
            ),
            "_version": self._version(),
            "is_deleted": 0,
        }
        self.client.insert_rows(table_name, [row], check_columns=True)
        return str(uuid.uuid4())

    def fetch_all_vectors(
        self, table_name: str, filters: Mapping[str, Any]
    ) -> list[tuple[str, list[float], dict[str, Any]]]:
        rows = self._rows(table_name, filters)
        return [
            (
                str(row.get("metric_id") or ""),
                row.get("embedding") or [],
                self._metadata(row)
                | {
                    k: row.get(k)
                    for k in ("property", "tag", "sentiment")
                    if row.get(k) not in (None, "")
                },
            )
            for row in rows
        ]

    def vector_similarity_search(
        self,
        table_name: str,
        vector: list[float],
        filters: Mapping[str, Any],
        top_k: int = 1,
    ):
        where, params = self._where(filters)
        params.update({"query_vector": [float(v) for v in vector]})
        tag_column = ", tag" if table_name == "all_tags" else ""
        key = "tag" if table_name == "all_tags" else "property"
        table = identifier(table_name)
        rows = bounded_vector_search(
            lambda sql, bound: self.client.query(sql, bound).rows,
            table_name=table,
            key=key,
            query_vector=vector,
            scope=f"{where} AND embedding IS NOT NULL",
            params=params,
            top_k=top_k,
            select=(
                f"SELECT organization_id, metric_id, property{tag_column}, embedding, "
                "metadata_json, cosineDistance(embedding, "
                "{query_vector:Array(Float32)}) AS distance "
                f"FROM {table} WHERE {where} AND embedding IS NOT NULL"
            ),
        )
        output = []
        columns = ["organization_id", "metric_id", "property"]
        if table_name == "all_tags":
            columns.append("tag")
        columns.extend(("embedding", "metadata_json", "distance"))
        for row in rows:
            data = dict(zip(columns, row, strict=True))
            metadata = self._metadata(data) | {
                k: data.get(k)
                for k in ("property", "tag", "sentiment", "metric_id")
                if data.get(k) not in (None, "")
            }
            output.append(
                (
                    str(data.get("metric_id", "")),
                    data.get("embedding") or [],
                    metadata,
                    float(data.get("distance", 1.0)),
                )
            )
        return output

    def close(self) -> None:
        # The shared client is intentionally kept pooled for the process.
        return None


class TagsV2:
    def __init__(
        self,
        model_name=ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.model_name,
        temperature=ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.temperature,
        max_tokens=ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.max_tokens,
        provider=ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.provider,
    ):
        self.llm = LLM(
            model_name=model_name,
            temperature=temperature,
            max_tokens=max_tokens,
            provider=provider,
        )
        self.embedding_fn = get_embedding_model()
        self.vector_db = _AgentHubTagVectors()
        self.db_name = "all_tags"
        self.property_db_name = "all_tags_properties"
        self.tag_db_name = self.db_name
        self.vector_db.create_table(self.property_db_name)
        self.vector_db.create_table(self.tag_db_name)

    def add_property(self, metric_id: str, property: str):
        vector = [
            float(x)
            for x in self.embedding_fn([["Represent the following text:", property]])[0]
        ]
        self.vector_db.upsert_vector(
            self.property_db_name,
            vector,
            {"property": property, "metric_id": metric_id},
            ["metric_id", "property"],
        )
        return str(uuid.uuid4())

    def add_tag(self, metric_id: str, property: str, tag: str, sentiment: str):
        vector = [
            float(x)
            for x in self.embedding_fn([["Represent the following text:", tag]])[0]
        ]
        self.vector_db.upsert_vector(
            self.tag_db_name,
            vector,
            {
                "property": property,
                "tag": tag,
                "sentiment": sentiment,
                "metric_id": metric_id,
            },
            ["metric_id", "property", "tag"],
        )

    def get_existing_tags(self, metric_id: str):
        return [
            tag[2]
            for tag in self.vector_db.fetch_all_vectors(
                self.tag_db_name, {"metric_id": metric_id}
            )
        ]

    def _get_tags_from_reason(self, metric_properties: dict, reason: str):
        messages = tag_for_reason_prompt_v2.format(
            criteria=metric_properties["eval_instructions"], critique=reason
        )
        return json.loads(
            self.llm._get_completion_content([{"role": "user", "content": messages}])
        )

    def generate_tags(self, metric_properties: dict, reason: str):
        metric_id = metric_properties["id"]
        new_tags = []
        for tag_data in self._get_tags_from_reason(metric_properties, reason):
            try:
                property_text = camel_or_snake_to_normal(tag_data["property"])
                tag_text = camel_or_snake_to_normal(tag_data["tag"])
                sentiment = tag_data["sentiment"]
                property_vector = self.embedding_fn(
                    [["Represent the following text:", property_text]]
                )[0]
                property_results = self.vector_db.vector_similarity_search(
                    self.property_db_name, property_vector, {"metric_id": metric_id}, 1
                )
                if property_results and property_results[0][3] < 0.15:
                    closest_property = property_results[0][2]["property"]
                else:
                    closest_property = property_text
                    self.add_property(metric_id, property_text)
                tag_vector = self.embedding_fn(
                    [["Represent the following text:", tag_text]]
                )[0]
                tag_results = self.vector_db.vector_similarity_search(
                    self.tag_db_name,
                    tag_vector,
                    {
                        "metric_id": metric_id,
                        "property": closest_property,
                        "sentiment": sentiment,
                    },
                    1,
                )
                if not tag_results or tag_results[0][3] > 0.15:
                    self.add_tag(metric_id, closest_property, tag_text, sentiment)
                    new_tags.append(f"{sentiment}:{tag_text}")
                else:
                    retrieved_tag = tag_results[0][2]
                    if f"{sentiment}:{retrieved_tag['tag']}" not in new_tags:
                        new_tags.append(f"{sentiment}:{retrieved_tag['tag']}")
            except (KeyError, IndexError, ValueError):
                logging.exception("Error processing tag data: %s", tag_data)
        return new_tags
