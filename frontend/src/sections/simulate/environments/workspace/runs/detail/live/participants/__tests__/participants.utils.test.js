import { describe, expect, it } from "vitest";

import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import {
  LIVE_PARTICIPANT_ROLE,
  LIVE_PARTICIPANT_STATE,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
} from "../participants.constants";
import {
  buildLiveSequenceModel,
  deriveLiveParticipantsModel,
  extractTurnHandoff,
  findTurnIndexForSequenceStep,
  formatChannelLabel,
  getParticipantInitials,
  turnMatchesParticipant,
} from "../participants.utils";

const MULTI_AGENT_TURNS = [
  {
    scenario_key: "order-escalation__t1",
    turn: 0,
    role: LIVE_TURN_ROLE.CALLER,
    participant: "Margaret Whitaker",
    start_ms: 0,
    end_ms: 3200,
    text: "Order 1042 is delayed and I need expedited shipping.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: null,
  },
  {
    scenario_key: "order-escalation__t1",
    turn: 1,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    start_ms: 4000,
    end_ms: 8200,
    text: "Looping in Escalations and Shipping specialist now.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_1",
        name: "lookup_order",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 110,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"status":"delayed"}',
      },
    ],
    handoff: {
      from: "Front desk",
      to: "Escalations",
      reason: "Delay waiver approval",
    },
  },
  {
    scenario_key: "order-escalation__t1",
    turn: 2,
    role: LIVE_TURN_ROLE.WORKER,
    participant: "Escalations",
    start_ms: 8600,
    end_ms: 14000,
    text: "Approved expedited shipping waiver.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_2",
        name: "approve_waiver",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 95,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"approved":true}',
      },
    ],
    handoff: null,
  },
  {
    scenario_key: "order-escalation__t1",
    turn: 3,
    role: LIVE_TURN_ROLE.WORKER,
    participant: "Shipping specialist",
    start_ms: 14500,
    end_ms: 21000,
    text: "Upgraded to overnight courier.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_3",
        name: "shipment_status",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 55,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"carrier":"overnight"}',
      },
    ],
    handoff: {
      from: "Front desk",
      to: "Shipping specialist",
    },
  },
  {
    scenario_key: "order-escalation__t1",
    turn: 4,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    start_ms: 22000,
    end_ms: 26000,
    text: "Your order has been upgraded to overnight shipping.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: {
      from: "Shipping specialist",
      to: "Front desk",
    },
  },
];

