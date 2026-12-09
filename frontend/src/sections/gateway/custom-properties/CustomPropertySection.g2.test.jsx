import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import CustomPropertySection from "./CustomPropertySection";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grid.props = props;
    return <div data-testid="ag-grid" />;
  }),
}));

const ADDED = new Date(2026, 10, 20, 10, 0, 0);

vi.mock("./hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({
    data: [
      {
        id: "property-1",
        name: "priority",
        description: "Queue priority",
        property_type: "enum",
        required: true,
        allowed_values: ["high", "low"],
        default_value: "high",
        created_at: new Date(2026, 10, 20, 10, 0, 0).toISOString(),
      },
    ],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useValidateCustomProperties: () => ({ mutate: vi.fn(), isPending: false }),
}));

describe("Custom properties Added column (G2)", () => {
  it("renders created_at as a ruled <time> with the full timestamp as title", () => {
    render(
      <HelmetProvider>
        <CustomPropertySection />
      </HelmetProvider>,
    );
    const col = grid.props.columnDefs.find((c) => c.field === "created_at");
    expect(col.cellRenderer).toBeTruthy();
    const Cell = col.cellRenderer;
    const { container } = render(
      <Cell data={grid.props.rowData[0]} value={ADDED.toISOString()} />,
    );
    const time = container.querySelector("time");
    expect(time).not.toBeNull();
    expect(time).toHaveAttribute("dateTime", ADDED.toISOString());
    expect(time.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:00 AM/);
    // viewed on another day than "now": month and day lead, never a bare ISO
    expect(time.textContent).toMatch(/^Nov 20, (2026, )?10:00 AM$/);
  });
});
