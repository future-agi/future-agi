import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  enrichTurns,
  computeCallMetrics,
} from "src/components/VoiceDetailDrawerV2/transcriptUtils";
import * as epoch from "src/hooks/useEpochSocket";

// Mock only the axios default instance; keep the real `endpoints` so the URL
// assertions below are genuine, not a tautology against our own mock.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { mapExecutions } = await import("../runs");
const {
  buildRunIdentity,
  buildRunStats,
  useRunDetail,
  mapCallDetail,
  callTranscript,
  useCallDetail,
  useCallExecutionV3Detail,
  useCallTraces,
  withScoringStatus,
  useRunCalls,
} = await import("../runDetail");
const { countsWholeRun, runSummaryKey } = await import("../runCalls");
const { RUN_COLORS } = await import(
  "src/sections/simulate/environments/workspace/runs/runs.constants"
);

// One completed, one failed row, in the server's newest-first order, with
// `count` = the run-test total — so `ex-new` is ordinal 2 and `ex-old` is 1.
const executionsPayload = () => ({
  results: [
    {
      id: "ex-new",
      status: "Completed",
      start_time: "2026-01-14T09:12:00.000Z",
      agent_version: "v2",
      total_chats: 12,
      success_rate: 100,
      outcome_status: "passed",
      pass_rate: 74,
      graded_pass_rate: 74,
      trial_pass_rate: 74,
    },
    {
      id: "ex-old",
      status: "Failed",
      start_time: "2026-01-12T11:05:00.000Z",
      agent_version: "v1",
      total_chats: 10,
      success_rate: 60,
      outcome_status: "failed",
      pass_rate: 55,
      graded_pass_rate: 55,
      trial_pass_rate: 55,
    },
  ],
  count: 2,
});

// A voice kpis payload — real run-level counts, a duration in seconds, one
// system metric (avg_score) and one eval metric (0–100 scale).
const kpisPayload = () => ({
  agent_type: "VOICE",
  total_calls: 12,
  failed_calls: 3,
  total_duration: 600,
  avg_score: 82,
  avg_csat_score: 4.2,
  avg_turn_count: 7,
  calls_connected_percentage: 90,
  task_completion: 75,
});

describe("buildRunIdentity", () => {
  it("stamps ordinal-keyed letter + colour from the mapped row", () => {
    const rows = mapExecutions(executionsPayload());
    const newest = rows.find((r) => r.executionId === "ex-new");

    const identity = buildRunIdentity(newest, "Refund Copilot");
    expect(identity.executionId).toBe("ex-new");
    expect(identity.ordinal).toBe(2);
    expect(identity.letter).toBe("2");
    expect(identity.color).toBe(RUN_COLORS[1]);
    expect(identity.name).toBe("Refund Copilot");
    expect(identity.agentVersion).toBe("v2");
    expect(identity.status).toBe("passed");
    // The row carries no end time — finishedAt is a documented gap.
    expect(identity.finishedAt).toBeNull();
  });

  it("returns null for a missing row", () => {
    expect(buildRunIdentity(null)).toBeNull();
  });
});

describe("buildRunStats", () => {
  it("derives counts from kpis and reads the pass rate from the run's row", () => {
    const rows = mapExecutions(executionsPayload());
    const row = rows.find((r) => r.executionId === "ex-new");

    const stats = buildRunStats(kpisPayload(), row);
    expect(stats.total).toBe(12);
    expect(stats.failed).toBe(3);
    expect(stats.passed).toBe(9);
    // The server's rate, not the derived 75%.
    expect(stats.passRate).toBe(74);
    expect(stats.durationS).toBe(600);
    expect(stats.avgDurationMs).toBe(50000);
    expect(stats.avgScore).toBe(82);
    expect(stats.csat).toBe(4.2);
    expect(stats.avgTurnCount).toBe(7);
    expect(stats.connectedPct).toBe(90);
    // The eval metric surfaces as a per-eval column score (0–100).
    expect(stats.scores.task_completion).toBe(75);
    // Documented gaps.
    expect(stats.tokens).toBeNull();
    expect(stats.cost).toBeNull();
    expect(stats.failedCritical).toBe(0);
  });

  it("shows hosted verdicts without replacing them with transport KPIs", () => {
    const row = mapExecutions({
      results: [
        {
          id: "ex-hosted",
          status: "Running",
          total_calls: 6,
          outcome_passed: 2,
          outcome_failed: 1,
          outcome_skipped: 0,
          outcome_status: "running",
          pass_rate: 67,
          graded_pass_rate: 67,
          trial_pass_rate: 67,
          scored: 3,
        },
      ],
    })[0];
    const stats = buildRunStats({ total_calls: 6, failed_calls: 0 }, row);

    expect(stats).toMatchObject({
      total: 6,
      passed: 2,
      failed: 1,
      measured: 3,
      unmeasured: 3,
      passRate: 67,
    });
  });

  it("falls back to the executions row counts and still reads the server's pass rate, never passed over total", () => {
    const rows = mapExecutions(executionsPayload());
    const row = rows.find((r) => r.executionId === "ex-old");

    const stats = buildRunStats(null, row);
    // Row: total 10, success_rate 60 → passed 6, failed 4.
    expect(stats.total).toBe(10);
    expect(stats.passed).toBe(6);
    expect(stats.failed).toBe(4);
    expect(stats.passRate).toBe(55);
    expect(buildRunStats(null, null).passRate).toBeNull();
    expect(stats.durationS).toBeNull();
    expect(stats.avgDurationMs).toBeNull();
  });

  // `completed` (status = completed) is a different number from `total`
  // (every status). It must never fall back to `total` — a caller that needs
  // "the run's completed calls" and gets the wrong number is worse than one
  // told the number isn't known yet. The KPI body carries `completed_calls`
  // for both modalities, not the chat-only `connected_calls` borrow.
  it("reads `completed` from kpis.completed_calls on a chat run", () => {
    const stats = buildRunStats(
      {
        agent_type: "text",
        completed_calls: 12,
        connected_calls: 12,
        total_calls: 16,
      },
      null,
    );
    expect(stats.completed).toBe(12);
    expect(stats.total).toBe(16);
  });

  // Voice's `connected_calls` is `connected_voice_calls`
  // (`duration_seconds > 0`), a different filter and a different number —
  // reading it would be wrong. The fixture makes the two differ on purpose,
  // so borrowing it again fails this case.
  it("reads `completed` from kpis.completed_calls on a voice run too, never from connected_calls", () => {
    const stats = buildRunStats(
      {
        agent_type: "voice",
        completed_calls: 12,
        connected_calls: 9,
        total_calls: 16,
      },
      null,
    );
    expect(stats.completed).toBe(12);
    expect(stats.total).toBe(16);
  });

  it("leaves `completed` null (never 0, never `total`) while kpis hasn't loaded yet", () => {
    const rows = mapExecutions(executionsPayload());
    const row = rows.find((r) => r.executionId === "ex-old");
    const stats = buildRunStats(null, row);
    expect(stats.completed).toBeNull();
    expect(stats.completed).not.toBe(stats.total);
  });

  // A KPI body that has loaded may still have no `completed_calls` (an older
  // backend). That must read as "not known yet", not a zero and not `total`.
  it("leaves `completed` null when a loaded kpis payload carries no completed_calls", () => {
    const stats = buildRunStats(
      { agent_type: "voice", connected_calls: 9, total_calls: 16 },
      null,
    );
    expect(stats.completed).toBeNull();
    expect(stats.completed).not.toBe(stats.total);
  });

  // `completed_calls` is a call count, not a verdict — `DETAILS_KEYS`
  // (common.js) must file it as a run detail, never an eval metric, or every
  // run grows a fake "Completed calls" eval.
  it("never files completed_calls as an eval score (it is a call count, not a verdict)", () => {
    const stats = buildRunStats(
      {
        agent_type: "text",
        completed_calls: 12,
        total_calls: 16,
        task_success: 49,
      },
      null,
    );
    expect(stats.completed).toBe(12);
    expect(stats.scores).toEqual({ task_success: 49 });
    expect(stats.scores).not.toHaveProperty("completed_calls");
  });

  it("never files completed_calls as an eval score on a voice run either", () => {
    const stats = buildRunStats(
      {
        agent_type: "voice",
        completed_calls: 12,
        total_calls: 16,
        task_success: 49,
      },
      null,
    );
    expect(stats.completed).toBe(12);
    expect(stats.scores).toEqual({ task_success: 49 });
    expect(stats.scores).not.toHaveProperty("completed_calls");
  });
});

// A real-shaped voice call-detail payload: a two-turn transcript, conversation
// metrics, a recording, and three evals (pass / fail-score / pending).
const callDetailPayload = () => ({
  id: "call-1",
  simulation_call_type: "voice",
  call_type: "Inbound",
  phone_number: "+15551234567",
  provider: "vapi",
  duration: 42.5,
  transcript: [
    {
      speaker_role: "assistant",
      content: "Hi, how can I help you today?",
      start_time_seconds: 0,
    },
    {
      speaker_role: "user",
      content: "I want a refund please",
      start_time_seconds: 3.2,
    },
  ],
  turn_count: 4,
  avg_agent_latency: 320,
  agent_talk_percentage: 60,
  total_tokens: null,
  cost_cents: 150,
  call_summary: "Customer asked for a refund.",
  recordings: { combined: "https://cdn.example.com/rec.mp3" },
  eval_metrics: {
    "eval-1": {
      id: "eval-1",
      name: "Refund correctness",
      value: "Passed",
      type: "Pass/Fail",
      reason: "policy match",
      status: "completed",
    },
    "eval-2": {
      id: "eval-2",
      name: "Tone",
      value: 0.4,
      type: "score",
      reason: "curt",
      status: "completed",
    },
    "eval-3": {},
  },
});

