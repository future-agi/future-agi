"""Unit tests for the scale-testing Omega investigator poller."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Self

SCALE_DIR = Path(__file__).resolve().parent
if str(SCALE_DIR) not in sys.path:
    sys.path.insert(0, str(SCALE_DIR))

import omega_investigator


def _fake_digest(result: Mapping[str, Any]) -> str:
    body = {k: v for k, v in result.items() if k != "result_digest"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _make_claim(
    *, workload_type: str = "trace", attempt_id: str | None = None
) -> dict[str, Any]:
    claim: dict[str, Any] = {
        "contract_version": "2026-06-01",
        "organization_id": "11111111-1111-1111-1111-111111111111",
        "workspace_id": "22222222-2222-2222-2222-222222222222",
        "project_id": "33333333-3333-3333-3333-333333333333",
        "job_id": str(uuid.uuid4()),
        "generation": 1,
        "attempt_id": attempt_id or str(uuid.uuid4()),
        "engine_version": "omega-v1",
        "read_cutoff": "2026-12-22T00:00:00Z",
        "lease_token": "lease-tok-1",
        "workload_type": workload_type,
        "memory": {"snapshot_id": "snap-1", "digest": "sha256:abc"},
    }
    if workload_type == "simulation_test_execution":
        claim["test_execution_id"] = str(uuid.uuid4())
    else:
        claim["trace_id"] = "trace-123"
    return claim


def test_config_from_env_uses_gateway_defaults_and_overrides() -> None:
    default_cfg = omega_investigator.InvestigatorConfig.from_env({})
    assert default_cfg.llm_base_url == "http://agentcc-gateway:8080"
    assert default_cfg.batch_limit == 10

    override_cfg = omega_investigator.InvestigatorConfig.from_env(
        {
            "SCALE_OMEGA_WORKER_ID": "worker-7",
            "SCALE_OMEGA_BATCH_LIMIT": "4",
            "AGENTCC_INTERNAL_URL": "http://mock-llm:8080/v1/",
            "AGENTCC_INTERNAL_API_KEY": "custom-local-key",
            "SCALE_OMEGA_LLM_MODEL": "gpt-4o",
        }
    )
    assert override_cfg.worker_id == "worker-7"
    assert override_cfg.batch_limit == 4
    assert override_cfg.llm_base_url == "http://mock-llm:8080/v1"
    assert override_cfg.llm_api_key == "custom-local-key"
    assert override_cfg.llm_model == "gpt-4o"


def test_call_local_gateway_builds_request_and_parses_usage() -> None:
    captured: dict[str, Any] = {}

    class FakeResp(io.BytesIO):
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            self.close()

    def fake_opener(req: Any, timeout: float = 0.0) -> FakeResp:
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResp(
            json.dumps(
                {
                    "choices": [{"message": {"content": "root cause found"}}],
                    "usage": {"prompt_tokens": 17, "completion_tokens": 9},
                }
            ).encode("utf-8")
        )

    cfg = omega_investigator.InvestigatorConfig(
        llm_base_url="http://mock-llm:8080/v1",
        llm_api_key="scale-internal-key",
        llm_model="gpt-4o-mini",
        llm_timeout_seconds=7.5,
    )
    claim = _make_claim()
    text, in_tok, out_tok = omega_investigator.call_local_gateway(
        cfg, claim, opener=fake_opener
    )

    assert text == "root cause found"
    assert (in_tok, out_tok) == (17, 9)
    assert captured["url"] == "http://mock-llm:8080/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer scale-internal-key"
    assert captured["body"]["model"] == "gpt-4o-mini"
    assert captured["timeout"] == 7.5


def test_poll_once_publishes_trace_and_sim_claims_and_drains_grouping() -> None:
    trace_claim = _make_claim(workload_type="trace")
    sim_claim = _make_claim(workload_type="simulation_test_execution")
    published: list[dict[str, Any]] = []
    completed_features: list[dict[str, Any]] = []
    drained_groupings: list[dict[str, Any]] = []
    closed_connections = 0

    def close_connections() -> None:
        nonlocal closed_connections
        closed_connections += 1

    feature_job_id = str(uuid.uuid4())
    deps = omega_investigator.InvestigatorDeps(
        claim_due_investigations=lambda **_kw: {"claims": [trace_claim, sim_claim]},
        publish_investigation=lambda **kw: published.append(kw) or {"status": "ok"},
        canonical_wire_result_digest=_fake_digest,
        call_local_llm=lambda claim: (f"analysis:{claim['attempt_id']}", 12, 8),
        claim_feature_jobs=lambda **_kw: {
            "claims": [
                {
                    "feature_job_id": feature_job_id,
                    "lease_token": "feat-lease",
                    "snapshot": {"report": {"evidence_digest": "sha256:ev"}},
                }
            ]
        },
        complete_feature_job=lambda **kw: completed_features.append(kw),
        build_feature_rows=lambda _snap: [{"occurrence_id": "occ-1", "view": "v1"}],
        claim_grouping_work=lambda **_kw: {
            "claims": [{"attempt_id": str(uuid.uuid4()), "lease_token": "grp-lease"}]
        },
        drain_grouping_claim=lambda claim: drained_groupings.append(dict(claim)),
        close_old_connections=close_connections,
    )

    summary = omega_investigator.poll_once(
        omega_investigator.InvestigatorConfig(), deps
    )
    assert closed_connections == 1
    assert summary == omega_investigator.PollSummary(
        investigations_claimed=2,
        investigations_published=2,
        investigations_failed=0,
        features_completed=1,
        groupings_published=1,
    )
    assert len(published) == 2
    trace_res = published[0]["result"]
    assert trace_res["trace_id"] == "trace-123"
    assert trace_res["outcome"] == "failure"
    assert len(trace_res["findings"]) == 1
    assert trace_res["findings"][0]["recovery"] == "not_observed"
    assert trace_res["findings"][0]["evidence_ids"] == ["scale-evidence-1"]
    assert len(trace_res["requirement_checks"]) == 1
    assert trace_res["requirement_checks"][0]["status"] == "violated"
    assert len(trace_res["evidence_receipts"]) == 1
    assert len(trace_res["evidence_receipts"][0]["span_id"]) == 16
    assert published[0]["wire_result_digest"] == trace_res["result_digest"]
    assert published[1]["result"]["workload_type"] == "simulation_test_execution"
    assert published[1]["result"]["test_execution_id"] == sim_claim["test_execution_id"]
    assert completed_features[0]["feature_job_id"] == uuid.UUID(feature_job_id)
    assert completed_features[0]["status"] == "ready"
    assert len(drained_groupings) == 1


def test_poll_once_publishes_failed_report_to_release_claim_on_llm_error() -> None:
    import urllib.error

    rate_limited_claim = _make_claim(attempt_id="attempt-429")
    server_err_claim = _make_claim(attempt_id="attempt-500")
    passing_claim = _make_claim(attempt_id="attempt-pass")
    published: list[dict[str, Any]] = []

    def flaky_llm(claim: Mapping[str, Any]) -> tuple[str, int, int]:
        if claim["attempt_id"] == "attempt-429":
            raise urllib.error.HTTPError(
                "http://agentcc-gateway:8080/v1/chat/completions",
                429,
                "Too Many Requests",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )
        if claim["attempt_id"] == "attempt-500":
            raise RuntimeError("mock_injected_500")
        return ("recovered summary", 5, 3)

    deps = omega_investigator.InvestigatorDeps(
        claim_due_investigations=lambda **_kw: {
            "claims": [rate_limited_claim, server_err_claim, passing_claim]
        },
        publish_investigation=lambda **kw: published.append(kw) or {"status": "ok"},
        canonical_wire_result_digest=_fake_digest,
        call_local_llm=flaky_llm,
    )

    summary = omega_investigator.poll_once(
        omega_investigator.InvestigatorConfig(), deps
    )
    assert summary.investigations_claimed == 3
    assert summary.investigations_published == 1
    assert summary.investigations_failed == 2
    assert len(published) == 3

    by_attempt = {p["result"]["attempt_id"]: p for p in published}
    for aid, expected_prefix in (
        ("attempt-429", "gateway_rate_limited:"),
        ("attempt-500", "gateway_upstream_error:"),
    ):
        failed_pub = by_attempt[aid]
        assert failed_pub["result"]["execution_status"] == "failed"
        assert failed_pub["result"]["outcome"] == "unknown"
        assert failed_pub["result"]["error_message"].startswith(expected_prefix)
        assert failed_pub["result"]["findings"] == []
        assert failed_pub["wire_result_digest"] == failed_pub["result"]["result_digest"]

    ok_pub = by_attempt["attempt-pass"]
    assert ok_pub["result"]["execution_status"] == "completed"
    assert ok_pub["result"]["outcome"] == "failure"
    assert len(ok_pub["result"]["findings"]) == 1


def test_config_and_poll_clamp_grouping_limit_and_build_defer_commands() -> None:
    clamped = omega_investigator.InvestigatorConfig.from_env(
        {"SCALE_OMEGA_BATCH_LIMIT": "50"}
    )
    assert clamped.batch_limit == 10

    seen_limits: list[int] = []
    deps = omega_investigator.InvestigatorDeps(
        claim_due_investigations=lambda **_kw: {"claims": []},
        publish_investigation=lambda **_kw: {"status": "ok"},
        canonical_wire_result_digest=_fake_digest,
        call_local_llm=lambda _claim: ("ok", 1, 1),
        claim_feature_jobs=lambda **kw: (
            seen_limits.append(kw["limit"]) or {"claims": []}
        ),
        complete_feature_job=lambda **_kw: None,
        build_feature_rows=lambda _snap: [],
        claim_grouping_work=lambda **kw: (
            seen_limits.append(kw["limit"]) or {"claims": []}
        ),
        drain_grouping_claim=lambda _claim: None,
    )
    omega_investigator.poll_once(
        omega_investigator.InvestigatorConfig(batch_limit=25), deps
    )
    assert seen_limits == [10, 10]

    occ_ids = [f"occ-{i}" for i in range(105)]
    cmds = omega_investigator.build_scale_grouping_commands({"pending_ids": occ_ids})
    assert len(cmds) == 2
    assert set(cmds[0]) == {"type", "occurrence_ids", "reason"}
    assert cmds[0]["type"] == "defer"
    assert len(cmds[0]["occurrence_ids"]) == 100
    assert len(cmds[1]["occurrence_ids"]) == 5

    snap_cmds = omega_investigator.build_scale_grouping_commands(
        {"pending_snapshots": [{"occurrences": [{"occurrence_id": "occ-a"}]}]}
    )
    assert snap_cmds == [
        {"type": "defer", "occurrence_ids": ["occ-a"], "reason": "scale_fixture"}
    ]
    assert omega_investigator.build_scale_grouping_commands({}) == []


def test_run_poll_loop_survives_transient_poll_exception() -> None:
    calls = 0
    sleeps: list[float] = []

    def flaky_claim(**_kw: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("pgbouncer restarted")
        return {"claims": []}

    deps = omega_investigator.InvestigatorDeps(
        claim_due_investigations=flaky_claim,
        publish_investigation=lambda **_kw: {"status": "ok"},
        canonical_wire_result_digest=_fake_digest,
        call_local_llm=lambda _claim: ("ok", 1, 1),
    )
    omega_investigator.run_poll_loop(
        omega_investigator.InvestigatorConfig(poll_interval_seconds=0.25),
        deps,
        should_stop=lambda: calls >= 2,
        sleep_fn=sleeps.append,
    )
    assert calls == 2
    assert sleeps == [0.25, 0.25]
