import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import CustomPropertySection from "./CustomPropertySection";

const del = vi.hoisted(() => ({ isPending: false }));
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
  useDeleteCustomProperty: () => ({
    mutate: vi.fn(),
    isPending: del.isPending,
  }),
  useValidateCustomProperties: () => ({ mutate: vi.fn(), isPending: false }),
}));

const original = window.matchMedia;
describe("custom property delete dialog buttons (D4)", () => {
  it("has a bordered Cancel and keeps Delete property while the delete runs", () => {
    window.matchMedia = vi.fn((query) => ({
      matches: /max-width:\s*639/.test(query),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    const tree = () => (
      <HelmetProvider>
        <CustomPropertySection />
      </HelmetProvider>
    );
    const { getByRole, rerender } = render(tree());
    fireEvent.click(getByRole("button", { name: "Actions for priority" }));
    fireEvent.click(getByRole("menuitem", { name: "Delete" }));
    let dialog = getByRole("dialog", { name: "Delete priority?" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveClass(
      "MuiButton-text",
    );
    del.isPending = true;
    rerender(tree());
    window.matchMedia = original;
    dialog = getByRole("dialog", { name: "Delete priority?" });
    const confirm = within(dialog).getByRole("button", {
      name: "Delete property",
    });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAttribute("aria-busy", "true");
    expect(dialog).not.toHaveTextContent("Processing");
    del.isPending = false;
  });
});