describe("mapCallDetail", () => {
  it.each([
    ["a plain string (voice, older chat)", "hello there", "hello there"],
    ["null", null, ""],
    ["undefined", undefined, ""],
    ["a number", 42, "42"],
    ["an OpenAI-style part list", [{ role: "user", content: "hi" }], "hi"],
    ["a list of strings", ["a", "b"], "a\nb"],
    ["a {text} part", { text: "from text" }, "from text"],
    ["a single {content} object", { content: "from content" }, "from content"],
    ["a nested list", [[{ content: "deep" }], "flat"], "deep\nflat"],
    ["an empty list", [], ""],
  ])(
    "turns %s into transcript text without crashing",
    (_label, content, text) => {
      const d = mapCallDetail({
        id: "c",
        simulation_call_type: "text",
        transcript: [{ role: "user", content }],
      });
      expect(d.turns[0].text).toBe(text);
      expect(typeof d.stats.words).toBe("number");
    },
  );

  it("reads a hosted chat's message content lists as text (real Retell chat shape)", () => {
    // Each transcript row is one chat message whose content is a list of
    // OpenAI-style {role, content} items, not a string.
    const d = mapCallDetail({
      id: "chat-1",
      simulation_call_type: "text",
      transcript: [
        {
          role: "user",
          content: [{ role: "user", content: "Hi there, pricing please" }],
        },
        {
          role: "assistant",
          content: [{ role: "assistant", content: "Sure — two plans." }],
        },
        { role: "user", content: ["plain", { text: "text part" }] },
      ],
    });

    expect(d.turns.map((t) => t.text)).toEqual([
      "Hi there, pricing please",
      "Sure — two plans.",
      "plain\ntext part",
    ]);
    expect(d.stats.words).toBe(11);
  });

  it("reads a chat row whose message is the scenario's own task as the task, not the customer", () => {
    const d = mapCallDetail({
      id: "chat-task",
      simulation_call_type: "text",
      persona: null,
      transcript: [
        {
          role: "user",
          speaker_role: "task",
          content: [
            { role: "task", content: "Nightly reconciliation: post deal 9." },
          ],
        },
        {
          role: "assistant",
          speaker_role: "assistant",
          content: [{ role: "assistant", content: "Posted." }],
        },
        {
          role: "user",
          speaker_role: "user",
          content: [{ role: "user", content: "Thanks" }],
        },
      ],
    });
    expect(d.turns.map((t) => t.role)).toEqual(["task", "agent", "customer"]);
    expect(d.persona).toBeNull();
  });

  it("maps a real voice call-detail payload to the CallDetail view-model", () => {
    const d = mapCallDetail(callDetailPayload());
    expect(d.id).toBe("call-1");
    expect(d.type).toBe("voice");
    expect(d.direction).toBe("Inbound");
    expect(d.phone).toBe("+15551234567");
    expect(d.provider).toBe("vapi");
    expect(d.durationS).toBe(42.5);

    // Transcript: roles normalised (assistant→agent, user→customer), timestamps kept.
    expect(d.turns).toHaveLength(2);
    expect(d.turns[0]).toMatchObject({
      role: "agent",
      text: "Hi, how can I help you today?",
      at: 0,
    });
    expect(d.turns[1]).toMatchObject({ role: "customer", at: 3.2 });

    // Stats from the real conversation metrics; words derived from the transcript.
    expect(d.stats.turnCount).toBe(4);
    expect(d.stats.latencyMs).toBe(320);
    expect(d.stats.aiPct).toBe(60);
    expect(d.stats.userPct).toBe(40);
    expect(d.stats.words).toBe(12);
    // No backend field for either — documented gaps.
    expect(d.stats.silenceS).toBeNull();
    expect(d.stats.ttfwMs).toBeNull();

    expect(d.tokens).toBeNull();
    expect(d.cost).toBe(1.5);
    expect(d.summary).toBe("Customer asked for a refund.");
    expect(d.recordings.combined).toBe("https://cdn.example.com/rec.mp3");

    // Evals: pass/fail verdict + thresholded score; the pending `{}` is dropped.
    expect(d.evalResults).toHaveLength(2);
    const e1 = d.evalResults.find((e) => e.id === "eval-1");
    const e2 = d.evalResults.find((e) => e.id === "eval-2");
    expect(e1).toMatchObject({
      score: 1,
      passed: true,
      reason: "policy match",
    });
    expect(e2).toMatchObject({ score: 0.4, passed: false });
  });

  it("routes a text sim to the chat type and reads chat-message roles + tool calls", () => {
    const d = mapCallDetail({
      id: "chat-1",
      simulation_call_type: "text",
      transcript: [
        {
          role: "assistant",
          speaker_role: "assistant",
          content: "Refund issued.",
          tool_calls: [{ function: { name: "issue_refund" } }],
        },
        { role: "user", speaker_role: "user", content: "thanks" },
      ],
      recordings: {},
      eval_metrics: {},
    });
    expect(d.type).toBe("chat");
    expect(d.turns[0]).toMatchObject({ role: "agent", text: "Refund issued." });
    expect(d.turns[0].toolCalls).toHaveLength(1);
    expect(d.recordings).toEqual({});
  });

  it("adds top-level v3 function calls to the transcript", () => {
    const d = mapCallDetail({
      id: "chat-with-tool",
      simulation_call_type: "text",
      transcript: [{ role: "assistant", content: "Let me check." }],
      function_calls: [
        {
          name: "lookup_order",
          arguments: { order_id: "AB-1" },
          result: { status: "shipped" },
          duration_ms: 309,
        },
      ],
      eval_metrics: {},
    });

    expect(d.turns).toHaveLength(2);
    expect(d.turns[1]).toMatchObject({
      role: "tool",
      text: expect.stringContaining("Function call · lookup_order · 309ms"),
    });
    expect(d.turns[1].text).toContain('→ args: {"order_id":"AB-1"}');
    expect(d.turns[1].text).toContain('← result: {"status":"shipped"}');
  });

  it("shows the tool-call count the API gives, and keeps hand-offs in the transcript", () => {
    const d = mapCallDetail({
      id: "flow-call",
      simulation_call_type: "text",
      transcript: [{ role: "assistant", content: "Here is the post." }],
      function_calls: [
        {
          name: "Shakespearean Bard",
          delegated_to: "Shakespearean Bard",
          result: "a draft",
        },
        {
          name: "Character Counter Tool",
          arguments: { text: "a draft" },
          result: "208",
        },
        {
          name: "X Post Verifier",
          delegated_to: "X Post Verifier",
          result: "valid",
        },
      ],
      tool_call_count: 1,
      eval_metrics: {},
    });

    expect(d.stats.toolCalls).toBe(1);
    expect(d.turns.filter((turn) => turn.role === "tool")).toHaveLength(3);
  });

  it("says actors are on only when the server says so", () => {
    expect(
      mapCallDetail({ id: "c1", actors_enabled: true }).actorsEnabled,
    ).toBe(true);
    expect(
      mapCallDetail({ id: "c1", actors_enabled: false }).actorsEnabled,
    ).toBe(false);
  });

  it("returns null for a missing payload", () => {
    expect(mapCallDetail(null)).toBeNull();
  });

  it("keeps a removed eval's verdict and carries its marker", () => {
    const d = mapCallDetail({
      id: "call-2",
      simulation_call_type: "text",
      transcript: [],
      recordings: {},
      eval_metrics: {
        "cfg-live": {
          name: "Tone",
          value: "Passed",
          type: "Pass/Fail",
          reason: "fine",
        },
        "cfg-gone": {
          name: "no_misselling",
          value: "Failed",
          type: "Pass/Fail",
          reason: "oversold",
          removed: true,
        },
      },
    });

    expect(d.evalResults).toHaveLength(2);
    expect(d.evalResults.find((e) => e.id === "cfg-gone")).toMatchObject({
      name: "no_misselling",
      passed: false,
      removed: true,
    });
    // A live eval's verdict carries no marker.
    expect(d.evalResults.find((e) => e.id === "cfg-live").removed).toBe(false);
  });

  it("drops a removed eval's stored row when it carries no value, but keeps one that does", () => {
    // "removed" marks a VERDICT — a pending, skipped or errored row is a
    // stored row, not a verdict, and is never rendered, live or removed.
    // `norm.kind === "empty"` already enforces this; this test pins it.
    const d = mapCallDetail({
      id: "call-3",
      simulation_call_type: "text",
      transcript: [],
      recordings: {},
      eval_metrics: {
        // Removed AND pending — serialises as `{}` plus the marker. Not a
        // verdict, so it must not appear at all.
        "cfg-gone-empty": { removed: true },
        // Removed AND holds a value — a real verdict: still shown, still
        // marked.
        "cfg-gone-valued": {
          name: "no_misselling",
          value: "Failed",
          type: "Pass/Fail",
          reason: "oversold",
          removed: true,
        },
      },
    });

    expect(d.evalResults).toHaveLength(1);
    expect(
      d.evalResults.find((e) => e.id === "cfg-gone-empty"),
    ).toBeUndefined();
    expect(d.evalResults.find((e) => e.id === "cfg-gone-valued")).toMatchObject(
      {
        name: "no_misselling",
        passed: false,
        removed: true,
      },
    );
  });

  it("shows an actor's turn as theirs, with the role and channel the turn carries", () => {
    const d = mapCallDetail({
      id: "call-actor-chat",
      simulation_call_type: "text",
      transcript: [
        {
          role: "user",
          speaker_role: "user",
          content: "Please apply 25% to deal 8.",
        },
        {
          role: "user",
          speaker_role: "actor",
          speaker_name: "Alex Vance",
          actor_id: "alex_vance",
          actor_role: "Sales Manager",
          channel: "chat_message",
          content: "I approved it in the CRM.",
        },
      ],
      recordings: {},
    });
    expect(
      d.turns.map((t) => [
        t.role,
        t.speakerName,
        t.actorId,
        t.actorRole,
        t.channel,
        t.text,
      ]),
    ).toEqual([
      ["customer", "", "", "", "", "Please apply 25% to deal 8."],
      [
        "actor",
        "Alex Vance",
        "alex_vance",
        "Sales Manager",
        "chat_message",
        "I approved it in the CRM.",
      ],
    ]);
  });
});

describe("callTranscript", () => {
  it.each([null, undefined])(
    "preserves unknown speech ends (%s) without corrupting voice metrics",
    (missingEnd) => {
      const rows = callTranscript({
        transcript: [
          {
            speaker_role: "assistant",
            start_time_seconds: 0,
            end_time_seconds: 3,
            start_time_ms: 0,
            end_time_ms: 3000,
          },
          {
            speaker_role: "user",
            start_time_seconds: 6,
            end_time_seconds: missingEnd,
            start_time_ms: 6000,
            end_time_ms: 0,
          },
          {
            speaker_role: "assistant",
            start_time_seconds: 8,
            end_time_seconds: 25,
            start_time_ms: 8000,
            end_time_ms: 25000,
          },
        ],
      });
      expect(rows[1].end_time_seconds).toBeNull();
      const turns = enrichTurns(rows);
      expect(turns[1].duration).toBeNull();
      expect(computeCallMetrics(turns)).toMatchObject({
        userTalkPct: 0,
        assistantTalkPct: 100,
        silenceTotal: 3,
        silenceCount: 1,
      });
    },
  );

  it("interleaves timed tools and leaves missing harness timestamps at the end", () => {
    const raw = {
      transcript: [
        { id: "reply", content: "Found it.", start_time_seconds: 8 },
        { id: "question", content: "Check my order.", start_time_seconds: 0 },
      ],
      function_calls: [
        { id: "missing", name: "unknown_time", at: 0 },
        { id: "lookup", name: "lookup_order", started_at_seconds: 4 },
        { id: "also-missing", name: "other_tool" },
      ],
    };
    expect(callTranscript(raw).map((row) => row.id)).toEqual([
      "question",
      "lookup",
      "reply",
      "missing",
      "also-missing",
    ]);
    expect(callTranscript(raw)[3].start_time_seconds).toBeNull();
    expect(raw.transcript[0].id).toBe("reply");
    expect(mapCallDetail(raw).turns.map((turn) => turn.at)).toEqual([
      0,
      4,
      8,
      null,
      null,
    ]);
  });

  it("keeps explicit zero offsets, and puts a tool call before the reply that shares its time", () => {
    expect(
      callTranscript({
        transcript: [
          { id: "reply", speaker_role: "assistant", start_time_ms: 0 },
          { id: "later-reply", speaker_role: "assistant", start_time_ms: 1500 },
        ],
        function_calls: [
          { id: "first", start_time_seconds: "0" },
          { id: "second", start_time_ms: 0 },
          { id: "actor", kind: "world_actor_action", start_time_ms: 1500 },
          { id: "third", start_time_ms: 1500 },
        ],
      }).map((row) => [row.id, row.start_time_seconds]),
    ).toEqual([
      ["first", 0],
      ["second", 0],
      ["reply", 0],
      ["third", 1.5],
      ["later-reply", 1.5],
      ["actor", 1.5],
    ]);
  });

  it("orders rows whose shown start was kept inside the call by when they were observed", () => {
    const placed = (id, start, observed, rest) => ({
      id,
      start_time_ms: start,
      ...(observed != null ? { observed_start_time_ms: observed } : {}),
      ...rest,
    });
    const user = { speaker_role: "user" };
    const agent = { speaker_role: "assistant" };
    const raw = {
      transcript: [
        placed("early-turn", 0, -3000, user),
        placed("question", 9000, null, user),
        placed("planning", 10000, 10200, agent),
        placed("reply", 10000, 11000, agent),
      ],
      function_calls: [
        placed("after", 10000, 12000, { kind: "world_actor_action" }),
        placed("lookup", 10000, 10500),
        placed("early-tool", 0, -2000),
      ],
    };

    expect(
      callTranscript(raw).map((row) => [row.id, row.start_time_seconds]),
    ).toEqual([
      ["early-turn", 0],
      ["early-tool", 0],
      ["question", 9],
      ["planning", 10],
      ["lookup", 10],
      ["reply", 10],
      ["after", 10],
    ]);
  });

  it("does not invent times for invalid offsets or absolute timestamps without an anchor", () => {
    expect(
      callTranscript({
        function_calls: [
          { start_time_seconds: "" },
          { start_time_seconds: "invalid" },
          { at: 1790000000 },
        ],
      }).every((row) => row.start_time_seconds === null),
    ).toBe(true);
    expect(callTranscript({ function_calls: null })).toEqual([]);
  });

  it("shows a world actor's action as theirs, not as the agent's tool call", () => {
    const detail = mapCallDetail({
      function_calls: [
        {
          id: "agent",
          name: "update_deal",
          actor_id: "agent",
          kind: "agent_call",
          start_time_ms: 1000,
        },
        {
          id: "manager",
          name: "approve",
          actor_id: "manager",
          actor_name: "Pat Lee",
          kind: "world_actor_action",
          outcome: "refused",
          start_time_ms: 2000,
        },
      ],
    });
    expect(detail.turns.map((turn) => [turn.role, turn.speakerName])).toEqual([
      ["tool", ""],
      ["world_actor", "Pat Lee"],
    ]);
    expect(detail.turns[1].text).toMatch(/^Refused · approve/);
    expect(detail.turns[1].toolCalls).toBeNull();
  });

  it("heads a world actor's action by how the world took it, with its error", () => {
    const { turns } = mapCallDetail({
      function_calls: [
        {
          name: "approve",
          actor_id: "manager",
          kind: "world_actor_action",
          outcome: "faulted",
          error: "crm returned 503",
        },
        {
          name: "approve",
          actor_id: "manager",
          kind: "world_actor_action",
          outcome: "refused",
          error: "not permitted",
        },
        {
          name: "approve",
          actor_id: "manager",
          kind: "world_actor_action",
          outcome: "committed",
          actor_role: "store manager",
          result: {},
        },
        {
          name: "approve",
          actor_id: "manager",
          kind: "world_actor_action",
          outcome: "duplicate",
        },
      ],
    });
    expect(turns.map((turn) => turn.text.split("\n")[0])).toEqual([
      "Failed · approve",
      "Refused · approve",
      "Committed · approve",
      "Duplicate · approve",
    ]);
    expect(turns.map((turn) => turn.actorRole)).toEqual([
      "",
      "",
      "store manager",
      "",
    ]);
    expect(turns[0].text).toContain("× error: crm returned 503");
    expect(turns[1].text).toContain("× error: not permitted");
  });
});

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

