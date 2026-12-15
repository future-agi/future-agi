import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import CustomPropertySection from "./CustomPropertySection";
import CreateEditPropertyDialog from "./CreateEditPropertyDialog";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const grid = vi.hoisted(() => ({ props: null, list: [] }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grid.props = props;
    return <div data-testid="ag-grid" />;
  }),
}));
vi.mock("./hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({
    data: grid.list,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteCustomProperty: () => ({ mutate: vi.fn(), isPending: false }),
  useValidateCustomProperties: () => ({ mutate: vi.fn(), isPending: false }),
}));

const page = () =>
  render(
    <HelmetProvider>
      <CustomPropertySection />
    </HelmetProvider>,
  );

beforeEach(() => {
  grid.list = [];
});

describe("Custom properties (g24c words)", () => {
  it("shows one Add property action while empty (in the tile)", () => {
    page();
    expect(screen.getByText("No custom properties yet")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Add property" }),
    ).toHaveLength(1);
  });

  it("keeps the header Add property once there are properties", () => {
    grid.list = [
      {
        id: "p1",
        name: "tenant",
        property_type: "string",
        required: true,
        allowed_values: [],
        created_at: new Date(2025, 9, 20, 8, 15).toISOString(),
      },
    ];
    page();
    expect(
      screen.getAllByRole("button", { name: "Add property" }),
    ).toHaveLength(1);
    // No raw path, no "Validate API" wording in headers or helper text.
    const headers = grid.props.columnDefs.map((c) => c.headerName);
    expect(headers.join("|")).not.toMatch(/Validate/);
    expect(document.body.textContent).not.toMatch(
      /POST \/agentcc|Validate API/,
    );
    const added = grid.props.columnDefs.find((c) => c.field === "created_at");
    expect(added.cellStyle.whiteSpace).toBe("normal");
  });
});

describe("Add property dialog (g24c words)", () => {
  it("has no API path or Validate API wording", () => {
    render(
      <CreateEditPropertyDialog open onClose={vi.fn()} onSubmit={vi.fn()} />,
    );
    expect(document.body.textContent).not.toMatch(
      /POST \/agentcc|Validate API|validate\//,
    );
    expect(screen.getByRole("checkbox", { name: "Required" })).toBeTruthy();
  });

  it("says a name is needed under the field once Create is pressed", async () => {
    const onSubmit = vi.fn();
    render(
      <CreateEditPropertyDialog open onClose={vi.fn()} onSubmit={onSubmit} />,
    );
    expect(screen.queryByText(/Enter a name/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByText(/Enter a name/)).toBeInTheDocument();
  });
});
