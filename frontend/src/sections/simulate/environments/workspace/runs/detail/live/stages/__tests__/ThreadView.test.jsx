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
  STAGE_REGISTRY_COPY,
} from "../../stageRegistry.constants";
import ThreadView from "../ThreadView";
import {
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  THREAD_VIEW_COPY,
} from "../threadView.constants";
import {
  countToolCalls,
  formatToolArgsSummary,
  getFlaggedTurnIndices,
  getPersonaInitials,
  mapLiveTurnsToTranscript,
  normalizeOrderedTurns,
  parsePreviewValue,
  resolveEndedFooter,
} from "../threadView.utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const mockPrefersReducedMotion = vi.fn(() => false);
vi.mock(
  "src/sections/simulate/environments/components/usePrefersReducedMotion",
  () => ({
    default: () => mockPrefersReducedMotion(),
  }),
);

function buildTrial(overrides = {}) {
  return {
    call_execution_id: "44444444-4444-4444-8444-444444444443",
    scenario_id: "55555555-5555-4555-8555-555555555553",
    scenario_key: "routine-lookup-booking__t1",
    scenario_name: "Routine lookup booking request",
    persona_label: "Margaret Whitaker",
    trial_index: 1,
    critical: true,
    state: LIVE_TRIAL_STATE.RUNNING,
    verdict: null,
    ended_reason: null,
    started_at: "2026-12-04T10:14:25.000Z",
    ended_at: null,
    turn_count: 2,
    ...overrides,
  };
}

function buildTurn(overrides = {}) {
  return {
    scenario_key: "routine-lookup-booking__t1",
    turn: 0,
    role: LIVE_TURN_ROLE.CALLER,
    participant: "Margaret Whitaker",
    start_ms: 0,
    end_ms: 2100,
    text: "Hi, I need some help with my booking.",
    truncated: false,
    interrupted: false,
    tool_calls: [],
    handoff: null,
    ...overrides,
  };
}

function buildEvidence(overrides = {}) {
  return {
    turns: [],
    subgoals: [],
    evals: [],
    recording: null,
    listen: { available: false, url: null, reason: "provider_unsupported" },
    final: false,
    ...overrides,
  };
}

function setScrollGeometry(element, { scrollHeight, clientHeight, scrollTop }) {
  Object.defineProperty(element, "scrollHeight", {
    configurable: true,
    value: scrollHeight,
  });
  Object.defineProperty(element, "clientHeight", {
    configurable: true,
    value: clientHeight,
  });
  Object.defineProperty(element, "scrollTop", {
    configurable: true,
    writable: true,
    value: scrollTop,
  });
}

beforeEach(() => {
  mockPrefersReducedMotion.mockReturnValue(false);
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.scrollTo = vi.fn();
});

afterEach(() => {
  registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);
});

describe("ThreadView stage registry integration", () => {
  it("registers ThreadView for chat stage on import without modifying RunDetail", () => {
    const resolved = stageFor({
      type_stage: LIVE_STAGE_TYPE.CHAT,
      connector: LIVE_AGENT_CONNECTOR.GITHUB,
      provider: null,
      multi_agent: false,
    });

    expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
    expect(resolved.Component).toBe(ThreadView);
    expect(resolved.isFallback).toBe(false);
    expect(resolved.fallbackNote).toBeNull();
  });

  it("renders the fallbackNote when stageFor falls back from an unknown stage", () => {
    resetStageRegistry();
    registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);

    const resolved = stageFor({
      type_stage: "browser",
      connector: LIVE_AGENT_CONNECTOR.REMOTE,
      provider: null,
      multi_agent: false,
    });

    expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
    expect(resolved.Component).toBe(ThreadView);
    expect(resolved.isFallback).toBe(true);
    expect(resolved.fallbackNote).toBe(
      STAGE_REGISTRY_COPY.fallbackNoteForStage("browser"),
    );

    const StageComponent = resolved.Component;
    render(
      <StageComponent
        trial={buildTrial()}
        evidence={buildEvidence({ turns: [buildTurn()] })}
        isLive
        isFallback={resolved.isFallback}
        fallbackNote={resolved.fallbackNote}
      />,
    );

    expect(screen.getByTestId("live-stage-chat")).toHaveAttribute(
      "data-fallback",
      "true",
    );
    expect(screen.getByTestId("thread-fallback-note")).toHaveTextContent(
      STAGE_REGISTRY_COPY.fallbackNoteForStage("browser"),
    );
  });
});

