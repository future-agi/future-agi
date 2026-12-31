"""Wave 2 Group 2 unit tests: Multi-harness Path B, Multimodal Blind Evals, and Document Layers."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from simulate.serializers.hosted_harness import (
    HarnessCallSerializer,
    HarnessCliHarnessSerializer,
)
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
    hosted_harness_gateway,
    hosted_harness_ingestion,
    rl_evaluations,
    rl_harness,
    rl_runs,
    rl_sessions,
    rl_test_trials,
)
from simulate.services.hosted_harness import HostedHarnessError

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
    s_unknown = RlHarnessSerializer(data={"names": ["codex"], "extra_field": "nope"})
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


def test_cli_harness_plan_and_receipt_alk_wire_contract_parity() -> None:
    """Cross-repo wire contract test against ALK CliHarnessPlan (extra='forbid')
    and ALK benchmark_world_dispatch.py call.cli_harness receipt shape."""
    plan = rl_harness.build_cli_harness_metadata(
        {
            "names": ["opencode", "codex"],
            "max_calls": 20,
            "timeout_seconds": 900,
            "context_tokens": 65536,
        },
        {"task_a": ["opencode"], "task_b": ["codex"]},
    )
    # Exact 4 keys matching alk/src/fi/alk/harness/job.py:CliHarnessPlan (extra='forbid').
    assert set(plan.keys()) == {
        "assignments",
        "max_calls",
        "timeout_seconds",
        "context_tokens",
    }
    assert "names" not in plan
    assert plan["assignments"] == {"task_a": ["opencode"], "task_b": ["codex"]}
    assert plan["max_calls"] == 20
    assert plan["timeout_seconds"] == 900
    assert plan["context_tokens"] == 65536

    # Exact wire receipt emitted by alk/src/fi/alk/harness/benchmark_world_dispatch.py.
    alk_receipt_cli = {
        "harness": "codex",
        "version": "0.1.0",
        "tool_calls": 4,
        "stop_reason": "completed",
        "dropped_tools": ["browser"],
        "exit_code": 0,
    }
    cli_ser = HarnessCliHarnessSerializer(data=alk_receipt_cli)
    assert cli_ser.is_valid(), cli_ser.errors

    now_iso = datetime.now(UTC).isoformat()
    call_payload = {
        "started_at": now_iso,
        "ended_at": now_iso,
        "duration_ms": 1200,
        "turns": 4,
        "stop_reason": "completed",
        "cli_harness": alk_receipt_cli,
    }
    call_ser = HarnessCallSerializer(data=call_payload)
    assert call_ser.is_valid(), call_ser.errors

    # Off-spec receipt using "name" instead of "harness" MUST be refused.
    bad_cli = {**alk_receipt_cli}
    bad_cli["name"] = bad_cli.pop("harness")
    bad_ser = HarnessCliHarnessSerializer(data=bad_cli)
    assert not bad_ser.is_valid()
    assert "harness" in bad_ser.errors

    name, tool_calls, stop_reason = rl_harness.episode_harness_info(
        {"call": call_payload}
    )
    assert (name, tool_calls, stop_reason) == ("codex", 4, "completed")


def test_receipt_reward_enforces_harness_not_run() -> None:
    harness_run = SimpleNamespace(
        payload={
            "metadata": {
                "cli_harness": {
                    "assignments": {"t1": ["codex"]},
                    "max_calls": 17,
                    "timeout_seconds": 600,
                    "context_tokens": 131072,
                }
            }
        }
    )
    receipt_without_cli = SimpleNamespace(
        status="passed",
        body={
            "call": {"policy_calls": 5, "reward_definition": rl_runs.REWARD_DEFINITION}
        },
    )
    val, code = rl_runs.receipt_reward(receipt_without_cli, run=harness_run)
    assert val is None
    assert code == rl_runs.HARNESS_NOT_RUN

    receipt_with_cli = SimpleNamespace(
        status="passed",
        body={
            "call": {
                "policy_calls": 5,
                "reward_definition": rl_runs.REWARD_DEFINITION,
                "cli_harness": {
                    "harness": "codex",
                    "version": "0.1.0",
                    "tool_calls": 3,
                    "stop_reason": "completed",
                    "dropped_tools": [],
                    "exit_code": 0,
                },
            }
        },
    )
    val2, code2 = rl_runs.receipt_reward(receipt_with_cli, run=harness_run)
    assert val2 == 1.0
    assert code2 is None


def test_require_harness_eligible_gates_flag_egress_ctf_and_runner_kind() -> None:
    env = SimpleNamespace(id="env-1", payload={})

    # Flag off -> 422 cli_harness_unavailable
    with override_settings(RL_CLI_HARNESS=False, ALK_HOSTED_EGRESS_UNRESTRICTED=False):
        with pytest.raises(HostedHarnessError) as err:
            rl_runs._require_harness_eligible(env)
        assert err.value.code == "cli_harness_unavailable"
        assert err.value.status_code == 422

    # Unrestricted egress -> immediate 400 at POST /runs (before launch)
    with override_settings(RL_CLI_HARNESS=True, ALK_HOSTED_EGRESS_UNRESTRICTED=True):
        with pytest.raises(HostedHarnessError) as err:
            rl_runs._require_harness_eligible(env)
        assert err.value.code == "cli_harness_unrestricted_egress_refused"
        assert err.value.status_code == 400

    # CTF excluded -> 422 harness_ctf_unsupported
    with (
        override_settings(RL_CLI_HARNESS=True, ALK_HOSTED_EGRESS_UNRESTRICTED=False),
        patch(
            "simulate.services.public_benchmarks.benchmark_release_metadata",
            return_value={
                "benchmark_id": "ctf-security-bench",
                "category": "ctf",
                "runner_kind": "container_shell",
                "world_runtime": "ctf_world",
            },
        ),
    ):
        with pytest.raises(HostedHarnessError) as err:
            rl_runs._require_harness_eligible(env)
        assert err.value.code == "harness_ctf_unsupported"

    # Unknown runner kind -> 422 harness_environment_ineligible
    with (
        override_settings(RL_CLI_HARNESS=True, ALK_HOSTED_EGRESS_UNRESTRICTED=False),
        patch(
            "simulate.services.public_benchmarks.benchmark_release_metadata",
            return_value={
                "benchmark_id": "other-bench",
                "category": "coding",
                "runner_kind": "voice_call",
                "world_runtime": "other_world",
            },
        ),
    ):
        with pytest.raises(HostedHarnessError) as err:
            rl_runs._require_harness_eligible(env)
        assert err.value.code == "harness_environment_ineligible"

    # Eligible runner kinds pass
    for runner_kind in ("container_shell", "repo_patch_swe", "harbor_bundle"):
        with (
            override_settings(
                RL_CLI_HARNESS=True, ALK_HOSTED_EGRESS_UNRESTRICTED=False
            ),
            patch(
                "simulate.services.public_benchmarks.benchmark_release_metadata",
                return_value={
                    "benchmark_id": "terminal-bench-2",
                    "category": "coding",
                    "runner_kind": runner_kind,
                    "world_runtime": "harbor_bundle_world",
                },
            ),
        ):
            rl_runs._require_harness_eligible(env)


def test_gateway_cli_harness_egress_policy_refuses_unrestricted_and_isolates_secrets() -> (
    None
):
    with pytest.raises(HostedHarnessError) as err:
        hosted_harness_gateway._cli_harness_egress_policy(
            policy_host="trainer.example.com",
            platform_host="api.futureagi.com",
            secrets_map={"POLICY_KEY": "p", "OPENAI_API_KEY": "s"},
            egress_unrestricted=True,
        )
    assert err.value.code == "cli_harness_unrestricted_egress_refused"

    allowed, sim_only, sim_env, secrets = (
        hosted_harness_gateway._cli_harness_egress_policy(
            policy_host="trainer.example.com",
            platform_host="api.futureagi.com",
            secrets_map={
                rl_runs.POLICY_SECRET_ALIAS: "policy-tok",
                "OPENAI_API_KEY": "must-be-stripped",
            },
            egress_unrestricted=False,
        )
    )
    assert set(allowed) == {"trainer.example.com", "api.futureagi.com"}
    assert sim_only == set(allowed)
    assert sim_env == {}
    assert secrets == {rl_runs.POLICY_SECRET_ALIAS: "policy-tok"}


def test_d6_skips_benchmark_run_repeats_when_policy_endpoint_set() -> None:
    env = SimpleNamespace(
        id="env-1",
        organization_id="org-1",
        workspace_id="ws-1",
        payload={"metadata": {"authoring_object_key": "snap/key.tar.gz"}},
        environment_id=None,
        state=hosted_harness.HostedHarnessJob.State.COMPLETED,
        run_test=None,
        run_test_id="rt-1",
        stage_outputs=[],
    )
    with (
        patch.object(
            hosted_harness.HostedHarnessJob.no_workspace_objects,
            "filter",
            return_value=MagicMock(first=MagicMock(return_value=None)),
        ),
        patch(
            "simulate.services.harness_usage.resolve_run_limit",
            return_value=None,
        ),
        patch(
            "simulate.services.public_benchmarks.enforce_benchmark_run_repeats"
        ) as mock_enforce,
        patch.object(
            hosted_harness,
            "_readiness_plan",
            side_effect=HostedHarnessError("stop_early", "stop", status_code=400),
        ),
    ):
        with pytest.raises(HostedHarnessError) as err:
            hosted_harness.create_selected_harness_run(
                env,
                scenario_keys=["t1"],
                trials=1,
                idempotency_key="idem-d6",
                extra_metadata={
                    "policy_endpoint": {"base_url": "https://t.example/v1"}
                },
            )
        assert err.value.code == "stop_early"
        mock_enforce.assert_not_called()


def test_evaluation_harnesses_sorted_canonically_for_order_insensitive_dedupe() -> None:
    """['codex', 'opencode'] and ['opencode', 'codex'] must query and store identically."""
    seen_filters: list[list[str]] = []
    existing_eval = SimpleNamespace(id="eval-existing")

    class _FakeQS:
        def filter(self, **kwargs):
            if "harnesses" in kwargs:
                seen_filters.append(list(kwargs["harnesses"]))
            return self

        def first(self):
            return existing_eval

        def order_by(self, *args):
            return self

    target = rl_evaluations._Target(
        env_name="tb2",
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1"),
        lock=SimpleNamespace(id="lock-1", environment=SimpleNamespace(id="env-1")),
        target_key="lock:lock-1",
        test_keys=["t1", "t2", "t3"],
        release={},
    )
    for names in (["codex", "opencode"], ["opencode", "codex"]):
        body = {
            "mode": rl_evaluations.HOSTED_AGENT,
            "checkpoint_id": "ckpt-1",
            "trials": 1,
            "policy": {"base_url": "https://policy.example.com/v1", "api_key": "sk"},
            "harness": {"names": names},
        }
        with (
            override_settings(
                RL_TEST_EVALUATION_HOSTED_AGENT=True,
                HARNESS_MAX_EXECUTIONS_PER_RUN=100,
            ),
            patch.object(rl_evaluations.rl_sessions, "require_admissions_open"),
            patch.object(
                rl_evaluations.rl_runs,
                "_policy",
                return_value=("https://policy.example.com/v1", "sk", None, None),
            ),
            patch.object(rl_evaluations, "_hosted_target", return_value=target),
            patch.object(rl_evaluations.rl_sessions, "require_rl_usage"),
            patch.object(
                rl_evaluations,
                "public_base_url",
                return_value="https://api.example.com",
            ),
            patch("simulate.services.harness_agent_versions.advisory_xact_lock"),
            patch.object(rl_evaluations.transaction, "atomic") as mock_atomic,
            patch.object(
                rl_evaluations.RlEvaluation.no_workspace_objects,
                "filter",
                return_value=_FakeQS(),
            ),
            patch.object(
                rl_evaluations.rl_sessions,
                "rl_scope",
                side_effect=lambda _req, qs, _f: qs,
            ),
        ):
            mock_atomic.return_value.__enter__.return_value = None
            mock_atomic.return_value.__exit__.return_value = False
            ev, created = rl_evaluations.start_evaluation(
                body,
                organization=target.organization,
                workspace=target.workspace,
                api_key=SimpleNamespace(id="key-1"),
            )
        assert ev is existing_eval
        assert created is False

    assert seen_filters == [["codex", "opencode"], ["codex", "opencode"]]


def test_hosted_counts_prefers_assigned_harness_over_unknown_reported() -> None:
    """Platform's assigned harness decides the per_harness bucket so an unknown
    reported name cannot drop out of the denominator."""
    run = SimpleNamespace(
        id="run-1",
        state="completed",
        payload={
            "metadata": {
                "cli_harness": {
                    "assignments": {"t1": ["codex"]},
                    "max_calls": 17,
                    "timeout_seconds": 600,
                    "context_tokens": 131072,
                }
            }
        },
        scenario_executions=MagicMock(),
    )
    exec_row = SimpleNamespace(
        scenario_key="t1",
        source_scenario=SimpleNamespace(scenario_key="t1"),
        trial_index=1,
        receipt=SimpleNamespace(
            status="passed",
            body={
                "call": {
                    "policy_calls": 2,
                    "reward_definition": rl_runs.REWARD_DEFINITION,
                    "cli_harness": {
                        "harness": "unknown-renamed-harness",
                        "tool_calls": 2,
                        "stop_reason": "completed",
                    },
                }
            },
        ),
    )
    run.scenario_executions.select_related.return_value = [exec_row]
    evaluation = SimpleNamespace(
        run=run,
        harnesses=["codex"],
        trials=1,
        test_tasks=1,
        state="completed",
        locked_version_id=None,
    )
    counts = rl_evaluations._hosted_counts(evaluation)
    assert len(counts.harness_episodes) == 1
    assert counts.harness_episodes[0]["harness"] == "codex"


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
    assert (
        rl_test_trials._blocks_to_openai_content(prompt)
        == "Hello customer\n\nOrder #123"
    )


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


def test_trim_screenshot_history_pins_all_prompt_images_and_keeps_last_three() -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,TARGET1"},
                },
                {"type": "text", "text": "Recreate this design"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,TARGET2"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,S1"}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,S2"}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,S3"}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,S4"}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,S5"}}
            ],
        },
    ]
    trimmed = rl_test_trials._trim_screenshot_history(messages, max_screenshots=3)
    # ALL initial prompt images (message 1) stay pinned
    assert trimmed[1]["content"][0]["image_url"]["url"].endswith("TARGET1")
    assert trimmed[1]["content"][2]["image_url"]["url"].endswith("TARGET2")
    # Older turn screenshots S1 and S2 replaced with placeholder
    assert trimmed[2]["content"][0]["type"] == "text"
    assert trimmed[3]["content"][0]["type"] == "text"
    # Last 3 screenshots (S3, S4, S5) preserved intact
    assert trimmed[4]["content"][0]["image_url"]["url"].endswith("S3")
    assert trimmed[5]["content"][0]["image_url"]["url"].endswith("S4")
    assert trimmed[6]["content"][0]["image_url"]["url"].endswith("S5")


def test_is_screen_environment_detects_locked_screen_payload() -> None:
    locked_screen = rl_sessions.Playable(
        lock=SimpleNamespace(
            environment=SimpleNamespace(
                payload={"metadata": {"surface_works_by": "screen"}},
                stage_outputs=[],
            )
        ),
        roster={},
        environment_release=None,
        suite_release=None,
    )
    assert rl_test_trials._is_screen_environment(locked_screen) is True

    locked_text = rl_sessions.Playable(
        lock=SimpleNamespace(environment=SimpleNamespace(payload={}, stage_outputs=[])),
        roster={},
        environment_release=None,
        suite_release=None,
    )
    assert rl_test_trials._is_screen_environment(locked_text) is False

    release_desktop = rl_sessions.Playable(
        lock=None,
        roster={},
        environment_release=SimpleNamespace(manifest={"surface": "desktop"}),
        suite_release=None,
    )
    assert rl_test_trials._is_screen_environment(release_desktop) is True


def test_corpus_system_prompt_and_clean_speech_text_alk_parity() -> None:
    # Exact match to alk/src/fi/alk/trainer.py:CORPUS_SYSTEM_PROMPT
    assert (
        rl_test_trials.CORPUS_SYSTEM_PROMPT
        == "Follow the instructions in the prompt carefully and provide your final answer directly."
    )
    # Exact parity with alk/src/fi/alk/trainer_adapters/_core.py:clean_speech_text
    assert (
        rl_test_trials.clean_speech_text("<think>step by step</think> नमस्ते") == "नमस्ते"
    )
    assert (
        rl_test_trials.clean_speech_text(
            '<thought>hmm</thought><tool_call>{"x":1}</tool_call> Final answer '
        )
        == "Final answer"
    )
    assert rl_test_trials.clean_speech_text("prefix</think> clean") == "clean"
    assert rl_test_trials.clean_speech_text("clean <think>unclosed") == "clean"
    assert (
        rl_test_trials.clean_speech_text("<reasoning>only thoughts</reasoning>") == ""
    )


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
        trial_rows=SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(exists=lambda: True)
        ),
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
        return {"role": "assistant", "content": "<think>decode audio</think> नमस्ते"}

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
        patch.object(
            rl_test_trials.rl_sessions,
            "check_create",
            return_value={"task_spec": "snap.test.grp.0"},
        ),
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
    assert sent_calls == [("submit_answer", {"answer": "नमस्ते"})]
    assert seen_messages[0][0]["content"] == rl_test_trials.CORPUS_SYSTEM_PROMPT
    assert seen_messages[0][1]["content"] == [
        {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
        {"type": "text", "text": "Transcribe."},
    ]


def test_play_plain_text_terminal_not_finished_does_not_retry_empty() -> None:
    """If the plain-text answer terminal call returns finished=False, _play raises
    terminal_not_finished instead of calling terminal again with an empty string."""
    sent_calls: list[tuple[str, dict]] = []
    fake_eval = SimpleNamespace(
        id="eval-2",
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
        trial_rows=SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(exists=lambda: True)
        ),
    )
    fake_trial = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000002",
        task="snap.test.grp.0",
        attempts=0,
        busy_waits=0,
        session=None,
        checkpoint_asked_at=None,
    )
    fake_session = SimpleNamespace(
        id="sess-2",
        finished_at=None,
        reward=None,
        refresh_from_db=lambda **kw: None,
    )
    fake_playable = SimpleNamespace(
        lock=None, name="fleurs_asr", environment_release=None
    )

    def fake_relay(session, method, path, body=b"", query=""):
        if path == "create":
            return 200, b"{}"
        if path.endswith("/prompt"):
            return 200, json.dumps([{"type": "text", "text": "Answer."}]).encode()
        if path.endswith("/task_tools"):
            return 200, json.dumps(
                {
                    "tools": [],
                    "terminal_tool": {"name": "submit_answer", "arg": "answer"},
                }
            ).encode()
        raise AssertionError(f"Unexpected relay path: {path}")

    def fake_episode_call(self, tool, arguments):
        sent_calls.append((tool, arguments))
        return {"ok": True, "output": {"finished": False, "blocks": []}}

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
        patch.object(
            rl_test_trials.rl_sessions,
            "check_create",
            return_value={"task_spec": "snap.test.grp.0"},
        ),
        patch.object(rl_test_trials, "_boot", return_value=fake_session),
        patch.object(rl_test_trials, "_relay", side_effect=fake_relay),
        patch.object(rl_test_trials.rl_sessions, "record_start"),
        patch.object(rl_test_trials, "_touch", return_value=fake_session),
        patch.object(rl_test_trials, "_mark_checkpoint_asked"),
        patch.object(
            rl_test_trials,
            "_ask",
            return_value={"role": "assistant", "content": "my answer"},
        ),
        patch.object(rl_test_trials._Episode, "call", fake_episode_call),
    ):
        with pytest.raises(
            rl_test_trials._PlatformFault, match="terminal_not_finished"
        ):
            rl_test_trials._play(fake_trial, fake_eval, last_start=1e18)

    assert sent_calls == [("submit_answer", {"answer": "my answer"})]


def test_play_appends_tool_result_media_after_all_tool_messages() -> None:
    """Tool-result images must be appended in one user message after all tool messages."""
    ask_histories: list[list[dict]] = []
    fake_eval = SimpleNamespace(
        id="eval-3",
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
        trial_rows=SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(exists=lambda: True)
        ),
    )
    fake_trial = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000003",
        task="task-1",
        attempts=0,
        busy_waits=0,
        session=None,
        checkpoint_asked_at=None,
    )
    fake_session = SimpleNamespace(
        id="sess-3",
        finished_at="2026-12-16T00:00:00Z",
        reward=1.0,
        refresh_from_db=lambda **kw: None,
    )
    fake_playable = SimpleNamespace(
        lock=None, name="screen_env", environment_release=None
    )

    def fake_relay(session, method, path, body=b"", query=""):
        if path == "create":
            return 200, b"{}"
        if path.endswith("/prompt"):
            return 200, json.dumps([{"type": "text", "text": "Inspect."}]).encode()
        if path.endswith("/task_tools"):
            return 200, json.dumps(
                {
                    "tools": [
                        {"type": "function", "function": {"name": "click"}},
                        {"type": "function", "function": {"name": "finish"}},
                    ],
                    "terminal_tool": {"name": "finish"},
                }
            ).encode()
        raise AssertionError(f"Unexpected relay path: {path}")

    turn = {"n": 0}

    def fake_ask(ev, key, trial, messages, tools):
        ask_histories.append([dict(m) for m in messages])
        turn["n"] += 1
        if turn["n"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc-1",
                        "type": "function",
                        "function": {"name": "click", "arguments": '{"x": 10}'},
                    },
                    {
                        "id": "tc-2",
                        "type": "function",
                        "function": {"name": "click", "arguments": '{"x": 20}'},
                    },
                ],
            }
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc-3",
                    "type": "function",
                    "function": {"name": "finish", "arguments": "{}"},
                }
            ],
        }

    def fake_episode_call(self, tool, arguments):
        if tool == "finish":
            return {"ok": True, "output": {"finished": True, "blocks": []}}
        return {
            "ok": True,
            "output": {
                "finished": False,
                "blocks": [
                    {"type": "text", "text": f"clicked {arguments['x']}"},
                    {"type": "image", "mimeType": "image/png", "data": "iVBORw=="},
                ],
            },
        }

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
        patch.object(
            rl_test_trials.rl_sessions,
            "check_create",
            return_value={"task_spec": "task-1"},
        ),
        patch.object(rl_test_trials, "_boot", return_value=fake_session),
        patch.object(rl_test_trials, "_relay", side_effect=fake_relay),
        patch.object(rl_test_trials.rl_sessions, "record_start"),
        patch.object(rl_test_trials, "_touch", return_value=fake_session),
        patch.object(rl_test_trials, "_mark_checkpoint_asked"),
        patch.object(rl_test_trials, "_ask", side_effect=fake_ask),
        patch.object(rl_test_trials._Episode, "call", fake_episode_call),
    ):
        reward, code = rl_test_trials._play(fake_trial, fake_eval, last_start=1e18)

    assert (reward, code) == (1.0, None)
    assert len(ask_histories) == 2
    roles = [m["role"] for m in ask_histories[1]]
    assert roles == ["system", "user", "assistant", "tool", "tool", "user"]
    assert len(ask_histories[1][-1]["content"]) == 2
    assert all(p["type"] == "image_url" for p in ask_histories[1][-1]["content"])


# --- P-D2: Document layers 200-element / 256 KB caps & visual evidence projection -----------


def test_bound_document_layers_caps_200_elements_and_256kb() -> None:
    # >200 elements capped to 200
    many = {
        "schema_version": "alk.design-document.v1",
        "width": 1080,
        "height": 1080,
        "elements": [
            {"id": f"e{i}", "kind": "shape", "x": i, "y": 0} for i in range(250)
        ],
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
        side_effect=lambda url, key=None, **_owner: (
            url or f"https://signed.example.com/{key}"
        ),
    ):
        evidence = browser_surface.build_visual_evidence(call_exec)

    assert evidence is not None
    assert evidence["document_layers"]["elements"][0]["text"] == "Title"
    assert evidence["final_render_url"] == "https://cdn.example.com/render.png"


def test_ingestion_stores_document_layers_once_in_visual() -> None:
    """document_layers must be stored once on visual, not duplicated inside visual.timeline."""
    timeline_art = SimpleNamespace(
        kind="visual_timeline",
        object_key="k/tl.json",
        sha256="a" * 64,
        content_type="application/json",
    )
    raw_timeline = {
        "surface": "browser",
        "document_layers": {
            "schema_version": "alk.design-document.v1",
            "elements": [{"id": "e1", "kind": "text", "text": "Once"}],
        },
        "steps": [],
    }
    metadata: dict = {}
    with patch.object(
        hosted_harness_ingestion,
        "_read_hosted_json_artifact",
        return_value=raw_timeline,
    ):
        hosted_harness_ingestion._ingest_hosted_visual_artifacts(
            [timeline_art], metadata
        )
    visual = metadata["alk_visual_artifacts"]
    assert "document_layers" in visual
    assert "document_layers" not in visual["timeline"]
