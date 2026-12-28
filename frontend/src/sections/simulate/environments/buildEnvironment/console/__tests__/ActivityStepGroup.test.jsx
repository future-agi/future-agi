import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";

import BuilderConsole from "../BuilderConsole";
import { Turn } from "../ConsoleTurn";
import {
  groupTurnSteps,
  mergeActivityTurns,
  summarizeStepGroup,
} from "../stepGroups";

const builderTurn = (steps, extra = {}) => ({
  id: "t1",
  role: "builder",
  steps,
  ...extra,
});

describe("ActivityStepGroup in ConsoleTurn and BuilderConsole", () => {
  it("collapses consecutive build activity steps between assistant messages by default and expands in order", async () => {
    render(
      <Turn
        turn={builderTurn([
          { id: "m1", kind: "note", text: "Starting the environment build." },
          {
            id: "g1",
            kind: "group",
            count: 2,
            lines: ["Scanning repository", "Moved to Generating world"],
          },
          {
            id: "s1",
            kind: "tool",
            label: "write_world",
            state: "completed",
            result: "Wrote world.py",
          },
          {
            id: "s2",
            kind: "file",
            path: "world.py",
            note: "seeded entities",
          },
          { id: "m2", kind: "note", text: "The world is ready." },
        ])}
      />,
    );

    // Assistant messages always stay visible outside any group.
    expect(
      screen.getByText("Starting the environment build."),
    ).toBeInTheDocument();
    expect(screen.getByText("The world is ready.")).toBeInTheDocument();

    // Consecutive activity folds into one collapsed row showing step count + stage.
    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "completed");
    expect(group).toHaveAttribute("data-message-id", "step-group-g1");
    expect(screen.getByTestId("step-group-status-icon")).toHaveAttribute(
      "data-status",
      "completed",
    );
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Ran 4 steps · generating world");
    expect(screen.queryByTestId("step-group-list")).toBeNull();
    expect(screen.queryByText("write_world")).toBeNull();

    // Expanding lists every step in order.
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAttribute("aria-controls", "step-group-g1-list");
    const list = screen.getByTestId("step-group-list");
    expect(list).toHaveAttribute("id", "step-group-g1-list");
    expect(list).toHaveTextContent(
      /Scanning repository.*Moved to Generating world.*write_world.*world\.py/,
    );

    // Clicking again collapses the group (Collapse unmounts after exit transition).
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await waitFor(() =>
      expect(screen.queryByTestId("step-group-list")).toBeNull(),
    );
  });

  it("shows the current running step and spinner while a group is running", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "read_agent",
            state: "completed",
            result: "ok",
          },
          {
            id: "s2",
            kind: "tool",
            label: "verify_scenarios",
            state: "running",
          },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "running");
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Running 2 steps · verify_scenarios");
    expect(screen.getByTestId("step-group-spinner")).toBeInTheDocument();
  });

  it("marks a group failed and keeps the failed step and error visible without expanding", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "install_deps",
            state: "completed",
            result: "installed",
          },
          {
            id: "s2",
            kind: "tool",
            label: "run_checks",
            state: "failed",
            result: "Exit code 1: missing STRIPE_KEY",
          },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "failed");
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Ran 2 steps · 1 failed · run_checks");
    expect(screen.getByTestId("step-group-failed-detail")).toHaveTextContent(
      "Exit code 1: missing STRIPE_KEY",
    );
    expect(screen.queryByText("install_deps")).toBeNull();

    // Expanding shows all steps in order.
    fireEvent.click(toggle);
    expect(screen.getByText("install_deps")).toBeInTheDocument();
    expect(screen.getByText("run_checks")).toBeInTheDocument();
  });

  it("shows a calm completed summary when intermediate failures self-corrected and later steps succeeded", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "check design",
            state: "failed",
            result: "Would not seal. design_suite_incomplete: missing edge case",
          },
          {
            id: "s2",
            kind: "tool",
            label: "write_scenario",
            state: "completed",
            result: "Added edge case scenario",
          },
          {
            id: "s3",
            kind: "tool",
            label: "check design",
            state: "failed",
            result: "Would not seal. missing check assertion",
          },
          {
            id: "s4",
            kind: "tool",
            label: "check design",
            state: "completed",
            result: "Sealed cleanly",
          },
          { id: "m1", kind: "note", text: "Environment built and sealed." },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "completed");
    expect(group).not.toHaveAttribute("data-has-failures");
    expect(group).toHaveAttribute("data-retried-count", "2");
    expect(screen.getByTestId("step-group-status-icon")).toHaveAttribute(
      "data-status",
      "completed",
    );
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Ran 4 steps · 2 retried");
    expect(screen.queryByTestId("step-group-failed-detail")).toBeNull();

    // Expanding still preserves every intermediate failed row and its error detail.
    fireEvent.click(toggle);
    expect(
      screen.getByText(
        "Would not seal. design_suite_incomplete: missing edge case",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Sealed cleanly")).toBeInTheDocument();
  });

  it("keeps danger styling when a failed step is followed by a different completed tool without retrying the failed step (P1-1)", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "validate_env",
            state: "failed",
            result: "Missing fixture",
          },
          {
            id: "s2",
            kind: "tool",
            label: "read_file",
            state: "completed",
            result: "Read config.json",
          },
          {
            id: "m1",
            kind: "note",
            text: "Validation still fails; I need your input.",
          },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "failed");
    expect(group).toHaveAttribute("data-has-failures", "true");
    expect(screen.getByTestId("step-group-toggle")).toHaveTextContent(
      "Ran 2 steps · 1 failed · validate_env",
    );
    expect(screen.getByTestId("step-group-failed-detail")).toHaveTextContent(
      "Missing fixture",
    );
  });

  it("keeps danger styling when a multi-target tool or default Tool label fails and later succeeds without matching target (P1-1)", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "submit_scenario",
            state: "failed",
            result: "scenario 3 rejected: missing rubric",
          },
          {
            id: "s2",
            kind: "tool",
            label: "submit_scenario",
            state: "completed",
            result: "scenario 4 saved",
          },
          { id: "m1", kind: "note", text: "Done." },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "failed");
    expect(group).toHaveAttribute("data-has-failures", "true");
    expect(screen.getByTestId("step-group-toggle")).toHaveTextContent(
      "Ran 2 steps · 1 failed · submit_scenario",
    );
  });

  it("keeps turn-level failure without blaming an already-recovered step or an earlier group (P2-4)", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "validate_env",
            state: "failed",
            result: "transient hiccup",
          },
          {
            id: "s2",
            kind: "tool",
            label: "validate_env",
            state: "completed",
            result: "ok",
          },
          { id: "n1", kind: "note", text: "Validation passed; deploying now." },
          {
            id: "s3",
            kind: "tool",
            label: "deploy",
            state: "failed",
            result: "timeout",
          },
          {
            id: "s4",
            kind: "tool",
            label: "read_logs",
            state: "completed",
            result: "collected logs",
          },
          { id: "e1", kind: "error", text: "The turn failed." },
        ])}
      />,
    );

    const groups = screen.getAllByTestId("activity-step-group");
    expect(groups).toHaveLength(2);
    // Group 1 fully recovered and a later group owns the failure.
    expect(groups[0]).toHaveAttribute("data-state", "completed");
    expect(groups[0]).not.toHaveAttribute("data-has-failures");
    // Group 2 remains red and names the unrecovered deploy failure.
    expect(groups[1]).toHaveAttribute("data-state", "failed");
    expect(groups[1]).toHaveAttribute("data-has-failures", "true");
    expect(screen.getAllByTestId("step-group-toggle")[1]).toHaveTextContent(
      "Ran 2 steps · 1 failed · deploy",
    );
  });

  it("keeps danger styling when an error occurs later in the turn after an intervening note (P1-1)", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "check design",
            state: "failed",
            result: "Would not seal",
          },
          {
            id: "s2",
            kind: "tool",
            label: "check design",
            state: "completed",
            result: "Passed check",
          },
          { id: "n1", kind: "note", text: "Continuing to finalize." },
          { id: "e1", kind: "error", text: "The turn failed." },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "failed");
    expect(group).toHaveAttribute("data-has-failures", "true");
    // P2-4: Does not blame the already-recovered check design step in failedDetail.
    expect(screen.getByTestId("step-group-toggle")).toHaveTextContent(
      "Ran 2 steps · 1 retried · turn failed",
    );
    expect(screen.queryByTestId("step-group-failed-detail")).toBeNull();
  });

  it("keeps danger styling across a Background run activity stage transition followed by turn failure (P1-1)", () => {
    const turns = [
      {
        id: "b1",
        role: "builder",
        steps: [
          {
            id: "s1",
            kind: "tool",
            label: "check design",
            state: "failed",
            result: "Would not seal",
          },
          {
            id: "s2",
            kind: "tool",
            label: "check design",
            state: "completed",
            result: "Passed check",
          },
        ],
      },
      {
        id: "bg1",
        role: "builder",
        title: "Background run activity",
        steps: [
          {
            id: "g1",
            kind: "group",
            count: 1,
            lines: ["Moved to Validation"],
          },
        ],
      },
      {
        id: "b2",
        role: "builder",
        steps: [{ id: "e1", kind: "error", text: "The turn failed." }],
      },
    ];

    render(<BuilderConsole turns={turns} running={false} />);

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "failed");
    expect(group).toHaveAttribute("data-has-failures", "true");
  });

  it("shows calm retried count while still running once earlier failures have recovered (P2-1)", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "check_design",
            state: "failed",
            result: "Would not seal",
          },
          {
            id: "s2",
            kind: "tool",
            label: "write_fix",
            state: "completed",
            result: "ok",
          },
          {
            id: "s3",
            kind: "tool",
            label: "check design",
            state: "completed",
            result: "ok",
          },
          {
            id: "s4",
            kind: "tool",
            label: "seal_release",
            state: "running",
          },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "running");
    expect(group).not.toHaveAttribute("data-has-failures");
    expect(group).toHaveAttribute("data-retried-count", "1");
    expect(screen.getByTestId("step-group-toggle")).toHaveTextContent(
      "Running 4 steps · 1 retried · seal_release",
    );
    expect(screen.queryByTestId("step-group-failed-detail")).toBeNull();
  });

  it("keeps danger styling when the turn ended in an error even if a step completed after a failure", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "check design",
            state: "failed",
            result: "Would not seal",
          },
          {
            id: "s2",
            kind: "tool",
            label: "write_file",
            state: "completed",
            result: "Updated draft",
          },
          { id: "e1", kind: "error", text: "The turn failed." },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "failed");
    expect(group).toHaveAttribute("data-has-failures", "true");
    expect(screen.getByTestId("step-group-toggle")).toHaveTextContent(
      "Ran 2 steps · 1 failed · check design",
    );
  });

  it("keeps earlier failures visible with danger styling while a later step is running", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "install_deps",
            state: "failed",
            result: "Exit code 1: missing STRIPE_KEY",
          },
          {
            id: "s2",
            kind: "tool",
            label: "retry_install",
            state: "running",
          },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "running");
    expect(group).toHaveAttribute("data-has-failures", "true");
    expect(screen.getByTestId("step-group-spinner")).toBeInTheDocument();
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent(
      "Running 2 steps · 1 failed · retry_install",
    );
    expect(screen.getByTestId("step-group-failed-detail")).toHaveTextContent(
      "install_deps: Exit code 1: missing STRIPE_KEY",
    );
  });

  it("renders interrupted step groups as unfinished rather than green success", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "read_agent",
            state: "completed",
            result: "ok",
          },
          {
            id: "s2",
            kind: "tool",
            label: "verify_scenarios",
            state: "interrupted",
            result: "Didn't finish",
          },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "interrupted");
    expect(screen.getByTestId("step-group-status-icon")).toHaveAttribute(
      "data-status",
      "interrupted",
    );
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Ran 2 steps · 1 didn't finish");

    fireEvent.click(toggle);
    expect(screen.getByText("verify_scenarios")).toBeInTheDocument();
    expect(screen.getByText("Didn't finish")).toBeInTheDocument();
  });

  it("never hides user questions inside a step group", () => {
    const question = {
      prompt: "Which entrypoint should we build?",
      options: [{ label: "app.py" }, { label: "server.py" }],
      multiSelect: false,
      step: 1,
      total: 1,
    };

    render(
      <Turn
        turn={builderTurn([
          { id: "s1", kind: "tool", label: "scan_files", state: "completed" },
          { id: "s2", kind: "tool", label: "read_config", state: "completed" },
          { id: "q1", kind: "ask", question, onSubmit: vi.fn() },
          { id: "s3", kind: "tool", label: "build_image", state: "completed" },
          { id: "s4", kind: "tool", label: "run_smoke", state: "completed" },
        ])}
      />,
    );

    // Question stays visible outside both collapsed groups.
    expect(
      screen.getByText("Which entrypoint should we build?"),
    ).toBeInTheDocument();
    const toggles = screen.getAllByTestId("step-group-toggle");
    expect(toggles).toHaveLength(2);
    expect(toggles[0]).toHaveTextContent("Ran 2 steps");
    expect(toggles[1]).toHaveTextContent("Ran 2 steps");
    expect(screen.queryByText("scan_files")).toBeNull();
    expect(screen.queryByText("build_image")).toBeNull();
  });

  it("reveals a tool step's full output on click after expanding the group", () => {
    render(
      <Turn
        turn={builderTurn([
          { id: "s1", kind: "tool", label: "prepare_env", state: "completed" },
          {
            id: "s2",
            kind: "tool",
            label: "run_build_check",
            state: "completed",
            result: '{"passed":4,"status":"ok"}',
          },
        ])}
      />,
    );

    // Step details stay hidden while the group is collapsed.
    expect(screen.queryByTestId("tool-step-output")).toBeNull();

    // Expand group, then click step to reveal its formatted tool output.
    fireEvent.click(screen.getByTestId("step-group-toggle"));
    expect(screen.queryByTestId("tool-step-output")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "run_build_check" }));
    expect(screen.getByTestId("tool-step-output")).toHaveTextContent(
      '"passed": 4',
    );
  });

  it("merges adjacent background run activity and tool turns in BuilderConsole into one group", () => {
    const turns = [
      {
        id: "bg-1",
        role: "builder",
        title: "Background run activity",
        steps: [
          {
            id: "g1",
            kind: "group",
            count: 2,
            lines: ["Extracting tools", "Moved to Generating world"],
          },
        ],
      },
      {
        id: "b-1",
        role: "builder",
        steps: [
          {
            id: "s1",
            kind: "tool",
            label: "seed_world",
            state: "completed",
            result: "ok",
          },
          { id: "m1", kind: "note", text: "Environment built." },
        ],
      },
    ];

    render(<BuilderConsole turns={turns} running={false} />);

    expect(screen.getByText("Environment built.")).toBeInTheDocument();
    expect(screen.queryByText("Background run activity")).toBeNull();
    const toggle = screen.getByTestId("step-group-toggle");
    expect(toggle).toHaveTextContent("Ran 3 steps · generating world");
    expect(screen.queryByText("seed_world")).toBeNull();

    fireEvent.click(toggle);
    expect(screen.getByText("Extracting tools")).toBeInTheDocument();
    expect(screen.getByText("seed_world")).toBeInTheDocument();
  });
});

