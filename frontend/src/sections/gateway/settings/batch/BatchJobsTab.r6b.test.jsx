import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import BatchJobsTab from "./BatchJobsTab";

const cards = vi.hoisted(() => ({ on: false }));
vi.mock("../../components/useCardLayout", () => ({
  default: () => cards.on,
}));

const { get, post, writeText, snack, access } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  writeText: vi.fn(),
  snack: vi.fn(),
  access: { orgLevel: 8, currentOrganizationId: "org-1" },
}));

// The real submit and status hooks; only the HTTP, organization and
// notification boundaries are mocked, as in the other batch specs.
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
  useOrganization: () => access,
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => snack(...args),
}));

const BATCH_ID = "batch_3f9c1e7a5b2d4c6e8f0a1b3c5d7e9f21";
const answer = (result) => ({ data: { status: true, result } });
const clients = [];

// Gateway settings mounts Batch jobs only while ?tab=batch-jobs
// (GatewaySettingsSection.jsx): any other tab unmounts it.
const settings = (client, view) => (
  <QueryClientProvider client={client}>
    {view.tab === "batch-jobs" ? (
      <BatchJobsTab gatewayId={view.gatewayId} config={{ batch: {} }} />
    ) : (
      <p>Org config</p>
    )}
  </QueryClientProvider>
);

function mount() {
  window.history.replaceState(
    {},
    "",
    "/dashboard/gateway/settings?tab=batch-jobs",
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  const view = { tab: "batch-jobs", gatewayId: "gateway-1" };
  const rendered = render(settings(client, view));
  const show = (next) => {
    Object.assign(view, next);
    rendered.rerender(settings(client, view));
  };
  return { ...rendered, show };
}

beforeEach(() => {
  get.mockReset().mockResolvedValue(answer({ status: "processing", total: 1 }));
  post.mockReset().mockResolvedValue(answer({ batch_id: BATCH_ID }));
  writeText.mockReset().mockResolvedValue(undefined);
  snack.mockReset();
  access.orgLevel = 8;
  access.currentOrganizationId = "org-1";
  window.sessionStorage.clear();
  cards.on = false;
  vi.stubGlobal(
    "navigator",
    Object.defineProperty(Object.create(navigator), "clipboard", {
      configurable: true,
      value: { writeText },
    }),
  );
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
  window.history.replaceState({}, "", "/");
});

const KEY = `gateway-batch-jobs:${JSON.stringify(["org-1", "gateway-1"])}`;
const seed = (jobs) => window.sessionStorage.setItem(KEY, JSON.stringify(jobs));

describe("Batch jobs header", () => {
  it("gives Submit batch job the 32 px page button size", async () => {
    seed([
      { batch_id: BATCH_ID, submittedAt: "2026-11-20T10:00:00Z", total: 3 },
    ]);
    mount();
    const submit = screen.getByRole("button", { name: "Submit batch job" });
    expect(submit).toHaveClass("MuiButton-sizeMedium");
    expect(submit).not.toHaveClass("MuiButton-sizeSmall");
  });
});

describe("Batch jobs below 640 px", () => {
  it("lists each job as a stacked card, not a table, with no raw id", async () => {
    cards.on = true;
    seed([
      { batch_id: BATCH_ID, submittedAt: "2026-11-20T10:00:00Z", total: 3 },
    ]);
    mount();
    expect(screen.queryByRole("table")).toBeNull();
    const list = screen.getByRole("list", { name: "Batch jobs" });
    const [card] = within(list).getAllByTestId("stacked-row-card");
    expect(card.textContent).toMatch(/Submitted .*/);
    expect(card.textContent).toContain("3 requests");
    expect(card.textContent).not.toContain(BATCH_ID);
    expect(await within(card).findByText("processing")).toBeInTheDocument();
    const time = card.querySelector("time");
    expect(time).not.toBeNull();
    expect(time).toHaveAttribute("title");
  });

  it("keeps the row actions in a 32 px menu next to the status", async () => {
    cards.on = true;
    seed([
      { batch_id: BATCH_ID, submittedAt: "2026-11-20T10:00:00Z", total: 3 },
    ]);
    mount();
    const list = screen.getByRole("list", { name: "Batch jobs" });
    await within(list).findByText("processing");
    fireEvent.click(
      within(list).getByRole("button", { name: "Actions for this batch job" }),
    );
    const menu = await screen.findByRole("menu");
    expect(
      within(menu).getByRole("menuitem", { name: "View details" }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Check status" }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Cancel job" }),
    ).toBeInTheDocument();
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Copy reference" }),
    );
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(BATCH_ID));
  });

  it("opens a job's details from its card", async () => {
    cards.on = true;
    seed([
      { batch_id: BATCH_ID, submittedAt: "2026-11-20T10:00:00Z", total: 3 },
    ]);
    mount();
    const list = screen.getByRole("list", { name: "Batch jobs" });
    fireEvent.click(within(list).getAllByRole("button")[0]);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });
});

describe("a job tracked before submit times were kept", () => {
  it("reads Submitted earlier, not a dash", () => {
    seed([{ batch_id: BATCH_ID, total: 2 }]);
    mount();
    const table = screen.getByRole("table");
    expect(table.textContent).toContain("Submitted earlier");
    expect(table.textContent).not.toContain("Submitted —");
  });
});

describe("cancelling a batch job", () => {
  it("asks once in the title and says the consequence in one sentence", async () => {
    cards.on = true;
    seed([
      { batch_id: BATCH_ID, submittedAt: "2026-11-20T10:00:00Z", total: 3 },
    ]);
    mount();
    const list = screen.getByRole("list", { name: "Batch jobs" });
    await within(list).findByText("processing");
    fireEvent.click(
      within(list).getByRole("button", { name: "Actions for this batch job" }),
    );
    fireEvent.click(
      within(await screen.findByRole("menu")).getByRole("menuitem", {
        name: "Cancel job",
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: "Cancel batch job?",
    });
    const body = within(dialog).getByText(/Queued requests/);
    expect(body.textContent).not.toMatch(/\?/);
    expect(body.textContent.split(/(?<=[.!?])\s+/)).toHaveLength(1);
    expect(
      within(dialog).getByRole("button", { name: "Cancel job" }),
    ).toBeEnabled();
  });
});
