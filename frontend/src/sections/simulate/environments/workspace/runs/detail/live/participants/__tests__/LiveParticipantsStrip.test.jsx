import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import { registerStage, resetStageRegistry, stageFor } from "../../stageFor";
import {
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
} from "../../stageRegistry.constants";
import CallPlayer from "../../stages/CallPlayer";
import ThreadView from "../../stages/ThreadView";
import LiveParticipantsStrip from "../LiveParticipantsStrip";
import LiveParticipantsWrapper from "../LiveParticipantsWrapper";
import { registerLiveParticipantsWrapper } from "../registerParticipants";
import {
  LIVE_PARTICIPANTS_COPY,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
} from "../participants.constants";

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
    default: () => null,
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

const MULTI_CHANNEL_PARTICIPANTS = [
  { id: "coord", name: "Front desk", role: "coordinator", channel: "voice" },
  { id: "esc", name: "Escalations", role: "worker", channel: "chat" },
  { id: "ship", name: "Shipping specialist", role: "worker", channel: "email" },
];

const MULTI_CHANNEL_TURNS = [
  {
    scenario_key: "multi-channel__t1",
    turn: 0,
    role: LIVE_TURN_ROLE.CALLER,
    participant: "Margaret Whitaker",
    channel: "voice",
    start_ms: 0,
    end_ms: 3000,
    text: "My package is overdue and I want an expedite waiver.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: null,
  },
  {
    scenario_key: "multi-channel__t1",
    turn: 1,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    channel: "voice",
    start_ms: 3600,
    end_ms: 7200,
    text: "One moment while I check with Escalations.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_lookup",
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
      reason: "Expedite waiver policy check",
    },
  },
  {
    scenario_key: "multi-channel__t1",
    turn: 2,
    role: LIVE_TURN_ROLE.WORKER,
    participant: "Escalations",
    channel: "chat",
    start_ms: 7800,
    end_ms: 12400,
    text: "Waiver approved for overnight upgrade.",
    truncated: false,
    interrupted: false,
    tool_calls: [
      {
        id: "tc_waiver",
        name: "approve_waiver",
        status: LIVE_TOOL_CALL_STATUS.OK,
        latency_ms: 82,
        args_preview: '{"order_id":"1042"}',
        result_preview: '{"approved":true}',
      },
    ],
    handoff: null,
  },
  {
    scenario_key: "multi-channel__t1",
    turn: 3,
    role: LIVE_TURN_ROLE.AGENT,
    participant: "Front desk",
    channel: "voice",
    start_ms: 13200,
    end_ms: 17000,
    text: "All done — your package is upgraded to overnight shipping.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: {
      from: "Escalations",
      to: "Front desk",
    },
  },
];

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.scrollTo = vi.fn();
});

afterEach(() => {
  registerStage(LIVE_STAGE_TYPE.CALL, CallPlayer);
  registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);
  registerLiveParticipantsWrapper();
});

