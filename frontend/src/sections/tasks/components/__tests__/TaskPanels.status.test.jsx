import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

vi.mock("@mui/material", async (importOriginal) => ({
  ...(await importOriginal()),
  useMediaQuery: () => true,
}));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));

import TaskPanels from "../task_panels";

describe("the task workspace tabs at phone width", () => {
  it("shows the preview status on the Task settings tab", () => {
    render(
      <TaskPanels
        leftPanel={<div>settings</div>}
        rightPanel={<div>row</div>}
        narrowStatus="Preview: finding a row…"
      />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Preview: finding a row…",
    );
  });

  it("shows nothing when there is no status yet", () => {
    render(
      <TaskPanels
        leftPanel={<div>settings</div>}
        rightPanel={<div>row</div>}
      />,
    );
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("lines the tabs up with the 20 px content gutter", () => {
    render(
      <TaskPanels
        leftPanel={<div>settings</div>}
        rightPanel={<div>row</div>}
      />,
    );
    let el = screen.getByRole("tablist");
    while (el && getComputedStyle(el).paddingLeft !== "20px") {
      el = el.parentElement;
    }
    expect(el).not.toBeNull();
  });
});
