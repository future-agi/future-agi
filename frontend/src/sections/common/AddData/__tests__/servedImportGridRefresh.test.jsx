import React, { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import {
  gridWritesClassic,
  setRealBackendForTests,
} from "src/sections/develop/realBackendCaps";
import DevelopDetailProvider from "src/sections/develop-detail/DevelopDetailProvider";
import { useDevelopDetailContext } from "src/sections/develop-detail/Context/DevelopDetailContext";
import AddDataSheet from "../AddDataSheet";
import { closeAddData, openAddData, useAddDataStore } from "../addDataStore";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: mocks.snackbar,
  closeSnackbar: vi.fn(),
  useSnackbar: () => ({ enqueueSnackbar: mocks.snackbar }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "dataset-A", name: "Prod sessions" }],
  }),
  useGetDatasetColumns: () => ({ data: [{ name: "input" }] }),
}));
vi.mock("src/sections/develop/AddRowDrawer/UploadFileModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/AddDatasetDrawer/UploadFileModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/RunSources/RunOnRowsButton", () => ({
  default: () => null,
}));

const DATASET = "dataset-A";
const OTHER = "dataset-B";
const PROJECT = "project-1";
const JOB = "job-1";
const IMPORTS = "/model-hub/datasets/imports/";
const JOB_URL = `/model-hub/datasets/imports/jobs/${JOB}/`;
const response = (result) => ({ data: { result } });

let client;
let jobReads;
let gridApis;

/* eslint-disable react/prop-types */
// Stands in for the dataset grid: registers its api the way DevelopDataV2
// does, through the real DevelopDetailProvider's context.
function GridProbe({ name }) {
  const { setGridApi } = useDevelopDetailContext();
  useEffect(() => {
    const api = { refreshServerSide: vi.fn() };
    gridApis[name] = api;
    setGridApi(api);
    return () => setGridApi(null);
  }, [name, setGridApi]);
  return <div data-testid={`grid-${name}`} />;
}
const DatasetPage = ({ name }) => (
  <DevelopDetailProvider>
    <GridProbe name={name} />
  </DevelopDetailProvider>
);
/* eslint-enable react/prop-types */

beforeEach(() => {
  vi.clearAllMocks();
  closeAddData();
  gridApis = {};
  jobReads = 0;
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });
  setRealBackendForTests(true);
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  mocks.get.mockImplementation(async (url) => {
    if (url === JOB_URL) {
      jobReads += 1;
      return response(
        jobReads === 1
          ? { job_id: JOB, state: "running", done: 0, total: 1 }
          : {
              job_id: JOB,
              state: "done",
              done: 1,
              total: 1,
              result: { dataset_id: DATASET, rows_created: 1, added: 1 },
            },
      );
    }
    if (url.includes("list_project_ids")) {
      return response({ projects: [{ id: PROJECT, name: "Prod" }] });
    }
    return response({});
  });
  mocks.post.mockImplementation(async (url, body) => {
    if (url === IMPORTS && body.op === "preview") {
      return response({
        preview_id: "preview-1",
        items: [
          {
            temp_id: "0",
            status: "new",
            cells: { input: "hello" },
            source: { session_id: "chat-1" },
          },
        ],
        summary: { total: 1, add: 1, duplicate: 0 },
        total: 1,
      });
    }
    if (url === IMPORTS && body.op === "commit") {
      return response({ job_id: JOB, state: "queued" });
    }
    return response({ items: [] });
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  closeAddData();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

function mount(page) {
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/dashboard/develop/${page}?tab=data`]}>
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={<DatasetPage name={page === DATASET ? "here" : page} />}
          />
        </Routes>
        <AddDataSheet />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function importOneSession(page = DATASET) {
  mount(page);
  expect(gridWritesClassic()).toBe(false);
  openAddData({
    source: { kind: "sessions", project_id: PROJECT, session_ids: ["chat-1"] },
    target: { dataset_id: DATASET },
  });
  const user = userEvent.setup();
  await waitFor(() =>
    expect(screen.getByTestId("add-data-commit")).toBeEnabled(),
  );
  await user.click(screen.getByTestId("add-data-commit"));
  await waitFor(() =>
    expect(mocks.post).toHaveBeenCalledWith(
      IMPORTS,
      expect.objectContaining({ op: "commit", preview_id: "preview-1" }),
    ),
  );
}

describe("A served session import finishing on its dataset page", () => {
  it("closes the sheet and re-reads the open dataset grid", async () => {
    await importOneSession();
    await waitFor(() => expect(useAddDataStore.getState().open).toBe(false), {
      timeout: 5000,
    });
    expect(jobReads).toBeGreaterThanOrEqual(2);
    expect(mocks.snackbar).toHaveBeenCalledWith(
      "1 row added to Prod sessions",
      expect.objectContaining({ variant: "success" }),
    );
    // The grid's server-side block still holds "No Rows To Show" unless the
    // finished import asks it to read again.
    await waitFor(() =>
      expect(gridApis.here.refreshServerSide).toHaveBeenCalledTimes(1),
    );
  });

  it("marks the destination's cached rows stale when finished from another dataset's page", async () => {
    // The destination's first page was read while it was empty.
    const cachedPage = ["dataset-detail", DATASET, 0, [], [], ""];
    client.setQueryData(cachedPage, response({ table: [] }));
    await importOneSession(OTHER);
    await waitFor(() => expect(useAddDataStore.getState().open).toBe(false), {
      timeout: 5000,
    });
    // The other dataset's grid is not asked to read again, and the
    // destination does not serve its empty cached page when it opens.
    expect(gridApis[OTHER].refreshServerSide).not.toHaveBeenCalled();
    expect(client.getQueryState(cachedPage).isInvalidated).toBe(true);
  });
});
