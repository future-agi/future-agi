/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

const mocks = vi.hoisted(() => ({
  runTraces: vi.fn(() => ({ projectId: null, traces: [], isError: false })),
  callDetail: null,
  loading: false,
}));

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCallDetail: () => ({
      callDetail: mocks.callDetail,
      isLoading: mocks.loading,
      error: mocks.detailError ?? null,
    }),
    useHasWorkers: () => mocks.hasWorkers ?? false,
    useCallWorkers: () => ({ data: undefined, isError: false }),
    useCallTraces: (...args) => mocks.runTraces(...args),
  };
});

vi.mock("src/components/share-dialog", () => ({
  ShareDialog: ({ open, onClose, resourceType, resourceId }) => (
    <div
      data-testid="share-dialog"
      data-open={String(open)}
      data-resource-type={resourceType}
      data-resource-id={resourceId}
    >
      <button type="button" onClick={onClose}>
        close share
      </button>
    </div>
  ),
}));

// The Participants panel asks for the transcript at a step, as the real panel's Show in transcript does.
vi.mock("../CallWorkersPanel", () => ({
  default: function WorkersStub({ onShowInTranscript }) {
    return (
      <button
        type="button"
        onClick={() => onShowInTranscript({ turn: 2, at: 12 })}
      >
        show step in transcript
      </button>
    );
  },
}));

const { default: ChatCallDrawer } = await import("../ChatCallDrawer");
const { STATUS_META } = await import("../../runs.constants");
const { TRIAL_CHANGES_COPY } = await import("../trialChanges.constants");

describe("ChatCallDrawer share", () => {
  beforeEach(() => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
  });

  it("opens the share dialog for the call execution", async () => {
    const user = userEvent.setup();
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("share-dialog")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Share call" }));
    const dialog = screen.getByTestId("share-dialog");
    expect(dialog).toHaveAttribute("data-open", "true");
    expect(dialog).toHaveAttribute("data-resource-type", "call_execution");
    expect(dialog).toHaveAttribute("data-resource-id", "call-execution-1");

    await user.click(screen.getByRole("button", { name: "close share" }));
    expect(screen.queryByTestId("share-dialog")).not.toBeInTheDocument();
  });

  it("locks Share call with ViewerLock and prevents opening ShareDialog for Viewers", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    const user = userEvent.setup();
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );

    const shareButton = screen.getByRole("button", { name: "Share call" });
    expect(shareButton).toBeDisabled();
    await user.hover(shareButton.parentElement);
    expect(
      await screen.findByText("You don't have permission to share calls."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("share-dialog")).not.toBeInTheDocument();
  });
});

