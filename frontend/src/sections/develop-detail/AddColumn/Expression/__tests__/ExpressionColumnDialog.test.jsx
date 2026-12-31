import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { bodyDefinitionOf, unknownFields } from "src/api/contracts/strictBody";
import { enqueueSnackbar } from "src/components/snackbar";

import ExpressionColumnDialog from "../ExpressionColumnDialog";
import {
  EXPRESSION_COLUMN_ROUTE,
  useExpressionColumnStore,
} from "../expressionColumnModel";

const { axiosGetMock, axiosPostMock } = vi.hoisted(() => ({
  axiosGetMock: vi.fn(),
  axiosPostMock: vi.fn(),
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const INPUT = "22222222-2222-4222-8222-222222222222";
const EDITED = "33333333-3333-4333-8333-333333333333";
const SAVE_URL = `/model-hub/develops/${DATASET}/add_expression_column/`;

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "11111111-1111-4111-8111-111111111111" }),
}));

// Only the transport is replaced: the addresses come from the real endpoint
// table, so a route it does not hold fails here as it does in the app.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    get: axiosGetMock,
    post: axiosPostMock,
  },
}));

vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: (datasetId) => ({
    queryKey: ["dataset", datasetId],
    queryFn: async () => ({
      data: {
        result: {
          column_config: [
            {
              id: "22222222-2222-4222-8222-222222222222",
              name: "score",
              data_type: "integer",
              origin_type: "OTHERS",
            },
            {
              id: "33333333-3333-4333-8333-333333333333",
              name: "Passed",
              data_type: "boolean",
              origin_type: "OTHERS",
            },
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

/* eslint-disable react/prop-types */
vi.mock("src/sections/common/filters/ExpressionColumnForm", () => ({
  default: function Form({
    children,
    columns,
    initialName,
    initialExpr,
    test,
    onCreate,
  }) {
    const [tested, setTested] = React.useState("");
    const said = (value) => setTested(JSON.stringify(value));
    return (
      <div data-testid="expression-column-form">
        <span>{initialName}</span>
        <span data-testid="initial-expr">{initialExpr}</span>
        <span data-testid="columns">{columns.map((c) => c.name).join()}</span>
        <button
          type="button"
          onClick={() => test("score * 2").then(said, said)}
        >
          Test
        </button>
        <button
          type="button"
          onClick={() => onCreate({ name: "doubled", expr: "score * 2" })}
        >
          Save
        </button>
        <span data-testid="tested">{tested}</span>
        {children}
      </div>
    );
  },
}));
/* eslint-enable react/prop-types */

const renderDialog = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ExpressionColumnDialog />
    </QueryClientProvider>,
  );

beforeEach(() => {
  // GetOperationConfigView (views/dynamic_columns.py) with the metadata
  // expression_columns.materialize stores.
  axiosGetMock.mockResolvedValue({
    data: {
      status: true,
      result: {
        column_id: EDITED,
        metadata: {
          kind: "expression",
          new_column_name: "Passed",
          expr: "score > 0.5",
          reads: [INPUT],
        },
      },
    },
  });
});

afterEach(() => {
  useExpressionColumnStore.setState({ open: null });
  vi.clearAllMocks();
});

// ExpressionColumnRequestSerializer refuses any key it does not declare; the
// contract is generated from it.
const expectAccepted = (body) => {
  const definition = bodyDefinitionOf("post", EXPRESSION_COLUMN_ROUTE);
  expect(definition).toBe("ExpressionColumnRequest");
  expect(unknownFields(body, definition)).toEqual([]);
};

// services/expression_columns.materialize, dry_run.
const PREVIEW = {
  preview_results: [
    {
      row_id: "44444444-4444-4444-8444-444444444444",
      row_number: 1,
      output: "4",
      status: "pass",
      error: null,
    },
  ],
  data_type: "integer",
};

describe("ExpressionColumnDialog sends to the served route", () => {
  const open = (value) => useExpressionColumnStore.setState({ open: value });
  // The form's columns arrive with the table read.
  const ready = () =>
    waitFor(() =>
      expect(screen.getByTestId("columns").textContent).toMatch(/score/),
    );

  it("Test asks for a preview and shows its cells and type", async () => {
    axiosPostMock.mockResolvedValue({
      data: { status: true, result: PREVIEW },
    });
    open({ datasetId: DATASET });
    renderDialog();
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "Test" }));

    await waitFor(() =>
      expect(JSON.parse(screen.getByTestId("tested").textContent)).toEqual({
        cells: [{ row: 1, status: "pass", error: null, value: "4" }],
        type: "integer",
      }),
    );
    expect(axiosPostMock).toHaveBeenCalledTimes(1);
    const [url, body] = axiosPostMock.mock.calls[0];
    expect(url).toBe(SAVE_URL);
    expect(body).toEqual({
      new_column_name: "preview",
      expr: "score * 2",
      reads: [INPUT, EDITED],
      dry_run: true,
    });
    expectAccepted(body);
  });

  it("Test shows the server's reason when the expression is refused", async () => {
    // ExpressionColumnErrorSerializer: {status, result}.
    axiosPostMock.mockRejectedValue({
      response: {
        status: 400,
        data: { status: false, result: "Unknown column “scor”." },
      },
    });
    open({ datasetId: DATASET });
    renderDialog();
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "Test" }));

    await waitFor(() =>
      expect(JSON.parse(screen.getByTestId("tested").textContent)).toEqual({
        result: "Unknown column “scor”.",
      }),
    );
  });

  it("Create saves the column and says how many cells it filled", async () => {
    axiosPostMock.mockResolvedValue({
      data: {
        status: true,
        result: {
          message: "Column added successfully",
          column_id: EDITED,
          cells: 3,
          data_type: "integer",
        },
      },
    });
    open({ datasetId: DATASET });
    renderDialog();
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Column “doubled” added · 3 cells",
        { variant: "success" },
      ),
    );
    const [url, body] = axiosPostMock.mock.calls[0];
    expect(url).toBe(SAVE_URL);
    expect(body).toEqual({
      new_column_name: "doubled",
      expr: "score * 2",
      reads: [INPUT, EDITED],
    });
    expectAccepted(body);
    expect(useExpressionColumnStore.getState().open).toBeNull();
  });

  it("Edit reads the saved expression and re-runs the picked scope", async () => {
    axiosPostMock.mockResolvedValue({
      data: {
        status: true,
        result: {
          message: "Re-running 1 row",
          column_id: EDITED,
          cells: 1,
          data_type: "integer",
          name: "doubled",
          scope: "changed",
          rows: 1,
        },
      },
    });
    // The column menu names the column only; the page names the dataset.
    open({ editId: EDITED });
    renderDialog();
    expect((await screen.findByTestId("initial-expr")).textContent).toBe(
      "score > 0.5",
    );
    await ready();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Re-running 1 row", {
        variant: "success",
      }),
    );
    const [url, body] = axiosPostMock.mock.calls[0];
    expect(url).toBe(SAVE_URL);
    expect(body).toEqual({
      new_column_name: "doubled",
      expr: "score * 2",
      reads: [INPUT],
      column_id: EDITED,
      scope: "changed",
    });
    expectAccepted(body);
  });
});

describe("ExpressionColumnDialog rerun scope", () => {
  beforeEach(() => {
    useExpressionColumnStore.setState({
      open: { datasetId: DATASET, editId: EDITED },
    });
  });

  it("selects the 'changed' radio option on open in edit mode matching the default scope", async () => {
    renderDialog();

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
