"""Unit tests for the eleven voice math CustomCodeEval YAML definitions."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from django.core.cache import cache

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    _yaml_to_template_fields,
    load_yaml_evals,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate

FUNCTION_DIR = Path(__file__).resolve().parent.parent / "function"

VOICE_MATH_EVALS = {
    248: ("time_to_first_word", "Time To First Word"),
    249: ("turn_latency_distribution", "Turn Latency Distribution"),
    251: ("interruption_rate", "Interruption Rate"),
    252: ("talk_listen_ratio", "Talk Listen Ratio"),
    258: ("reprompt_rate", "Reprompt Rate"),
    259: ("task_abandonment_rate", "Task Abandonment Rate"),
    260: ("containment_rate", "Containment Rate"),
    261: ("first_contact_resolution", "First Contact Resolution"),
    264: ("monologue_detection", "Monologue Detection"),
    265: ("packet_loss_audio_quality", "Packet Loss Audio Quality"),
    267: ("consistency_index", "Consistency Index"),
}


def _load_eval(name: str) -> tuple[dict[str, Any], Any]:
    path = FUNCTION_DIR / f"{name}.yaml"
    definition = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = definition["config"]["code"]
    ast.parse(code)
    namespace: dict[str, Any] = {}
    exec(compile(code, str(path), "exec"), namespace)  # noqa: S102
    return definition, namespace["evaluate"]


def test_voice_math_evals_load_with_unique_ids_and_metadata() -> None:
    evals = load_yaml_evals()
    ids = [entry["eval_id"] for entry in evals]
    names = [entry["name"] for entry in evals]
    assert len(ids) == len(set(ids))
    assert len(names) == len(set(names))
    assert SYSTEM_EVALS_VERSION >= 55

    by_name = {entry["name"]: entry for entry in evals}
    for eval_id, (name, display_name) in VOICE_MATH_EVALS.items():
        entry = by_name[name]
        assert entry["eval_id"] == eval_id
        assert entry["display_name"] == display_name
        assert "_" not in entry["display_name"]
        assert entry["eval_tags"] == ["Voice", "Latency", "Call Metrics"]
        assert entry["visible_ui"] is False
        assert entry["config"]["eval_type_id"] == "CustomCodeEval"
        fields = _yaml_to_template_fields(entry)
        assert fields["eval_id"] == eval_id
        assert fields["eval_type"] == "code"
        assert fields["eval_tags"] == ["Voice", "Latency", "Call Metrics"]
        assert fields["config"]["display_name"] == display_name


@pytest.mark.django_db
def test_seeder_installs_voice_math_evals_from_version_54() -> None:
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        names = [spec[0] for spec in VOICE_MATH_EVALS.values()]
        EvalTemplate.no_workspace_objects.filter(
            name__in=names, owner="system"
        ).delete()
        cache.set("system_evals_version", 54, timeout=None)

        created, _updated, _skipped = seed_evals()
        assert created == len(VOICE_MATH_EVALS)
        for eval_id, (name, _) in VOICE_MATH_EVALS.items():
            tpl = EvalTemplate.no_workspace_objects.get(
                name=name, owner="system", eval_id=eval_id
            )
            assert tpl.eval_type == "code"
            assert tpl.visible_ui is False
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)


# 1. time_to_first_word (248)
class TestTimeToFirstWord:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("time_to_first_word")
        fast = fn("", "", "", "", call_metrics={"time_to_first_word_ms": 400})
        slow = fn("", "", "", "", call_metrics={"time_to_first_word_ms": 3200})
        mid = fn("", "", "", "", call_metrics={"time_to_first_word_ms": 1750})
        assert fast["score"] == 1.0
        assert slow["score"] == 0.0
        assert mid["score"] == 0.5

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("time_to_first_word")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_transcript_skips_without_pair(self) -> None:
        _, fn = _load_eval("time_to_first_word")
        single = [{"role": "assistant", "start_ms": 200, "end_ms": 900}]
        res = fn("", single, "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_missing_call_metrics_uses_transcript_and_rejects_nan(self) -> None:
        _, fn = _load_eval("time_to_first_word")
        turns = [
            {"role": "user", "start_ms": 0, "end_ms": 1000},
            {"role": "assistant", "start_ms": 1500, "end_ms": 2200},
        ]
        assert fn("", json.dumps(turns), "", "")["score"] == 1.0
        with pytest.raises(ValueError, match="Non-finite"):
            fn("", "", "", "", call_metrics={"time_to_first_word_ms": float("nan")})


# 2. turn_latency_distribution (249)
class TestTurnLatencyDistribution:
    def test_happy_path_reports_percentiles_and_direction(self) -> None:
        _, fn = _load_eval("turn_latency_distribution")
        fast = fn(
            "",
            "",
            "",
            "",
            call_metrics={"turn_latencies_ms": [300, 450, 600, 750]},
        )
        slow = fn(
            "",
            "",
            "",
            "",
            call_metrics={"turn_latencies_ms": [3000, 3600, 4000]},
        )
        assert fast["score"] == 1.0
        assert "p50=" in fast["reason"]
        assert "p95=" in fast["reason"]
        assert "p99=" in fast["reason"]
        assert slow["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("turn_latency_distribution")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_edge_case(self) -> None:
        _, fn = _load_eval("turn_latency_distribution")
        res = fn("", [{"role": "assistant", "latency_ms": 800}], "", "")
        assert res["score"] == 1.0
        assert "1 turns" in res["reason"]

    def test_missing_call_metrics_skips_and_rejects_nan(self) -> None:
        _, fn = _load_eval("turn_latency_distribution")
        chat = [{"role": "user", "content": "hi"}]
        assert fn("", chat, "", "")["status"] == "skipped"
        with pytest.raises(ValueError, match="Non-finite"):
            fn("", "", "", "", call_metrics={"turn_latencies_ms": [float("inf")]})


# 3. interruption_rate (251)
class TestInterruptionRate:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("interruption_rate")
        clean = fn(
            "",
            "",
            "",
            "",
            call_metrics={"interruption_count": 0, "duration_seconds": 120},
        )
        noisy = fn(
            "",
            "",
            "",
            "",
            call_metrics={"interruption_count": 6, "duration_seconds": 120},
        )
        assert clean["score"] == 1.0
        assert noisy["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("interruption_rate")
        res = fn("", "", "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_edge_case(self) -> None:
        _, fn = _load_eval("interruption_rate")
        turns = [{"role": "assistant", "start_ms": 0, "end_ms": 60000}]
        assert fn("", turns, "", "")["score"] == 1.0

    def test_missing_call_metrics_uses_overlap_and_validates_bool(self) -> None:
        _, fn = _load_eval("interruption_rate")
        turns = [
            {"role": "user", "start_ms": 0, "end_ms": 10000},
            {"role": "assistant", "start_ms": 8000, "end_ms": 60000},
        ]
        res = fn("", turns, "", "")
        assert res["score"] == pytest.approx(0.6667, abs=1e-4)
        with pytest.raises(ValueError, match="Invalid boolean"):
            fn(
                "",
                [
                    {
                        "role": "assistant",
                        "start_ms": 0,
                        "end_ms": 60000,
                        "interrupted_user": "maybe",
                    }
                ],
                "",
                "",
            )


# 4. talk_listen_ratio (252)
class TestTalkListenRatio:
    def test_happy_path_balanced_vs_imbalanced(self) -> None:
        _, fn = _load_eval("talk_listen_ratio")
        balanced = fn(
            "",
            "",
            "",
            "",
            call_metrics={"agent_speech_seconds": 45, "user_speech_seconds": 55},
        )
        all_agent = fn(
            "",
            "",
            "",
            "",
            call_metrics={"agent_speech_seconds": 100, "user_speech_seconds": 0},
        )
        assert balanced["score"] == 1.0
        assert all_agent["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("talk_listen_ratio")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_edge_case(self) -> None:
        _, fn = _load_eval("talk_listen_ratio")
        turns = [{"role": "assistant", "duration_ms": 5000}]
        assert fn("", turns, "", "")["score"] == 0.0

    def test_missing_call_metrics_uses_transcript_and_rejects_negative(self) -> None:
        _, fn = _load_eval("talk_listen_ratio")
        turns = [
            {"role": "user", "start_ms": 0, "end_ms": 5000},
            {"role": "assistant", "start_ms": 5000, "end_ms": 10000},
        ]
        assert fn("", turns, "", "")["score"] == 1.0
        with pytest.raises(ValueError, match="non-negative"):
            fn(
                "",
                "",
                "",
                "",
                call_metrics={"agent_speech_seconds": -1, "user_speech_seconds": 10},
            )


# 5. reprompt_rate (258)
class TestRepromptRate:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("reprompt_rate")
        none_res = fn(
            "",
            "",
            "",
            "",
            call_metrics={"reprompt_count": 0, "agent_turns": 5},
        )
        all_res = fn(
            "",
            "",
            "",
            "",
            call_metrics={"reprompt_count": 5, "agent_turns": 5},
        )
        assert none_res["score"] == 1.0
        assert all_res["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("reprompt_rate")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_edge_case(self) -> None:
        _, fn = _load_eval("reprompt_rate")
        turns = [{"role": "assistant", "content": "Could you repeat that?"}]
        res = fn("", turns, "", "")
        assert res["score"] == 0.0

    def test_missing_call_metrics_scans_transcript_and_rejects_bad_counts(self) -> None:
        _, fn = _load_eval("reprompt_rate")
        turns = [
            {"role": "assistant", "content": "Welcome to support."},
            {"role": "assistant", "content": "Sorry, I didn't catch that."},
        ]
        assert fn("", turns, "", "")["score"] == 0.5
        with pytest.raises(ValueError, match="reprompt_count"):
            fn(
                "",
                "",
                "",
                "",
                call_metrics={"reprompt_count": 4, "agent_turns": 2},
            )


# 6. task_abandonment_rate (259)
class TestTaskAbandonmentRate:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("task_abandonment_rate")
        none_ab = fn(
            "",
            "",
            "",
            "",
            call_metrics={"abandoned_sessions": 0, "total_sessions": 4},
        )
        all_ab = fn(
            "",
            "",
            "",
            "",
            call_metrics={"abandoned_sessions": 4, "total_sessions": 4},
        )
        assert none_ab["score"] == 1.0
        assert all_ab["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("task_abandonment_rate")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_session_edge_case(self) -> None:
        _, fn = _load_eval("task_abandonment_rate")
        assert fn("", "", "", "", call_metrics={"abandoned": False})["score"] == 1.0
        assert fn("", "", "", "", call_metrics={"abandoned": True})["score"] == 0.0

    def test_missing_call_metrics_uses_sessions_and_rejects_bad_bool(self) -> None:
        _, fn = _load_eval("task_abandonment_rate")
        sessions = [{"goal_completed": True}, {"goal_completed": False}]
        assert fn("", sessions, "", "")["score"] == 0.5
        with pytest.raises(ValueError, match="Invalid boolean"):
            fn("", [{"abandoned": "maybe"}], "", "")


# 7. containment_rate (260)
class TestContainmentRate:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("containment_rate")
        high = fn(
            "",
            "",
            "",
            "",
            call_metrics={"contained_sessions": 4, "total_sessions": 4},
        )
        low = fn(
            "",
            "",
            "",
            "",
            call_metrics={"contained_sessions": 0, "total_sessions": 4},
        )
        assert high["score"] == 1.0
        assert low["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("containment_rate")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_session_edge_case(self) -> None:
        _, fn = _load_eval("containment_rate")
        res = fn("", "", "", "", call_metrics={"handed_off": False, "resolved": True})
        assert res["score"] == 1.0

    def test_missing_call_metrics_uses_sessions_and_skips_chat_list(self) -> None:
        _, fn = _load_eval("containment_rate")
        sessions = [
            {"contained": True},
            {"handed_off": True, "resolved": True},
        ]
        assert fn("", sessions, "", "")["score"] == 0.5
        chat = [{"role": "user", "content": "hi"}]
        assert fn("", chat, "", "")["status"] == "skipped"


# 8. first_contact_resolution (261)
class TestFirstContactResolution:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("first_contact_resolution")
        high = fn(
            "",
            "",
            "",
            "",
            call_metrics={"fcr_sessions": 4, "total_sessions": 4},
        )
        low = fn(
            "",
            "",
            "",
            "",
            call_metrics={"fcr_sessions": 0, "total_sessions": 4},
        )
        assert high["score"] == 1.0
        assert low["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("first_contact_resolution")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_session_edge_case(self) -> None:
        _, fn = _load_eval("first_contact_resolution")
        res = fn(
            "",
            "",
            "",
            "",
            call_metrics={"resolved": True, "follow_up_required": False},
        )
        assert res["score"] == 1.0

    def test_missing_call_metrics_uses_sessions_and_rejects_bad_counts(self) -> None:
        _, fn = _load_eval("first_contact_resolution")
        sessions = [
            {"resolved": True, "follow_up_required": False},
            {"resolved": True, "follow_up_required": True},
        ]
        assert fn("", sessions, "", "")["score"] == 0.5
        with pytest.raises(ValueError, match="fcr_sessions"):
            fn("", "", "", "", call_metrics={"fcr_sessions": 5, "total_sessions": 2})


# 9. monologue_detection (264)
class TestMonologueDetection:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("monologue_detection")
        concise = fn(
            "",
            "",
            "",
            "",
            call_metrics={"monologue_count": 0, "agent_turns": 4},
        )
        verbose = fn(
            "",
            "",
            "",
            "",
            call_metrics={"monologue_count": 4, "agent_turns": 4},
        )
        assert concise["score"] == 1.0
        assert verbose["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("monologue_detection")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_word_and_duration_flags(self) -> None:
        _, fn = _load_eval("monologue_detection")
        long_text = " ".join(["word"] * 100)
        long_turn = [{"role": "assistant", "content": long_text}]
        assert fn("", long_turn, "", "")["score"] == 0.0
        short_turn = [{"role": "assistant", "duration_ms": 5000, "content": "Done."}]
        assert fn("", short_turn, "", "")["score"] == 1.0

    def test_missing_call_metrics_uses_transcript_and_rejects_bad_bounds(self) -> None:
        _, fn = _load_eval("monologue_detection")
        turns = [
            {"role": "assistant", "duration_ms": 10000, "content": "Short reply."},
            {"role": "assistant", "duration_ms": 45000, "content": "Long speech."},
        ]
        assert fn("", turns, "", "")["score"] == 0.5
        with pytest.raises(ValueError, match="positive"):
            fn("", turns, "", "", max_turn_seconds=0)


# 10. packet_loss_audio_quality (265)
class TestPacketLossAudioQuality:
    def test_happy_path_and_direction(self) -> None:
        _, fn = _load_eval("packet_loss_audio_quality")
        clean = fn(
            "",
            "",
            "",
            "",
            call_metrics={"packet_loss_pct": 0.0, "jitter_ms": 0.0},
        )
        degraded = fn(
            "",
            "",
            "",
            "",
            call_metrics={"packet_loss_pct": 10.0, "jitter_ms": 100.0},
        )
        assert clean["score"] == 1.0
        assert degraded["score"] == 0.0

    def test_empty_payload_skips(self) -> None:
        _, fn = _load_eval("packet_loss_audio_quality")
        res = fn("", "", "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_metric_jitter_or_rate_edge_case(self) -> None:
        _, fn = _load_eval("packet_loss_audio_quality")
        assert fn("", "", "", "", call_metrics={"jitter_ms": 50.0})["score"] == 0.5
        assert fn("", {"packet_loss_rate": 0.05}, "", "")["score"] == 0.5

    def test_missing_call_metrics_skips_and_rejects_out_of_range(self) -> None:
        _, fn = _load_eval("packet_loss_audio_quality")
        assert fn("", {"transcript": []}, "", "")["status"] == "skipped"
        with pytest.raises(ValueError, match="between 0 and 100"):
            fn("", "", "", "", call_metrics={"packet_loss_pct": 120.0})


# 11. consistency_index (267)
class TestConsistencyIndex:
    def test_happy_path_identical_vs_disjoint(self) -> None:
        _, fn = _load_eval("consistency_index")
        same = fn(
            "",
            "",
            "",
            "",
            call_metrics={
                "responses": [
                    "Your appointment is at 3 PM.",
                    "Your appointment is at 3 PM.",
                ]
            },
        )
        diff = fn(
            "",
            "",
            "",
            "",
            call_metrics={"responses": ["alpha beta", "gamma delta"]},
        )
        assert same["score"] == 1.0
        assert diff["score"] == 0.0

    def test_empty_transcript_skips(self) -> None:
        _, fn = _load_eval("consistency_index")
        res = fn("", [], "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_single_turn_edge_case(self) -> None:
        _, fn = _load_eval("consistency_index")
        res = fn("", [{"role": "assistant", "content": "Hello there."}], "", "")
        assert res["score"] == 1.0

    def test_missing_call_metrics_uses_output_list_and_rejects_bad_json(self) -> None:
        _, fn = _load_eval("consistency_index")
        res = fn(
            "",
            json.dumps(["refund approved today", "refund approved tomorrow"]),
            "",
            "",
        )
        assert res["score"] == 0.5
        with pytest.raises(ValueError, match="Cannot parse JSON"):
            fn("", "{not-valid-json", "", "")
