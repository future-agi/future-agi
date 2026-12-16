import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestTable from "./RequestTable";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));

const mockState = vi.hoisted(() => ({
  data: undefined,
  isLoading: true,
  error: null,
  refetch: () => {},
}));
vi.mock("./hooks/useRequestLogs", () => ({ default: () => mockState }));

const props = () => ({
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
});

const original = window.matchMedia;
beforeEach(() => {
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
});
afterEach(() => {
  window.matchMedia = original;
});

describe("RequestTable below 640px before the logs arrive", () => {
  it("shows the grid loading state while the query is pending", () => {
    Object.assign(mockState, { data: undefined, isLoading: true, error: null });
    expect(() => render(<RequestTable {...props()} />)).not.toThrow();
    expect(screen.queryByTestId("stacked-row-cards")).not.toBeInTheDocument();
  });

  it("shows the error state when the query failed", () => {
    Object.assign(mockState, {
      data: undefined,
      isLoading: false,
      error: new Error("gateway unreachable"),
    });
    expect(() => render(<RequestTable {...props()} />)).not.toThrow();
    expect(screen.getByText("Request logs could not be loaded")).toBeVisible();
  });
});
