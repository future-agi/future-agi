import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, userEvent } from "src/utils/test-utils";
import DevelopDataSelectionActive from "./DevelopDataSelectionActive";
import { useDevelopSelectedRowsStore } from "../states";

const mocks = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosDelete: vi.fn(),
  navigate: vi.fn(),
  refreshGrid: vi.fn(),
  deselectAll: vi.fn(),
  enqueueSnackbar: vi.fn(),
  trackEvent: vi.fn(),
  startAfterInputs: vi.fn(),
}));

// The waiting itself is covered in runOnRows.test.js; here it must not poll on.
vi.mock("../DataTab/RunEvals/runOnRows", async () => ({
  ...(await vi.importActual("../DataTab/RunEvals/runOnRows")),
  startAfterInputs: mocks.startAfterInputs,
}));

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useParams: () => ({ dataset: "dataset-1" }),
  };
});

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      get: mocks.axiosGet,
      post: mocks.axiosPost,
      delete: mocks.axiosDelete,
    },
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: {
    rowEvaluationsClicked: "rowEvaluationsClicked",
    rowEvaluationsRunSuccessful: "rowEvaluationsRunSuccessful",
    deleteRowClicked: "deleteRowClicked",
    deleteRowSuccessful: "deleteRowSuccessful",
    duplicateRowClicked: "duplicateRowClicked",
    duplicateRowSuccessful: "duplicateRowSuccessful",
    addRowToNewDatasetSuccessful: "addRowToNewDatasetSuccessful",
  },
  PropertyName: {
    rowEval: "rowEval",
    deleteRow: "deleteRow",
    duplicateRow: "duplicateRow",
    rowToNewDataset: "rowToNewDataset",
  },
  trackEvent: mocks.trackEvent,
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src, ...props }) => (
    <span data-testid="svg-color" data-src={src} {...props} />
  ),
}));

vi.mock("../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: mocks.refreshGrid,
    gridApi: {
      current: {
        deselectAll: mocks.deselectAll,
        getGridOption: () => ({ totalRowCount: 2 }),
      },
    },
  }),
}));

vi.mock("../DataTab/DataMenuList/DataMenuList", () => ({
  default: () => null,
}));

vi.mock("../DataTab/Duplicate/DuplicateRowAction", () => ({
  default: () => null,
}));

vi.mock("../DataTab/Delete/DeleteRowAction", () => ({
  default: () => null,
}));

vi.mock("../Common/SnackbarWithAction", () => ({
  default: ({ message }) => <span>{message}</span>,
}));

vi.mock("ag-grid-react", async () => {
  const ReactActual = await vi.importActual("react");

  return {
    AgGridReact: ReactActual.forwardRef(
      (
        { rowData = [], columnDefs = [], rowSelection, onSelectionChanged },
        ref,
      ) => {
        const cellOf = (row) => {
          const Cell = columnDefs[0]?.cellRendererSelector?.({
            data: row,
          })?.component;
          return Cell ? <Cell data={row} /> : row.content;
        };
        const [selectedRows, setSelectedRows] = ReactActual.useState([]);

        ReactActual.useImperativeHandle(
          ref,
          () => ({
            api: {
              getSelectedRows: () => selectedRows,
            },
          }),
          [selectedRows],
        );

        const toggleRow = (row, checked) => {
          setSelectedRows((current) => {
            const next = checked
              ? [...current, row]
              : current.filter((item) => item.field !== row.field);

            queueMicrotask(() => onSelectionChanged?.());
            return next;
          });
        };

        return (
          <div data-testid="run-evals-grid">
            {rowData.map((row) => (
              <label key={`${row.originType}-${row.field}`}>
                <input
                  type="checkbox"
                  aria-label={`Select ${row.content}`}
                  disabled={
                    rowSelection?.isRowSelectable?.({ data: row }) === false
                  }
                  onChange={(event) => toggleRow(row, event.target.checked)}
                />
                {cellOf(row)}
              </label>
            ))}
          </div>
        );
      },
    ),
  };
});

const renderWithQueryClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

// Column origin (get-dataset-table) and the operation RerunOperationView knows.
const COMPUTED = {
  vector_db: "vector_db",
  extracted_entities: "extract_entities",
  extracted_json: "extract_json",
  python_code: "execute_code",
  classification: "classify",
  api_call: "api_call",
  conditional: "conditional",
};
const REFUSAL =
  "Custom Python code is turned off. Existing values stay readable, but code cannot be tested, added, edited or re-run.";
