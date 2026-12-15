import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  onlineManager,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import BatchJobsTab from "./BatchJobsTab";

// G2b: a submitted job's time and the "Checked" time are absolute <time>s.
const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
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

const answer = (result) => ({ data: { status: true, result } });
const advance = async (ms) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};
let client;

beforeEach(() => {
  get.mockReset();
  post.mockReset();
  window.history.replaceState(
    {},
    "",
    "/dashboard/gateway/settings?tab=batch-jobs",
  );
});
afterEach(() => {
  cleanup();
  client?.clear();
  onlineManager.setOnline(true);
  vi.useRealTimers();
  window.history.replaceState({}, "", "/");
});

describe("Batch jobs event times (G2b)", () => {
  it("shows Submitted and Checked as ruled <time> elements", async () => {
    vi.useFakeTimers();
    const submittedAt = new Date(2026, 10, 24, 10, 42, 5, 0);
    vi.setSystemTime(submittedAt);
    post.mockResolvedValue(answer({ batch_id: "submitted-here" }));
    get.mockResolvedValue(
      answer({
        status: "processing",
        total: 1,
        summary: { completed: 0, failed: 0 },
      }),
    );
    client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    render(
      <QueryClientProvider client={client}>
        <BatchJobsTab gatewayId="gateway-1" config={{ batch: {} }} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Submit batch job" }));
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    await advance(50);
    await advance(500);
    const table = screen.getByRole("table");
    const stamps = [...table.querySelectorAll("time")];
    expect(stamps.length).toBeGreaterThanOrEqual(2);
    for (const t of stamps) {
      expect(t).toHaveTextContent("10:42 AM");
      expect(t.getAttribute("title")).toMatch(/Nov 24, 2026, 10:42:05 AM/);
    }
    expect(within(table).getByText(/Checked/)).toBeInTheDocument();
    expect(table.textContent).not.toMatch(/\bago\b|just now/i);
  });
});
