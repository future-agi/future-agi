"""Offline behavioral regressions; run directly with python3 (no Django bootstrap).

Executes production evaluator/selector functions, including the real prefix guard,
resumable result builder, cursor and deadline. Only DB/CH I/O and tenant setup are
substituted. This is not a replacement for the Django integration suites.
"""
import ast
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest import TestCase, main
from unittest.mock import Mock, patch
from uuid import UUID
import sys
import time

ROOT = Path(__file__).resolve().parents[2]


def load_definitions(path, names=None, **namespace):
    tree = ast.parse((ROOT / path).read_text())
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))
             and (names is None or node.name in names)]
    code = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    exec(compile(ast.fix_missing_locations(code), str(ROOT / path), "exec"), namespace)
    return namespace


def module(name, **attributes):
    result = ModuleType(name)
    result.__dict__.update(attributes)
    return result


class ReceiptSelectionTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        cursor = load_definitions("tracer/services/clickhouse/list_cursor.py", {"ListCursor"}, dataclass=dataclass, Any=Any)
        deadline = load_definitions("tracer/services/clickhouse/read_budget.py", {"ReadDeadline", "ReadDeadlineExceeded"}, dataclass=dataclass, time=time)
        budget = load_definitions("tfc/settings/runtime_setting_specs.py", {"_ceil_div", "bounded_bulk_worst_case_query_count"})
        self.bulk = load_definitions(
            "model_hub/services/bulk_selection.py",
            {"ResolveResult", "BulkSelectionReadIncomplete", "BulkSelectionAmbiguousIdentity",
             "_bounded_bulk_worst_case_query_count", "_supports_bounded_bulk_prefix",
             "_bulk_row_order", "_bulk_partial_order", "_resumable_bounded_result",
             "_resolve_span_ids_clickhouse", "_optional_deadline_kwargs"},
            dataclass=dataclass, UUID=UUID, datetime=datetime, Any=Any,
            ListCursor=cursor["ListCursor"],
            bounded_bulk_worst_case_query_count=budget["bounded_bulk_worst_case_query_count"],
            _MAX_BOUNDED_BULK_CAP=10000, _MAX_BOUNDED_BULK_EXCLUDE_COUNT=100000,
            _MAX_BOUNDED_BULK_RAW_PAGE_SIZE=12799, _BULK_BOUNDED_MAX_QUERY_COUNT=128,
            _BULK_BOUNDED_MAX_CANDIDATES=200, _BULK_BOUNDED_CLASSIFY_BATCH_SIZE=200,
            _has_explicit_time_filter=lambda _: True,
            _needs_bounded_internal_scan=lambda _: True,
            frozen_window_filter=lambda c: {"frozen": c.window_end},
            _use_authoritative_eval_source=lambda builder: builder,
            logger=Mock(),
        )
        self.history = set()
        self.ids = []
        self.calls = []
        self.receipt_queries = []
        self.receipts = Mock()
        self.receipts.filter.side_effect = self.receipt_filter
        self.builder = SimpleNamespace(
            supports_bounded_filter_scan=lambda: True,
            bounded_filter_row_order_token=lambda row: row["position"],
            parse_time_range=lambda _: (self.now, self.now),
        )
        self.bulk["_read_bounded_bulk_page"] = self.read_page
        self.service = load_definitions(
            "model_hub/services/automation_destinations.py",
            AutomationRuleReceipt=SimpleNamespace(objects=self.receipts),
        )
        self.service.update(
            resolve_destination_scope=lambda *_: (SimpleNamespace(pk="project"), object(), "workspace"),
            sample_rule_ids=lambda rule, ids: ids,
        )
        self.source_types = SimpleNamespace(**{
            name: SimpleNamespace(value=name.lower())
            for name in ("TRACE", "OBSERVATION_SPAN", "TRACE_SESSION", "CALL_EXECUTION", "DATASET_ROW")
        })
        helpers = dict(
            _normalize_filter_payload=lambda value: value,
            _automation_scope_refusal=lambda _: {"error": "scope"},
            _queue_source_workspace_q=Mock(), _update_rule_stats=Mock(),
            AUTOMATION_RULE_MATCH_LIMIT_ERROR="too many matches",
            automation_rule_scope_is_allowed=lambda *a, **kw: True,
            _automation_item_workspace=lambda _: "workspace",
            _automation_receipt_scope=lambda rule, project: project,
            _automation_rule_filter_error_message=str,
            QueueItemSourceType=self.source_types, logger=Mock(),
            _add_source_ids_to_queue=lambda rule, ids, count, **kw: {
                "matched": count, "selected": ids,
                **({"error": "too many matches"} if count > len(ids) else {}),
            },
        )
        self.helpers = load_definitions("model_hub/utils/annotation_queue_helpers.py", {"_evaluate_filter_mode_rule"}, **helpers)
        self.modules = {
            "model_hub": module("model_hub"),
            "model_hub.services": module("model_hub.services"),
            "model_hub.services.bulk_selection": module("bulk_selection", **self.bulk),
            "model_hub.services.automation_destinations": module("automation_destinations", **self.service),
            "model_hub.utils.annotation_queue_helpers": module("annotation_queue_helpers", **self.helpers),
            "tracer.services.clickhouse.read_budget": module("read_budget", **deadline),
            "tracer.services.clickhouse.v2.query_service": module("query_service", V2AnalyticsQueryService=lambda: object()),
            "tracer.services.clickhouse.v2.query_builders.span_list": module("span_list", SpanListQueryBuilderV2=lambda **kw: self.builder),
            "django.conf": module("django.conf", settings=SimpleNamespace(BULK_SELECTION_DEADLINE_MS=15000)),
        }
        self.modules["model_hub.services"].bulk_selection = self.modules["model_hub.services.bulk_selection"]
        for kind in ("span", "trace", "session", "call_execution"):
            setattr(self.modules["model_hub.services.bulk_selection"], f"resolve_filtered_{kind}_ids", self.resolve)
        self.rule = SimpleNamespace(
            pk="rule", enabled=True, sampling_rate=100, source_type="observation_span",
            organization="organization", conditions={"scope": {"project_id": "project"}},
            queue=SimpleNamespace(is_default=False, project_id="project"),
        )
        self.patcher = patch.dict(sys.modules, self.modules)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def receipt_filter(self, **kwargs):
        self.assertEqual(kwargs["rule"], self.rule)
        self.assertEqual(kwargs["source_type"], self.rule.source_type)
        self.assertEqual(kwargs["source_scope"], "project")
        candidates = kwargs.get("source_id__in")
        self.receipt_queries.append(candidates)
        values = self.history if candidates is None else self.history.intersection(candidates)
        return SimpleNamespace(values_list=lambda *a, **kw: list(values))

    def read_page(self, **kwargs):
        cursor = kwargs.get("cursor")
        start = cursor.order[1] + 1 if cursor else 0
        rows = [{"id": sid, "start_time": self.now, "position": i}
                for i, sid in enumerate(self.ids[start:start + kwargs["cap"] + 1 + kwargs["exclude_count"]], start)]
        return SimpleNamespace(rows=rows, complete=True, has_more=start + len(rows) < len(self.ids))

    def resolve(self, **kwargs):
        self.calls.append(kwargs)
        return self.bulk["_resolve_span_ids_clickhouse"](
            project_id=kwargs["project_id"], filters=kwargs["filters"],
            cap=kwargs["cap"], exclude_ids=kwargs.get("exclude_ids", set()),
            annotation_label_ids=[], cursor=kwargs.get("cursor"),
            resumable=kwargs.get("resumable", False), deadline=kwargs.get("deadline"),
        )

    def evaluate(self, destination="dataset", cap=10000):
        if destination == "dataset":
            return self.service["evaluate_dataset_rule"](self.rule, object(), dry_run=True, cap=cap)
        return self.helpers["_evaluate_filter_mode_rule"](
            self.rule, [], self.rule.conditions["scope"], user=object(), dry_run=True, cap=cap)

    def assert_bounded(self):
        self.assertTrue(self.calls)
        self.assertTrue(all(not call.get("exclude_ids") for call in self.calls))
        self.assertTrue(all(call.get("resumable") for call in self.calls))
        self.assertTrue(all(call["cap"] <= 1000 for call in self.calls))
        self.assertTrue(all(ids is not None and len(ids) <= 1000 for ids in self.receipt_queries))
        self.assertEqual(len({id(call["deadline"]) for call in self.calls}), 1)

    def test_real_selector_exclusion_boundary(self):
        supports = self.bulk["_supports_bounded_bulk_prefix"]
        self.assertTrue(supports(cap=10000, exclude_count=2798))
        self.assertFalse(supports(cap=10000, exclude_count=2799))

    def test_dataset_after_three_thousand_receipts(self):
        self.history = {f"old-{i}" for i in range(3000)}
        self.ids = sorted(self.history) + ["new"]
        result = self.evaluate()
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["sampled"], 1)
        self.assert_bounded()

    def test_queue_after_three_thousand_receipts(self):
        self.history = {f"old-{i}" for i in range(3000)}
        self.ids = sorted(self.history) + ["new"]
        result = self.evaluate("queue")
        self.assertNotIn("error", result)
        self.assertEqual(result["selected"], ["new"])
        self.assert_bounded()

    def test_cross_page_ambiguous_span_refuses_queue_writes(self):
        self.ids = ["ambiguous", *[f"span-{i}" for i in range(1498)], "ambiguous"]
        writer = Mock()
        self.helpers["_add_source_ids_to_queue"] = writer
        result = self.evaluate("queue")
        self.assertEqual(result.get("error"), "ambiguous_span_identity")
        self.assertEqual(result["added"], 0)
        writer.assert_not_called()
        self.receipts.bulk_create.assert_not_called()
        self.assertGreater(len(self.calls), 1)

    def test_lifetime_history_is_not_a_ceiling(self):
        self.history = {f"old-{i}" for i in range(100001)}
        self.ids = ["old-1", "new"]
        self.assertEqual(self.evaluate()["sampled"], 1)
        self.assert_bounded()

    def test_exact_cap_requires_complete_scan_past_receipts(self):
        self.history = {f"old-{i}" for i in range(3000)}
        self.ids = ["new-1", *sorted(self.history), "new-2"]
        result = self.evaluate(cap=2)
        self.assertEqual(result["matched"], 2)
        self.assertEqual(result["sampled"], 2)
        self.assertGreater(len(self.calls), 1)
        self.assert_bounded()

    def test_overflow_after_receipts_refuses_partial_write(self):
        self.history = {f"old-{i}" for i in range(3000)}
        self.ids = ["new-1", *sorted(self.history), "new-2", "new-3"]
        result = self.evaluate(cap=2)
        self.assertEqual(result["error"], "too many matches")
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["matched"], 3)
        self.assert_bounded()

    def test_checkpoint_only_page_does_not_mean_complete(self):
        read_page = self.read_page
        def checkpoint(**kwargs):
            if kwargs.get("cursor") is None:
                return SimpleNamespace(rows=[], complete=False, has_more=False,
                    continuation_slice_start=self.now, continuation_slice_end=self.now,
                    continuation_before_start_time=self.now, continuation_before_id=-1)
            return read_page(**kwargs)
        self.bulk["_read_bounded_bulk_page"] = checkpoint
        self.builder.bounded_filter_row_order_token = lambda row: row.get("position", -1)
        self.ids = ["new"]
        result = self.evaluate()
        self.assertEqual(result["sampled"], 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1]["cursor"].scan_before_id, -1)

    def test_incomplete_without_cursor_fails_closed(self):
        incomplete = self.bulk["ResolveResult"](ids=["new"], total_matching=1, truncated=True)
        self.modules["model_hub.services.bulk_selection"].resolve_filtered_span_ids = lambda **kw: incomplete
        with self.assertRaises(self.bulk["BulkSelectionReadIncomplete"]):
            self.evaluate()

    def test_stalled_cursor_fails_closed(self):
        self.ids = ["new-1", "new-2"]
        first = self.resolve(project_id="project", filters=[], cap=1, resumable=True)
        self.modules["model_hub.services.bulk_selection"].resolve_filtered_span_ids = lambda **kw: first
        with self.assertRaises(self.bulk["BulkSelectionReadIncomplete"]):
            self.evaluate()

    def test_deadline_exhaustion_does_not_publish_partial_selection(self):
        deadline = Mock()
        deadline.remaining_ms.side_effect = [1000, TimeoutError("expired")]
        self.modules["tracer.services.clickhouse.read_budget"].ReadDeadline = SimpleNamespace(start=lambda *_: deadline)
        self.ids = [f"new-{i}" for i in range(1001)]
        with self.assertRaises(TimeoutError):
            self.evaluate()


if __name__ == "__main__":
    main()
