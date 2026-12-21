import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

import ExpressionColumnDialog from "../ExpressionColumnDialog";
import { useExpressionColumnStore } from "../expressionColumnModel";

const { axiosGetMock, axiosPostMock } = vi.hoisted(() => ({
  axiosGetMock: vi.fn(),
  axiosPostMock: vi.fn(),
}));

vi.mock("react-router", () => ({
  useParams: () => ({ dataset: "ds-1" }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: axiosGetMock,
    post: axiosPostMock,
  },
  endpoints: {
    develop: {
      addColumns: {
        expression: (id) => `/datasets/${id}/expression/`,
        getColumnConfig: (id) => `/columns/${id}/config/`,
      },
    },
  },
}));

vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: (datasetId) => ({
    queryKey: ["dataset", datasetId],
    queryFn: async () => ({
      data: {
        result: {
          column_config: [
            { id: "col-input", name: "score", data_type: "number" },
            { id: "col-edit", name: "Passed", data_type: "boolean" },
          ],
        },
      },
    }),
  }),
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));

vi.mock("src/sections/common/filters/ExpressionColumnForm", () => ({
  default: ({ children, initialName }) => (
    <div data-testid="expression-column-form">
      <span>{initialName}</span>
      {children}
    </div>
  ),
}));

describe("ExpressionColumnDialog rerun scope", () => {
  beforeEach(() => {
    axiosGetMock.mockResolvedValue({
      data: {
        result: {
          name: "Passed",
          metadata: { expression: "score > 0.5" },
        },
      },
    });
    axiosPostMock.mockResolvedValue({ data: { result: { message: "ok" } } });
    useExpressionColumnStore.setState({
      open: { datasetId: "ds-1", editId: "col-edit" },
    });
  });

  afterEach(() => {
    useExpressionColumnStore.setState({ open: null });
    vi.clearAllMocks();
  });

  it("selects the 'changed' radio option on open in edit mode matching the default scope", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <ExpressionColumnDialog />
      </QueryClientProvider>,
    );

    const changedRadio = await screen.findByRole("radio", {
      name: "Only rows whose inputs changed",
      exact: true,
    });
    expect(changedRadio).toBeChecked();
    expect(
      screen.getByRole("radio", { name: "Re-run all rows", exact: true }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("radio", { name: "Only failed cells", exact: true }),
    ).not.toBeChecked();
  });
});
