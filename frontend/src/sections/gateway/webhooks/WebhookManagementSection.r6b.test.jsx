import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import WebhookManagementSection from "./WebhookManagementSection";

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));
// These cases act as an Admin: declaring, editing, deleting and test-sending
// are Owner or Admin writes (useGatewayAdmin); ownerOrAdminWrites.test.jsx
// covers the other roles.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const grids = vi.hoisted(() => ({ list: [], renderActions: false }));
/* eslint-disable react/prop-types -- AG Grid test double */
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grids.list.push(props);
    const Actions = props.columnDefs.find(
      (col) => col.colId === "actions",
    )?.cellRenderer;
    return (
      <div data-testid="ag-grid">
        {grids.renderActions &&
          Actions &&
          props.rowData?.map((row) => (
            <Actions key={row.id} data={row} context={props.context} />
          ))}
      </div>
    );
  }),
}));
/* eslint-enable react/prop-types */

const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  // These exports are rebound when SnackbarProvider mounts; look them up at
  // call time so the toast-dismissal assertion exercises a real snackbar.
  enqueueSnackbar.mockImplementation((...args) =>
    actual.enqueueSnackbar(...args),
  );
  return {
    ...actual,
    enqueueSnackbar,
    closeSnackbar: (...args) => actual.closeSnackbar(...args),
  };
});

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...http } };
});

const state = vi.hoisted(() => ({
  webhooks: [],
  webhooksLoading: false,
  webhooksError: null,
  refetch: null,
  events: [],
  eventsError: null,
  eventsCalls: [],
  create: null,
  update: null,
  test: null,
  retry: null,
}));

const { guardrailsRead } = vi.hoisted(() => ({
  guardrailsRead: vi.fn(() => false),
}));
vi.mock("../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: guardrailsRead,
}));

vi.mock("./hooks/useWebhooks", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    useWebhooks: () => ({
      data: state.webhooksLoading ? undefined : state.webhooks,
      isLoading: state.webhooksLoading,
      error: state.webhooksError,
      refetch: state.refetch,
    }),
    useCreateWebhook: (options) =>
      state.realSaveHooks
        ? actual.useCreateWebhook(options)
        : { mutate: state.create, isPending: false },
    useUpdateWebhook: (options) =>
      state.realSaveHooks
        ? actual.useUpdateWebhook(options)
        : { mutate: state.update, isPending: false },
    useDeleteWebhook: () => ({ mutate: vi.fn(), isPending: false }),
    useTestWebhook: () =>
      state.realDeliveryHooks
        ? actual.useTestWebhook()
        : { mutate: state.test, isPending: false },
    useWebhookEvents: (params) => {
      if (state.realDeliveryHooks) return actual.useWebhookEvents(params);
      state.eventsCalls.push(params);
      const rows = params?.webhook_id
        ? state.events.filter((event) => event.webhook === params.webhook_id)
        : state.events;
      return {
        data: state.eventsError ? undefined : rows,
        isLoading: false,
        error: state.eventsError,
        refetch: vi.fn(),
      };
    },
    useRetryWebhookEvent: () => ({ mutate: state.retry, isPending: false }),
  };
});

const OPS = {
  id: "wh-ops",
  name: "ops-events",
  url: "https://hooks.example.com/ops/a-long-path/that/wraps/onto/more/than/one/line",
  events: ["error.occurred", "guardrail.triggered", "budget.exceeded"],
  is_active: true,
  headers: {},
  created_at: "2026-10-20T09:26:39Z",
};

