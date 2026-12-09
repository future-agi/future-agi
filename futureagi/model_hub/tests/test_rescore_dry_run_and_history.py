"""Socket-free unit tests for re-score dry-run preview, overwrite confirmation, and score history (E755-5)."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]
MODEL_HUB_ROOT = FUTUREAGI_ROOT / "model_hub"
RESCORE_MOD_PATH = MODEL_HUB_ROOT / "services" / "rescore_preview.py"
EXPERIMENTS_VIEW_PATH = MODEL_HUB_ROOT / "views" / "experiments.py"
DEVELOP_VIEW_PATH = MODEL_HUB_ROOT / "views" / "develop_dataset.py"
EVAL_RUNNER_PATH = MODEL_HUB_ROOT / "views" / "eval_runner.py"


def _load_rescore_mod():
    if not RESCORE_MOD_PATH.is_file():
        raise ModuleNotFoundError(f"Missing module: {RESCORE_MOD_PATH}")
    spec = importlib.util.spec_from_file_location("rescore_preview", RESCORE_MOD_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_serializer_classes(path: Path, class_names: tuple[str, ...]) -> dict[str, type]:
    from django.conf import settings

    if not settings.configured:
        settings.configure(USE_I18N=False)
    from rest_framework import serializers

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    wanted = set(class_names)
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in wanted
    ]
    mod_ast = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(mod_ast)
    ns: dict[str, object] = {"serializers": serializers}
    exec(compile(mod_ast, str(path), "exec"), ns)
    return {name: ns[name] for name in class_names}


class RescoreDryRunAndHistoryTests(unittest.TestCase):
    def test_dry_run_preview_lists_scores_that_would_change_without_mutating(self) -> None:
        mod = _load_rescore_mod()
        row1, row2, row3 = UUID(int=1), UUID(int=2), UUID(int=3)
        col1 = UUID(int=10)
        metric_id = UUID(int=20)
        metric = SimpleNamespace(
            id=metric_id,
            name="groundedness",
            model="gpt-4o",
            eval_type="llm",
            template=SimpleNamespace(eval_type="llm", model="gpt-4o", name="groundedness"),
        )
        cells = [
            SimpleNamespace(
                id=UUID(int=101),
                row_id=row1,
                column_id=col1,
                value="0.85",
                status="PASS",
                value_infos=json.dumps({"reason": "Supported by context"}),
            ),
            SimpleNamespace(
                id=UUID(int=102),
                row_id=row2,
                column_id=col1,
                value="0.30",
                status="PASS",
                value_infos={
                    "reason": "Missing citation",
                    "previous_scores": [
                        {"value": "0.40", "status": "PASS", "archived_at": "2026-01-01T00:00:00+00:00"}
                    ],
                },
            ),
            SimpleNamespace(
                id=UUID(int=103),
                row_id=row3,
                column_id=col1,
                value="",
                status="NOT_STARTED",
                value_infos=None,
            ),
        ]
        before_values = [(c.value, c.status, c.value_infos) for c in cells]

        preview = mod.build_rescore_dry_run_preview(
            cells=cells,
            metrics=[metric],
            metric_id_by_column={str(col1): str(metric_id)},
            experiment_id=UUID(int=99),
        )

        # Must not mutate any cell
        self.assertEqual(
            [(c.value, c.status, c.value_infos) for c in cells],
            before_values,
        )
        self.assertTrue(preview["dry_run"])
        self.assertTrue(preview["preserves_earlier_scores"])
        self.assertTrue(preview["requires_confirmation"])
        self.assertEqual(preview["would_change_count"], 3)
        self.assertEqual(preview["existing_scores_count"], 2)
        self.assertEqual(len(preview["scores"]), 3)
        self.assertEqual(preview["scores"][0]["row_id"], str(row1))
        self.assertEqual(preview["scores"][0]["current_value"], "0.85")
        self.assertTrue(preview["scores"][0]["would_overwrite"])
        self.assertEqual(preview["scores"][0]["earlier_scores_count"], 0)
        self.assertEqual(preview["scores"][1]["earlier_scores_count"], 1)
        self.assertFalse(preview["scores"][2]["would_overwrite"])
        self.assertEqual(preview["plan"]["cells"], 3)
        self.assertEqual(preview["plan"]["judge_calls"], 3)
        self.assertEqual(preview["plan"]["by_model"], [{"model": "gpt-4o", "calls": 3}])
        self.assertEqual(preview["plan"]["rule_based"], 0)

        # When no target cell has an existing score, confirmation is not required.
        empty_preview = mod.build_rescore_dry_run_preview(
            cells=[cells[2]],
            metrics=[
                SimpleNamespace(
                    id=metric_id,
                    name="exact_match",
                    model=None,
                    eval_type="heuristic",
                    template=SimpleNamespace(eval_type="heuristic", model=None),
                )
            ],
            metric_id_by_column={str(col1): str(metric_id)},
        )
        self.assertFalse(empty_preview["requires_confirmation"])
        self.assertEqual(empty_preview["existing_scores_count"], 0)
        self.assertEqual(empty_preview["plan"]["judge_calls"], 0)
        self.assertEqual(empty_preview["plan"]["rule_based"], 1)

    def test_dry_run_preview_from_native_run_items(self) -> None:
        mod = _load_rescore_mod()
        metric_id = str(UUID(int=50))
        run_id = str(UUID(int=60))
        ex1, ex2 = UUID(int=71), UUID(int=72)
        items = [
            SimpleNamespace(
                id=UUID(int=701),
                run_id=UUID(run_id),
                example_id=ex1,
                trial_number=1,
                status="completed",
                score_refs=[
                    {
                        "metric_id": metric_id,
                        "evaluator_version_id": str(UUID(int=81)),
                        "status": "assessed",
                        "value": 0.9,
                    }
                ],
            ),
            SimpleNamespace(
                id=UUID(int=702),
                run_id=UUID(run_id),
                example_id=ex2,
                trial_number=1,
                status="completed",
                score_refs=[],
            ),
        ]
        metric = SimpleNamespace(
            id=UUID(metric_id),
            name="tone",
            model="gpt-4o-mini",
            eval_type="llm",
            template=SimpleNamespace(eval_type="llm", model="gpt-4o-mini"),
        )
        preview = mod.build_native_run_rescore_preview(
            run_items=items,
            metrics=[metric],
            runs=[{"run_id": run_id, "label": "#1A"}],
        )
        self.assertTrue(preview["dry_run"])
        self.assertTrue(preview["preserves_earlier_scores"])
        self.assertTrue(preview["requires_confirmation"])
        self.assertEqual(preview["would_change_count"], 2)
        self.assertEqual(preview["existing_scores_count"], 1)
        self.assertEqual(preview["scores"][0]["current_value"], 0.9)
        self.assertTrue(preview["scores"][0]["would_overwrite"])
        self.assertIsNone(preview["scores"][1]["current_value"])
        self.assertFalse(preview["scores"][1]["would_overwrite"])
        self.assertEqual(preview["plan"]["judge_calls"], 2)
        self.assertEqual(preview["plan"]["runs"], [{"run_id": run_id, "label": "#1A"}])

    def test_overwrite_confirmation_refusal_and_payload(self) -> None:
        mod = _load_rescore_mod()
        scored = SimpleNamespace(value="0.75", status="PASS", value_infos=None)
        unscored = SimpleNamespace(value="", status="NOT_STARTED", value_infos=None)

        self.assertTrue(
            mod.needs_overwrite_confirmation([scored, unscored], confirm_overwrite=False)
        )
        self.assertFalse(
            mod.needs_overwrite_confirmation([scored], confirm_overwrite=True)
        )
        self.assertFalse(
            mod.needs_overwrite_confirmation([scored], confirm_overwrite=None)
        )
        self.assertFalse(
            mod.needs_overwrite_confirmation([unscored], confirm_overwrite=False)
        )

        refusal = mod.build_overwrite_confirmation_refusal(existing_scores_count=2)
        self.assertFalse(refusal["status"])
        self.assertEqual(refusal["code"], mod.OVERWRITE_CONFIRMATION_CODE)
        self.assertTrue(refusal["requires_confirmation"])
        self.assertEqual(refusal["existing_scores_count"], 2)
        self.assertIn("2", refusal["message"])

    def test_archive_cell_score_and_merge_keep_earlier_scores_readable(self) -> None:
        mod = _load_rescore_mod()
        t1 = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
        t2 = datetime(2026, 5, 2, 11, 30, tzinfo=UTC)

        # Start with JSON-encoded value_infos (as written by eval_runner.py)
        cell = SimpleNamespace(
            value="0.45",
            status="PASS",
            value_infos=json.dumps({"reason": "First rubric", "error_code": None}),
        )
        updated_1 = mod.archive_cell_score(
            cell, archived_at=t1, eval_version_id=UUID(int=1), metric_id=UUID(int=2)
        )
        self.assertEqual(updated_1["reason"], "First rubric")
        self.assertEqual(len(updated_1[mod.PREVIOUS_SCORES_KEY]), 1)
        self.assertEqual(updated_1[mod.PREVIOUS_SCORES_KEY][0]["value"], "0.45")
        self.assertEqual(updated_1[mod.PREVIOUS_SCORES_KEY][0]["reason"], "First rubric")
        self.assertEqual(
            updated_1[mod.PREVIOUS_SCORES_KEY][0]["eval_version_id"], str(UUID(int=1))
        )

        # Simulate re-score runner overwriting value_infos with a brand-new JSON string
        cell.value_infos = updated_1
        merged_str = mod.merge_previous_scores_into_value_infos(
            cell.value_infos,
            json.dumps({"reason": "Second rubric"}),
        )
        self.assertIsInstance(merged_str, str)
        merged_parsed = json.loads(merged_str)
        self.assertEqual(merged_parsed["reason"], "Second rubric")
        self.assertEqual(len(merged_parsed[mod.PREVIOUS_SCORES_KEY]), 1)

        # Second re-score appends chronologically without dropping the first score
        cell.value = "0.92"
        cell.status = "PASS"
        cell.value_infos = merged_str
        updated_2 = mod.archive_cell_score(
            cell, archived_at=t2, eval_version_id=UUID(int=3), metric_id=UUID(int=2)
        )
        cell.value_infos = mod.merge_previous_scores_into_value_infos(
            updated_2, {"reason": "Third rubric"}
        )
        earlier = mod.earlier_scores_of_cell(cell)
        self.assertEqual([entry["value"] for entry in earlier], ["0.45", "0.92"])
        self.assertEqual(
            [entry["reason"] for entry in earlier], ["First rubric", "Second rubric"]
        )
        self.assertEqual(cell.value_infos["reason"], "Third rubric")

        # Non-dict value_infos (None or default empty list) handled cleanly
        blank_cell = SimpleNamespace(value="1.0", status="PASS", value_infos=[])
        archived_blank = mod.archive_cell_score(blank_cell, archived_at=t1)
        self.assertEqual(len(archived_blank[mod.PREVIOUS_SCORES_KEY]), 1)
        self.assertEqual(archived_blank[mod.PREVIOUS_SCORES_KEY][0]["value"], "1.0")

    def test_serializers_accept_dry_run_and_confirm_overwrite(self) -> None:
        upd_cls = _load_serializer_classes(
            MODEL_HUB_ROOT / "serializers" / "contracts.py",
            ("UserEvalUpdateRequestSerializer",),
        )["UserEvalUpdateRequestSerializer"]
        upd_ser = upd_cls(
            data={
                "config": {"mapping": {"output": "out"}},
                "run": True,
                "dry_run": True,
                "confirm_overwrite": False,
            }
        )
        valid_upd = upd_ser.is_valid()
        self.assertTrue(valid_upd, upd_ser.errors)
        self.assertTrue(upd_ser.validated_data["dry_run"])
        self.assertFalse(upd_ser.validated_data["confirm_overwrite"])

        # Backward-compatible defaults when omitted
        upd_default = upd_cls(data={"config": {}})
        valid_def = upd_default.is_valid()
        self.assertTrue(valid_def, upd_default.errors)
        self.assertFalse(upd_default.validated_data["dry_run"])
        self.assertIsNone(upd_default.validated_data["confirm_overwrite"])

        # ExperimentRerunCellsSerializer accepts dry_run and confirm_overwrite
        exp_classes = _load_serializer_classes(
            MODEL_HUB_ROOT / "serializers" / "experiments.py",
            ("RerunCellEntrySerializer", "ExperimentRerunCellsSerializer"),
        )
        rerun_cls = exp_classes["ExperimentRerunCellsSerializer"]
        rerun_ser = rerun_cls(
            data={
                "user_eval_metric_ids": [str(UUID(int=42))],
                "source_ids": [str(UUID(int=43))],
                "dry_run": True,
                "confirm_overwrite": False,
            }
        )
        valid_rerun = rerun_ser.is_valid()
        self.assertTrue(valid_rerun, rerun_ser.errors)
        self.assertTrue(rerun_ser.validated_data["dry_run"])
        self.assertFalse(rerun_ser.validated_data["confirm_overwrite"])

        rerun_default = rerun_cls(
            data={"user_eval_metric_ids": [str(UUID(int=42))]}
        )
        valid_rerun_def = rerun_default.is_valid()
        self.assertTrue(valid_rerun_def, rerun_default.errors)
        self.assertFalse(rerun_default.validated_data["dry_run"])
        self.assertIsNone(rerun_default.validated_data["confirm_overwrite"])

    def test_views_and_runner_wire_dry_run_confirmation_and_history_preservation(
        self,
    ) -> None:
        exp_src = EXPERIMENTS_VIEW_PATH.read_text(encoding="utf-8")
        dev_src = DEVELOP_VIEW_PATH.read_text(encoding="utf-8")
        runner_src = EVAL_RUNNER_PATH.read_text(encoding="utf-8")

        ast.parse(exp_src)
        ast.parse(dev_src)
        ast.parse(runner_src)

        self.assertIn("build_rescore_dry_run_preview", exp_src)
        self.assertIn("needs_overwrite_confirmation", exp_src)
        self.assertIn("archive_cell_score", exp_src)
        self.assertIn("previous_scores", exp_src)

        self.assertIn("build_rescore_dry_run_preview", dev_src)
        self.assertIn("needs_overwrite_confirmation", dev_src)
        self.assertIn("archive_cell_score", dev_src)

        self.assertIn("merge_previous_scores_into_value_infos", runner_src)


if __name__ == "__main__":
    unittest.main()
