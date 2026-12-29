import { describe, it, expect, vi, beforeEach } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";

const asked = [];
let routes;
vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrialRoutes: (...args) => {
    asked.push(args);
    return { data: routes };
  },
}));

const { default: TrialRoutes } = await import("../TrialRoutes");
const { resetTrialRoutesView } = await import("../store");
const { TRIAL_ROUTES_COPY: R } = await import("../../callTraces.constants");

const column = (to) => ({
  key: `handoff:coordinator:>worker:${to}`,
  kind: "handoff",
  from_kind: "coordinator",
  from_id: null,
  from_name: "Returns coordinator",
  to_kind: "worker",
  to_id: to,
  to_name: `${to} worker`,
  tool: null,
});
const cell = (state, step) => ({
  state,
  step,
  steps: step == null ? [] : [step],
  count: 1,
});
const trial = (number, result, cells, route = "recorded") => ({
  number,
  call_execution_id: `c${number}`,
  result,
  route,
  cells,
});
// Trials 1 and 3 asked the refund worker; trial 2's refund worker never answered.
const SPLIT = {
  scenario_key: "refund",
  tool_calls: false,
  columns: [column("lookup"), column("refund")],
  trials: [
    trial(1, "passed", [cell("step", 1), cell("step", 5)]),
    trial(2, "failed", [cell("step", 1), cell("no_answer", 5)]),
    trial(3, "passed", [cell("step", 1), cell("step", 4)]),
  ],
  split: {
    column: 1,
    key: "handoff:coordinator:>worker:refund",
    groups: [
      { state: "step", count: 1, trials: [1, 3] },
      { state: "no_answer", count: 1, trials: [2] },
    ],
  },
  same_route: false,
};

const draw = (props = {}) => {
  const onOpen = vi.fn();
  render(
    <TrialRoutes
      testExecutionId="ex1"
      scenarioKey="refund"
      currentId="c1"
      onOpen={onOpen}
      {...props}
    />,
  );
  return onOpen;
};