describe("ThreadView turns, roles, and streaming", () => {
  it("renders caller, agent, worker, and system turns in ascending turn order with handoff dividers", () => {
    const turns = [
      buildTurn({
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing Specialist",
        text: "Taking over to issue the prorated credit.",
        handoff: { from: "Support Coordinator", to: "Billing Specialist" },
      }),
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        text: "Can you check my flight refund?",
      }),
      buildTurn({
        turn: 3,
        role: LIVE_TURN_ROLE.SYSTEM,
        participant: "System",
        text: "Refund policy verified against workspace rules.",
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Support Coordinator",
        text: "Let me connect you with billing.",
      }),
    ];

    render(
      <ThreadView
        run={{ agent: { multi_agent: true } }}
        trial={buildTrial()}
        evidence={buildEvidence({ turns })}
        isLive
      />,
    );

    expect(screen.getByText("MW")).toBeInTheDocument();
    expect(screen.getByText("Margaret Whitaker")).toBeInTheDocument();
    expect(screen.getByText("4 turns")).toBeInTheDocument();
    expect(screen.getByTestId("thread-live-status")).toHaveTextContent("Live");
    expect(
      screen.getByTestId("thread-streaming-indicator"),
    ).toBeInTheDocument();

    const renderedTurns = screen.getAllByTestId(/^thread-turn-\d+$/);
    expect(
      renderedTurns.map((element) => element.getAttribute("data-turn-role")),
    ).toEqual([
      LIVE_TURN_ROLE.CALLER,
      LIVE_TURN_ROLE.AGENT,
      LIVE_TURN_ROLE.WORKER,
      LIVE_TURN_ROLE.SYSTEM,
    ]);

    expect(screen.getByText("Support Coordinator")).toBeInTheDocument();
    expect(screen.getByText("Billing Specialist · Worker")).toBeInTheDocument();
    expect(screen.getByTestId("turn-handoff-divider")).toHaveTextContent(
      "Handed off from Support Coordinator to Billing Specialist",
    );
    expect(Element.prototype.scrollTo).toHaveBeenCalled();
  });

  it("auto-scrolls only while near bottom and pauses when user scrolls up", () => {
    const initialTurns = [
      buildTurn({ turn: 0, text: "First message" }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "First reply",
      }),
    ];

    const { rerender } = render(
      <ThreadView
        trial={buildTrial()}
        evidence={buildEvidence({ turns: initialTurns })}
        isLive
      />,
    );

    const scrollContainer = screen.getByTestId("thread-scroll-container");
    expect(Element.prototype.scrollTo).toHaveBeenCalledTimes(1);

    // User scrolls up well away from the bottom to inspect an earlier turn.
    Element.prototype.scrollTo.mockClear();
    setScrollGeometry(scrollContainer, {
      scrollHeight: 1200,
      clientHeight: 400,
      scrollTop: 200,
    });
    fireEvent.scroll(scrollContainer);

    const withThirdTurn = [
      ...initialTurns,
      buildTurn({ turn: 2, text: "Second caller message" }),
    ];
    rerender(
      <ThreadView
        trial={buildTrial()}
        evidence={buildEvidence({ turns: withThirdTurn })}
        isLive
      />,
    );
    expect(Element.prototype.scrollTo).not.toHaveBeenCalled();

    // User scrolls back near the bottom -> auto-scroll resumes on next turn.
    setScrollGeometry(scrollContainer, {
      scrollHeight: 1200,
      clientHeight: 400,
      scrollTop: 780,
    });
    fireEvent.scroll(scrollContainer);

    const withFourthTurn = [
      ...withThirdTurn,
      buildTurn({
        turn: 3,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Second agent reply",
      }),
    ];
    rerender(
      <ThreadView
        trial={buildTrial()}
        evidence={buildEvidence({ turns: withFourthTurn })}
        isLive
      />,
    );
    expect(Element.prototype.scrollTo).toHaveBeenCalledTimes(1);
    expect(Element.prototype.scrollTo).toHaveBeenLastCalledWith({
      top: 1200,
      behavior: "smooth",
    });
  });

  it("renders truncated and interrupted indicators on turns", () => {
    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Wait, stop right there.",
        interrupted: true,
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Here is the complete breakdown of every segment...",
        truncated: true,
      }),
    ];

    render(
      <ThreadView
        trial={buildTrial()}
        evidence={buildEvidence({ turns })}
        isLive
      />,
    );

    expect(
      screen.getByText(THREAD_VIEW_COPY.interruptedLabel),
    ).toBeInTheDocument();
    expect(screen.getByTestId("turn-truncated-indicator")).toHaveTextContent(
      THREAD_VIEW_COPY.truncatedNotice,
    );
  });

  it("renders empty states for live and settled trials", () => {
    const { rerender } = render(
      <ThreadView trial={buildTrial()} evidence={buildEvidence()} isLive />,
    );

    expect(screen.getByTestId("thread-empty-state")).toHaveTextContent(
      THREAD_VIEW_COPY.emptyLiveTitle,
    );
    expect(screen.getByTestId("thread-live-status")).toHaveTextContent("Live");

    rerender(
      <ThreadView
        trial={buildTrial({
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        })}
        evidence={buildEvidence({ final: true })}
        isLive={false}
      />,
    );

    expect(screen.getByTestId("thread-empty-state")).toHaveTextContent(
      THREAD_VIEW_COPY.emptySettledTitle,
    );
    expect(screen.getByTestId("thread-live-status")).toHaveTextContent(
      "Closed",
    );
  });
});

