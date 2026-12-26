// A tag budget from before the gateway counted every request with its tag
// blocks them only after somebody saves it: the form says so and offers it.
import React from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import { buildConfigPatch } from "../hooks/useConfigPatch";
import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

const BUDGETS = {
  enabled: true,
  tags: {
    "season:winter": { limit: 5 },
    "season:summer": { limit: 5, request_tags: true },
    "season:spring": { limit: 5, hard: false },
  },
};
const WAITS =
  "Counts every request with this tag since the update, but does not block them yet.";

async function openTags() {
  const user = userEvent.setup();
  let current = BUDGETS;
  function Tab() {
    const [budgets, setBudgets] = React.useState(BUDGETS);
    current = budgets;
    return (
      <BudgetsConfigTab
        budgets={budgets}
        costTracking={{}}
        onBudgetsChange={setBudgets}
        onCostTrackingChange={vi.fn()}
      />
    );
  }
  render(<Tab />);
  await user.click(screen.getByRole("button", { name: "Tag budgets" }));
  // What a save sends for the tags.
  const sent = () =>
    buildConfigPatch({ budgets: BUDGETS }, { budgets: current }, ["budgets"])
      .budgets?.tags;
  return { user, sent };
}

describe("Org config, Budgets: tag budgets from before the update", () => {
  it("offers to let the waiting one block, and sends only that", async () => {
    const { user, sent } = await openTags();
    expect(screen.getAllByText(WAITS)).toHaveLength(1);

    await user.click(
      screen.getByRole("button", { name: "Let season:winter block them" }),
    );

    expect(screen.queryByText(WAITS)).toBeNull();
    expect(sent()).toEqual({ "season:winter": { request_tags: true } });
  });

  it("takes a changed limit and a new tag as saved", async () => {
    const { user, sent } = await openTags();
    fireEvent.change(
      screen.getAllByRole("spinbutton", { name: "Limit (USD)" })[0],
      { target: { value: "7" } },
    );
    await user.type(screen.getByLabelText("Tag"), "team:support{Enter}");

    expect(screen.queryByText(WAITS)).toBeNull();
    expect(sent()).toEqual({
      "season:winter": { limit: 7, request_tags: true },
      "team:support": { limit: 0, request_tags: true },
    });
  });

  it("says how a request carries a tag", async () => {
    await openTags();
    expect(
      screen.getByText(/in the header x-agentcc-tags, or in its metadata/),
    ).toBeInTheDocument();
  });
});
