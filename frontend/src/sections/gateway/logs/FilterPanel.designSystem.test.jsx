import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [], tags: [] } }),
}));

const renderPanel = () =>
  render(<FilterPanel open onClose={vi.fn()} filters={{}} onApply={vi.fn()} />);

// Design system v0.2.3: the request-logs filter drawer uses a subtitle1
// title and sentence-case labels.
describe("FilterPanel design system", () => {
  it("renders the Filters title as subtitle1, not h6", () => {
    renderPanel();
    const title = screen.getByText("Filters");
    expect(title).toHaveClass("MuiTypography-subtitle1");
    expect(title).not.toHaveClass("MuiTypography-h6");
  });

  it("uses sentence-case labels for date range, status code and clear", () => {
    renderPanel();
    expect(screen.getByText("Date range")).toBeInTheDocument();
    expect(screen.getByLabelText("Start date")).toBeInTheDocument();
    expect(screen.getByLabelText("End date")).toBeInTheDocument();
    expect(screen.getByText("Status code")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Clear all" }),
    ).toBeInTheDocument();

    expect(screen.queryByText("Date Range")).toBeNull();
    expect(screen.queryByLabelText("Start Date")).toBeNull();
    expect(screen.queryByLabelText("End Date")).toBeNull();
    expect(screen.queryByText("Status Code")).toBeNull();
    expect(screen.queryByRole("button", { name: "Clear All" })).toBeNull();
  });
});
