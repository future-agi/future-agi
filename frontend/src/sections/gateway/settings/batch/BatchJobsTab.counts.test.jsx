import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import BatchJobsTab from "./BatchJobsTab";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get, post: vi.fn() },
  endpoints: {
    gateway: { batch: { get: (id) => `/agentcc/gateways/${id}/get-batch/` } },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const COUNTS = { completed: 5, failed: 1, cancelled: 0 };

// The window of a job that the gateway answers with these fields.
async function open(fields) {
  window.history.replaceState(
    {},
    "",
    "/dashboard/gateway/settings?tab=batch-jobs&batch_id=job-1",
  );
  const result = { batch_id: "job-1", status: "processing", total: 8 };
  get.mockResolvedValue({
    data: { status: true, result: { ...result, ...fields } },
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <BatchJobsTab gatewayId="gateway-1" config={{ batch: {} }} />
    </QueryClientProvider>,
  );
  const dialog = within(
    await screen.findByRole("dialog", { name: /Batch details/ }),
  );
  await dialog.findByText("Total");
  return dialog;
}

const metric = (dialog, label) =>
  dialog.getByText(label, { selector: "dt" }).parentElement;

beforeEach(() => {
  get.mockReset();
});
afterEach(cleanup);

it("a running job says how many of its requests have ended", async () => {
  const dialog = await open({ counts: COUNTS });
  expect(metric(dialog, "Completed")).toHaveTextContent("5");
  expect(metric(dialog, "Failed")).toHaveTextContent("1");
  expect(dialog.getByRole("progressbar")).toHaveAttribute(
    "aria-valuenow",
    "75",
  );
});

it("an older gateway says nothing before the end, and the page does not guess", async () => {
  const dialog = await open({});
  expect(metric(dialog, "Completed")).toHaveTextContent("Not reported");
  expect(metric(dialog, "Failed")).toHaveTextContent("Not reported");
  expect(dialog.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
});

it("an ended job is read from its summary", async () => {
  const dialog = await open({
    status: "completed",
    counts: COUNTS,
    summary: { completed: 7, failed: 1, cancelled: 0 },
    results: [],
  });
  expect(metric(dialog, "Completed")).toHaveTextContent("7");
  expect(dialog.queryByRole("progressbar")).toBeNull();
});
