/* eslint-disable react/prop-types */
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import ReadyToRun from "../ReadyToRun";

vi.mock("../../store", () => ({ useSimStore: () => ({ state: {} }) }));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const scenarios = [
  { id: "s1", title: "Order lookup", subgoals: [{ id: "g" }] },
  { id: "s2", title: "Late refund", subgoals: [{ id: "g" }] },
  { id: "s3", title: "Seed check", subgoals: [{ id: "g" }] },
];

/* Every group at once: a value to add (Needs you), a rebuild (Builder chat
   can fix), a stale reset (Re-check to confirm) and an untested stop (a
   limit line). */
const report = {
  rows: [
    {
      id: "start",
      label: "Starts",
      status: "supported",
      detail: "Starts.",
    },
    {
      id: "continuity",
      label: "Keeps the conversation",
      status: "blocked",
      detail: "The conversation resets every turn — turn 2 arrived alone.",
      affected: ["s3"],
      fixId: "session",
      fix: { would: "Each turn carries the session" },
    },
    {
      id: "toolSchema",
      label: "Tool arguments",
      status: "blocked",
      detail:
        "lookup_order now takes order_id — the world still answers the old arguments.",
      affected: ["s1"],
      repair: "rebuild",
      fixId: "toolSchema",
    },
    {
      id: "reset",
      label: "Resets",
      status: "stale",
      detail: "Was Supported. Scenarios changed after the last check.",
      affected: ["s2"],
    },
    {
      id: "cancel",
      label: "Stop",
      status: "untested",
      measuredOnStop: true,
      detail: "Measured the first time a run is stopped.",
    },
  ],
  scope: { blocked: [{ id: "s1" }, { id: "s3" }], requested: 3, runnable: 1 },
  validation: { state: "stale", at: Date.now() - 60000 },
};

const kit = {
  spec: { sessionField: "" },
  rebuild: vi.fn(),
  applyRepair: vi.fn(),
  agent: { key: "agent-1" },
};

const renderPanel = (props = {}) =>
  render(
    <ReadyToRun
      report={report}
      scenarios={scenarios}
      evalCount={1}
      fixKit={kit}
      onCheck={vi.fn()}
      {...props}
    />,
  );

