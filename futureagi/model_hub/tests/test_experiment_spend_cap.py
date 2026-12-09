"""Socket-free unit tests for experiment run spend cap (E755-3)."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import math
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]
MODEL_HUB_ROOT = FUTUREAGI_ROOT / "model_hub"
SPEND_CAP_PATH = MODEL_HUB_ROOT / "services" / "experiment_spend_cap.py"
SUBMIT_PATH = MODEL_HUB_ROOT / "services" / "experiment_submit.py"
RUN_WRITES_PATH = MODEL_HUB_ROOT / "services" / "experiment_run_writes.py"
NATIVE_REC_PATH = MODEL_HUB_ROOT / "services" / "native_run_recording.py"
LIMITS_SER_PATH = MODEL_HUB_ROOT / "serializers" / "experiment_run_scope.py"
ROW_FAILURES_PATH = MODEL_HUB_ROOT / "services" / "row_failures.py"


def _load_spend_cap():
    if not SPEND_CAP_PATH.is_file():
        raise ModuleNotFoundError(f"Missing module: {SPEND_CAP_PATH}")
    spec = importlib.util.spec_from_file_location("experiment_spend_cap", SPEND_CAP_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ExperimentSpendCapTests(unittest.TestCase):
    def test_parse_spend_cap_usd_accepts_valid_and_rejects_invalid(self) -> None:
        mod = _load_spend_cap()
        self.assertIsNone(mod.parse_spend_cap_usd(None))
        self.assertEqual(mod.parse_spend_cap_usd(0.25), Decimal("0.25"))
        self.assertEqual(mod.parse_spend_cap_usd("1.50"), Decimal("1.50"))
        self.assertEqual(mod.parse_spend_cap_usd(10), Decimal("10"))
        for bad in (0, -1, -0.01, True, False, "abc", float("nan"), float("inf"), 100001):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mod.parse_spend_cap_usd(bad)

    def test_experiment_spend_cap_reads_run_policy_limits(self) -> None:
        mod = _load_spend_cap()
        exp_with_cap = SimpleNamespace(run_policy={"limits": {"max_cost_usd": 2.5}})
        exp_no_cap = SimpleNamespace(run_policy={"limits": {"cost_usd": 0.1}})
        exp_empty = SimpleNamespace(run_policy={})
        self.assertEqual(mod.experiment_spend_cap_usd(exp_with_cap), Decimal("2.5"))
        self.assertIsNone(mod.experiment_spend_cap_usd(exp_no_cap))
        self.assertIsNone(mod.experiment_spend_cap_usd(exp_empty))

    def test_evaluate_spend_cap_stops_when_cap_reached_or_exceeded(self) -> None:
        mod = _load_spend_cap()
        self.assertIsNone(
            mod.evaluate_spend_cap(
                cap_usd=Decimal("0.50"),
                spent_usd=Decimal("0.40"),
                added_cost_usd=Decimal("0.09"),
            )
        )
        exact = mod.evaluate_spend_cap(
            cap_usd=Decimal("0.50"),
            spent_usd=Decimal("0.40"),
            added_cost_usd=Decimal("0.10"),
        )
        self.assertIsNotNone(exact)
        self.assertEqual(exact["type"], "spend_cap")
        self.assertEqual(exact["code"], "spend_cap_reached")
        self.assertEqual(exact["cap_usd"], 0.5)
        self.assertEqual(exact["spent_usd"], 0.5)
        self.assertIn("spend cap", exact["message"].lower())

        over = mod.evaluate_spend_cap(
            cap_usd=Decimal("0.50"),
            spent_usd=Decimal("0.45"),
            added_cost_usd=Decimal("0.12"),
        )
        self.assertEqual(over["code"], "spend_cap_reached")
        self.assertEqual(over["spent_usd"], 0.57)
        self.assertTrue(math.isfinite(over["spent_usd"]))

    def test_run_stops_with_typed_reason_and_blocks_subsequent_rows(self) -> None:
        mod = _load_spend_cap()
        now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        run = SimpleNamespace(
            id="run-1",
            status="running",
            completed_at=None,
            metadata={"_futureagi_run_write": {"spend_cap_usd": 0.5}},
            experiment=None,
            native_binding=None,
        )
        # Row 1: $0.30 -> still under cap.
        self.assertIsNone(
            mod.check_or_stop_run_spend_cap(run, item_costs=[0.30], now=now)
        )
        self.assertEqual(run.status, "running")
        self.assertIsNone(mod.run_stop_reason(run))

        # Row 2: $0.25 -> cumulative $0.55 >= $0.50 -> run stops with typed reason.
        reason = mod.check_or_stop_run_spend_cap(run, item_costs=[0.30, 0.25], now=now)
        self.assertIsNotNone(reason)
        self.assertEqual(reason["type"], "spend_cap")
        self.assertEqual(reason["code"], "spend_cap_reached")
        self.assertEqual(reason["cap_usd"], 0.5)
        self.assertEqual(reason["spent_usd"], 0.55)
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(run.completed_at, now)
        self.assertEqual(mod.run_stop_reason(run), reason)

        # Row 3: claiming another row raises typed SpendCapReached before provider call.
        with self.assertRaises(mod.SpendCapReached) as ctx:
            mod.assert_run_within_spend_cap(run, item_costs=[0.30, 0.25], now=now)
        self.assertEqual(ctx.exception.code, "spend_cap_reached")
        self.assertEqual(ctx.exception.error_code, "spend_cap_reached")
        self.assertEqual(ctx.exception.cap_usd, Decimal("0.5"))
        self.assertEqual(ctx.exception.spent_usd, Decimal("0.55"))
        self.assertEqual(ctx.exception.to_stop_reason()["code"], "spend_cap_reached")

    def test_limits_serializer_accepts_max_cost_usd_without_changing_description(
        self,
    ) -> None:
        from django.conf import settings

        if not settings.configured:
            settings.configure(USE_I18N=False)
        mod = importlib.import_module("model_hub.serializers.experiment_run_scope")
        serializer = mod.ExperimentLimitsSerializer(
            data={"max_cost_usd": 5.0, "timeout_s": 30}
        )
        valid = serializer.is_valid()
        self.assertTrue(valid, serializer.errors)
        self.assertEqual(
            serializer.validated_data, {"max_cost_usd": 5.0, "timeout_s": 30}
        )
        bad_nan = mod.ExperimentLimitsSerializer(data={"max_cost_usd": float("nan")})
        self.assertFalse(bad_nan.is_valid())
        bad_zero = mod.ExperimentLimitsSerializer(data={"max_cost_usd": 0})
        self.assertFalse(bad_zero.is_valid())

    def test_row_failures_includes_typed_spend_cap_code(self) -> None:
        mod = _load_spend_cap()
        src = ROW_FAILURES_PATH.read_text(encoding="utf-8")
        self.assertIn("SPEND_CAP_REACHED", src)
        self.assertIn('"spend_cap_reached"', src)
        with patch.dict("sys.modules", {}):
            # Import row_failures directly if model_endpoints is importable.
            rf_mod = importlib.import_module("model_hub.services.row_failures")
            self.assertIn("spend_cap_reached", rf_mod.CODES)
            msg = rf_mod.coded_message({"code": "spend_cap_reached"})
            self.assertIsNotNone(msg)
            self.assertIn("spend cap", msg.lower())
            exc = mod.SpendCapReached(cap_usd=Decimal("1.0"), spent_usd=Decimal("1.2"))
            self.assertEqual(exc.code, "spend_cap_reached")

    def test_submit_and_run_writes_wire_spend_cap_enforcement(self) -> None:
        submit_src = SUBMIT_PATH.read_text(encoding="utf-8")
        writes_src = RUN_WRITES_PATH.read_text(encoding="utf-8")
        native_src = NATIVE_REC_PATH.read_text(encoding="utf-8")

        # Valid Python AST on all touched files
        for path, text in (
            (SUBMIT_PATH, submit_src),
            (RUN_WRITES_PATH, writes_src),
            (NATIVE_REC_PATH, native_src),
        ):
            ast.parse(text, filename=str(path))

        self.assertIn("experiment_spend_cap", submit_src)
        self.assertIn("spend_cap_usd", submit_src)
        self.assertIn("enforce_run_spend_cap", submit_src)
        self.assertIn("assert_run_within_spend_cap", writes_src)
        self.assertIn("enforce_run_spend_cap", writes_src)
        self.assertIn("SPEND_CAP_STOP_REASON_CODE", native_src)


if __name__ == "__main__":
    unittest.main()
