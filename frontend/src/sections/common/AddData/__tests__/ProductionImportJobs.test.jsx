import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import ProductionDataSheet from "../ProductionDataSheet";
const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  close: vi.fn(),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: mocks,
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
  useGetDatasetColumns: () => ({
    data: [{ name: "input" }, { name: "output" }],
  }),
}));
let client;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mocks.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("/jobs/")
        ? { state: "failed", error: "Source unavailable", done: 0, total: 1 }
        : { projects: [{ id: "project" }], metadata: { total_rows: 999 } },
    },
  }));
  mocks.post.mockImplementation(async (url, body) => ({
    data: {
      result: url.endsWith("preview_sources/")
        ? { items: [{ name: "operation", span_id: "span", trace_id: "trace" }] }
        : body.op === "preview"
          ? {
              preview_id: "preview",
              items: [{ temp_id: "row", cells: { input: "hello" } }],
            }
          : { job_id: "job", state: "queued", dataset_id: "dataset" },
    },
  }));
});
afterEach(() => {
  cleanup();
  client.clear();
});
it("checks the trace import job and never infers success from other rows", async () => {
  render(
    <QueryClientProvider client={client}>
      <ProductionDataSheet
        initial={{
          source: { kind: "traces" },
          target: { dataset_id: "dataset" },
        }}
        onClose={mocks.close}
        setDirty={vi.fn()}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByLabelText("operation · span"));
  fireEvent.click(screen.getByRole("button", { name: "Add 1 row" }));
  await waitFor(() =>
    expect(mocks.post).toHaveBeenCalledWith(
      "/model-hub/datasets/imports/",
      expect.objectContaining({
        op: "commit",
        preview_id: "preview",
        idempotency_key: expect.any(String),
        source: { kind: "traces", project_id: "project", trace_ids: ["trace"] },
        target: { dataset_id: "dataset" },
      }),
    ),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Source unavailable",
  );
  expect(mocks.navigate).not.toHaveBeenCalled();
  expect(mocks.close).not.toHaveBeenCalled();
});
