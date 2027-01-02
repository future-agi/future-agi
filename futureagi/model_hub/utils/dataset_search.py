"""DDL-free parameterized dataset cell text search with Unicode-safe offsets."""

from __future__ import annotations

from typing import Any

from model_hub.utils.SQL_queries import SQLQueryHandler


def search_cells_by_text(
    search_key: str, dataset_id: Any
) -> list[tuple[Any, bool, list[list[int]]]]:
    """Search passing dataset cells matching `search_key` and return match spans.

    Uses a pure parameterized SELECT without runtime SQL function DDL so
    searches work safely on read-only replicas and never acquire `pg_proc`
    catalog locks. Match offsets are computed in Python with Unicode lowercase
    length-expansion mapping (e.g. Turkish `İ` -> `i\\u0307`).
    """
    if not search_key:
        return []

    pattern = SQLQueryHandler.build_ilike_pattern(search_key)
    query = """
        SELECT
            id,
            value
        FROM
            model_hub_cell
        WHERE
            value ILIKE %s ESCAPE '\\'
            AND deleted = FALSE
            AND dataset_id = %s
            AND status = 'pass';
    """

    rows = SQLQueryHandler.execute_query(query, (pattern, dataset_id)) or []
    needle = search_key.lower()
    needle_len = len(needle)
    results: list[tuple[Any, bool, list[list[int]]]] = []
    for cell_id, value in rows:
        raw_text = value or ""
        lowered = raw_text.lower()
        indices: list[list[int]] = []
        if len(lowered) == len(raw_text):
            pos = 0
            while True:
                idx = lowered.find(needle, pos)
                if idx == -1:
                    break
                indices.append([idx, idx + needle_len])
                pos = idx + 1
        else:
            # Some Unicode characters expand on .lower() (e.g. 'İ' -> 'i\u0307').
            # Map folded offsets back to exact original character indices.
            char_map: list[int] = []
            lower_parts: list[str] = []
            for orig_idx, ch in enumerate(raw_text):
                low_ch = ch.lower()
                lower_parts.append(low_ch)
                char_map.extend([orig_idx] * len(low_ch))
            folded = "".join(lower_parts)
            pos = 0
            while True:
                idx = folded.find(needle, pos)
                if idx == -1:
                    break
                span = [char_map[idx], char_map[idx + needle_len - 1] + 1]
                if not indices or indices[-1] != span:
                    indices.append(span)
                pos = idx + 1
        results.append((cell_id, True, indices))
    return results
