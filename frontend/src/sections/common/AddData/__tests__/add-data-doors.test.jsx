/* eslint-disable react/prop-types */
// The doors to the Add-data sheet on a hosted build, from the door to the rows:
// the dashboard layout mounts one host, the grid writes at once there, and
// each request is one the server takes.
import React from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { palette } from "src/theme/palette";
import { sanitizeLaunchSearch } from "src/launch/launchSearch";
import {
  addRowsTiles,
  isSurfaceShown,
  isVerbShown,
  setLaunchOverrideForTest,
} from "src/launch/launchSwitch";
import { gridWritesClassic } from "src/sections/develop/realBackendCaps";
import { addParamAction } from "src/sections/develop-detail/DataTab/dataAccessGate";
import {
  ADD_ROWS_OPTIONS,
  ROW_IMPORT_OPTIONS,
  offeredImportOptions,
} from "src/sections/develop/importOptions";
import AddDataSheetHost from "../AddDataSheetHost";
import { closeAddData, openAddData } from "../addDataStore";
import { PRODUCTION_IMPORT_READY } from "../productionImportEvents";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  snackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: h.get, post: h.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => h.snackbar(...args),
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.snackbar(...args),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/hook-form", () => ({
  RHFUpload: ({ onDrop }) => (
    <button onClick={() => onDrop([new File(["title\nA\n"], "tasks.csv")])}>
      Choose fixture
    </button>
  ),
}));

const src = (file) => readFileSync(resolve(process.cwd(), "src", file), "utf8");
const ids = (options) => options.map((o) => o.id);

const PREVIEW = "/tracer/dataset/preview_sources/";
const NEW_ROWS = "/tracer/dataset/add_to_new_dataset/";
const MORE_ROWS = "/tracer/dataset/add_to_existing_dataset/";
const IMPORTS = "/model-hub/datasets/imports/";
const SUITE = "22222222-2222-4222-8222-222222222222";
const ROWS = "33333333-3333-4333-8333-333333333333";
const PROJECT = "44444444-4444-4444-8444-444444444444";
const TRACES = [
  { span_id: "s1", trace_id: "t1", session_id: "chat-a", name: "turn one" },
  { span_id: "s2", trace_id: "t2", session_id: "chat-a", name: "turn two" },
  { span_id: "s3", trace_id: "t3", session_id: "chat-b", name: "turn three" },
];
const ok = (result) => ({ data: { status: true, result } });

let client;
// The host loads the sheet's chunk on demand; compiling it is no part of a test.
beforeAll(async () => {
  await import("../AddDataSheet");
}, 120_000);
beforeEach(() => {
  vi.clearAllMocks();
  vi.stubEnv("MODE", "production");
  setLaunchOverrideForTest({ launch: true });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.get.mockImplementation(async (url) => {
    if (url.includes("list_project_ids"))
      return ok({ projects: [{ id: PROJECT, name: "Support" }] });
    if (url.includes("get-datasets-names"))
      return ok({
        datasets: [
          { dataset_id: SUITE, name: "Refund tasks", kind: "task_suite" },
          { dataset_id: ROWS, name: "Questions", kind: "rows" },
        ],
      });
    if (url.includes(`dataset/columns/${ROWS}`))
      return ok({
        columns: [
          { id: "c1", name: "question", data_type: "text", source: "OTHERS" },
          { id: "c2", name: "expected", data_type: "text", source: "OTHERS" },
        ],
      });
    if (url.includes(`dataset/columns/${SUITE}`))
      return ok({
        columns: ["title", "instruction", "checks"].map((name) => ({
          id: name,
          name,
          data_type: "text",
          source: "OTHERS",
        })),
      });
    if (url.includes("imports/jobs/"))
      return ok({
        job_id: "job-1",
        state: "done",
        dataset_id: SUITE,
        done: 2,
        total: 2,
        result: { dataset_id: SUITE, rows_created: 2, added: 2 },
        error: null,
      });
    throw new Error(`Unexpected GET ${url}`);
  });
  h.post.mockImplementation(async (url, body) => {
    if (url === PREVIEW)
      return ok({
        project_id: PROJECT,
        items: TRACES,
        limited: false,
        limit: 200,
        matching: 3,
      });
    if (url === IMPORTS && body.op === "preview")
      return ok({
        preview_id: "p-1",
        items: [{ temp_id: "0" }, { temp_id: "1" }],
        columns: [],
        total: 2,
        summary: {
          add: 2,
          skip_duplicates: 1,
          needs_review: 2,
          rejected: 0,
        },
      });
    if (url === IMPORTS)
      return ok({
        job_id: "job-1",
        state: "queued",
        dataset_id: SUITE,
        done: 0,
        total: 2,
        result: null,
        error: null,
      });
    if (url === NEW_ROWS || url === MORE_ROWS)
      return ok({
        dataset_id: body.dataset_id ?? "made-1",
        dataset_name: "x",
        status: "completed",
        message: "done",
        added: body.span_ids.length,
        skipped: 0,
        rows_created: body.span_ids.length,
      });
    if (url.includes("add_rows_from_file")) return ok("1 Row(s) added");
    throw new Error(`Unexpected POST ${url}`);
  });
});
afterEach(() => {
  act(() => closeAddData());
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
  vi.unstubAllEnvs();
});

