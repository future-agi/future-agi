"""FixYourAgent hands every optimizer the saved credentials' provider.

Each optimizer maps the saved credentials by the provider they were saved
for, so FixYourAgent passes that provider to every optimizer type. Before
the baseline or any model call it refuses credentials the optimizer's own
model calls can't use: no known provider, a model name for another
provider, or a saved JSON credential sent under a different teacher model.
"""

import re
from unittest.mock import Mock

import socket

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

pytest.importorskip("optuna")  # Optional agent-optimizer extras.
pytest.importorskip("gepa")


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "llm.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


SYNTHETIC_KEY = "sk-synthetic-not-a-real-key"
SYNTHETIC_JSON = {"api_key": SYNTHETIC_KEY, "api_base": "https://llm.example.test/v1"}
HOSTED_MODEL = "my-hosted-model"
PROMPT = "Answer {{q}}"
OPTIMIZER_CLASSES = {
    "random_search": "RandomSearchOptimizer",
    "metaprompt": "MetaPromptOptimizer",
    "bayesian": "BayesianSearchOptimizer",
    "protegi": "ProTeGi",
    "promptwizard": "PromptWizardOptimizer",
    "gepa": "GEPAOptimizer",
}


def _scenarios():
    return [{"call_execution_id": "synthetic-1", "input": {"q": "Synthetic one?"}}]


def _optimize(agent_module, optimizer_type, **overrides):
    kwargs = {
        "initial_agent_prompt": PROMPT,
        "scenarios": _scenarios(),
        "optimizer_type": optimizer_type,
        "optimizer_config": {},
        "optimization_model": HOSTED_MODEL,
        "api_key": SYNTHETIC_JSON,
        "api_key_provider": "openai",
        "use_direct_evaluation": True,
        "skip_baseline": True,
    }
    kwargs.update(overrides)
    return agent_module.FixYourAgent().optimize(**kwargs)


@pytest.fixture
def agent_module(monkeypatch):
    from ee.agenthub.fix_your_agent import fix_your_agent

    monkeypatch.setattr(fix_your_agent, "update_agent_optimiser_run_step", Mock())
    return fix_your_agent


def _record_optimize(monkeypatch, agent_module, optimizer_type):
    from ee.agent_opt.types import OptimizationResult

    seen = {}

    def fake_optimize(self, **kwargs):
        seen.update(kwargs)
        return OptimizationResult(best_prompt=PROMPT, history=[])

    optimizer_class = getattr(agent_module, OPTIMIZER_CLASSES[optimizer_type])
    monkeypatch.setattr(optimizer_class, "optimize", fake_optimize)
    return seen


@pytest.mark.parametrize("optimizer_type", sorted(OPTIMIZER_CLASSES))
def test_every_optimizer_gets_the_credentials_provider(
    monkeypatch, agent_module, optimizer_type
):
    seen = _record_optimize(monkeypatch, agent_module, optimizer_type)

    _optimize(agent_module, optimizer_type)

    assert seen["api_key"] == SYNTHETIC_JSON
    assert seen["api_key_provider"] == "openai"


@pytest.mark.parametrize("optimizer_type", sorted(OPTIMIZER_CLASSES))
def test_configured_provider_never_replaces_the_saved_one(
    monkeypatch, agent_module, optimizer_type
):
    seen = _record_optimize(monkeypatch, agent_module, optimizer_type)

    _optimize(
        agent_module,
        optimizer_type,
        optimizer_config={"api_key_provider": "anthropic"},
    )

    assert seen["api_key_provider"] == "openai"


@pytest.mark.parametrize("optimizer_type", sorted(OPTIMIZER_CLASSES))
@pytest.mark.parametrize(
    "credential",
    [SYNTHETIC_KEY, SYNTHETIC_JSON],
    ids=["string-key", "json-credential"],
)
def test_credentials_without_provider_are_refused_first(
    agent_module, optimizer_type, credential
):
    from model_hub.utils.custom_model_credentials import PROVIDER_UNKNOWN

    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        _optimize(
            agent_module,
            optimizer_type,
            api_key=credential,
            api_key_provider=None,
        )
    agent_module.update_agent_optimiser_run_step.assert_not_called()


@pytest.mark.parametrize("optimizer_type", sorted(OPTIMIZER_CLASSES))
def test_model_for_another_provider_is_refused_first(agent_module, optimizer_type):
    from model_hub.utils.custom_model_credentials import MODEL_PROVIDER_MISMATCH

    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        _optimize(
            agent_module,
            optimizer_type,
            optimization_model="vertex_ai/gemini-2.5-pro",
            api_key=SYNTHETIC_KEY,
            api_key_provider="anthropic",
        )
    agent_module.update_agent_optimiser_run_step.assert_not_called()


@pytest.mark.parametrize("optimizer_type", ["random_search", "bayesian"])
def test_teacher_override_with_saved_json_credential_is_refused_first(
    agent_module, optimizer_type
):
    from simulate.utils.llm import TEACHER_MODEL_OVERRIDE_NOT_SUPPORTED

    with pytest.raises(
        ValueError, match=re.escape(TEACHER_MODEL_OVERRIDE_NOT_SUPPORTED)
    ):
        _optimize(
            agent_module,
            optimizer_type,
            optimizer_config={"teacher_model": "gpt-4o"},
        )
    agent_module.update_agent_optimiser_run_step.assert_not_called()


@pytest.mark.parametrize("optimizer_type", ["random_search", "bayesian"])
def test_teacher_model_is_the_one_checked(agent_module, optimizer_type):
    from model_hub.utils.custom_model_credentials import MODEL_PROVIDER_MISMATCH

    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        _optimize(
            agent_module,
            optimizer_type,
            optimizer_config={"teacher_model": "vertex_ai/gemini-2.5-pro"},
            optimization_model="claude-sonnet-4",
            api_key=SYNTHETIC_KEY,
            api_key_provider="anthropic",
        )
    agent_module.update_agent_optimiser_run_step.assert_not_called()
