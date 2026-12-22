import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";

import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import {
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
} from "../../stageRegistry.constants";
import CallPlayer from "../../stages/CallPlayer";
import ThreadView from "../../stages/ThreadView";
import LiveParticipantsWrapper from "../LiveParticipantsWrapper";
import { buildCallTimeline } from "../../stages/callTimeline";
import {
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
} from "../participants.constants";

const mockSetTime = vi.fn();
const mockWaveHandlers = {};

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock(
  "src/sections/simulate/environments/components/usePrefersReducedMotion",
  () => ({
    default: () => true,
  }),
);

vi.mock(
  "src/components/multi-track-audio-player/MultiTrackAudioPlayer",
  () => ({
    default: function MockAudioPlayer(props) {
      return (
        <button
          type="button"
          data-testid="mock-init-multitrack"
          onClick={() =>
            props.onInstance?.({
              multitrack: { setTime: mockSetTime },
              wavesurfers: [
                {
                  on: vi.fn((eventName, handler) => {
                    mockWaveHandlers[eventName] = handler;
                    return () => {
                      delete mockWaveHandlers[eventName];
                    };
                  }),
                },
              ],
            })
          }
        >
          Init audio
        </button>
      );
    },
    MemoizedBarsIcon: () => null,
  }),
);

vi.mock("src/hooks/use-stereo-channels", () => ({
  default: () => ({
    assistantUrl: "",
    customerUrl: "",
    assistantPeaks: null,
    customerPeaks: null,
    loading: false,
    error: null,
  }),
}));

const MULTI_WORKER_VOICE_TURNS = [
  {
    scenario_key: "multi-voice__t1",
    turn: 0,
    role: LIVE_TURN_ROLE.CALLER,
    participant: "Margaret Whitaker",
    start_ms: 0,
    end_ms: 3400,
    text: "Can you check order 1042 and upgrade shipping?",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: null,
  },
  {
    scenario_key: "multi-voice__t1",
    turn: 1,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    start_ms: 4000,
    end_ms: 9200,
    text: "Let me check with Escalations and Shipping specialist.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_order",
        name: "lookup_order",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 110,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"eligible":true}',
      },
    ],
    handoff: {
      from: "Front desk",
      to: "Escalations",
      reason: "Waiver check",
    },
  },
  {
    scenario_key: "multi-voice__t1",
    turn: 2,
    role: LIVE_TURN_ROLE.WORKER,
    participant: "Escalations",
    start_ms: 10000,
    end_ms: 16000,
    text: "Waiver approved on order 1042.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_waiver",
        name: "approve_waiver",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 85,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"approved":true}',
      },
    ],
    handoff: null,
  },
  {
    scenario_key: "multi-voice__t1",
    turn: 3,
    role: LIVE_TURN_ROLE.WORKER,
    participant: "Shipping specialist",
    start_ms: 16500,
    end_ms: 22500,
    text: "Shipment upgraded to overnight air.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_ship",
        name: "shipment_status",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 55,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"tier":"overnight"}',
      },
    ],
    handoff: {
      from: "Front desk",
      to: "Shipping specialist",
      reason: "Courier upgrade",
    },
  },
  {
    scenario_key: "multi-voice__t1",
    turn: 4,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    start_ms: 23000,
    end_ms: 27000,
    text: "Escalations approved your waiver and Shipping upgraded you to overnight.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: {
      from: "Escalations",
      to: "Front desk",
    },
  },
  {
    scenario_key: "multi-voice__t1",
    turn: 5,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    start_ms: 31000,
    end_ms: 35000,
    text: "Tracking confirmation is on its way.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: {
      from: "Shipping specialist",
      to: "Front desk",
    },
  },
];

beforeEach(() => {
  mockSetTime.mockClear();
  Object.keys(mockWaveHandlers).forEach((key) => {
    delete mockWaveHandlers[key];
  });
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.scrollTo = vi.fn();
});

