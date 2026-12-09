import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import type { HarnessRunCostEstimateApi } from "src/generated/api-contracts/api.schemas";
import RunCostSection from "../RunCostSection";
import { validateRunMaxCredits } from "../runCostValidation";
import { inlineRunError, runLimitRefusal } from "../runErrors";

const ESTIMATE_COST: HarnessRunCostEstimateApi = {
  available: true,
  reason: null,
  low: 4416,
  high: 7296,
  per_call_low: 18.4,
  per_call_high: 30.4,
  basis_runs: 3,
  assumptions: [
    "From 3 earlier runs of this environment at list rates (lowest and highest per-call average of the last 3 runs).",
    "Your agent's own model and voice-platform minutes aren't included.",
  ],
  max_allowed: 5000,
};

describe("RunCostSection", () => {
  it("renders list-rate estimate range, assumptions, workspace max, and covers-K warning", () => {
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="5000"
        onChange={vi.fn()}
        totalCalls={240}
      />,
    );

    expect(screen.getByTestId("run-cost-estimate")).toHaveTextContent(
      "≈ 4,416–7,296 credits",
    );
    expect(screen.getByTestId("run-cost-assumptions")).toHaveTextContent(
      /From 3 earlier runs of this environment at list rates/,
    );
    expect(screen.getByTestId("run-cost-max-allowed")).toHaveTextContent(
      "max 5,000",
    );
    expect(screen.getByTestId("run-cost-covers")).toHaveTextContent(
      "Covers ~164 of 240 calls",
    );
    expect(screen.getByTestId("run-cost-limit-note")).toHaveTextContent(
      /Pending evaluations count toward the limit at list rates/,
    );
  });

  it("uses chat-appropriate scenario wording instead of voice calls and voice-platform minutes when voice is false", () => {
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="5000"
        onChange={vi.fn()}
        totalCalls={240}
        voice={false}
      />,
    );

    expect(screen.getByTestId("run-cost-covers")).toHaveTextContent(
      "Covers ~164 of 240 scenarios",
    );
    expect(screen.getByTestId("run-cost-assumptions")).not.toHaveTextContent(
      /voice-platform minutes/i,
    );
    expect(screen.getByTestId("run-cost-assumptions")).toHaveTextContent(
      /Your agent's own model isn't included/,
    );
    expect(screen.getByTestId("run-cost-assumptions")).toHaveTextContent(
      /per-scenario/,
    );
    expect(screen.getByTestId("run-cost-limit-note")).toHaveTextContent(
      /new scenarios stop while running scenarios finish/i,
    );
  });

  it("renders a single figure when low and high match (1 basis run)", () => {
    render(
      <RunCostSection
        cost={{
          ...ESTIMATE_COST,
          low: 250,
          high: 250,
          per_call_low: 25,
          per_call_high: 25,
          basis_runs: 1,
          max_allowed: null,
        }}
        value="400"
        onChange={vi.fn()}
        totalCalls={10}
      />,
    );

    expect(screen.getByTestId("run-cost-estimate")).toHaveTextContent(
      "≈ 250 credits",
    );
    expect(screen.queryByTestId("run-cost-covers")).toBeNull();
  });

  it("shows honest unavailable reason for no_history and allows starting without a limit", () => {
    const cost: HarnessRunCostEstimateApi = {
      available: false,
      reason: "no_history",
      low: null,
      high: null,
      per_call_low: null,
      per_call_high: null,
      basis_runs: 0,
      assumptions: [],
      max_allowed: null,
    };

    render(<RunCostSection cost={cost} value="" onChange={vi.fn()} />);

    expect(screen.getByTestId("run-cost-estimate")).toHaveTextContent(
      "Can't estimate",
    );
    expect(screen.getByTestId("run-cost-unavailable-reason")).toHaveTextContent(
      "Can't estimate · no earlier metered run of this environment",
    );
    expect(validateRunMaxCredits("", cost)).toEqual({
      value: null,
      error: null,
    });
  });

  it("shows honest unavailable reason for no_price, blocks with a limit, and allows without one", () => {
    const cost: HarnessRunCostEstimateApi = {
      available: false,
      reason: "no_price",
      low: null,
      high: null,
      per_call_low: null,
      per_call_high: null,
      basis_runs: 0,
      assumptions: [],
      max_allowed: null,
    };

    const { rerender } = render(
      <RunCostSection cost={cost} value="1300" onChange={vi.fn()} voice />,
    );

    expect(screen.getByTestId("run-cost-unavailable-reason")).toHaveTextContent(
      "Can't estimate · no price set for voice simulation",
    );
    expect(screen.getByTestId("run-cost-error")).toHaveTextContent(
      /No price is set for voice simulation/,
    );
    expect(validateRunMaxCredits("1300", cost, true).error).toMatch(
      /No price is set for voice simulation/,
    );

    rerender(<RunCostSection cost={cost} value="" onChange={vi.fn()} voice />);
    expect(screen.queryByTestId("run-cost-error")).toBeNull();
    expect(validateRunMaxCredits("", cost, true)).toEqual({
      value: null,
      error: null,
    });
  });

  it("hides completely when reason is billing_off", () => {
    const { container } = render(
      <RunCostSection
        cost={{
          available: false,
          reason: "billing_off",
          low: null,
          high: null,
          per_call_low: null,
          per_call_high: null,
          basis_runs: 0,
          assumptions: [],
          max_allowed: null,
        }}
        value=""
        onChange={vi.fn()}
      />,
    );

    expect(container).toBeEmptyDOMElement();
  });

  it("rejects values above workspace max_allowed and non-integer inputs", async () => {
    const onChange = vi.fn();
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="6000"
        onChange={onChange}
        totalCalls={240}
      />,
    );

    expect(screen.getByTestId("run-cost-error")).toHaveTextContent(
      "Cannot exceed the workspace maximum of 5,000 credits per run.",
    );
    expect(screen.queryByTestId("run-cost-covers")).toBeNull();

    const user = userEvent.setup();
    await user.type(screen.getByTestId("run-max-credits-input"), "1");
    expect(onChange).toHaveBeenCalled();

    expect(validateRunMaxCredits("0", ESTIMATE_COST).error).toMatch(
      /whole number/,
    );
    expect(validateRunMaxCredits("abc", ESTIMATE_COST).error).toMatch(
      /whole number/,
    );
  });

  it("maps 422 run-limit error codes to human-readable messages with no raw codes", () => {
    const overPolicy = {
      statusCode: 422,
      error: "run_limit_over_policy",
      max_allowed: 5000,
    };
    expect(inlineRunError(overPolicy)).toBe(overPolicy);
    expect(runLimitRefusal(overPolicy)).toContain("5,000 credits per run");
    expect(runLimitRefusal(overPolicy)).not.toContain("run_limit_over_policy");

    const unpriced = { statusCode: 422, error: "run_limit_unpriced" };
    expect(inlineRunError(unpriced)).toBe(unpriced);
    expect(runLimitRefusal(unpriced)).toMatch(/No price is set/);
    expect(runLimitRefusal(unpriced)).not.toContain("run_limit_unpriced");

    const unavailable = { statusCode: 422, error: "run_limit_unavailable" };
    expect(inlineRunError(unavailable)).toBe(unavailable);
    expect(runLimitRefusal(unavailable)).toMatch(/cloud billing/);
    expect(runLimitRefusal(unavailable)).not.toContain("run_limit_unavailable");
  });
});
