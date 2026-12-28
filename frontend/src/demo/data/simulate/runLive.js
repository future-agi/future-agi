/* The live view of a run, and the "why did it fail" report. */
import { nowIso, uid } from "../../ids";
import { on, reply } from "../../router";
import { callsOf, countOutcomes } from "../world/results";
import { conversationOf } from "./callTranscript";
import { withRun } from "./runs";

const STATUS = {
  running: "running",
  completed: "completed",
  cancelled: "stopped",
  failed: "interrupted",
};
const TRIAL = {
  queued: "queued",
  in_progress: "running",
  cancelled: "not_started",
};

const live = withRun((env, run) => {
  const calls = callsOf(env, run);
  const n = countOutcomes(calls);
  const critical = env.scenarios
    .filter((one) => one.mustPass)
    .map((one) => one.key);
  const must = calls.filter((c) => critical.includes(c.source_scenario_key));
  const done = n.passed + n.failed;
  return {
    cursor: `${run.id}:${done}:${n.in_progress}`,
    server_now: nowIso(),
    run: {
      test_execution_id: run.id,
      run_test_id: env.runTestId,
      environment_id: env.id,
      ordinal: run.n,
      status: STATUS[run.state],
      started_at: run.startedAt,
      ended_at: run.completedAt,
      last_event_at: nowIso(),
      agent: {
        type_stage: env.type === "voice" ? "call" : "chat",
        connector: env.type === "voice" ? "vapi" : "github",
        provider: env.type === "voice" ? "vapi" : null,
        multi_agent: false,
      },
      versions: {
        agent_label: `v${run.agent}`,
        environment_label: `v${run.env}`,
        suite_label: `v${run.suite}`,
      },
      counts: {
        total: calls.length,
        queued: n.queued,
        running: n.in_progress,
        grading: 0,
        done,
        passed: n.passed,
        failed: n.failed,
        not_scored: 0,
        interrupted: 0,
        not_started: n.cancelled,
      },
      critical: {
        total: must.length,
        passed: must.filter((one) => one.outcome === "passed").length,
        failed: must.filter((one) => one.outcome === "failed").length,
      },
      pause: null,
      stop: null,
      stops: [],
      resume: {
        resumable: run.state === "failed" && n.cancelled > 0,
        finished: done,
        unfinished: n.cancelled,
        history: run.resumed ?? [],
      },
      epoch: null,
      group: null,
      listen_live: { available: false, reason: "not_supported_for_provider" },
    },
    trials: calls.map((call) => ({
      call_execution_id: call.id,
      scenario_id: env.scenarios.find((s) => s.key === call.source_scenario_key)
        .id,
      scenario_key: call.source_scenario_key,
      scenario_name: call.scenario,
      persona_label: call.persona,
      trial_index: call.trial_index,
      critical: critical.includes(call.source_scenario_key),
      state: TRIAL[call.outcome] ?? "done",
      verdict: TRIAL[call.outcome] ? null : call.outcome,
      ended_reason: null,
      started_at: call.started_at,
      ended_at: call.completed_at,
      duration_ms:
        call.duration_seconds == null ? null : call.duration_seconds * 1000,
      turn_count: call.turn_count ?? 0,
    })),
  };
});

const seconds = (value) => Math.round((value ?? 0) * 1000);

const trial = withRun((env, run, { params }) => {
  const call = callsOf(env, run).find(
    (one) => one.id === params.call_execution_id,
  );
  if (!call) return reply(404, { detail: "This call was not found." });
  const talking = call.outcome === "in_progress";
  const { transcript, functionCalls } = conversationOf(
    env,
    talking ? { ...call, duration_seconds: 60 } : call,
  );
  // A call still going has only said its first few turns.
  const said = talking ? transcript.slice(0, 3) : transcript;
  return {
    turns: said.map((row, i) => ({
      scenario_key: call.source_scenario_key,
      turn: i + 1,
      role: row.speaker_role === "user" ? "caller" : "agent",
      participant: row.speaker_role === "user" ? call.persona : env.agent.name,
      start_ms: seconds(row.start_time_seconds),
      end_ms: seconds(row.end_time_seconds),
      text: row.content,
      truncated: false,
      interrupted: false,
      tool_calls: functionCalls
        .filter((tool) => {
          const next = said[i + 1]?.start_time_seconds;
          return (
            next != null &&
            tool.start_time_ms >= seconds(row.end_time_seconds) &&
            tool.start_time_ms <= seconds(next)
          );
        })
        .map((tool) => ({
          id: tool.id,
          name: tool.name,
          status: "ok",
          latency_ms: tool.duration_ms,
          args_preview: JSON.stringify(tool.arguments),
          result_preview: JSON.stringify(tool.result),
        })),
      handoff: null,
    })),
    subgoals: (call.sub_goal_results ?? []).map((goal) => ({
      name: goal.name ?? goal.sub_goal,
      passed: goal.passed ?? null,
      result:
        goal.passed == null ? "pending" : goal.passed ? "passed" : "failed",
      reason: goal.reason ?? null,
      judged: goal.passed != null,
    })),
    evals: (call.evaluations ?? []).map((one) => ({
      id: one.id,
      name: one.name,
      kind: "evaluation",
      score: one.score ?? null,
      passed: one.passed ?? null,
      reason: one.reason ?? null,
      status: one.score == null ? "pending" : "succeeded",
      required: true,
    })),
    recording: null,
    listen: { available: false, reason: "not_supported_for_provider" },
    final: !talking && call.duration_seconds != null,
  };
});

const report = withRun((env, run) => {
  const calls = callsOf(env, run);
  const failed = calls.filter((one) => one.outcome === "failed");
  const measured = calls.filter((one) => one.duration_seconds != null).length;
  const base = {
    test_execution_id: run.id,
    generation: 1,
    job_id: null,
    error_message: null,
    report: null,
    findings: [],
    cost: {
      status: "estimated",
      credits: 12,
      credits_max: 12,
      calls_count: failed.length,
      already_run: Boolean(run.debugged),
    },
    one_offs: [],
    eval_disagreements: [],
    scoring_warning: null,
  };
  if (!run.debugged) {
    return { ...base, status: "not_requested", summary: null, goals: [] };
  }
  const goals = Map.groupBy(failed, (call) => call.sub_goals.at(-1));
  return {
    ...base,
    status: "completed",
    summary: {
      measured_call_count: measured,
      broken_goal_count: goals.size,
      broken_call_count: failed.length,
      one_off_count: 0,
      excluded_call_ids: [],
      unanalyzed_call_ids: [],
    },
    goals: [...goals.entries()].map(([goal, list]) => ({
      goal,
      label: goal,
      criteria: goal,
      broken_call_ids: list.map((one) => one.id),
      tested_call_count: calls.filter((one) => one.sub_goals.includes(goal))
        .length,
      ways: list.map((one) => ({
        id: uid(`way:${one.id}`),
        title: one.outcome_reason,
        phrase: one.outcome_reason,
        call_ids: [one.id],
      })),
      unexplained_call_ids: [],
    })),
  };
});

const startReport = withRun((env, run, request) => {
  run.debugged = true;
  return report({ ...request, params: { test_execution_id: run.id } });
});

const RUN = "/simulate/test-executions/{test_execution_id}";
export const runLiveRoutes = [
  on("get /simulate/v3/test-executions/{test_execution_id}/live/", live),
  on(
    "get /simulate/v3/test-executions/{test_execution_id}/live/trials/{call_execution_id}/",
    trial,
  ),
  on(`get ${RUN}/debug-analysis/`, report),
  on(`post ${RUN}/debug-analysis/`, startReport),
];
