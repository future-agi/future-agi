import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import ModelConfigs
from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
    _PROMPT_VARIABLE_FALLBACK,
    SyntheticDataAgent,
)

LONG_PROMPT_BODY = (
    "Analyze supply chain risk across {{DOMAIN}} over {{TIME_WINDOW}} covering "
    "{{TOTAL_DOCUMENTS}} filings from {{SOURCE_TYPES}} across {{REGIONS}}. "
    "Incorporate {{CONTEXT_NOTES}} and evaluate {{SUPPLY_CHAIN_DATA}}. "
) * 20

SUPPLY_CHAIN_VARIABLES = [
    "DOMAIN",
    "TIME_WINDOW",
    "TOTAL_DOCUMENTS",
    "SOURCE_TYPES",
    "REGIONS",
    "CONTEXT_NOTES",
    "SUPPLY_CHAIN_DATA",
]


_PROVIDER_ENV_VARS = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)


@pytest.fixture(autouse=True)
def vertex_platform_env(monkeypatch):
    """A hosted deployment: platform Vertex credentials and no other provider keys."""
    for var in _PROVIDER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/fake-gcp-sa.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "fake-gcp-project")


def _reply(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


@pytest.mark.django_db
def test_generate_variables_endpoint_uses_single_fast_call_without_eager_init(
    auth_client,
):
    generated_rows = [
        {
            "DOMAIN": f"Semiconductor logistics {idx}",
            "TIME_WINDOW": f"Q{idx} 2026",
            "TOTAL_DOCUMENTS": str(100 + idx),
            "SOURCE_TYPES": "customs filings, port advisories",
            "REGIONS": "East Asia, Western Europe",
            "CONTEXT_NOTES": f"Port congestion notice {idx}",
            "SUPPLY_CHAIN_DATA": f"Lead times rose {idx * 4}% at Rotterdam",
        }
        for idx in range(1, 4)
    ]

    with (
        patch.object(LLM, "_init_client") as init_client,
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion_async", return_value=None),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            return_value=_reply(json.dumps({"rows": generated_rows})),
        ) as acompletion,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager") as embed_mgr,
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager") as task_mgr,
    ):
        response = auth_client.post(
            "/model-hub/prompt-templates/generate-variables/",
            {
                "prompt_name": "Supply Chain Risk Briefing",
                "prompt_instructions": [LONG_PROMPT_BODY],
                "variable_names": SUPPLY_CHAIN_VARIABLES,
                "variable_count": 3,
                "generation_type": "prompt",
            },
            format="json",
        )

    assert response.status_code == 200, response.data
    variables = response.json()["result"]["variables"]
    assert list(variables.keys()) == SUPPLY_CHAIN_VARIABLES
    assert all(len(values) == 3 for values in variables.values())
    assert variables["DOMAIN"] == [
        "Semiconductor logistics 1",
        "Semiconductor logistics 2",
        "Semiconductor logistics 3",
    ]
    embed_mgr.assert_not_called()
    task_mgr.assert_not_called()
    assert init_client.call_count == 1
    assert acompletion.await_count == 1
    call_kwargs = acompletion.await_args.kwargs
    assert call_kwargs["model"] == ModelConfigs.VERTEX_GEMINI_3_1_FLASH_LITE.model_name
    assert call_kwargs["thinking"] == {"type": "disabled"}
    assert call_kwargs["response_format"] == {"type": "json_object"}


def test_prompt_variables_preserve_space_names_and_deduplicate_columns():
    payload_json = json.dumps(
        {
            "rows": [
                {"Customer_Name": "Priya Nair", "Order_Status": "Shipped"},
                {"Customer_Name": "Liam Chen", "Order_Status": "Pending"},
            ]
        }
    )
    fenced_reply = f"```json\n{payload_json}\n```"
    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion_async", return_value=None),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            return_value=_reply(fenced_reply),
        ) as acompletion,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager") as embed_mgr,
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager") as task_mgr,
    ):
        agent = SyntheticDataAgent()
        df = agent.generate_and_validate(
            {
                "prompt_name": "Order Update",
                "prompt_instructions": (
                    "Notify {{Customer Name}} about {{Order Status}}."
                ),
                "variable_names": ["Customer Name", "Order Status", "Customer Name"],
                "batch_size": 2,
                "generation_type": "prompt",
            }
        )

    assert list(df.columns) == ["Customer Name", "Order Status"]
    assert df["Customer Name"].tolist() == ["Priya Nair", "Liam Chen"]
    assert df["Order Status"].tolist() == ["Shipped", "Pending"]
    assert acompletion.await_count == 1
    embed_mgr.assert_not_called()
    task_mgr.assert_not_called()


