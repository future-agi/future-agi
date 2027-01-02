"""Run seeded bodies and the actual code-eval result handling without a remote executor."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalSetupError,
    EvalConfigError,
)
from agentic_eval.core_evals.fi_utils.fi_code_execution import CodeExecution
from agentic_eval.core_evals.fi_utils.sandbox import CODE_PROVENANCE_SYSTEM
from evaluations.engine.preprocessing import preprocess_inputs
from model_hub.views.utils.evals import failed_evaluation_reason

from .test_validators import _load_eval

ORG = "33333333-3333-4333-8333-333333333333"
IMAGE = f"http://localhost:9000/uploads/tempcust/{ORG}/photo.png"
IMAGES = ("image_properties", "psnr", "ssim")


def run_body(name, inputs):
    args = {"input": None, "output": None, "expected": None, "context": None}
    args.update(inputs)
    data = _load_eval(name)(**args)
    with patch.object(
        CodeExecution, "execute", return_value={"status": "success", "data": data}
    ):
        return custom_code_eval(
            "def evaluate(): pass", _code_provenance=CODE_PROVENANCE_SYSTEM
        )


@pytest.fixture
def png():
    buf = io.BytesIO()
    Image.new("RGB", (640, 320), "blue").save(buf, "PNG")
    return buf.getvalue()


def image_args(name, picture, reference):
    if name == "image_properties":
        return {"text": picture, "expected_width": 640, "expected_height": 320}
    return {"output": picture, "expected": base64.b64encode(reference).decode()}


@pytest.mark.parametrize("name", IMAGES)
def test_data_image_matches_plain_base64(name, png):
    uri = "data:image/png;base64," + base64.b64encode(png).decode()
    inputs = preprocess_inputs(name, image_args(name, uri, png))
    assert run_body(name, inputs)["result"] == 1.0


@pytest.fixture
def storage(monkeypatch, png):
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://localhost:9000")
    monkeypatch.setattr("tfc.utils.storage.UPLOAD_BUCKET_NAME", "uploads")
    with (
        patch("tfc.utils.storage.get_storage_client") as client,
        patch("evaluations.engine.preprocessing.safe_fetch") as fetch,
    ):
        client.return_value.get_object.return_value = io.BytesIO(png)
        yield client.return_value.get_object
        fetch.assert_not_called()


@pytest.mark.parametrize("name", IMAGES)
def test_own_upload_read_by_key(name, png, storage):
    inputs = preprocess_inputs(name, image_args(name, IMAGE, png), organization_id=ORG)
    assert run_body(name, inputs)["result"] == 1.0
    storage.assert_called_once_with("uploads", f"tempcust/{ORG}/photo.png")


def test_mapped_organization_cannot_authorize_a_read(png, storage):
    args = image_args("psnr", IMAGE, png)
    args.update(organization_id=ORG, _organization_id=ORG)
    other = "44444444-4444-4444-8444-444444444444"
    with pytest.raises(EvalConfigError, match="Cannot read image"):
        run_body("psnr", preprocess_inputs("psnr", args, organization_id=other))
    storage.assert_not_called()


@pytest.mark.parametrize(
    "name,source",
    [(name, source) for name in IMAGES for source in ("bad", "bad_data", "private")]
    + [("psnr", "truncated"), ("ssim", "truncated")],
)
def test_unreadable_image_is_a_public_error(name, source, png):
    picture = {
        "bad": "bm90IGFuIGltYWdl",
        "private": "http://127.0.0.1:9888/photo.png",
        "bad_data": "data:image/png;base64,!",
        "truncated": base64.b64encode(png[:80]).decode(),
    }[source]
    with pytest.raises(EvalConfigError) as exc:
        run_body(name, preprocess_inputs(name, image_args(name, picture, png)))
    assert "Cannot read image" in failed_evaluation_reason(exc.value)


@pytest.mark.parametrize("name", IMAGES)
def test_missing_pillow_is_not_a_verdict(name, png):
    with (
        patch.dict("sys.modules", {"PIL": None}),
        pytest.raises(CodeEvalSetupError, match="Pillow"),
    ):
        run_body(name, image_args(name, "abc", png))


def test_wrapped_base64_uri(png):
    uri = "data:image/png;base64," + base64.encodebytes(png).decode()
    inputs = preprocess_inputs("psnr", image_args("psnr", uri, png))
    assert run_body("psnr", inputs)["result"] == 1


@pytest.mark.parametrize(
    "picture", ["data:image/png;base64,!", "data:image/svg+xml;base64,AAAA", IMAGE]
)
def test_bad_picture_is_not_a_missing_input(png, storage, picture):
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    inputs = preprocess_inputs("psnr", image_args("psnr", picture, png))

    validate_eval_inputs(
        SimpleNamespace(config={"required_keys": ["output", "expected"]}), inputs
    )
    with pytest.raises(EvalConfigError, match="Cannot read image"):
        run_body("psnr", inputs)
    storage.assert_not_called()


@pytest.mark.parametrize("cut", [2, 60])
def test_properties_use_readable_jpeg_header(cut):
    buf = io.BytesIO()
    Image.new("RGB", (640, 320), "red").save(buf, "JPEG")
    data = base64.b64encode(buf.getvalue()[:-cut]).decode()
    result = run_body(
        "image_properties",
        {
            "text": data,
            "expected_width": 640,
            "expected_height": 320,
            "expected_format": "JPEG",
        },
    )
    assert result["result"] == 1
