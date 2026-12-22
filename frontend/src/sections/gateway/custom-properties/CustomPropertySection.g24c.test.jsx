import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import CustomPropertySection from "./CustomPropertySection";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));

const hooks = vi.hoisted(() => ({ data: undefined, loading: false }));
vi.mock("./hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({
    data: hooks.data,
    isLoading: hooks.loading,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useValidateCustomProperties: () => ({ mutate: vi.fn(), isPending: false }),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}
afterEach(() => {
  window.matchMedia = original;
});

const PROPS = [
  {
    id: "p1",
    name: "priority",
    description: "Queue priority",
    property_type: "enum",
    required: true,
    allowed_values: ["high", "low"],
    created_at: "2026-11-20T10:00:00Z",
  },
  {
    id: "p2",
    name: "tenant",
    property_type: "string",
    required: false,
    allowed_values: [],
    created_at: "2026-11-19T10:00:00Z",
  },
];

const ui = () =>
  render(
    <HelmetProvider>
      <CustomPropertySection />
    </HelmetProvider>,
  );

describe("Custom properties stacked cards (g24c)", () => {
  it("below 640px shows one card per property with Edit and Delete", () => {
    setNarrow(true);
    hooks.data = PROPS;
    const { getAllByTestId, queryByTestId, getByRole } = ui();
    expect(queryByTestId("ag-grid")).toBeNull();
    const cards = getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText("priority")).toBeTruthy();
    expect(within(cards[0]).getByText(/One of a list · Required/)).toBeTruthy();
    expect(getByRole("button", { name: "Actions for tenant" })).toBeTruthy();
    fireEvent.click(getByRole("button", { name: "Actions for priority" }));
    expect(getByRole("menuitem", { name: "Delete" })).toBeTruthy();
    fireEvent.click(getByRole("menuitem", { name: "Edit" }));
  });

  it("keeps the grid at desktop width", () => {
    setNarrow(false);
    hooks.data = PROPS;
    const { getByTestId, queryByTestId } = ui();
    expect(getByTestId("ag-grid")).toBeTruthy();
    expect(queryByTestId("stacked-row-card")).toBeNull();
  });

  it("does not crash on a cold load with no rows", () => {
    setNarrow(true);
    hooks.data = undefined;
    hooks.loading = true;
    const { getByTestId } = ui();
    expect(getByTestId("custom-properties-loading")).toBeTruthy();
    hooks.loading = false;
  });
});