function renderAt(path) {
  window.history.pushState({}, "", path);
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <SnackbarProvider>
        <HelmetProvider>
          <Routes>
            <Route
              path="/dashboard/gateway/webhooks"
              element={<WebhookManagementSection />}
            />
            <Route
              path="/dashboard/gateway/webhooks/:tab"
              element={<WebhookManagementSection />}
            />
          </Routes>
        </HelmetProvider>
      </SnackbarProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  grids.list = [];
  http.get.mockReset();
  state.webhooks = [OPS];
  state.webhooksLoading = false;
  state.webhooksError = null;
  state.refetch = vi.fn();
  state.events = [];
  state.eventsError = null;
  state.eventsCalls = [];
  state.create = vi.fn();
  state.update = vi.fn();
  state.test = vi.fn((_id, cb) =>
    cb.onSuccess({ status_code: 200, success: true }),
  );
  state.retry = vi.fn();
});

const DELIVERY = {
  id: "ev-1",
  webhook: "wh-ops",
  event_type: "error.occurred",
  status: "delivered",
  attempts: 1,
  response_status: 200,
  created_at: "2026-11-20T10:00:00Z",
};

const headerCreate = () =>
  screen.queryAllByRole("button", { name: "Create webhook" });
const lastGrid = () => grids.list[grids.list.length - 1];

describe("Webhooks (r6b)", () => {
  it("keeps Create webhook in the header when deliveries fail to load but the webhooks loaded", async () => {
    state.eventsError = new Error("Deliveries are down");
    renderAt("/dashboard/gateway/webhooks/delivery");
    expect(
      await screen.findByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(headerCreate()).toHaveLength(1);
  });

  it("offers Send a test in the tile and keeps Create webhook in the header while a webhook has no deliveries", async () => {
    renderAt("/dashboard/gateway/webhooks/delivery");
    expect(
      await screen.findByRole("button", { name: "Send a test" }),
    ).toBeInTheDocument();
    expect(headerCreate()).toHaveLength(1);
  });

  it("leads the empty Deliveries tab with Create webhook when there are no webhooks", async () => {
    state.webhooks = [];
    renderAt("/dashboard/gateway/webhooks/delivery");
    expect(await screen.findByText("No deliveries yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Send a test" })).toBeNull();
    // One Create webhook, in the tile: the header holds back its duplicate.
    expect(headerCreate()).toHaveLength(1);
    // No filters over nothing.
    expect(screen.queryByLabelText("Status")).toBeNull();
    await userEvent.click(headerCreate()[0]);
    expect(
      await screen.findByRole("dialog", { name: "Create webhook" }),
    ).toBeInTheDocument();
    expect(window.location.pathname).toBe(
      "/dashboard/gateway/webhooks/delivery",
    );
  });

  it("keeps Create webhook in the header when deliveries are listed", () => {
    state.events = [DELIVERY];
    renderAt("/dashboard/gateway/webhooks/delivery");
    expect(headerCreate()).toHaveLength(1);
  });

  it("keeps Create webhook in the header on the Webhooks tab", () => {
    renderAt("/dashboard/gateway/webhooks");
    expect(headerCreate()).toHaveLength(1);
  });

  it.each(["Guardrail triggered", "guardrail trig", "Budget exceeded"])(
    "finds a webhook by the event name shown on screen (%s)",
    async (query) => {
      renderAt("/dashboard/gateway/webhooks");
      await userEvent.type(
        screen.getByPlaceholderText("Search name, URL or event"),
        query,
      );
      expect(screen.queryByText("No results found")).toBeNull();
      expect(lastGrid().rowData.map((row) => row.id)).toEqual(["wh-ops"]);
    },
  );

  it("still finds a webhook by its event's slug, and not by an unrelated event", async () => {
    renderAt("/dashboard/gateway/webhooks");
    const search = screen.getByPlaceholderText("Search name, URL or event");
    await userEvent.type(search, "guardrail.triggered");
    expect(screen.queryByText("No results found")).toBeNull();
    expect(lastGrid().rowData.map((row) => row.id)).toEqual(["wh-ops"]);
    await userEvent.clear(search);
    await userEvent.type(search, "Request completed");
    expect(screen.getByText("No results found")).toBeInTheDocument();
  });
});