describe("useCallDetail", () => {
  beforeEach(() => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({ data: callDetailPayload() });
  });

  it("reads the real call-executions detail endpoint and maps it", async () => {
    const { result } = renderHook(() => useCallDetail("call-1"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.error).toBeNull();
    expect(result.current.callDetail.id).toBe("call-1");
    expect(result.current.callDetail.type).toBe("voice");
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runResultsV3.callDetail("call-1"),
      { signal: expect.any(AbortSignal) },
    );
  });

  it("stays idle with no id", () => {
    const { result } = renderHook(() => useCallDetail(null), {
      wrapper: makeWrapper(),
    });
    expect(result.current.callDetail).toBeNull();
    expect(result.current.isLoading).toBe(false);
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("polls while error localization is active and stops after it completes", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    axios.get.mockResolvedValue({
      data: {
        ...callDetailPayload(),
        eval_metrics: {
          "eval-1": { error_localizer_status: "running" },
        },
      },
    });

    const { unmount } = renderHook(
      () => useCallExecutionV3Detail("call-localizing"),
      { wrapper: Wrapper },
    );
    const queryKey = ["simulation-call-detail-v3", "call-localizing"];
    await waitFor(() =>
      expect(
        queryClient.getQueryData(queryKey)?.eval_metrics?.["eval-1"],
      ).toMatchObject({ error_localizer_status: "running" }),
    );
    const query = queryClient.getQueryCache().find({ queryKey });

    expect(query.options.refetchInterval(query)).toBe(5000);
    queryClient.setQueryData(queryKey, {
      ...callDetailPayload(),
      eval_metrics: {
        "eval-1": { error_localizer_status: "completed" },
      },
    });
    expect(query.options.refetchInterval(query)).toBe(false);
    unmount();
  });

  it("polls while an eval is still being scored and stops once none is", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const withEval = (status) => ({
      ...callDetailPayload(),
      evaluations: [{ id: "cfg-1", name: "Tone", value: null, status }],
    });
    axios.get.mockResolvedValue({ data: withEval("pending") });

    const { unmount } = renderHook(
      () => useCallExecutionV3Detail("call-scoring"),
      { wrapper: Wrapper },
    );
    const queryKey = ["simulation-call-detail-v3", "call-scoring"];
    await waitFor(() =>
      expect(queryClient.getQueryData(queryKey)?.evaluations).toHaveLength(1),
    );
    const query = queryClient.getQueryCache().find({ queryKey });

    expect(query.options.refetchInterval(query)).toBe(5000);
    queryClient.setQueryData(queryKey, withEval("timed_out"));
    expect(query.options.refetchInterval(query)).toBe(false);
    for (const live of [
      { status: "ongoing" },
      { status: "analyzing" },
      { scoring_status: "pending" },
      { csat_status: "pending" },
    ]) {
      queryClient.setQueryData(queryKey, { ...withEval("succeeded"), ...live });
      expect(query.options.refetchInterval(query)).toBe(5000);
    }
    unmount();
  });
});

describe("useRunDetail", () => {
  beforeEach(() => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({
      data: {
        execution: {
          id: "ex-new",
          ordinal: 2,
          agent_version: "v2",
          agent_type: "VOICE",
          status: "completed",
          started_at: "2026-01-14T09:12:00.000Z",
          completed_at: "2026-01-14T09:22:00.000Z",
          selected_scenario_keys: ["scenario-a", "scenario-b"],
          trials: 3,
          pinned_agent_version: { id: "a4", label: "v4" },
          environment_version: { id: "e2", label: "v2" },
          suite_version: { id: "s3", label: "v3" },
          split: "train",
          locked_version: { id: "lv1", label: "2026.11.1", locked: true },
          agent_differs: true,
          resume: {
            resumable: true,
            finished: 18,
            unfinished: 12,
            history: [{ at: "2026-11-04T09:00:00Z", by: "u1", calls: 12 }],
          },
          summary: {
            total: 12,
            measured: 12,
            pass_rate: 74,
            outcomes: { passed: 9, failed: 3, error: 0, inconclusive: 0 },
            duration: { average: 50 },
            tokens: { total_value: 2000 },
            cost_cents: { total_value: 120 },
          },
        },
      },
    });
  });

  it("resolves the matching row and merges the real kpis + performance summary", async () => {
    const { result } = renderHook(
      () => useRunDetail("rt1", "ex-new", { envName: "Refund Copilot" }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.identity.status).toBe("passed");
    expect(result.current.identity.ordinal).toBe(2);
    expect(result.current.identity.name).toBe("Refund Copilot");
    expect(result.current.identity.completedAt).toBe(
      "2026-01-14T09:22:00.000Z",
    );
    expect(result.current.identity.scenarioIds).toEqual([
      "scenario-a",
      "scenario-b",
    ]);
    expect(result.current.identity.trials).toBe(3);
    expect(result.current.identity.pinnedAgentVersion).toEqual({
      id: "a4",
      label: "v4",
    });
    expect(result.current.identity.environmentVersion).toEqual({
      id: "e2",
      label: "v2",
    });
    expect(result.current.identity.suiteVersion).toEqual({
      id: "s3",
      label: "v3",
    });
    expect(result.current.identity.split).toBe("train");
    expect(result.current.identity.lockedVersion).toEqual({
      id: "lv1",
      label: "2026.11.1",
      locked: true,
    });
    expect(result.current.identity.agentDiffers).toBe(true);
    expect(result.current.identity.resume).toEqual({
      resumable: true,
      finished: 18,
      unfinished: 12,
      history: [{ at: "2026-11-04T09:00:00Z", by: "u1", calls: 12 }],
    });
    expect(result.current.stats.total).toBe(12);
    expect(result.current.stats.calls).toBe(12);
    expect(result.current.stats.passRate).toBe(74);
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runResultsV3.calls("ex-new"),
      { params: { page: 1, page_size: 1 }, signal: expect.any(AbortSignal) },
    );
  });

  it("maps execution status_reason timed_out into identity.runState ahead of stop", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        execution: {
          id: "ex-timeout",
          ordinal: 3,
          agent_version: "v2",
          agent_type: "TEXT",
          status: "failed",
          status_reason: "timed_out",
          stop: { status: "confirmed" },
          started_at: "2026-01-14T09:12:00.000Z",
          summary: {
            total: 4,
            measured: 0,
            pass_rate: null,
            outcomes: { passed: 0, failed: 0, error: 0, inconclusive: 0 },
          },
        },
      },
    });

    const { result } = renderHook(
      () => useRunDetail("rt1", "ex-timeout", { envName: "Refund Copilot" }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.identity.runState).toBe("timed_out");
    expect(result.current.identity.statusReason).toBe("timed_out");
  });

  it("maps execution.evals_updated_at onto identity.evalsUpdatedAt for stale-diagnosis detection", async () => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({
      data: {
        execution: {
          id: "ex-evals",
          ordinal: 3,
          status: "completed",
          started_at: "2026-01-14T09:12:00.000Z",
          completed_at: "2026-01-14T09:22:00.000Z",
          evals_updated_at: "2026-01-14T10:30:00.000Z",
          summary: {
            total: 15,
            measured: 15,
            pass_rate: 80,
            outcomes: { passed: 12, failed: 3, error: 0, inconclusive: 0 },
          },
        },
      },
    });

    const { result } = renderHook(
      () => useRunDetail("rt1", "ex-evals", { envName: "Refund Copilot" }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.identity.evalsUpdatedAt).toBe(
      "2026-01-14T10:30:00.000Z",
    );
  });

  it("counts the run's scenarios for the Test runs tab, as its All chip does", async () => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({
      data: {
        execution: {
          id: "ex-trials",
          ordinal: 1,
          status: "completed",
          summary: { total: 66, outcomes: { passed: 50 } },
          scenarios_total: 22,
          scenarios_passed: 10,
          scenarios_flaky: 8,
          scenarios_failed: 3,
          scenarios_running: 0,
          scenarios_not_scored: 1,
        },
      },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-trials"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.stats.total).toBe(22);
    expect(result.current.stats.calls).toBe(66);
    expect(result.current.stats.scenarioCounts).toEqual({
      passed: 10,
      flaky: 8,
      failed: 3,
      running: 0,
      not_scored: 1,
      scored: 21,
    });
  });

  it("maps the readiness the run started under and the cases it held back", async () => {
    const snapshot = { answer: { kind: "blocked" }, rows: [] };
    const selection = {
      requested: 10,
      running: 8,
      held_back: { count: 2, keys: ["a", "b"], truncated: false, by: {} },
      reasons: {},
    };
    axios.get.mockResolvedValueOnce({
      data: {
        execution: {
          id: "ex-ready",
          status: "completed",
          capability_snapshot: snapshot,
          readiness_selection: selection,
        },
      },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-ready"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.identity).not.toBeNull());

    expect(result.current.identity.capabilitySnapshot).toEqual(snapshot);
    expect(result.current.identity.readinessSelection).toEqual(selection);
  });

  it("reads no readiness for a run that kept none", async () => {
    axios.get.mockResolvedValueOnce({
      data: { execution: { id: "ex-none", status: "completed" } },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-none"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.identity).not.toBeNull());

    expect(result.current.identity.capabilitySnapshot).toBeNull();
    expect(result.current.identity.readinessSelection).toBeNull();
  });

  it("reads the connected and failing counts Debug failures needs", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        execution: {
          id: "ex-counts",
          status: "completed",
          connected_calls: 15,
          summary: { total: 15, outcomes: { passed: 14, error: 1 } },
        },
      },
    });
    axios.get.mockResolvedValueOnce({ data: { failing_calls: 0 } });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-counts"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.identity).not.toBeNull());

    expect(result.current.stats.connected).toBe(15);
    expect(result.current.stats.failed).toBe(1);
    await waitFor(() => expect(result.current.stats.failingCalls).toBe(0));
  });

  it("reads no connected count from a backend that sends none", async () => {
    axios.get.mockResolvedValueOnce({
      data: { execution: { id: "ex-old", status: "completed" } },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-old"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.identity).not.toBeNull());

    expect(result.current.stats.connected).toBeNull();
  });

  it.each([
    ["Pending", "queued"],
    ["Running", "running"],
    ["Evaluating", "grading"],
    ["Completed", "finished"],
    ["Failed", "failed"],
    ["Cancelling", "cancelling"],
    ["Cancelled", "cancelled"],
  ])("matches the runs list lifecycle for %s", async (status, expected) => {
    axios.get.mockResolvedValueOnce({
      data: { execution: { id: "ex-state", status: status.toLowerCase() } },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-state"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    const [listRow] = mapExecutions({
      results: [{ id: "ex-state", status }],
      count: 1,
    });
    expect(listRow.runState).toBe(expected);
    expect(result.current.identity.runState).toBe(listRow.runState);
  });

  it("keeps terminal Run failure when some calls already passed", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        execution: {
          id: "ex-failed",
          status: "failed",
          summary: {
            total: 12,
            outcomes: { passed: 8, failed: 2, error: 2, inconclusive: 0 },
          },
        },
      },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-failed"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.identity.status).toBe("failed");
    expect(result.current.stats.passed).toBe(8);
    expect(result.current.stats.failed).toBe(4);
  });

  it("names the fix a check run belongs to, and none for a user's run", async () => {
    const identityOf = async (execution) => {
      axios.get.mockResolvedValueOnce({
        data: { execution: { status: "completed", summary: {}, ...execution } },
      });
      const { result } = renderHook(() => useRunDetail("rt1", execution.id), {
        wrapper: makeWrapper(),
      });
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      return result.current.identity;
    };

    expect(
      (
        await identityOf({
          id: "ex-check",
          fix_run: { id: "fix-1", label: "baseline" },
        })
      ).fixRun,
    ).toEqual({ id: "fix-1", label: "baseline" });
    expect((await identityOf({ id: "ex-user" })).fixRun).toBeNull();
  });

  it("marks a running Run stoppable and a cancelling or grading one not", async () => {
    const identityFor = async (status) => {
      axios.get.mockResolvedValueOnce({
        data: {
          execution: {
            id: `ex-${status}`,
            status,
            summary: { total: 4, outcomes: {} },
          },
        },
      });
      const { result } = renderHook(() => useRunDetail("rt1", `ex-${status}`), {
        wrapper: makeWrapper(),
      });
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      return result.current.identity;
    };

    expect((await identityFor("running")).stoppable).toBe(true);
    expect((await identityFor("pending")).stoppable).toBe(true);
    expect((await identityFor("cancelling")).stoppable).toBe(false);
    expect((await identityFor("completed")).stoppable).toBe(false);
    expect((await identityFor("evaluating")).stoppable).toBe(false);
  });

  it("exposes the execution's own status so the page knows when it can grade again", async () => {
    for (const status of ["completed", "evaluating"]) {
      axios.get.mockResolvedValueOnce({
        data: {
          execution: {
            id: `ex-raw-${status}`,
            status,
            summary: { total: 4, outcomes: {} },
          },
        },
      });
      const { result } = renderHook(
        () => useRunDetail("rt1", `ex-raw-${status}`),
        { wrapper: makeWrapper() },
      );
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      expect(result.current.identity.executionStatus).toBe(status);
    }
  });

  it("reports a cancelling Run as cancelling, not running", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        execution: {
          id: "ex-c",
          status: "cancelling",
          summary: { total: 4, outcomes: {} },
        },
      },
    });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-c"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.identity.status).toBe("cancelling");
  });

  it("polls the Run summary while active and stops when it completes", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    axios.get.mockResolvedValue({
      data: {
        execution: {
          id: "ex-new",
          status: "evaluating",
          summary: { total: 0, outcomes: {} },
        },
      },
    });

    const { result, unmount } = renderHook(
      () => useRunDetail("rt1", "ex-new"),
      {
        wrapper: Wrapper,
      },
    );
    await waitFor(() =>
      expect(
        queryClient.getQueryData([
          "simulation-run-results-v3",
          "ex-new",
          "summary",
        ])?.execution?.status,
      ).toBe("evaluating"),
    );
    expect(result.current.identity.status).toBe("running");
    const query = queryClient.getQueryCache().find({
      queryKey: ["simulation-run-results-v3", "ex-new", "summary"],
    });

    expect(query.options.refetchInterval(query)).toBe(5000);
    queryClient.setQueryData(query.queryKey, {
      execution: {
        id: "ex-new",
        status: "completed",
        summary: { total: 0, outcomes: {} },
      },
    });
    expect(query.options.refetchInterval(query)).toBe(false);
    unmount();
  });
});