describe("ReadyToRun (PR #4135 layout)", () => {
  it("counts blockers in the header and groups lines by who fixes them", () => {
    renderPanel();
    expect(screen.getByText("Ready to run")).toBeInTheDocument();
    expect(screen.getByText(/2 blockers to fix/)).toBeInTheDocument();

    const needs = screen.getByRole("region", { name: /Needs you/ });
    expect(within(needs).getByText("Starts and replies")).toBeInTheDocument();
    const builder = screen.getByRole("region", {
      name: /Builder chat can fix/,
    });
    expect(
      within(builder).getByText("Tools wired to the test world"),
    ).toBeInTheDocument();
    expect(
      within(builder).getByRole("button", { name: "Fix with builder chat" }),
    ).toBeInTheDocument();
    const recheck = screen.getByRole("region", { name: /Re-check to confirm/ });
    expect(within(recheck).getByText("World resets")).toBeInTheDocument();
    expect(
      within(recheck).getByText("Scenarios changed after the last check"),
    ).toBeInTheDocument();
  });

  it("shows limits and what's ready as lines under the groups", () => {
    renderPanel();
    expect(
      screen.getByText("Run can be stopped: Untested"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("No run of this agent stopped yet"),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Also ready: /)).toHaveTextContent(
      "Evidence the checks need, Grading coverage",
    );
  });

  it("sends the ticked builder lines to the builder chat together", () => {
    const onFixInBuilder = vi.fn();
    renderPanel({ onFixInBuilder });
    fireEvent.click(
      screen.getByRole("button", { name: "Fix with builder chat" }),
    );
    expect(onFixInBuilder).toHaveBeenCalledWith([
      expect.objectContaining({ id: "tools", kind: "rebuild" }),
    ]);
  });

  it("unticking every builder line turns its send button off", () => {
    renderPanel({ onFixInBuilder: vi.fn() });
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Select every line the builder chat can fix",
      }),
    );
    expect(
      screen.getByRole("button", { name: "Fix with builder chat" }),
    ).toBeDisabled();
  });

  it("opens a builder line on what we saw, what it sends and Fix just this one", async () => {
    const onFixInBuilder = vi.fn();
    renderPanel({ onFixInBuilder });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Details for Tools wired to the test world",
      }),
    );
    /* Only one line is open: the default one closes as this one opens. */
    await waitFor(() =>
      expect(screen.getAllByText("What we saw")).toHaveLength(1),
    );
    expect(screen.getByText("Waits on it")).toBeInTheDocument();
    expect(screen.getByText("Order lookup")).toBeInTheDocument();
    expect(
      screen.getByText("Sends this to the builder chat"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Fix just this one" }));
    expect(onFixInBuilder).toHaveBeenCalledTimes(1);
  });

  it("opens the first blocker on its own, so its fix shows without a click", async () => {
    renderPanel();
    expect(screen.getAllByText("What we saw")).toHaveLength(1);
    expect(
      screen.getByRole("textbox", { name: "Session ID field" }),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Details for Starts and replies" }),
    );
    await waitFor(() =>
      expect(screen.queryByText("What we saw")).not.toBeInTheDocument(),
    );
  });

  it("makes the open fix the primary button when the run can't start", () => {
    const { unmount } = renderPanel();
    expect(
      screen.getByRole("button", { name: "Save and re-check" }),
    ).toHaveClass("MuiButton-outlined");
    unmount();
    renderPanel({ runBlocked: true });
    expect(
      screen.getByRole("button", { name: "Save and re-check" }),
    ).toHaveClass("MuiButton-containedPrimary");
  });

  it("asks for a missing value in place and saves it", () => {
    renderPanel();
    const input = screen.getByRole("textbox", { name: "Session ID field" });
    fireEvent.change(input, { target: { value: "session_id" } });
    fireEvent.click(screen.getByRole("button", { name: "Save and re-check" }));
    expect(kit.applyRepair).toHaveBeenCalledWith("session", "session_id");
  });

  it("opens a re-check line on what it checks and why again", () => {
    renderPanel();
    fireEvent.click(
      screen.getByRole("button", { name: "Details for World resets" }),
    );
    expect(screen.getByText("What it checks")).toBeInTheDocument();
    expect(screen.getByText("Why again")).toBeInTheDocument();
  });

  it("says what gets checked and the 45-minute limit when the pair was never checked", () => {
    const unchecked = {
      rows: [
        {
          id: "start",
          label: "Starts",
          status: "untested",
          detail: "Not checked.",
        },
        {
          id: "reset",
          label: "Resets",
          status: "untested",
          detail: "Not checked.",
        },
      ],
      scope: { blocked: [], requested: 3, runnable: 3 },
      validation: null,
    };
    renderPanel({ report: unchecked });
    expect(
      screen.getByText("Start, reset get checked together · up to 45 min"),
    ).toBeInTheDocument();
    expect(screen.getByText(/No blocker/)).toBeInTheDocument();
  });

  it("counts derived sub-goals for grading coverage, like the Scenarios table", () => {
    const bare = scenarios.map(({ subgoals, ...s }) => s);
    const ready = {
      rows: [{ id: "start", label: "Starts", status: "supported" }],
      scope: { blocked: [], requested: 3, runnable: 3 },
      validation: { state: "ready", at: Date.now() },
    };
    const { unmount } = renderPanel({
      report: ready,
      scenarios: bare,
      evalCount: 0,
    });
    expect(
      screen.getByText("3 scenarios have no check that can grade it"),
    ).toBeInTheDocument();
    unmount();
    renderPanel({
      report: ready,
      scenarios: bare,
      evalCount: 0,
      subGoalsOf: () => [{ id: "derived" }],
    });
    expect(
      screen.queryByText(/no check that can grade it/),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/ready: .*Grading coverage/)).toBeInTheDocument();
  });

  it("reads All ready when nothing is open", () => {
    renderPanel({
      report: {
        rows: [{ id: "start", label: "Starts", status: "supported" }],
        scope: { blocked: [], requested: 3, runnable: 3 },
        validation: { state: "ready", at: Date.now() },
      },
    });
    expect(screen.getByText(/^All ready: /)).toBeInTheDocument();
  });
});
