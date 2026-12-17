/* eslint-disable react/prop-types */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

import DevelopView from "src/sections/develop/DevelopView";

// The datasets page shows a different layout while the list loads and once
// it resolves to no datasets. The add-dataset drawer, and the upload dialog
// opened inside it, must survive that switch.

const list = vi.hoisted(() => ({ current: null }));

vi.mock("src/sections/develop/hooks/useDatasetListQuery", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetListQuery: () => list.current,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: () => {},
  handleOnDocsClicked: () => {},
}));

// Stands in for the real drawer: the dialog's open flag lives in the drawer
// instance, as it does in AddDatasetDrawer.
vi.mock(
  "src/sections/develop/AddDatasetDrawer/AddDatasetDrawer",
  async () => {
    const { useState } = await vi.importActual("react");
    function AddDatasetDrawerStub({ open }) {
      const [uploadOpen, setUploadOpen] = useState(false);
      if (!open) return null;
      return (
        <div>
          <button type="button" onClick={() => setUploadOpen(true)}>
            Upload a file (JSON, CSV)
          </button>
          {uploadOpen && <div role="dialog" aria-label="Upload a File" />}
        </div>
      );
    }
    return { default: AddDatasetDrawerStub };
  },
);

vi.mock("src/components/data-table", () => ({
  DataTable: () => null,
  DataTablePagination: () => null,
}));
vi.mock("src/components/EmptyLayout/EmptyLayout", () => ({
  default: ({ title, action }) => (
    <div>
      <h2>{title}</h2>
      {action}
    </div>
  ),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/DuplicateDataset/DuplicateDataset", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/DeleteDataset/DeleteDataset", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop/DerivedDatasetsDrawer/DerivedDatasetsDrawer",
  () => ({ default: () => null }),
);
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: () => null,
}));

const theme = createTheme({ palette: palette("light") });
const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

const page = () => (
  <QueryClientProvider client={client}>
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/dashboard/develop"]}>
        <DevelopView />
      </MemoryRouter>
    </ThemeProvider>
  </QueryClientProvider>
);

describe("Add dataset drawer across the loading and empty layouts", () => {
  beforeEach(() => {
    list.current = { data: undefined, isLoading: true };
  });

  it("keeps the upload dialog open when the list resolves to no datasets", async () => {
    const { rerender } = render(page());

    fireEvent.click(screen.getByRole("button", { name: "New dataset" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Upload a file (JSON, CSV)" }),
    );
    expect(
      screen.queryByRole("dialog", { name: "Upload a File" }),
    ).not.toBeNull();

    list.current = { data: { items: [], total: 0 }, isLoading: false };
    rerender(page());

    expect(
      screen.queryByRole("heading", { name: "Add your first dataset" }),
    ).not.toBeNull();
    expect(
      screen.queryByRole("dialog", { name: "Upload a File" }),
    ).not.toBeNull();
    expect(
      screen.getAllByRole("button", { name: "Upload a file (JSON, CSV)" }),
    ).toHaveLength(1);
  });
});
