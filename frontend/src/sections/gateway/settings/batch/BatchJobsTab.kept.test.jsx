import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import BatchJobsTab from "./BatchJobsTab";
import { formatKeptFor } from "../gatewayReport";
import { formatEventTime } from "../../utils/eventTime";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));

// The real status hook and query cache, with only the HTTP call mocked.
vi.mock("src/utils/axios", () => ({
  default: { get, post: vi.fn() },
  endpoints: {
    gateway: {
      batch: {
        get: (id) => `/agentcc/gateways/${id}/get-batch/`,
        submit: (id) => `/agentcc/gateways/${id}/submit-batch/`,
        cancel: (id) => `/agentcc/gateways/${id}/cancel-batch/`,
      },
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const UNTIL = "2030-05-06T07:08:00Z";

function mount(batch, config = {}) {
  window.history.replaceState(
    {},
    "",
    `/dashboard/gateway/settings?tab=batch-jobs${batch ? "&batch_id=job-1" : ""}`,
  );
  get.mockResolvedValue({ data: { status: true, result: batch } });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <BatchJobsTab gatewayId="gateway-1" config={{ batch: config }} />
    </QueryClientProvider>,
  );
}

const ended = (fields) => ({
  batch_id: "job-1",
  status: "completed",
  total: 2,
  summary: {
    completed: 1,
    failed: 0,
    cancelled: 0,
    total_cost: 0,
    total_input_tokens: 0,
    total_output_tokens: 0,
  },
  results: [],
  ...fields,
});

// The dialog's name holds the status too.
const details = () => screen.findByRole("dialog", { name: /Batch details/ });

beforeEach(() => get.mockReset());
afterEach(cleanup);

describe("Batch jobs: how long results are kept", () => {
  it("says until when the results of an ended batch can be read", async () => {
    mount(ended({ expires_at: UNTIL }));
    const dialog = await details();
    const line = await within(dialog).findByText(/^Results can be read until/);
    expect(line).toHaveTextContent(
      `Results can be read until ${formatEventTime(UNTIL)}.`,
    );
    expect(within(line).getByText(formatEventTime(UNTIL))).toHaveAttribute(
      "datetime",
      new Date(UNTIL).toISOString(),
    );
  });

  it.each([
    ["an ended batch without an end time", ended({})],
    ["a running batch", ended({ status: "processing", expires_at: UNTIL })],
  ])("says nothing about it for %s", async (_, batch) => {
    mount(batch);
    await within(await details()).findByText("Total");
    expect(screen.queryByText(/Results can be read until/)).toBeNull();
  });

  it.each([
    ["memory", "In this gateway node's memory: a restart loses its batches"],
    ["disk", "On this gateway's disk: finished batches survive a restart"],
    ["redis", "In Redis: finished batches survive a restart of the gateway"],
    ["elsewhere", "elsewhere"],
    [undefined, "Not reported"],
  ])("names the storage %s in words", (storage, words) => {
    mount(null, { storage, result_retention_s: 3600, max_body_bytes: 1024 });
    expect(screen.getByText(words)).toBeInTheDocument();
    expect(
      screen.getByText("At least 1 hour after a batch ends"),
    ).toBeInTheDocument();
  });

  it("does not guess a time that an older gateway does not report", () => {
    mount(null, { storage: "memory", max_body_bytes: 1024 });
    expect(screen.queryByText(/after a batch ends/)).toBeNull();
    expect(screen.getByText("Not reported")).toBeInTheDocument();
  });

  it.each([
    [60, "1 minute"],
    [3600, "1 hour"],
    [5400, "90 minutes"],
    [86400, "24 hours"],
    [604800, "7 days"],
    [90, "90 seconds"],
    [0, "Not reported"],
    ["3600", "Not reported"],
  ])("reads %s seconds as %s", (seconds, words) => {
    expect(formatKeptFor(seconds)).toBe(words);
  });
});

describe("Batch jobs: why a batch ended early", () => {
  it("explains a batch whose gateway stopped", async () => {
    mount(ended({ status: "failed", error_code: "owner_lost" }));
    const alert = await within(await details()).findByRole("alert");
    expect(alert).toHaveTextContent(
      "Batch failed. The gateway stopped while this batch ran. A request without a result may still have run.",
    );
  });

  it("says that every request failed, when that is the reason", async () => {
    mount(
      ended({
        status: "failed",
        summary: { completed: 0, failed: 2, cancelled: 0 },
        results: [0, 1].map((index) => ({
          index,
          status: "error",
          error: "Provider not reached",
        })),
      }),
    );
    const alert = await within(await details()).findByRole("alert");
    expect(alert).toHaveTextContent(
      "Batch failed. Every request in it failed. The results below say why.",
    );
  });

  it.each([
    ["delegation_member_removed", /no longer a member of the organization/],
    ["delegation_grant_revoked", /was withdrawn/],
    ["delegation_expired", /expired/],
    ["delegation_snapshot_stale", /could not confirm the access/],
    ["something_new", 'The gateway gave the reason "something_new".'],
  ])("says why the gateway cancelled a batch: %s", async (code, words) => {
    mount(ended({ status: "cancelled", error_code: code }));
    const dialog = await details();
    expect(await within(dialog).findByText(words)).toBeInTheDocument();
    // The end is final: reading it again changes nothing.
    expect(
      within(dialog).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });

  it("shows no reason for a batch that a person cancelled", async () => {
    mount(ended({ status: "cancelled" }));
    const dialog = await details();
    await within(dialog).findByText("Total");
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });
});
