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
    "season:summer": { limit: 5 },
    "season:spring": { limit: 5, hard: false },
  },
};
const WAITS =
  "Blocks only requests with the metadata tag:season. The others with this tag are counted since the update, and not blocked until it is changed and saved.";

async function openTags(tags = BUDGETS.tags) {
  const user = userEvent.setup();
  const saved = { ...BUDGETS, tags };
  let current = saved;
  function Tab() {
    const [budgets, setBudgets] = React.useState(saved);
    current = budgets;
    return (
      <BudgetsConfigTab
        budgets={budgets}
        costTracking={{}}
        waitingTags={["season:winter"]}
        onBudgetsChange={setBudgets}
        onCostTrackingChange={vi.fn()}
      />
    );
  }
  render(<Tab />);
  await user.click(screen.getByRole("button", { name: "Tag budgets" }));
  // What a save sends for the tags.
  const sent = () =>
    buildConfigPatch({ budgets: saved }, { budgets: current }, ["budgets"])
      .budgets?.tags;
  return { user, sent };
}

describe("Org config, Budgets: tag budgets from before the update", () => {
  it("offers to let the waiting one block, and sends only that", async () => {
    const { user, sent } = await openTags();
    expect(screen.getAllByText(WAITS)).toHaveLength(1);

    await user.click(
      screen.getByRole("button", { name: "Let season:winter block all" }),
    );

    expect(screen.queryByText(WAITS)).toBeNull();
    expect(sent()).toEqual({ "season:winter": { request_tags: true } });
  });

  it("leaves it to the server which budget somebody changed", async () => {
    const { user, sent } = await openTags();
    const limit = screen.getAllByRole("spinbutton", { name: "Limit (USD)" })[0];
    fireEvent.change(limit, { target: { value: "7" } });
    await user.type(screen.getByLabelText("Tag"), "team:support{Enter}");
    expect(sent()).toEqual({
      "season:winter": { limit: 7 },
      "team:support": { limit: 0 },
    });
    // Until that is saved it waits.
    expect(screen.getAllByText(WAITS)).toHaveLength(1);

    // Put back as it was: a save of something else does not start it.
    fireEvent.change(limit, { target: { value: "5" } });
    expect(sent()).toEqual({ "team:support": { limit: 0 } });
  });

  it("says that model limits without a limit above them do not apply yet", async () => {
    const onlyModels = { limit: 0, per_model: { "gpt-4o": 5 } };
    const { user, sent } = await openTags({
      "season:winter": onlyModels,
      "season:summer": onlyModels,
    });
    // Only of the waiting one, and in place of what it blocks.
    expect(
      screen.getAllByText(/^These model limits do not apply yet/),
    ).toHaveLength(1);
    expect(screen.queryByText(/^Blocks only requests/)).toBeNull();

    await user.click(
      screen.getByRole("button", {
        name: "Let the model limits of season:winter apply",
      }),
    );

    expect(screen.queryByText(/do not apply yet/)).toBeNull();
    expect(sent()).toEqual({ "season:winter": { request_tags: true } });
  });

  it("says how a request carries a tag", async () => {
    await openTags();
    expect(
      screen.getByText(
        /in the header x-agentcc-tags, or in its metadata .* In a batch, each call needs it in its own metadata\.$/,
      ),
    ).toBeInTheDocument();
  });
});