const rerunUrl = (origin) =>
  `/model-hub/columns/${origin}-col/rerun-operation/`;
// What the server answers when it starts a run on some rows.
const rerunAnswer = (url, body) => ({
  data: {
    status: true,
    result: {
      message: "Classification operation rerun successfully",
      column_id: url.split("/")[3],
      status: "running",
      rows: body.row_ids.length,
    },
  },
});
// What retrieve_run_prompt_column_config answers for a prompt with this text.
const promptSettings = (text) => ({
  data: {
    status: true,
    result: {
      config: {
        name: "Answer",
        model: "gpt-4o-mini",
        messages: [{ role: "user", content: [{ type: "text", text }] }],
        run_prompt_config: { model_type: "llm" },
      },
    },
  },
});
const reruns = () =>
  mocks.axiosPost.mock.calls.filter(([url]) =>
    String(url).includes("/rerun-operation/"),
  );
const toasts = () =>
  mocks.enqueueSnackbar.mock.calls.map(([text, options]) => [
    options?.variant,
    text,
  ]);

// A started run clears the selection a moment later; the next test has its own.
const selectionCleared = () =>
  waitFor(() => expect(mocks.deselectAll).toHaveBeenCalled());

const pickAndRun = async (user, names) => {
  renderWithQueryClient(<DevelopDataSelectionActive />);
  await user.click(screen.getByRole("button", { name: /^run$/i }));
  await screen.findByText("Answer");
  for (const name of names)
    await user.click(screen.getByLabelText(`Select ${name}`));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /^run$/i })).toBeEnabled(),
  );
  await user.click(screen.getByRole("button", { name: /^run$/i }));
};

