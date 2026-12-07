import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";

const useRunReliability = vi.fn();
vi.mock("src/api/simulate-environments/runAnalytics", () => ({
  useRunReliability: (...args) => useRunReliability(...args),
}));

const { default: ReliabilityHeadline } = await import(
  "../ReliabilityHeadline"
);

describe("ReliabilityHeadline", () => {
  const reliability = {
    k: 2,
    pass_hat_1: 100,
    pass_hat_k: 100,
    pass_hat_k_scenarios: 1,
    pass_hat_k_passed: 1,
    pass_hat_k_excluded: 0,
    trials_passed: 2,
    trials_evaluated: 2,
    inconclusive: 0,
    excluded_not_comparable: 0,
    pass_rate_interval: null,
    rows: [{ evaluated: 2 }],
  };
  const serve = (fields) =>
    useRunReliability.mockReturnValue({ data: { ...reliability, ...fields } });

  beforeEach(() => useRunReliability.mockReset());

  it("shows the served count of trials left out for not starting clean", () => {
    serve({ excluded_not_comparable: 1 });
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    expect(screen.getByText("1 trial")).toBeInTheDocument();
  });

  it("labels the pooled trial count as reliability, never as the run's pass rate", () => {
    serve({});
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    expect(
      screen.getByText("Reliability (errors excluded)"),
    ).toBeInTheDocument();
    expect(screen.getByText("2 / 2")).toBeInTheDocument();
    expect(screen.queryByText("Trials passed")).not.toBeInTheDocument();
  });

  it("folds reliability, 95% range, inconclusive counts, and each stat help note into the compact tooltip", async () => {
    const user = userEvent.setup();
    serve({
      inconclusive: 1,
      excluded_not_comparable: 2,
      pass_hat_k_excluded: 1,
    });
    render(<ReliabilityHeadline executionId="execution-1" enabled compact />);

    expect(screen.queryByText("Reliability (errors excluded)")).toBeNull();
    const trigger = screen.getByTestId("reliability-compact-trigger");
    await user.hover(trigger);

    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Reliability (errors excluded): 2 / 2");
    expect(tooltip).toHaveTextContent(
      "Pooled across conclusive trials. pass^1 is shown as a rate from 10 scenarios.",
    );
    expect(tooltip).toHaveTextContent("pass^2: 1 / 1 scenario");
    expect(tooltip).toHaveTextContent(
      "1 scenario with an inconclusive trial is left out, so this can differ from pass^1's scenario set.",
    );
    expect(tooltip).toHaveTextContent("95% range: -");
    expect(tooltip).toHaveTextContent(
      "Needs 10 or more scenarios with a conclusive trial; this run has 1.",
    );
    expect(tooltip).toHaveTextContent("Inconclusive: 1 trial");
    expect(tooltip).toHaveTextContent("Not comparable: 2 trials");
  });
});
