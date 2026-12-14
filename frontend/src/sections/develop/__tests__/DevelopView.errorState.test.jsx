import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import DevelopView from "../DevelopView";

const mockRefetch = vi.fn();
let mockQueryState = {};

vi.mock("../hooks/useDatasetListQuery", () => ({
  useDatasetListQuery: () => mockQueryState,
  datasetListCapabilities: () => ({
    real: true,
    listFolders: false,
    listStars: false,
    listFromTracesCommand: false,
  }),
  queryErrorSentence: () => null,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("src/hooks/useSdkUrls", () => ({
  useSdkUrls: () => ({ baseUrl: "http://localhost:8000" }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span />,
}));

vi.mock("../AddDatasetDrawer/AddDatasetDrawer", () => ({
  default: () => null,
}));

vi.mock("../DuplicateDataset/DuplicateDataset", () => ({
  default: () => null,
}));

vi.mock("../DeleteDataset/DeleteDataset", () => ({
  default: () => null,
}));

vi.mock("../DerivedDatasetsDrawer/DerivedDatasetsDrawer", () => ({
  default: () => null,
}));

vi.mock("../../develop-detail/BaseColumnsDrawer", () => ({
  default: () => null,
}));

function renderDevelopView() {
  const qc = new QueryClient();
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <DevelopView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("DevelopView error state vs empty state", () => {
  beforeEach(() => {
    mockRefetch.mockReset();
  });

  it("renders error state with Retry button instead of false empty state on API error", () => {
    mockQueryState = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("500 Internal Server Error"),
      isFetching: false,
      refetch: mockRefetch,
    };
    renderDevelopView();

    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText("Add your first dataset")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /try again|retry/i }));
    expect(mockRefetch).toHaveBeenCalledTimes(1);
  });

  it("renders first-run empty state when API succeeds with zero datasets", () => {
    mockQueryState = {
      data: { items: [], total: 0, folders: [] },
      isLoading: false,
      isError: false,
      error: null,
      isFetching: false,
      refetch: mockRefetch,
    };
    renderDevelopView();

    expect(screen.getByText("Add your first dataset")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
