import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";

const useRunReliability = vi.fn();
vi.mock("src/api/simulate-environments/runAnalytics", () => ({
  useRunReliability: (...args) => useRunReliability(...args),
}));

const { default: ReliabilityHeadline } = await import("../ReliabilityHeadline");

describe("ReliabilityHeadline", () => {
  const serve = (fields) =>
    useRunReliability.mockReturnValue({
      data: {
        k: 3,
        scenario_pass_rate: 50,
        scenario_result_counts: { passed: 2, failed: 1, flaky: 1, scored: 4 },
        trials_passed: 9,
        trials_evaluated: 12,
        pass_hat_1: 75,
        pass_hat_k: 50,
        pass_rate_interval: { low: 40, high: 90 },
        excluded_not_comparable: 1,
        ...fields,
      },
    });

  beforeEach(() => useRunReliability.mockReset());

  it("shows one pass number, with the scenario and conversation counts on hover", async () => {
    serve({});
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    await userEvent.hover(screen.getByText("50% passed"));
    expect(
      await screen.findByText("2 of 4 passed all 3 trials"),
    ).toBeInTheDocument();
    expect(screen.getByText("1 failed · 1 flaky")).toBeInTheDocument();
    expect(screen.getByText("75% of conversations passed")).toBeInTheDocument();
    expect(
      screen.getByText("pass^1 75% · pass^3 50% · 95% range 40% to 90%"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Left out of these: 1 trial not comparable"),
    ).toBeInTheDocument();
  });

  it("reads the run's trial count when scenarios ran unevenly and k is null", async () => {
    serve({ k: null, trials: 2, pass_hat_k: null });
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    await userEvent.hover(screen.getByText("50% passed"));
    expect(
      await screen.findByText("2 of 4 passed all 2 trials"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pass^1 75% · 95% range 40% to 90%"),
    ).toBeInTheDocument();
  });

  it("reads plain passed and failed when each scenario ran once", async () => {
    serve({
      k: 1,
      scenario_pass_rate: 75,
      scenario_result_counts: { passed: 3, failed: 1, scored: 4 },
    });
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    await userEvent.hover(screen.getByText("75% passed"));
    expect(
      await screen.findByText("3 passed · 1 failed of 4 scored"),
    ).toBeInTheDocument();
  });

  it("folds reliability, 95% range, inconclusive counts, and each stat help note into the compact tooltip", async () => {
    const user = userEvent.setup();
    serve({
      k: 2,
      pass_hat_1: 100,
      pass_hat_k: 100,
      pass_hat_k_scenarios: 1,
      pass_hat_k_passed: 1,
      pass_hat_k_excluded: 1,
      trials_passed: 2,
      trials_evaluated: 2,
      pass_rate_interval: null,
      rows: [{ evaluated: 2 }],
      inconclusive: 1,
      excluded_not_comparable: 2,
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

  it("shows not_scored_cause tooltip on hover when nothing is scored", async () => {
    const cause =
      "Your LiveKit agent never picked up the call. Each test call goes to the worker named in LIVEKIT_AGENT_NAME. Check that your worker starts without errors and doesn't set its own agent_name.";
    serve({
      scenario_pass_rate: null,
      scenario_result_counts: {
        passed: 0,
        failed: 0,
        flaky: 0,
        not_scored: 2,
        scored: 0,
      },
      not_scored_cause: cause,
    });
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    const chip = screen.getByText("Nothing scored");
    expect(chip).toHaveAttribute("tabindex", "0");
    await userEvent.hover(chip);
    expect(await screen.findByText(cause)).toBeInTheDocument();
  });

  it("keeps tooltip disabled when nothing is scored and no cause is given", async () => {
    serve({
      scenario_pass_rate: null,
      scenario_result_counts: {
        passed: 0,
        failed: 0,
        flaky: 0,
        not_scored: 2,
        scored: 0,
      },
      not_scored_cause: null,
    });
    render(<ReliabilityHeadline executionId="execution-1" enabled />);

    const chip = screen.getByText("Nothing scored");
    expect(chip).not.toHaveAttribute("tabindex");
    await userEvent.hover(chip);
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
});
