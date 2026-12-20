import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import TaskPanels from "../task_panels";

// At phone width the task form shows "1 row found" above the settings form.
// The form scrolls under that line, and with no gap or rule between them the
// first heading ("Basic info") ran into the status text. The status line now
// sits on its own band with a rule under it.

vi.mock("@mui/material", async (original) => ({
  ...(await original()),
  useMediaQuery: () => true,
}));

const px = (v) => (v === undefined ? 0 : parseFloat(v));

describe("task form preview status at phone width", () => {
  it("separates '1 row found' from the settings form with space and a rule", () => {
    render(
      <TaskPanels
        narrowStatus="1 row found"
        leftPanel={<h2>Basic info</h2>}
        rightPanel={<div>Row preview</div>}
      />,
    );
    const status = screen.getByText("1 row found");
    expect(status).toHaveAttribute("role", "status");

    const rules = rulesOf(status).base;
    expect(rules.display).toBe("block");
    expect(px(rules["padding-bottom"])).toBeGreaterThan(0);
    expect(rules["border-bottom"]).toMatch(/1px solid/);
  });
});