describe("useRunDetail while calls are scoring", () => {
  beforeEach(() => {
    axios.get.mockReset();
  });

  it.each([
    [1, 2],
    [0, 1],
  ])(
    "reads a finished run's header again while %s call is scoring",
    async (pending, reads) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        axios.get.mockResolvedValue({
          data: {
            execution: {
              id: "ex-scoring",
              status: "completed",
              summary: { total: 1, outcomes: {} },
            },
            summary: { scoring: { pending } },
          },
        });
        const { unmount } = renderHook(
          () => useRunDetail("rt1", "ex-scoring"),
          { wrapper: makeWrapper() },
        );
        await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));

        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });

        expect(axios.get).toHaveBeenCalledTimes(reads);
        unmount();
      } finally {
        vi.useRealTimers();
      }
    },
  );
});

describe("call detail evals carry their scoring status", () => {
  const detail = (eval_metrics, evaluations) =>
    mapCallDetail({
      id: "call-s",
      simulation_call_type: "text",
      transcript: [],
      recordings: {},
      eval_metrics,
      evaluations,
    });

  it("joins drawer verdicts to canonical evaluation IDs, preserving false and null", () => {
    const stored = {
      name: "Policy",
      value: 0.6,
      type: "score",
      status: "completed",
    };
    const d = detail({ a: stored, b: stored }, [
      { id: "b", score: null, passed: null, status: null },
      { id: "a", score: 0.6, passed: false, status: "succeeded" },
      {
        id: "c",
        name: "Canonical only",
        score: 0,
        passed: false,
        status: "succeeded",
      },
    ]);
    expect(
      d.evalResults.map(({ id, score, passed, status }) => ({
        id,
        score,
        passed,
        status,
      })),
    ).toEqual([
      { id: "a", score: 0.6, passed: false, status: "succeeded" },
      { id: "b", score: null, passed: null, status: null },
      { id: "c", score: 0, passed: false, status: "succeeded" },
    ]);
  });

  it("lists a timed-out eval the stored metrics hold as an empty row", () => {
    const d = detail({ "cfg-a": {} }, [
      {
        id: "cfg-a",
        name: "Resolution",
        type: "",
        value: null,
        score: null,
        passed: null,
        reason: "Scoring timed out: no progress for 10 minutes.",
        status: "timed_out",
      },
    ]);
    expect(d.evalResults).toHaveLength(1);
    expect(d.evalResults[0]).toMatchObject({
      id: "cfg-a",
      name: "Resolution",
      score: null,
      passed: null,
      status: "timed_out",
      reason: "Scoring timed out: no progress for 10 minutes.",
    });
  });

  it("lists a pending eval that has no stored row yet", () => {
    const d = detail({}, [
      {
        id: "cfg-b",
        name: "Tone",
        type: "",
        value: null,
        reason: "",
        status: "pending",
      },
    ]);
    expect(d.evalResults).toEqual([
      expect.objectContaining({ id: "cfg-b", name: "Tone", status: "pending" }),
    ]);
  });

  it("marks a failed eval as an error, with its reason", () => {
    const d = detail({ "cfg-c": {} }, [
      {
        id: "cfg-c",
        name: "Policy",
        value: null,
        reason: "Model quota hit",
        status: "failed",
      },
    ]);
    expect(d.evalResults[0]).toMatchObject({
      status: "failed",
      error: true,
      reason: "Model quota hit",
    });
  });

  it("leaves a scored eval's stored verdict as it is", () => {
    const stored = {
      name: "Policy",
      value: "Passed",
      type: "Pass/Fail",
      reason: "ok",
    };
    const d = detail({ "cfg-d": stored }, [
      {
        id: "cfg-d",
        name: "Policy",
        value: "Passed",
        reason: "ok",
        status: "succeeded",
      },
    ]);
    expect(d.evalResults[0]).toMatchObject({ passed: true, reason: "ok" });
  });

  it("keeps a removed, never-scored eval out when the evaluations list doesn't name it", () => {
    const d = detail({ "cfg-gone": { removed: true } }, []);
    expect(d.evalResults).toHaveLength(0);
  });

  it("drops an old verdict once its re-grade timed out", () => {
    const d = detail(
      {
        "cfg-r": {
          name: "Policy",
          value: "Failed",
          type: "Pass/Fail",
          reason: "oversold",
          error: false,
          status: "completed",
        },
      },
      [
        {
          id: "cfg-r",
          name: "Policy",
          value: null,
          reason: "Scoring timed out: no progress for 10 minutes.",
          status: "timed_out",
        },
      ],
    );
    expect(d.evalResults[0]).toMatchObject({
      status: "timed_out",
      score: null,
      passed: null,
      error: false,
      reason: "Scoring timed out: no progress for 10 minutes.",
    });
  });

  it("clears an old error flag and reason while the eval is re-grading", () => {
    const d = detail(
      {
        "cfg-q": {
          name: "Tone",
          value: null,
          reason: "Model quota hit",
          error: true,
          status: "failed",
        },
      },
      [
        {
          id: "cfg-q",
          name: "Tone",
          value: null,
          reason: "",
          status: "pending",
        },
      ],
    );
    expect(d.evalResults[0]).toMatchObject({
      status: "pending",
      error: false,
      reason: "",
    });
  });

  it("returns the stored metrics untouched when there is no evaluations list", () => {
    const metrics = { "cfg-e": { name: "x", value: 1 } };
    expect(withScoringStatus(metrics, undefined)).toBe(metrics);
  });
});

