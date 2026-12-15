import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

const useHarnessRunReport = vi.fn();
vi.mock("src/api/harness/releases", () => ({
  useHarnessRunReport: (...args) => useHarnessRunReport(...args),
}));
vi.mock("src/api/simulate-environments/runs", () => ({
  useEnvironmentRuns: () => ({ runs: [{ executionId: "previous" }] }),
}));

const { default: RunReport } = await import("../RunReport");

function compare(baselineTrials, differing) {
  const report = (trials, pass1, passK) => ({
    manifest: { selection: { trials } },
    use_cases: [
      {
        use_case: "Returns",
        scenarios: 1,
        trials,
        pass_1: pass1,
        pass_k: passK,
      },
    ],
  });
  useHarnessRunReport.mockImplementation((env, run, baseline) => ({
    data: !env
      ? undefined
      : run === "previous"
        ? report(baselineTrials, 1, 1)
        : {
            ...report(5, 0.8, 0),
            comparability: baseline
              ? {
                  comparable: !differing.length,
                  differing,
                  baseline_trials: baselineTrials,
                }
              : null,
          },
  }));
  render(<RunReport env={{ id: "env" }} executionId="current" />);
  const field = screen.getByLabelText("Compare with run");
  fireEvent.change(field, { target: { value: "previous" } });
  fireEvent.keyDown(field, { key: "Enter" });
}

describe("composition report repeat counts", () => {
  it("compares only the per-trial rate for a five-trial run against one trial", () => {
    compare(1, ["selection.trials"]);
    expect(screen.getByRole("alert")).toHaveTextContent(
      /this run: 5.*baseline: 1/i,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/only pass\^1/i);
    expect(screen.getByText("-20 pts")).toBeInTheDocument();
    expect(screen.queryByText("-100 pts")).not.toBeInTheDocument();
  });

  it("keeps the all-trials delta for matching counts", () => {
    compare(5, []);
    expect(screen.getByText("-100 pts")).toBeInTheDocument();
  });

  it("does not compare either rate when the suite also differs", () => {
    compare(1, ["suite", "selection.trials"]);
    expect(screen.getByRole("alert")).toHaveTextContent(/suite/);
    expect(screen.queryByText(/pts$/)).not.toBeInTheDocument();
  });
});
