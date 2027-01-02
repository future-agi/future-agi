import React from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen } from "src/utils/test-utils";

import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

// The gateway reads an organization limit without a hard_limit as
// warn-only. The Hard limit switch shows what the gateway does: OFF for such a
// limit, ON for a first one, which saves hard_limit true. An edit never changes
// what a stored limit does; only a click on the switch does.
function renderTab(budgets, props = {}) {
  const onBudgetsChange = vi.fn();
  function ControlledTab() {
    const [config, setConfig] = React.useState(budgets);
    return (
      <BudgetsConfigTab
        budgets={config}
        costTracking={{}}
        onBudgetsChange={(next) => {
          onBudgetsChange(next);
          setConfig(next);
        }}
        onCostTrackingChange={vi.fn()}
        {...props}
      />
    );
  }
  render(<ControlledTab />);
  return onBudgetsChange;
}

const hardLimitSwitch = () =>
  screen.getByRole("checkbox", { name: /hard limit \(block requests/i });
const spendLimitInput = () =>
  screen.getByRole("spinbutton", { name: /spend limit \(usd\)/i });
const typeLimit = (value) =>
  fireEvent.change(spendLimitInput(), { target: { value } });
const addTeam = async () => {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Team budgets" }));
  await user.type(screen.getByLabelText("Team name"), "engineering{Enter}");
};

describe("Budgets tab Hard limit switch", () => {
  it("saves hard_limit true when an org limit is set and the switch is untouched", () => {
    const onBudgetsChange = renderTab({ enabled: true });
    expect(hardLimitSwitch()).toBeChecked();

    typeLimit("500");

    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ org_limit: 500, hard_limit: true }),
    );
    expect(hardLimitSwitch()).toBeChecked();
  });

  it.each([
    ["org_limit", { org_limit: 500 }],
    ["orgLimit", { orgLimit: 500 }],
    ["org", { org: { limit: 500 } }],
    ["organization", { organization: { limit: 500 } }],
  ])("keeps a limit stored as %s without a flag warn-only", (_, stored) => {
    const onBudgetsChange = renderTab({ enabled: true, ...stored });
    expect(hardLimitSwitch()).not.toBeChecked();

    typeLimit("600");

    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ org_limit: 600, hard_limit: false }),
    );
    expect(hardLimitSwitch()).not.toBeChecked();
  });

  it("keeps such a limit warn-only while it is cleared and typed again", () => {
    const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
    ["", "6", "60", "600"].forEach((value) => {
      typeLimit(value);
      expect(onBudgetsChange.mock.lastCall[0]).toMatchObject({
        org_limit: Number(value),
        hard_limit: false,
      });
    });
  });

  it("leaves the organization limit out of every other edit", async () => {
    const stored = {
      enabled: true,
      org_limit: 500,
      tags: { "season:winter": { limit: 5 } },
    };
    const onBudgetsChange = renderTab(stored, {
      waitingTags: ["season:winter"],
    });
    const user = userEvent.setup();

    await addTeam();
    expect(onBudgetsChange.mock.lastCall[0]).toHaveProperty(
      "teams.engineering",
    );
    fireEvent.change(
      screen.getByRole("spinbutton", { name: "Alert threshold (%)" }),
      { target: { value: "70" } },
    );
    expect(onBudgetsChange.mock.lastCall[0].warn_threshold).toBe(0.7);
    await user.click(screen.getByLabelText("Budget period"));
    await user.click(screen.getByRole("option", { name: "Weekly" }));
    expect(onBudgetsChange.mock.lastCall[0].org_period).toBe("weekly");
    await user.click(screen.getByRole("button", { name: "Tag budgets" }));
    await user.click(
      screen.getByRole("button", { name: "Let season:winter block all" }),
    );
    expect(
      onBudgetsChange.mock.lastCall[0].tags["season:winter"].request_tags,
    ).toBe(true);

    onBudgetsChange.mock.calls.forEach(([saved]) => {
      expect(saved).not.toHaveProperty("hard_limit");
    });
    expect(hardLimitSwitch()).not.toBeChecked();
  });

  it("saves a first limit as blocking also after an edit of a team", async () => {
    const onBudgetsChange = renderTab({ enabled: true });
    await addTeam();
    expect(onBudgetsChange.mock.lastCall[0]).not.toHaveProperty("hard_limit");
    expect(hardLimitSwitch()).toBeChecked();

    typeLimit("500");
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(true);
    expect(hardLimitSwitch()).toBeChecked();
  });

  it.each([
    ["an entry that warns", { org: { limit: 500, hard: false } }, false],
    ["an entry that blocks", { org: { limit: 500, hard: true } }, true],
    ["an action of its own", { org_limit: 500, action: "block" }, true],
  ])("adds no flag beside %s", (_, stored, blocks) => {
    const onBudgetsChange = renderTab({ enabled: true, ...stored });
    expect(hardLimitSwitch().checked).toBe(blocks);
    typeLimit("600");
    expect(onBudgetsChange.mock.lastCall[0]).not.toHaveProperty("hard_limit");
    expect(hardLimitSwitch().checked).toBe(blocks);
  });

  it("keeps a stored hard_limit false", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      hard_limit: false,
    });
    expect(hardLimitSwitch()).not.toBeChecked();
    typeLimit("600");
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(false);
  });

  it("keeps a stored legacy hardLimit false without adding hard_limit", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      hardLimit: false,
    });
    expect(hardLimitSwitch()).not.toBeChecked();
    typeLimit("600");
    const saved = onBudgetsChange.mock.lastCall[0];
    expect(saved.hardLimit).toBe(false);
    expect(saved).not.toHaveProperty("hard_limit");
  });

  it("saves false when the user turns the switch off", () => {
    const onBudgetsChange = renderTab({
      enabled: true,
      org_limit: 500,
      hard_limit: true,
    });
    fireEvent.click(hardLimitSwitch());
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(false);
  });

  it("saves true when the user turns the switch on for a limit that warns", () => {
    const onBudgetsChange = renderTab({ enabled: true, org_limit: 500 });
    fireEvent.click(hardLimitSwitch());
    expect(onBudgetsChange.mock.lastCall[0].hard_limit).toBe(true);
    expect(hardLimitSwitch()).toBeChecked();
  });
});