describe("LiveParticipantsStrip", () => {
  it("renders nothing for single-agent runs with <= 1 agent participant", () => {
    const { container } = render(
      <LiveParticipantsStrip
        run={{ agent: { type_stage: "chat", multi_agent: false } }}
        trial={{
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.RUNNING,
        }}
        evidence={{
          turns: [
            MULTI_CHANNEL_TURNS[0],
            { ...MULTI_CHANNEL_TURNS[1], handoff: null },
          ],
          final: false,
        }}
        isLive
      />,
    );

    expect(container).toBeEmptyDOMElement();
    expect(
      screen.queryByTestId("live-participants-strip"),
    ).not.toBeInTheDocument();
  });

  it("renders multi-channel participants strip with coordinator, workers, channels, active indicator, and hand-off arcs", () => {
    const onSelectParticipant = vi.fn();
    render(
      <LiveParticipantsStrip
        run={{
          agent: { type_stage: "chat", multi_agent: true },
          participants: MULTI_CHANNEL_PARTICIPANTS,
        }}
        trial={{
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.RUNNING,
        }}
        evidence={{ turns: MULTI_CHANNEL_TURNS.slice(0, 3), final: false }}
        isLive
        onSelectParticipant={onSelectParticipant}
      />,
    );

    const strip = screen.getByTestId("live-participants-strip");
    expect(strip).toBeInTheDocument();
    expect(screen.getByTestId("participants-summary-counts")).toHaveTextContent(
      "2 workers · 1 hand-off",
    );
    expect(
      screen.getByTestId("participant-channel-chip-voice"),
    ).toHaveTextContent("Voice");
    expect(
      screen.getByTestId("participant-channel-chip-chat"),
    ).toHaveTextContent("Chat");
    expect(
      screen.getByTestId("participant-channel-chip-email"),
    ).toHaveTextContent("Email");

    const workerNode = screen.getByTestId(
      "participant-node-worker:escalations",
    );
    expect(workerNode).toHaveAttribute("data-participant-state", "working");
    expect(
      workerNode.querySelector('[data-participant-active="true"]'),
    ).toBeTruthy();

    const arcs = screen.getByTestId("participants-handoff-arcs");
    expect(arcs.querySelectorAll('[data-handoff-arc="true"]')).toHaveLength(1);

    fireEvent.click(workerNode);
    expect(onSelectParticipant).toHaveBeenCalledWith("worker:escalations");
  });

  it("expands and collapses the reused SequenceDiagram and forwards Show in transcript", () => {
    const onJumpToTurn = vi.fn();
    render(
      <LiveParticipantsStrip
        run={{
          agent: { type_stage: "chat", multi_agent: true },
          participants: MULTI_CHANNEL_PARTICIPANTS,
        }}
        trial={{
          call_execution_id: "call-mc-1",
          persona_label: "Margaret Whitaker",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        }}
        evidence={{ turns: MULTI_CHANNEL_TURNS, final: true }}
        isLive={false}
        onJumpToTurn={onJumpToTurn}
      />,
    );

    const toggleButton = screen.getByTestId("participants-toggle-sequence");
    expect(toggleButton).toHaveAttribute("aria-expanded", "false");
    expect(toggleButton).toHaveTextContent(
      LIVE_PARTICIPANTS_COPY.showSequenceLabel,
    );

    fireEvent.click(toggleButton);
    expect(toggleButton).toHaveAttribute("aria-expanded", "true");
    expect(toggleButton).toHaveTextContent(
      LIVE_PARTICIPANTS_COPY.hideSequenceLabel,
    );

    const sequencePanel = screen.getByTestId(
      "live-participants-sequence-panel",
    );
    expect(
      within(sequencePanel).getByTestId("sequence-diagram-help"),
    ).toHaveTextContent(
      /Pick a step to see the exact message and what came back\./,
    );
    expect(
      within(sequencePanel).getByRole("group", {
        name: /Sequence of \d+ steps/,
      }),
    ).toBeInTheDocument();
    expect(
      within(sequencePanel).getByRole("button", { name: /Fold tool calls/ }),
    ).toBeInTheDocument();

    const stepTwoRow = sequencePanel.querySelector('[data-row="2"]');
    expect(stepTwoRow).toBeTruthy();
    fireEvent.click(stepTwoRow);

    const stepDetail = within(sequencePanel).getByTestId("step-detail");
    const showInTranscriptBtn = within(stepDetail).getByRole("button", {
      name: /Show in transcript/,
    });
    fireEvent.click(showInTranscriptBtn);
    expect(onJumpToTurn).toHaveBeenCalledTimes(1);
    expect(onJumpToTurn.mock.calls[0][0]).toEqual(
      expect.objectContaining({ turn: 1 }),
    );
  });
});

describe("LiveParticipantsWrapper stageFor integration", () => {
  it("registers with stageFor and coordinates filtering and sequence jumps without duplicating strips", () => {
    resetStageRegistry();
    registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);
    registerStage(LIVE_STAGE_TYPE.CALL, CallPlayer);
    registerLiveParticipantsWrapper();

    const multiResolved = stageFor({
      type_stage: LIVE_STAGE_TYPE.CHAT,
      connector: LIVE_AGENT_CONNECTOR.GITHUB,
      multi_agent: true,
    });
    expect(multiResolved.wrapWithParticipants).toBe(true);
    expect(multiResolved.ParticipantsWrapper).toBe(LiveParticipantsWrapper);

    const singleResolved = stageFor({
      type_stage: LIVE_STAGE_TYPE.CHAT,
      connector: LIVE_AGENT_CONNECTOR.GITHUB,
      multi_agent: false,
    });
    expect(singleResolved.wrapWithParticipants).toBe(false);
    expect(singleResolved.ParticipantsWrapper).toBeNull();

    const { Component, ParticipantsWrapper } = multiResolved;
    const run = {
      agent: {
        type_stage: LIVE_STAGE_TYPE.CHAT,
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        multi_agent: true,
      },
      participants: MULTI_CHANNEL_PARTICIPANTS,
    };
    const trial = {
      call_execution_id: "call-mc-2",
      persona_label: "Margaret Whitaker",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.PASSED,
    };
    const evidence = { turns: MULTI_CHANNEL_TURNS, final: true };

    render(
      <ParticipantsWrapper
        run={run}
        trial={trial}
        evidence={evidence}
        isLive={false}
        stageType={multiResolved.stageType}
      >
        <Component run={run} trial={trial} evidence={evidence} isLive={false} />
      </ParticipantsWrapper>,
    );

    // Exactly one strip rendered when hosted by LiveParticipantsWrapper.
    expect(screen.getAllByTestId("live-participants-strip")).toHaveLength(1);

    // Clicking Escalations filters the ThreadView conversation below.
    fireEvent.click(screen.getByTestId("participant-node-worker:escalations"));
    expect(
      screen.getByTestId("thread-participant-filter-bar"),
    ).toHaveTextContent("Showing Escalations · 3 of 4 turns");
    expect(screen.queryByTestId("thread-turn-0")).not.toBeInTheDocument();
    expect(screen.getByTestId("thread-turn-2")).toBeInTheDocument();

    // Clicking Show all restores all turns.
    fireEvent.click(
      within(screen.getByTestId("thread-participant-filter-bar")).getByRole(
        "button",
        { name: LIVE_PARTICIPANTS_COPY.showAllLabel },
      ),
    );
    expect(screen.getByTestId("thread-turn-0")).toBeInTheDocument();
  });
});