describe("Multi-agent CallPlayer worker lanes and hand-off Moments", () => {
  it("orders dedicated worker lanes under the coordinator and creates worker lanes on early hand-off", () => {
    const earlyHandoffTimeline = buildCallTimeline([
      MULTI_WORKER_VOICE_TURNS[0],
      MULTI_WORKER_VOICE_TURNS[1],
    ]);

    expect(
      earlyHandoffTimeline.lanes.map((lane) => `${lane.role}:${lane.label}`),
    ).toEqual([
      "caller:Margaret Whitaker",
      "agent:Front desk",
      "worker:Escalations",
    ]);
    expect(earlyHandoffTimeline.workers[0].start).toBe(4);
    expect(earlyHandoffTimeline.workers[0].end).toBeGreaterThanOrEqual(4.35);
  });

  it("renders distinct worker lanes, hand-off arrows, clickable Moments jumping to hand-off timestamp, and expandable SequenceDiagram", () => {
    const run = {
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.VAPI,
        provider: LIVE_AGENT_CONNECTOR.VAPI,
        multi_agent: true,
      },
      versions: { agent_label: "v4" },
      listen_live: { available: false, reason: "call_ended" },
    };
    const trial = {
      call_execution_id: "call-multi-voice-1",
      scenario_key: "multi-voice__t1",
      persona_label: "Margaret Whitaker",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.PASSED,
      ended_reason: {
        code: "simulator-ended-call",
        domain: "simulator",
        text: "Caller ended the call",
      },
    };
    const evidence = {
      turns: MULTI_WORKER_VOICE_TURNS,
      recording: {
        combined_url: "https://storage.example/recordings/multi-voice.mp4",
        stereo_url: null,
        customer_url: null,
        assistant_url: null,
        duration_ms: 38000,
      },
      listen: { available: false, url: null, reason: "call_ended" },
      final: true,
    };

    const { container } = render(
      <CallPlayer run={run} trial={trial} evidence={evidence} isLive={false} />,
    );

    const laneNodes = Array.from(
      container.querySelectorAll("[data-lane-role]"),
    );
    expect(
      laneNodes.map((node) => node.getAttribute("data-lane-role")),
    ).toEqual(["caller", "agent", "worker", "worker"]);
    expect(
      laneNodes
        .filter((node) => node.getAttribute("data-lane-role") === "worker")
        .map((node) => node.getAttribute("data-lane-name")),
    ).toEqual(["Escalations", "Shipping specialist"]);
    const laneLabelsContainer = screen.getByTestId("call-timeline-lane-labels");
    expect(
      within(laneLabelsContainer).getByText("Escalations"),
    ).toBeInTheDocument();
    expect(
      within(laneLabelsContainer).getByText("Shipping specialist"),
    ).toBeInTheDocument();

    const handoffArrows = screen.getAllByTestId("call-handoff-arrow");
    expect(handoffArrows).toHaveLength(4);

    fireEvent.click(screen.getByTestId("mock-init-multitrack"));

    const momentsPanel = screen.getByTestId("call-moments-panel");
    const shippingMoment = within(momentsPanel)
      .getByText("Front desk → Shipping specialist")
      .closest('[data-testid="call-moment-handoff"]');
    expect(shippingMoment).toBeTruthy();
    expect(shippingMoment).toHaveTextContent("Courier upgrade");

    fireEvent.click(shippingMoment);
    expect(shippingMoment).toHaveAttribute("data-active", "true");
    expect(mockSetTime).toHaveBeenLastCalledWith(16.5);
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Shipment upgraded to overnight air.",
    );
    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:16 / 0:38",
    );

    // Compact participants strip is visible with expandable SequenceDiagram.
    expect(screen.getByTestId("live-participants-strip")).toHaveAttribute(
      "data-variant",
      "compact",
    );
    fireEvent.click(screen.getByTestId("participants-toggle-sequence"));
    expect(
      screen.getByTestId("live-participants-sequence-panel"),
    ).toBeInTheDocument();
  });

  it("keeps single-agent voice calls free of participants strip and worker lanes", () => {
    const { container } = render(
      <CallPlayer
        run={{
          agent: {
            type_stage: LIVE_STAGE_TYPE.CALL,
            connector: LIVE_AGENT_CONNECTOR.VAPI,
            provider: LIVE_AGENT_CONNECTOR.VAPI,
            multi_agent: false,
          },
        }}
        trial={{
          call_execution_id: "call-single-1",
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.RUNNING,
        }}
        evidence={{
          turns: [
            MULTI_WORKER_VOICE_TURNS[0],
            { ...MULTI_WORKER_VOICE_TURNS[1], handoff: null },
          ],
          recording: null,
          listen: { available: false, url: null, reason: "not_connected" },
          final: false,
        }}
        isLive
      />,
    );

    expect(
      screen.queryByTestId("live-participants-strip"),
    ).not.toBeInTheDocument();
    expect(container.querySelector('[data-lane-role="worker"]')).toBeNull();
  });

  it("releases Moment focus when finished recording audio playback advances into the next utterance", () => {
    render(
      <CallPlayer
        run={{
          agent: {
            type_stage: LIVE_STAGE_TYPE.CALL,
            connector: LIVE_AGENT_CONNECTOR.VAPI,
            provider: LIVE_AGENT_CONNECTOR.VAPI,
            multi_agent: true,
          },
        }}
        trial={{
          call_execution_id: "call-multi-progress",
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        }}
        evidence={{
          turns: MULTI_WORKER_VOICE_TURNS,
          recording: {
            combined_url: "https://cdn.example.com/multi-progress.mp3",
            customer_url: null,
            assistant_url: null,
            duration_ms: 38000,
          },
          listen: { available: false, url: null, reason: "call_ended" },
          final: true,
        }}
        isLive={false}
      />,
    );

    fireEvent.click(screen.getByTestId("mock-init-multitrack"));

    const momentsPanel = screen.getByTestId("call-moments-panel");
    const shippingMoment = within(momentsPanel)
      .getByText("Front desk → Shipping specialist")
      .closest('[data-testid="call-moment-handoff"]');
    fireEvent.click(shippingMoment);

    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Shipment upgraded to overnight air.",
    );

    // An immediate seek echo at the jump timestamp preserves the highlight.
    act(() => {
      mockWaveHandlers.audioprocess?.(16.5);
    });
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Shipment upgraded to overnight air.",
    );

    // Advancing recording playback into the next utterance releases the focus override.
    act(() => {
      mockWaveHandlers.audioprocess?.(24.0);
    });
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Escalations approved your waiver and Shipping upgraded you to overnight.",
    );
    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:24 / 0:38",
    );
  });

  it("closes a silent worker lane interval at its observed return timestamp instead of spanning to later turns", () => {
    const silentReturnTimeline = buildCallTimeline(
      [
        {
          scenario_key: "silent-return__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 0,
          end_ms: 3500,
          text: "Can you check my billing adjustment?",
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: "silent-return__t1",
          turn: 1,
          role: LIVE_TURN_ROLE.AGENT,
          participant: "Front desk",
          start_ms: 4000,
          end_ms: 6000,
          text: "Checking with Billing now.",
          tool_calls: [],
          handoff: { from: "Front desk", to: "Billing" },
        },
        {
          scenario_key: "silent-return__t1",
          turn: 2,
          role: LIVE_TURN_ROLE.AGENT,
          participant: "Front desk",
          start_ms: 10000,
          end_ms: 12000,
          text: "Billing confirmed the adjustment.",
          tool_calls: [],
          handoff: { from: "Billing", to: "Front desk" },
        },
        {
          scenario_key: "silent-return__t1",
          turn: 3,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 25000,
          end_ms: 31000,
          text: "Thank you, that clears up everything else too.",
          tool_calls: [],
          handoff: null,
        },
      ],
      { callerName: "Margaret Whitaker", agentName: "Front desk" },
    );

    const billingWorker = silentReturnTimeline.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(billingWorker).toBeDefined();
    expect(billingWorker.turnCount).toBe(0);
    expect(billingWorker.returned).toBe(true);
    expect(billingWorker.start).toBe(4);
    expect(billingWorker.end).toBe(10);

    const openSilentTimeline = buildCallTimeline(
      [
        {
          scenario_key: "silent-open__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.AGENT,
          participant: "Front desk",
          start_ms: 4000,
          end_ms: 6000,
          text: "Checking with Billing now.",
          tool_calls: [],
          handoff: { from: "Front desk", to: "Billing" },
        },
        {
          scenario_key: "silent-open__t1",
          turn: 1,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 25000,
          end_ms: 31000,
          text: "Still waiting.",
          tool_calls: [],
          handoff: null,
        },
      ],
      { callerName: "Margaret Whitaker", agentName: "Front desk" },
    );

    const openBilling = openSilentTimeline.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(openBilling.start).toBe(4);
    expect(openBilling.end).toBe(31);

    // Worker progress utterance with pending tool followed by caller acknowledgement
    // (no return yet) keeps the worker lane extending through observed timeline end.
    const progressTimeline = buildCallTimeline(
      [
        {
          scenario_key: "worker-progress__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 0,
          end_ms: 1500,
          text: "Why was I charged twice?",
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: "worker-progress__t1",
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
          scenario_key: "worker-progress__t1",
          turn: 2,
          role: LIVE_TURN_ROLE.WORKER,
          participant: "Billing",
          start_ms: 3200,
          end_ms: 4800,
          text: "Checking your invoice ledger now.",
          tool_calls: [
            {
              id: "tc_inv_1",
              name: "lookup_invoice",
              status: LIVE_TOOL_CALL_STATUS.PENDING,
            },
          ],
          handoff: null,
        },
        {
          scenario_key: "worker-progress__t1",
          turn: 3,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 5000,
          end_ms: 5600,
          text: "Okay",
          tool_calls: [],
          handoff: null,
        },
      ],
      { callerName: "Margaret Whitaker", agentName: "Front desk" },
    );

    const progressBilling = progressTimeline.workers.find(
      (worker) => worker.name === "Billing",
    );
    expect(progressBilling).toBeDefined();
    expect(progressBilling.returned).toBe(false);
    expect(progressBilling.start).toBe(1.6);
    expect(progressBilling.end).toBe(5.6);
  });

  it("jumps to the sender delegation turn and seeks to its start timestamp from SequenceDiagram Show in transcript on sender-side hand-offs", () => {
    const senderHandoffTurns = [
      {
        scenario_key: "sender-call-jump__t1",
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
        scenario_key: "sender-call-jump__t1",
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
        scenario_key: "sender-call-jump__t1",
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
        scenario_key: "sender-call-jump__t1",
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
        scenario_key: "sender-call-jump__t1",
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

    render(
      <CallPlayer
        run={{
          agent: {
            type_stage: LIVE_STAGE_TYPE.CALL,
            connector: LIVE_AGENT_CONNECTOR.VAPI,
            provider: LIVE_AGENT_CONNECTOR.VAPI,
            multi_agent: true,
          },
        }}
        trial={{
          call_execution_id: "call-sender-jump",
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        }}
        evidence={{
          turns: senderHandoffTurns,
          recording: {
            combined_url: "https://cdn.example.com/sender-jump.mp3",
            customer_url: null,
            assistant_url: null,
            duration_ms: 15000,
          },
          listen: { available: false, url: null, reason: "call_ended" },
          final: true,
        }}
        isLive={false}
      />,
    );

    fireEvent.click(screen.getByTestId("mock-init-multitrack"));
    fireEvent.click(screen.getByTestId("participants-toggle-sequence"));

    const sequencePanel = screen.getByTestId(
      "live-participants-sequence-panel",
    );
    const shippingDelegationRow = sequencePanel.querySelector('[data-row="3"]');
    expect(shippingDelegationRow).toBeTruthy();
    fireEvent.click(shippingDelegationRow);

    const showBtn = within(sequencePanel).getByRole("button", {
      name: /Show in transcript/,
    });
    fireEvent.click(showBtn);

    expect(mockSetTime).toHaveBeenLastCalledWith(4.2);
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Refund approved; handing off to Shipping for replacement.",
    );
  });
});