describe("stepGroups pure helpers", () => {
  it("keeps a single standalone tool or group unbundled and bundles 2+ consecutive activity steps", () => {
    expect(groupTurnSteps([])).toEqual([]);
    const singleTool = [{ id: "t1", kind: "tool", label: "Read" }];
    expect(groupTurnSteps(singleTool)).toEqual([
      { type: "step", step: singleTool[0] },
    ]);

    const singleGroup = [
      { id: "g1", kind: "group", count: 2, lines: ["a", "b"] },
    ];
    expect(groupTurnSteps(singleGroup)).toEqual([
      { type: "step", step: singleGroup[0] },
    ]);

    const multi = groupTurnSteps([
      { id: "t1", kind: "tool", label: "Read", state: "completed" },
      { id: "f1", kind: "file", path: "a.py", note: "created" },
    ]);
    expect(multi).toHaveLength(1);
    expect(multi[0].type).toBe("group");
    expect(multi[0].steps).toHaveLength(2);
  });

  it("merges interleaved background activity turns without merging across user or custom-titled turns", () => {
    const merged = mergeActivityTurns([
      {
        id: "b1",
        role: "builder",
        steps: [
          { id: "n1", kind: "note", text: "Working on it." },
          { id: "t1", kind: "tool", label: "scan", state: "completed" },
        ],
      },
      {
        id: "bg1",
        role: "builder",
        title: "Background run activity",
        steps: [
          {
            id: "g1",
            kind: "group",
            count: 1,
            lines: ["Moved to Writing scenarios"],
          },
        ],
      },
      {
        id: "b2",
        role: "builder",
        steps: [
          { id: "t2", kind: "tool", label: "prove", state: "completed" },
          { id: "n2", kind: "note", text: "All done." },
        ],
      },
    ]);

    expect(merged).toHaveLength(1);
    expect(merged[0].steps).toHaveLength(5);

    const grouped = groupTurnSteps(merged[0].steps);
    expect(grouped.map((g) => g.type)).toEqual(["step", "group", "step"]);
    expect(summarizeStepGroup(grouped[1].steps).summary).toBe(
      "Ran 3 steps · writing scenarios",
    );
  });

  it("summarizes mixed failed+running and interrupted step groups accurately", () => {
    const failedWhileRunning = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "install_deps",
        state: "failed",
        result: "Exit code 1",
      },
      { id: "s2", kind: "tool", label: "retry_install", state: "running" },
    ]);
    expect(failedWhileRunning.status).toBe("running");
    expect(failedWhileRunning.failedCount).toBe(1);
    expect(failedWhileRunning.summary).toBe(
      "Running 2 steps · 1 failed · retry_install",
    );
    expect(failedWhileRunning.failedDetail).toBe("install_deps: Exit code 1");

    const interrupted = summarizeStepGroup([
      { id: "s1", kind: "tool", label: "read_agent", state: "completed" },
      {
        id: "s2",
        kind: "tool",
        label: "verify_scenarios",
        state: "interrupted",
        result: "Didn't finish",
      },
    ]);
    expect(interrupted.status).toBe("interrupted");
    expect(interrupted.interruptedCount).toBe(1);
    expect(interrupted.summary).toBe("Ran 2 steps · 1 didn't finish");
  });

  it("treats intermediate failures followed by completed work steps as recovered, while keeping unrecovered failures failed", () => {
    const recovered = summarizeStepGroup([
      {
        id: "g1",
        kind: "activity",
        text: "Moved to Finalizing",
        state: "completed",
      },
      {
        id: "s1",
        kind: "tool",
        label: "check design",
        state: "failed",
        result: "design_suite_incomplete",
      },
      {
        id: "s2",
        kind: "tool",
        label: "check design",
        state: "completed",
        result: "ok",
      },
    ]);
    expect(recovered.status).toBe("completed");
    expect(recovered.failedCount).toBe(0);
    expect(recovered.retriedCount).toBe(1);
    expect(recovered.failedDetail).toBe("");
    expect(recovered.summary).toBe("Ran 3 steps · 1 retried · finalizing");

    // Failed step followed only by an activity line (no completed work step) stays failed.
    const activityOnlyAfterFailure = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "run_checks",
        state: "failed",
        result: "exit 1",
      },
      {
        id: "a1",
        kind: "activity",
        text: "Moved to Failed",
        state: "completed",
      },
    ]);
    expect(activityOnlyAfterFailure.status).toBe("failed");
    expect(activityOnlyAfterFailure.failedCount).toBe(1);

    // Failed step followed by an interrupted step stays failed.
    const interruptedAfterFailure = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "check design",
        state: "failed",
        result: "gap",
      },
      {
        id: "s2",
        kind: "tool",
        label: "write_fix",
        state: "completed",
        result: "ok",
      },
      {
        id: "s3",
        kind: "tool",
        label: "check design",
        state: "interrupted",
        result: "Didn't finish",
      },
    ]);
    expect(interruptedAfterFailure.status).toBe("failed");
    expect(interruptedAfterFailure.failedCount).toBe(1);

    // Failed step followed only by a DIFFERENT completed tool (no matching retry) stays failed.
    const differentToolAfterFailure = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "validate_env",
        state: "failed",
        result: "missing fixture",
      },
      {
        id: "s2",
        kind: "tool",
        label: "read_file",
        state: "completed",
        result: "ok",
      },
    ]);
    expect(differentToolAfterFailure.status).toBe("failed");
    expect(differentToolAfterFailure.failedCount).toBe(1);
    expect(differentToolAfterFailure.summary).toBe(
      "Ran 2 steps · 1 failed · validate_env",
    );

    // Partial recovery across two failed tools stays failed on the unrecovered tool.
    const partialRecovery = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "check_design",
        state: "failed",
        result: "gap",
      },
      {
        id: "s2",
        kind: "tool",
        label: "validate_env",
        state: "failed",
        result: "timeout",
      },
      {
        id: "s3",
        kind: "tool",
        label: "check design",
        state: "completed",
        result: "ok",
      },
    ]);
    expect(partialRecovery.status).toBe("failed");
    expect(partialRecovery.failedCount).toBe(1);
    expect(partialRecovery.summary).toBe(
      "Ran 3 steps · 1 failed · validate_env",
    );

    // P1-1: Generic "Tool", run_command, and submit_scenario with different or missing targets never recover.
    const genericTool = summarizeStepGroup([
      { id: "s1", kind: "tool", label: "Tool", state: "failed", result: "err" },
      { id: "s2", kind: "tool", label: "Tool", state: "completed", result: "ok" },
    ]);
    expect(genericTool.status).toBe("failed");

    const differentTargets = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "run_command",
        target: "pytest",
        state: "failed",
        result: "exit 1",
      },
      {
        id: "s2",
        kind: "tool",
        label: "run_command",
        target: "ls",
        state: "completed",
        result: "ok",
      },
    ]);
    expect(differentTargets.status).toBe("failed");

    const matchingTargets = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        label: "submit_scenario",
        target: "scenario_3",
        state: "failed",
        result: "missing rubric",
      },
      {
        id: "s2",
        kind: "tool",
        label: "submit_scenario",
        target: "scenario_3",
        state: "completed",
        result: "saved",
      },
    ]);
    expect(matchingTargets.status).toBe("completed");
    expect(matchingTargets.retriedCount).toBe(1);

    // Explicit turnFailed keeps the group failed without blaming the already-recovered step (P2-4).
    const failedTurn = summarizeStepGroup(
      [
        {
          id: "s1",
          kind: "tool",
          label: "check design",
          state: "failed",
          result: "gap",
        },
        {
          id: "s2",
          kind: "tool",
          label: "check design",
          state: "completed",
          result: "ok",
        },
      ],
      { turnFailed: true },
    );
    expect(failedTurn.status).toBe("failed");
    expect(failedTurn.failedStep).toBeNull();
    expect(failedTurn.failedDetail).toBe("");
    expect(failedTurn.summary).toBe("Ran 2 steps · 1 retried · turn failed");

    // Round-3 P1-1: Default-deny recovery allowlist — multi-target write tools &
    // MCP-namespaced write tools without matching targets NEVER turn green.
    for (const stepSpec of [
      { tool: "edit_scenario", label: "edit_scenario" },
      { tool: "define_tool", label: "define_tool" },
      { tool: "change_data", label: "change_data" },
      { tool: "import_rows", label: "import_rows" },
      { tool: "seed", label: "seed" },
      { tool: "mcp__fi__submit_scenario", label: "mcp__fi__submit_scenario" },
      { label: "Edit" },
    ]) {
      const res = summarizeStepGroup([
        { id: "s1", kind: "tool", ...stepSpec, state: "failed", result: "err" },
        { id: "s2", kind: "tool", ...stepSpec, state: "completed", result: "ok" },
      ]);
      expect(res.status).toBe("failed");
      expect(res.failedCount).toBe(1);
    }

    // MCP-prefixed singleton tool (mcp__fi__check_design) and build-stage singleton
    // (submit_contract) still recover cleanly.
    for (const toolName of ["mcp__fi__check_design", "submit_contract"]) {
      const singletonRes = summarizeStepGroup([
        {
          id: "s1",
          kind: "tool",
          tool: toolName,
          label: toolName,
          state: "failed",
          result: "validation rejected",
        },
        {
          id: "s2",
          kind: "tool",
          tool: toolName,
          label: toolName,
          state: "completed",
          result: "ok",
        },
      ]);
      expect(singletonRes.status).toBe("completed");
      expect(singletonRes.retriedCount).toBe(1);
    }

    // Explicit matching target allows recovery for write tools; mismatched targets stay failed.
    const editSameTarget = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        tool: "edit_scenario",
        target: "scn_1",
        state: "failed",
        result: "invalid rubric",
      },
      {
        id: "s2",
        kind: "tool",
        tool: "edit_scenario",
        target: "scn_1",
        state: "completed",
        result: "saved",
      },
    ]);
    expect(editSameTarget.status).toBe("completed");
    expect(editSameTarget.retriedCount).toBe(1);

    const editDiffTarget = summarizeStepGroup([
      {
        id: "s1",
        kind: "tool",
        tool: "edit_scenario",
        target: "scn_1",
        state: "failed",
        result: "invalid rubric",
      },
      {
        id: "s2",
        kind: "tool",
        tool: "edit_scenario",
        target: "scn_2",
        state: "completed",
        result: "saved",
      },
    ]);
    expect(editDiffTarget.status).toBe("failed");
  });

  it("keeps an earlier recovered group calm when a standalone ungrouped failed step precedes the turn error (R3 P2-7)", () => {
    render(
      <Turn
        turn={builderTurn([
          {
            id: "s1",
            kind: "tool",
            label: "validate_env",
            state: "failed",
            result: "transient hiccup",
          },
          {
            id: "s2",
            kind: "tool",
            label: "validate_env",
            state: "completed",
            result: "ok",
          },
          { id: "n1", kind: "note", text: "Deploying now." },
          {
            id: "s3",
            kind: "tool",
            label: "deploy",
            state: "failed",
            result: "timeout",
          },
          { id: "e1", kind: "error", text: "The turn failed." },
        ])}
      />,
    );

    const group = screen.getByTestId("activity-step-group");
    expect(group).toHaveAttribute("data-state", "completed");
    expect(group).not.toHaveAttribute("data-has-failures");
  });
});
