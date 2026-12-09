"""Document the shipped soft weekly limit without a database or external services."""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock


def test_soft_weekly_limit_allows_in_progress_spend_to_overshoot(monkeypatch):
    """A $1.00 recorded-spend gate admits at $0.60, then blocks after $1.20.

    The limit is soft: an admitted run finishes and records its full cost,
    even when that takes the week's spend past the limit. Only new runs stop.
    """
    path = Path(__file__).parents[1] / "services/eval_tasks/gates.py"
    spec = importlib.util.spec_from_file_location("overshoot_task_gates", path)
    gates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gates)

    now = datetime(2026, 11, 17, tzinfo=timezone.utc)
    start = datetime(2026, 11, 16, tzinfo=timezone.utc)
    task = SimpleNamespace(id="task-a", weekly_spend_limit_usd=Decimal("1.00"))
    recorded_costs = [Decimal("0.60")]
    manager = Mock()
    manager.using.return_value = manager
    rows = manager.filter.return_value
    rows.values_list.return_value.iterator.side_effect = lambda: iter(recorded_costs)
    model_module = ModuleType("tracer.models.eval_task")
    model_module.EvalTaskCost = SimpleNamespace(objects=manager)
    monkeypatch.setitem(sys.modules, model_module.__name__, model_module)

    # Use the real reader and gate: no projected cost is reserved on admission.
    assert gates.recorded_spend(task.id, start) == Decimal("0.60")
    assert gates.spend_gate(task, now=now) is None

    # The admitted run finishes; recording its cost is not clamped to the limit.
    recorded_costs.append(Decimal("0.60"))
    assert gates.spend_gate(task, now=now) == "weekly spend limit reached"
    total = gates.recorded_spend(task.id, start)
    assert total == Decimal("1.20")
    assert total > task.weekly_spend_limit_usd

    manager.using.assert_called_with("default")
    manager.filter.assert_called_with(
        task_id=task.id,
        incurred_at__gte=start,
        incurred_at__lt=start + timedelta(days=7),
    )
    rows.values_list.assert_called_with("cost", flat=True)
