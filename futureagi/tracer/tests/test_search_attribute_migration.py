from importlib import import_module
from unittest.mock import AsyncMock

from temporalio.client import Client


async def test_unreachable_temporal_names_recovery_service(monkeypatch, capsys):
    migration = import_module(
        "tracer.migrations.0093_register_eval_task_search_attributes"
    )
    monkeypatch.setattr(Client, "connect", AsyncMock(side_effect=TimeoutError()))

    assert await migration._connect() is None
    assert "SERVICE_TYPE=temporal-search-attributes" in capsys.readouterr().out
