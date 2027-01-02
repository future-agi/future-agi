import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from agentic_eval.core_evals.fi_utils.fi_code_execution import CodeExecution
from model_hub.management.commands.seed_system_evals import seed_evals
from model_hub.models.evals_metric import EvalTemplate
from model_hub.system_evals.tests.test_validators import _load_eval
from model_hub.views.utils.evals import run_eval_func
from tfc.constants.api_calls import APICallStatusChoices


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name",
    [
        "psnr",
        "ssim",
        "image_properties",
        "meteor_score",
        "dead_air_detection",
        "audio_signal_metrics",
    ],
)
def test_renamed_copy_receives_builtin_preprocessing(
    name, organization, workspace, monkeypatch
):
    seed_evals(force=True)
    original = EvalTemplate.no_workspace_objects.get(owner="system", name=name)

    # Only the executor transport is replaced. The shipped executor accepts
    # the image templates' _load helper, unlike the old RestrictedPython stub.
    def execute(self, inputs):
        assert self.code == original.config["code"]
        args = {
            "input": None,
            "output": None,
            "expected": None,
            "context": None,
            **inputs,
        }
        return {"status": "success", "data": _load_eval(name)(**args)}

    monkeypatch.setattr(CodeExecution, "execute", execute)
    copied = EvalTemplate.no_workspace_objects.create(
        name=f"copy-{name}",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="code",
        config=original.config,
        output_type_normalized=original.output_type_normalized,
    )
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "blue").save(buf, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    mapping = {"output": uri, "expected": uri}
    if name == "meteor_score":
        mapping = {"reference": "the cat sat", "hypothesis": "the cat sat"}
    if name == "image_properties":
        mapping = {"text": uri, "expected_width": 32}

    if name in ("dead_air_detection", "audio_signal_metrics"):
        from evaluations.engine.tests.test_audio_signal_metrics_preprocessing import (
            _wav_bytes,
        )

        mapping = {"input_audio": base64.b64encode(_wav_bytes()).decode()}

    log = Mock(
        log_id="x",
        status=APICallStatusChoices.PROCESSING.value,
        config=json.dumps({}),
        input_token_count=0,
        api_call_type=None,
        id="1",
    )
    with (
        patch(
            "model_hub.views.utils.evals.log_and_deduct_cost_for_api_request",
            return_value=log,
        ),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
    ):
        result = run_eval_func(
            {"config": {}, "mapping": mapping},
            mapping,
            copied,
            organization,
            workspace=workspace,
            with_examples=False,
        )
    if name in ("dead_air_detection", "audio_signal_metrics"):
        assert result["output"] in ("Passed", "Failed")
        assert "threshold" in result["reason"] or "Pitch:" in result["reason"]
    else:
        assert result["output"] in ("Passed", 1.0) or float(result["output"]) > 0.95
