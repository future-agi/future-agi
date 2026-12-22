"""Unit tests for the trajectory_bill_raw management command."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command

from tracer.management.commands.trajectory_bill_raw import BILL_RAW_KEY


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.connection_pool = SimpleNamespace(
            connection_kwargs={"host": "127.0.0.1", "port": 6379, "db": 0}
        )

    def set(self, key: str, value: str) -> bool:
        self.store[key] = value
        return True

    def get(self, key: str):
        return self.store.get(key)

    def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


def test_trajectory_bill_raw_enable_status_disable():
    fake = _FakeRedis()
    patch_target = (
        "tracer.management.commands.trajectory_bill_raw.open_seen_redis"
    )
    with patch(patch_target, return_value=fake):
        out = io.StringIO()
        call_command("trajectory_bill_raw", "--status", stdout=out)
        report = json.loads(out.getvalue())
        assert report["bill_raw"] is False
        assert report["key"] == BILL_RAW_KEY
        assert report["redis_target"] == "redis=127.0.0.1:6379 db=0"

        out = io.StringIO()
        call_command(
            "trajectory_bill_raw",
            "--enable",
            "--reason",
            "billing audit",
            stdout=out,
        )
        report = json.loads(out.getvalue())
        assert report["bill_raw"] is True
        assert report["payload"]["reason"] == "billing audit"
        assert BILL_RAW_KEY in fake.store

        out = io.StringIO()
        call_command("trajectory_bill_raw", "--status", stdout=out)
        report = json.loads(out.getvalue())
        assert report["bill_raw"] is True
        assert json.loads(report["value"])["reason"] == "billing audit"

        out = io.StringIO()
        call_command("trajectory_bill_raw", "--disable", stdout=out)
        report = json.loads(out.getvalue())
        assert report["bill_raw"] is False
        assert report["deleted"] is True
        assert BILL_RAW_KEY not in fake.store

        out = io.StringIO()
        call_command("trajectory_bill_raw", "--disable", stdout=out)
        report = json.loads(out.getvalue())
        assert report["bill_raw"] is False
        assert report["deleted"] is False
