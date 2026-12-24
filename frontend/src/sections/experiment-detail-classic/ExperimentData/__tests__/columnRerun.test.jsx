/* eslint-disable react/prop-types */
// Re run of one whole output column in the original results view: the real
// view, its column headers and its confirm, over the server's column_config
// and experiment detail in snake_case.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  EDT_A_ID,
  EDT_B_ID,
  EXPERIMENT_ID,
  agentColumnConfig,
  columnConfigOnlyResponse,
  experimentDetailAgent,
  experimentDetailLlm,
  llmColumnConfig,
  rowsPageResponse,
} from "src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const grid = vi.hoisted(() => ({ refreshServerSide: vi.fn() }));
const snackbar = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: snackbar,
}));
// The grid as the view uses it: the headers it draws and its refresh.
vi.mock("src/components/ag-grid/AgGridReact", async () => {
  const R = await import("react");
  return {
    AgGridReact: R.forwardRef(function Grid({ columnDefs }, ref) {
      R.useImperativeHandle(ref, () => ({ api: grid }), []);
      return columnDefs
        .flatMap((def) => def.children ?? [def])
        .filter((def) => def.headerComponent)
        .map((def) => (
          <div key={def.field} data-testid={`head-${def.field}`}>
            <def.headerComponent
              displayName={def.headerName}
              {...def.headerComponentParams}
            />
          </div>
        ));
    }),
  };
});
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/PdfPreviewDrawer", () => ({ default: () => null }));
vi.mock("src/sections/common/EvaluationDrawer/EvaluationDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Evaluation/EditEvaluation", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/DataTab/EditColumnName", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog",
  () => ({ default: () => null }),
);
vi.mock(
  "../../ExperimentBarRightSection/ExperimentBarDataRightSection",
  () => ({ default: () => null }),
);
vi.mock("../ExperimentDetailDrawer", () => ({ default: () => null }));

import ClassicExperimentDataView from "../ClassicExperimentDataView";

const DETAIL = `/model-hub/experiments/v2/${EXPERIMENT_ID}/`;
const ROWS = `${DETAIL}rows/`;
const RERUN = `${DETAIL}rerun-cells/`;
const NAME_A = "support-reply-gpt-4o";
const NAME_B = "support-reply-claude-sonnet-4";
const PERMS = { view: true, download: true, edit: true, run: true };

// As the server answers: a prompt config carries its own id, never the id of
// the source its output column names.
const llmDetail = {
  ...experimentDetailLlm,
  prompt_configs: experimentDetailLlm.prompt_configs.map((config, i) => ({
    ...config,
    id: `a2dde56c-263d-4a9e-9302-c00cb51ae90${i}`,
  })),
  http_configs: [],
  harness_configs: [],
  opens_in_full_results: false,
};

let client;
function open({
  role = "Member",
  columns = llmColumnConfig,
  detail = llmDetail,
  perms = PERMS,
  rows = 4,
} = {}) {
  http.get.mockImplementation(async (url, { params } = {}) => {
    if (url === DETAIL) return { data: { status: true, result: detail } };
    if (url === ROWS && params?.column_config_only)
      return { data: columnConfigOnlyResponse(columns, "string") };
    if (url === ROWS) {
      const page = rowsPageResponse(columns);
      return {
        data: {
          ...page,
          result: {
            ...page.result,
            metadata: { ...page.result.metadata, total_rows: rows },
          },
        },
      };
    }
    if (url.endsWith("/access/")) return { data: { me: { perms } } };
    return { data: {} };
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <AuthContext.Provider value={{ role, user: { id: "u1" } }}>
        <QueryClientProvider client={client}>
          <MemoryRouter
            initialEntries={[
              `/dashboard/develop/experiment/${EXPERIMENT_ID}/data`,
            ]}
          >
            <Routes>
              <Route
                path="/dashboard/develop/experiment/:experimentId/data"
                element={<ClassicExperimentDataView />}
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </AuthContext.Provider>
    </ThemeProvider>,
  );
}

// The button shows on hover only: undisplayed, it has no accessible name, so
// it is found by its words.
const rerunButtons = (inside = screen) =>
  inside.queryAllByText("Re run").map((words) => words.closest("button"));
const head = (name) =>
  within(screen.getByText(name).closest("[data-testid^='head-']"));
const chooseColumn = async (name) => {
  await waitFor(() => expect(rerunButtons().length).toBeGreaterThan(0));
  fireEvent.click(rerunButtons(head(name))[0]);
  return screen.findByRole("dialog");
};
const headersDrawn = async (name) => {
  await screen.findByText(name);
  await waitFor(() =>
    expect(http.get.mock.calls.some(([url]) => url === DETAIL)).toBe(true),
  );
  // Long enough for the detail and the access answer to be rendered.
  await new Promise((resolve) => {
    setTimeout(resolve, 50);
  });
};

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  grid.refreshServerSide.mockReset();
  snackbar.mockReset();
  http.post.mockResolvedValue({
    data: {
      status: true,
      result: { message: "Cell rerun has started.", workflow_id: "wf-1" },
    },
  });
});
afterEach(() => {
  cleanup();
  client?.clear();
});