const Where = () => {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
};
const mount = () =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/observe"]}>
          <Routes>
            <Route path="*" element={<Where />} />
          </Routes>
          <AddDataSheetHost />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
const sheet = () =>
  screen.findByTestId("add-data-sheet", {}, { timeout: 8000 });
const sent = (url) =>
  h.post.mock.calls.filter(([to]) => to === url).map(([, body]) => body);

describe("doors to the Add-data sheet on a hosted build", () => {
  it("offers the tiles, the palette command and the ?add=production link", () => {
    expect(isSurfaceShown("dataset.fromProduction")).toBe(true);
    expect(ids(offeredImportOptions())).toContain("fromProduction");
    expect(ids(addRowsTiles(ADD_ROWS_OPTIONS))).toContain("fromProduction");
    expect(ids(addRowsTiles(ROW_IMPORT_OPTIONS))).toContain("fromProduction");
    expect(isVerbShown("datasets.fromTraces")).toBe(true);
    expect(
      sanitizeLaunchSearch(
        "?tab=data&add=production",
        `/dashboard/develop/${ROWS}`,
      ).search,
    ).toBe("?tab=data&add=production");
    expect(
      addParamAction({
        addParam: "production",
        datasetId: ROWS,
        can: { edit: true },
      }),
    ).toEqual({
      kind: "open",
      request: { source: { kind: "sessions" }, target: { dataset_id: ROWS } },
    });
    // View access still gets the refusal, not the sheet.
    expect(
      addParamAction({
        addParam: "production",
        datasetId: ROWS,
        can: { edit: false },
      }),
    ).toEqual({ kind: "refuse" });
  });

  it("mounts the sheet once, in the dashboard layout, which the pages share", () => {
    expect(src("layouts/dashboard/index.jsx")).toMatch(/<AddDataSheetHost \/>/);
    for (const file of [
      "app.jsx",
      "routes/sections/dashboard.jsx",
      "sections/develop-detail/DataTab/DevelopDataV2.jsx",
    ])
      expect(src(file), file).not.toMatch(/<AddDataSheet/);
  });

  it("shows nothing and reads nothing until a door opens it", () => {
    mount();
    expect(screen.queryByTestId("add-data-sheet")).toBeNull();
    expect(h.get).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
  });

  it("New dataset > From production traces ends in a dataset with the picked rows", async () => {
    mount();
    act(() =>
      openAddData({
        source: { kind: "sessions" },
        target: { new: { name: "Failures", kind: "conversations" } },
      }),
    );
    await sheet();
    // The staged body would only add pending changes, which can't be saved here.
    expect(gridWritesClassic()).toBe(false);
    fireEvent.click(
      await screen.findByRole("checkbox", { name: /Session chat-a/ }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Create dataset with 2 rows" }),
    );

    await waitFor(() =>
      expect(screen.getByTestId("where")).toHaveTextContent(
        "/dashboard/develop/made-1?tab=data",
      ),
    );
    expect(sent(PREVIEW)[0]).toEqual({
      project: PROJECT,
      source_kind: "sessions",
      failures_only: true,
    });
    expect(sent(NEW_ROWS)).toEqual([
      {
        project: PROJECT,
        bulk_sync: true,
        span_ids: ["s1", "s2"],
        source_kind: "session",
        session_ids: ["chat-a"],
        new_dataset_name: "Failures",
        mapping_config: [
          { col_name: "input", span_field: "input", data_type: "json" },
          { col_name: "output", span_field: "output", data_type: "json" },
        ],
      },
    ]);
    // The server's own counts, not the number of ticks.
    expect(h.snackbar).toHaveBeenCalledWith(
      "2 added, 0 skipped (already imported).",
      { variant: "success" },
    );
    // The drawer leaves after its closing animation.
    await waitFor(() =>
      expect(screen.queryByTestId("add-data-sheet")).toBeNull(),
    );
  });

  it("Add rows on a dataset fills its own question column and tells the grid", async () => {
    const ready = vi.fn();
    window.addEventListener(PRODUCTION_IMPORT_READY, ready);
    mount();
    act(() =>
      openAddData({
        source: { kind: "sessions" },
        target: { dataset_id: ROWS },
      }),
    );
    await sheet();
    expect(await screen.findByDisplayValue("question")).toBeInTheDocument();
    expect(screen.getByText("Column of this dataset")).toBeInTheDocument();
    expect(screen.getByText("New column in this dataset")).toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: /Session chat-b/ }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add 1 row" }));

    await waitFor(() => expect(sent(MORE_ROWS)).toHaveLength(1));
    expect(sent(MORE_ROWS)[0]).toMatchObject({
      dataset_id: ROWS,
      span_ids: ["s3"],
      mapping_config: [
        { col_name: "question", span_field: "input", data_type: "text" },
      ],
      new_mapping_config: [
        { col_name: "output", span_field: "output", data_type: "json" },
      ],
    });
    await waitFor(() => expect(ready).toHaveBeenCalledOnce());
    expect(ready.mock.calls[0][0].detail).toEqual({ datasetId: ROWS });
    window.removeEventListener(PRODUCTION_IMPORT_READY, ready);
  });

  it("Move to dataset on a chat without a project finds it by its trace", async () => {
    mount();
    act(() =>
      openAddData({
        source: {
          kind: "traces",
          trace_ids: ["t1"],
          project_id: undefined,
        },
      }),
    );
    await sheet();
    fireEvent.change(await screen.findByLabelText("Dataset name"), {
      target: { value: "Chats" },
    });
    expect(sent(PREVIEW)[0]).toEqual({
      source_kind: "traces",
      failures_only: false,
      trace_ids: ["t1"],
    });
    fireEvent.click(
      await screen.findByRole("button", { name: /Create dataset with/ }),
    );
    await waitFor(() => expect(sent(NEW_ROWS)).toHaveLength(1));
    expect(sent(NEW_ROWS)[0].project).toBe(PROJECT);
  });

  it("New task suite > Production sessions adds one task per session", async () => {
    mount();
    act(() =>
      openAddData({
        source: { kind: "sessions" },
        target: { dataset_id: SUITE },
        shape: "task",
      }),
    );
    await sheet();
    expect(
      await screen.findByText(/first message of its\s+session/),
    ).toBeInTheDocument();
    // The suite's columns are fixed, so nothing offers to add input or output.
    expect(screen.queryByText("Column mapping")).toBeNull();
    for (const name of [/Session chat-a/, /Session chat-b/])
      fireEvent.click(await screen.findByRole("checkbox", { name }));
    fireEvent.click(screen.getByRole("button", { name: "Add 2 tasks" }));

    await waitFor(() =>
      expect(screen.getByTestId("where")).toHaveTextContent(
        `/dashboard/develop/${SUITE}?tab=data`,
      ),
    );
    const [previewed, committed] = sent(IMPORTS);
    expect(previewed).toEqual({
      op: "preview",
      source: {
        kind: "sessions",
        project_id: PROJECT,
        session_ids: ["chat-a", "chat-b"],
      },
      target: { dataset_id: SUITE },
      shape: "row",
      dedupe: "source_session_id",
    });
    // The route compares the commit with the preview it reviewed.
    expect(committed).toEqual({
      ...previewed,
      op: "commit",
      preview_id: "p-1",
      idempotency_key: expect.any(String),
    });
    expect(sent(MORE_ROWS)).toEqual([]);
    expect(h.snackbar).toHaveBeenCalledWith(
      "2 added, 1 skipped (already imported).",
      { variant: "success" },
    );
  });

  it("runs a failed task import again under its own key, never as a success", async () => {
    let state = "failed";
    const get = h.get.getMockImplementation();
    h.get.mockImplementation(async (url) =>
      url.includes("imports/jobs/")
        ? ok({
            job_id: "job-1",
            state,
            dataset_id: SUITE,
            done: 0,
            total: 2,
            result:
              state === "done"
                ? { dataset_id: SUITE, rows_created: 2, added: 2 }
                : null,
            error: "Import failed. Retry with the same request key.",
          })
        : get(url),
    );
    mount();
    act(() =>
      openAddData({
        source: { kind: "sessions" },
        target: { dataset_id: SUITE },
        shape: "task",
      }),
    );
    await sheet();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: /Session chat-a/ }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add 1 task" }));

    expect(
      await screen.findByText(
        "The import did not finish. Try again; a session is never added twice.",
      ),
    ).toBeInTheDocument();
    expect(h.snackbar).not.toHaveBeenCalled();
    state = "done";
    fireEvent.click(screen.getByRole("button", { name: "Add 1 task" }));
    await waitFor(() => expect(h.snackbar).toHaveBeenCalled());
    const keys = sent(IMPORTS)
      .filter((body) => body.op === "commit")
      .map((body) => body.idempotency_key);
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBe(keys[1]);
  });

  it("New task suite > A file uploads its rows into the suite", async () => {
    const ready = vi.fn();
    window.addEventListener(PRODUCTION_IMPORT_READY, ready);
    mount();
    act(() =>
      openAddData({
        source: { kind: "file" },
        target: { dataset_id: SUITE },
        shape: "task",
      }),
    );
    fireEvent.click(
      await screen.findByText("Choose fixture", {}, { timeout: 8000 }),
    );
    const add = screen.getByRole("button", { name: "Add rows" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);

    await waitFor(() => expect(h.post).toHaveBeenCalledOnce());
    const [url, body] = h.post.mock.calls[0];
    expect(url).toBe("/model-hub/develops/add_rows_from_file/");
    expect(body.get("dataset_id")).toBe(SUITE);
    expect(body.get("file").name).toBe("tasks.csv");
    await waitFor(() => expect(ready).toHaveBeenCalledOnce());
    expect(screen.queryByText("Choose fixture")).toBeNull();
    window.removeEventListener(PRODUCTION_IMPORT_READY, ready);
  });
});