describe("useRunDetail fed by the calls table", () => {
  const wholeRun = (status = "completed", passed = 9) => ({
    id: "ex-new",
    ordinal: 2,
    agent_version: "v2",
    agent_type: "VOICE",
    status,
    started_at: "2026-01-14T09:12:00.000Z",
    selected_scenario_keys: ["scenario-a"],
    trials: 2,
    summary: {
      total: 12,
      measured: 12,
      pass_rate: Math.round((passed / 12) * 100),
      outcomes: { passed, failed: 12 - passed, error: 0, inconclusive: 0 },
      duration: { average: 50 },
      tokens: { total_value: 2000 },
      cost_cents: { total_value: 120 },
    },
  });
  // A table page: its top-level `summary` follows the filters, `execution`
  // is always the whole run.
  const tablePage = (execution, filteredTotal = 12) => ({
    execution,
    summary: { total: filteredTotal, outcomes: { passed: filteredTotal } },
    results: [],
    groups: [],
    count: filteredTotal,
    total_pages: 1,
  });
  const listQuery = (filters = {}) => ({
    page: 1,
    limit: 100,
    search: "",
    filters,
    groupBy: "goal",
  });
  const isCallsRequest = ([url]) =>
    url === endpoints.runResultsV3.calls("ex-new");
  const callsRequests = () => axios.get.mock.calls.filter(isCallsRequest);
  const tick = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  // Requests held open until the test answers them, by `page_size`.
  const heldRequests = () => {
    const pending = {};
    axios.get.mockImplementation(
      (url, { params }) =>
        new Promise((resolve) => {
          pending[params.page_size] = (execution, extra = {}) =>
            resolve({ data: { ...tablePage(execution), ...extra } });
        }),
    );
    return pending;
  };

  const setup = (
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    }),
  ) => {
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    return { queryClient, wrapper: Wrapper };
  };

  const fallbackHeader = async (execution) => {
    axios.get.mockResolvedValueOnce({ data: { execution } });
    const { result, unmount } = renderHook(
      () => useRunDetail("rt1", "ex-new", { envName: "Env" }),
      { wrapper: setup().wrapper },
    );
    await waitFor(() => expect(result.current.identity).not.toBeNull());
    const { identity, stats } = result.current;
    unmount();
    return { identity, stats };
  };

  beforeEach(() => {
    axios.get.mockReset();
  });

  it("sends one request with the table mounted and shows the same header", async () => {
    const expected = await fallbackHeader(wholeRun());
    axios.get.mockReset();
    axios.get.mockResolvedValue({ data: tablePage(wholeRun()) });

    const { result } = renderHook(
      () => ({
        header: useRunDetail("rt1", "ex-new", {
          envName: "Env",
          callsShown: true,
        }),
        table: useRunCalls("ex-new", listQuery()),
      }),
      { wrapper: setup().wrapper },
    );

    await waitFor(() => expect(result.current.header.identity).not.toBeNull());
    expect(result.current.header.identity).toEqual(expected.identity);
    expect(result.current.header.stats).toEqual(expected.stats);
    expect(callsRequests()).toHaveLength(1);
    expect(callsRequests()[0][1].params.page_size).toBe(100);
  });

  it("keeps scoring pending state when the calls table owns the header cache", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const pending = {
      ...wholeRun(),
      summary: { ...wholeRun().summary, scoring: { pending: 2 } },
    };
    const cleared = {
      ...wholeRun(),
      summary: { ...wholeRun().summary, scoring: { pending: 0 } },
    };
    axios.get
      .mockResolvedValueOnce({
        data: { ...tablePage(pending), summary: pending.summary },
      })
      .mockResolvedValueOnce({
        data: { ...tablePage(cleared), summary: cleared.summary },
      });
    const { result } = renderHook(
      () => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: true }),
        table: useRunCalls("ex-new", listQuery()),
      }),
      { wrapper: setup(queryClient).wrapper },
    );

    await waitFor(() => expect(result.current.header.identity).not.toBeNull());
    expect(result.current.header.identity.scoringPending).toBe(true);

    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", "ex-new", 1, 100],
      });
    });
    await waitFor(() =>
      expect(result.current.header.identity.scoringPending).toBe(false),
    );
  });

  it("fetches on its own when the table isn't mounted", async () => {
    axios.get.mockResolvedValue({ data: { execution: wholeRun() } });
    const { result } = renderHook(() => useRunDetail("rt1", "ex-new"), {
      wrapper: setup().wrapper,
    });

    await waitFor(() => expect(result.current.identity).not.toBeNull());
    expect(callsRequests()).toEqual([
      [
        endpoints.runResultsV3.calls("ex-new"),
        {
          params: { page: 1, page_size: 1 },
          signal: expect.any(AbortSignal),
        },
      ],
    ]);
  });

  it("waits for the table instead of fetching while it is about to mount", () => {
    renderHook(() => useRunDetail("rt1", "ex-new", { callsShown: true }), {
      wrapper: setup().wrapper,
    });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("keeps whole-run values whatever the table filters", async () => {
    axios.get.mockImplementation((url, { params }) =>
      Promise.resolve({
        data: tablePage(wholeRun(), params.filters === "{}" ? 12 : 3),
      }),
    );
    const { result, rerender } = renderHook(
      ({ filters }) => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: true }),
        table: useRunCalls("ex-new", listQuery(filters)),
      }),
      { wrapper: setup().wrapper, initialProps: { filters: {} } },
    );
    await waitFor(() => expect(result.current.header.identity).not.toBeNull());
    const before = result.current.header;

    rerender({ filters: { status: ["failed"] } });
    await waitFor(() => expect(result.current.table.summary?.total).toBe(3));
    expect(result.current.header.identity).toEqual(before.identity);
    expect(result.current.header.stats).toEqual(before.stats);
    expect(result.current.header.stats.total).toBe(12);
    // Both requests are the table's own.
    expect(callsRequests().every(([, c]) => c.params.page_size === 100)).toBe(
      true,
    );
  });

  it("updates from the table's polls while the run is active", async () => {
    axios.get
      .mockResolvedValueOnce({ data: tablePage(wholeRun("running", 4)) })
      .mockResolvedValue({ data: tablePage(wholeRun("completed", 9)) });
    const { result } = renderHook(
      () => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: true }),
        table: useRunCalls("ex-new", listQuery()),
      }),
      { wrapper: setup().wrapper },
    );
    await waitFor(() =>
      expect(result.current.header.identity?.status).toBe("running"),
    );
    expect(result.current.header.stats.passed).toBe(4);

    await waitFor(
      () => expect(result.current.header.identity.status).toBe("passed"),
      { timeout: 8000 },
    );
    expect(result.current.header.stats.passed).toBe(9);
    expect(callsRequests().every(([, c]) => c.params.page_size === 100)).toBe(
      true,
    );
  }, 10000);

  it("doesn't let an older table page overwrite a fresher header", async () => {
    const { queryClient, wrapper } = setup();
    const tableKey = [
      "simulation-run-results-v3",
      "ex-new",
      1,
      100,
      "",
      {},
      "goal",
    ];
    queryClient.setQueryData(
      tableKey,
      {
        ...tablePage(wholeRun("running", 4)),
        requestedAt: Date.now() - 10_000,
      },
      { updatedAt: Date.now() - 10_000 },
    );
    queryClient.setQueryData(
      runSummaryKey("ex-new"),
      { execution: wholeRun("completed", 9), requestedAt: Date.now() },
      { updatedAt: Date.now() },
    );
    axios.get.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(
      () => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: true }),
        table: useRunCalls("ex-new", listQuery()),
      }),
      { wrapper },
    );
    expect(result.current.table.summary.total).toBe(12);
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(
      queryClient.getQueryData(runSummaryKey("ex-new")).execution.status,
    ).toBe("completed");
    expect(result.current.header.identity.status).toBe("passed");
    expect(result.current.header.stats.passed).toBe(9);
  });

  it("drops a header response that lands after a newer table write", async () => {
    let resolveHeader;
    axios.get.mockImplementation((url, { params }) =>
      params.page_size === 1
        ? new Promise((resolve) => {
            resolveHeader = resolve;
          })
        : Promise.resolve({ data: tablePage(wholeRun("completed", 9)) }),
    );
    const { result, rerender } = renderHook(
      ({ shown }) => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: shown }),
        table: useRunCalls("ex-new", { ...listQuery(), enabled: shown }),
      }),
      { wrapper: setup().wrapper, initialProps: { shown: false } },
    );
    await waitFor(() => expect(resolveHeader).toBeDefined());
    await act(() => tick(5));

    rerender({ shown: true });
    await waitFor(() =>
      expect(result.current.header.identity?.status).toBe("passed"),
    );
    await act(async () => {
      resolveHeader({ data: { execution: wholeRun("running", 4) } });
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

    expect(result.current.header.identity.status).toBe("passed");
    expect(result.current.header.identity.stoppable).toBe(false);
    expect(result.current.header.stats.passed).toBe(9);
  });

  it("keeps a newer header poll over an older request that resolves later", async () => {
    const { queryClient, wrapper } = setup();
    const held = heldRequests();
    const { result, rerender } = renderHook(
      ({ shown }) => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: shown }),
        // The debug drawer's cited-calls read.
        drawer: useRunCalls("ex-new", {
          limit: 500,
          filters: { call_execution_id: ["c1"] },
        }),
      }),
      { wrapper, initialProps: { shown: true } },
    );
    await waitFor(() => expect(held[500]).toBeDefined());
    await act(() => tick(5));
    rerender({ shown: false });
    await waitFor(() => expect(held[1]).toBeDefined());

    // Re-grading started between the two requests.
    await act(async () => held[1](wholeRun("evaluating", 9)));
    await waitFor(() =>
      expect(result.current.header.identity?.executionStatus).toBe(
        "evaluating",
      ),
    );
    await act(async () => held[500](wholeRun("completed", 9)));
    await act(() => tick(20));

    expect(result.current.header.identity.status).toBe("running");
    const query = queryClient
      .getQueryCache()
      .find({ queryKey: runSummaryKey("ex-new") });
    expect(query.options.refetchInterval(query)).toBe(5000);
  });

  it("orders a header response landing before the table's write", async () => {
    const held = heldRequests();
    const { result, rerender } = renderHook(
      ({ shown }) => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: shown }),
        table: useRunCalls("ex-new", { ...listQuery(), enabled: shown }),
      }),
      { wrapper: setup().wrapper, initialProps: { shown: false } },
    );
    await waitFor(() => expect(held[1]).toBeDefined());
    await act(() => tick(5));
    rerender({ shown: true });
    await waitFor(() => expect(held[100]).toBeDefined());

    // Both land before the table's write runs.
    await act(async () => {
      held[100](wholeRun("completed", 9));
      held[1](wholeRun("running", 4));
    });
    await act(() => tick(20));

    await waitFor(
      () => expect(result.current.header.identity.status).toBe("passed"),
      { timeout: 3000 },
    );
    expect(result.current.header.identity.status).toBe("passed");
    expect(result.current.header.stats.passed).toBe(9);
  });

  it("keeps the header without a new request when the table unmounts", async () => {
    axios.get.mockResolvedValue({ data: tablePage(wholeRun()) });
    const { result, rerender } = renderHook(
      ({ shown }) => ({
        header: useRunDetail("rt1", "ex-new", { callsShown: shown }),
        table: useRunCalls("ex-new", { ...listQuery(), enabled: shown }),
      }),
      { wrapper: setup().wrapper, initialProps: { shown: true } },
    );
    await waitFor(() => expect(result.current.header.identity).not.toBeNull());
    const before = result.current.header;

    rerender({ shown: false });
    expect(result.current.header.identity).toEqual(before.identity);
    expect(result.current.header.stats).toEqual(before.stats);
    expect(callsRequests()).toHaveLength(1);
  });

  // A table page whose scoring counts, like the rest of its summary, follow
  // its filters: `pending` calls still to grade.
  const scoredPage = (execution, pending, filteredTotal = 12) => ({
    ...tablePage(execution, filteredTotal),
    summary: {
      total: filteredTotal,
      outcomes: { passed: filteredTotal },
      scoring: { pending },
    },
  });
  // The header and the calls table as the run page wires them: the table
  // feeds the header only while its counts are the whole run's.
  const useRunPage = ({ filters }) => {
    const query = { ...listQuery(filters), unit: "scenario" };
    return {
      header: useRunDetail("rt1", "ex-new", {
        callsShown: countsWholeRun(query),
      }),
      table: useRunCalls("ex-new", { ...query, keepPrevious: true }),
    };
  };
  const isHeaderRead = ([, config]) => config.params.page_size === 1;
  const headerQuery = (queryClient) =>
    queryClient.getQueryCache().find({ queryKey: runSummaryKey("ex-new") });
  // The calls still to grade, as the header holds them.
  const headerPending = (queryClient) =>
    queryClient.getQueryData(runSummaryKey("ex-new")).summary.scoring.pending;

  it("counts the whole run with no search and no filter but the scenario chips", () => {
    expect(countsWholeRun(null)).toBe(true);
    expect(countsWholeRun(listQuery())).toBe(true);
    expect(countsWholeRun(listQuery({ scenario_result: ["flaky"] }))).toBe(
      true,
    );
    expect(countsWholeRun(listQuery({ status: ["failed"] }))).toBe(false);
    expect(
      countsWholeRun(
        listQuery({ scenario_result: ["flaky"], goal: ["Refunds"] }),
      ),
    ).toBe(false);
    expect(countsWholeRun({ ...listQuery(), search: "refund" })).toBe(false);
  });

  it("keeps the whole run's grading pending while a filtered page has none left", async () => {
    const { queryClient, wrapper } = setup();
    let runPending = 2;
    axios.get.mockImplementation((url, { params }) =>
      Promise.resolve({
        data:
          params.page_size === 1 || params.filters === "{}"
            ? scoredPage(wholeRun(), runPending)
            : scoredPage(wholeRun(), 0, 3),
      }),
    );
    const { result, rerender } = renderHook(useRunPage, {
      wrapper,
      initialProps: { filters: {} },
    });
    await waitFor(() =>
      expect(result.current.header.identity?.scoringPending).toBe(true),
    );
    // Sent later than the page above, so its answer is the newer one.
    await act(() => tick(5));

    rerender({ filters: { status: ["failed"] } });
    await waitFor(() => expect(result.current.table.summary?.total).toBe(3));
    await act(() => tick(20));
    expect(result.current.header.identity.scoringPending).toBe(true);
    // The header reads the run itself while it grades …
    const query = headerQuery(queryClient);
    expect(query.options.refetchInterval(query)).toBe(5000);

    // … and sees grading finish over the whole run.
    runPending = 0;
    await act(() =>
      queryClient.invalidateQueries({ queryKey: runSummaryKey("ex-new") }),
    );
    await waitFor(() =>
      expect(result.current.header.identity.scoringPending).toBe(false),
    );
    expect(callsRequests().some(isHeaderRead)).toBe(true);
  });

  it("doesn't take a filtered page kept on screen for the whole run's", async () => {
    const { queryClient, wrapper } = setup();
    axios.get.mockImplementation((url, { params }) =>
      params.page_size === 1
        ? Promise.resolve({ data: scoredPage(wholeRun(), 2) })
        : params.filters === "{}"
          ? new Promise(() => {})
          : Promise.resolve({ data: scoredPage(wholeRun(), 0, 3) }),
    );
    const { result, rerender } = renderHook(useRunPage, {
      wrapper,
      initialProps: { filters: { status: ["failed"] } },
    });
    await waitFor(() =>
      expect(result.current.header.identity?.scoringPending).toBe(true),
    );
    await waitFor(() => expect(result.current.table.summary?.total).toBe(3));
    // The filtered page is read again, later than the header.
    await act(() => tick(5));
    await act(() =>
      queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", "ex-new", 1],
      }),
    );

    // Cleared: the filtered page stays on screen while the whole run's loads.
    rerender({ filters: {} });
    await act(() => tick(20));
    expect(result.current.table.summary.total).toBe(3);
    expect(result.current.header.identity.scoringPending).toBe(true);
  });

  it("reads the run again when a filtered page sees it grading", async () => {
    const { queryClient, wrapper } = setup();
    // Between the two pages, another session started grading the run again.
    axios.get.mockImplementation((url, { params }) =>
      Promise.resolve({
        data:
          params.page_size === 1
            ? scoredPage(wholeRun("evaluating"), 5)
            : params.filters === "{}"
              ? scoredPage(wholeRun(), 0)
              : scoredPage(wholeRun("evaluating"), 0, 3),
      }),
    );
    const { result, rerender } = renderHook(useRunPage, {
      wrapper,
      initialProps: { filters: {} },
    });
    await waitFor(() =>
      expect(result.current.header.identity?.executionStatus).toBe("completed"),
    );
    await act(() => tick(5));

    rerender({ filters: { status: ["failed"] } });
    await waitFor(() =>
      expect(result.current.header.identity.executionStatus).toBe("evaluating"),
    );
    expect(callsRequests().some(isHeaderRead)).toBe(true);
    // The header's own count, never the filtered page's.
    expect(headerPending(queryClient)).toBe(5);
    const query = headerQuery(queryClient);
    expect(query.options.refetchInterval(query)).toBe(5000);
  });

  it("reads the run again when a filtered page sees calls still scoring", async () => {
    const { queryClient, wrapper } = setup();
    // Between the two pages, an eval was added: one filtered call is grading.
    axios.get.mockImplementation((url, { params }) =>
      Promise.resolve({
        data:
          params.page_size === 1
            ? scoredPage(wholeRun(), 4)
            : params.filters === "{}"
              ? scoredPage(wholeRun(), 0)
              : scoredPage(wholeRun(), 1, 3),
      }),
    );
    const { result, rerender } = renderHook(useRunPage, {
      wrapper,
      initialProps: { filters: {} },
    });
    await waitFor(() =>
      expect(result.current.header.identity?.scoringPending).toBe(false),
    );
    await act(() => tick(5));

    rerender({ filters: { status: ["failed"] } });
    await waitFor(() =>
      expect(result.current.header.identity.scoringPending).toBe(true),
    );
    expect(callsRequests().some(isHeaderRead)).toBe(true);
    expect(headerPending(queryClient)).toBe(4);
  });

  it("keeps the table as the header's source under a scenario result chip", async () => {
    const { queryClient, wrapper } = setup();
    let runPending = 2;
    // The server counts scoring before it applies the result filter.
    axios.get.mockImplementation(() =>
      Promise.resolve({ data: scoredPage(wholeRun(), runPending, 3) }),
    );
    const { result } = renderHook(useRunPage, {
      wrapper,
      initialProps: { filters: { scenario_result: ["failed"] } },
    });
    await waitFor(() =>
      expect(result.current.header.identity?.scoringPending).toBe(true),
    );

    // The table's next poll.
    runPending = 0;
    await act(() => tick(5));
    await act(() =>
      queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", "ex-new", 1],
      }),
    );
    await waitFor(() =>
      expect(result.current.header.identity.scoringPending).toBe(false),
    );
    // One read of the run, the table's.
    expect(callsRequests().some(isHeaderRead)).toBe(false);
    expect(JSON.parse(callsRequests()[0][1].params.filters)).toEqual({
      result: ["failed"],
    });
  });
});

