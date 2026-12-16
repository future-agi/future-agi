"""Wave 2 Group 2 unit tests: Multi-harness Path B, Multimodal Blind Evals, and Document Layers."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.serializers.hosted_harness import HarnessCallSerializer
from simulate.serializers.rl_evaluations import (
    RlEvaluationRequestSerializer,
    RlEvaluationSerializer,
)
from simulate.serializers.rl_runs import (
    RlEpisodeSerializer,
    RlHarnessSerializer,
    RlRunRequestSerializer,
)
from simulate.serializers.rl_ui import RlUiSupportSerializer
from simulate.services import (
    browser_surface,
    hosted_harness,
    hosted_harness_ingestion,
    rl_harness,
    rl_runs,
    rl_test_trials,
)

# --- P-B: rl_harness deterministic assignments & per-harness coverage ------------------------


def test_rl_harness_assignments_deterministic_over_sorted_full_train_roster() -> None:
    roster = {
        "task_d": "train",
        "task_b": "train",
        "task_a": "train",
        "task_c": "train",
        "task_test": "test",
    }
    names = ["opencode", "claude-code", "codex"]

    full = rl_harness.assignments(
        ["task_a", "task_b", "task_c", "task_d"], roster, names, trials=2
    )
    assert full == {
        "task_a": ["opencode", "opencode"],
        "task_b": ["claude-code", "claude-code"],
        "task_c": ["codex", "codex"],
        "task_d": ["opencode", "opencode"],
    }

    # Requesting any subset assigns the exact same harness per task.
    subset = rl_harness.assignments(["task_c", "task_b"], roster, names, trials=3)
    assert subset == {
        "task_c": ["codex", "codex", "codex"],
        "task_b": ["claude-code", "claude-code", "claude-code"],
    }

    with pytest.raises(ValueError, match="not in the train roster"):
        rl_harness.assignments(["task_test"], roster, names, trials=1)


def test_rl_harness_evaluation_assignments_repeats_all_harnesses() -> None:
    names = ["opencode", "codex", "mini-swe-agent"]
    assigned = rl_harness.evaluation_assignments(["t1", "t2"], names, trials=2)
    assert assigned == {
        "t1": [
            "opencode",
            "codex",
            "mini-swe-agent",
            "opencode",
            "codex",
            "mini-swe-agent",
        ],
        "t2": [
            "opencode",
            "codex",
            "mini-swe-agent",
            "opencode",
            "codex",
            "mini-swe-agent",
        ],
    }


def test_compute_per_harness_90_percent_coverage_and_ungraded_rule() -> None:
    harnesses = ["opencode", "codex"]
    # opencode: 10/10 graded (100% coverage), 8 passed, 2 failed
    # codex: 8/10 graded (80% coverage < 90%), 6 passed, 2 failed, 2 ungraded
    episodes = [
        *[{"harness": "opencode", "reward": 1.0, "tool_calls": 4} for _ in range(8)],
        *[{"harness": "opencode", "reward": 0.0, "tool_calls": 6} for _ in range(2)],
        *[{"harness": "codex", "reward": 1.0, "tool_calls": 5} for _ in range(6)],
        *[{"harness": "codex", "reward": 0.0, "tool_calls": 7} for _ in range(2)],
        *[{"harness": "codex", "reward": None, "tool_calls": 0} for _ in range(2)],
    ]
    per_harness, all_covered = rl_harness.compute_per_harness(
        episodes, harnesses, min_coverage_percent=90
    )

    # Pooled pass_rate must be withheld because codex is below 90% coverage.
    assert all_covered is False
    assert per_harness["opencode"]["graded"] == 10
    assert per_harness["opencode"]["passed"] == 8
    assert per_harness["opencode"]["failed"] == 2
    assert per_harness["opencode"]["ungraded"] == 0
    assert per_harness["opencode"]["pass_rate"] == 0.8
    assert per_harness["opencode"]["pass_rate_wilson_95"] is not None
    assert len(per_harness["opencode"]["pass_rate_wilson_95"]) == 2
    assert per_harness["opencode"]["mean_tool_calls"] == 4.4

    # Ungraded never counts as failure; below-coverage harness withholds its pass_rate.
    assert per_harness["codex"]["graded"] == 8
    assert per_harness["codex"]["passed"] == 6
    assert per_harness["codex"]["failed"] == 2
    assert per_harness["codex"]["ungraded"] == 2
    assert per_harness["codex"]["pass_rate"] is None
    assert per_harness["codex"]["pass_rate_wilson_95"] is None
    assert per_harness["codex"]["mean_tool_calls"] == 5.5

    # When both harnesses meet 90% coverage (9/10 each), all_covered is True.
    covered_episodes = [
        *[{"harness": "opencode", "reward": 1.0, "tool_calls": 3} for _ in range(9)],
        {"harness": "opencode", "reward": None, "tool_calls": None},
        *[{"harness": "codex", "reward": 1.0, "tool_calls": 5} for _ in range(9)],
        {"harness": "codex", "reward": None, "tool_calls": None},
    ]
    per_h2, all_covered2 = rl_harness.compute_per_harness(
        covered_episodes, harnesses, min_coverage_percent=90
    )
    assert all_covered2 is True
    assert per_h2["opencode"]["pass_rate"] == 1.0
    assert per_h2["codex"]["pass_rate"] == 1.0


# --- P-B: Serializers (bounds, uniqueness, unknown fields refused) ---------------------------


def test_rl_harness_serializer_defaults_bounds_and_unknown_field_refusal() -> None:
    s_default = RlHarnessSerializer(data={"names": ["opencode", "claude-code"]})
    assert s_default.is_valid(), s_default.errors
    assert s_default.validated_data == {
        "names": ["opencode", "claude-code"],
        "max_calls": 17,
        "timeout_seconds": 600,
        "context_tokens": 131072,
    }

    # Unknown field refused
    s_unknown = RlHarnessSerializer(
        data={"names": ["codex"], "extra_field": "nope"}
    )
    assert not s_unknown.is_valid()

    # Duplicate names refused
    s_dup = RlHarnessSerializer(data={"names": ["codex", "codex"]})
    assert not s_dup.is_valid()

    # Unknown harness name refused
    s_bad_name = RlHarnessSerializer(data={"names": ["gemini-cli"]})
    assert not s_bad_name.is_valid()

    # Empty names refused
    s_empty = RlHarnessSerializer(data={"names": []})
    assert not s_empty.is_valid()

    # Bounds checked
    for bad in (
        {"names": ["codex"], "max_calls": 0},
        {"names": ["codex"], "max_calls": 101},
        {"names": ["codex"], "timeout_seconds": 59},
        {"names": ["codex"], "timeout_seconds": 1801},
        {"names": ["codex"], "context_tokens": 4096},
        {"names": ["codex"], "context_tokens": 2_000_000},
    ):
        ser = RlHarnessSerializer(data=bad)
        assert not ser.is_valid(), f"Expected invalid for {bad}"

    # Additive fields exist on run, episode, evaluation, hosted call, and UI support serializers.
    assert "harness" in RlRunRequestSerializer().fields
    assert {"harness", "tool_calls", "stop_reason"} <= set(RlEpisodeSerializer().fields)
    assert "harness" in RlEvaluationRequestSerializer().fields
    assert {"harnesses", "per_harness", "mean_reward"} <= set(
        RlEvaluationSerializer().fields
    )
    assert "cli_harness" in HarnessCallSerializer().fields
    assert {"world_runtime", "unserved"} <= set(RlUiSupportSerializer().fields)


def test_receipt_reward_enforces_harness_not_run() -> None:
    harness_run = SimpleNamespace(
        payload={"metadata": {"cli_harness": {"names": ["codex"]}}}
    )
    receipt_without_cli = SimpleNamespace(
        status="passed",
        body={"call": {"policy_calls": 5, "reward_definition": rl_runs.REWARD_DEFINITION}},
    )
    val, code = rl_runs.receipt_reward(harness_run, receipt_without_cli)
    assert val is None
    assert code == rl_runs.HARNESS_NOT_RUN

    receipt_with_cli = SimpleNamespace(
        status="passed",
        body={
            "call": {
                "policy_calls": 5,
                "reward_definition": rl_runs.REWARD_DEFINITION,
                "cli_harness": {"harness": "codex", "tool_calls": 3, "stop_reason": "completed"},
            }
        },
    )
    val2, code2 = rl_runs.receipt_reward(harness_run, receipt_with_cli)
    assert val2 == 1.0
    assert code2 is None


def test_run_max_duration_seconds_respects_cli_harness_timeout() -> None:
    per_sc = hosted_harness._run_seconds_per_scenario(
        {"cli_harness": {"timeout_seconds": 600}}
    )
    assert per_sc == 780
    assert (
        hosted_harness.run_max_duration_seconds(
            300, 16, slots=8, seconds_per_scenario=per_sc
        )
        == 2 * 780
    )


# --- P-D1 + C-P3: Multimodal blind evaluations (rl_test_trials) ------------------------------


def test_blocks_to_openai_content_text_only_preserves_legacy_string() -> None:
    prompt = [
        {"type": "text", "text": "Hello customer"},
        {"type": "text", "text": "Order #123"},
    ]
    assert rl_test_trials._blocks_to_openai_content(prompt) == "Hello customer\n\nOrder #123"


def test_blocks_to_openai_content_image_and_audio_with_marker_strip() -> None:
    prompt = [
        {
            "type": "image",
            "data": "iVBORw0KGgo=",
            "mimeType": "image/png",
        },
        {
            "type": "text",
            "text": "[audio clip, 4.2 s, 16000 Hz mono WAV, in detail.futureagi_audio]",
            "detail": {
                "futureagi_audio": {
                    "data": "UklGRg==",
                    "mimeType": "audio/wav",
                    "sampleRate": 16000,
                    "numFrames": 67200,
                }
            },
        },
        {"type": "text", "text": "Transcribe the speech."},
    ]
    parts = rl_test_trials._blocks_to_openai_content(prompt)
    assert isinstance(parts, list)
    assert parts == [
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
        },
        {
            "type": "input_audio",
            "input_audio": {"data": "UklGRg==", "format": "wav"},
        },
        {"type": "text", "text": "Transcribe the speech."},
    ]
    # Audio marker text must never appear in emitted parts or in _text_of.
    serialized = json.dumps(parts)
    assert "[audio clip" not in serialized

    tool_answer = {"ok": True, "output": {"blocks": prompt}}
    assert rl_test_trials._text_of(tool_answer) == "Transcribe the speech."
    assert len(rl_test_trials._media_parts_of(tool_answer)) == 2


def test_trim_screenshot_history_keeps_target_and_last_three_screenshots() -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,TARGET"}},
                {"type": "text", "text": "Recreate this design"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,S0"}},
            ],
        },
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,S1"}}]},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,S2"}}]},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,S3"}}]},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,S4"}}]},
    ]
    trimmed = rl_test_trials._trim_screenshot_history(messages, max_screenshots=3)
    # Target image kept in prompt
    assert trimmed[1]["content"][0]["image_url"]["url"].endswith("TARGET")
    # S0 and S1 replaced with placeholder
    assert trimmed[1]["content"][2]["type"] == "text"
    assert trimmed[2]["content"][0]["type"] == "text"
    # Last 3 screenshots (S2, S3, S4) preserved intact
    assert trimmed[3]["content"][0]["image_url"]["url"].endswith("S2")
    assert trimmed[4]["content"][0]["image_url"]["url"].endswith("S3")
    assert trimmed[5]["content"][0]["image_url"]["url"].endswith("S4")


def test_preflight_refuses_blind_model_on_screen_environment() -> None:
    fake_eval = SimpleNamespace(
        policy_base_url="https://policy.example.com/v1",
        policy_model="text-only-model",
    )
    fake_resp = MagicMock(status_code=400, headers={})
    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.post.return_value = fake_resp

    with patch(
        "agentcc.services.url_safety.build_ssrf_safe_session",
        return_value=fake_session,
    ):
        fault = rl_test_trials._preflight(fake_eval, "sk-test", requires_vision=True)

    assert fault == rl_test_trials.CHECKPOINT_VISION_UNSUPPORTED


def test_play_submits_terminal_answer_and_uses_corpus_system_prompt() -> None:
    """When terminal_tool.arg is set and no speech tool exists, _play uses CORPUS_SYSTEM_PROMPT
    and submits plain-text model output as {terminal_tool.arg: text}."""
    sent_calls: list[tuple[str, dict]] = []
    seen_messages: list[list[dict]] = []

    fake_eval = SimpleNamespace(
        id="eval-1",
        state="running",
        stop_reason="",
        deadline_at=None,
        organization_id="org-1",
        organization=SimpleNamespace(id="org-1"),
        policy_secret="sec-1",
        policy_base_url="https://policy.example.com/v1",
        policy_model="vlm-1",
        agent_prompt="",
        api_key=None,
        locked_version=None,
        suite_release=None,
        refresh_from_db=lambda **kw: None,
        trial_rows=SimpleNamespace(filter=lambda **kw: SimpleNamespace(exists=lambda: True)),
    )
    fake_trial = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        task="snap.test.grp.0",
        attempts=0,
        busy_waits=0,
        session=None,
        checkpoint_asked_at=None,
    )
    fake_session = SimpleNamespace(
        id="sess-1",
        finished_at="2026-12-16T00:00:00Z",
        reward=1.0,
        refresh_from_db=lambda **kw: None,
    )
    fake_playable = SimpleNamespace(
        lock=None, name="fleurs_asr", environment_release=None
    )

    def fake_relay(session, method, path, body=b"", query=""):
        if path == "create":
            return 200, b"{}"
        if path.endswith("/prompt"):
            return 200, json.dumps(
                [
                    {
                        "type": "text",
                        "text": "[audio clip, 2.0 s, 16000 Hz mono WAV, in detail.futureagi_audio]",
                        "detail": {
                            "futureagi_audio": {
                                "data": "UklGRg==",
                                "mimeType": "audio/wav",
                            }
                        },
                    },
                    {"type": "text", "text": "Transcribe."},
                ]
            ).encode()
        if path.endswith("/task_tools"):
            return 200, json.dumps(
                {
                    "tools": [],
                    "terminal_tool": {"name": "submit_answer", "arg": "answer"},
                }
            ).encode()
        raise AssertionError(f"Unexpected relay path: {path}")

    def fake_ask(ev, key, trial, messages, tools):
        seen_messages.append(messages)
        return {"role": "assistant", "content": "hello world"}

    def fake_episode_call(self, tool, arguments):
        sent_calls.append((tool, arguments))
        return {"ok": True, "output": {"finished": True, "blocks": []}}

    with (
        patch.object(rl_test_trials, "stop_reason_of", return_value=None),
        patch.object(rl_test_trials, "_playable", return_value=fake_playable),
        patch.object(rl_test_trials.rl_sessions, "require_rl_usage"),
        patch.object(
            rl_test_trials.HostedHarnessSecret.no_workspace_objects,
            "filter",
            return_value=SimpleNamespace(
                first=lambda: SimpleNamespace(get_value=lambda: "sk-key")
            ),
        ),
        patch.object(rl_test_trials, "_open", return_value=fake_session),
        patch.object(rl_test_trials.rl_sessions, "check_create", return_value={"task_spec": "snap.test.grp.0"}),
        patch.object(rl_test_trials, "_boot", return_value=fake_session),
        patch.object(rl_test_trials, "_relay", side_effect=fake_relay),
        patch.object(rl_test_trials.rl_sessions, "record_start"),
        patch.object(rl_test_trials, "_touch", return_value=fake_session),
        patch.object(rl_test_trials, "_mark_checkpoint_asked"),
        patch.object(rl_test_trials, "_ask", side_effect=fake_ask),
        patch.object(rl_test_trials._Episode, "call", fake_episode_call),
    ):
        reward, code = rl_test_trials._play(fake_trial, fake_eval, last_start=1e18)

    assert reward == 1.0
    assert code is None
    assert sent_calls == [("submit_answer", {"answer": "hello world"})]
    assert seen_messages[0][0]["content"] == rl_test_trials.CORPUS_SYSTEM_PROMPT
    assert seen_messages[0][1]["content"] == [
        {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
        {"type": "text", "text": "Transcribe."},
    ]


# --- P-D2: Document layers 200-element / 256 KB caps & visual evidence projection -----------


def test_bound_document_layers_caps_200_elements_and_256kb() -> None:
    # >200 elements capped to 200
    many = {
        "schema_version": "alk.design-document.v1",
        "width": 1080,
        "height": 1080,
        "elements": [{"id": f"e{i}", "kind": "shape", "x": i, "y": 0} for i in range(250)],
    }
    bounded = hosted_harness_ingestion._bound_document_layers(many)
    assert isinstance(bounded, dict)
    assert len(bounded["elements"]) == 200
    assert bounded["truncated"] is True

    # >256 KB serialized capped below 256 KB
    huge = {
        "schema_version": "alk.design-document.v1",
        "elements": [
            {"id": f"e{i}", "kind": "text", "text": "x" * 5000} for i in range(100)
        ],
    }
    bounded_bytes = hosted_harness_ingestion._bound_document_layers(huge)
    assert isinstance(bounded_bytes, dict)
    assert hosted_harness_ingestion._json_byte_size(bounded_bytes) <= 256 * 1024
    assert len(bounded_bytes["elements"]) < 100
    assert bounded_bytes["truncated"] is True


def test_build_visual_evidence_includes_document_layers_and_final_render_url() -> None:
    call_exec = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "surface": "browser",
                "document_layers": {
                    "schema_version": "alk.design-document.v1",
                    "width": 1080,
                    "height": 1080,
                    "elements": [{"id": "e1", "kind": "text", "text": "Title"}],
                },
                "screenshots": [
                    {
                        "url": "https://cdn.example.com/render.png",
                        "frame_kind": "final_render",
                    }
                ],
            }
        }
    )
    with patch.object(
        browser_surface,
        "_resolve_media_url",
        side_effect=lambda url, key=None: url or f"https://signed.example.com/{key}",
    ):
        evidence = browser_surface.build_visual_evidence(call_exec)

    assert evidence is not None
    assert evidence["document_layers"]["elements"][0]["text"] == "Title"
    assert evidence["final_render_url"] == "https://cdn.example.com/render.png"
