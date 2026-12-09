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
import SavedSourcesChip from "../SavedSourcesChip";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  notify: vi.fn(),
  addOp: vi.fn(),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: mocks,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: mocks.notify }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetColumns: () => ({ data: [] }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSetStore: { getState: () => ({ addOp: mocks.addOp }) },
}));
const source = {
  id: "source",
  name: "Reference rows",
  kind: "dataset",
  on_refresh: "append",
  window: "7d",
  created_at: "2026-01-01T00:00:00Z",
};
let client;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mocks.get.mockResolvedValue({ data: { result: { sources: [source] } } });
});
afterEach(() => {
  cleanup();
  client.clear();
});
async function mount() {
  render(
    <QueryClientProvider client={client}>
      <SavedSourcesChip datasetId="dataset" />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByText("Sources 1"));
}
it("edits an append source without offering unsupported refresh modes", async () => {
  mocks.patch.mockResolvedValue({ data: { result: source } });
  await mount();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  expect(screen.getByText("Saves new rows immediately")).toBeVisible();
  expect(screen.queryByRole("radio")).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Source name"), {
    target: { value: "Renamed source" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(mocks.patch).toHaveBeenCalledWith(
      "/model-hub/datasets/dataset/sources/source/",
      { name: "Renamed source", window: "7d", on_refresh: "append" },
    ),
  );
});
it("waits for a refresh job and reports its exact saved count without staging rows", async () => {
  let finish;
  mocks.get.mockImplementation((url) =>
    url.includes("/jobs/")
      ? new Promise((resolve) => {
          finish = resolve;
        })
      : Promise.resolve({ data: { result: { sources: [source] } } }),
  );
  mocks.post.mockResolvedValue({
    data: { result: { job_id: "job", state: "queued" } },
  });
  await mount();
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  await waitFor(() =>
    expect(
      mocks.get.mock.calls.some(([url]) => url.endsWith("/jobs/job/")),
    ).toBe(true),
  );
  expect(mocks.notify).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Refresh now" })).toBeDisabled();
  finish({
    data: {
      result: {
        job_id: "job",
        state: "done",
        done: 2,
        total: 2,
        result: { dataset_id: "dataset", added: 2, persisted: true },
      },
    },
  });
  await waitFor(() =>
    expect(mocks.notify).toHaveBeenCalledWith(
      'Refreshed "Reference rows": +2 rows · saved',
      expect.objectContaining({ variant: "success" }),
    ),
  );
  expect(mocks.addOp).not.toHaveBeenCalled();
});
it("reports a failed refresh instead of saying there are no new rows", async () => {
  mocks.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("/jobs/")
        ? {
            job_id: "job",
            state: "failed",
            error: "Source unavailable",
            done: 0,
            total: 2,
          }
        : { sources: [source] },
    },
  }));
  mocks.post.mockResolvedValue({
    data: { result: { job_id: "job", state: "queued" } },
  });
  await mount();
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  await waitFor(() =>
    expect(mocks.notify).toHaveBeenCalledWith(
      "Source unavailable",
      expect.objectContaining({ variant: "error" }),
    ),
  );
  expect(mocks.addOp).not.toHaveBeenCalled();
});
