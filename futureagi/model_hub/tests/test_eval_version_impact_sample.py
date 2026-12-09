"""Socket-free unit tests for sampled eval-version impact preview (E755-4)."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]
MODEL_HUB_ROOT = FUTUREAGI_ROOT / "model_hub"
SAMPLE_MOD_PATH = MODEL_HUB_ROOT / "services" / "eval_version_impact_sample.py"
IMPACT_SVC_PATH = MODEL_HUB_ROOT / "services" / "eval_version_impact.py"
IMPACT_SER_PATH = MODEL_HUB_ROOT / "serializers" / "eval_version_impact.py"
IMPACT_VIEW_PATH = MODEL_HUB_ROOT / "views" / "eval_version_impact.py"


def _load_sample_mod():
    if not SAMPLE_MOD_PATH.is_file():
        raise ModuleNotFoundError(f"Missing module: {SAMPLE_MOD_PATH}")
    spec = importlib.util.spec_from_file_location(
        "eval_version_impact_sample", SAMPLE_MOD_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _simple_pass(value, pin):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    threshold = pin.get("pass_threshold")
    if threshold is None:
        return None
    higher = (pin.get("config_snapshot") or {}).get("external", {}).get(
        "higher_is_better", True
    )
    return value >= threshold if higher else value <= threshold


def _assessed_from_refs(score_refs, bindings):
    out = {}
    for key, pin in bindings.items():
        ref = next((r for r in score_refs if r.get("metric_id") == key), None)
        if ref is None or ref.get("status") != "assessed":
            out[key] = {"status": "not_assessed", "value": None, "passed": None}
        else:
            val = ref["value"]
            out[key] = {
                "status": "assessed",
                "value": val,
                "passed": _simple_pass(val, pin),
            }
    return out


class EvalVersionImpactSampleTests(unittest.TestCase):
    def test_resolve_sample_size_caps_at_20_and_validates(self) -> None:
        mod = _load_sample_mod()
        self.assertEqual(mod.MAX_PREVIEW_SAMPLE_SIZE, 20)
        self.assertIsNone(mod.resolve_sample_size(None, run_sample=False))
        self.assertEqual(mod.resolve_sample_size(None, run_sample=True), 20)
        self.assertEqual(mod.resolve_sample_size(5), 5)
        self.assertEqual(mod.resolve_sample_size(20), 20)
        for bad in (0, -1, 21, 100, True, False, "bad"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mod.resolve_sample_size(bad)

    def test_runs_selected_version_on_at_most_20_stored_outputs(self) -> None:
        mod = _load_sample_mod()
        metric_id = str(UUID(int=99))
        old_ver_id = str(UUID(int=101))
        target_ver = SimpleNamespace(
            id=UUID(int=102),
            version_number=2,
            model="judge-v2",
            criteria="Stricter rubric",
            pass_threshold=0.75,
        )
        bindings = {
            metric_id: {
                "metric_id": metric_id,
                "evaluator_version_id": old_ver_id,
                "pass_threshold": 0.5,
                "config_snapshot": {"external": {"higher_is_better": True}},
            }
        }
        target_pin = {
            **bindings[metric_id],
            "evaluator_version_id": str(target_ver.id),
            "pass_threshold": 0.75,
            "criteria": "Stricter rubric",
        }
        # 25 stored outputs -> preview must evaluate at most 20 and leave 5 uncomputed.
        example_ids = [str(UUID(int=i + 1)) for i in range(25)]
        plan = [(eid, 1) for eid in example_ids]
        items = {
            (eid, 1): SimpleNamespace(
                id=UUID(int=1000 + idx),
                example_id=UUID(eid),
                trial_number=1,
                status="completed",
                error=None,
                input={"question": f"Q{idx + 1}"},
                expected={"answer": f"A{idx + 1}"},
                output=f"Stored output {idx + 1}",
                score_refs=[
                    {
                        "metric_id": metric_id,
                        "evaluator_version_id": old_ver_id,
                        "status": "assessed",
                        "value": 0.6 if idx % 2 == 0 else 0.3,
                    }
                ],
            )
            for idx, eid in enumerate(example_ids)
        }

        calls = []

        def fake_evaluator(*, item, identity, target_version, target_pin):
            calls.append((identity, item.output, target_version.version_number))
            # Even rows drop to 0.4 (pass -> fail); odd rows jump to 0.9 (fail -> pass).
            idx = example_ids.index(identity[0])
            return {
                "status": "assessed",
                "value": 0.4 if idx % 2 == 0 else 0.9,
                "explanation": f"v{target_version.version_number} scored {item.output}",
            }

        res = mod.evaluate_impact_sample(
            plan=plan,
            items=items,
            example_ids=example_ids,
            bindings=bindings,
            key=metric_id,
            target_pin=target_pin,
            target_version=target_ver,
            sample_size=20,
            evaluator=fake_evaluator,
            score_assessor=_assessed_from_refs,
            score_passes=_simple_pass,
        )

        self.assertEqual(len(calls), 20)
        self.assertEqual(len(res["sampled_scores"]), 20)
        self.assertEqual(res["sampled_cells"], 20)
        self.assertEqual(res["sample_limit"], 20)
        self.assertEqual(res["kept"], 20)
        self.assertEqual(res["uncomputed"], 5)
        self.assertEqual(res["unassessed"], 0)
        # First 20 rows: 10 even (0.6 passed -> 0.4 failed = 10 pass_to_fail)
        #                10 odd  (0.3 failed -> 0.9 passed = 10 fail_to_pass)
        self.assertEqual(res["pass_to_fail"], 10)
        self.assertEqual(res["fail_to_pass"], 10)
        self.assertEqual(len(res["flips"]), 20)
        first = res["sampled_scores"][0]
        self.assertEqual(first["row_number"], 1)
        self.assertEqual(first["old_score"], 0.6)
        self.assertTrue(first["old_passed"])
        self.assertEqual(first["new_score"], 0.4)
        self.assertFalse(first["new_passed"])
        self.assertTrue(first["flipped"])
        self.assertEqual(first["status"], "assessed")
        self.assertIn("v2 scored", first["explanation"])

    def test_evaluator_error_stays_uncomputed_without_crashing(self) -> None:
        mod = _load_sample_mod()
        metric_id = str(UUID(int=77))
        old_ver_id = str(UUID(int=78))
        target_ver = SimpleNamespace(id=UUID(int=79), version_number=2, model="judge-v2")
        bindings = {
            metric_id: {
                "metric_id": metric_id,
                "evaluator_version_id": old_ver_id,
                "pass_threshold": 0.5,
                "config_snapshot": {"external": {"higher_is_better": True}},
            }
        }
        target_pin = {**bindings[metric_id], "pass_threshold": 0.5}
        eid = str(UUID(int=1))
        items = {
            (eid, 1): SimpleNamespace(
                id=UUID(int=10),
                example_id=UUID(eid),
                trial_number=1,
                status="completed",
                error=None,
                output="Out",
                score_refs=[
                    {
                        "metric_id": metric_id,
                        "evaluator_version_id": old_ver_id,
                        "status": "assessed",
                        "value": 0.8,
                    }
                ],
            )
        }
        res = mod.evaluate_impact_sample(
            plan=[(eid, 1)],
            items=items,
            example_ids=[eid],
            bindings=bindings,
            key=metric_id,
            target_pin=target_pin,
            target_version=target_ver,
            sample_size=5,
            evaluator=lambda **_: {"status": "error", "value": None, "explanation": "timeout"},
            score_assessor=_assessed_from_refs,
            score_passes=_simple_pass,
        )
        self.assertEqual(res["sampled_cells"], 1)
        self.assertEqual(res["kept"], 0)
        self.assertEqual(res["uncomputed"], 1)
        self.assertEqual(res["sampled_scores"][0]["status"], "error")
        self.assertFalse(res["sampled_scores"][0]["flipped"])

    def test_serializers_validate_sample_query_and_sampled_scores_result(self) -> None:
        from django.conf import settings

        if not settings.configured:
            settings.configure(USE_I18N=False)
        mod = importlib.import_module("model_hub.serializers.eval_version_impact")
        run_uuid = str(UUID(int=1))
        q_ok = mod.EvalVersionImpactQuerySerializer(
            data={"run_id": run_uuid, "sample_size": "20"}
        )
        valid = q_ok.is_valid()
        self.assertTrue(valid, q_ok.errors)
        self.assertEqual(q_ok.validated_data["sample_size"], 20)

        q_flag = mod.EvalVersionImpactQuerySerializer(
            data={"run_id": run_uuid, "run_sample": "true"}
        )
        valid_flag = q_flag.is_valid()
        self.assertTrue(valid_flag, q_flag.errors)
        self.assertTrue(q_flag.validated_data["run_sample"])

        q_over = mod.EvalVersionImpactQuerySerializer(
            data={"run_id": run_uuid, "sample_size": "21"}
        )
        self.assertFalse(q_over.is_valid())

        # Result serializer accepts sampled_scores while keeping them optional
        base_payload = {
            "version_action": {
                "kind": "experiment",
                "metric_id": str(UUID(int=2)),
                "experiment_id": str(UUID(int=3)),
                "reason": None,
            },
            "template_id": str(UUID(int=4)),
            "eval_key": str(UUID(int=2)),
            "eval_name": "quality",
            "version": "v2",
            "run_id": run_uuid,
            "run_label": "#1",
            "run_version": "v1",
            "changes": [],
            "would_flip": [str(UUID(int=5))],
            "would_flip_rows": [1],
            "fail_to_pass": 1,
            "pass_to_fail": 0,
            "cells": 1,
            "kept": 1,
            "judge_calls": 1,
            "by_model": [{"model": "judge-v2", "calls": 1}],
            "estimate_usd": None,
            "preview_complete": True,
            "definition_complete": True,
            "uncomputed_cells": 0,
            "unassessed_cells": 0,
            "preview_message": None,
            "sampled_cells": 1,
            "sample_limit": 20,
            "sampled_scores": [
                {
                    "example_id": str(UUID(int=5)),
                    "trial_number": 1,
                    "row_number": 1,
                    "old_score": 0.3,
                    "old_passed": False,
                    "new_score": 0.9,
                    "new_passed": True,
                    "flipped": True,
                    "status": "assessed",
                    "explanation": "Now passes",
                }
            ],
        }
        res_ser = mod.EvalVersionImpactResultSerializer(data=base_payload)
        res_ok = res_ser.is_valid()
        self.assertTrue(res_ok, res_ser.errors)
        self.assertEqual(len(res_ser.validated_data["sampled_scores"]), 1)

    def test_service_and_view_wire_sampled_preview_up_to_20(self) -> None:
        svc_src = IMPACT_SVC_PATH.read_text(encoding="utf-8")
        view_src = IMPACT_VIEW_PATH.read_text(encoding="utf-8")
        ser_src = IMPACT_SER_PATH.read_text(encoding="utf-8")
        for path, text in (
            (IMPACT_SVC_PATH, svc_src),
            (IMPACT_VIEW_PATH, view_src),
            (IMPACT_SER_PATH, ser_src),
        ):
            ast.parse(text, filename=str(path))
        self.assertIn("MAX_PREVIEW_SAMPLE_SIZE", svc_src)
        self.assertIn("evaluate_impact_sample", svc_src)
        self.assertIn("sampled_scores", svc_src)
        self.assertIn("sample_size", view_src)
        self.assertIn("run_sample", view_src)
        self.assertIn("sampled_scores", ser_src)


if __name__ == "__main__":
    unittest.main()
