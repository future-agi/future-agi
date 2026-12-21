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

  it("shows a No transcript for this trial notice when clicking a Not read row", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderView();

    await user.click(legendChip("Not read"));
    const unreadRows = screen.getAllByText("Not read");
    await user.click(unreadRows[unreadRows.length - 1]);

    expect(onOpenCall).not.toHaveBeenCalled();
    expect(screen.getByTestId("not-read-trial-notice")).toHaveTextContent(
      /No transcript for this trial/,
    );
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
});