describe("Re run of one column in the original results view", () => {
  it("asks first, with the column, its number of cells and the cost, and runs only that column", async () => {
    open();
    const dialog = await chooseColumn(NAME_A);
    expect(rerunButtons()).toHaveLength(2);
    expect(
      within(dialog).getByRole("heading", { name: `Re-run “${NAME_A}”?` }),
    ).toBeVisible();
    const lines = await within(dialog).findByText(/This runs all 4 cells of/);
    expect(lines).toHaveTextContent(NAME_A);
    expect(dialog).toHaveTextContent("Every call to a model costs money.");
    expect(dialog).toHaveTextContent("No other output column runs again.");
    expect(dialog).not.toHaveTextContent(NAME_B);
    expect(http.post).not.toHaveBeenCalled();
    const columnReads = () =>
      http.get.mock.calls.filter(
        ([url, config]) => url === ROWS && config?.params?.column_config_only,
      ).length;
    const before = columnReads();
    const invalidated = vi.spyOn(client, "invalidateQueries");

    fireEvent.click(within(dialog).getByRole("button", { name: "Re-run" }));
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    const [url, body] = http.post.mock.calls[0];
    expect(url).toBe(RERUN);
    expect(body).toEqual({ source_ids: [EDT_A_ID], failed_only: false });
    expect(
      validateContractedRequestConfig({ url, method: "post", data: body }),
    ).toMatchObject({ ok: true });

    // The table, its column states and the page's status are read again.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(grid.refreshServerSide).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(columnReads()).toBe(before + 1));
    expect(invalidated).toHaveBeenCalledWith({
      queryKey: ["experiment", EXPERIMENT_ID],
    });
    expect(snackbar).toHaveBeenCalledWith("Cell rerun has started.", {
      variant: "success",
    });
  });

  // The server also runs rows whose answer is fine and whose check failed
  // (rerun_failed_rows), and replaces that answer, so the words say it.
  it("runs only the rows that errored or failed a check when asked, and says so when there are none", async () => {
    http.post.mockResolvedValue({
      data: { status: true, result: { message: "No failed rows to rerun." } },
    });
    open();
    const dialog = await chooseColumn(NAME_B);
    fireEvent.click(
      within(dialog).getByLabelText(
        "Run only the rows that errored or failed a check",
      ),
    );
    const line = await within(dialog).findByText(
      /in rows that errored or failed a check run again/,
    );
    expect(line).toHaveTextContent("out of all 4 cells");
    expect(line).toHaveTextContent("Their new results replace the ones shown.");
    fireEvent.click(within(dialog).getByRole("button", { name: "Re-run" }));
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith(RERUN, {
        source_ids: [EDT_B_ID],
        failed_only: true,
      }),
    );
    await waitFor(() =>
      expect(snackbar).toHaveBeenCalledWith("No failed rows to rerun.", {
        variant: "info",
      }),
    );
  });

  it("starts nothing on Cancel", async () => {
    open();
    const dialog = await chooseColumn(NAME_A);
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(http.post).not.toHaveBeenCalled();
  });

  it("names every column of an agent, which all run again", async () => {
    open({ columns: agentColumnConfig, detail: experimentDetailAgent });
    const dialog = await chooseColumn("support-graph-v3-answer");
    expect(
      within(dialog).getByRole("heading", {
        name: "Re-run 2 columns of one agent?",
      }),
    ).toBeVisible();
    expect(
      await within(dialog).findByText(/This runs all 8 cells/),
    ).toHaveTextContent("“support-graph-v3-plan”, “support-graph-v3-answer”");
  });

  it("holds the button while the column runs", async () => {
    open({
      columns: llmColumnConfig.map((column) =>
        column.source_id === EDT_A_ID
          ? { ...column, status: "Running" }
          : column,
      ),
    });
    await waitFor(() => expect(rerunButtons()).toHaveLength(2));
    expect(rerunButtons(head(NAME_A))[0]).toBeDisabled();
    expect(rerunButtons(head(NAME_B))[0]).toBeEnabled();
  });

  it.each([
    ["a viewer", { role: "Viewer" }],
    ["a person with View access to the dataset", { perms: { view: true } }],
    [
      "an experiment from before snapshots",
      { detail: { ...llmDetail, snapshot_dataset_id: null } },
    ],
    [
      "HTTP endpoints, which have their own retry",
      {
        detail: {
          ...llmDetail,
          prompt_configs: [],
          http_configs: [EDT_A_ID, EDT_B_ID].map((id, order) => ({
            id,
            name: "Plain bot",
            target_type: "http",
            http: { url: "https://bot.example/reply", method: "POST" },
            variable_mapping: {},
            order,
          })),
        },
      },
    ],
  ])("offers nothing to %s", async (_, setup) => {
    open(setup);
    await headersDrawn(NAME_A);
    expect(rerunButtons()).toHaveLength(0);
  });

  it("offers nothing on evaluation and dataset columns", async () => {
    open();
    await waitFor(() => expect(rerunButtons()).toHaveLength(2));
    for (const column of llmColumnConfig) {
      const cell = screen.queryByTestId(`head-${column.id}`);
      if (!cell) continue;
      expect(rerunButtons(within(cell))).toHaveLength(
        column.origin_type === "experiment" ? 1 : 0,
      );
    }
  });
});
