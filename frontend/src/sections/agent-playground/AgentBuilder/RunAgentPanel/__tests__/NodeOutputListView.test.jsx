import { describe, it, expect, vi } from "vitest";
import React from "react";
import { fireEvent, render, screen } from "src/utils/test-utils";
import NodeOutputListView from "../NodeOutputListView";

vi.mock("src/components/svg-color", () => ({
  default: () => <span />,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span />,
}));

// Rows as built for the list: sub-agent inner nodes are children.
const rows = [
  { id: "n-plan", name: "Planner", type: "llm_prompt", children: [] },
  {
    id: "n-research",
    name: "Research agent",
    type: "agent",
    children: [
      { id: "n-research__n-search", name: "Searcher", type: "llm_prompt" },
      { id: "n-research__n-sum", name: "Summariser", type: "llm_prompt" },
    ],
  },
];

describe("NodeOutputListView search", () => {
  it("finds inner sub-agent nodes and keeps their parent row", () => {
    const onNodeSelect = vi.fn();
    render(<NodeOutputListView nodes={rows} onNodeSelect={onNodeSelect} />);
    const search = screen.getByPlaceholderText("Search");

    // A child match keeps the parent and only the matching children.
    fireEvent.change(search, { target: { value: "SUMM" } });
    expect(screen.getByText("Research agent")).toBeInTheDocument();
    expect(screen.getByText("Summariser")).toBeInTheDocument();
    expect(screen.queryByText("Searcher")).not.toBeInTheDocument();
    expect(screen.queryByText("Planner")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Summariser"));
    expect(onNodeSelect).toHaveBeenCalledWith("n-research__n-sum");

    // A parent match shows all of its children.
    fireEvent.change(search, { target: { value: "research" } });
    expect(screen.getByText("Searcher")).toBeInTheDocument();
    expect(screen.getByText("Summariser")).toBeInTheDocument();
    expect(screen.queryByText("Planner")).not.toBeInTheDocument();

    fireEvent.change(search, { target: { value: "nothing" } });
    expect(screen.getByText("No matching nodes")).toBeInTheDocument();
  });
});

describe("NodeOutputListView keyboard", () => {
  it("selects a step with Enter or Space and marks the selected row", () => {
    const onNodeSelect = vi.fn();
    render(
      <NodeOutputListView
        nodes={rows}
        selectedNodeId="n-plan"
        onNodeSelect={onNodeSelect}
      />,
    );
    const row = (name) => screen.getByText(name).closest('[role="button"]');

    expect(row("Summariser")).toHaveAttribute("tabindex", "0");
    expect(row("Planner")).toHaveAttribute("aria-current", "true");
    expect(row("Summariser")).not.toHaveAttribute("aria-current");

    fireEvent.keyDown(row("Summariser"), { key: "Enter" });
    expect(onNodeSelect).toHaveBeenLastCalledWith("n-research__n-sum");
    fireEvent.keyDown(row("Planner"), { key: " " });
    expect(onNodeSelect).toHaveBeenLastCalledWith("n-plan");
    expect(onNodeSelect).toHaveBeenCalledTimes(2);

    // The expand toggle is a named button beside the step, not inside it.
    const toggle = screen.getByRole("button", { name: "Collapse steps" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(row("Research agent")).not.toContainElement(toggle);
    expect(toggle.parentElement).toBe(row("Research agent").parentElement);
    fireEvent.keyDown(toggle, { key: "Enter" });
    fireEvent.click(toggle);
    expect(onNodeSelect).toHaveBeenCalledTimes(2);
    const expand = screen.getByRole("button", { name: "Expand steps" });
    expect(expand).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Summariser")).not.toBeInTheDocument();
  });
});
