import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { ItemsMenu } from "src/sections/common/ux/oneview/MenuItems";
import { EVAL_TASK_INTENT, runEvalTaskAction } from "../datasetEvalTaskAction";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="row-icon" data-icon={icon} />,
}));

const ROW_ICONS = {
  "New eval task for this dataset": "solar:add-circle-linear",
  "Attach & run existing task": "solar:link-linear",
};

describe("Run eval task ▾ menu icons", () => {
  it("gives each menu row its own icon", () => {
    const { menu } = runEvalTaskAction({ onNew: vi.fn(), onAttach: vi.fn() });

    expect(menu.map((m) => [m.id, m.icon])).toEqual([
      [EVAL_TASK_INTENT.NEW, "solar:add-circle-linear"],
      [EVAL_TASK_INTENT.ATTACH, "solar:link-linear"],
    ]);
  });

  it("keeps the icons on disabled rows", () => {
    const { menu } = runEvalTaskAction({
      onNew: vi.fn(),
      onAttach: vi.fn(),
      disabled: true,
      reason: "Add rows first",
    });

    expect(menu.every((m) => m.disabled && m.icon)).toBe(true);
  });

  it("draws the icon beside each label in the open menu", () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    const { menu } = runEvalTaskAction({ onNew: vi.fn(), onAttach: vi.fn() });

    render(<ItemsMenu open anchorEl={anchor} onClose={vi.fn()} items={menu} />);

    Object.entries(ROW_ICONS).forEach(([label, icon]) => {
      const row = screen.getByRole("menuitem", { name: new RegExp(label) });
      expect(within(row).getByTestId("row-icon")).toHaveAttribute(
        "data-icon",
        icon,
      );
    });
  });
});
