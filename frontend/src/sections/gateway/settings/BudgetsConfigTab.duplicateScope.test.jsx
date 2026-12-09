import React from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import BudgetsConfigTab from "./BudgetsConfigTab";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

function renderTab(budgets) {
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
      />
    );
  }
  render(<ControlledTab />);
  return onBudgetsChange;
}

async function openSection(user, title) {
  const toggle = screen.getByRole("button", { name: title });
  await user.click(toggle);
  const bodyId = toggle.getAttribute("aria-controls");
  return document.getElementById(bodyId);
}

function addButtonFor(input) {
  return within(input.closest(".MuiTextField-root").parentElement).getByRole(
    "button",
    { name: "Add" },
  );
}

describe("Budgets tab duplicate scope names", () => {
  it("keeps the saved team limit and shows already exists when adding an existing team name", async () => {
    const user = userEvent.setup();
    const onBudgetsChange = renderTab({
      enabled: true,
      teams: {
        engineering: {
          limit: 250,
          period: "weekly",
          hard: false,
          per_model: { "gpt-4o": 50 },
        },
      },
    });

    const body = await openSection(user, "Team budgets");
    const limitInputsBefore = within(body).getAllByRole("spinbutton", {
      name: "Limit (USD)",
    });
    expect(limitInputsBefore[0]).toHaveValue(250);
    expect(limitInputsBefore[1]).toHaveValue(50);

    const input = within(body).getByPlaceholderText(
      "Team name (e.g. engineering)",
    );
    await user.type(input, "engineering");
    await user.click(addButtonFor(input));

    expect(onBudgetsChange).not.toHaveBeenCalled();
    const limitInputsAfter = within(body).getAllByRole("spinbutton", {
      name: "Limit (USD)",
    });
    expect(limitInputsAfter[0]).toHaveValue(250);
    expect(limitInputsAfter[1]).toHaveValue(50);
    expect(within(body).getByText(/already exists/i)).toBeInTheDocument();
    expect(input).toBeInvalid();
    expect(input).toHaveAccessibleDescription(/already exists/i);
    expect(input).toHaveValue("engineering");
  });

  it("keeps the saved team limit and shows already exists on trimmed name and Enter", async () => {
    const user = userEvent.setup();
    const onBudgetsChange = renderTab({
      enabled: true,
      teams: { engineering: { limit: 120 } },
    });

    const body = await openSection(user, "Team budgets");
    const input = within(body).getByPlaceholderText(
      "Team name (e.g. engineering)",
    );
    await user.type(input, "  engineering  {Enter}");

    expect(onBudgetsChange).not.toHaveBeenCalled();
    expect(
      within(body).getByRole("spinbutton", { name: "Limit (USD)" }),
    ).toHaveValue(120);
    expect(within(body).getByText(/already exists/i)).toBeInTheDocument();
    expect(input).toBeInvalid();
  });

  it("clears the duplicate notice when edited and adds a new team alongside the saved one", async () => {
    const user = userEvent.setup();
    const onBudgetsChange = renderTab({
      enabled: true,
      teams: { engineering: { limit: 120 } },
    });

    const body = await openSection(user, "Team budgets");
    const input = within(body).getByPlaceholderText(
      "Team name (e.g. engineering)",
    );
    await user.type(input, "engineering");
    await user.click(addButtonFor(input));
    expect(within(body).getByText(/already exists/i)).toBeInTheDocument();
    expect(onBudgetsChange).not.toHaveBeenCalled();

    await user.clear(input);
    await user.type(input, "platform");
    expect(within(body).queryByText(/already exists/i)).not.toBeInTheDocument();
    expect(input).toBeValid();

    await user.click(addButtonFor(input));
    expect(onBudgetsChange).toHaveBeenCalledTimes(1);
    expect(onBudgetsChange).toHaveBeenLastCalledWith(
      expect.objectContaining({
        teams: {
          engineering: { limit: 120 },
          platform: { limit: 0 },
        },
      }),
    );
    expect(input).toHaveValue("");
  });

  it.each([
    [
      "User budgets",
      "users",
      "User name (e.g. alice)",
      "alice",
      "This user budget already exists.",
    ],
    [
      "Key budgets",
      "keys",
      "API key name (e.g. ci-key)",
      "ci-key",
      "This key budget already exists.",
    ],
    [
      "Tag budgets",
      "tags",
      "Tag (e.g. project:alpha)",
      "project:alpha",
      "This tag budget already exists.",
    ],
  ])(
    "keeps the saved limit and shows already exists for an existing entry in %s",
    async (title, key, placeholder, existing, message) => {
      const user = userEvent.setup();
      const onBudgetsChange = renderTab({
        enabled: true,
        [key]: { [existing]: { limit: 75 } },
      });

      const body = await openSection(user, title);
      const input = within(body).getByPlaceholderText(placeholder);
      await user.type(input, existing);
      await user.click(addButtonFor(input));

      expect(onBudgetsChange).not.toHaveBeenCalled();
      expect(
        within(body).getByRole("spinbutton", { name: "Limit (USD)" }),
      ).toHaveValue(75);
      expect(within(body).getByText(message)).toBeInTheDocument();
      expect(input).toBeInvalid();
    },
  );
});
