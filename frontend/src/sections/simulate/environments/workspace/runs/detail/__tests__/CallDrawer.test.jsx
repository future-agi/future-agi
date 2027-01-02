import { afterEach, describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// The chat drawer's data hook is mocked so the render asserts the drawer wiring
// against a fixed CallDetail rather than the network. `isVoiceCall` (the routing
// decision under test) stays real — it lives in its own `callRouting` module.
const useCallDetail = vi.fn();
const useCallExecutionV3Detail = vi.fn();
const useCallTraces = vi.fn(() => ({
  projectId: null,
  traces: [],
  isError: false,
}));
const useHasWorkers = vi.fn(() => true);
const useTrialRoutes = vi.fn(() => ({ data: undefined }));
vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCallDetail: (...a) => useCallDetail(...a),
    useCallExecutionV3Detail: (...a) => useCallExecutionV3Detail(...a),
    useCallTraces: (...a) => useCallTraces(...a),
    useHasWorkers: (...a) => useHasWorkers(...a),
    useTrialRoutes: (...a) => useTrialRoutes(...a),
  };
});

// Your own verdicts on a call's graders: the reads and writes, not the control.
const setVerdict = vi.fn();
vi.mock(
  "src/api/simulate-environments/runCalibration",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useVerdictOverrides: () => ({ data: [] }),
    useSetVerdictOverride: () => ({ mutate: setVerdict, isPending: false }),
    useClearVerdictOverride: () => ({ mutate: vi.fn(), isPending: false }),
  }),
);
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canRun: true, canEdit: true }),
}));

// The voice branch reuses the real product drawer; stub it to a marker so the
// test proves the routing without mounting the heavy component (imagine store,
// saved views, share dialog).
vi.mock("src/components/VoiceDetailDrawerV2", () => ({
  default: ({
    data,
    onPrev,
    onNext,
    hasPrev,
    hasNext,
    hidePathTabs,
    showFixWithFalcon,
    hideAnnotationTab,
    hideStatusChip,
    leftPanelTabs,
    leftPanelTab,
    onLeftPanelTabChange,
    wide,
    isLoading,
    headerLeading,
  }) => (
    <div
      data-testid="voice-drawer"
      data-status={data?.status}
      data-loading={String(!!isLoading)}
      data-wide={String(!!wide)}
      data-left-tabs={(leftPanelTabs ?? []).map((tab) => tab.label).join(",")}
      data-hide-path-tabs={String(!!hidePathTabs)}
      data-show-fix-with-falcon={String(showFixWithFalcon)}
      data-hide-annotation-tab={String(!!hideAnnotationTab)}
      data-hide-status-chip={String(!!hideStatusChip)}
      data-eval-statuses={JSON.stringify(
        Object.fromEntries(
          Object.entries(data?.eval_metrics ?? {}).map(([id, row]) => [
            id,
            row?.status ?? null,
          ]),
        ),
      )}
    >
      {headerLeading}
      voice:{data?.id}:{data?.transcript?.map((turn) => turn.content).join("|")}
      <button type="button" onClick={() => onLeftPanelTabChange("workers")}>
        choose participants
      </button>
      <button type="button" onClick={() => onLeftPanelTabChange("traces")}>
        choose traces
      </button>
      <button type="button" onClick={() => onLeftPanelTabChange("verdicts")}>
        choose verdicts
      </button>
      {leftPanelTabs?.find((tab) => tab.value === leftPanelTab)?.content}
      <button type="button" onClick={onPrev} disabled={!hasPrev}>
        prev
      </button>
      <button type="button" onClick={onNext} disabled={!hasNext}>
        next
      </button>
    </div>
  ),
}));

// Remembers the call it mounted for, so a panel reused across calls shows up.
vi.mock("../CallWorkersPanel", async () => {
  const { useState } = await import("react");
  return {
    default: function WorkersPanelStub({ callExecutionId, callStartedAt }) {
      const [mountedFor] = useState(callExecutionId);
      return (
        <div
          data-testid="workers-panel"
          data-call-started={callStartedAt ?? ""}
        >
          {mountedFor}
        </div>
      );
    },
  };
});

vi.mock("../CallTracesPanel", () => ({
  default: ({
    projectId,
    traces,
    isError,
    callExecutionId,
    isCallLive,
    runCompletedAt,
    onPoll,
  }) => (
    <div
      data-testid="call-traces"
      data-project-id={projectId ?? ""}
      data-count={traces.length}
      data-error={String(isError)}
      data-call-id={callExecutionId ?? ""}
      data-call-live={String(Boolean(isCallLive))}
      data-run-completed-at={runCompletedAt ?? ""}
      data-has-poll={String(Boolean(onPoll))}
    />
  ),
}));

const { default: CallDrawer } = await import("../CallDrawer");
const { mapCallDetail } = await import(
  "src/api/simulate-environments/runDetail"
);
const { mapCallRow } = await import("src/api/simulate-environments/runCalls");
const { isVoiceCall } = await import("../callRouting");
const { callRowOutcome } = await import("../trace/traceTable.constants");