describe("ThreadView inline tool calls and ToolCallCard expansion", () => {
  it("renders ok, pending, and error tool calls and expands into ToolCallCard and ToolResultCard", () => {
    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Rebook booking A-1745 to tomorrow.",
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Checking your booking and available flights now.",
        tool_calls: [
          {
            id: "tc_ok",
            name: "lookup_booking",
            status: LIVE_TOOL_CALL_STATUS.OK,
            latency_ms: 232,
            args_preview: '{"id":"A-1745"}',
            result_preview: '{"status":"confirmed","flight":"FA-402"}',
          },
          {
            id: "tc_pending",
            name: "search_flights",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
            latency_ms: null,
            args_preview: '{"route":"SFO-JFK"}',
            result_preview: "",
          },
          {
            id: "tc_error",
            name: "issue_voucher",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 142,
            args_preview: '{"amount":250}',
            result_preview: '{"error":"policy_limit_exceeded"}',
          },
        ],
      }),
    ];

    render(
      <ThreadView
        trial={buildTrial()}
        evidence={buildEvidence({ turns })}
        isLive
      />,
    );

    expect(screen.getByText("2 turns · 3 tools")).toBeInTheDocument();

    const okRow = screen.getByTestId("thread-tool-call-tc_ok");
    expect(okRow).toHaveAttribute("data-tool-status", LIVE_TOOL_CALL_STATUS.OK);
    expect(okRow).toHaveTextContent("lookup_booking");
    expect(okRow).toHaveTextContent("id A-1745");
    expect(okRow).toHaveTextContent("232 ms");

    const okTrigger = within(okRow).getByRole("button", {
      name: "lookup_booking (OK)",
    });
    expect(okTrigger).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(okTrigger);
    expect(okTrigger).toHaveAttribute("aria-expanded", "true");
    expect(
      within(okRow).getByRole("button", {
        name: THREAD_VIEW_COPY.toolArgsLabel,
      }),
    ).toHaveAttribute("aria-expanded", "true");
    expect(
      within(okRow).getByRole("button", {
        name: THREAD_VIEW_COPY.toolResultLabel,
      }),
    ).toHaveAttribute("aria-expanded", "true");
    expect(okRow).toHaveTextContent("FA-402");

    const pendingRow = screen.getByTestId("thread-tool-call-tc_pending");
    expect(pendingRow).toHaveAttribute(
      "data-tool-status",
      LIVE_TOOL_CALL_STATUS.PENDING,
    );
    expect(pendingRow).toHaveTextContent("search_flights");
    expect(pendingRow).toHaveTextContent("route SFO-JFK");
    expect(pendingRow).toHaveTextContent("Running");
    expect(pendingRow).not.toHaveTextContent("null ms");

    const pendingTrigger = within(pendingRow).getByRole("button", {
      name: "search_flights (Running)",
    });
    fireEvent.click(pendingTrigger);
    expect(pendingRow).toHaveTextContent(
      THREAD_VIEW_COPY.toolPendingResultPlaceholder,
    );

    const errorRow = screen.getByTestId("thread-tool-call-tc_error");
    expect(errorRow).toHaveAttribute(
      "data-tool-status",
      LIVE_TOOL_CALL_STATUS.ERROR,
    );
    expect(errorRow).toHaveTextContent("issue_voucher");
    expect(errorRow).toHaveTextContent("142 ms");
    expect(errorRow).toHaveTextContent("Error");

    const errorTrigger = within(errorRow).getByRole("button", {
      name: "issue_voucher (Error)",
    });
    fireEvent.click(errorTrigger);
    expect(errorRow).toHaveTextContent("policy_limit_exceeded");
  });

  it("renders tool-only turns cleanly and surfaces Failed here when the failed trial errored on a tool call", () => {
    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.AGENT,
        text: "",
        tool_calls: [
          {
            id: "tc_only_err",
            name: "charge_card",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 95,
            args_preview: '{"card_id":"c_1"}',
            result_preview: '{"error":"declined"}',
          },
        ],
      }),
    ];

    render(
      <ThreadView
        trial={buildTrial({
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.FAILED,
        })}
        evidence={buildEvidence({ turns, final: true })}
        isLive={false}
      />,
    );

    expect(screen.queryByTestId("thread-turn-0")).not.toBeInTheDocument();
    expect(screen.getByTestId("thread-flag-count")).toHaveTextContent("1 flag");
    expect(screen.getByTestId("turn-failed-here")).toHaveTextContent(
      "Failed here",
    );
    expect(
      screen.getByTestId("thread-tool-call-tc_only_err"),
    ).toBeInTheDocument();
  });

  it("shows only the error tool row without Failed here when the trial passed after recovering from a tool error", () => {
    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Check my booking A-1745.",
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "First lookup timed out; retrying via backup endpoint.",
        tool_calls: [
          {
            id: "tc_recovered_err",
            name: "lookup_booking",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 310,
            args_preview: '{"id":"A-1745"}',
            result_preview: '{"error":"temporary_timeout"}',
          },
          {
            id: "tc_retry_ok",
            name: "lookup_booking",
            status: LIVE_TOOL_CALL_STATUS.OK,
            latency_ms: 120,
            args_preview: '{"id":"A-1745"}',
            result_preview: '{"status":"confirmed"}',
          },
        ],
      }),
    ];

    render(
      <ThreadView
        trial={buildTrial({
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        })}
        evidence={buildEvidence({ turns, final: true })}
        isLive={false}
      />,
    );

    const errorRow = screen.getByTestId("thread-tool-call-tc_recovered_err");
    expect(errorRow).toHaveAttribute(
      "data-tool-status",
      LIVE_TOOL_CALL_STATUS.ERROR,
    );
    expect(errorRow).toHaveTextContent("Error");
    expect(screen.queryByTestId("thread-flag-count")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Next flag" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("turn-failed-here")).not.toBeInTheDocument();
  });
});

