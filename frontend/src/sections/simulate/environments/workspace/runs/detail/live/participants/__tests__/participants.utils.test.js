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

  it("preserves outstanding worker delegations across caller acknowledgement turns without false missing-answer problems", () => {
    const turns = [
      {
        scenario_key: "ack-during-handoff__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 0,
        end_ms: 2000,
        text: "Can you check why I was charged twice?",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "ack-during-handoff__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 2200,
        end_ms: 4200,
        text: "Let me check with Billing right now.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing" },
      },
      {
        scenario_key: "ack-during-handoff__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 4500,
        end_ms: 5200,
        text: "okay",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "ack-during-handoff__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 5500,
        end_ms: 8200,
        text: "Duplicate charge reversed and $25 credit issued.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "ack-during-handoff__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 8500,
        end_ms: 10500,
        text: "Billing reversed the duplicate charge and issued a $25 credit.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Front desk" },
      },
    ];

    const seq = buildLiveSequenceModel({
      run: { agent: { type_stage: "call", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns, final: true },
      isLive: false,
    });

    expect(seq).not.toBeNull();
    const handoffSteps = seq.steps.filter((step) => step.kind === "handoff");
    expect(handoffSteps).toHaveLength(1);
    expect(handoffSteps[0].from).toBe("coordinator");
    expect(handoffSteps[0].to).toBe("worker:billing");
    expect(handoffSteps[0].bad).toBe(false);
    expect(handoffSteps[0].answer?.kind).toBe("answer");
    expect(handoffSteps[0].answer?.full).toBe(
      "Duplicate charge reversed and $25 credit issued.",
    );
    expect(seq.problems).toEqual([]);
  });

  it("associates sender-side and receiver-side worker-to-worker hand-offs and returns with the true parent worker", () => {
    const senderSideTurns = [
      {
        scenario_key: "w2w-sender__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 0,
        end_ms: 2000,
        text: "Refund my damaged order and rush a replacement.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "w2w-sender__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 2200,
        end_ms: 4000,
        text: "Bringing in Billing first.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing" },
      },
      {
        scenario_key: "w2w-sender__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 4200,
        end_ms: 7000,
        text: "Refund approved; handing off to Shipping for replacement.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Shipping" },
      },
      {
        scenario_key: "w2w-sender__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 7200,
        end_ms: 10000,
        text: "Overnight replacement booked.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "w2w-sender__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 10200,
        end_ms: 11000,
        text: "Returning tracking details to Billing.",
        tool_calls: [],
        handoff: { from: "Shipping", to: "Billing" },
      },
      {
        scenario_key: "w2w-sender__t1",
        turn: 5,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 11200,
        end_ms: 13200,
        text: "Your refund and overnight replacement are both confirmed.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Front desk" },
      },
    ];

    const senderSeq = buildLiveSequenceModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns: senderSideTurns, final: true },
      isLive: false,
    });

    expect(senderSeq).not.toBeNull();
    const senderHandoffs = senderSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(senderHandoffs).toHaveLength(2);
    expect(senderHandoffs[0].from).toBe("coordinator");
    expect(senderHandoffs[0].to).toBe("worker:billing");
    expect(senderHandoffs[1].from).toBe("worker:billing");
    expect(senderHandoffs[1].to).toBe("worker:shipping");
    expect(senderHandoffs[1].parent).toBe(senderHandoffs[0].n);
    expect(senderSeq.problems).toEqual([]);

    const receiverSideTurns = [
      senderSideTurns[0],
      senderSideTurns[1],
      {
        ...senderSideTurns[2],
        handoff: null,
      },
      {
        ...senderSideTurns[3],
        handoff: { from: "Billing", to: "Shipping" },
      },
      {
        scenario_key: "w2w-sender__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 10200,
        end_ms: 11000,
        text: "Logged tracking confirmation from Shipping.",
        tool_calls: [],
        handoff: { from: "Shipping", to: "Billing" },
      },
      senderSideTurns[5],
    ];

    const receiverSeq = buildLiveSequenceModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns: receiverSideTurns, final: true },
      isLive: false,
    });

    expect(receiverSeq).not.toBeNull();
    const receiverHandoffs = receiverSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(receiverHandoffs).toHaveLength(2);
    expect(receiverHandoffs[0].from).toBe("coordinator");
    expect(receiverHandoffs[0].to).toBe("worker:billing");
    expect(receiverHandoffs[1].from).toBe("worker:billing");
    expect(receiverHandoffs[1].to).toBe("worker:shipping");
    expect(receiverHandoffs[1].parent).toBe(receiverHandoffs[0].n);
    expect(receiverSeq.problems).toEqual([]);
  });

  it("keeps distinct Unicode and punctuation-differentiated worker names in separate lanes, hand-offs, and filters", () => {
    const turns = [
      {
        scenario_key: "unicode-punct__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Customer",
        start_ms: 0,
        end_ms: 1500,
        text: "Please check shipping and invoicing across EU regions.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 1600,
        end_ms: 2800,
        text: "Delegating to 配送 first.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "配送" },
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "配送",
        start_ms: 3000,
        end_ms: 4800,
        text: "配送 status verified.",
        tool_calls: [],
        handoff: { from: "配送", to: "請求" },
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "請求",
        start_ms: 5000,
        end_ms: 6800,
        text: "請求 invoice confirmed.",
        tool_calls: [],
        handoff: { from: "請求", to: "Front desk" },
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 7000,
        end_ms: 8200,
        text: "Checking Billing EU and Billing-EU.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing EU" },
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 5,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing EU",
        start_ms: 8400,
        end_ms: 10000,
        text: "Billing EU ledger checked.",
        tool_calls: [],
        handoff: { from: "Billing EU", to: "Billing-EU" },
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 6,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing-EU",
        start_ms: 10200,
        end_ms: 12000,
        text: "Billing-EU tax code verified.",
        tool_calls: [],
        handoff: { from: "Billing-EU", to: "Front desk" },
      },
      {
        scenario_key: "unicode-punct__t1",
        turn: 7,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 12200,
        end_ms: 14000,
        text: "All four teams confirmed your request.",
        tool_calls: [],
        handoff: null,
      },
    ];

    const model = deriveLiveParticipantsModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Customer",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns, final: true },
      isLive: false,
    });

    expect(model.workers.map((worker) => worker.name)).toEqual([
      "配送",
      "請求",
      "Billing EU",
      "Billing-EU",
    ]);
    const workerIds = model.workers.map((worker) => worker.id);
    expect(new Set(workerIds).size).toBe(4);

    const [shippingJp, billingJp, billingEuSpace, billingEuDash] =
      model.workers;
    expect(turnMatchesParticipant(turns[2], shippingJp.id, model)).toBe(true);
    expect(turnMatchesParticipant(turns[3], shippingJp.id, model)).toBe(false);
    expect(turnMatchesParticipant(turns[3], billingJp.id, model)).toBe(true);
    expect(turnMatchesParticipant(turns[1], billingJp.id, model)).toBe(false);
    expect(turnMatchesParticipant(turns[5], billingEuSpace.id, model)).toBe(
      true,
    );
    expect(turnMatchesParticipant(turns[6], billingEuSpace.id, model)).toBe(
      false,
    );
    expect(turnMatchesParticipant(turns[6], billingEuDash.id, model)).toBe(
      true,
    );
    expect(turnMatchesParticipant(turns[4], billingEuDash.id, model)).toBe(
      false,
    );

    const seq = buildLiveSequenceModel({
      run: { agent: { type_stage: "chat", multi_agent: true } },
      trial: {
        persona_label: "Customer",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns, final: true },
      isLive: false,
    });

    expect(seq).not.toBeNull();
    const workerLanes = seq.lanes.filter((lane) => workerIds.includes(lane.id));
    expect(workerLanes).toHaveLength(4);
    const handoffTargets = seq.steps
      .filter((step) => step.kind === "handoff")
      .map((step) => step.to);
    expect(new Set(handoffTargets).size).toBe(4);
    expect(seq.problems).toEqual([]);
  });

  it("maps sender-side worker delegations back to the sender turn instead of the receiver answer turn", () => {
    const turns = [
      {
        scenario_key: "sender-jump__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 0,
        end_ms: 2000,
        text: "Refund my damaged order and rush a replacement.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "sender-jump__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 2200,
        end_ms: 4000,
        text: "Bringing in Billing first.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing" },
      },
      {
        scenario_key: "sender-jump__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 4200,
        end_ms: 7000,
        text: "Refund approved; handing off to Shipping for replacement.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Shipping" },
      },
      {
        scenario_key: "sender-jump__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 7200,
        end_ms: 10000,
        text: "Overnight replacement booked.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "sender-jump__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 10500,
        end_ms: 12500,
        text: "Both refund and replacement are confirmed.",
        tool_calls: [],
        handoff: { from: "Shipping", to: "Front desk" },
      },
    ];

    const seq = buildLiveSequenceModel({
      run: { agent: { type_stage: "call", multi_agent: true } },
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns, final: true },
      isLive: false,
    });

    const shippingHandoff = seq.steps.find(
      (step) => step.kind === "handoff" && step.to === "worker:shipping",
    );
    expect(shippingHandoff).toBeDefined();
    expect(shippingHandoff.at).toBe(4.2);
    expect(shippingHandoff.sourceTurnIndex).toBe(2);

    // Works both via timestamp-only lookup and explicit sourceTurnIndex.
    expect(
      findTurnIndexForSequenceStep(turns, {
        turn: shippingHandoff.turn,
        at: shippingHandoff.at,
      }),
    ).toBe(2);
    expect(
      findTurnIndexForSequenceStep(turns, {
        turn: shippingHandoff.turn,
        at: shippingHandoff.at,
        sourceTurnIndex: shippingHandoff.sourceTurnIndex,
      }),
    ).toBe(2);
  });

  it("preserves Working/Waiting state on outstanding delegations across caller acknowledgements and concurrent worker activity until observed return", () => {
    const liveRun = { agent: { type_stage: "call", multi_agent: true } };
    const liveTrial = {
      persona_label: "Margaret Whitaker",
      state: LIVE_TRIAL_STATE.RUNNING,
    };

    // 1. Caller acknowledgement while Billing has an open delegation and a pending tool call.
    const callerAckTurns = [
      {
        scenario_key: "live-open-delegation__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 0,
        end_ms: 1500,
        text: "Can you check why I was billed twice?",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "live-open-delegation__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 1600,
        end_ms: 3000,
        text: "Let me check with Billing.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing" },
      },
      {
        scenario_key: "live-open-delegation__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 3200,
        end_ms: 4800,
        text: "Checking your invoice ledger now.",
        tool_calls: [
          {
            id: "tc_invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
          },
        ],
        handoff: null,
      },
      {
        scenario_key: "live-open-delegation__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 5000,
        end_ms: 5600,
        text: "Okay",
        tool_calls: [],
        handoff: null,
      },
    ];

    const ackModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: callerAckTurns, final: false },
      isLive: true,
    });
    const ackBilling = ackModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(ackBilling.returned).toBe(false);
    expect(ackBilling.state).toBe(LIVE_PARTICIPANT_STATE.WORKING);
    expect(ackModel.coordinator.state).toBe(LIVE_PARTICIPANT_STATE.WAITING);
    expect(ackModel.caller.state).toBe(LIVE_PARTICIPANT_STATE.SPEAKING);

    // Live sequence output must keep Billing's delegation open (no answer-back row
    // or completed duration) while its tool is still pending and no return occurred,
    // while preserving the progress utterance without marking it as the final answer.
    const ackSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: callerAckTurns, final: false },
      isLive: true,
    });
    expect(ackSeq).not.toBeNull();
    const openBillingStep = ackSeq.steps.find(
      (step) => step.kind === "handoff" && step.to === "worker:billing",
    );
    expect(openBillingStep).toBeDefined();
    expect(openBillingStep.answer).toBeNull();
    expect(openBillingStep.dur).toBeNull();
    expect(openBillingStep.progressText).toBe(
      "Checking your invoice ledger now.",
    );
    expect(
      ackSeq.rows.some(
        (row) => row.n === openBillingStep.n && row.type === "back",
      ),
    ).toBe(false);
    expect(ackSeq.problems).toEqual([]);

    // 2. Concurrent worker activity while Billing's tool remains pending.
    const concurrentTurns = [
      ...callerAckTurns.slice(0, 3),
      {
        scenario_key: "live-open-delegation__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 5000,
        end_ms: 6000,
        text: "Also checking shipping status in parallel.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Shipping" },
      },
      {
        scenario_key: "live-open-delegation__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 6200,
        end_ms: 7400,
        text: "Checking courier tracking.",
        tool_calls: [],
        handoff: null,
      },
    ];

    const concurrentModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: concurrentTurns, final: false },
      isLive: true,
    });
    const concurrentBilling = concurrentModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    const concurrentShipping = concurrentModel.workers.find(
      (worker) => worker.name === "Shipping",
    );
    expect(concurrentBilling.returned).toBe(false);
    expect(concurrentBilling.state).toBe(LIVE_PARTICIPANT_STATE.WORKING);
    expect(concurrentShipping.returned).toBe(false);
    expect(concurrentShipping.state).toBe(LIVE_PARTICIPANT_STATE.WORKING);
    expect(concurrentModel.coordinator.state).toBe(
      LIVE_PARTICIPANT_STATE.WAITING,
    );

    // 3. Once Billing resolves its tool and returns to Front desk, only Billing becomes Done.
    const billingReturnedTurns = [
      ...concurrentTurns,
      {
        scenario_key: "live-open-delegation__t1",
        turn: 5,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 7600,
        end_ms: 8800,
        text: "Duplicate charge reversed.",
        tool_calls: [
          {
            id: "tc_invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
        ],
        handoff: { from: "Billing", to: "Front desk" },
      },
    ];

    const returnedModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: billingReturnedTurns, final: false },
      isLive: true,
    });
    const doneBilling = returnedModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    const stillWorkingShipping = returnedModel.workers.find(
      (worker) => worker.name === "Shipping",
    );
    expect(doneBilling.returned).toBe(true);
    expect(doneBilling.state).toBe(LIVE_PARTICIPANT_STATE.DONE);
    expect(stillWorkingShipping.returned).toBe(false);
    expect(stillWorkingShipping.state).toBe(LIVE_PARTICIPANT_STATE.WORKING);

    // Once Billing settles its pending tool and returns, its sequence step emits
    // the completed answer preserving earlier progress utterances, while Shipping stays open.
    const returnedSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: billingReturnedTurns, final: false },
      isLive: true,
    });
    const completedBillingStep = returnedSeq.steps.find(
      (step) => step.kind === "handoff" && step.to === "worker:billing",
    );
    const openShippingStep = returnedSeq.steps.find(
      (step) => step.kind === "handoff" && step.to === "worker:shipping",
    );
    expect(completedBillingStep.answer?.kind).toBe("answer");
    expect(completedBillingStep.answer?.full).toBe(
      "Checking your invoice ledger now.\nDuplicate charge reversed.",
    );
    expect(completedBillingStep.answer?.at).toBe(8.8);
    expect(completedBillingStep.dur).toBeCloseTo(7.2, 2);
    expect(openShippingStep.answer).toBeNull();
    expect(openShippingStep.dur).toBeNull();
    expect(openShippingStep.progressText).toBe("Checking courier tracking.");
    expect(returnedSeq.problems).toEqual([]);

    // 4. Worker-to-worker delegation keeps parent worker in Waiting while child works.
    const nestedTurns = [
      callerAckTurns[0],
      callerAckTurns[1],
      {
        scenario_key: "live-nested__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 3200,
        end_ms: 4800,
        text: "Asking Shipping to confirm delivery.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Shipping" },
      },
      {
        scenario_key: "live-nested__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 5000,
        end_ms: 6200,
        text: "Looking up courier receipt.",
        tool_calls: [],
        handoff: null,
      },
    ];

    const nestedModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: nestedTurns, final: false },
      isLive: true,
    });
    const waitingBilling = nestedModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    const activeShipping = nestedModel.workers.find(
      (worker) => worker.name === "Shipping",
    );
    expect(waitingBilling.state).toBe(LIVE_PARTICIPANT_STATE.WAITING);
    expect(activeShipping.state).toBe(LIVE_PARTICIPANT_STATE.WORKING);

    // 5. Worker returns while a tool is still pending, then a later text-empty worker turn
    // settles that tool to ok: settles the original delegation without spawning a 2nd one
    // and transitions Billing cleanly to Done.
    const returnWhilePendingTurns = [
      callerAckTurns[0],
      callerAckTurns[1],
      {
        scenario_key: "post-return-settle__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 3200,
        end_ms: 4800,
        text: "Submitted invoice lookup.",
        tool_calls: [
          {
            id: "invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
          },
        ],
        handoff: null,
      },
      {
        scenario_key: "post-return-settle__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 5000,
        end_ms: 6000,
        text: "Waiting on Billing's invoice lookup to finish.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Front desk" },
      },
    ];

    const pendingAfterReturnModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: returnWhilePendingTurns, final: false },
      isLive: true,
    });
    expect(
      pendingAfterReturnModel.workers.find((w) => w.name === "Billing").state,
    ).toBe(LIVE_PARTICIPANT_STATE.WORKING);

    const settledAfterReturnTurns = [
      ...returnWhilePendingTurns,
      {
        scenario_key: "post-return-settle__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 6200,
        end_ms: 6800,
        text: "",
        tool_calls: [
          {
            id: "invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
        ],
        handoff: null,
      },
    ];

    const settledAfterReturnModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: settledAfterReturnTurns, final: false },
      isLive: true,
    });
    const settledBilling = settledAfterReturnModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(settledBilling.returned).toBe(true);
    expect(settledBilling.state).toBe(LIVE_PARTICIPANT_STATE.DONE);

    const settledAfterReturnSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: settledAfterReturnTurns, final: false },
      isLive: true,
    });
    const settledHandoffs = settledAfterReturnSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(settledHandoffs).toHaveLength(1);
    expect(settledHandoffs[0].to).toBe("worker:billing");
    expect(settledHandoffs[0].answer?.kind).toBe("answer");
    expect(settledHandoffs[0].answer?.full).toBe("Submitted invoice lookup.");
    expect(settledHandoffs[0].answer?.at).toBe(6.8);
    expect(settledHandoffs[0].dur).toBeCloseTo(5.2, 2);
    expect(settledAfterReturnSeq.problems).toEqual([]);

    // 6. Post-return completion containing text settles the returned delegation in BOTH
    // participant state and sequence output without reopening Billing as Working.
    const settledWithTextTurns = [
      ...returnWhilePendingTurns,
      {
        scenario_key: "post-return-settle__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 6200,
        end_ms: 6800,
        text: "Lookup finished.",
        tool_calls: [
          {
            id: "invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
        ],
        handoff: null,
      },
    ];

    const settledWithTextModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: settledWithTextTurns, final: false },
      isLive: true,
    });
    const textSettledBilling = settledWithTextModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(textSettledBilling.returned).toBe(true);
    expect(textSettledBilling.state).toBe(LIVE_PARTICIPANT_STATE.DONE);

    const settledWithTextSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: settledWithTextTurns, final: false },
      isLive: true,
    });
    const textSettledHandoffs = settledWithTextSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(textSettledHandoffs).toHaveLength(1);
    expect(textSettledHandoffs[0].answer?.kind).toBe("answer");
    expect(textSettledHandoffs[0].answer?.full).toBe(
      "Submitted invoice lookup.\nLookup finished.",
    );
    expect(textSettledHandoffs[0].answer?.at).toBe(6.8);
    expect(settledWithTextSeq.problems).toEqual([]);

    // 7. Late completion for tool A after Billing receives a 2nd delegation settles the 1st
    // delegation without duplicating tool A into the 2nd delegation.
    const redelegatedThenSettledTurns = [
      ...returnWhilePendingTurns,
      {
        scenario_key: "post-return-settle__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 6100,
        end_ms: 6600,
        text: "Also check tax exemption for this customer.",
        tool_calls: [],
        handoff: {
          from: "Front desk",
          to: "Billing",
          reason: "Tax exemption check",
        },
      },
      {
        scenario_key: "post-return-settle__t1",
        turn: 5,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 6800,
        end_ms: 7200,
        text: "",
        tool_calls: [
          {
            id: "invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
        ],
        handoff: null,
      },
    ];

    const redelegatedModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: redelegatedThenSettledTurns, final: false },
      isLive: true,
    });
    const redelegatedBilling = redelegatedModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(redelegatedBilling.returned).toBe(false);
    expect(redelegatedBilling.state).toBe(LIVE_PARTICIPANT_STATE.WORKING);

    const redelegatedSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: redelegatedThenSettledTurns, final: false },
      isLive: true,
    });
    const redelegatedHandoffs = redelegatedSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(redelegatedHandoffs).toHaveLength(2);
    expect(redelegatedHandoffs[0].answer?.kind).toBe("answer");
    expect(redelegatedHandoffs[0].answer?.full).toBe(
      "Submitted invoice lookup.",
    );
    expect(redelegatedHandoffs[0].answer?.at).toBe(7.2);
    expect(redelegatedHandoffs[0].tools).toBe(1);
    expect(redelegatedHandoffs[1].answer).toBeNull();
    expect(redelegatedHandoffs[1].dur).toBeNull();
    expect(redelegatedHandoffs[1].tools).toBe(0);
    const invoiceToolSteps = redelegatedSeq.steps.filter(
      (step) => step.kind === "tool" && step.tool === "lookup_invoice",
    );
    expect(invoiceToolSteps).toHaveLength(1);
    expect(invoiceToolSteps[0].parent).toBe(redelegatedHandoffs[0].n);
    expect(redelegatedSeq.problems).toEqual([]);

    // 8. A text-empty worker turn completing pending tools belonging to TWO distinct
    // returned delegations settles both without inventing a 3rd delegation (live & final).
    const multiOwnerSettledTurns = [
      ...returnWhilePendingTurns,
      {
        scenario_key: "multi-owner-settle__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 6100,
        end_ms: 6600,
        text: "Please also verify credit eligibility with Billing.",
        tool_calls: [],
        handoff: {
          from: "Front desk",
          to: "Billing",
          reason: "Credit check",
        },
      },
      {
        scenario_key: "multi-owner-settle__t1",
        turn: 5,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 6800,
        end_ms: 7400,
        text: "Submitted credit eligibility check.",
        tool_calls: [
          {
            id: "credit_check",
            name: "check_credit",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
          },
        ],
        handoff: null,
      },
      {
        scenario_key: "multi-owner-settle__t1",
        turn: 6,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 7600,
        end_ms: 8200,
        text: "Waiting for both Billing lookups to complete.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Front desk" },
      },
      {
        scenario_key: "multi-owner-settle__t1",
        turn: 7,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 8400,
        end_ms: 9000,
        text: "",
        tool_calls: [
          {
            id: "invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
          {
            id: "credit_check",
            name: "check_credit",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
        ],
        handoff: null,
      },
    ];

    const multiOwnerLiveModel = deriveLiveParticipantsModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: multiOwnerSettledTurns, final: false },
      isLive: true,
    });
    const multiOwnerBilling = multiOwnerLiveModel.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(multiOwnerBilling.returned).toBe(true);
    expect(multiOwnerBilling.state).toBe(LIVE_PARTICIPANT_STATE.DONE);

    const multiOwnerLiveSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: multiOwnerSettledTurns, final: false },
      isLive: true,
    });
    const multiOwnerLiveHandoffs = multiOwnerLiveSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(multiOwnerLiveHandoffs).toHaveLength(2);
    expect(multiOwnerLiveHandoffs[0].answer?.kind).toBe("answer");
    expect(multiOwnerLiveHandoffs[0].answer?.full).toBe(
      "Submitted invoice lookup.",
    );
    expect(multiOwnerLiveHandoffs[1].answer?.kind).toBe("answer");
    expect(multiOwnerLiveHandoffs[1].answer?.full).toBe(
      "Submitted credit eligibility check.",
    );
    expect(multiOwnerLiveSeq.problems).toEqual([]);

    const multiOwnerFinalSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns: multiOwnerSettledTurns, final: true },
      isLive: false,
    });
    const multiOwnerFinalHandoffs = multiOwnerFinalSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(multiOwnerFinalHandoffs).toHaveLength(2);
    expect(multiOwnerFinalHandoffs[0].answer?.kind).toBe("answer");
    expect(multiOwnerFinalHandoffs[1].answer?.kind).toBe("answer");
    expect(multiOwnerFinalSeq.problems).toEqual([]);

    // 9. Text-bearing completion for an earlier pending tool after Billing receives a 2nd
    // delegation attaches the completion text to the original task (not the newer delegation)
    // in both live and final output, AND updated tool steps retain exact sourceTurnIndex
    // even when sharing a start timestamp with a coordinator turn.
    const redelegatedTextCompletionTurns = [
      ...returnWhilePendingTurns,
      {
        scenario_key: "redelegated-text-settle__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 6800,
        end_ms: 7200,
        text: "Please also run a credit check.",
        tool_calls: [],
        handoff: {
          from: "Front desk",
          to: "Billing",
          reason: "Credit check",
        },
      },
      {
        scenario_key: "redelegated-text-settle__t1",
        turn: 5,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 6800,
        end_ms: 7400,
        text: "Invoice paid.",
        tool_calls: [
          {
            id: "invoice",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
          },
        ],
        handoff: null,
      },
      {
        scenario_key: "redelegated-text-settle__t1",
        turn: 6,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 7600,
        end_ms: 8200,
        text: "Credit check approved.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Front desk" },
      },
    ];

    const redelegatedTextLiveSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: liveTrial,
      evidence: { turns: redelegatedTextCompletionTurns, final: false },
      isLive: true,
    });
    const liveTwoHandoffs = redelegatedTextLiveSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(liveTwoHandoffs).toHaveLength(2);
    expect(liveTwoHandoffs[0].answer?.full).toBe(
      "Submitted invoice lookup.\nInvoice paid.",
    );
    expect(liveTwoHandoffs[1].answer?.full).toBe("Credit check approved.");
    expect(redelegatedTextLiveSeq.problems).toEqual([]);

    const updatedInvoiceToolStep = redelegatedTextLiveSeq.steps.find(
      (step) => step.kind === "tool" && step.tool === "lookup_invoice",
    );
    expect(updatedInvoiceToolStep).toBeDefined();
    expect(updatedInvoiceToolStep.sourceTurnIndex).toBe(5);
    expect(
      findTurnIndexForSequenceStep(redelegatedTextCompletionTurns, {
        turn: updatedInvoiceToolStep.turn,
        at: updatedInvoiceToolStep.at,
        sourceTurnIndex: updatedInvoiceToolStep.sourceTurnIndex,
      }),
    ).toBe(5);

    const redelegatedTextFinalSeq = buildLiveSequenceModel({
      run: liveRun,
      trial: {
        persona_label: "Margaret Whitaker",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      evidence: { turns: redelegatedTextCompletionTurns, final: true },
      isLive: false,
    });
    const finalTwoHandoffs = redelegatedTextFinalSeq.steps.filter(
      (step) => step.kind === "handoff",
    );
    expect(finalTwoHandoffs).toHaveLength(2);
    expect(finalTwoHandoffs[0].answer?.full).toBe(
      "Submitted invoice lookup.\nInvoice paid.",
    );
    expect(finalTwoHandoffs[1].answer?.full).toBe("Credit check approved.");
    expect(redelegatedTextFinalSeq.problems).toEqual([]);
  });
});