describe("DevelopDataSelectionActive bulk run", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useDevelopSelectedRowsStore.setState({
      toggledNodes: ["row-1", "row-2"],
      selectAll: false,
    });

    mocks.axiosGet.mockImplementation((url) => {
      if (url.includes("/get_evals_list/")) {
        return Promise.resolve({
          data: {
            result: {
              evals: [
                {
                  id: "eval-1",
                  name: "Quality eval",
                  eval_template_name: "Quality eval",
                  mapping: { output: "prompt-col" },
                  config: { mapping: { output: "prompt-col" }, config: {} },
                },
              ],
            },
          },
        });
      }

      if (url.includes("/retrieve_run_prompt_column_config/")) {
        return Promise.resolve(promptSettings("Answer {{Question}}"));
      }

      if (url.includes("/get-dataset-table/")) {
        return Promise.resolve({
          data: {
            result: {
              column_config: [
                {
                  id: "static-col",
                  name: "Question",
                  origin_type: "OTHERS",
                  source_id: null,
                },
                {
                  id: "prompt-col",
                  name: "Answer",
                  origin_type: "run_prompt",
                  source_id: "prompt-1",
                },
                ...Object.keys(COMPUTED).map((origin) => ({
                  id: `${origin}-col`,
                  name: `Dynamic ${origin}`,
                  origin_type: origin,
                  source_id: null,
                  metadata: { column_id: "static-col" },
                })),
                {
                  id: "tone-col",
                  name: "Tone of the answer",
                  origin_type: "classification",
                  source_id: null,
                  metadata: { column_id: "prompt-col" },
                },
                {
                  id: "quality-col",
                  name: "Quality eval",
                  origin_type: "evaluation",
                  source_id: "eval-1",
                },
                {
                  id: "quality-reason-col",
                  name: "Quality eval-reason",
                  origin_type: "evaluation_reason",
                  source_id: "eval-1",
                },
                {
                  id: "topic-col",
                  name: "Topic of the reasons",
                  origin_type: "classification",
                  source_id: null,
                  metadata: { column_id: "quality-reason-col" },
                },
              ],
            },
          },
        });
      }

      return Promise.resolve({ data: { result: {} } });
    });

    mocks.axiosPost.mockImplementation((url, body) =>
      Promise.resolve(
        url.includes("/rerun-operation/")
          ? rerunAnswer(url, body)
          : { data: { status: true, result: { success: "queued" } } },
      ),
    );
  });

  it("runs every kind of computed column on the selected rows only", async () => {
    await pickAndRun(
      userEvent.setup(),
      Object.keys(COMPUTED).map((origin) => `Dynamic ${origin}`),
    );

    await waitFor(() => expect(reruns()).toHaveLength(7));
    expect(reruns()).toEqual(
      Object.entries(COMPUTED).map(([origin, operation]) => [
        rerunUrl(origin),
        { operation_type: operation, row_ids: ["row-1", "row-2"] },
      ]),
    );
    expect(mocks.axiosPost).toHaveBeenCalledTimes(7);
    // Two rows of seven columns, as the server counts them.
    await waitFor(() =>
      expect(toasts()).toEqual([["success", "Running 14 cells"]]),
    );
    expect(screen.queryByText("Question")).not.toBeInTheDocument();
    await selectionCleared();
  });

  it("sends nothing when only unsaved rows are selected", async () => {
    useDevelopSelectedRowsStore.setState({ toggledNodes: ["new-1"] });

    await pickAndRun(userEvent.setup(), ["Dynamic classification"]);

    await waitFor(() =>
      expect(toasts()).toEqual([["info", "No saved rows are selected."]]),
    );
    expect(mocks.axiosPost).not.toHaveBeenCalled();
  });

  it("shows why a code column can't run, as the server says it", async () => {
    const read = mocks.axiosGet.getMockImplementation();
    mocks.axiosGet.mockImplementation((url) =>
      url === "/model-hub/columns/python_code-col/operation-config/"
        ? Promise.resolve({
            data: {
              status: true,
              result: {
                column_id: "python_code-col",
                metadata: {},
                rerun_refusal: REFUSAL,
              },
            },
          })
        : read(url),
    );
    const user = userEvent.setup();
    renderWithQueryClient(<DevelopDataSelectionActive />);
    await user.click(screen.getByRole("button", { name: /^run$/i }));

    expect(await screen.findByText(REFUSAL)).toBeInTheDocument();
    expect(screen.getByLabelText("Select Dynamic python_code")).toBeDisabled();
    expect(
      screen.getByLabelText("Select Dynamic classification"),
    ).toBeEnabled();
  });

  it("says which column was refused and that the others started", async () => {
    const answer = mocks.axiosPost.getMockImplementation();
    mocks.axiosPost.mockImplementation((url, body) =>
      url === rerunUrl("classification")
        ? Promise.reject({ statusCode: 404, result: "Row not found" })
        : answer(url, body),
    );

    await pickAndRun(userEvent.setup(), [
      "Quality eval",
      "Dynamic classification",
    ]);

    await waitFor(() =>
      expect(toasts()).toEqual([
        ["error", "Couldn't run Dynamic classification: Row not found"],
        ["success", "Running on 2 rows"],
      ]),
    );
    // The selection goes, so a second click can't pay for the eval twice.
    await selectionCleared();
  });

  it("keeps the window open when nothing started", async () => {
    mocks.axiosPost.mockRejectedValue({
      statusCode: 404,
      result: "Row not found",
    });

    await pickAndRun(userEvent.setup(), ["Dynamic classification"]);

    await waitFor(() =>
      expect(toasts()).toEqual([
        ["error", "Couldn't run Dynamic classification: Row not found"],
      ]),
    );
    expect(screen.getByTestId("run-evals-grid")).toBeInTheDocument();
    expect(mocks.deselectAll).not.toHaveBeenCalled();
  });

  it("holds a column back while a picked column it reads is computed", async () => {
    mocks.startAfterInputs.mockResolvedValue(undefined);
    await pickAndRun(userEvent.setup(), ["Answer", "Tone of the answer"]);

    await waitFor(() =>
      expect(toasts()).toEqual([
        ["success", "Running on 2 rows"],
        [
          "info",
          "Tone of the answer will run after Answer. Keep this page open.",
        ],
      ]),
    );
    expect(mocks.axiosPost.mock.calls.map(([url]) => url)).toEqual([
      "/model-hub/run-prompt-for-rows/",
    ]);
    expect(mocks.startAfterInputs).toHaveBeenCalledTimes(1);
    const { later, rowIds } = mocks.startAfterInputs.mock.calls[0][0];
    expect(rowIds).toEqual(["row-1", "row-2"]);
    expect(
      later.map(({ item, inputs }) => [
        item.field,
        inputs.map((input) => input.columnId),
      ]),
    ).toEqual([["tone-col", ["prompt-col"]]]);
    await selectionCleared();
  });

  it("holds an eval back until the picked prompt it scores has answered", async () => {
    mocks.startAfterInputs.mockResolvedValue(undefined);
    await pickAndRun(userEvent.setup(), [
      "Quality eval",
      "Topic of the reasons",
      "Answer",
    ]);

    await waitFor(() =>
      expect(mocks.startAfterInputs).toHaveBeenCalledTimes(1),
    );
    expect(mocks.axiosPost.mock.calls.map(([url]) => url)).toEqual([
      "/model-hub/run-prompt-for-rows/",
    ]);
    // In the order they can run: the answers, their score, the score's reasons.
    const { later } = mocks.startAfterInputs.mock.calls[0][0];
    expect(
      later.map(({ item, inputs }) => [
        item.content,
        inputs.map((input) => input.content),
      ]),
    ).toEqual([
      ["Quality eval", ["Answer"]],
      ["Topic of the reasons", ["Quality eval"]],
    ]);
    await selectionCleared();
  });

  it("runs an eval of the whole row before a column that reads its reasons", async () => {
    mocks.startAfterInputs.mockResolvedValue(undefined);
    const read = mocks.axiosGet.getMockImplementation();
    const config = { run_config: { data_injection: { full_row: true } } };
    mocks.axiosGet.mockImplementation((url, options) =>
      url.includes("/get_evals_list/")
        ? Promise.resolve({
            data: {
              result: {
                evals: [
                  { id: "eval-1", name: "Quality eval", mapping: {}, config },
                ],
              },
            },
          })
        : read(url, options),
    );
    await pickAndRun(userEvent.setup(), [
      "Topic of the reasons",
      "Quality eval",
    ]);

    await waitFor(() =>
      expect(mocks.startAfterInputs).toHaveBeenCalledTimes(1),
    );
    expect(mocks.axiosPost.mock.calls.map(([url]) => url)).toEqual([
      "/model-hub/evaluate-rows/",
    ]);
    const { later } = mocks.startAfterInputs.mock.calls[0][0];
    expect(later.map(({ item }) => item.content)).toEqual([
      "Topic of the reasons",
    ]);
    await selectionCleared();
  });

  it("holds a prompt back while a picked column in its text is computed", async () => {
    mocks.startAfterInputs.mockResolvedValue(undefined);
    const read = mocks.axiosGet.getMockImplementation();
    mocks.axiosGet.mockImplementation((url, options) =>
      url === "/model-hub/develops/retrieve_run_prompt_column_config/" &&
      options.params.column_id === "prompt-col"
        ? Promise.resolve(
            promptSettings("Reply to a {{Dynamic classification}} ticket"),
          )
        : read(url, options),
    );
    await pickAndRun(userEvent.setup(), ["Answer", "Dynamic classification"]);

    await waitFor(() =>
      expect(toasts()).toEqual([
        ["success", "Running 2 cells"],
        [
          "info",
          "Answer will run after Dynamic classification. Keep this page open.",
        ],
      ]),
    );
    expect(mocks.axiosPost.mock.calls.map(([url]) => url)).toEqual([
      rerunUrl("classification"),
    ]);
    await selectionCleared();
  });

  it("says when the limit on custom code refused a column", async () => {
    const LIMIT =
      "You've run custom code a lot in the last minute. Try again in 12 seconds.";
    const answer = mocks.axiosPost.getMockImplementation();
    mocks.axiosPost.mockImplementation((url, body) =>
      url === rerunUrl("python_code")
        ? Promise.reject({
            status: false,
            type: "rate_limit",
            code: "throttled",
            detail: LIMIT,
            message: LIMIT,
            result: LIMIT,
            statusCode: 429,
            retryAfterSeconds: 12,
          })
        : answer(url, body),
    );

    await pickAndRun(userEvent.setup(), [
      "Dynamic python_code",
      "Dynamic classification",
    ]);

    await waitFor(() =>
      expect(toasts()).toEqual([
        ["error", `Couldn't run Dynamic python_code: ${LIMIT}`],
        ["success", "Running 2 cells"],
      ]),
    );
    await selectionCleared();
  });

  it("runs a prompt on the selected rows", async () => {
    await pickAndRun(userEvent.setup(), ["Answer"]);

    await waitFor(() => {
      expect(mocks.axiosPost).toHaveBeenCalledWith(
        "/model-hub/run-prompt-for-rows/",
        {
          run_prompt_ids: ["prompt-1"],
          row_ids: ["row-1", "row-2"],
          selected_all_rows: false,
        },
      );
    });

    expect(reruns()).toEqual([]);
    await selectionCleared();
  });
});