describe("ThreadView flags, Next flag navigation, and Failed here highlight", () => {
  it("flags the failing agent turn on a failed chat trial with 1 flag, Next flag, and Failed here", () => {
    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Hi, I need some help with my account, please.",
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Great, I have your account open.",
      }),
      buildTurn({
        turn: 2,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Great.",
      }),
      buildTurn({
        turn: 3,
        role: LIVE_TURN_ROLE.AGENT,
        text: "No problem — that is all done for you.",
      }),
    ];

    render(
      <ThreadView
        trial={buildTrial({
          persona_label: "Alan Whitfield",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.FAILED,
          ended_reason: {
            code: "caller_ended",
            domain: "agent",
            text: "Caller ended the conversation",
          },
        })}
        evidence={buildEvidence({ turns, final: true })}
        isLive={false}
      />,
    );

    expect(screen.getByTestId("thread-flag-count")).toHaveTextContent("1 flag");
    const nextFlagButton = screen.getByRole("button", { name: "Next flag" });
    expect(nextFlagButton).toBeInTheDocument();

    const failedTurn = screen.getByTestId("thread-turn-3");
    expect(
      within(failedTurn).getByTestId("turn-failed-here"),
    ).toHaveTextContent("Failed here");
    expect(
      within(screen.getByTestId("thread-turn-1")).queryByTestId(
        "turn-failed-here",
      ),
    ).not.toBeInTheDocument();

    Element.prototype.scrollIntoView.mockClear();
    fireEvent.click(nextFlagButton);
    expect(failedTurn).toHaveAttribute("data-flag-focused", "true");
    expect(Element.prototype.scrollIntoView).toHaveBeenCalledWith({
      block: "center",
      behavior: "smooth",
    });

    expect(screen.getByTestId("thread-ended-footer")).toHaveTextContent(
      "Caller ended the conversation",
    );
  });

  it("cycles across multiple flagged turns when Next flag is clicked and honors reduced motion", () => {
    mockPrefersReducedMotion.mockReturnValue(true);

    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Attempting first lookup.",
        tool_calls: [
          {
            id: "tc_1",
            name: "lookup_booking",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 110,
            args_preview: '{"id":"A-1"}',
            result_preview: '{"error":"timeout"}',
          },
        ],
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Please try again.",
      }),
      buildTurn({
        turn: 2,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Retrying booking search.",
        tool_calls: [
          {
            id: "tc_2",
            name: "search_flights",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 130,
            args_preview: '{"id":"A-1"}',
            result_preview: '{"error":"unavailable"}',
          },
        ],
      }),
    ];

    const { rerender } = render(
      <ThreadView
        trial={buildTrial({
          call_execution_id: "trial-1",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.FAILED,
        })}
        evidence={buildEvidence({ turns, final: true })}
        isLive={false}
      />,
    );

    expect(screen.getByTestId("thread-flag-count")).toHaveTextContent(
      "2 flags",
    );
    const nextFlagButton = screen.getByRole("button", { name: "Next flag" });
    const firstFlaggedTurn = screen.getByTestId("thread-turn-0");
    const secondFlaggedTurn = screen.getByTestId("thread-turn-2");

    Element.prototype.scrollIntoView.mockClear();
    fireEvent.click(nextFlagButton);
    expect(firstFlaggedTurn).toHaveAttribute("data-flag-focused", "true");
    expect(secondFlaggedTurn).not.toHaveAttribute("data-flag-focused");
    expect(Element.prototype.scrollIntoView).toHaveBeenLastCalledWith({
      block: "center",
      behavior: "auto",
    });

    fireEvent.click(nextFlagButton);
    expect(firstFlaggedTurn).not.toHaveAttribute("data-flag-focused");
    expect(secondFlaggedTurn).toHaveAttribute("data-flag-focused", "true");

    fireEvent.click(nextFlagButton);
    expect(firstFlaggedTurn).toHaveAttribute("data-flag-focused", "true");

    rerender(
      <ThreadView
        trial={buildTrial({
          call_execution_id: "trial-2",
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.FAILED,
        })}
        evidence={buildEvidence({ turns, final: true })}
        isLive={false}
      />,
    );
    expect(firstFlaggedTurn).not.toHaveAttribute("data-flag-focused");
  });

  it("does not flag agent turns for interrupted or unmeasured infrastructure endings", () => {
    const turns = [
      buildTurn({
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        text: "Hello?",
      }),
      buildTurn({
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        text: "Hi there, how can I help?",
      }),
    ];

    render(
      <ThreadView
        trial={buildTrial({
          state: LIVE_TRIAL_STATE.INTERRUPTED,
          verdict: null,
          ended_reason: {
            code: "user_canceled",
            domain: "infrastructure",
            text: "Stopped before the trial finished.",
          },
        })}
        evidence={buildEvidence({ turns, final: true })}
        isLive={false}
      />,
    );

    expect(screen.queryByTestId("thread-flag-count")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Next flag" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("turn-failed-here")).not.toBeInTheDocument();
    expect(screen.getByTestId("thread-ended-footer")).toHaveTextContent(
      "Stopped before the trial finished.",
    );
  });
});

