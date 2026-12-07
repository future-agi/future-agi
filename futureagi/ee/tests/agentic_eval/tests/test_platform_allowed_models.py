"""Every model an operator can select as a platform default is fully configured.

Most calls build their payload from the general ModelConfigs lookups (location,
provider, output cap), while the final fallback reads the selected config
directly. A model is selectable only when both paths send it the same way, so
a retry never changes where a request is served.
"""

import json
from types import SimpleNamespace

import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils import model_config
from agentic_eval.core.utils.model_config import ModelConfigs, PlatformGeminiDefaults

MESSAGES = [{"role": "user", "content": "Is 2 + 2 equal to 4?"}]
ALLOWED = [
    (tier, model)
    for tier, policy in model_config._POLICY.items()
    for model in policy["allowed"]
]


@pytest.mark.unit
@pytest.mark.parametrize("tier,model", ALLOWED)
def test_allowed_default_is_sent_alike_on_main_path_and_fallback(
    monkeypatch, tier, model
):
    monkeypatch.setattr(llm_module, "log_to_clickhouse", lambda data: None)
    monkeypatch.setattr(LLM, "_init_client", lambda self, api_key: None)
    policy = PlatformGeminiDefaults.parse(json.dumps({tier: model}))
    selected = getattr(policy, tier)

    # The general lookups resolve it fully, bare or qualified.
    for name in (model, model.removeprefix("vertex_ai/")):
        assert ModelConfigs.get_config(name) is selected, name
        assert ModelConfigs.get_provider(name) == "vertex_ai", name
        assert ModelConfigs.get_vertex_location(name) in {"global", "us", "eu"}, name
        assert ModelConfigs.get_max_tokens(name), name

    llm = LLM(
        provider=ModelConfigs.get_provider(model),
        model_name=model,
        temperature=0.2,
        max_tokens=1_000_000,
    )
    main = llm._prepare_completion_payload(MESSAGES, None)
    assert main["model"] == model
    assert main["vertex_location"] == selected.vertex_location
    assert main["max_tokens"] == ModelConfigs.get_max_tokens(model)
    if tier != "standard":
        return  # The final fallback retries on the standard default only.

    sent = []
    message = SimpleNamespace(content="ok", tool_calls=None)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None
    )

    def completion(**kwargs):
        sent.append(kwargs)
        return response

    monkeypatch.setattr(llm_module, "PLATFORM_GEMINI", policy)
    monkeypatch.setattr(llm_module.litellm, "completion", completion)
    failed = {"model": model, "messages": MESSAGES, "max_tokens": 1000}
    assert llm._handle_final_fallback(MESSAGES, failed) == "ok"
    retry = sent[0]
    assert retry["model"] == model
    assert retry["model"].split("/")[0] == ModelConfigs.get_provider(model)
    assert retry.get("vertex_location") == main["vertex_location"]
