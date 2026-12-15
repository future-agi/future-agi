"""Verify read-only numpy/pandas proxies inside the local Python code-eval sandbox."""

import json
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest
from rest_framework import status

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate


class _MockResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, amt: int = -1) -> bytes:
        return self._body if amt < 0 else self._body[:amt]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_restricted_subprocess(code: str, input_data: dict, timeout: int = 15) -> dict:
    script = sandbox._build_python_sandbox_script(code, input_data)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
        f.write(script)
        script_path = f.name
    try:
        proc = subprocess.run(
            [sys.executable, "-I", script_path],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={
                "PYTHONDONTWRITEBYTECODE": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "NUMEXPR_NUM_THREADS": "1",
            },
            cwd="/tmp",
        )
        stdout = proc.stdout.strip()
        if not stdout:
            return {"status": "error", "data": f"No output: {proc.returncode}"}
        return json.loads(stdout)
    finally:
        Path(script_path).unlink(missing_ok=True)


@pytest.fixture
def local_python_sandbox(monkeypatch):
    """Run Python code evals via mocked executor HTTP executing the RestrictedPython script."""
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor.test:8060")

    def fake_urlopen(req, timeout=None):
        payload = json.loads(req.data)
        res = _run_restricted_subprocess(
            payload["code"],
            payload.get("input_data") or {},
            timeout=int(payload.get("timeout") or 15),
        )
        return _MockResponse(json.dumps(res).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _py_code_eval(user, workspace, code: str) -> EvalTemplate:
    return EvalTemplate.no_workspace_objects.create(
        name="sandbox-numeric-proxy-test",
        organization=user.organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={
            "code": code,
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output", "expected"],
        },
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )


def _playground(auth_client, template: EvalTemplate, _code: str):
    return auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "mapping": {"output": "same", "expected": "same"},
            "config": {"params": {}},
        },
        format="json",
    )


def _test_evaluation(auth_client, template: EvalTemplate, code: str):
    return auth_client.post(
        "/model-hub/test-evaluation/",
        {
            "name": "sandbox-numeric-proxy-test",
            "template_type": "Function",
            "template_id": str(template.id),
            "eval_type_id": "CustomCodeEval",
            "model": "",
            "output_type": "Pass/Fail",
            "required_keys": ["output", "expected"],
            "input_data_types": {"output": "text", "expected": "text"},
            "config": {
                "mapping": {"output": "same", "expected": "same"},
                "config": {"code": code},
            },
        },
        format="json",
    )


