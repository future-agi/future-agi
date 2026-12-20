import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import AddonSpendLimitWarning, {
  computeAddonSpendLimitExcess,
} from "../AddonSpendLimitWarning";

describe("AddonSpendLimitWarning", () => {
  it("warns and offers 'Raise limit to $X' when projected fixed fees exceed hard_cap_usd", async () => {
    const onRaiseLimit = vi.fn();
    render(
      <AddonSpendLimitWarning
        hardCapUsd={450}
        currentFixedFeesUsd={301.97}
        addonMonthlyUsd={250}
        onRaiseLimit={onRaiseLimit}
      />,
    );

    expect(screen.getByTestId("addon-spend-limit-warning")).toBeInTheDocument();
    const raiseBtn = screen.getByRole("button", {
      name: "Raise limit to $552",
    });
    expect(raiseBtn).toBeInTheDocument();

    await userEvent.click(raiseBtn);
    expect(onRaiseLimit).toHaveBeenCalledWith(552);
  });

  it("renders nothing when projected fixed fees stay within hard_cap_usd or no cap is set", () => {
    const { container, rerender } = render(
      <AddonSpendLimitWarning
        hardCapUsd={1000}
        currentFixedFeesUsd={200}
        addonMonthlyUsd={250}
      />,
    );
    expect(container).toBeEmptyDOMElement();

    rerender(
      <AddonSpendLimitWarning
        hardCapUsd={null}
        currentFixedFeesUsd={200}
        addonMonthlyUsd={250}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("computes exact projected fixed fees and rounded-up suggested limit", () => {
    expect(
      computeAddonSpendLimitExcess({
        hardCapUsd: 450,
        currentFixedFeesUsd: 301.97,
        addonMonthlyUsd: 250,
      }),
    ).toEqual({
      exceeds: true,
      projectedFixedUsd: 551.97,
      suggestedLimitUsd: 552,
    });
  });
});
