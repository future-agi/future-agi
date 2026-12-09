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
import GenerateRowsDialog, { useGenerateRows } from "../GenerateRowsDialog";
const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  notify: vi.fn(),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: mocks,
}));
vi.mock("src/launch/launchSwitch", () => ({
  isLaunchBuild: () => true,
  isSurfaceShown: () => true,
  // As shipped: unreleased parts are shown (SHOW_UNRELEASED_PARTS = true).
  showUnreleasedParts: () => true,
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: mocks.notify,
  closeSnackbar: vi.fn(),
}));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: ({ onChange }) => (
    <button
      onClick={() =>
        onChange({ target: { value: { model_name: "configured-model" } } })
      }
    >
      Choose model
    </button>
  ),
}));
let client;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mocks.get.mockResolvedValue({
    data: {
      result: {
        job_id: "job",
        state: "done",
        done: 1,
        total: 1,
        result: { dataset_id: "dataset", added: 1, persisted: true },
      },
    },
  });
  mocks.post.mockImplementation(async (_url, body) => ({
    data: {
      result: body.estimate_only
        ? {
            columns: [{ name: "question", data_type: "text" }],
            spreadable: [],
          }
        : body.op === "preview"
          ? {
              preview_id: "preview",
              items: [
                {
                  temp_id: "row",
                  status: "new",
                  cells: { question: "Reviewed question" },
                },
              ],
              summary: { add: 1 },
            }
          : { job_id: "job", state: "queued" },
    },
  }));
  useGenerateRows
    .getState()
    .open({ datasetId: "dataset", rowIds: ["example"] });
});
afterEach(() => {
  cleanup();
  client.clear();
  useGenerateRows.getState().close();
});
it("re-dispatches a failed job with the same reviewed request", async () => {
  mocks.get.mockResolvedValueOnce({
    data: {
      result: {
        state: "failed",
        error: "Worker unavailable",
        done: 0,
        total: 1,
      },
    },
  });
  render(
    <QueryClientProvider client={client}>
      <GenerateRowsDialog />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Choose model" }));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Generate" })).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Generate" }));
  await screen.findByText("Reviewed question");
  fireEvent.click(screen.getByRole("button", { name: "Save 1 row" }));
  await screen.findByText("Worker unavailable");
  fireEvent.click(screen.getByRole("button", { name: "Check import" }));
  await waitFor(() => expect(mocks.notify).toHaveBeenCalled());
  const commits = mocks.post.mock.calls.filter(
    ([, body]) => body.op === "commit",
  );
  expect(commits).toHaveLength(2);
  expect(commits[1][1]).toEqual(commits[0][1]);
  expect(
    mocks.post.mock.calls.filter(
      ([, body]) => body.op === "preview" && !body.estimate_only,
    ),
  ).toHaveLength(1);
});
it("commits the reviewed preview and reports the persisted job result", async () => {
  render(
    <QueryClientProvider client={client}>
      <GenerateRowsDialog />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Choose model" }));
  fireEvent.click(await screen.findByRole("button", { name: "Generate" }));
  await screen.findByText("Reviewed question");
  fireEvent.click(screen.getByRole("button", { name: "Save 1 row" }));
  await waitFor(() =>
    expect(mocks.post).toHaveBeenCalledWith(
      "/model-hub/datasets/imports/",
      expect.objectContaining({
        op: "commit",
        preview_id: "preview",
        idempotency_key: expect.any(String),
        temp_ids: ["row"],
        source: expect.objectContaining({
          kind: "generate",
          basis: "rows",
          row_ids: ["example"],
        }),
      }),
    ),
  );
  await waitFor(() =>
    expect(mocks.notify).toHaveBeenCalledWith(
      "1 generated row saved.",
      expect.objectContaining({ variant: "success" }),
    ),
  );
  expect(mocks.get.mock.calls.some(([url]) => url.endsWith("/jobs/job/"))).toBe(
    true,
  );
});