// Built through the REAL `mapCallDetail`, from a raw `call-executions/{id}/`
// body shaped the way the backend actually sends it, rather than
// hand-writing the CallDetail view-model literal — a hand-written literal
// exercises nothing about the mapper itself, so this closes that gap.
const RAW_CHAT_PAYLOAD = {
  id: "chat-1",
  simulation_call_type: "text",
  provider: "openai",
  duration: 30,
  transcript: [
    {
      speaker_role: "agent",
      content: "Refund issued.",
      tool_calls: [{ function: { name: "issue_refund" } }],
    },
    { speaker_role: "customer", content: "thanks" },
  ],
  turn_count: 2,
  avg_agent_latency: 800,
  agent_talk_percentage: 50,
  total_tokens: 1200,
  call_summary: "ok",
  eval_metrics: {
    e1: {
      name: "Refund correctness",
      value: "Failed",
      type: "Pass/Fail",
      reason: "wrong amount",
      removed: false,
    },
    // Removed AND failing: this is the verdict that must surface with a
    // "Removed" marker wherever the call's verdicts render — the banner
    // included. A removed-but-passing verdict wouldn't hit the banner at
    // all, so it can't stand in for that case.
    e2: {
      name: "no_misselling",
      value: "Failed",
      type: "Pass/Fail",
      reason: "flagged upsell",
      removed: true,
    },
  },
};

const CHAT_DETAIL = mapCallDetail(RAW_CHAT_PAYLOAD);

// `chatTask.evalResults` is the list-derived fallback slot
// (`ChatCallDrawer.jsx`'s `callDetail?.evalResults ?? task.evalResults ?? []`),
// which in production is filled by `mapCallRow` (`runCalls.js`) — a
// different mapper than `mapCallDetail` above. Routing the SAME raw
// `eval_metrics` through the real `mapCallRow` exercises that mapper too,
// rather than just reusing `mapCallDetail`'s output.
const LIST_EVAL_COLUMNS = [
  { id: "e1", type: "evaluation" },
  { id: "e2", type: "evaluation" },
];

const chatTask = {
  id: "chat-1",
  scenario: "Refund a double charge",
  persona: "Impatient caller",
  status: "failed",
  simulationCallType: "text",
  turns: 2,
  provider: "openai",
  evalResults: mapCallRow(RAW_CHAT_PAYLOAD, LIST_EVAL_COLUMNS).evalResults,
};

describe("isVoiceCall", () => {
  it("routes on the per-call type first, then the run-level agentType", () => {
    expect(isVoiceCall({ simulationCallType: "text" }, "voice")).toBe(false);
    expect(isVoiceCall({ simulationCallType: "voice" }, "text")).toBe(true);
    expect(isVoiceCall({ simulationCallType: null }, "voice")).toBe(true);
    expect(isVoiceCall({ simulationCallType: null }, "text")).toBe(false);
  });
});

describe("CallDrawer — trial picker", () => {
  it("lists a multi-agent call's trials from its trial routes, and opens one that is off the table's page", async () => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    useHasWorkers.mockReturnValue(true);
    useTrialRoutes.mockReturnValue({
      data: {
        trials: [
          { number: 1, call_execution_id: "chat-1", result: "passed" },
          { number: 2, call_execution_id: "off-page", result: "failed" },
        ],
      },
    });
    const onOpenTrial = vi.fn();
    render(
      <CallDrawer
        task={{ ...chatTask, sourceScenarioKey: "refund" }}
        executionId="ex1"
        trials={[{ id: "chat-1", trialIndex: 1, status: "passed" }]}
        onPickTrial={vi.fn()}
        onOpenTrial={onOpenTrial}
        agentType="text"
        onClose={() => {}}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Trial 2, Failed" }));
    expect(onOpenTrial).toHaveBeenCalledWith("off-page", null);
    useTrialRoutes.mockReturnValue({ data: undefined });
  });
});