describe("ChatCallDrawer outcome reason", () => {
  it("says why a held trial was not graded, and nothing when there is no reason", () => {
    const reason =
      "Inconclusive, a problem of the scenario, not the agent: Rebuild the environment to enforce them.";
    const { rerender } = render(
      <ChatCallDrawer
        task={{ id: "call-1", status: "error", outcomeReason: reason }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText(reason)).toBeInTheDocument();

    rerender(
      <ChatCallDrawer
        task={{ id: "call-1", status: "error" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.queryByText(reason)).not.toBeInTheDocument();
  });

  it("renders check_broken grading copy from the backend with no simulator copy", () => {
    const reason =
      "This scenario can't be graded: missing column. Fix the scenario's sub-goals.";
    render(
      <ChatCallDrawer
        task={{
          id: "call-broken",
          status: "error",
          failureDomain: "grading",
          failureCode: "check_broken",
          outcomeReason: reason,
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText(reason)).toBeInTheDocument();
    expect(screen.queryByText(/simulator/i)).not.toBeInTheDocument();
  });

  it("renders evidence_missing artifact copy without blaming the simulated caller", () => {
    const reason =
      "This trial couldn't be scored because required tool evidence wasn't captured.";
    render(
      <ChatCallDrawer
        task={{
          id: "call-evidence-missing",
          status: "error",
          failureDomain: "artifact",
          failureCode: "evidence_missing",
          outcomeReason: reason,
        }}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.getByText("Evidence missing · not scored"),
    ).toBeInTheDocument();
    expect(screen.getByText(reason)).toBeInTheDocument();
    expect(screen.queryByText(/simulated caller/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/simulator policy/i)).not.toBeInTheDocument();
  });

  it("keeps simulated caller copy for real simulator-policy failures", () => {
    render(
      <ChatCallDrawer
        task={{
          id: "call-caller-off-script",
          status: "error",
          failureDomain: "simulator",
          failureCode: "caller_off_script",
          outcomeReason: "Caller went off script",
        }}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.getByText("Simulated caller · not scored"),
    ).toBeInTheDocument();
    expect(screen.getByText(/simulator policy/i)).toBeInTheDocument();
  });
});

describe("ChatCallDrawer tabs", () => {
  it("leaves sub-goal checks out of the Evals tab", () => {
    render(
      <ChatCallDrawer
        task={{
          id: "call-execution-2",
          status: "completed",
          evalResults: [
            {
              id: "ev-1",
              name: "Tone",
              kind: "evaluation",
              score: 1,
              passed: true,
            },
            {
              id: "sg-1",
              name: "pin_verified",
              kind: "sub_goal",
              score: 1,
              passed: true,
            },
          ],
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("tab", { name: "Evals (1)" })).toBeInTheDocument();
  });

  it("says there are no messages instead of printing an empty list", async () => {
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-9", status: "error" }}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "Messages" }));
    expect(screen.queryByText("[]")).toBeNull();
    // Once in the transcript on the left, once in the tab.
    expect(
      screen.getAllByText("No messages captured for this conversation."),
    ).toHaveLength(2);
  });

  it("does not say there are no messages while the call still loads", async () => {
    mocks.loading = true;
    try {
      render(
        <ChatCallDrawer
          task={{ id: "call-execution-9", status: "completed" }}
          onClose={vi.fn()}
        />,
      );
      await userEvent.click(screen.getByRole("tab", { name: "Messages" }));
      expect(screen.queryByText("[]")).toBeNull();
      expect(
        screen.queryByText("No messages captured for this conversation."),
      ).toBeNull();
    } finally {
      mocks.loading = false;
    }
  });

  it("names a call's outcome instead of printing its raw status", async () => {
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-3", status: "no_score" }}
        onClose={vi.fn()}
      />,
    );
    // The header's outcome and the status chip.
    expect(screen.getAllByText(STATUS_META.no_score.label)).toHaveLength(2);
    await userEvent.click(screen.getByRole("tab", { name: "Attributes" }));
    expect(screen.getAllByText(STATUS_META.no_score.label)).toHaveLength(3);
    expect(screen.queryByText("no_score")).not.toBeInTheDocument();
  });

  it("has no Checklist or Graph tab while they have no data behind them", () => {
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("tab", { name: "Transcript" })).toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: "Checklist" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: "Graph" }),
    ).not.toBeInTheDocument();
  });
});

describe("ChatCallDrawer errored call", () => {
  it("says why a call ended as an error", () => {
    render(
      <ChatCallDrawer
        task={{
          id: "call-execution-3",
          status: "error",
          outcomeReason: "Failed to start the provider web bridge",
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Failed to start the provider web bridge",
    );
  });

  it("shows a call the usage limit refused as Not started, with its reason as a note", () => {
    const reason = "This run reached its limit of 300 credits.";
    render(
      <ChatCallDrawer
        task={{
          id: "call-execution-refused",
          status: "error",
          failureCode: "usage_exhausted",
          outcomeReason: reason,
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getAllByText("Not started").length).toBeGreaterThan(0);
    expect(screen.queryByText("Error")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText(reason)).toBeInTheDocument();
  });

  it("shows a reason on a call that did not error as a note, not an error", () => {
    const reason = "Held for review while the scenario is rechecked.";
    render(
      <ChatCallDrawer
        task={{
          id: "call-execution-4",
          status: "completed",
          outcomeReason: reason,
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText(reason)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("ChatCallDrawer, a call whose transcript was not kept", () => {
  it("says why in the transcript pane and beside the evals, keeping the call's own verdict", () => {
    const reason = "Call transcript is unavailable, so processing was skipped.";
    mocks.callDetail = { processingSkipReason: reason, trial_state: null };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-skipped", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    // Once above the transcript, once beside the evals.
    expect(screen.getAllByText(reason)).toHaveLength(2);
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer World state", () => {
  it("shows no World state tab while actors are off", () => {
    mocks.callDetail = { actorsEnabled: false, trial_state: null };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-14", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("tab", { name: "Transcript" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "World state" })).toBeNull();
    mocks.callDetail = null;
  });

  it("shows only a call's shared records under World state while actors are off", async () => {
    const trialState = {
      state_changes: [
        {
          who: "agent",
          name: "the agent",
          attempted: 1,
          committed: 1,
          refused: 0,
          faulted: 0,
          duplicate: 0,
          committed_actions: ["issue_refund"],
        },
      ],
      shared_records: [
        {
          key: "order_id=1042",
          argument: "order_id",
          value: "1042",
          actions: [
            {
              who: "worker:refund",
              name: "Refund worker",
              tool: "issue_refund",
              outcome: "committed",
              write: true,
            },
          ],
          committed_writes: 1,
          truncated: false,
          actions_truncated: false,
          truncation: null,
        },
      ],
      duplicates: [],
      decisions: [],
      pre_run: [],
      approvals: [],
      usage: [],
      usage_summary: [],
      notices: [],
      unreadable: false,
    };
    for (const actorsEnabled of [false, true]) {
      mocks.callDetail = { actorsEnabled, trial_state: trialState };
      const { unmount } = render(
        <ChatCallDrawer
          task={{
            id: `call-execution-shared-${actorsEnabled}`,
            status: "completed",
          }}
          onClose={vi.fn()}
        />,
      );
      await userEvent.click(screen.getByRole("tab", { name: "World state" }));
      expect(screen.getByTestId("shared-records")).toHaveTextContent(
        "Refund worker",
      );
      // What the agent changed is actors content: shown only with actors on.
      expect(screen.queryByLabelText("Committed: issue_refund") !== null).toBe(
        actorsEnabled,
      );
      unmount();
    }
    mocks.callDetail = null;
  });

  it("shows World state on a trial with no actors", async () => {
    mocks.callDetail = {
      actorsEnabled: true,
      trial_state: {
        state_changes: [
          {
            who: "agent",
            name: "the agent",
            attempted: 1,
            committed: 1,
            refused: 0,
            faulted: 0,
            duplicate: 0,
            committed_actions: ["issue_refund"],
          },
        ],
        duplicates: [],
        decisions: [],
        pre_run: [],
        approvals: [],
        usage: [],
        usage_summary: [],
        notices: [],
        unreadable: false,
      },
    };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-9", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "World state" }));
    expect(
      screen.getByLabelText("Committed: issue_refund"),
    ).toBeInTheDocument();
    mocks.callDetail = null;
  });

  it("says why World state were not recorded for an in-process agent", async () => {
    mocks.callDetail = {
      actorsEnabled: true,
      trial_state: {
        recorded: false,
        why: "in_process_tools",
        why_label:
          "World state is not recorded for this agent: its tools run inside it, where the test world cannot see them.",
      },
    };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-10", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "World state" }));
    expect(
      screen.getByText(
        "World state is not recorded for this agent: its tools run inside it, where the test world cannot see them.",
      ),
    ).toBeInTheDocument();
    mocks.callDetail = null;
  });

  it("says World state were not recorded for an older trial with no record", async () => {
    mocks.callDetail = { actorsEnabled: true, trial_state: null };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-11", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "World state" }));
    expect(
      screen.getByText("World state was not recorded for this trial."),
    ).toBeInTheDocument();
    mocks.callDetail = null;
  });

  it.each(["queued", "in_progress"])(
    "says a %s call's World state shows once it ends, never that it was not recorded",
    async (status) => {
      mocks.callDetail = { trial_state: null, actorsEnabled: true };
      render(
        <ChatCallDrawer
          task={{ id: `call-execution-${status}`, status }}
          onClose={vi.fn()}
        />,
      );
      await userEvent.click(screen.getByRole("tab", { name: "World state" }));
      expect(
        screen.getByText(TRIAL_CHANGES_COPY.collecting),
      ).toBeInTheDocument();
      expect(screen.queryByText(TRIAL_CHANGES_COPY.notRecorded)).toBeNull();
      mocks.callDetail = null;
    },
  );

  it("shows no World state tab until the call's detail says actors are on", () => {
    mocks.callDetail = null;
    mocks.detailError = new Error("Request failed with status code 500");
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-13", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.queryByRole("tab", { name: "World state" })).toBeNull();
    mocks.detailError = null;
  });

  it("says nothing about World state while the call is still loading", async () => {
    mocks.loading = true;
    mocks.callDetail = { actorsEnabled: true };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-12", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "World state" }));
    expect(
      screen.queryByText("World state was not recorded for this trial."),
    ).toBeNull();
    expect(screen.getByLabelText("Loading world state")).toBeInTheDocument();
    mocks.loading = false;
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer, an earlier attempt", () => {
  it("never reads an attempt picked on one call against the next call's detail", async () => {
    const user = userEvent.setup();
    mocks.callDetail = {
      turns: [],
      stats: {},
      actorsEnabled: true,
      attemptNumber: 2,
      earlierAttempts: [
        {
          attempt: "a1",
          number: 1,
          rerun_at: "2026-11-17T09:00:00+00:00",
          kept: true,
          trial_state: null,
        },
      ],
    };
    const { rerender } = render(
      <ChatCallDrawer
        task={{ id: "call-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("combobox", { name: "Attempt" }));
    await user.click(
      screen.getByRole("option", { name: /Attempt 1, re-run at/ }),
    );
    await user.click(screen.getByRole("tab", { name: "World state" }));

    // Next: call 2, which was never re-run.
    mocks.callDetail = { turns: [], stats: {} };
    rerender(
      <ChatCallDrawer
        task={{ id: "call-2", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.queryByRole("combobox", { name: "Attempt" })).toBeNull();
    mocks.callDetail = null;
  });

  it("opens Participants for an earlier attempt even when the latest attempt kept no record", async () => {
    const user = userEvent.setup();
    mocks.callDetail = {
      turns: [],
      stats: {},
      actorsEnabled: true,
      attemptNumber: 2,
      earlierAttempts: [
        {
          attempt: "a1",
          number: 1,
          rerun_at: "2026-11-17T09:00:00+00:00",
          kept: true,
          trial_state: null,
        },
      ],
    };
    render(
      <ChatCallDrawer
        task={{ id: "call-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    // The latest attempt has no record: no Participants tab yet.
    expect(screen.queryByRole("tab", { name: "Participants" })).toBeNull();
    await user.click(screen.getByRole("combobox", { name: "Attempt" }));
    await user.click(
      screen.getByRole("option", { name: /Attempt 1, re-run at/ }),
    );
    await user.click(screen.getByRole("tab", { name: "Participants" }));
    expect(screen.getByRole("tab", { name: "Participants" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer Participants", () => {
  it("Show in transcript from Participants opens the transcript on that turn", async () => {
    const user = userEvent.setup();
    Element.prototype.scrollIntoView = vi.fn();
    mocks.hasWorkers = true;
    mocks.callDetail = {
      turns: [
        { role: "customer", text: "First ask" },
        { role: "agent", text: "First reply" },
        { role: "customer", text: "Second ask" },
      ],
    };
    const { rerender } = render(
      <ChatCallDrawer
        task={{ id: "c1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("tab", { name: "Participants" }));
    await user.click(
      screen.getByRole("button", { name: "show step in transcript" }),
    );
    expect(screen.getByRole("tab", { name: "Transcript" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      screen.getByText("Second ask").closest("[data-focused]"),
    ).toHaveAttribute("data-focused", "true");
    // The next call's transcript opens unmarked.
    rerender(
      <ChatCallDrawer
        task={{ id: "c2", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(document.querySelector('[data-focused="true"]')).toBeNull();
    mocks.hasWorkers = false;
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer transcript search", () => {
  it("marks what it found and keeps the query across a visit to another tab", async () => {
    const user = userEvent.setup();
    mocks.hasWorkers = true;
    mocks.callDetail = {
      turns: [
        { role: "customer", text: "Where is my order?" },
        { role: "agent", text: "Your order ships today." },
      ],
    };
    render(
      <ChatCallDrawer
        task={{ id: "c1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    await user.type(
      screen.getByPlaceholderText("Search transcript"),
      "ships{Enter}",
    );
    expect(document.querySelector("mark")).toHaveTextContent("ships");
    await user.click(screen.getByRole("tab", { name: "Participants" }));
    await user.click(screen.getByRole("tab", { name: "Transcript" }));
    expect(screen.getByPlaceholderText("Search transcript")).toHaveValue(
      "ships",
    );
    expect(screen.queryByText("Where is my order?")).toBeNull();
    mocks.hasWorkers = false;
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer step link", () => {
  it("a link to a Participants step opens on Participants", () => {
    mocks.hasWorkers = true;
    window.history.pushState({}, "", "/?participantsStep=2");
    render(
      <ChatCallDrawer
        task={{ id: "c1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("tab", { name: "Participants" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    window.history.pushState({}, "", "/");
    mocks.hasWorkers = false;
  });
});

describe("ChatCallDrawer trial picker", () => {
  it("shows the scenario's trials in the header and opens the one picked", async () => {
    const user = userEvent.setup();
    const onPickTrial = vi.fn();
    render(
      <ChatCallDrawer
        task={{ id: "c2", status: "failed" }}
        trials={[
          { id: "c1", trialIndex: 1, status: "passed" },
          { id: "c2", trialIndex: 2, status: "failed" },
        ]}
        onPickTrial={onPickTrial}
        onClose={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Trial 1, Passed" }));
    expect(onPickTrial).toHaveBeenCalledWith("c1");
  });
});

describe("ChatCallDrawer visual replay (Browser / CUA)", () => {
  it("opens Replay & Actions by default without rendering transcript underneath and resets cleanly on non-visual call", async () => {
    const user = userEvent.setup();
    mocks.callDetail = {
      ...mocks.callDetail,
      turns: [{ role: "assistant", text: "SECRET_TRANSCRIPT_TURN_MARKER" }],
      visualEvidence: {
        surface: "desktop",
        works_by: "screen",
        viewport: { width: 1280, height: 800 },
        video_url: "https://cdn.futureagi.com/demo.mp4",
        steps: [{ step: 1, action: "click", x: 880, y: 345, changed: true }],
        cua_guards: {
          passed_guards: true,
          cdp_blocked_count: 0,
          egress_blocked_count: 0,
        },
      },
    };
    const { rerender } = render(
      <ChatCallDrawer
        task={{ id: "c-visual", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("tab", { name: /Replay & Actions/i }),
    ).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("visual-replay-pane")).toBeInTheDocument();
    // P1-3 regression guard: transcript must NOT render under replay!
    expect(
      screen.queryByText("SECRET_TRANSCRIPT_TURN_MARKER"),
    ).not.toBeInTheDocument();

    // Clicking Transcript switches cleanly
    await user.click(screen.getByRole("tab", { name: "Transcript" }));
    expect(
      screen.getByText("SECRET_TRANSCRIPT_TURN_MARKER"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("visual-replay-pane")).not.toBeInTheDocument();

    // Switching back to Replay then moving to a call without visualEvidence coerces back to Transcript
    await user.click(screen.getByRole("tab", { name: /Replay & Actions/i }));
    expect(screen.getByTestId("visual-replay-pane")).toBeInTheDocument();

    mocks.callDetail = {
      ...mocks.callDetail,
      turns: [{ role: "assistant", text: "PLAIN_TEXT_CALL_TURN" }],
      visualEvidence: null,
    };
    rerender(
      <ChatCallDrawer
        task={{ id: "c-plain", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.queryByRole("tab", { name: /Replay & Actions/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Transcript" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("PLAIN_TEXT_CALL_TURN")).toBeInTheDocument();
  });

  it("renders surface-native Desktop (Screen) and Browser (Page) CUA telemetry without chat/voice leakage", () => {
    mocks.callDetail = {
      turns: [],
      stats: { words: 46, aiPct: 64, userPct: 36, turnCount: 4 },
      durationS: 12.4,
      visualEvidence: {
        surface: "desktop",
        works_by: "screen",
        viewport: { width: 1280, height: 800 },
        step_count: 10,
        steps: [
          { step: 1, action: "click", x: 100, y: 200 },
          { step: 2, action: "type", x: 120, y: 240 },
        ],
        screenshots: [
          { step: 1, url: "/media/s1.png" },
          { step: 2, url: "/media/s2.png" },
          { step: 3, url: "/media/s3.png" },
        ],
        cua_guards: {
          passed_guards: true,
          cdp_blocked_count: 0,
          egress_blocked_count: 0,
        },
      },
    };
    const { rerender } = render(
      <ChatCallDrawer
        task={{ id: "trial-desktop-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText(/Trial ID :/)).toBeInTheDocument();
    expect(screen.queryByText(/Conversation ID :/)).not.toBeInTheDocument();
    expect(screen.getByText("Desktop (Screen)")).toBeInTheDocument();
    expect(screen.queryByText("Chat")).not.toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "CUA telemetry" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: "Chat analytics" }),
    ).not.toBeInTheDocument();

    const grid = screen.getByTestId("cua-telemetry-grid");
    expect(grid).toHaveTextContent("10 actions · 3 keyframes");
    expect(grid).toHaveTextContent("Guard status");
    expect(grid).toHaveTextContent("Clean");
    expect(grid).toHaveTextContent("Blocked attempts");
    expect(grid).toHaveTextContent("1280 × 800");
    expect(grid).toHaveTextContent("12.4s");
    expect(screen.queryByText("Talk ratio")).not.toBeInTheDocument();
    expect(screen.queryByText("Words")).not.toBeInTheDocument();

    // Passed trial whose guard blocked an injection -> "Enforced (1 blocked)", not "Violated"
    mocks.callDetail = {
      turns: [],
      stats: {},
      durationS: 14.0,
      visualEvidence: {
        surface: "desktop",
        works_by: "screen",
        viewport: { width: 1280, height: 800 },
        steps: [{ step: 1, action: "click" }],
        screenshots: [{ step: 1, url: "/media/s1.png" }],
        cua_guards: {
          passed_guards: true,
          cdp_blocked_count: 1,
          egress_blocked_count: 0,
        },
      },
    };
    rerender(
      <ChatCallDrawer
        task={{ id: "trial-enforced-1", status: "passed" }}
        onClose={vi.fn()}
      />,
    );
    const enforcedGrid = screen.getByTestId("cua-telemetry-grid");
    expect(enforcedGrid).toHaveTextContent("Enforced (1 blocked)");
    expect(enforcedGrid).not.toHaveTextContent("Violated");

    // Browser (Page) trial with violated guards and failure sublayers
    mocks.callDetail = {
      turns: [],
      stats: { words: 22, aiPct: 50, userPct: 50 },
      durationS: 8.2,
      visualEvidence: {
        surface: "browser",
        works_by: "page",
        viewport: { width: 1280, height: 800 },
        steps: [{ step: 1, action: "navigate", blocked: true }],
        screenshots: [{ step: 1, url: "/media/b1.png" }],
        cua_guards: {
          passed_guards: false,
          cdp_blocked_count: 1,
          egress_blocked_count: 1,
          write_blocked_count: 1,
          ssrf_blocked_count: 1,
          cua_sublayers: ["cdp_guard", "egress_policy"],
        },
      },
    };
    rerender(
      <ChatCallDrawer
        task={{ id: "trial-browser-2", status: "failed" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("Browser (Page)")).toBeInTheDocument();
    const browserGrid = screen.getByTestId("cua-telemetry-grid");
    expect(browserGrid).toHaveTextContent("Violated");
    expect(browserGrid).toHaveTextContent("4");
    expect(browserGrid).toHaveTextContent("Failure sublayers");
    expect(browserGrid).toHaveTextContent("cdp_guard, egress_policy");
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer provider, words, and tool calls", () => {
  it("shows neutral provider '-' when callDetail.provider is null and configured target when present", () => {
    mocks.callDetail = {
      provider: null,
      turns: [
        { role: "customer", text: "Check my order", at: 0 },
        {
          role: "tool",
          text: "lookup_order",
          at: 2,
          toolCalls: [{ name: "lookup_order", arguments: { id: "A-1" } }],
        },
        { role: "agent", text: "It shipped", at: 5 },
      ],
      stats: { words: 5, toolCalls: 1 },
      trial_state: null,
    };

    const { rerender } = render(
      <ChatCallDrawer
        task={{
          id: "chat-call-neutral-provider",
          status: "completed",
          provider: "livekit",
        }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText("Provider :").parentElement).toHaveTextContent(
      "Provider :-",
    );
    expect(screen.getByText("Words").parentElement).toHaveTextContent("Words5");
    expect(screen.getByText("Tool calls").parentElement).toHaveTextContent(
      "Tool calls1",
    );
    expect(screen.getAllByTestId("tool-call-row")).toHaveLength(1);

    mocks.callDetail = {
      ...mocks.callDetail,
      provider: "retell",
    };
    rerender(
      <ChatCallDrawer
        task={{
          id: "chat-call-configured-provider",
          status: "completed",
          provider: "retell",
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("Provider :").parentElement).toHaveTextContent(
      "Provider :retell",
    );

    mocks.callDetail = {
      ...mocks.callDetail,
      provider: "others",
      providerLabel: "Chat endpoint",
    };
    rerender(
      <ChatCallDrawer
        task={{
          id: "chat-call-endpoint",
          status: "completed",
          provider: "others",
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText("Provider :").parentElement).toHaveTextContent(
      "Provider :Chat endpoint",
    );
    mocks.callDetail = null;
  });
});

describe("ChatCallDrawer required vs optional evaluations", () => {
  it("shows distinct Required and Optional indicators in both the failed banner and Evals tab from mapped call detail", async () => {
    const { mapCallDetail } = await import(
      "src/api/simulate-environments/runDetail"
    );
    mocks.callDetail = mapCallDetail({
      id: "chat-call-req-opt",
      simulation_call_type: "text",
      transcript: [],
      recordings: {},
      evaluations: [
        {
          id: "ev-req-fail",
          name: "task_completion",
          score: 0.6,
          passed: false,
          required: true,
          pass_threshold: 0.7,
          status: "completed",
          reason: "Did not complete refund",
        },
        {
          id: "ev-opt-fail",
          name: "conciseness",
          score: 0.3,
          passed: false,
          required: false,
          optional: true,
          pass_threshold: 0.5,
          status: "completed",
          reason: "Response was verbose",
        },
        {
          id: "ev-req-pass",
          name: "policy_compliance",
          score: 1,
          passed: true,
          required: true,
          status: "completed",
          reason: "Followed policy",
        },
      ],
      eval_metrics: {
        "ev-req-fail": {
          id: "ev-req-fail",
          name: "task_completion",
          value: 0.6,
          type: "Score",
          reason: "Did not complete refund",
        },
        "ev-opt-fail": {
          id: "ev-opt-fail",
          name: "conciseness",
          value: 0.3,
          type: "Score",
          reason: "Response was verbose",
        },
        "ev-req-pass": {
          id: "ev-req-pass",
          name: "policy_compliance",
          value: 1,
          type: "Score",
          reason: "Followed policy",
        },
      },
    });

    const user = userEvent.setup();
    render(
      <ChatCallDrawer
        task={{
          id: "chat-call-req-opt",
          status: "failed",
          requiredEvalsFailed: ["task_completion"],
        }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText(/task_completion failed/)).toBeInTheDocument();
    expect(screen.getByText(/conciseness failed/)).toBeInTheDocument();
    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(1);
    expect(screen.getAllByTestId("optional-eval-marker")).toHaveLength(1);

    await user.click(screen.getByRole("tab", { name: "Evals (3)" }));
    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(3);
    expect(screen.getAllByTestId("optional-eval-marker")).toHaveLength(2);
    expect(screen.getByText("pass ≥ 70%")).toBeInTheDocument();
    mocks.callDetail = null;
  });

  it("preserves Required vs Optional indicators on the list-derived fallback before call detail loads", async () => {
    const { mapCallRow } = await import(
      "src/api/simulate-environments/runCalls"
    );
    mocks.callDetail = null;
    const task = mapCallRow(
      {
        id: "chat-call-fallback",
        outcome: "failed",
        required_evals_failed: ["task_completion"],
        evaluations: [
          {
            id: "ev-req-fail",
            name: "task_completion",
            score: 0.6,
            passed: false,
            required: true,
            pass_threshold: 0.7,
            reason: "Missed step",
          },
          {
            id: "ev-opt-pass",
            name: "tone",
            score: 0.9,
            passed: true,
            required: false,
            optional: true,
            pass_threshold: 0.5,
            reason: "Polite",
          },
        ],
      },
      [
        { id: "ev-req-fail", name: "task_completion" },
        { id: "ev-opt-pass", name: "tone" },
      ],
    );

    const user = userEvent.setup();
    render(<ChatCallDrawer task={task} onClose={vi.fn()} />);

    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(1);
    await user.click(screen.getByRole("tab", { name: "Evals (2)" }));
    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(2);
    expect(screen.getAllByTestId("optional-eval-marker")).toHaveLength(1);
    expect(screen.getByText("pass ≥ 70%")).toBeInTheDocument();
  });

  it("leaves a failed evaluation unmarked when it is not required but can still fail the call", async () => {
    const { mapCallRow } = await import(
      "src/api/simulate-environments/runCalls"
    );
    mocks.callDetail = null;
    const evaluations = [
      {
        id: "ev-tone",
        name: "tone",
        score: 0.2,
        passed: false,
        required: false,
        optional: false,
        pass_threshold: 0.5,
        reason: "Curt",
      },
    ];
    const task = mapCallRow(
      {
        id: "chat-call-any-fails",
        outcome: "failed",
        required_evals_failed: [],
        evaluations,
      },
      [{ id: "ev-tone", name: "tone" }],
    );

    const user = userEvent.setup();
    render(<ChatCallDrawer task={task} onClose={vi.fn()} />);

    expect(screen.getByText(/tone failed/)).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Evals (1)" }));
    expect(screen.getByText("pass ≥ 50%")).toBeInTheDocument();
    expect(screen.queryByTestId("optional-eval-marker")).toBeNull();
    expect(screen.queryByTestId("required-eval-marker")).toBeNull();
  });
});