describe("useCallTraces", () => {
  beforeEach(() => {
    axios.get.mockReset();
  });

  it("reads one call's traces of the run and maps the rows", async () => {
    axios.get.mockResolvedValue({
      data: {
        project_id: "hidden-project",
        traces: [
          {
            trace_id: "trace-1",
            name: "book_ride",
            start_time: "2026-10-14T11:08:13Z",
            status: "OK",
            latency_ms: 1830,
            call_execution_id: "call-1",
          },
        ],
      },
    });

    const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() =>
      expect(result.current.projectId).toBe("hidden-project"),
    );
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runResultsV3.traces("exec-1"),
      {
        params: { call_execution_id: "call-1" },
        signal: expect.any(AbortSignal),
      },
    );
    expect(result.current.traces).toEqual([
      {
        traceId: "trace-1",
        name: "book_ride",
        startTime: "2026-10-14T11:08:13Z",
        status: "OK",
        latencyMs: 1830,
      },
    ]);
    expect(result.current.isError).toBe(false);
  });

  it("answers no project and no rows when the run has nothing to read", async () => {
    axios.get.mockResolvedValue({ data: { project_id: null, traces: [] } });

    const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    expect(result.current.projectId).toBeNull();
    expect(result.current.traces).toEqual([]);
  });

  it("reads again for the next call of the run rather than showing the last call's traces", async () => {
    axios.get.mockImplementation((_url, { params }) =>
      Promise.resolve({
        data: {
          project_id: "hidden-project",
          traces: [
            {
              trace_id: `trace-of-${params.call_execution_id}`,
              name: "turn",
            },
          ],
        },
      }),
    );

    const { result, rerender } = renderHook(
      ({ callId }) => useCallTraces("exec-1", callId),
      { wrapper: makeWrapper(), initialProps: { callId: "call-a" } },
    );
    await waitFor(() =>
      expect(result.current.traces.map((t) => t.traceId)).toEqual([
        "trace-of-call-a",
      ]),
    );

    rerender({ callId: "call-b" });

    await waitFor(() =>
      expect(result.current.traces.map((t) => t.traceId)).toEqual([
        "trace-of-call-b",
      ]),
    );
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenLastCalledWith(
      endpoints.runResultsV3.traces("exec-1"),
      {
        params: { call_execution_id: "call-b" },
        signal: expect.any(AbortSignal),
      },
    );
  });

  describe("reading again", () => {
    const unavailable = { statusCode: 503, result: "Service unavailable" };
    const rowsOf = (...traceIds) => ({
      data: {
        project_id: "hidden-project",
        traces: traceIds.map((id) => ({ trace_id: id, name: "book_ride" })),
      },
    });
    const traceIdsOf = (result) =>
      result.current.traces.map((trace) => trace.traceId);

    it("reads the same call again from refetch after a failed read, and shows its rows", async () => {
      const request = [
        endpoints.runResultsV3.traces("exec-1"),
        {
          params: { call_execution_id: "call-1" },
          signal: expect.any(AbortSignal),
        },
      ];
      let answerRetry;
      axios.get.mockRejectedValueOnce(unavailable).mockReturnValueOnce(
        new Promise((resolve) => {
          answerRetry = () => resolve(rowsOf("trace-1"));
        }),
      );
      const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
        wrapper: makeWrapper(),
      });
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.traces).toEqual([]);

      act(() => {
        result.current.refetch();
      });
      // In flight with no rows, after a failure: the Traces panel draws this as loading, not as an empty result.
      await waitFor(() => expect(result.current.isFetching).toBe(true));
      expect(result.current.traces).toEqual([]);
      expect(result.current.isLoading || result.current.isError).toBe(true);

      await act(async () => answerRetry());
      await waitFor(() => expect(traceIdsOf(result)).toEqual(["trace-1"]));
      expect(result.current.isError).toBe(false);
      expect(result.current.projectId).toBe("hidden-project");
      expect(axios.get.mock.calls).toEqual([request, request]);
    });

    it("is loading only until the call has a result, and keeps that result while it reads again", async () => {
      let answerSecond;
      axios.get
        .mockResolvedValueOnce(rowsOf("trace-first"))
        .mockReturnValueOnce(
          new Promise((resolve) => {
            answerSecond = () => resolve(rowsOf("trace-second"));
          }),
        );
      const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
        wrapper: makeWrapper(),
      });
      expect(result.current.isLoading).toBe(true);
      expect(result.current.isFetching).toBe(true);

      await waitFor(() => expect(result.current.isFetching).toBe(false));
      expect(result.current.isLoading).toBe(false);
      expect(traceIdsOf(result)).toEqual(["trace-first"]);

      act(() => {
        result.current.refetch();
      });
      await waitFor(() => expect(result.current.isFetching).toBe(true));
      expect(result.current.isLoading).toBe(false);
      expect(traceIdsOf(result)).toEqual(["trace-first"]);

      await act(async () => answerSecond());
      await waitFor(() => expect(traceIdsOf(result)).toEqual(["trace-second"]));
      expect(result.current.isFetching).toBe(false);
      expect(result.current.isLoading).toBe(false);
    });

    it("keeps the rows it has when a read again fails, and marks the failure handled so no duplicate toast fires", async () => {
      // Stands in for the app's QueryCache handler, which skips toasting a failed read when the query's
      // meta.errorHandled says its caller reports the failure inline.
      const onError = vi.fn();
      const client = new QueryClient({
        queryCache: new QueryCache({ onError }),
        defaultOptions: { queries: { retry: false } },
      });
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };
      axios.get
        .mockResolvedValueOnce(rowsOf("trace-1"))
        .mockRejectedValueOnce(unavailable);
      const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
        wrapper: Wrapper,
      });
      await waitFor(() => expect(traceIdsOf(result)).toEqual(["trace-1"]));
      expect(onError).not.toHaveBeenCalled();

      await act(async () => {
        await result.current.refetch();
      });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(traceIdsOf(result)).toEqual(["trace-1"]);
      expect(onError).toHaveBeenCalledTimes(1);
      const [error, query] = onError.mock.calls[0];
      expect(error).toBe(unavailable);
      expect(query.meta?.errorHandled).toBe(true);
    });

    it("reports isLoading=true when the first read is paused offline", () => {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false, networkMode: "online" } },
      });
      const originalOnline = navigator.onLine;
      Object.defineProperty(navigator, "onLine", {
        configurable: true,
        value: false,
      });
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };
      try {
        const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
          wrapper: Wrapper,
        });
        expect(result.current.isLoading).toBe(true);
        expect(result.current.traces).toEqual([]);
      } finally {
        Object.defineProperty(navigator, "onLine", {
          configurable: true,
          value: originalOnline,
        });
      }
    });
  });

  it("stays idle without a run or a call", () => {
    renderHook(() => useCallTraces(null, "call-1"), { wrapper: makeWrapper() });
    renderHook(() => useCallTraces("exec-1", null), { wrapper: makeWrapper() });

    expect(axios.get).not.toHaveBeenCalled();
  });

  it("keeps the client's default retry on initial load, but suppresses retries for pollRefetch", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: 1, retryDelay: 0 } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    axios.get
      .mockRejectedValueOnce({ statusCode: 503, result: "transient" })
      .mockResolvedValueOnce({
        data: {
          project_id: "hidden-project",
          traces: [{ trace_id: "trace-1", name: null }],
        },
      })
      .mockRejectedValueOnce({ statusCode: 503, result: "poll failed" });

    const { result } = renderHook(() => useCallTraces("exec-1", "call-1"), {
      wrapper: Wrapper,
    });

    await waitFor(() =>
      expect(result.current.traces.map((t) => t.traceId)).toEqual(["trace-1"]),
    );
    expect(axios.get).toHaveBeenCalledTimes(2);

    await act(async () => {
      await result.current.pollRefetch();
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(3);
  });
});

describe("actor turns in a call", () => {
  it("names who spoke on a voice turn, with the role and channel the turn carries", () => {
    const voice = mapCallDetail({
      id: "v",
      transcript: [
        {
          speaker_role: "actor",
          speaker_name: "Rowan",
          actor_id: "friend",
          actor_role: "roommate",
          channel: "audio_mix",
          content: "Two",
        },
        { speaker_role: "user", content: "One" },
      ],
    });
    expect(
      voice.turns.map((t) => [t.role, t.speakerName, t.actorRole, t.channel]),
    ).toEqual([
      ["actor", "Rowan", "roommate", "audio_mix"],
      ["customer", "", "", ""],
    ]);
  });
});