describe("CallDrawer — chat branch", () => {
  it("renders the ported drawer with transcript, analytics and the failed-eval banner", async () => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);

    // Header paints from the row.
    expect(screen.getByText(/Conversation ID/)).toBeInTheDocument();
    // Transcript (left pane, default) — the agent turn and its inline tool call.
    expect(screen.getByText("Refund issued.")).toBeInTheDocument();
    expect(screen.getByText(/issue_refund/)).toBeInTheDocument();
    // Analytics (right pane, default) — real tokens from the detail.
    expect(screen.getByText("1,200")).toBeInTheDocument();
    // The failed eval surfaces as a banner without switching tabs.
    expect(screen.getByText(/Refund correctness failed/)).toBeInTheDocument();
  });

  it("shows the per-eval score + reason on the Evals tab", async () => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    const user = userEvent.setup();
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);

    // The reason shows once in the failed-eval banner already.
    expect(screen.getAllByText("wrong amount")).toHaveLength(1);
    await user.click(screen.getByRole("tab", { name: /Evals \(2\)/ }));
    // The header's outcome, the status chip and the two failed evals.
    expect(screen.getAllByText("Failed")).toHaveLength(4);
    expect(screen.queryByText("0%")).not.toBeInTheDocument();
    expect(screen.queryByText("Fix with AI")).not.toBeInTheDocument();
    expect(screen.queryByText("Add Evals")).not.toBeInTheDocument();
    await user.click(screen.getByText("Refund correctness"));
    // The expanded eval adds its explanation — banner + drawer = two.
    expect(screen.getAllByText("wrong amount")).toHaveLength(2);
  });

  it("shows utterance-level error localization when a chat eval is expanded", async () => {
    const callDetail = mapCallDetail({
      ...RAW_CHAT_PAYLOAD,
      eval_metrics: {
        e1: {
          name: "Conversation quality",
          value: "Failed",
          type: "Pass/Fail",
          reason: "The assistant contradicted itself.",
          error_localizer: true,
          error_localizer_status: "completed",
          selected_input_key: "conversation",
          input_data: {
            conversation:
              "Customer: Can you refund it?\nAgent: I cannot.\nAgent: Your refund is complete.",
          },
          input_types: { conversation: "text" },
          error_analysis: {
            conversation: [
              {
                orgSen: { startIdx: 51, endIdx: 81 },
                reason: "This utterance contradicts the prior response.",
              },
            ],
          },
        },
      },
    });
    useCallDetail.mockReturnValue({ callDetail, isLoading: false });
    const user = userEvent.setup();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <CallDrawer task={chatTask} agentType="text" onClose={() => {}} />
      </QueryClientProvider>,
    );

    await user.click(screen.getByRole("tab", { name: /Evals \(1\)/ }));
    await user.click(screen.getByText("Conversation quality"));

    expect(screen.getByText("Possible Error")).toBeInTheDocument();
    expect(screen.getByText(": Your refund is complete.")).toBeInTheDocument();
  });

  it("does not mount the product voice drawer for a chat call", () => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);
    expect(screen.queryByTestId("voice-drawer")).toBeNull();
  });

  it("still lists the verdict of an eval that was removed, marked, everywhere call details render it", async () => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    const user = userEvent.setup();
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);

    // The removed eval also failed, so it surfaces in the banner too —
    // marked there, same as the Evals tab row.
    expect(screen.getByText(/no_misselling failed/)).toBeInTheDocument();
    expect(screen.getAllByText("Removed")).toHaveLength(1);
    // An e2e test locates the marker by id — assert it renders alongside
    // the text, not just the text.
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(1);

    await user.click(screen.getByRole("tab", { name: /Evals \(2\)/ }));

    expect(screen.getByText("no_misselling")).toBeInTheDocument();
    // Marked in both the banner and the Evals tab row now.
    expect(screen.getAllByText("Removed")).toHaveLength(2);
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(2);
    // The live failing eval never gets a marker in either place — the total
    // stays at exactly 2 (one per surface, both for the removed eval only).
    expect(screen.getByText(/Refund correctness failed/)).toBeInTheDocument();
  });

  it("marks a removed verdict on the list-derived fallback too, while the call detail hasn't loaded (or never does)", async () => {
    // `useCallDetail` returns no detail yet — the drawer falls back to
    // `task.evalResults`, which is what `runCalls.js`'s `mapCallRow` built
    // from the run's call-list rows. If that mapper ever drops `removed`
    // again, this is the test that catches it: `chatTask.evalResults` is
    // built through the REAL `mapCallRow` from the same raw `eval_metrics`
    // `CHAT_DETAIL` uses, so both paths are genuinely exercised, not just
    // asserted to agree.
    useCallDetail.mockReturnValue({ callDetail: null, isLoading: false });
    const user = userEvent.setup();
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);

    expect(screen.getByText(/no_misselling failed/)).toBeInTheDocument();
    expect(screen.getAllByText("Removed")).toHaveLength(1);
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(1);

    await user.click(screen.getByRole("tab", { name: /Evals \(2\)/ }));
    expect(screen.getAllByText("Removed")).toHaveLength(2);
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(2);
  });
});

// The chat drawer's verdict list is `callDetail?.evalResults ?? task.evalResults`,
// and `task.evalResults` is built by `mapCallRow` from the run-detail list
// endpoint's own payload. So whether a removed eval's stored verdict can be
// seen while the call-details request is still in flight depends on that
// endpoint keeping the verdict AND its `column_order` entry — the backend
// change this fixture is shaped after. Everything below the fixture is the
// production path: the same column filter `useRunCalls` applies, the real
// `mapCallRow`, the real drawer.
describe("CallDrawer — chat prev/next", () => {
  const renderChat = (props = {}) => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    return render(
      <CallDrawer
        task={chatTask}
        agentType="text"
        onClose={() => {}}
        {...props}
      />,
    );
  };

  it("steps with the header arrows, like the voice drawer", async () => {
    const user = userEvent.setup();
    const onPrev = vi.fn();
    const onNext = vi.fn();
    renderChat({ hasPrev: true, hasNext: false, onPrev, onNext });

    expect(
      screen.getByRole("button", { name: "Next conversation (↓)" }),
    ).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Previous conversation (↑)" }),
    );
    expect(onPrev).toHaveBeenCalledTimes(1);
    expect(onNext).not.toHaveBeenCalled();
  });

  it("steps with the arrow keys, but not while typing", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    const onPrev = vi.fn();
    renderChat({ hasPrev: true, hasNext: true, onPrev, onNext });

    await user.keyboard("{ArrowDown}");
    expect(onNext).toHaveBeenCalledTimes(1);
    await user.keyboard("{ArrowUp}");
    expect(onPrev).toHaveBeenCalledTimes(1);

    // A key typed into a field (the drawer traps focus, so dispatch on it).
    const input = document.createElement("input");
    document.body.appendChild(input);
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(onNext).toHaveBeenCalledTimes(1);
    input.remove();
  });

  it.each([
    ["the transcript", () => screen.getByText("Refund issued.")],
    ["the analytics pane", () => screen.getByText("Words")],
  ])("leaves ↑/↓ to scroll %s instead of stepping", (_pane, target) => {
    const onNext = vi.fn();
    const onPrev = vi.fn();
    renderChat({ hasPrev: true, hasNext: true, onPrev, onNext });

    // fireEvent returns false when the default (the browser's scroll) was
    // prevented.
    expect(fireEvent.keyDown(target(), { key: "ArrowDown" })).toBe(true);
    expect(fireEvent.keyDown(target(), { key: "ArrowUp" })).toBe(true);
    expect(onNext).not.toHaveBeenCalled();
    expect(onPrev).not.toHaveBeenCalled();
  });

  it("says conversation, not call — this is a chat", () => {
    useCallDetail.mockReturnValue({
      callDetail: { ...CHAT_DETAIL, turns: [] },
      isLoading: false,
    });
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);
    expect(
      screen.getByText("No messages captured for this conversation."),
    ).toBeInTheDocument();
  });

  it("disables both arrows when nothing is passed", () => {
    renderChat();
    expect(
      screen.getByRole("button", { name: "Previous conversation (↑)" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Next conversation (↓)" }),
    ).toBeDisabled();
  });
});

