import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const { default: TrialAnswersView } = await import("../TrialAnswersView");

// Two questions over four calls of two scenarios. c4 had nothing to read.
const counts = (over) => ({
  requested: 4,
  answered: 3,
  unmeasured: 1,
  not_applicable: 0,
  grading_error: 0,
  infrastructure_error: 0,
  cancelled: 0,
  pending: 0,
  calls_gone: 0,
  ...over,
});
const QUESTIONS = [
  {
    key: "q1",
    name: "How did the conversation end?",
    answer_type: "category",
    labels: ["Resolved", "Handed to a person", "Other"],
    kinds: ["transcript"],
    counts: counts({
      rate: { answered: 3, labels: { Resolved: 2, "Handed to a person": 1 } },
    }),
  },
  {
    key: "q2",
    name: "Did the agent check the record?",
    answer_type: "yes_no",
    labels: ["Yes", "No"],
    kinds: ["transcript"],
    counts: counts({ rate: { answered: 3, labels: { Yes: 3 } } }),
  },
];
const row = (call, name, question, state, answer = null) => ({
  call_execution_id: call,
  test_execution_id: "ex1",
  call_name: name,
  question_key: question,
  state,
  cause: state === "unmeasured" ? "not_uploaded" : "",
  answer,
  score: null,
  confidence: null,
  reason: answer ? `Because ${answer}` : null,
  finished_at: "2026-11-30T14:50:28Z",
});
const ASK = {
  id: "5a06aaaa-0000-4000-8000-000000000001",
  status: "finished",
  stop_cause: "",
  created_at: "2026-11-30T14:50:00Z",
  asked_by: "Asha",
  selection_kind: "runs",
  note: "",
  requested: 4,
  credits_estimate: 0.33,
  questions: QUESTIONS,
  results: [
    row("c1", "Refund · Trial 1", "q1", "answered", "Resolved"),
    row("c2", "Refund · Trial 2", "q1", "answered", "Handed to a person"),
    row("c3", "Rebook · Trial 1", "q1", "answered", "Resolved"),
    row("c4", "Rebook · Trial 2", "q1", "unmeasured"),
    row("c1", "Refund · Trial 1", "q2", "answered", "Yes"),
    row("c2", "Refund · Trial 2", "q2", "answered", "Yes"),
    row("c3", "Rebook · Trial 1", "q2", "answered", "Yes"),
    row("c4", "Rebook · Trial 2", "q2", "unmeasured"),
  ],
};
// The run's own record of each call: c2 failed its task checks.
const call = (id, scenario, trialIndex, status) => ({
  id,
  sourceScenario: scenario,
  trialIndex,
  status,
  persona: "Sam",
});
const CALLS = {
  byId: new Map(
    [
      call("c1", "Refund", 1, "passed"),
      call("c2", "Refund", 2, "failed"),
      call("c3", "Rebook", 1, "passed"),
      call("c4", "Rebook", 2, "passed"),
    ].map((one) => [one.id, one]),
  ),
};

const renderView = (props = {}) => {
  const onOpenCall = vi.fn();
  const utils = render(
    <TrialAnswersView
      ask={ASK}
      runLabel="Run 2"
      calls={CALLS}
      onOpenCall={onOpenCall}
      onAskAgain={vi.fn()}
      {...props}
    />,
  );
  return { ...utils, onOpenCall };
};

const legendChip = (name) =>
  within(screen.getByTestId("answer-legend")).getByRole("button", {
    name: new RegExp(`^${name}`),
  });