describe("useCallWorkers", () => {
  it("reads a pending record again even when its next read is already past, never turning the poll off", async () => {
    const { readAgainDelay, READ_AGAIN_MIN_MS } = await import("../runDetail");
    const now = Date.parse("2026-11-17T10:00:00Z");
    // Past (a late answer, a client clock ahead of the server's): the shortest positive wait, never 0.
    expect(readAgainDelay("2026-11-17T09:59:30Z", now)).toBe(READ_AGAIN_MIN_MS);
    expect(readAgainDelay("2026-11-17T10:00:35Z", now)).toBe(35000);
    expect(readAgainDelay(null, now)).toBe(false);
    // An unreadable time still reads again, never NaN (which would leave the poll in an unknown state).
    expect(readAgainDelay("not a date", now)).toBe(READ_AGAIN_MIN_MS);
  });

  it.each([
    ["already past", () => new Date(Date.now() - 30_000).toISOString()],
    ["unreadable", () => "not a date"],
  ])(
    "reads a pending record again shortly when its next read is %s",
    async (_label, nextReadAt) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const { useCallWorkers, READ_AGAIN_MIN_MS } = await import(
          "../runDetail"
        );
        axios.get.mockReset();
        axios.get.mockResolvedValue({
          status: 202,
          data: {
            pending: true,
            next_read_at: nextReadAt(),
            participants_declared: true,
          },
        });
        const client = new QueryClient();
        const Wrapper = ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        );
        Wrapper.propTypes = { children: PropTypes.node };
        const { result } = renderHook(() => useCallWorkers("call-late"), {
          wrapper: Wrapper,
        });
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        expect(axios.get).toHaveBeenCalledTimes(1);
        await vi.advanceTimersByTimeAsync(READ_AGAIN_MIN_MS + 100);
        await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("keeps the record shown while a status change re-reads the same call, but never another call's", async () => {
    const { useCallWorkers } = await import("../runDetail");
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const record = { workers: [], events: [], pending: false };
    axios.get.mockReset();
    axios.get.mockResolvedValueOnce({ status: 200, data: record });
    let release;
    axios.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          release = () => resolve({ status: 200, data: record });
        }),
    );
    const { result, rerender } = renderHook(
      ({ id, status }) => useCallWorkers(id, status),
      { wrapper: Wrapper, initialProps: { id: "call-1", status: "ongoing" } },
    );
    await waitFor(() => expect(result.current.data).toEqual(record));
    rerender({ id: "call-1", status: "completed" });
    // Re-reading: the same call's record stays, so the open tab never blanks.
    expect(result.current.data).toEqual(record);
    rerender({ id: "call-2", status: "completed" });
    expect(result.current.data).toBeUndefined();
    release?.();
  });

  it.each([
    ["passed", "queued"],
    ["failed", "in_progress"],
    ["cancelled", "queued"],
  ])(
    "never shows the previous attempt's record when the same call is rerun (%s to %s)",
    async (ended, rerun) => {
      const { useCallWorkers } = await import("../runDetail");
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };
      const record = {
        workers: [{ id: "refund" }],
        events: [],
        pending: false,
      };
      axios.get.mockReset();
      axios.get.mockResolvedValueOnce({ status: 200, data: record });
      let release;
      axios.get.mockImplementation(
        () =>
          new Promise((resolve) => {
            release = () => resolve({ status: 204, data: "" });
          }),
      );
      const { result, rerender } = renderHook(
        ({ status }) => useCallWorkers("call-1", status),
        { wrapper: Wrapper, initialProps: { status: ended } },
      );
      await waitFor(() => expect(result.current.data).toEqual(record));
      // An in-place rerun keeps the call id and has no attempt id: the new attempt's read is pending.
      rerender({ status: rerun });
      expect(result.current.data).toBeUndefined();
      release?.();
      await waitFor(() => expect(result.current.data).toBeNull());
    },
  );

  it("reads an empty answer (204) as no worker record, not a failure", async () => {
    const { useCallWorkers } = await import("../runDetail");
    axios.get.mockResolvedValueOnce({ status: 204, data: "" });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useCallWorkers("call-1"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBe(null);
  });

  it("shows Participants once a call has a record or while a multi-agent call's is collected, and not when it has none", async () => {
    const { useHasWorkers } = await import("../runDetail");
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const has = async (id, response) => {
      axios.get.mockReset();
      axios.get.mockResolvedValue(response);
      const { result } = renderHook(() => useHasWorkers(id), {
        wrapper: Wrapper,
      });
      await waitFor(() => expect(result.current).not.toBeUndefined());
      return result.current;
    };
    expect(
      await has("with-record", {
        status: 200,
        data: { workers: [], events: [], pending: false },
      }),
    ).toBe(true);
    expect(
      await has("still-coming", {
        status: 202,
        data: {
          pending: true,
          next_read_at: "2026-11-17T10:00:35+00:00",
          participants_declared: true,
        },
      }),
    ).toBe(true);
    // A single-agent call is read after it ends too: no tab appears for the wait and vanishes after it.
    expect(
      await has("single-agent", {
        status: 202,
        data: {
          pending: true,
          next_read_at: "2026-11-17T10:00:35+00:00",
          participants_declared: false,
        },
      }),
    ).toBe(false);
    expect(await has("none", { status: 204, data: "" })).toBe(false);
  });

  it("doesn't know whether a call has workers while unread, and shows the tab when the read fails", async () => {
    const { useHasWorkers } = await import("../runDetail");
    const client = new QueryClient();
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    axios.get.mockReset();
    axios.get.mockRejectedValue(new Error("forbidden"));
    const { result } = renderHook(() => useHasWorkers("call-unread"), {
      wrapper: Wrapper,
    });
    expect(result.current).toBeUndefined();
    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    await waitFor(() =>
      expect(
        client.getQueryState([
          "simulation-call-workers-v3",
          "call-unread",
          null,
          null,
        ]),
      ).toMatchObject({ status: "error" }),
    );
    // The panel says it couldn't load; a hidden tab would read as a call with no other agents.
    await waitFor(() => expect(result.current).toBe(true));
  });

  it("reads a call's record again once the call ends while open", async () => {
    const { useHasWorkers } = await import("../runDetail");
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    axios.get.mockReset();
    axios.get
      .mockResolvedValueOnce({ status: 204, data: "" })
      .mockResolvedValue({
        status: 200,
        data: { workers: [], events: [], pending: false },
      });
    const { result, rerender } = renderHook(
      ({ status }) => useHasWorkers("call-ending", status),
      { wrapper: Wrapper, initialProps: { status: "ongoing" } },
    );
    await waitFor(() => expect(result.current).toBe(false));
    rerender({ status: "completed" });
    await waitFor(() => expect(result.current).toBe(true));
  });

  it("stops checking for a record once a check fails, and leaves the failure to the panel", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { useCallWorkers } = await import("../runDetail");
      const soon = new Date(Date.now() + 35_000).toISOString();
      axios.get.mockReset();
      axios.get
        .mockResolvedValueOnce({
          status: 202,
          data: { pending: true, next_read_at: soon },
        })
        .mockRejectedValue(new Error("forbidden"));
      const client = new QueryClient();
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };
      const { result } = renderHook(() => useCallWorkers("call-failing"), {
        wrapper: Wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      await vi.advanceTimersByTimeAsync(35_000);
      await waitFor(() => expect(result.current.isError).toBe(true));
      await vi.advanceTimersByTimeAsync(10 * 60_000);
      expect(axios.get).toHaveBeenCalledTimes(2);
      expect(
        client.getQueryCache().find({
          queryKey: ["simulation-call-workers-v3", "call-failing", null, null],
        }).meta.errorHandled,
      ).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads again once at the time the API says, and stops once nothing is due", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { useCallWorkers, COLLECTING_WORKERS } = await import(
        "../runDetail"
      );
      const record = { workers: [], events: [], pending: false };
      const at = (seconds) =>
        new Date(Date.now() + seconds * 1000).toISOString();
      axios.get.mockReset();
      axios.get
        .mockResolvedValueOnce({
          status: 202,
          data: {
            pending: true,
            next_read_at: at(35),
            participants_declared: true,
          },
        })
        .mockResolvedValueOnce({
          status: 200,
          data: { ...record, pending: true, next_read_at: at(635) },
        })
        .mockResolvedValue({ status: 200, data: record });
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const Wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      Wrapper.propTypes = { children: PropTypes.node };
      const { result } = renderHook(() => useCallWorkers("call-2"), {
        wrapper: Wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toBe(COLLECTING_WORKERS);
      // Nothing is read before the time the API gave.
      await vi.advanceTimersByTimeAsync(30_000);
      expect(axios.get).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(5_000);
      await waitFor(() => expect(result.current.data.workers).toEqual([]));
      await vi.advanceTimersByTimeAsync(600_000);
      await waitFor(() => expect(result.current.data).toEqual(record));
      await vi.advanceTimersByTimeAsync(60 * 60_000);
      expect(axios.get).toHaveBeenCalledTimes(3);
      expect(axios.get).toHaveBeenCalledWith(
        "/simulate/v3/call-executions/call-2/workers/",
        { signal: expect.any(AbortSignal) },
      );
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("useTrialRoutes", () => {
  const wrapper = () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    return Wrapper;
  };

  it("reads one scenario's trials lined up, with tool calls only when asked", async () => {
    const { useTrialRoutes } = await import("../runDetail");
    const routes = { trials: [], columns: [], split: null, same_route: true };
    axios.get.mockReset().mockResolvedValue({ status: 200, data: routes });
    const { result } = renderHook(
      () => useTrialRoutes("ex1", "refund-inside-window", true),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.data).toEqual(routes));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/v3/test-executions/ex1/trial-routes/?scenario_key=refund-inside-window&tool_calls=true",
      { signal: expect.any(AbortSignal) },
    );
  });

  it("keeps the last lining-up on screen while tool-call columns load", async () => {
    const { useTrialRoutes } = await import("../runDetail");
    const first = { trials: [], columns: [], split: null, same_route: true };
    let release;
    axios.get
      .mockReset()
      .mockResolvedValueOnce({ status: 200, data: first })
      .mockReturnValueOnce(new Promise((resolve) => (release = resolve)));
    const { result, rerender } = renderHook(
      ({ tools }) => useTrialRoutes("ex1", "s", tools),
      { wrapper: wrapper(), initialProps: { tools: false } },
    );
    await waitFor(() => expect(result.current.data).toEqual(first));
    rerender({ tools: true });
    expect(result.current.data).toEqual(first);
    release({ status: 200, data: { ...first, tool_calls: true } });
    await waitFor(() => expect(result.current.data.tool_calls).toBe(true));
  });

  it("asks the server to put two trials side by side", async () => {
    const { useTrialRoutes } = await import("../runDetail");
    const routes = {
      trials: [],
      columns: [],
      split: null,
      same_route: true,
      comparison: { trials: [3, 1], rows: [] },
    };
    axios.get.mockReset().mockResolvedValue({ status: 200, data: routes });
    const { result } = renderHook(
      () => useTrialRoutes("ex1", "s", true, [3, 1]),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.data).toEqual(routes));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/v3/test-executions/ex1/trial-routes/?scenario_key=s&tool_calls=true&compare=3%2C1",
      { signal: expect.any(AbortSignal) },
    );
  });

  it("reads nothing without a run or a scenario", async () => {
    const { useTrialRoutes } = await import("../runDetail");
    axios.get.mockReset();
    renderHook(() => useTrialRoutes("ex1", null, false), {
      wrapper: wrapper(),
    });
    renderHook(() => useTrialRoutes(null, "s", false), { wrapper: wrapper() });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("marks cancelling executions with cleanup_failed stop as non-live cancelled while keeping cleanup_failed runState", async () => {
    axios.get.mockReset().mockResolvedValueOnce({
      data: {
        execution: {
          id: "ex-cleanup-failed",
          ordinal: 1,
          status: "cancelling",
          stop: {
            status: "cleanup_failed",
            kind: "sandbox",
            requested_at: "2026-12-05T02:02:00Z",
            confirmed_at: "2026-12-05T02:12:00Z",
            confirmed_by: "cleanup_failed",
            cleanup_grace_minutes: 10,
          },
        },
      },
    });
    const { result } = renderHook(
      () => useRunDetail("rt1", "ex-cleanup-failed"),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.identity).not.toBeNull());
    expect(result.current.identity.status).toBe("cancelled");
    expect(result.current.identity.runState).toBe("cleanup_failed");
  });
});

