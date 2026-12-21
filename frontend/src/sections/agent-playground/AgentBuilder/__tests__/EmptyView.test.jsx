import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

let mockCanEditAgent = true;

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: mockCanEditAgent }),
}));

vi.mock("../../components/NodeSelectionPopper", () => ({
  default: ({ open }) =>
    open ? <div data-testid="node-selection-popper">Node Picker Open</div> : null,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-icon" />,
}));

vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

import EmptyView from "../EmptyView";

describe("AgentBuilder EmptyView hides mock template gallery and unavailable copy", () => {
  beforeEach(() => {
    mockCanEditAgent = true;
  });

  it("renders Add first node without mock template gallery or 'Not available in this release' copy", () => {
    render(<EmptyView />);

    expect(screen.getByText("Add first node")).toBeTruthy();
    expect(screen.queryByText(/start from a template/i)).toBeNull();
    expect(screen.queryByText(/not available in this release/i)).toBeNull();

    // Clicking the add icon opens the real NodeSelectionPopper
    fireEvent.click(screen.getByTestId("svg-icon"));
    expect(screen.getByTestId("node-selection-popper")).toBeTruthy();
  });

  it("keeps NodeSelectionPopper closed when canEditAgent is false", () => {
    mockCanEditAgent = false;
    render(<EmptyView />);

    fireEvent.click(screen.getByTestId("svg-icon"));
    expect(screen.queryByTestId("node-selection-popper")).toBeNull();
    expect(screen.queryByText(/start from a template/i)).toBeNull();
  });
});