describe("TrialAnswersView", () => {
  it("reads a finished ask as Completed with how long it took", () => {
    renderView();
    expect(screen.getByTestId("ask-status")).toHaveTextContent(
      "Completed · 3 trials read in 28 s",
    );
    expect(
      screen.getByText("Question 1: 3 evaluated of 4 requested · 1 not read"),
    ).toBeInTheDocument();
  });

  it("groups the squares by scenario and marks failed task checks", () => {
    renderView();
    const grid = screen.getByTestId("every-trial");
    const squares = within(grid).getAllByRole("button");
    expect(squares).toHaveLength(4);
    expect(squares.filter((one) => one.dataset.failed === "true")).toHaveLength(
      1,
    );
    expect(screen.getByText(/2 scenarios/)).toBeInTheDocument();
  });

  it("says when the run's calls can't be read, and leaves out the task-checks table", () => {
    renderView({
      calls: { byId: new Map(), error: new Error("Network Error") },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't read this run's calls",
    );
    expect(
      screen.queryByRole("table", {
        name: "Answers against the run's task checks",
      }),
    ).not.toBeInTheDocument();
  });

  it("leaves out the task-checks table while the run's calls load", () => {
    renderView({ calls: { byId: new Map(), isLoading: true } });
    expect(
      screen.queryByRole("table", {
        name: "Answers against the run's task checks",
      }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("filters to the answer picked in the legend, and clears it on a second click", async () => {
    const user = userEvent.setup();
    renderView();
    expect(screen.getByText("Trials 4")).toBeInTheDocument();

    await user.click(legendChip("Handed to a person"));
    expect(legendChip("Handed to a person")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText("Trials 1")).toBeInTheDocument();
    expect(screen.getByText(/Showing Handed to a person/)).toBeInTheDocument();

    await user.click(legendChip("Handed to a person"));
    expect(legendChip("Handed to a person")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByText("Trials 4")).toBeInTheDocument();
  });

  it("clears the filter when the open question's tab is clicked", async () => {
    const user = userEvent.setup();
    renderView();

    await user.click(legendChip("Not read"));
    expect(screen.getByText("Trials 1")).toBeInTheDocument();

    await user.click(
      screen.getByRole("tab", { name: /How did the conversation end/ }),
    );
    expect(screen.getByText("Trials 4")).toBeInTheDocument();
  });

  it("shows the shared empty state with Clear filters when no trial matches", async () => {
    const user = userEvent.setup();
    renderView();

    // "Other" was a category no trial was given.
    await user.click(legendChip("Other"));
    expect(screen.getByText("No trials match.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Clear filters/ }));
    expect(screen.getByText("Trials 4")).toBeInTheDocument();
  });

  it("opens the call behind a trial row", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderView();

    await user.click(screen.getByText("Because Handed to a person"));
    expect(onOpenCall).toHaveBeenCalledWith("c2");
  });

  it("offers Stop while answering, behind a confirm that stops", async () => {
    const user = userEvent.setup();
    const onStop = vi.fn().mockResolvedValue(undefined);
    renderView({
      ask: { ...ASK, status: "running" },
      onStop,
    });

    expect(screen.getByTestId("ask-status")).toHaveTextContent(
      "Answering… 3 of 3 trials",
    );
    expect(screen.getByRole("button", { name: "Ask again" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Stop" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Stop" }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("reads an ask the person stopped as Stopped", () => {
    renderView({
      ask: { ...ASK, status: "stopped", stop_cause: "person" },
    });
    expect(screen.getByTestId("ask-status")).toHaveTextContent(
      "Stopped · 3 of 3 trials read",
    );
  });

  it("opens unread rows and tiles whose call still exists and explains why each row was not read", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderView();

    const notReadRow = screen
      .getByText("Not captured: never uploaded.")
      .closest("tr");
    expect(notReadRow).toBeTruthy();
    await user.click(notReadRow);
    expect(onOpenCall).toHaveBeenCalledWith("c4");

    const grid = screen.getByTestId("every-trial");
    const notReadTile = within(grid).getByRole("button", {
      name: "Rebook, Not read",
    });
    expect(notReadTile).not.toBeDisabled();
    expect(notReadTile).not.toHaveAttribute("aria-disabled");
    await user.click(notReadTile);
    expect(onOpenCall).toHaveBeenCalledTimes(2);
    expect(onOpenCall).toHaveBeenLastCalledWith("c4");
  });

  it("shows an inline notice when clicking a Not read row whose call cannot be opened", async () => {
    const user = userEvent.setup();
    const ask = {
      ...ASK,
      results: [
        {
          call_execution_id: "gone-1",
          test_execution_id: "ex1",
          call_name: "Refund · Trial 1",
          question_key: "q1",
          state: "unmeasured",
          cause: "calls_gone",
          answer: null,
          score: null,
          confidence: null,
          reason: null,
          finished_at: "2026-11-30T14:50:28Z",
        },
      ],
    };
    const { onOpenCall } = renderView({ ask });

    const goneRow = screen.getByText("This call was deleted.").closest("tr");
    expect(goneRow).toBeTruthy();
    await user.click(goneRow);

    expect(onOpenCall).not.toHaveBeenCalled();
    expect(screen.getByTestId("not-read-trial-notice")).toHaveTextContent(
      /This call was deleted\./,
    );
  });

  it("shows an unavailable-call notice when clicking an answered row missing from a complete call index", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderView({
      calls: {
        byId: new Map(),
        complete: true,
        isLoading: false,
        error: null,
      },
    });

    const answeredRow = screen
      .getAllByText("Because Resolved")[0]
      .closest("tr");
    expect(answeredRow).toBeTruthy();
    await user.click(answeredRow);

    expect(onOpenCall).not.toHaveBeenCalled();
    const notice = screen.getByTestId("not-read-trial-notice");
    expect(notice).toHaveTextContent(
      /This call is no longer available to open\./,
    );
    expect(notice).not.toHaveTextContent(/Because Resolved/);
    expect(notice).not.toHaveTextContent(/This trial could not be read\./);
  });

  it("explains every unread state and cause and blocks opening only when the call cannot be opened", async () => {
    const user = userEvent.setup();
    const makeRow = (id, name, state, cause) => ({
      call_execution_id: id,
      test_execution_id: "ex1",
      call_name: name,
      question_key: "q1",
      state,
      cause,
      answer: null,
      score: null,
      confidence: null,
      reason: null,
      finished_at: "2026-11-30T14:50:28Z",
    });
    const results = [
      makeRow("u1", "Stop · Trial 1", "cancelled", "person"),
      makeRow("u2", "Cutoff · Trial 1", "infrastructure_error", "job_ended"),
      makeRow("u3", "Large · Trial 1", "unmeasured", "too_large"),
      makeRow("u4", "Gone · Trial 1", "unmeasured", "calls_gone"),
      makeRow("u5", "Missing · Trial 1", "unmeasured", "not_found"),
      makeRow("u6", "Input · Trial 1", "unmeasured", "input_missing"),
      makeRow("u7", "Expired · Trial 1", "unmeasured", "no_longer_kept"),
      makeRow("u8", "Tools · Trial 1", "not_applicable", "tool_calls"),
      makeRow("u9", "Unknown · Trial 1", "unmeasured", ""),
      makeRow("u10", "NoCall · Trial 1", "unmeasured", "not_uploaded"),
    ];
    const ask = {
      ...ASK,
      requested: results.length,
      questions: [
        {
          ...QUESTIONS[0],
          counts: counts({
            requested: results.length,
            answered: 0,
            unmeasured: 7,
            not_applicable: 1,
            cancelled: 1,
            infrastructure_error: 1,
          }),
        },
      ],
      results,
    };
    const calls = {
      byId: new Map(
        results
          .filter((r) => r.call_execution_id !== "u10")
          .map((r, i) => [
            r.call_execution_id,
            call(r.call_execution_id, r.call_name.split(" · ")[0], i + 1, "passed"),
          ]),
      ),
      complete: true,
      isLoading: false,
      error: null,
    };
    const { onOpenCall } = renderView({ ask, calls });

    expect(
      screen.getAllByText(
        "Left unread: the ask stopped before this trial was read.",
      ),
    ).toHaveLength(2);
    expect(screen.getByText("Too large to read.")).toBeInTheDocument();
    expect(screen.getByText("This call was deleted.")).toBeInTheDocument();
    expect(
      screen.getByText("This call is no longer in this workspace."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("An input the question reads is missing."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Not captured: no longer kept."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Tool calls is not part of this kind of call."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("This trial could not be read."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Not captured: never uploaded."),
    ).toBeInTheDocument();

    // Unread rows whose call exists (cancelled, too_large, not_applicable) still open.
    await user.click(screen.getByText("Too large to read.").closest("tr"));
    expect(onOpenCall).toHaveBeenCalledWith("u3");
    await user.click(
      screen
        .getByText("Tool calls is not part of this kind of call.")
        .closest("tr"),
    );
    expect(onOpenCall).toHaveBeenCalledWith("u8");

    // Deleted, not-found, and missing-call rows do not invoke onOpenCall.
    onOpenCall.mockClear();
    await user.click(screen.getByText("This call was deleted.").closest("tr"));
    await user.click(
      screen.getByText("This call is no longer in this workspace.").closest("tr"),
    );
    await user.click(
      screen.getByText("Not captured: never uploaded.").closest("tr"),
    );
    expect(onOpenCall).not.toHaveBeenCalled();

    // Tiles for blocked calls use aria-disabled (keeping Tooltip hover) and block clicks.
    const grid = screen.getByTestId("every-trial");
    const goneTile = within(grid).getByRole("button", {
      name: "Gone, Not read",
    });
    expect(goneTile).not.toBeDisabled();
    expect(goneTile).toHaveAttribute("aria-disabled", "true");
    await user.click(goneTile);
    expect(onOpenCall).not.toHaveBeenCalled();

    // Tiles for existing unread calls (e.g. cancelled) still open.
    const stopTile = within(grid).getByRole("button", {
      name: "Stop, waiting",
    });
    expect(stopTile).not.toHaveAttribute("aria-disabled");
    await user.click(stopTile);
    expect(onOpenCall).toHaveBeenCalledWith("u1");
  });

  it("still opens answered trials when the call index failed to load or is incomplete", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderView({
      calls: {
        byId: new Map(),
        complete: false,
        isLoading: false,
        error: new Error("network error"),
      },
    });
    // c1 and c3 both answered "Resolved" to the first question.
    for (const why of screen.getAllByText("Because Resolved")) {
      await user.click(why.closest("tr"));
    }
    expect(onOpenCall).toHaveBeenCalledWith("c1");
    expect(onOpenCall).toHaveBeenCalledWith("c3");
  });
});