describe("CallDrawer — the run-detail endpoint's removed verdicts, through to the drawer", () => {
  // One page of `GET /simulate/test-executions/{id}/`, exactly as the widened
  // endpoint sends it: the removed evaluation keeps its column in
  // `column_order`, and its stored verdict rides along on the row marked
  // `removed: true`.
  const RUN_DETAIL_PAGE = {
    count: 1,
    column_order: [
      { id: "call_details", type: "call_details", column_name: "Call Details" },
      {
        id: "eval-live",
        type: "evaluation",
        column_name: "Refund correctness",
        eval_config: { output: "Pass/Fail" },
      },
      {
        id: "eval-removed",
        type: "evaluation",
        column_name: "no_misselling",
        eval_config: { output: "Pass/Fail" },
      },
    ],
    results: [
      {
        id: "chat-9",
        status: "completed",
        simulation_call_type: "text",
        provider: "openai",
        turn_count: 2,
        scenario: "Refund a double charge",
        customer_name: "Impatient caller",
        eval_metrics: {
          "eval-live": {
            name: "Refund correctness",
            value: "Failed",
            type: "Pass/Fail",
            reason: "wrong amount",
            removed: false,
          },
          "eval-removed": {
            name: "no_misselling",
            value: "Failed",
            type: "Pass/Fail",
            reason: "flagged upsell",
            removed: true,
          },
        },
      },
    ],
  };

  // The same derivation `useRunCalls` performs on that payload.
  const taskFromPage = (page) => {
    const evalColumns = page.column_order.filter(
      (c) => c.type === "evaluation",
    );
    return mapCallRow(page.results[0], evalColumns);
  };

  it("shows a removed eval's stored verdict, marked, from the run-detail payload alone while the call-details request is still pending", async () => {
    // Pending, not failed: this is the ordinary first paint of the drawer,
    // where the only verdicts it has are the list's.
    useCallDetail.mockReturnValue({ callDetail: null, isLoading: true });
    const user = userEvent.setup();
    render(
      <CallDrawer
        task={taskFromPage(RUN_DETAIL_PAGE)}
        agentType="text"
        onClose={() => {}}
      />,
    );

    // The removed eval also failed, so it reaches the banner as well as the
    // Evals tab — marked in both, by the test id an e2e flow locates.
    expect(screen.getByText(/no_misselling failed/)).toBeInTheDocument();
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(1);

    await user.click(screen.getByRole("tab", { name: /Evals \(2\)/ }));

    expect(screen.getByText("no_misselling")).toBeInTheDocument();
    await user.click(screen.getByText("no_misselling"));
    // The stored reason is shown in the banner and expanded eval row.
    expect(screen.getAllByText("flagged upsell")).toHaveLength(2);
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(2);
    // The live failing eval is listed too, and never marked — the total stays
    // at one marker per surface, for the removed eval only.
    expect(screen.getByText(/Refund correctness failed/)).toBeInTheDocument();
  });

  // The half of the fixture that is the backend's to keep: drop the removed
  // eval's column from `column_order` and the verdict never reaches the
  // drawer at all, however faithfully the row carries it.
  it("loses that verdict entirely when the endpoint drops the removed eval's column", () => {
    useCallDetail.mockReturnValue({ callDetail: null, isLoading: true });
    const withoutColumn = {
      ...RUN_DETAIL_PAGE,
      column_order: RUN_DETAIL_PAGE.column_order.filter(
        (c) => c.id !== "eval-removed",
      ),
    };
    render(
      <CallDrawer
        task={taskFromPage(withoutColumn)}
        agentType="text"
        onClose={() => {}}
      />,
    );

    expect(screen.queryByText(/no_misselling failed/)).toBeNull();
    expect(screen.queryByTestId("removed-eval-marker")).toBeNull();
    // The live eval still comes through — only the removed column is gone.
    expect(screen.getByText(/Refund correctness failed/)).toBeInTheDocument();
  });
});

describe("CallDrawer — chat evals that have no verdict", () => {
  const scoringPayload = {
    ...RAW_CHAT_PAYLOAD,
    eval_metrics: { cfg_t: {}, cfg_f: {} },
    evaluations: [
      {
        id: "cfg_t",
        name: "Resolution",
        value: null,
        reason: "Scoring timed out: no progress for 10 minutes.",
        status: "timed_out",
      },
      {
        id: "cfg_f",
        name: "Policy",
        value: null,
        reason: "Model quota hit",
        status: "failed",
      },
    ],
  };

  it("lists a timed-out and a failed eval from the call detail", async () => {
    useCallDetail.mockReturnValue({
      callDetail: mapCallDetail(scoringPayload),
      isLoading: false,
    });
    const user = userEvent.setup();
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);
    await user.click(screen.getByRole("tab", { name: /Evals \(2\)/ }));
    expect(screen.getByText("Timed out")).toBeInTheDocument();
    expect(screen.getByText("Error")).toBeInTheDocument();
  });

  it("marks a failed eval from the list row while the detail loads", async () => {
    useCallDetail.mockReturnValue({ callDetail: null, isLoading: true });
    const user = userEvent.setup();
    const task = {
      ...chatTask,
      evalResults: mapCallRow(scoringPayload, [
        { id: "cfg_t", type: "evaluation" },
        { id: "cfg_f", type: "evaluation" },
      ]).evalResults,
    };
    render(<CallDrawer task={task} agentType="text" onClose={() => {}} />);
    await user.click(screen.getByRole("tab", { name: /Evals \(2\)/ }));
    expect(screen.getByText("Timed out")).toBeInTheDocument();
    expect(screen.getByText("Error")).toBeInTheDocument();
  });
});