def test_prompt_variables_zero_batch_and_single_retry_recovery():
    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion_async", return_value=None),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            side_effect=[
                _reply("not json at all"),
                _reply(json.dumps({"rows": [{"topic": "Billing", "tone": "Calm"}]})),
            ],
        ) as acompletion,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager") as embed_mgr,
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager") as task_mgr,
    ):
        agent = SyntheticDataAgent()
        empty_df = agent.generate_and_validate(
            {
                "prompt_name": "Support Reply",
                "variable_names": ["topic", "tone"],
                "batch_size": 0,
                "generation_type": "prompt",
            }
        )
        assert list(empty_df.columns) == ["topic", "tone"]
        assert len(empty_df) == 0
        assert acompletion.await_count == 0

        recovered_df = agent.generate_and_validate(
            {
                "prompt_name": "Support Reply",
                "variable_names": ["topic", "tone"],
                "batch_size": 1,
                "generation_type": "prompt",
            }
        )

    assert recovered_df["topic"].tolist() == ["Billing"]
    assert recovered_df["tone"].tolist() == ["Calm"]
    assert acompletion.await_count == 2
    embed_mgr.assert_not_called()
    task_mgr.assert_not_called()


def test_prompt_variables_chunks_large_batch_in_parallel_and_pads_shortage():
    first_chunk = [{"topic": f"Topic {i}", "tone": "Formal"} for i in range(10)]
    second_chunk = [{"topic": "Topic 10", "tone": ""}]

    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion_async", return_value=None),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            side_effect=[
                _reply(json.dumps({"rows": first_chunk})),
                _reply(json.dumps({"rows": second_chunk})),
            ],
        ) as acompletion,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager"),
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager"),
    ):
        agent = SyntheticDataAgent()
        df = agent.generate_and_validate(
            {
                "prompt_name": "Multi-row Prompt",
                "variable_names": ["topic", "tone"],
                "batch_size": 12,
                "generation_type": "prompt",
            }
        )

    assert acompletion.await_count == 2
    assert list(df.columns) == ["topic", "tone"]
    assert len(df) == 12
    assert df["topic"].tolist()[10] == "Topic 10"
    assert df["tone"].tolist()[10] == _PROMPT_VARIABLE_FALLBACK
    assert df["topic"].tolist()[11] == _PROMPT_VARIABLE_FALLBACK
    assert df["tone"].tolist()[11] == _PROMPT_VARIABLE_FALLBACK


def test_lazy_embedding_and_llm_properties_defer_init_until_accessed():
    with (
        patch.object(LLM, "_init_client") as init_client,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager") as embed_mgr,
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager") as task_mgr,
    ):
        embed_mgr.return_value.get_syn_embedding.return_value = "cached-embedder"
        agent = SyntheticDataAgent(
            provider="openai", model_name="gpt-4o", api_key="test-only-key"
        )

        embed_mgr.assert_not_called()
        task_mgr.assert_not_called()
        init_client.assert_not_called()

        assert agent.embedding_model == "cached-embedder"
        assert agent.embedding_model == "cached-embedder"
        assert embed_mgr.call_count == 1

        llm_first = agent.llm
        llm_second = agent.llm
        assert llm_first is llm_second
        assert llm_first.model_name == "gpt-4o"
        assert init_client.call_count == 1


def test_prompt_variables_use_the_resolved_provider_without_vertex(monkeypatch):
    # A self-hosted deployment has no platform Vertex credentials: the fast path
    # must use the resolved provider, never switch to the platform Vertex model.
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=False),
        patch.object(LLM, "_try_gateway_completion_async", return_value=None),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            return_value=_reply(
                json.dumps({"rows": [{"topic": "Refunds", "tone": "Warm"}]})
            ),
        ) as acompletion,
        patch(f"{SyntheticDataAgent.__module__}.EmbeddingManager") as embed_mgr,
        patch(f"{SyntheticDataAgent.__module__}.SyntheticTaskManager"),
    ):
        agent = SyntheticDataAgent(
            provider="openai", model_name="gpt-4o", api_key="test-only-key"
        )
        df = agent.generate_and_validate(
            {
                "prompt_name": "Support Reply",
                "variable_names": ["topic", "tone"],
                "batch_size": 1,
                "generation_type": "prompt",
            }
        )

    assert df.to_dict("records") == [{"topic": "Refunds", "tone": "Warm"}]
    assert acompletion.await_count == 1
    call_kwargs = acompletion.await_args.kwargs
    assert call_kwargs["model"] != ModelConfigs.VERTEX_GEMINI_3_1_FLASH_LITE.model_name
    assert "gpt-4o" in call_kwargs["model"]
    assert "thinking" not in call_kwargs
    assert agent.llm.provider == "openai"
    embed_mgr.assert_not_called()
