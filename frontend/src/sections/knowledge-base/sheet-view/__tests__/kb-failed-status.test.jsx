import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import Actions from "../actions";
import Status from "../status";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
}));

vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => <input aria-label="Search" />,
}));

const theme = createTheme({
  palette: {
    status: {
      info: { border: "#ccc", bg: "#eef", fg: "#123" },
      error: { border: "#f99", bg: "#fee", fg: "#900" },
    },
  },
});

function renderWithProviders(ui) {
  const qc = new QueryClient();
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={qc}>
        <MemoryRouter>{ui}</MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

describe("KnowledgeBase sheet view failed status", () => {
  it("disables Use in Environment and Create Synthetic data when status is Failed", () => {
    renderWithProviders(
      <Actions
        selectedFiles={[]}
        setSelectedFiles={vi.fn()}
        setSelectedAll={vi.fn()}
        gridRef={{ current: null }}
        setOpenDeleteDialog={vi.fn()}
        setSearchQuery={vi.fn()}
        searchQuery=""
        status={{ status: "Failed", status_count: 2 }}
        setOpenAddRow={vi.fn()}
        knowledgeId="kb-1"
        setOpenEditDialog={vi.fn()}
        selectedAll={false}
        totalRows={2}
        excludingIds={[]}
        onUseInEnvironment={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", { name: /Use in Environment/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Create Synthetic data/i }),
    ).toBeDisabled();
  });

  it("renders Indexing Failed banner for Failed status", () => {
    renderWithProviders(
      <Status status={{ status: "Failed", status_count: 2 }} />,
    );
    expect(screen.getByText("Indexing Failed")).toBeInTheDocument();
    expect(screen.getByText(/2 files failed to index/i)).toBeInTheDocument();
  });

  // A knowledge base made from a dataset has rows and no files: the files read
  // sends its own status with status_count 0.
  it("speaks of no files when the knowledge base has none", () => {
    const { unmount } = renderWithProviders(
      <Status status={{ status: "Processing", status_count: 0 }} />,
    );
    expect(
      screen.getByText("We're indexing this knowledge base."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/You've added/)).toBeNull();
    unmount();

    renderWithProviders(
      <Status status={{ status: "Failed", status_count: 0 }} />,
    );
    expect(
      screen.getByText(/delete this knowledge base and create a new one/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/this file/)).toBeNull();
  });

  it("still counts the files being added", () => {
    renderWithProviders(
      <Status status={{ status: "Processing", status_count: 1 }} />,
    );
    expect(screen.getByText(/You've added 1 file\./)).toBeInTheDocument();
  });
});