describe("CallDrawer — voice branch", () => {
  it("times a voice call's participants from the call's start, so a step seeks the recording to its moment", async () => {
    const user = userEvent.setup();
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "v-start",
        transcript: [],
        evaluations: [],
        start_time: "2026-09-29T11:35:29.394000Z",
      },
      isPending: false,
    });
    useHasWorkers.mockReturnValue(true);
    render(
      <CallDrawer
        task={{ id: "v-start", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    await user.click(
      screen.getByRole("button", { name: "choose participants" }),
    );
    expect(screen.getByTestId("workers-panel")).toHaveAttribute(
      "data-call-started",
      "2026-09-29T11:35:29.394000Z",
    );
  });

  it("keeps a multi-agent call's width while the next call's record loads", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "v1", transcript: [], evaluations: [] },
      isPending: false,
    });
    useHasWorkers.mockReturnValue(true);
    const { rerender } = render(
      <CallDrawer
        task={{ id: "v1", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-wide",
      "true",
    );
    useHasWorkers.mockReturnValue(undefined);
    rerender(
      <CallDrawer
        task={{ id: "v2", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-wide",
      "true",
    );
    useHasWorkers.mockReturnValue(true);
  });

  it("says why a held voice trial was not graded above the voice drawer", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-held", transcript: [], evaluations: [] },
      isPending: false,
    });
    const reason =
      "Inconclusive, a problem of the scenario, not the agent: Rebuild the environment to enforce them.";
    render(
      <CallDrawer
        task={{
          id: "voice-held",
          simulationCallType: "voice",
          outcomeReason: reason,
        }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getByText(reason)).toBeInTheDocument();
    expect(screen.getByTestId("voice-drawer")).toBeInTheDocument();
  });

  it("shows a call the usage limit refused as Not started, not Error or failed", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-refused", status: "failed", transcript: [] },
      isPending: false,
    });
    render(
      <CallDrawer
        task={{
          id: "voice-refused",
          simulationCallType: "voice",
          status: "error",
          failureCode: "usage_exhausted",
        }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    const drawer = screen.getByTestId("voice-drawer");
    expect(drawer).toHaveAttribute("data-status", "Not started");
    expect(drawer).toHaveTextContent("Not started · Not charged");
    expect(drawer).not.toHaveTextContent("Error");
  });

  it("heads an errored call with its outcome and hides the lifecycle Status chip", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "voice-errored",
        status: "completed",
        outcome: "error",
        transcript: [],
      },
      isPending: false,
    });
    const task = {
      id: "voice-errored",
      simulationCallType: "voice",
      status: "error",
      executionStatus: "completed",
    };
    render(<CallDrawer task={task} agentType="voice" onClose={() => {}} />);
    const drawer = screen.getByTestId("voice-drawer");
    expect(drawer).toHaveAttribute("data-hide-status-chip", "true");
    expect(callRowOutcome(task).label).toBe("Error");
    expect(drawer).toHaveTextContent(callRowOutcome(task).label);
    expect(drawer).not.toHaveTextContent(/completed/i);
  });

  it("hands the voice drawer each unscored eval's status", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "voice-s",
        transcript: [],
        eval_metrics: { cfg_t: {}, cfg_ok: { name: "Tone", value: 0.9 } },
        evaluations: [
          {
            id: "cfg_t",
            name: "Resolution",
            reason: "late",
            status: "timed_out",
          },
          { id: "cfg_p", name: "Policy", reason: "", status: "pending" },
          { id: "cfg_ok", name: "Tone", score: 0.9, status: "succeeded" },
        ],
      },
      isPending: false,
    });
    render(
      <CallDrawer
        task={{ id: "voice-s", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(
      JSON.parse(screen.getByTestId("voice-drawer").dataset.evalStatuses),
    ).toEqual({ cfg_t: "timed_out", cfg_ok: null, cfg_p: "pending" });
  });

  it("routes a voice call to the real product voice drawer, fed the call detail", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "voice-1",
        scenario_id: "s1",
        transcript: [
          { content: "Checking.", start_time_seconds: 0 },
          { content: "Found it.", start_time_seconds: 10 },
        ],
        function_calls: [
          {
            name: "lookup_order",
            arguments: { order_id: "AB-1" },
            result: { status: "shipped" },
            duration_ms: 309,
            start_time_seconds: 5,
          },
          { name: "untimed_tool", at: 0 },
        ],
      },
      isPending: false,
    });
    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getByTestId("voice-drawer")).toHaveTextContent(
      "voice:voice-1",
    );
    // Checklist and Graph have no data behind them on an environment run yet.
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-hide-path-tabs",
      "true",
    );
    // Fix with AI isn't wired into the environment flow yet.
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-show-fix-with-falcon",
      "false",
    );
    // Nor is annotation: no Annotations tab, so no "Add Label" dead end.
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-hide-annotation-tab",
      "true",
    );
    expect(screen.getByTestId("voice-drawer")).toHaveTextContent(
      "Function call · lookup_order · 309ms",
    );
    expect(screen.getByTestId("voice-drawer")).toHaveTextContent(
      'args: {"order_id":"AB-1"}',
    );
    expect(screen.getByTestId("voice-drawer")).toHaveTextContent(
      'result: {"status":"shipped"}',
    );
    const timeline = screen.getByTestId("voice-drawer").textContent;
    expect(timeline.indexOf("Checking.")).toBeLessThan(
      timeline.indexOf("lookup_order"),
    );
    expect(timeline.indexOf("lookup_order")).toBeLessThan(
      timeline.indexOf("Found it."),
    );
    expect(timeline.indexOf("Found it.")).toBeLessThan(
      timeline.indexOf("untimed_tool"),
    );
  });

  // The call detail's own shape: stored `eval_metrics` keyed by evaluator, and
  // the canonical `evaluations` rows (CallExecutionDetailSerializer).
  const GRADED_VOICE_CALL = {
    id: "voice-graded",
    transcript: [],
    eval_metrics: {
      "cfg-1": {
        name: "Refund correctness",
        value: "Failed",
        type: "Pass/Fail",
        reason: "wrong amount",
        removed: false,
      },
    },
    evaluations: [],
  };
  const renderGraded = ({ reviewable, data = GRADED_VOICE_CALL }) => {
    useCallExecutionV3Detail.mockReturnValue({ data, isPending: false });
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <CallDrawer
          task={{ id: "voice-graded", simulationCallType: "voice" }}
          executionId="exec-1"
          agentType="voice"
          reviewable={reviewable}
          onClose={() => {}}
        />
      </QueryClientProvider>,
    );
  };

  it("lets you set your own verdict on each grader of a finished run's voice call", async () => {
    const user = userEvent.setup();
    renderGraded({ reviewable: true });
    expect(screen.getByTestId("voice-drawer").dataset.leftTabs).toContain(
      "Verdicts",
    );

    await user.click(screen.getByRole("button", { name: "choose verdicts" }));
    const row = await screen.findByTestId("verdict-row-cfg-1");
    expect(row).toHaveTextContent("Refund correctness");
    expect(row).toHaveTextContent("Grader: Failed");
    await user.click(within(row).getByRole("button", { name: "Fail" }));
    expect(setVerdict).toHaveBeenCalledWith(
      expect.objectContaining({
        callId: "voice-graded",
        graderKey: "cfg-1",
        verdict: "fail",
      }),
      expect.anything(),
    );
  });

  it("has no Verdicts tab on an unfinished run, or on a call no grader read", () => {
    const { unmount } = renderGraded({ reviewable: false });
    expect(screen.getByTestId("voice-drawer").dataset.leftTabs).not.toContain(
      "Verdicts",
    );
    unmount();
    renderGraded({
      reviewable: true,
      data: { ...GRADED_VOICE_CALL, eval_metrics: {} },
    });
    expect(screen.getByTestId("voice-drawer").dataset.leftTabs).not.toContain(
      "Verdicts",
    );
  });

  it("hands prev/next to the product voice drawer", async () => {
    const user = userEvent.setup();
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-2", transcript: [] },
      isPending: false,
    });
    const onPrev = vi.fn();
    const onNext = vi.fn();
    render(
      <CallDrawer
        task={{ id: "voice-2", simulationCallType: "voice" }}
        agentType="voice"
        hasPrev
        hasNext={false}
        onPrev={onPrev}
        onNext={onNext}
        onClose={() => {}}
      />,
    );

    expect(screen.getByRole("button", { name: "next" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "prev" }));
    expect(onPrev).toHaveBeenCalledTimes(1);
    expect(onNext).not.toHaveBeenCalled();
  });

  it("disables both arrows when nothing is passed (the header defaults them on)", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-3", transcript: [] },
      isPending: false,
    });
    render(
      <CallDrawer
        task={{ id: "voice-3", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(screen.getByRole("button", { name: "prev" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "next" })).toBeDisabled();
  });
});

