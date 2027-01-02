"""Short answers of the reads around an environment's versions, for an agent over MCP or in
the app. As in agent_answers.py, views use these only when ``request.mcp_response`` is true,
so the web app and the SDKs keep their answers, and nothing is added here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Enough keys to recognise a problem; list_environment_readiness_cases pages through all.
LISTED_KEYS = 10
# A version without a note of its own is summed up by the start of its prompt.
SUMMARY_CHARS = 200

_PIECES = ("agent", "environment", "suite")
_BY_KEY = ("names", "by_key", "reason_by_key")


def compact_versions(read: Mapping[str, Any]) -> dict[str, Any]:
    """Every version without the fields that say nothing for it: the three pieces share one
    shape, so two thirds of an environment or suite version is null."""
    answer = dict(read)
    for piece in _PIECES:
        if piece not in read:
            continue
        rows = []
        for version in read[piece]:
            row = {
                name: value
                for name, value in version.items()
                if value is not None and name != "hash"
            }
            summary = row.get("summary")
            if isinstance(summary, str) and len(summary) > SUMMARY_CHARS:
                row["summary"] = summary[:SUMMARY_CHARS] + "…"
            rows.append(row)
        answer[piece] = rows
    return answer


def _first_keys(listed: Mapping[str, Any]) -> dict[str, Any]:
    """A list of scenario keys cut to its first few, with what it says by key."""
    keys = listed["keys"][:LISTED_KEYS]
    answer = {
        **listed,
        "keys": keys,
        "truncated": listed["truncated"] or len(listed["keys"]) > LISTED_KEYS,
    }
    for name in _BY_KEY:
        if name in listed:
            answer[name] = {
                key: listed[name][key] for key in keys if key in listed[name]
            }
    return answer


def compact_readiness(report: Mapping[str, Any]) -> dict[str, Any]:
    """The readiness report with every count and reason, and the first few keys of each list.
    Whole, it repeats up to 200 scenario keys for each of its rows and buckets."""
    selection = report["selection"]
    grading = selection["grading"]
    return {
        **report,
        "rows": [
            {
                **{name: value for name, value in row.items() if value is not None},
                "affected": _first_keys(row["affected"]),
            }
            for row in report["rows"]
        ],
        "selection": {
            **{
                name: _first_keys(value)
                if isinstance(value, Mapping) and {"keys", "truncated"} <= set(value)
                else value
                for name, value in selection.items()
            },
            "lists": {
                bucket: _first_keys(listed)
                for bucket, listed in selection["lists"].items()
            },
            "grading": {
                **grading,
                "not_gradable": grading["not_gradable"][:LISTED_KEYS],
                "truncated": grading["truncated"]
                or len(grading["not_gradable"]) > LISTED_KEYS,
            },
        },
    }


def compact_review(review: Mapping[str, Any]) -> dict[str, Any]:
    """The review without ``revalidate``: the scenarios ``affects`` names, or every scenario
    where it says all, again for each change that is ``graded``."""
    return {
        **review,
        "changes": [
            {name: value for name, value in change.items() if name != "revalidate"}
            for change in review["changes"]
        ],
    }
