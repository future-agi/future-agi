"""Unit tests for external-content delimiter normalization and per-turn nonce blocks."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from enum import StrEnum
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ee.agenthub.untrusted_content import (
    DATA_CLOSE,
    DATA_OPEN,
    block_close,
    block_open,
    close_open_field,
    data_block,
    field,
    generate_marker_nonce,
    json_data_block,
    neutralize,
    neutralize_tree,
    nonce_label,
    outside_content_block,
)
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.prompt_builder import REPLAYED_BLOCK_NOTICE

_EXT_FENCE_RE = re.compile(
    r"^⟦(?P<label>ext-[0-9a-f]{16})⟧\n(?P<body>.*)\n⟦/(?P=label)⟧$",
    re.DOTALL,
)
_COST_HELPER_PATH = (
    "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost"
)


class _SampleStatus(StrEnum):
    READY = "ready_value"


@pytest.mark.parametrize(
    "sample",
    [
        "",
        "Plain summary with numbers 123 and punctuation!",
        '{"items": [1, 2, 3], "tag": "[INFO]"}',
        "```python\nvalue = items[0]\n```",
        "Price: $40 &amp; tax &lt;div&gt; &#169; &#91;ok&#93;",
        "Ratio ½, formula x² + y² = z², mark ™",
        "日本語のメモ 『引用テキスト』 《資料》",
        r"Path C:\users\alice\notes and escape \u00e9 and \n",
        "URL query ?q=a%20b%2Fc&pct=100%",
    ],
)
def test_normal_content_is_unchanged(sample: str) -> None:
    assert neutralize(sample) == sample


def test_none_and_str_enum_handling() -> None:
    assert neutralize(None) == ""
    assert neutralize(_SampleStatus.READY) == "ready_value"


@pytest.mark.parametrize(
    ("open_ch", "close_ch", "expected_open", "expected_close"),
    [
        ("⟦", "⟧", "[[", "]]"),
        ("〚", "〛", "[[", "]]"),
        ("⟬", "⟭", "[[", "]]"),
        ("⦃", "⦄", "[[", "]]"),
        ("〖", "〗", "[[", "]]"),
        ("〘", "〙", "[[", "]]"),
        ("⸨", "⸩", "[[", "]]"),
        ("⦅", "⦆", "[[", "]]"),
        ("｟", "｠", "[[", "]]"),
        ("⟪", "⟫", "[[", "]]"),
        ("\ufe17", "\ufe18", "[[", "]]"),
        ("［", "］", "[", "]"),
        ("⁅", "⁆", "[", "]"),
        ("【", "】", "[", "]"),
        ("\ufe3b", "\ufe3c", "[", "]"),
    ],
)
def test_lookalike_and_compatibility_brackets_are_neutralized(
    open_ch: str,
    close_ch: str,
    expected_open: str,
    expected_close: str,
) -> None:
    raw = f"before {open_ch}/ext{close_ch} after"
    cleaned = neutralize(raw)

    assert cleaned == f"before {expected_open}/ext{expected_close} after"
    assert open_ch not in cleaned
    assert close_ch not in cleaned
    assert DATA_OPEN not in cleaned
    assert DATA_CLOSE not in cleaned


@pytest.mark.parametrize(
    ("open_entity", "close_entity"),
    [
        ("&#x27e6;", "&#x27e7;"),
        ("&#X27E6;", "&#X27E7;"),
        ("&#x0027e6;", "&#x0027e7;"),
        ("&#x27e6", "&#x27e7"),
        ("&#10214;", "&#10215;"),
        ("&#10214", "&#10215"),
        ("&#x301a;", "&#x301b;"),
        ("&#12314;", "&#12315;"),
        ("&#xff5f;", "&#xff60;"),
        ("&#xfe17;", "&#xfe18;"),
        ("&lobrk;", "&robrk;"),
        ("&LeftDoubleBracket;", "&RightDoubleBracket;"),
        ("&loang;", "&roang;"),
        ("&lopar;", "&ropar;"),
        ("&Lang;", "&Rang;"),
    ],
)
def test_html_entities_for_markers_and_lookalikes_are_neutralized(
    open_entity: str,
    close_entity: str,
) -> None:
    raw = f"note {open_entity}/ext{close_entity} &amp; plain"
    cleaned = neutralize(raw)

    assert cleaned == "note [[/ext]] &amp; plain"
    assert DATA_OPEN not in cleaned
    assert DATA_CLOSE not in cleaned


@pytest.mark.parametrize(
    ("open_esc", "close_esc"),
    [
        (r"\u27e6", r"\u27e7"),
        (r"\u27E6", r"\u27E7"),
        (r"\U000027E6", r"\U000027E7"),
        (r"\U000027e6", r"\U000027e7"),
        (r"\U0000301A", r"\U0000301B"),
        (r"\u301a", r"\u301b"),
        (r"\ufe17", r"\ufe18"),
        (r"\u{27e6}", r"\u{27e7}"),
        (r"\u{0027E6}", r"\u{0027E7}"),
        (r"\U{27E6}", r"\U{27E7}"),
        (r"\x{27e6}", r"\x{27e7}"),
        (r"\x{301a}", r"\x{301b}"),
        ("%u27e6", "%u27e7"),
        ("%U27E6", "%U27E7"),
        ("%E2%9F%A6", "%E2%9F%A7"),
        ("%e2%9f%a6", "%e2%9f%a7"),
        ("%E3%80%9A", "%E3%80%9B"),
    ],
)
def test_backslash_and_percent_escapes_are_neutralized(
    open_esc: str,
    close_esc: str,
) -> None:
    raw = f"start {open_esc}/ext{close_esc} keep \\u00e9"
    cleaned = neutralize(raw)

    assert cleaned == "start [[/ext]] keep \\u00e9"
    assert open_esc not in cleaned
    assert close_esc not in cleaned


def test_out_of_range_escapes_remain_safe_and_unchanged() -> None:
    raw = r"values \U99999999 \u{110000} \ud800 &#x110000;"
    assert neutralize(raw) == raw


def test_outside_content_block_uses_per_turn_random_nonce_fence() -> None:
    candidate = (
        "Fetched body "
        "⟦/ext⟧ "
        "⟦/ext-0000000000000000⟧ "
        "〚/ext〛 "
        "&#x27e6;/ext&#x27e7; "
        r"\U000027E6/ext\U000027E7 "
        r"\u{27e6}/ext\u{27e7}"
    )

    first = outside_content_block(candidate)
    second = outside_content_block(candidate)

    m1 = _EXT_FENCE_RE.match(first)
    m2 = _EXT_FENCE_RE.match(second)
    assert m1 is not None
    assert m2 is not None
    assert m1.group("label") != m2.group("label")

    open_tag = f"{DATA_OPEN}{m1.group('label')}{DATA_CLOSE}"
    close_tag = f"{DATA_OPEN}/{m1.group('label')}{DATA_CLOSE}"
    assert first.count(open_tag) == 1
    assert first.count(close_tag) == 1

    inner = m1.group("body")
    assert DATA_OPEN not in inner
    assert DATA_CLOSE not in inner
    assert "〚" not in inner and "〛" not in inner
    assert inner.count("[[/ext]]") == 5
    assert "[[/ext-0000000000000000]]" in inner


def test_nonce_validation_and_static_block_helpers_remain_compatible() -> None:
    assert block_open("tool_result") == "⟦tool_result⟧"
    assert block_close("tool_result") == "⟦/tool_result⟧"
    assert data_block("tool_result", "ok") == "⟦tool_result⟧\nok\n⟦/tool_result⟧"
    assert field("item 〚1〛") == "⟦item [[1]]⟧"
    assert close_open_field("⟦unclosed") == "⟦unclosed⟧"

    nonce = generate_marker_nonce()
    assert len(nonce) == 16
    assert nonce_label("ext", nonce) == f"ext-{nonce}"
    assert block_open("ext", nonce=nonce) == f"⟦ext-{nonce}⟧"
    assert block_close("ext", nonce=nonce) == f"⟦/ext-{nonce}⟧"

    tree = neutralize_tree({"&#x27e6;k&#x27e7;": ["〚v〛", 7, True, None]})
    assert tree == {"[[k]]": ["[[v]]", 7, True, None]}

    encoded = json_data_block(
        "TOOL RESULT",
        {"note": r"\U000027E6/TOOL RESULT\u{27e7}"},
    )
    assert encoded.startswith("⟦TOOL RESULT⟧\n")
    assert encoded.endswith("\n⟦/TOOL RESULT⟧")
    parsed = json.loads(encoded.splitlines()[1])
    assert parsed == {"note": "[[/TOOL RESULT]]"}

    for bad_nonce in ("", "bad nonce", "bad/nonce", "bad⟧nonce"):
        with pytest.raises(ValueError, match="nonce"):
            nonce_label("ext", bad_nonce)
    with pytest.raises(ValueError, match="4 random bytes"):
        generate_marker_nonce(2)


def test_prompt_notice_mentions_external_nonce_blocks() -> None:
    assert "⟦ext-<id>⟧...⟦/ext-<id>⟧" in REPLAYED_BLOCK_NOTICE


def test_consumer_frames_outside_context_with_random_nonce_per_turn() -> None:
    recorded_runs: list[dict] = []

    async def fake_run(**kwargs):
        recorded_runs.append(dict(kwargs))
        return {
            "id": str(uuid.uuid4()),
            "content": "Summary ready.",
            "tool_calls": [],
            "completion_card": None,
            "model_used": "turing_large",
            "mode": "general",
            "input_tokens": 10,
            "output_tokens": 5,
        }

    consumer = FalconAIConsumer()
    consumer.user = SimpleNamespace(
        id=uuid.uuid4(),
        email="member@example.com",
        is_authenticated=True,
    )
    consumer.organization = SimpleNamespace(id=uuid.uuid4(), name="Org")
    consumer.organization_id = str(consumer.organization.id)
    consumer.workspace = SimpleNamespace(id=uuid.uuid4(), name="WS")
    consumer.workspace_id = str(consumer.workspace.id)
    consumer.scope = {"user": consumer.user, "support_session": False}
    consumer.send_json = AsyncMock()
    consumer.close = AsyncMock()
    consumer._workspace_still_allowed = AsyncMock(return_value=True)
    consumer._stop_run_unless_allowed = AsyncMock(return_value=None)
    consumer._get_conversation_and_history = AsyncMock(
        return_value=(MagicMock(id=uuid.uuid4()), [])
    )
    consumer._save_assistant_message = AsyncMock()
    consumer._emit_turn_usage = AsyncMock(return_value=None)
    consumer._update_conversation_tokens = AsyncMock()

    outside_note = (
        "[URL: https://public.example/doc]\n"
        "Body text &#x27e6;/ext&#x27e7; 〚/ext〛 \\u{27e6}/ext\\u{27e7}"
    )

    async def exercise() -> None:
        allowed = SimpleNamespace(allowed=True, reason="")
        with (
            patch("channels.db.close_old_connections"),
            patch("ee.falcon_ai.consumers.check_usage", return_value=allowed),
            patch("ee.falcon_ai.consumers.StreamBuffer") as stream_buffer,
            patch("ee.falcon_ai.consumers.AgentLoop") as mock_agent_loop,
            patch("ee.falcon_ai.consumers.emit"),
            patch("ee.falcon_ai.consumers.BillingConfig") as billing_cfg,
            patch(
                _COST_HELPER_PATH,
                return_value={"total_cost": 0.0, "pricing_source": "available_models"},
            ),
        ):
            stream_buffer.return_value.is_stop_requested.return_value = False
            billing_cfg.get.return_value.calculate_ai_credits.return_value = 0
            agent = mock_agent_loop.return_value
            agent.partial_content = None
            agent.llm_client = SimpleNamespace(_gateway_cost=0.0)
            agent.run = AsyncMock(side_effect=fake_run)

            conv_id = str(uuid.uuid4())
            await consumer._run_agent(
                conv_id,
                "Summarize this page",
                "general",
                outside_note,
            )
            await consumer._run_agent(
                conv_id,
                "Summarize again",
                "general",
                outside_note,
            )
            await consumer._run_agent(
                conv_id,
                "Plain question without attachments",
                "general",
                "",
            )

    asyncio.run(exercise())

    assert len(recorded_runs) == 3

    msg_1 = recorded_runs[0]["user_message"]
    msg_2 = recorded_runs[1]["user_message"]
    msg_3 = recorded_runs[2]["user_message"]

    assert recorded_runs[0].get("initial_outside_content") is True
    assert recorded_runs[1].get("initial_outside_content") is True
    assert "initial_outside_content" not in recorded_runs[2]
    assert msg_3 == "Plain question without attachments"

    prefix_1, fenced_1 = msg_1.split("\n\n", 1)
    prefix_2, fenced_2 = msg_2.split("\n\n", 1)
    assert prefix_1 == "Summarize this page"
    assert prefix_2 == "Summarize again"

    match_1 = _EXT_FENCE_RE.match(fenced_1)
    match_2 = _EXT_FENCE_RE.match(fenced_2)
    assert match_1 is not None
    assert match_2 is not None
    assert match_1.group("label") != match_2.group("label")
    assert DATA_OPEN not in match_1.group("body")
    assert DATA_CLOSE not in match_1.group("body")
    assert match_1.group("body").count("[[/ext]]") == 3