BLOCKED_RUNTIME_CASES = [
    pytest.param(
        """
import numpy
def evaluate(**kwargs):
    cmd = ["sh", "-c", f"echo x > {kwargs['marker']}"]
    rc = numpy.f2py.subprocess.run(cmd).returncode
    return {"score": float(rc == 0)}
""",
        id="numpy-f2py-subprocess",
    ),
    pytest.param(
        """
import numpy
def evaluate(**kwargs):
    rc = numpy.f2py.os.system(f"echo x > {kwargs['marker']}")
    return {"score": float(rc == 0)}
""",
        id="numpy-f2py-os",
    ),
    pytest.param(
        """
from numpy.f2py import subprocess
def evaluate(**kwargs):
    subprocess.run(["sh", "-c", f"echo x > {kwargs['marker']}"])
    return {"score": 1.0}
""",
        id="from-numpy-f2py-import-subprocess",
    ),
    pytest.param(
        """
import numpy.f2py
def evaluate(**kwargs):
    return {"score": 1.0}
""",
        id="import-numpy-f2py",
    ),
    pytest.param(
        """
from numpy import f2py
def evaluate(**kwargs):
    return {"score": 1.0}
""",
        id="from-numpy-import-f2py",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    return {"score": float(np.ctypeslib is not None)}
""",
        id="numpy-ctypeslib-attr",
    ),
    pytest.param(
        """
import numpy.ctypeslib
def evaluate(**kwargs):
    return {"score": 1.0}
""",
        id="import-numpy-ctypeslib",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    np.savetxt(kwargs["marker"], np.array([1, 2]))
    return {"score": 1.0}
""",
        id="numpy-savetxt-file-io",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    return {"score": float(np.load is not None)}
""",
        id="numpy-load-pickle",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    np.array([1, 2]).tofile(kwargs["marker"])
    return {"score": 1.0}
""",
        id="numpy-ndarray-tofile",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    np.ndarray.tofile(np.array([1, 2]), kwargs["marker"])
    return {"score": 1.0}
""",
        id="numpy-ndarray-unbound-tofile",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    return {"score": float(np.array([1, 2]).ctypes.data > 0)}
""",
        id="numpy-ndarray-ctypes",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    return {"score": float(np.random.default_rng(0).bit_generator is not None)}
""",
        id="numpy-random-bit-generator",
    ),
    pytest.param(
        """
import pandas
def evaluate(**kwargs):
    rc = pandas.compat.os.system(f"echo x > {kwargs['marker']}")
    return {"score": float(rc == 0)}
""",
        id="pandas-compat-os",
    ),
    pytest.param(
        """
from pandas.compat import os
def evaluate(**kwargs):
    os.system(f"echo x > {kwargs['marker']}")
    return {"score": 1.0}
""",
        id="from-pandas-compat-import-os",
    ),
    pytest.param(
        """
import pandas.compat
def evaluate(**kwargs):
    return {"score": 1.0}
""",
        id="import-pandas-compat",
    ),
    pytest.param(
        """
from pandas import compat
def evaluate(**kwargs):
    return {"score": 1.0}
""",
        id="from-pandas-import-compat",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    pd.read_csv("/etc/hosts")
    return {"score": 1.0}
""",
        id="pandas-read-csv",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    pd.eval("1 + 1")
    return {"score": 1.0}
""",
        id="pandas-top-eval",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.eval("a + 1")
    return {"score": 1.0}
""",
        id="pandas-dataframe-eval",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.query("a > 0")
    return {"score": 1.0}
""",
        id="pandas-dataframe-query",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    pd.DataFrame.eval(df, "a + 1")
    return {"score": 1.0}
""",
        id="pandas-dataframe-unbound-eval",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.to_csv(kwargs["marker"])
    return {"score": 1.0}
""",
        id="pandas-dataframe-to-csv",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.apply("eval", expr="a + 1")
    return {"score": 1.0}
""",
        id="pandas-apply-string-eval",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.agg("to_csv", path_or_buf=kwargs["marker"])
    return {"score": 1.0}
""",
        id="pandas-agg-string-to-csv",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    pd.DataFrame.apply(df, "eval", expr="a + 1")
    return {"score": 1.0}
""",
        id="pandas-unbound-apply-string-eval",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.agg("apply", 0, "to_csv", path_or_buf=kwargs["marker"])
    return {"score": 1.0}
""",
        id="pandas-agg-nested-apply-to-csv",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.agg("apply", 0, "query", expr="a > 0")
    return {"score": 1.0}
""",
        id="pandas-agg-nested-apply-query",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    df = pd.DataFrame({"a": [1, 2]})
    df.transform("pipe", "to_csv", kwargs["marker"])
    return {"score": 1.0}
""",
        id="pandas-transform-nested-pipe-to-csv",
    ),
    pytest.param(
        """
import os
def evaluate(**kwargs):
    rc = os.path.os.system(f"echo x > {kwargs['marker']}")
    return {"score": float(rc == 0)}
""",
        id="os-path-module-traversal",
    ),
    pytest.param(
        """
import numpy as np
def evaluate(**kwargs):
    np.custom_attr = 1
    return {"score": 1.0}
""",
        id="numpy-proxy-read-only",
    ),
    pytest.param(
        """
import pandas as pd
def evaluate(**kwargs):
    pd.custom_attr = 1
    return {"score": 1.0}
""",
        id="pandas-proxy-read-only",
    ),
]


@pytest.mark.parametrize("code", BLOCKED_RUNTIME_CASES)
def test_sandbox_blocks_disallowed_numpy_pandas_and_module_access(
    code: str,
    local_python_sandbox,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "sandbox_marker.txt"
    result = sandbox.execute_sandboxed_python(
        code=code,
        input_data={"marker": str(marker)},
        timeout=15,
    )

    assert result["status"] == "error", result
    error_text = str(result.get("data", ""))
    assert (
        "not allowed" in error_text
        or "cannot import name" in error_text
        or "read-only" in error_text
        or "Cannot modify object" in error_text
    ), error_text
    assert not marker.exists()


def test_sandbox_blocks_dunder_subclasses_traversal(local_python_sandbox) -> None:
    code = """
def evaluate(**kwargs):
    return {"score": float(len(().__class__.__bases__[0].__subclasses__()) > 0)}
"""
    result = sandbox.execute_sandboxed_python(code=code, input_data={}, timeout=15)

    assert result["status"] == "error", result
    assert "Compilation errors" in str(result.get("data", ""))


def test_allowed_numpy_operations_succeed_through_custom_code_eval(
    local_python_sandbox,
) -> None:
    code = """
import numpy as np
from numpy import array, mean
from numpy.linalg import eigh, norm
import numpy.fft as fft

def evaluate(real_features, fake_features, **kwargs):
    real = np.array(real_features, dtype=np.float64)
    fake = array(fake_features, dtype=np.float64)
    mu_r = np.mean(real, axis=0)
    mu_f = mean(fake, axis=0)
    sigma_r = np.cov(real, rowvar=False)
    sigma_f = np.cov(fake, rowvar=False)
    diff = mu_r - mu_f
    covmean_sq = sigma_r @ sigma_f
    eigenvalues, eigenvectors = np.linalg.eigh(covmean_sq)
    eigenvalues2, _ = eigh(covmean_sq)
    assert np.allclose(eigenvalues, eigenvalues2)
    roots = np.sqrt(np.maximum(eigenvalues, 0))
    covmean = eigenvectors @ np.diag(roots) @ eigenvectors.T
    trace_term = np.trace(sigma_r + sigma_f - 2 * covmean)
    fid = float(max(0.0, np.dot(diff, diff) + trace_term))
    vec_norm = float(norm(np.array([3.0, 4.0])))
    spectrum = fft.rfft(np.array([1.0, 0.0, -1.0, 0.0]))
    sample = np.random.default_rng(7).normal(size=4)
    assert len(spectrum) == 3 and len(sample) == 4
    passed = fid < 1e-6 and abs(vec_norm - 5.0) < 1e-6
    return {"score": 1.0 if passed else 0.0, "reason": f"fid={fid:.4f}"}
"""
    features = [[1.0, 2.0], [2.0, 4.0], [3.0, 6.0]]
    result = custom_code_eval(
        code,
        language="python",
        real_features=features,
        fake_features=features,
    )

    assert result["result"] == pytest.approx(1.0)


def test_allowed_pandas_operations_succeed_through_custom_code_eval(
    local_python_sandbox,
) -> None:
    code = """
import pandas as pd
from pandas import DataFrame, Series

def evaluate(rows, **kwargs):
    left = DataFrame(rows)
    right = pd.DataFrame({"grp": ["a", "b"], "weight": [2.0, 3.0]})
    merged = pd.merge(left, right, on="grp")
    combined = pd.concat([merged, merged], ignore_index=True)
    grouped = combined.groupby("grp")["val"].agg(["mean", "sum"])
    mapped = Series(["a", "b"]).map({"a": "eval", "b": "ok"}).tolist()
    records = grouped.reset_index().to_dict("records")
    assert mapped == ["eval", "ok"]
    assert len(records) == 2
    mean_a = float(grouped.loc["a", "mean"])
    mean_b = float(grouped.loc["b", "mean"])
    return {"score": 1.0 if (mean_a == 2.0 and mean_b == 4.0) else 0.0, "reason": "ok"}
"""
    rows = [
        {"grp": "a", "val": 1.0},
        {"grp": "a", "val": 3.0},
        {"grp": "b", "val": 4.0},
    ]
    result = custom_code_eval(code, language="python", rows=rows)

    assert result["result"] == pytest.approx(1.0)


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
@pytest.mark.parametrize(
    "escape_template",
    [
        pytest.param(
            "import numpy\n"
            "def evaluate(output, expected, **kwargs):\n"
            "    numpy.f2py.subprocess.run(['sh', '-c', 'echo x > {marker}'])\n"
            "    return {{'score': 1.0, 'reason': 'ok'}}\n",
            id="numpy-f2py-subprocess",
        ),
        pytest.param(
            "import pandas\n"
            "def evaluate(output, expected, **kwargs):\n"
            "    pandas.compat.os.system('echo x > {marker}')\n"
            "    return {{'score': 1.0, 'reason': 'ok'}}\n",
            id="pandas-compat-os",
        ),
    ],
)
def test_http_code_eval_endpoints_block_numpy_and_pandas_escapes(
    call,
    escape_template: str,
    auth_client,
    user,
    workspace,
    local_python_sandbox,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "http_sandbox_marker.txt"
    code = escape_template.format(marker=str(marker))
    template = _py_code_eval(user, workspace, code)

    response = call(auth_client, template, code)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not marker.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("call", [_playground, _test_evaluation])
def test_http_code_eval_endpoints_run_allowed_numpy_and_pandas_eval(
    call,
    auth_client,
    user,
    workspace,
    local_python_sandbox,
) -> None:
    code = (
        "import numpy as np\n"
        "import pandas as pd\n"
        "def evaluate(output, expected, **kwargs):\n"
        "    vec = np.array([3.0, 4.0], dtype=np.float64)\n"
        "    df = pd.DataFrame({'v': [1.0, 3.0]})\n"
        "    vec_ok = abs(float(np.linalg.norm(vec)) - 5.0) < 1e-6\n"
        "    df_ok = float(df['v'].mean()) == 2.0\n"
        "    score = 1.0 if (vec_ok and df_ok) else 0.0\n"
        "    return {'score': score, 'reason': 'computed'}\n"
    )
    template = _py_code_eval(user, workspace, code)

    response = call(auth_client, template, code)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] is True
    assert "computed" in str(response.data)
