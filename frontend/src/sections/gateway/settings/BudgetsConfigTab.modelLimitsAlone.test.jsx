// The model limits of a budget without a limit of its own apply once somebody
// types one here or says so: the form shows which do not apply yet.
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
  users: {
    alice: { limit: 0, per_model: { "gpt-4o": 5 } },
    bob: { limit: 10, per_model: { "gpt-4o": 5 } },
    carol: { hard: false, per_model: { "gpt-4o": 5 } },
    dave: { limit: 0, per_model: { "gpt-4o": 5 }, per_model_alone: true },
    erin: { limit: 0 },
  },
};
const WAITS = /^These model limits do not apply yet/;

async function openUsers() {
  const user = userEvent.setup();
  let current = BUDGETS;
  function Tab() {
    const [budgets, setBudgets] = React.useState(BUDGETS);
    current = budgets;
    return (
      <BudgetsConfigTab
        budgets={budgets}
        savedBudgets={BUDGETS}
        costTracking={{}}
        onBudgetsChange={setBudgets}
        onCostTrackingChange={vi.fn()}
      />
    );
  }
  render(<Tab />);
  await user.click(screen.getByRole("button", { name: "User budgets" }));
  const sent = () =>
    buildConfigPatch({ budgets: BUDGETS }, { budgets: current }, ["budgets"])
      .budgets?.users;
  return { user, sent };
}

describe("Org config, Budgets: model limits without a limit above them", () => {
  it("says which do not apply yet, and lets them", async () => {
    const { user, sent } = await openUsers();
    expect(screen.getAllByText(WAITS)).toHaveLength(1);

    await user.click(
      screen.getByRole("button", {
        name: "Let the model limits of alice apply",
      }),
    );

    expect(screen.queryByText(WAITS)).toBeNull();
    expect(sent()).toEqual({ alice: { per_model_alone: true } });
  });

  it("applies a model limit that is typed", async () => {
    const { user, sent } = await openUsers();
    const addToErin = screen.getAllByRole("button", {
      name: "Add model limit",
    })[4];
    await user.click(addToErin);
    await user.type(screen.getByLabelText("Model"), "gpt-4o-mini{Enter}");
    expect(sent()).toEqual({ erin: { per_model: { "gpt-4o-mini": 0 } } });

    fireEvent.change(screen.getByLabelText("Limit for gpt-4o-mini (USD)"), {
      target: { value: "3" },
    });
    expect(sent()).toEqual({
      erin: { per_model: { "gpt-4o-mini": 3 }, per_model_alone: true },
    });
  });

  it("sends nothing when the limit is put back as it was", async () => {
    const { user, sent } = await openUsers();
    const limits = screen.getAllByLabelText("Limit for gpt-4o (USD)");
    const type = (field, value) =>
      fireEvent.change(field, { target: { value } });

    type(limits[0], "50");
    expect(sent()).toEqual({
      alice: { per_model: { "gpt-4o": 50 }, per_model_alone: true },
    });
    expect(screen.queryByText(WAITS)).toBeNull();
    type(limits[0], "5");
    expect(sent()).toBeUndefined();
    expect(screen.getAllByText(WAITS)).toHaveLength(1);

    // Over an empty field, and where they applied before.
    type(limits[0], "50");
    type(limits[0], "");
    type(limits[0], "5");
    type(limits[3], "50");
    type(limits[3], "5");
    expect(sent()).toBeUndefined();

    // What the button said stays when a limit without one is added beside it.
    await user.click(
      screen.getByRole("button", {
        name: "Let the model limits of alice apply",
      }),
    );
    await user.click(
      screen.getAllByRole("button", { name: "Add model limit" })[0],
    );
    await user.type(screen.getByLabelText("Model"), "gpt-4o-mini{Enter}");
    expect(sent()).toEqual({
      alice: { per_model: { "gpt-4o-mini": 0 }, per_model_alone: true },
    });
  });

  it("sends nothing more beside a limit, or for another change", async () => {
    const { sent } = await openUsers();
    fireEvent.change(screen.getAllByLabelText("Limit for gpt-4o (USD)")[1], {
      target: { value: "7" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "Hard limit erin" }));
    expect(sent()).toEqual({
      bob: { per_model: { "gpt-4o": 7 } },
      erin: { hard: false },
    });
    expect(screen.getAllByText(WAITS)).toHaveLength(1);
  });
});
