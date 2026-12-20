import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, describe, expect, it, vi } from "vitest";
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

const ui = () =>
  render(
    <HelmetProvider>
      <CustomPropertySection />
    </HelmetProvider>,
  );

describe("Custom properties loading (g24d layout)", () => {
  it("below 640px loads as card-shaped skeletons", () => {
    setNarrow(true);
    hooks.data = undefined;
    hooks.loading = true;
    const { getAllByTestId, queryByTestId } = ui();
    expect(
      getAllByTestId("stacked-card-skeleton").length,
    ).toBeGreaterThanOrEqual(3);
    expect(queryByTestId("ag-grid")).toBeNull();
  });

  it("at desktop width keeps the table-shaped skeleton", () => {
    setNarrow(false);
    hooks.data = undefined;
    hooks.loading = true;
    const { queryByTestId, getByTestId } = ui();
    expect(queryByTestId("stacked-card-skeleton")).toBeNull();
    expect(getByTestId("custom-properties-loading")).toBeTruthy();
  });
});
