import React from "react";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useImportJob } from "../importSourcesApi";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    develop: {
      r2: { importJob: (id) => `/model-hub/datasets/imports/jobs/${id}/` },
    },
  },
}));
function JobStatus() {
  const job = useImportJob("job");
  return <div>{job.error ? "Status unavailable" : job.data?.state}</div>;
}
let client;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.useRealTimers();
});
function mount() {
  render(
    <QueryClientProvider client={client}>
      <JobStatus />
    </QueryClientProvider>,
  );
}
it.each(["done", "failed", "cancelled"])(
  "stops polling a %s import",
  async (state) => {
    mocks.get.mockResolvedValue({
      data: { result: { job_id: "job", state, done: 0, total: 2 } },
    });
    mount();
    await screen.findByText(state);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 1200));
    });
    expect(mocks.get).toHaveBeenCalledTimes(1);
  },
);
it("stops automatic requests after a status read is refused", async () => {
  mocks.get.mockRejectedValue(new Error("Not found"));
  mount();
  await screen.findByText("Status unavailable");
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 1200));
  });
  expect(mocks.get).toHaveBeenCalledTimes(1);
});
it("reads exact progress from the accepted job rather than dataset row totals", async () => {
  mocks.get.mockResolvedValue({
    data: { result: { job_id: "job", state: "running", done: 3, total: 7 } },
  });
  mount();
  await screen.findByText("running");
  await waitFor(() =>
    expect(client.getQueryData(["develop", "import-job", "job"])).toEqual({
      job_id: "job",
      state: "running",
      done: 3,
      total: 7,
    }),
  );
  expect(mocks.get.mock.calls[0][0]).toBe(
    "/model-hub/datasets/imports/jobs/job/",
  );
});
