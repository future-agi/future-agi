import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useCallDetail: (id) => ({
    callDetail: { turns: [{ role: "agent", text: `Hello from ${id}` }] },
    isLoading: false,
  }),
}));

// A call's column reads its call detail; here it only has to show its transcript.
vi.mock("../CompareVoiceColumn", () => ({
  default: ({ transcript }) => transcript ?? null,
}));

const { default: CompareRowDrawer } = await import("../CompareRowDrawer");

const RUNS = [{ id: "run-1", ordinal: 1, colorIndex: 0 }];
const rowOf = (rowId) => ({
  rowId,
  scenarioKey: rowId,
  calls: {
    "run-1": [{ id: `${rowId}-c1`, trialIndex: 1, status: "passed" }],
  },
});
const props = () => ({ onClose: vi.fn(), onOpenCall: vi.fn() });

describe("CompareRowDrawer", () => {
  it("titles the drawer with the row's own scenario, not the shared name", () => {
    const row = {
      ...rowOf("a"),
      scenario: "Uber Voice Agent",
      calls: {
        "run-1": [{ id: "a-c1", trialIndex: 1, sourceScenario: "late-pickup" }],
      },
    };
    render(<CompareRowDrawer row={row} runs={RUNS} {...props()} />);

    expect(screen.getByText("late-pickup")).toBeInTheDocument();
    expect(screen.queryByText("Uber Voice Agent")).toBeNull();
  });

  it("names each run column by its number, so same-version runs differ", () => {
    const runs = [
      { id: "run-1", ordinal: 2, colorIndex: 0, agentLabel: "v1" },
      { id: "run-2", ordinal: 5, colorIndex: 1, agentLabel: "v1" },
    ];
    const row = { ...rowOf("a"), calls: { ...rowOf("a").calls, "run-2": [] } };
    render(<CompareRowDrawer row={row} runs={runs} {...props()} />);

    expect(screen.getByText(/^Run 2 · agent v1/)).toBeInTheDocument();
    expect(screen.getByText(/^Run 5 · agent v1/)).toBeInTheDocument();
  });

  it("shows the picked trial's call in each run, and asks for the trial clicked", () => {
    const call = (n) => ({ id: `a-t${n}`, trialIndex: n, status: "passed" });
    const row = {
      ...rowOf("a"),
      trials: [1, 2].map((n) => ({
        trialIndex: n,
        calls: { "run-1": [call(n)] },
      })),
    };
    const onPickTrial = vi.fn();
    render(
      <CompareRowDrawer
        row={row}
        runs={RUNS}
        trialIndex={2}
        onPickTrial={onPickTrial}
        {...props()}
      />,
    );

    expect(screen.getByText("Hello from a-t2")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Trial 1/ }));
    expect(onPickTrial).toHaveBeenCalledWith(1);
  });

  it("says a run ran fewer trials, not that it never ran, when it has no call for the picked trial", () => {
    const runs = [...RUNS, { id: "run-2", ordinal: 2, colorIndex: 1 }];
    const call = (n) => ({ id: `a-t${n}`, trialIndex: n, status: "passed" });
    const row = {
      ...rowOf("a"),
      results: {
        "run-1": { result: "passed", trialsRun: 2 },
        "run-2": { result: "passed", trialsRun: 1 },
      },
      trials: [
        { trialIndex: 1, calls: { "run-1": [call(1)], "run-2": [call(9)] } },
        { trialIndex: 2, calls: { "run-1": [call(2)], "run-2": [] } },
      ],
    };
    render(
      <CompareRowDrawer row={row} runs={runs} trialIndex={2} {...props()} />,
    );

    expect(screen.getByText("Ran 1 trial")).toBeInTheDocument();
    expect(screen.queryByText("Not run")).toBeNull();
  });

  it("labels evidence_missing calls with Evidence note instead of Simulator", () => {
    const row = {
      ...rowOf("a"),
      calls: {
        "run-1": [
          {
            id: "a-c1",
            trialIndex: 1,
            status: "error",
            failureDomain: "artifact",
            failureCode: "evidence_missing",
            outcomeReason:
              "This trial couldn't be scored because required tool evidence wasn't captured.",
          },
        ],
      },
    };
    render(<CompareRowDrawer row={row} runs={RUNS} {...props()} />);

    expect(screen.getByText("Evidence")).toBeInTheDocument();
    expect(
      screen.getByText("Evidence missing · not scored"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/simulated caller/i)).toBeNull();
    expect(screen.queryByText(/simulator policy/i)).toBeNull();
  });
});
