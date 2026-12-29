import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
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
vi.mock("./hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({
    data: [
      {
        id: "p1",
        name: "priority",
        property_type: "string",
        required: false,
        allowed_values: [],
        created_at: "2026-11-20T10:00:00Z",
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

const original = window.matchMedia;
describe("custom property delete dialog (D4)", () => {
  it("names the property in the title, explains, and has an X and a verb button", () => {
    window.matchMedia = vi.fn((query) => ({
      matches: /max-width:\s*639/.test(query),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    const { getByRole } = render(
      <HelmetProvider>
        <CustomPropertySection />
      </HelmetProvider>,
    );
    window.matchMedia = original;
    fireEvent.click(getByRole("button", { name: "Actions for priority" }));
    fireEvent.click(getByRole("menuitem", { name: "Delete" }));
    const dialog = getByRole("dialog", { name: "Delete priority?" });
    expect(dialog).toHaveTextContent(/this cannot be undone/);
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeTruthy();
    expect(
      within(dialog).getByRole("button", { name: "Delete property" }),
    ).toBeTruthy();
  });
});