describe("CallDrawer — the call's traces", () => {
  const ROWS = [{ traceId: "trace-1", name: "book_ride" }];

  afterEach(() => {
    useHasWorkers.mockReturnValue(true);
    useCallTraces.mockReturnValue({
      projectId: null,
      traces: [],
      isError: false,
    });
  });

  it("says why a voice call kept no transcript, from the server's reason", () => {
    useHasWorkers.mockReturnValue(false);
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "voice-1",
        transcript: [],
        processing_skipped: true,
        processing_skip_reason: "Call transcript is unavailable.",
      },
      isPending: false,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(
      screen.getByText("Call transcript is unavailable."),
    ).toBeInTheDocument();
  });

  it("gives a voice call no World state tab while actors are off", () => {
    useHasWorkers.mockReturnValue(false);
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [], actors_enabled: false },
      isPending: false,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs",
    );
  });

  it("gives a voice call with shared records a World state tab while actors are off", () => {
    useHasWorkers.mockReturnValue(false);
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "voice-1",
        transcript: [],
        actors_enabled: false,
        trial_state: {
          shared_records: [
            {
              key: "order_id=1042",
              argument: "order_id",
              value: "1042",
              actions: [],
            },
          ],
        },
      },
      isPending: false,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs,World state",
    );
  });

  it("gives a voice call no World state tab until the server says actors are on", () => {
    useHasWorkers.mockReturnValue(false);
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [] },
      isPending: false,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs",
    );
  });

  it("gives a voice call a Traces tab beside the transcript, read for that call", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [], actors_enabled: true },
      isPending: false,
    });
    useCallTraces.mockReturnValue({
      projectId: "hidden-project",
      traces: ROWS,
      isError: false,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(useCallTraces).toHaveBeenLastCalledWith("exec-1", "voice-1");
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs,Participants,World state",
    );
  });

  it("keeps the tab when the read fails, so the panel can say so", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [], actors_enabled: true },
      isPending: false,
    });
    useCallTraces.mockReturnValue({
      projectId: null,
      traces: [],
      isError: true,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs,Participants,World state",
    );
  });

  it("gives a voice call a Traces tab even when the run has nothing to read", () => {
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [], actors_enabled: true },
      isPending: false,
    });

    render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        agentType="voice"
        onClose={() => {}}
      />,
    );

    expect(useCallTraces).toHaveBeenLastCalledWith(null, "voice-1");
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs,Participants,World state",
    );
  });

  it("gives a chat a Traces tab beside the transcript that opens the call's traces", async () => {
    const user = userEvent.setup();
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    useCallTraces.mockReturnValue({
      projectId: "hidden-project",
      traces: ROWS,
      isError: false,
    });

    render(
      <CallDrawer
        task={chatTask}
        executionId="exec-1"
        agentType="text"
        onClose={() => {}}
      />,
    );

    expect(useCallTraces).toHaveBeenLastCalledWith("exec-1", "chat-1");
    expect(screen.queryByTestId("call-traces")).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Traces" }));

    const panel = screen.getByTestId("call-traces");
    expect(panel).toHaveAttribute("data-project-id", "hidden-project");
    expect(panel).toHaveAttribute("data-count", "1");
  });

  it("forwards runLive, runCompletedAt, callExecutionId, and onPoll through chat and voice drawers to CallTracesPanel", async () => {
    const user = userEvent.setup();
    const pollRefetch = vi.fn();
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [], actors_enabled: true },
      isPending: false,
    });
    useCallTraces.mockReturnValue({
      projectId: "hidden-project",
      traces: ROWS,
      isError: false,
      refetch: vi.fn(),
      pollRefetch,
    });

    const chat = render(
      <CallDrawer
        task={chatTask}
        executionId="exec-1"
        agentType="text"
        runLive
        runCompletedAt="2026-11-09T10:04:00Z"
        onClose={() => {}}
      />,
    );
    await user.click(screen.getByRole("tab", { name: "Traces" }));
    const chatPanel = screen.getByTestId("call-traces");
    expect(chatPanel).toHaveAttribute("data-call-id", "chat-1");
    expect(chatPanel).toHaveAttribute("data-call-live", "true");
    expect(chatPanel).toHaveAttribute(
      "data-run-completed-at",
      "2026-11-09T10:04:00Z",
    );
    expect(chatPanel).toHaveAttribute("data-has-poll", "true");
    chat.unmount();

    const voice = render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        runLive={false}
        runCompletedAt="2026-11-09T10:04:00Z"
        onClose={() => {}}
      />,
    );
    await user.click(screen.getByRole("button", { name: "choose traces" }));
    const voicePanel = screen.getByTestId("call-traces");
    expect(voicePanel).toHaveAttribute("data-call-id", "voice-1");
    expect(voicePanel).toHaveAttribute("data-call-live", "false");
    expect(voicePanel).toHaveAttribute(
      "data-run-completed-at",
      "2026-11-09T10:04:00Z",
    );
    expect(voicePanel).toHaveAttribute("data-has-poll", "true");

    voice.rerender(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        runLive
        runCompletedAt="2026-11-09T10:04:00Z"
        onClose={() => {}}
      />,
    );
    expect(screen.getByTestId("call-traces")).toHaveAttribute(
      "data-call-live",
      "true",
    );
  });

  it("gives a chat a Traces tab even when the run has nothing to read", () => {
    useCallDetail.mockReturnValue({
      callDetail: CHAT_DETAIL,
      isLoading: false,
    });

    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);

    expect(screen.getByRole("tab", { name: "Transcript" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Traces" })).toBeInTheDocument();
  });

  it("has no Participants tab for a call that handed no work to other agents", () => {
    useHasWorkers.mockReturnValue(false);
    useCallExecutionV3Detail.mockReturnValue({
      data: { id: "voice-1", transcript: [], actors_enabled: true },
      isPending: false,
    });
    useCallDetail.mockReturnValue({
      callDetail: { ...CHAT_DETAIL, actorsEnabled: true },
      isLoading: false,
    });

    const { unmount } = render(
      <CallDrawer
        task={{ id: "voice-1", simulationCallType: "voice" }}
        executionId="exec-1"
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-left-tabs",
      "Traces,Agent logs,World state",
    );
    unmount();
    render(<CallDrawer task={chatTask} agentType="text" onClose={() => {}} />);
    expect(screen.getByRole("tab", { name: "Traces" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Participants" })).toBeNull();
    useHasWorkers.mockReturnValue(true);
  });

  describe("stepping to another call with Participants chosen", () => {
    afterEach(() => useHasWorkers.mockReturnValue(true));
    const voiceTask = (id) => ({ id, simulationCallType: "voice" });
    const leftTabs = () =>
      screen.getByTestId("voice-drawer").getAttribute("data-left-tabs");

    it("in chat, stays there until the record is known absent, with a fresh panel per call", async () => {
      const user = userEvent.setup();
      useCallDetail.mockReturnValue({
        callDetail: CHAT_DETAIL,
        isLoading: false,
      });
      const drawer = (id) => (
        <CallDrawer
          task={{ ...chatTask, id }}
          agentType="text"
          onClose={() => {}}
        />
      );
      const { rerender } = render(drawer("a"));
      await user.click(screen.getByRole("tab", { name: "Participants" }));
      expect(screen.getByTestId("workers-panel")).toHaveTextContent("a");

      useHasWorkers.mockReturnValue(undefined);
      rerender(drawer("b"));
      expect(screen.getByRole("tab", { name: "Participants" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.getByTestId("workers-panel")).toHaveTextContent("b");

      useHasWorkers.mockReturnValue(false);
      rerender(drawer("b"));
      expect(screen.queryByRole("tab", { name: "Participants" })).toBeNull();
      expect(screen.getByText("Refund issued.")).toBeInTheDocument();

      useHasWorkers.mockReturnValue(true);
      rerender(drawer("c"));
      expect(screen.getByTestId("workers-panel")).toHaveTextContent("c");
    });

    it("in chat, shows no tab for an unread record unless it was chosen", () => {
      useHasWorkers.mockReturnValue(undefined);
      useCallDetail.mockReturnValue({
        callDetail: CHAT_DETAIL,
        isLoading: false,
      });
      render(
        <CallDrawer task={chatTask} agentType="text" onClose={() => {}} />,
      );
      expect(screen.queryByRole("tab", { name: "Participants" })).toBeNull();
    });

    it("in voice, keeps the choice through the next call's loading, until the record is known absent", async () => {
      const user = userEvent.setup();
      useCallExecutionV3Detail.mockReturnValue({
        data: { id: "a", transcript: [], actors_enabled: true },
        isPending: false,
      });
      const drawer = (id) => (
        <CallDrawer task={voiceTask(id)} agentType="voice" onClose={() => {}} />
      );
      const { rerender } = render(drawer("a"));
      await user.click(
        screen.getByRole("button", { name: "choose participants" }),
      );
      expect(screen.getByTestId("workers-panel")).toHaveTextContent("a");

      // The next call's detail isn't cached: the drawer stays up and draws its loading state.
      useHasWorkers.mockReturnValue(undefined);
      useCallExecutionV3Detail.mockReturnValue({
        data: undefined,
        isPending: true,
      });
      rerender(drawer("b"));
      expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
        "data-loading",
        "true",
      );

      useCallExecutionV3Detail.mockReturnValue({
        data: { id: "b", transcript: [], actors_enabled: true },
        isPending: false,
      });
      rerender(drawer("b"));
      expect(leftTabs()).toBe("Traces,Agent logs,Participants,World state");
      expect(screen.getByTestId("workers-panel")).toHaveTextContent("b");

      useHasWorkers.mockReturnValue(false);
      rerender(drawer("b"));
      expect(leftTabs()).toBe("Traces,Agent logs,World state");
    });

    it("in voice, shows no tab for an unread record unless it was chosen", () => {
      useHasWorkers.mockReturnValue(undefined);
      useCallExecutionV3Detail.mockReturnValue({
        data: { id: "a", transcript: [], actors_enabled: true },
        isPending: false,
      });
      render(
        <CallDrawer
          task={voiceTask("a")}
          agentType="voice"
          onClose={() => {}}
        />,
      );
      expect(leftTabs()).toBe("Traces,Agent logs,World state");
    });

    it("in voice, keeps ↑/↓ for the panel instead of stepping to another call", async () => {
      const user = userEvent.setup();
      const stepped = vi.fn();
      document.addEventListener("keydown", stepped);
      useCallExecutionV3Detail.mockReturnValue({
        data: { id: "a", transcript: [], actors_enabled: true },
        isPending: false,
      });
      render(
        <CallDrawer
          task={voiceTask("a")}
          agentType="voice"
          onClose={() => {}}
        />,
      );
      await user.click(
        screen.getByRole("button", { name: "choose participants" }),
      );
      fireEvent.keyDown(screen.getByTestId("workers-panel"), {
        key: "ArrowDown",
      });
      document.removeEventListener("keydown", stepped);
      expect(stepped).not.toHaveBeenCalled();
    });
  });
});

describe("CallDrawer — an earlier attempt and the next call", () => {
  const VOICE_A = {
    id: "voice-a",
    transcript: [],
    evaluations: [],
    attempt_number: 2,
    earlier_attempts: [
      {
        attempt: "a1",
        number: 1,
        rerun_at: "2026-11-17T09:00:00+00:00",
        kept: true,
        trial_state: null,
      },
    ],
  };

  it.each([
    ["still loading", { data: undefined, isPending: true }],
    [
      "loaded with no earlier attempt",
      {
        data: { id: "voice-b", transcript: [], evaluations: [] },
        isPending: false,
      },
    ],
  ])(
    "an attempt picked on one voice call never reads the next call's detail (%s)",
    async (_name, next) => {
      const user = userEvent.setup();
      useCallExecutionV3Detail.mockReturnValue({
        data: VOICE_A,
        isPending: false,
      });
      const { rerender } = render(
        <CallDrawer
          task={{ id: "voice-a", simulationCallType: "voice" }}
          agentType="voice"
          onClose={() => {}}
        />,
      );
      await user.click(
        screen.getByRole("button", { name: "choose participants" }),
      );
      await user.click(screen.getByRole("combobox", { name: "Attempt" }));
      await user.click(
        screen.getByRole("option", { name: /Attempt 1, re-run at/ }),
      );

      // Next: the same drawer, now on call B.
      useCallExecutionV3Detail.mockReturnValue(next);
      rerender(
        <CallDrawer
          task={{ id: "voice-b", simulationCallType: "voice" }}
          agentType="voice"
          onClose={() => {}}
        />,
      );
      // No crash: B renders (or loads) with no attempt carried over from A.
      expect(screen.queryByRole("combobox", { name: "Attempt" })).toBeNull();
    },
  );

  it("deduplicates identical outcomeReason and processing_skip_reason banners in VoiceCallDrawer", () => {
    const reason =
      "Call did not connect: provider concurrency limit reached. Reduce concurrent calls or increase the provider concurrency limit and rerun.";
    useCallExecutionV3Detail.mockReturnValue({
      data: {
        id: "voice-concurrency",
        status: "failed",
        processing_skipped: true,
        processing_skip_reason: reason,
        transcript: [],
        evaluations: [],
      },
      isPending: false,
    });
    const { rerender } = render(
      <CallDrawer
        task={{
          id: "voice-concurrency",
          simulationCallType: "voice",
          status: "error",
          outcomeReason: reason,
        }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getAllByText(reason)).toHaveLength(1);

    rerender(
      <CallDrawer
        task={{
          id: "voice-concurrency",
          simulationCallType: "voice",
          status: "error",
          outcomeReason: null,
        }}
        agentType="voice"
        onClose={() => {}}
      />,
    );
    expect(screen.getAllByText(reason)).toHaveLength(1);
  });
});