describe("participants.utils", () => {
  it("hides participants strip cleanly for single-agent runs with <= 1 agent participant", () => {
    const singleAgentTurns = [
      MULTI_AGENT_TURNS[0],
      {
        ...MULTI_AGENT_TURNS[1],
        handoff: null,
      },
    ];

    const model = deriveLiveParticipantsModel({
      run: { agent: { type_stage: "chat", multi_agent: false } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: { turns: singleAgentTurns, final: false },
      isLive: true,
    });

    expect(model.shouldShow).toBe(false);
    expect(model.agentParticipantCount).toBe(1);
    expect(model.workers).toEqual([]);
    expect(model.handoffs).toEqual([]);
    expect(
      buildLiveSequenceModel({
        run: { agent: { type_stage: "chat", multi_agent: false } },
        evidence: { turns: singleAgentTurns, final: false },
        isLive: true,
      }),
    ).toBeNull();
  });

  it("derives ordered coordinator, distinct workers, active live states, and counts", () => {
    const liveModel = deriveLiveParticipantsModel({
      run: { agent: { type_stage: "call", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: { turns: MULTI_AGENT_TURNS.slice(0, 3), final: false },
      isLive: true,
    });

    expect(liveModel.shouldShow).toBe(true);
    expect(liveModel.nodes.map((node) => node.name)).toEqual([
      "Margaret Whitaker",
      "Front desk",
      "Escalations",
    ]);
    expect(liveModel.nodes.map((node) => node.role)).toEqual([
      LIVE_PARTICIPANT_ROLE.CALLER,
      LIVE_PARTICIPANT_ROLE.COORDINATOR,
      LIVE_PARTICIPANT_ROLE.WORKER,
    ]);
    expect(liveModel.workers[0].isActive).toBe(true);
    expect(liveModel.workers[0].state).toBe(LIVE_PARTICIPANT_STATE.WORKING);
    expect(liveModel.workers[0].turnCount).toBe(1);
    expect(liveModel.workers[0].handoffCount).toBe(1);

    const settledModel = deriveLiveParticipantsModel({
      run: { agent: { type_stage: "call", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns: MULTI_AGENT_TURNS, final: true },
      isLive: false,
    });

    expect(settledModel.workers.map((worker) => worker.name)).toEqual([
      "Escalations",
      "Shipping specialist",
    ]);
    expect(
      settledModel.workers.every(
        (w) => w.state === LIVE_PARTICIPANT_STATE.DONE,
      ),
    ).toBe(true);
    expect(settledModel.coordinator.state).toBe(LIVE_PARTICIPANT_STATE.IDLE);
    expect(settledModel.handoffs).toHaveLength(3);
    expect(settledModel.handoffs[2].isReturn).toBe(true);
  });

  it("supports multi-channel declared participants even before worker turns arrive", () => {
    const declaredParticipants = [
      {
        id: "coord",
        name: "Front desk",
        role: "coordinator",
        channel: "voice",
      },
      { id: "esc", name: "Escalations", role: "worker", channel: "chat" },
      {
        id: "ship",
        name: "Shipping specialist",
        role: "worker",
        channel: "email",
      },
    ];

    const model = deriveLiveParticipantsModel({
      run: {
        agent: { type_stage: "chat", multi_agent: true },
        participants: declaredParticipants,
      },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: { turns: [], final: false },
      isLive: true,
    });

    expect(model.shouldShow).toBe(true);
    expect(model.hasMultipleChannels).toBe(true);
    expect(model.channels).toEqual(["voice", "chat", "email"]);
    expect(model.workers.map((worker) => worker.name)).toEqual([
      "Escalations",
      "Shipping specialist",
    ]);
    expect(formatChannelLabel("chat_message")).toBe("Chat");
    expect(formatChannelLabel("voice")).toBe("Voice");
    expect(getParticipantInitials("Front desk")).toBe("FD");
  });

  it("adapts live multi-agent turns and worker-to-worker hand-offs into sequenceOf model", () => {
    const seq = buildLiveSequenceModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns: MULTI_AGENT_TURNS, final: true },
      isLive: false,
    });

    expect(seq).not.toBeNull();
    expect(seq.lanes.map((lane) => lane.name)).toEqual([
      "Margaret Whitaker",
      "Front desk",
      "Escalations",
      "Shipping specialist",
    ]);
    expect(seq.steps.some((step) => step.kind === "handoff")).toBe(true);
    expect(
      seq.steps.some(
        (step) => step.kind === "tool" && step.tool === "lookup_order",
      ),
    ).toBe(true);
    expect(
      seq.steps.some(
        (step) => step.kind === "tool" && step.tool === "approve_waiver",
      ),
    ).toBe(true);
    expect(seq.problems).toEqual([]);
  });

  it("suppresses false post-run No reply errors while live and flags worker tool errors accurately", () => {
    const inFlightLiveTurns = [
      MULTI_AGENT_TURNS[0],
      {
        scenario_key: "order-escalation__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Escalations",
        start_ms: 4200,
        end_ms: null,
        text: "",
        truncated: false,
        interrupted: false,
        tool_calls: [
          {
            id: "tc_pending",
            name: "approve_waiver",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
            latency_ms: null,
            args_preview: '{"order_id":"1042"}',
            result_preview: "",
          },
        ],
        handoff: { from: "Front desk", to: "Escalations" },
      },
    ];

    const liveSeq = buildLiveSequenceModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.RUNNING,
      },
      evidence: { turns: inFlightLiveTurns, final: false },
      isLive: true,
    });

    expect(liveSeq).not.toBeNull();
    expect(liveSeq.problems).toEqual([]);

    const errorTurns = [
      MULTI_AGENT_TURNS[0],
      {
        ...inFlightLiveTurns[1],
        end_ms: 7500,
        text: "Waiver failed.",
        tool_calls: [
          {
            id: "tc_err",
            name: "approve_waiver",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 210,
            args_preview: '{"order_id":"1042"}',
            result_preview: '{"error":"denied"}',
          },
        ],
      },
    ];

    const errorSeq = buildLiveSequenceModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.FAILED,
      },
      evidence: { turns: errorTurns, final: true },
      isLive: false,
    });

    expect(errorSeq.problems.length).toBeGreaterThan(0);
    expect(errorSeq.chain.size).toBeGreaterThan(0);
  });

  it("matches turns to participants and maps sequence step locations back to live turns", () => {
    const model = deriveLiveParticipantsModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: { persona_label: "Margaret Whitaker" },
      evidence: { turns: MULTI_AGENT_TURNS, final: true },
      isLive: false,
    });

    const escalationsId = model.workers[0].id;
    expect(
      turnMatchesParticipant(MULTI_AGENT_TURNS[0], escalationsId, model),
    ).toBe(false);
    expect(
      turnMatchesParticipant(MULTI_AGENT_TURNS[1], escalationsId, model),
    ).toBe(true);
    expect(
      turnMatchesParticipant(MULTI_AGENT_TURNS[2], escalationsId, model),
    ).toBe(true);
    expect(extractTurnHandoff(MULTI_AGENT_TURNS[1])).toEqual({
      from: "Front desk",
      to: "Escalations",
      reason: "Delay waiver approval",
    });

    expect(
      findTurnIndexForSequenceStep(MULTI_AGENT_TURNS, { turn: 1, at: 8.6 }),
    ).toBe(2);
    expect(
      findTurnIndexForSequenceStep(MULTI_AGENT_TURNS, { turn: 1, at: null }),
    ).toBe(0);
  });
});
