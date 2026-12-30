"""Feedback vector search restricted to explicitly authorized feedback IDs."""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB
from agentic_eval.core.embeddings.embedding_manager import FEEDBACK_TABLE_NAME

ID_BATCH_SIZE = 1000


def _uuid_strings(values: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(str(uuid.UUID(str(value))) for value in values))


class DatasetFeedbackVectorDB(TrajectDBVectorDB):
    """A feedback adapter that applies the feedback allow-list before ranking."""

    def __init__(self, feedback_ids: Iterable[Any]):
        super().__init__()
        self.feedback_ids = _uuid_strings(feedback_ids)

    def vector_similarity_search(self, table_name: str, query_vector: list[float], filter_by: dict[str, str] | None = None, metadata_column_not_null: str | None = None, eval_id: str | None = None, top_k: int = 5, syn_data_flag: bool = False):
        if table_name != FEEDBACK_TABLE_NAME or not eval_id or syn_data_flag or not self.feedback_ids:
            return []
        filters = dict(filter_by or {})
        filters["feedback_id"] = self.feedback_ids
        # The base adapter emits an Array(String) IN predicate, so the allow-list
        # is applied by TrajectDB before cosine ranking and LIMIT.
        rows = self._search_rows(table_name, query_vector, filters, str(eval_id), int(top_k))
        return [
            (str(row.get("id")), row.get("vector") or [], self._row_metadata(row) | {"item_id": row.get("item_id", ""), "feedback_id": row.get("feedback_id", ""), "input_type": row.get("input_type", "")}, distance)
            for row, distance in rows
        ]

    def feedback_vector_ids(self, eval_id: Any) -> list[str]:
        """The live vector rows of the allowed feedback for one template."""
        if not self.feedback_ids:
            return []
        vector_ids: list[str] = []
        eval_id_str = str(uuid.UUID(str(eval_id)))
        for offset in range(0, len(self.feedback_ids), ID_BATCH_SIZE):
            rows = self.execute_read(
                f"SELECT id FROM {FEEDBACK_TABLE_NAME} WHERE is_deleted = 0"
                " AND eval_id = {eval_id:String}"
                " AND feedback_id IN {feedback_ids:Array(String)}",
                {
                    "eval_id": eval_id_str,
                    "feedback_ids": self.feedback_ids[offset : offset + ID_BATCH_SIZE],
                },
            )
            vector_ids.extend(str(row[0]) for row in rows)
        return list(dict.fromkeys(vector_ids))

    def vector_similarity_search_with_threshold(self, *args: Any, **kwargs: Any):
        return []