describe("Multi-agent and multi-channel ThreadView", () => {
  it("renders coordinator/worker badges, multi-channel participants strip, and hand-off divider with optional reason", () => {
    const multiChannelRun = {
      agent: {
        type_stage: LIVE_STAGE_TYPE.CHAT,
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        multi_agent: true,
      },
      participants: [
        {
          id: "coord",
          name: "Front desk",
          role: "coordinator",
          channel: "voice",
        },
        { id: "esc", name: "Escalations", role: "worker", channel: "chat" },
      ],
    };

    render(
      <ThreadView
        run={multiChannelRun}
        trial={{
          call_execution_id: "chat-mc-1",
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        }}
        evidence={{
          turns: [
            { ...MULTI_WORKER_VOICE_TURNS[0], channel: "voice" },
            { ...MULTI_WORKER_VOICE_TURNS[1], channel: "voice" },
            {
              ...MULTI_WORKER_VOICE_TURNS[2],
              channel: "chat",
              handoff: {
                from: "Front desk",
                to: "Escalations",
                reason: "Policy override needed",
              },
            },
          ],
          final: true,
        }}
        isLive={false}
      />,
    );

    expect(screen.getByTestId("live-participants-strip")).toBeInTheDocument();
    expect(screen.getByTestId("turn-coordinator-badge")).toHaveTextContent(
      "Coordinator",
    );
    expect(screen.getByTestId("turn-worker-badge")).toHaveTextContent(
      "Escalations · Worker",
    );
    expect(screen.getAllByTestId("turn-channel-badge").length).toBeGreaterThan(
      0,
    );

    const dividers = screen.getAllByTestId("turn-handoff-divider");
    expect(dividers[1]).toHaveTextContent(
      "Handed off from Front desk to Escalations · Policy override needed",
    );
  });

  it("keeps single-agent ThreadView free of participants strip and multi-agent badges", () => {
    render(
      <ThreadView
        run={{
          agent: {
            type_stage: LIVE_STAGE_TYPE.CHAT,
            connector: LIVE_AGENT_CONNECTOR.GITHUB,
            multi_agent: false,
          },
        }}
        trial={{
          call_execution_id: "chat-single-1",
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.RUNNING,
        }}
        evidence={{
          turns: [
            MULTI_WORKER_VOICE_TURNS[0],
            { ...MULTI_WORKER_VOICE_TURNS[1], handoff: null },
          ],
          final: false,
        }}
        isLive
      />,
    );

    expect(
      screen.queryByTestId("live-participants-strip"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("turn-coordinator-badge"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("turn-worker-badge")).not.toBeInTheDocument();
  });

  it("preserves exact sourceTurnIndex through LiveParticipantsWrapper for equal-timestamp turns in CallPlayer and ThreadView, and keeps jump nonces monotonic across trial switches", () => {
    const equalStartTurnsA = [
      {
        scenario_key: "wrapped-equal__a",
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
        scenario_key: "wrapped-equal__a",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 4200,
        end_ms: 5200,
        text: "Coordinator routing to Billing now.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing" },
      },
      {
        scenario_key: "wrapped-equal__a",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 4200,
        end_ms: 7000,
        text: "Billing approved refund and delegated to Shipping.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Shipping" },
      },
      {
        scenario_key: "wrapped-equal__a",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 7500,
        end_ms: 10000,
        text: "Overnight replacement dispatched.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "wrapped-equal__a",
        turn: 4,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 10500,
        end_ms: 12500,
        text: "Both refund and replacement are complete.",
        tool_calls: [],
        handoff: { from: "Shipping", to: "Front desk" },
      },
    ];

    const equalStartTurnsB = [
      {
        scenario_key: "wrapped-equal__b",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Jordan Rivera",
        start_ms: 0,
        end_ms: 1800,
        text: "Please cancel duplicate invoice and notify dispatch.",
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "wrapped-equal__b",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 3000,
        end_ms: 4200,
        text: "Coordinator engaging Billing for Trial B.",
        tool_calls: [],
        handoff: { from: "Front desk", to: "Billing" },
      },
      {
        scenario_key: "wrapped-equal__b",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing",
        start_ms: 3000,
        end_ms: 6000,
        text: "Trial B Billing cancelled invoice and handed off to Shipping.",
        tool_calls: [],
        handoff: { from: "Billing", to: "Shipping" },
      },
      {
        scenario_key: "wrapped-equal__b",
        turn: 3,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Shipping",
        start_ms: 6500,
        end_ms: 9000,
        text: "Trial B dispatch hold confirmed.",
        tool_calls: [],
        handoff: { from: "Shipping", to: "Front desk" },
      },
    ];

    const callRun = {
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.VAPI,
        provider: LIVE_AGENT_CONNECTOR.VAPI,
        multi_agent: true,
      },
    };
    const trialA = {
      call_execution_id: "wrapped-trial-a",
      scenario_key: "wrapped-equal__a",
      persona_label: "Margaret Whitaker",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.PASSED,
    };
    const evidenceA = {
      turns: equalStartTurnsA,
      recording: {
        combined_url: "https://cdn.example.com/wrapped-a.mp3",
        customer_url: null,
        assistant_url: null,
        duration_ms: 14000,
      },
      listen: { available: false, url: null, reason: "call_ended" },
      final: true,
    };
    const trialB = {
      call_execution_id: "wrapped-trial-b",
      scenario_key: "wrapped-equal__b",
      persona_label: "Jordan Rivera",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.PASSED,
    };
    const evidenceB = {
      turns: equalStartTurnsB,
      recording: {
        combined_url: "https://cdn.example.com/wrapped-b.mp3",
        customer_url: null,
        assistant_url: null,
        duration_ms: 12000,
      },
      listen: { available: false, url: null, reason: "call_ended" },
      final: true,
    };

    // 1. Wrapped CallPlayer: equal-timestamp turn 1 vs turn 2 + trial switch jump.
    const { rerender, unmount } = render(
      <LiveParticipantsWrapper
        run={callRun}
        trial={trialA}
        evidence={evidenceA}
        isLive={false}
        stageType={LIVE_STAGE_TYPE.CALL}
        defaultSequenceOpen
      >
        <CallPlayer
          run={callRun}
          trial={trialA}
          evidence={evidenceA}
          isLive={false}
        />
      </LiveParticipantsWrapper>,
    );

    fireEvent.click(screen.getByTestId("mock-init-multitrack"));
    const callSeqPanelA = screen.getByTestId(
      "live-participants-sequence-panel",
    );
    fireEvent.click(callSeqPanelA.querySelector('[data-row="3"]'));
    fireEvent.click(
      within(callSeqPanelA).getByRole("button", {
        name: /Show in transcript/,
      }),
    );

    expect(mockSetTime).toHaveBeenLastCalledWith(4.2);
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Billing approved refund and delegated to Shipping.",
    );

    // Switch to Trial B without unmounting and perform its first sequence jump.
    rerender(
      <LiveParticipantsWrapper
        run={callRun}
        trial={trialB}
        evidence={evidenceB}
        isLive={false}
        stageType={LIVE_STAGE_TYPE.CALL}
        defaultSequenceOpen
      >
        <CallPlayer
          run={callRun}
          trial={trialB}
          evidence={evidenceB}
          isLive={false}
        />
      </LiveParticipantsWrapper>,
    );

    fireEvent.click(screen.getByTestId("mock-init-multitrack"));
    const callSeqPanelB = screen.getByTestId(
      "live-participants-sequence-panel",
    );
    fireEvent.click(callSeqPanelB.querySelector('[data-row="3"]'));
    fireEvent.click(
      within(callSeqPanelB).getByRole("button", {
        name: /Show in transcript/,
      }),
    );

    expect(mockSetTime).toHaveBeenLastCalledWith(3);
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Trial B Billing cancelled invoice and handed off to Shipping.",
    );
    unmount();

    // 2. Wrapped ThreadView: equal-timestamp turn 1 vs turn 2 + trial switch jump.
    const chatRun = {
      agent: {
        type_stage: LIVE_STAGE_TYPE.CHAT,
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        multi_agent: true,
      },
    };
    const chatRender = render(
      <LiveParticipantsWrapper
        run={chatRun}
        trial={trialA}
        evidence={{ turns: equalStartTurnsA, final: true }}
        isLive={false}
        stageType={LIVE_STAGE_TYPE.CHAT}
        defaultSequenceOpen
      >
        <ThreadView
          run={chatRun}
          trial={trialA}
          evidence={{ turns: equalStartTurnsA, final: true }}
          isLive={false}
        />
      </LiveParticipantsWrapper>,
    );

    const chatSeqPanelA = screen.getByTestId(
      "live-participants-sequence-panel",
    );
    fireEvent.click(chatSeqPanelA.querySelector('[data-row="3"]'));
    fireEvent.click(
      within(chatSeqPanelA).getByRole("button", {
        name: /Show in transcript/,
      }),
    );

    expect(screen.getByTestId("thread-turn-2")).toHaveAttribute(
      "data-flag-focused",
      "true",
    );
    expect(screen.getByTestId("thread-turn-1")).not.toHaveAttribute(
      "data-flag-focused",
      "true",
    );

    // Switch to Trial B without unmounting and perform its first sequence jump.
    chatRender.rerender(
      <LiveParticipantsWrapper
        run={chatRun}
        trial={trialB}
        evidence={{ turns: equalStartTurnsB, final: true }}
        isLive={false}
        stageType={LIVE_STAGE_TYPE.CHAT}
        defaultSequenceOpen
      >
        <ThreadView
          run={chatRun}
          trial={trialB}
          evidence={{ turns: equalStartTurnsB, final: true }}
          isLive={false}
        />
      </LiveParticipantsWrapper>,
    );

    const chatSeqPanelB = screen.getByTestId(
      "live-participants-sequence-panel",
    );
    fireEvent.click(chatSeqPanelB.querySelector('[data-row="3"]'));
    fireEvent.click(
      within(chatSeqPanelB).getByRole("button", {
        name: /Show in transcript/,
      }),
    );

    expect(screen.getByTestId("thread-turn-2")).toHaveAttribute(
      "data-flag-focused",
      "true",
    );
    expect(screen.getByTestId("thread-turn-1")).not.toHaveAttribute(
      "data-flag-focused",
      "true",
    );
  });
});