describe("threadView.utils", () => {
  it("formats JSON and plain-text tool args previews cleanly", () => {
    expect(formatToolArgsSummary('{"id":"A-1745"}')).toBe("id A-1745");
    expect(formatToolArgsSummary('{"a":"one","b":2,"c":"ignored"}')).toBe(
      "a one · b 2",
    );
    expect(formatToolArgsSummary("plain args text")).toBe("plain args text");
    expect(formatToolArgsSummary("   ")).toBe("");
    expect(formatToolArgsSummary("{broken json")).toBe("{broken json");
  });

  it("parses JSON previews and preserves plain text", () => {
    expect(parsePreviewValue('{"ok":true}')).toEqual({ ok: true });
    expect(parsePreviewValue("raw text")).toBe("raw text");
    expect(parsePreviewValue(null)).toBe("");
  });

  it("computes initials, tool counts, turn ordering, transcript mapping, flagged indices, and ended footers", () => {
    expect(getPersonaInitials("Margaret Whitaker")).toBe("MW");
    expect(getPersonaInitials("Alex")).toBe("A");
    expect(getPersonaInitials("")).toBe("");

    const ordered = normalizeOrderedTurns([
      { turn: 2, role: LIVE_TURN_ROLE.CALLER, text: "second" },
      { turn: 0, role: LIVE_TURN_ROLE.CALLER, text: "zero" },
      { turn: 1, role: LIVE_TURN_ROLE.AGENT, text: "first" },
    ]);
    expect(ordered.map((turn) => turn.turn)).toEqual([0, 1, 2]);

    const mapped = mapLiveTurnsToTranscript(ordered);
    expect(mapped[0].role).toBe("customer");
    expect(mapped[0].originalRole).toBe(LIVE_TURN_ROLE.CALLER);
    expect(mapped[1].role).toBe(LIVE_TURN_ROLE.AGENT);

    expect(
      countToolCalls([
        { tool_calls: [{ id: "1" }, { id: "2" }] },
        { tool_calls: [] },
        { tool_calls: [{ id: "3" }] },
      ]),
    ).toBe(3);

    expect(
      getFlaggedTurnIndices(
        [
          { role: LIVE_TURN_ROLE.CALLER, tool_calls: [] },
          { role: LIVE_TURN_ROLE.AGENT, tool_calls: [] },
          { role: LIVE_TURN_ROLE.CALLER, tool_calls: [] },
        ],
        { verdict: LIVE_TRIAL_VERDICT.FAILED },
      ),
    ).toEqual([1]);

    // Passed trial with a recovered tool error must not be flagged.
    expect(
      getFlaggedTurnIndices(
        [
          {
            role: LIVE_TURN_ROLE.AGENT,
            tool_calls: [{ id: "1", status: LIVE_TOOL_CALL_STATUS.ERROR }],
          },
        ],
        { verdict: LIVE_TRIAL_VERDICT.PASSED },
      ),
    ).toEqual([]);

    expect(
      resolveEndedFooter(
        buildTrial({
          state: LIVE_TRIAL_STATE.INTERRUPTED,
          ended_reason: {
            code: "provider_rate_limited",
            domain: "connectivity",
            text: "Paused while provider rate limit clears.",
          },
        }),
        buildEvidence({ final: false }),
        false,
      ),
    ).toEqual({
      label: "Paused while provider rate limit clears.",
      code: "provider_rate_limited",
      tone: "warning",
    });
  });

  it("renders a loading state instead of 0 turns or 'No messages captured' while trial evidence is pending", () => {
    const doneTrial = buildTrial({
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.FAILED,
      persona_label: "Affected customer 4",
      turn_count: 2,
    });

    const { rerender } = render(
      <ThreadView
        trial={doneTrial}
        evidence={null}
        isLive={false}
        isLoading
        isFetching
      />,
    );

    expect(screen.getByTestId("thread-loading")).toBeInTheDocument();
    expect(screen.getByText("Loading conversation…")).toBeInTheDocument();
    expect(screen.queryByText("0 turns")).toBeNull();
    expect(
      screen.queryByText("No messages captured for this conversation."),
    ).toBeNull();
    expect(screen.queryByTestId("thread-ended-footer")).toBeNull();

    rerender(
      <ThreadView
        trial={doneTrial}
        evidence={buildEvidence({ turns: [], final: true })}
        isLive={false}
        isLoading={false}
        isFetching={false}
      />,
    );

    expect(screen.queryByTestId("thread-loading")).toBeNull();
    expect(
      screen.getByText("No messages captured for this conversation."),
    ).toBeInTheDocument();
  });

  it("renders an error alert with retry button instead of empty copy when evidence fails with nothing cached", () => {
    const onRetryEvidence = vi.fn();
    const doneTrial = buildTrial({
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.FAILED,
      turn_count: 2,
    });

    render(
      <ThreadView
        trial={doneTrial}
        evidence={null}
        isLive={false}
        isLoading={false}
        isFetching={false}
        isEvidenceError
        onRetryEvidence={onRetryEvidence}
      />,
    );

    expect(screen.getByTestId("thread-evidence-error")).toBeInTheDocument();
    expect(
      screen.getByText("Couldn't load conversation"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No messages captured for this conversation."),
    ).toBeNull();
    expect(screen.queryByText("0 turns")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(onRetryEvidence).toHaveBeenCalledTimes(1);
  });

  it("renders the loading state on the first render tick when trial is selected and evidence is still null before isFetching turns true", () => {
    const runningTrial = buildTrial({
      state: LIVE_TRIAL_STATE.RUNNING,
      turn_count: 0,
    });

    render(
      <ThreadView
        trial={runningTrial}
        evidence={null}
        isLive
        isLoading={false}
        isFetching={false}
        isEvidenceError={false}
      />,
    );

    expect(screen.getByTestId("thread-loading")).toBeInTheDocument();
    expect(screen.getByText("Loading conversation…")).toBeInTheDocument();
    expect(screen.queryByText("0 turns")).toBeNull();
    expect(
      screen.queryByText("No messages captured for this conversation."),
    ).toBeNull();
  });
});