describe("CUA audit safety nets in runDetail", () => {
  it("hides Stop and avoids Queued when execution is pending but every call has ended", async () => {
    axios.get.mockResolvedValue({
      status: 200,
      data: {
        execution: {
          id: "ex-stuck-queued",
          status: "pending",
          agent_type: "text",
          summary: {
            total: 2,
            outcomes: { passed: 1, failed: 1, queued: 0, in_progress: 0 },
          },
        },
        summary: { scoring: { pending: 0 } },
        results: [],
      },
    });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const w = ({ children }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useRunDetail("rt-1", "ex-stuck-queued"),
      { wrapper: w },
    );
    await waitFor(() => expect(result.current.identity).not.toBeNull());
    expect(result.current.identity.stoppable).toBe(false);
    expect(result.current.identity.runState).toBe("finished");
    expect(result.current.identity.status).toBe("passed");
  });

  it("prefers duration_seconds over duration in mapCallDetail", () => {
    const mapped = mapCallDetail({
      id: "call-1",
      duration: 0,
      duration_seconds: 69,
      chat_messages: [],
    });
    expect(mapped.durationS).toBe(69);
  });

  it("keeps a pending run waiting for capacity stoppable and maps capacityQueue", async () => {
    axios.get.mockResolvedValue({
      status: 200,
      data: {
        execution: {
          id: "ex-waiting-capacity",
          status: "pending",
          agent_type: "text",
          capacity_queue: {
            state: "waiting_for_capacity",
            position: 3,
            reason: "platform_capacity",
          },
          summary: {
            total: 2,
            outcomes: { passed: 2, failed: 0, queued: 0, in_progress: 0 },
          },
        },
        summary: { scoring: { pending: 0 } },
        results: [],
      },
    });
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const w = ({ children }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useRunDetail("rt-1", "ex-waiting-capacity"),
      { wrapper: w },
    );
    await waitFor(() => expect(result.current.identity).not.toBeNull());
    expect(result.current.identity.runState).toBe("waiting_for_capacity");
    expect(result.current.identity.stoppable).toBe(true);
    expect(result.current.identity.capacityQueue).toEqual({
      state: "waiting_for_capacity",
      position: 3,
      reason: "platform_capacity",
    });
  });

  it("maps ttfw_ms, media_connected_offset_ms, and provider_end_reason in mapCallDetail", () => {
    const mapped = mapCallDetail({
      id: "call-retell",
      ttfw_ms: 1500,
      media_connected_offset_ms: 12_000,
      provider_end_reason: "inactivity",
      transcript: [],
    });
    expect(mapped.stats.ttfwMs).toBe(1500);
    expect(mapped.mediaConnectedOffsetMs).toBe(12_000);
    expect(mapped.providerEndReason).toBe("inactivity");
  });
});

describe("chat call detail tool-call isolation, words, and traces", () => {
  it("counts only conversation text in stats.words", () => {
    const mapped = mapCallDetail({
      id: "chat-words-1",
      simulation_call_type: "text",
      transcript: [
        {
          role: "user",
          speaker_role: "user",
          start_time_ms: 0,
          content: [{ role: "user", content: "Check order one" }],
        },
        {
          role: "assistant",
          speaker_role: "assistant",
          start_time_ms: 5000,
          content: [
            {
              role: "assistant",
              kind: "tool_calls",
              content: "lookup_order arguments payload ignored here",
            },
            {
              role: "assistant",
              kind: "tool_call_result",
              content: "status packed extra tool output words",
            },
            {
              role: "assistant",
              kind: "system",
              content: "internal system instruction text",
            },
            { role: "assistant", content: "Order is packed" },
          ],
        },
      ],
      function_calls: [
        {
          name: "lookup_order",
          kind: "agent_call",
          arguments: { order_id: "A-100", notes: "must not count as words" },
          result: { status: "packed", details: "also excluded from words" },
          start_time_ms: 2000,
        },
        {
          name: "approve_refund",
          kind: "world_actor_action",
          actor_id: "manager",
          actor_name: "Pat",
          outcome: "committed",
          arguments: { reason: "excluded world action words" },
          start_time_ms: 3000,
        },
      ],
      tool_call_count: 1,
    });

    expect(mapped.stats.words).toBe(6);
    expect(mapped.stats.toolCalls).toBe(1);
  });

  it("preserves transcript tool calls supplied by the server", () => {
    const rows = callTranscript({
      transcript: [
        {
          id: "u1",
          role: "user",
          speaker_role: "user",
          content: "Where is my parcel?",
          start_time_ms: 0,
        },
        {
          id: "a1",
          role: "assistant",
          speaker_role: "assistant",
          content: "It ships today.",
          start_time_ms: 4000,
          tool_calls: [{ name: "lookup_order", arguments: { id: "A-1" } }],
        },
      ],
      function_calls: [
        {
          id: "fc-1",
          name: "lookup_order",
          kind: "agent_call",
          arguments: { id: "A-1" },
          start_time_ms: 2000,
        },
      ],
    });

    const assistantRow = rows.find((row) => row.id === "a1");
    const toolRows = rows.filter((row) => row.speaker_role === "tool");
    expect(assistantRow.tool_calls).toEqual([{ name: "lookup_order", arguments: { id: "A-1" } }]);
    expect(toolRows).toHaveLength(1);
    expect(rows.map((row) => row.id)).toEqual(["u1", "fc-1", "a1"]);
  });

  it("keeps whether an eval is required or optional, and its pass threshold, on call eval results", () => {
    const mapped = mapCallDetail({
      id: "call-req-1",
      simulation_call_type: "text",
      transcript: [],
      recordings: {},
      evaluations: [
        {
          id: "eval-req",
          name: "task_completion",
          score: 0.65,
          passed: false,
          required: true,
          optional: false,
          pass_threshold: 0.7,
          status: "completed",
          reason: "Below threshold",
        },
        {
          id: "eval-opt",
          name: "tone_quality",
          score: 0.4,
          passed: false,
          required: false,
          optional: true,
          pass_threshold: null,
          status: "completed",
          reason: "Curt reply",
        },
        {
          id: "eval-pending",
          name: "policy_check",
          score: null,
          passed: null,
          required: true,
          status: "pending",
          reason: "",
        },
      ],
      eval_metrics: {
        "eval-req": {
          id: "eval-req",
          name: "task_completion",
          value: 0.65,
          type: "Score",
          reason: "Below threshold",
        },
        "eval-opt": {
          id: "eval-opt",
          name: "tone_quality",
          value: 0.4,
          type: "Score",
          reason: "Curt reply",
        },
        "eval-removed": {
          id: "eval-removed",
          name: "old_eval",
          value: "Failed",
          type: "Pass/Fail",
          removed: true,
        },
      },
    });

    const req = mapped.evalResults.find((entry) => entry.id === "eval-req");
    const opt = mapped.evalResults.find((entry) => entry.id === "eval-opt");
    const pending = mapped.evalResults.find(
      (entry) => entry.id === "eval-pending",
    );
    const removed = mapped.evalResults.find(
      (entry) => entry.id === "eval-removed",
    );

    expect(req).toMatchObject({
      required: true,
      optional: false,
      passThreshold: 0.7,
      passed: false,
    });
    expect(opt).toMatchObject({
      required: false,
      optional: true,
      passThreshold: null,
      passed: false,
    });
    expect(pending).toMatchObject({
      required: true,
      status: "pending",
      passed: null,
    });
    expect(removed.required).toBeUndefined();
    expect(removed.optional).toBeUndefined();
    expect(removed.removed).toBe(true);
  });
});

// The server sends no update for the changes below, so none arrives here
// although the live socket is connected.
describe("a run's reads while the live socket is connected", () => {
  const RUN = "0d4c7a9e-1b2f-4c3d-8e5f-6a7b8c9d0e1f";
  const metric = {
    average: null,
    p50: null,
    p75: null,
    p90: null,
    p95: null,
    p99: null,
    measured: 0,
    total: 0,
  };
  const outcomes = {
    queued: 0,
    in_progress: 0,
    passed: 0,
    failed: 0,
    error: 0,
    cancelled: 0,
    inconclusive: 0,
    no_score: 0,
  };
  const summary = {
    total: 0,
    outcomes,
    measured: 0,
    pass_rate: null,
    duration: metric,
    latency: metric,
    tokens: { ...metric, total_value: null },
    cost_cents: { ...metric, total_value: null },
  };
  // An Epoch's check run as GET /simulate/v3/test-executions/{id}/calls/ answers
  // it (simulate/views/run_results_v3.py RunCallsV3ResponseSerializer).
  const checkRun = (status) => ({
    execution: {
      id: RUN,
      run_test_id: "1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f20",
      name: "Support",
      status,
      started_at: "2026-12-20T10:00:00Z",
      completed_at: status === "failed" ? "2026-12-20T10:05:00Z" : null,
      ordinal: null,
      agent_version: "v3",
      environment_version: null,
      suite_version: null,
      pinned_agent_version: null,
      agent_differs: false,
      capability_snapshot: null,
      readiness_selection: null,
      split: null,
      locked_version: null,
      agent_type: "text",
      selected_scenario_keys: [],
      trials: 1,
      connected_calls: 0,
      seed: "42",
      resume: {
        resumable: false,
        finished: null,
        unfinished: null,
        history: [],
      },
      summary,
      fix_run: {
        id: "2f6e9c1a-3d4b-4e5f-8a71-8c9d0e1f2a3b",
        label: "c2-target",
        source_execution_id: "3a7f0d2b-4e5c-4f60-9b82-9d0e1f2a3b4c",
      },
      must_pass_failed: [],
      stop: null,
      status_reason: status === "failed" ? "platform_error" : null,
      build_notice: null,
      regrade_available: null,
      cost: null,
      capacity_queue: null,
      scenarios_total: 0,
      scenarios_passed: 0,
      scenarios_flaky: 0,
      scenarios_failed: 0,
      scenarios_running: 0,
      scenarios_not_scored: 0,
      scenario_pass_rate: null,
    },
    summary: {
      ...summary,
      scoring: {
        not_applicable: 0,
        pending: 0,
        succeeded: 0,
        failed: 0,
        timed_out: 0,
      },
      live_web_metrics: null,
      has_step_trajectories: false,
    },
    rows: "calls",
    count: 0,
    page: 1,
    page_size: 100,
    total_pages: 1,
    results: [],
    groups: [],
    facets: {
      goal: [],
      sub_goal: [],
      actor: [],
      status: [],
      persona: [],
      age: [],
      attack: [],
      task: [],
    },
    level_labels: {},
    status_counts: outcomes,
    evaluation_columns: [],
  });

  const wait = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
  let client;
  let socket;
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  wrapper.propTypes = { children: PropTypes.node };

  beforeEach(() => {
    vi.useFakeTimers();
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    axios.get.mockReset();
    socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
  });
  afterEach(() => {
    socket.mockRestore();
    vi.useRealTimers();
  });

  it.each([
    ["header", () => useRunDetail("rt1", RUN)],
    ["calls table", () => useRunCalls(RUN)],
  ])("shows in the %s that an Epoch's check run failed", async (_, read) => {
    axios.get
      .mockResolvedValueOnce({ data: checkRun("running") })
      .mockResolvedValue({ data: checkRun("failed") });
    const { unmount } = renderHook(read, { wrapper });
    const statuses = () =>
      client
        .getQueriesData({ queryKey: ["simulation-run-results-v3", RUN] })
        .map(([, data]) => data?.execution?.status);
    await wait(100);
    expect(statuses()).toContain("running");

    await wait(5000);
    expect([...new Set(statuses())]).toEqual(["failed"]);
    await wait(30_000);
    expect(axios.get).toHaveBeenCalledTimes(2);
    unmount();
  });

  it("reads an open call again while it runs or is scored", async () => {
    axios.get.mockResolvedValue({
      data: { ...callDetailPayload(), status: "ongoing" },
    });
    const { unmount } = renderHook(() => useCallExecutionV3Detail("call-1"), {
      wrapper,
    });
    await wait(100);
    const queryKey = ["simulation-call-detail-v3", "call-1"];
    const query = client.getQueryCache().find({ queryKey });
    expect(query.options.refetchInterval(query)).toBe(5000);

    client.setQueryData(queryKey, {
      ...callDetailPayload(),
      status: "completed",
      csat_status: "pending",
    });
    expect(query.options.refetchInterval(query)).toBe(5000);

    client.setQueryData(queryKey, {
      ...callDetailPayload(),
      status: "completed",
      csat_status: "failed",
      scoring_status: "succeeded",
    });
    expect(query.options.refetchInterval(query)).toBe(false);
    unmount();
  });

  it("stops saying workers are being collected once a late read finds none", async () => {
    const { COLLECTING_WORKERS, useCallWorkers } = await import("../runDetail");
    // CallWorkersPendingSerializer, then an empty 204.
    axios.get
      .mockResolvedValueOnce({
        status: 202,
        data: {
          pending: true,
          next_read_at: new Date(Date.now() + 30_000).toISOString(),
          participants_declared: true,
        },
      })
      .mockResolvedValue({ status: 204, data: "" });
    const { result, unmount } = renderHook(() => useCallWorkers("call-1"), {
      wrapper,
    });
    await wait(100);
    expect(result.current.data).toBe(COLLECTING_WORKERS);

    await wait(30_000);
    expect(result.current.data).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(2);
    unmount();
  });
});
