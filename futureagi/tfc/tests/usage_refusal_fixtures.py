"""The warning operators get when a usage limit refuses an evaluation, for tests."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.core.cache.backends.locmem import LocMemCache

from tfc.utils import evaluation_denials


@pytest.fixture
def usage_refusals(monkeypatch):
    """What evaluations refused for a usage limit told operators, from an empty cache.

    The test settings share one in-memory cache, where one test's 24-hour key
    would keep the next test's warning quiet.
    """
    cache = MagicMock(wraps=LocMemCache(uuid.uuid4().hex, {}))
    logger = MagicMock()
    monkeypatch.setattr(evaluation_denials, "cache", cache)
    monkeypatch.setattr(evaluation_denials, "logger", logger)

    def assert_one_warning(
        organization_id,
        error_code="BUDGET_PAUSED",
        dimension="ai_credits",
        *,
        current_usage=None,
        limit=None,
        refusals=1,
    ):
        assert cache.add.call_count == refusals
        logger.warning.assert_called_once_with(
            "evaluation_usage_limit_refused",
            organization_id=str(organization_id),
            error_code=error_code,
            dimension=dimension,
            current_usage=current_usage,
            limit=limit,
        )

    return SimpleNamespace(
        cache=cache, logger=logger, assert_one_warning=assert_one_warning
    )
