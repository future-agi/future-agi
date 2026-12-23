"""Keep the frontend project-picker cap aligned with the backend serializer."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tracer.serializers.feed import MAX_PROJECT_FILTER_IDS


@pytest.mark.unit
def test_frontend_project_filter_cap_matches_backend_serializer():
    repo_root = Path(__file__).resolve().parents[3]
    fe_file = repo_root / "frontend" / "src" / "api" / "errorFeed" / "error-feed.js"
    text = fe_file.read_text(encoding="utf-8")
    match = re.search(r"export\s+const\s+MAX_PROJECT_FILTER_IDS\s*=\s*(\d+)", text)
    assert match is not None, "MAX_PROJECT_FILTER_IDS export missing in error-feed.js"
    assert int(match.group(1)) == MAX_PROJECT_FILTER_IDS