describe("TrialRoutes", () => {
  beforeEach(() => {
    asked.length = 0;
    routes = SPLIT;
    resetTrialRoutesView();
  });

  it("stays open, with its tool-call columns, when the next trial's panel opens", () => {
    const { unmount } = render(
      <TrialRoutes
        testExecutionId="ex1"
        scenarioKey="refund"
        currentId="c1"
        onOpen={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Show trials" }));
    fireEvent.click(screen.getByRole("button", { name: "Show tool calls" }));
    unmount();
    render(
      <TrialRoutes
        testExecutionId="ex1"
        scenarioKey="refund"
        currentId="c2"
        onOpen={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Hide trials" }),
    ).toBeInTheDocument();
    expect(asked.at(-1)).toEqual(["ex1", "refund", true]);
  });

  it("says where the trials first went differently and how each went", () => {
    draw();
    expect(screen.getByText(/^3 trials$/)).toBeInTheDocument();
    expect(screen.getByTestId("trial-routes-split")).toHaveTextContent(
      "Split at Returns coordinator → refund worker: Asked in trials 1 and 3 · No answer in trial 2",
    );
  });

  it("says every trial took the same route when none differ", () => {
    routes = { ...SPLIT, split: null, same_route: true };
    draw();
    expect(screen.getByTestId("trial-routes-split")).toHaveTextContent(
      "Every trial took the same route",
    );
  });

  it("says only the compared trials took the same route when one was not compared", () => {
    routes = {
      ...SPLIT,
      split: null,
      same_route: true,
      trials: [...SPLIT.trials, trial(4, "failed", null, "not_finished")],
    };
    draw();
    expect(screen.getByTestId("trial-routes-split")).toHaveTextContent(
      "Every compared trial took the same route",
    );
  });

  it("claims no route when fewer than two trials could be compared", () => {
    routes = {
      ...SPLIT,
      split: null,
      same_route: true,
      trials: [
        SPLIT.trials[0],
        trial(2, "failed", null, "not_finished"),
        trial(3, "failed", null, "unreadable"),
      ],
    };
    draw();
    expect(screen.getByTestId("trial-routes-split")).toHaveTextContent(
      "Fewer than two trials could be compared",
    );
  });

  it("shows nothing for a scenario with fewer than two trials", () => {
    routes = { ...SPLIT, trials: SPLIT.trials.slice(0, 1) };
    draw();
    expect(screen.queryByTestId("trial-routes-split")).toBeNull();
  });

  it("opens a trial at the step a cell names", () => {
    const onOpen = draw();
    fireEvent.click(screen.getByRole("button", { name: "Show trials" }));
    // Trial 2's cells: asked the lookup worker at step 1, no answer from the refund worker at step 5.
    const [, noAnswer] = screen.getAllByRole("button", {
      name: "Open trial 2 at this step",
    });
    fireEvent.click(noAnswer);
    expect(onOpen).toHaveBeenCalledWith("c2", 5);
  });

  it("names a cut-short column in full on hover", async () => {
    draw();
    fireEvent.click(screen.getByRole("button", { name: "Show trials" }));
    const header = screen
      .getAllByText("Returns coordinator → refund worker")
      .find((one) => one.closest("th"));
    fireEvent.mouseOver(header);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Returns coordinator → refund worker",
    );
  });

  it("lists a trial it did not compare, with the reason", () => {
    routes = {
      ...SPLIT,
      trials: [...SPLIT.trials, trial(4, "failed", null, "not_finished")],
    };
    draw();
    fireEvent.click(screen.getByRole("button", { name: "Show trials" }));
    expect(
      screen.getByText("Not compared: the trial didn't finish"),
    ).toBeInTheDocument();
  });

  it("says a trial never called a tool, not that it never asked", () => {
    routes = {
      ...SPLIT,
      columns: [
        ...SPLIT.columns,
        {
          ...column("lookup"),
          key: "tool:worker:lookup:find_order",
          kind: "tool_call",
          tool: "find_order",
        },
      ],
      trials: SPLIT.trials.map((one) => ({
        ...one,
        cells: [...one.cells, cell("absent", null)],
      })),
    };
    draw();
    fireEvent.click(screen.getByRole("button", { name: "Show trials" }));
    expect(screen.getAllByText("Not called")).toHaveLength(3);
    expect(screen.queryByText("Not asked")).toBeNull();
  });

  it("asks for tool-call columns only when they are switched on", () => {
    draw();
    expect(asked.at(-1)).toEqual(["ex1", "refund", false]);
    fireEvent.click(screen.getByRole("button", { name: "Show trials" }));
    fireEvent.click(screen.getByRole("button", { name: "Show tool calls" }));
    expect(asked.at(-1)).toEqual(["ex1", "refund", true]);
  });
  it("offers to compare the open trial with one that ended differently, only where the trials split", () => {
    const onCompare = vi.fn();
    draw({ onCompare });
    fireEvent.click(screen.getByRole("button", { name: "Compare 1 with 2" }));
    expect(onCompare).toHaveBeenCalledWith("c2", 1, 2);
    cleanup();
    routes = { ...SPLIT, split: null, same_route: true };
    draw({ onCompare });
    expect(screen.queryByRole("button", { name: /^Compare/ })).toBeNull();
  });

  it("offers the trial the server's split put apart, never one that took the same route", () => {
    // Three passing trials: 1 and 2 took the same route, 3 split off.
    routes = {
      ...SPLIT,
      trials: [
        trial(1, "passed", [cell("step", 1), cell("step", 5)]),
        trial(2, "passed", [cell("step", 1), cell("step", 5)]),
        trial(3, "passed", [cell("step", 1), cell("refused", 4)]),
      ],
      split: {
        column: 1,
        key: "handoff:coordinator:>worker:refund",
        groups: [
          { state: "step", count: 1, trials: [1, 2] },
          { state: "refused", count: 1, trials: [3] },
        ],
      },
    };
    const onCompare = vi.fn();
    draw({ onCompare });
    fireEvent.click(screen.getByRole("button", { name: "Compare 1 with 3" }));
    expect(onCompare).toHaveBeenCalledWith("c3", 1, 3);
    expect(
      screen.queryByRole("button", { name: "Compare 1 with 2" }),
    ).toBeNull();
    // Any other trial can still be picked, each named with how it went at the split.
    fireEvent.click(screen.getByRole("button", { name: R.compareAnother }));
    const picks = screen.getAllByRole("menuitem");
    expect(picks.map((one) => one.textContent)).toEqual([
      R.trialN(2) + R.cell("step", "handoff", 1),
      R.trialN(3) + R.cell("refused", "handoff", 1),
    ]);
    fireEvent.click(picks[0]);
    expect(onCompare).toHaveBeenLastCalledWith("c2", 1, 2);
  });

  it("lists a trial the server didn't compare in the picker, but never compares it", () => {
    routes = {
      ...SPLIT,
      trials: [...SPLIT.trials, trial(3, "failed", null, "partial")],
    };
    const onCompare = vi.fn();
    draw({ onCompare });
    fireEvent.click(screen.getByRole("button", { name: R.compareAnother }));
    const uncompared = screen
      .getAllByRole("menuitem")
      .find((one) => one.textContent === R.trialN(3) + R.notComparedShort);
    expect(uncompared).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(uncompared);
    expect(onCompare).not.toHaveBeenCalled();
  });

  it("never offers to compare a trial the server didn't compare", () => {
    routes = {
      ...SPLIT,
      trials: [trial(1, "passed", null, "partial"), ...SPLIT.trials.slice(1)],
    };
    draw({ onCompare: vi.fn() });
    expect(screen.queryByRole("button", { name: /^Compare/ })).toBeNull();
  });
});
