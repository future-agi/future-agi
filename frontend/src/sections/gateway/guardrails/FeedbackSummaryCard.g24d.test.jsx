import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { MockAgGrid, renderPage } from "./__tests__/helpers";
import FeedbackSummaryCard from "./FeedbackSummaryCard";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

describe("Guardrails feedback empty state (g24d words)", () => {
  beforeEach(() => {
    get.mockReset();
  });
  it("is a tile with an action, not an empty grid", async () => {
    get.mockResolvedValue({ data: { result: [] } });
    renderPage(<FeedbackSummaryCard />);
    expect(await screen.findByText("No feedback recorded")).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Open logs" }),
    ).toBeInTheDocument();
  });
});
