"""Verify sandboxed jinja2 proxy inside the local Python code-eval sandbox."""

import pytest

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import sandbox


@pytest.fixture
def local_python_sandbox(monkeypatch, settings):
    """Run Python code evals in the real local RestrictedPython subprocess."""
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "")
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
        patch_local_executor,
    )

    patch_local_executor(monkeypatch)
    settings.CLOUD_DEPLOYMENT = ""


BLOCKED_JINJA2_CASES = [
    pytest.param(
        """
import jinja2
def evaluate(**kwargs):
    rendered = jinja2.Template(
        "{{ ''.__class__.__mro__[1].__subclasses__() }}"
    ).render()
    return {"score": float(len(rendered) > 0)}
""",
        id="template-dunder-introspection",
    ),
    pytest.param(
        """
from jinja2 import Environment
def evaluate(**kwargs):
    rendered = Environment().from_string(
        "{{ ''.__class__.__mro__[1].__subclasses__() }}"
    ).render()
    return {"score": float(len(rendered) > 0)}
""",
        id="environment-dunder-introspection",
    ),
    pytest.param(
        """
import jinja2
def evaluate(**kwargs):
    loader = jinja2.FileSystemLoader("/etc")
    return {"score": float(loader is not None)}
""",
        id="filesystem-loader-attr",
    ),
    pytest.param(
        """
from jinja2.utils import import_string
def evaluate(**kwargs):
    os_mod = import_string("os")
    return {"score": float(os_mod is not None)}
""",
        id="from-jinja2-utils-import-string",
    ),
    pytest.param(
        """
import jinja2.loaders
def evaluate(**kwargs):
    return {"score": 1.0}
""",
        id="import-jinja2-loaders",
    ),
    pytest.param(
        """
import jinja2
def evaluate(**kwargs):
    env = jinja2.Environment(extensions=["jinja2.ext.do"])
    return {"score": float(env is not None)}
""",
        id="environment-extensions-kwarg",
    ),
    pytest.param(
        """
import jinja2
def evaluate(**kwargs):
    env = jinja2.Environment()
    env.add_extension("jinja2.ext.do")
    return {"score": 1.0}
""",
        id="environment-add-extension",
    ),
    pytest.param(
        """
import jinja2
def evaluate(**kwargs):
    env = jinja2.Environment()
    env.compile_templates("/tmp/jinja_out")
    return {"score": 1.0}
""",
        id="environment-compile-templates",
    ),
]


@pytest.mark.parametrize("code", BLOCKED_JINJA2_CASES)
def test_sandbox_blocks_disallowed_jinja2_access(
    code: str, local_python_sandbox
) -> None:
    result = sandbox.execute_sandboxed_python(
        code=code,
        input_data={"output": "a", "expected": "a"},
        timeout=15,
    )

    assert result["status"] == "error"


def test_sandbox_allows_safe_jinja2_rendering(local_python_sandbox) -> None:
    code = """
import jinja2
from jinja2 import Environment, Template
from jinja2.sandbox import SandboxedEnvironment

def evaluate(output, expected, **kwargs):
    r1 = Template("Hello {{ name }}").render(name=output)
    r2 = Environment().from_string("{{ items|length }}").render(items=[1, 2, 3])
    r3 = SandboxedEnvironment().from_string("{{ x }}").render(x=expected)
    r4 = jinja2.ImmutableSandboxedEnvironment().from_string("{{ v }}").render(v="ok")
    ok = r1 == "Hello world" and r2 == "3" and r3 == "same" and r4 == "ok"
    return {"score": 1.0 if ok else 0.0, "reason": "rendered"}
"""
    result = custom_code_eval(code, language="python", output="world", expected="same")

    assert result["result"] == pytest.approx(1.0)
