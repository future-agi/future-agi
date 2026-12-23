import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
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

const SUPPORT = {
  ...OPS,
  id: "wh-support",
  name: "support-alerts",
  url: "https://hooks.example.com/support",
};

describe("Webhooks (r9): Send a test from the empty Deliveries tile", () => {
  it("opens the test dialog with focus inside it, and sends the test from there", async () => {
    renderAt("/dashboard/gateway/webhooks/delivery");
    await userEvent.click(
      await screen.findByRole("button", { name: "Send a test" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Send a test" });
    expect(dialog).toContainElement(document.activeElement);
    // The tab stays on Deliveries: the test's delivery lands here.
    expect(window.location.pathname).toBe(
      "/dashboard/gateway/webhooks/delivery",
    );
    expect(within(dialog).getByText("ops-events")).toBeInTheDocument();
    expect(state.test).not.toHaveBeenCalled();

    await userEvent.click(
      within(dialog).getByRole("button", { name: "Send test" }),
    );
    expect(state.test).toHaveBeenCalledWith("wh-ops", expect.any(Object));
  });

  it("lets the person pick another webhook when several exist", async () => {
    state.webhooks = [OPS, SUPPORT];
    renderAt("/dashboard/gateway/webhooks/delivery");
    await userEvent.click(
      await screen.findByRole("button", { name: "Send a test" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Send a test" });
    const picker = within(dialog).getByRole("combobox", { name: /^Webhook/ });
    expect(picker).toHaveFocus();

    await userEvent.click(picker);
    await userEvent.click(
      screen.getByRole("option", { name: "support-alerts" }),
    );
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Send test" }),
    );
    expect(state.test).toHaveBeenCalledWith("wh-support", expect.any(Object));
  });

  it("starts on the first webhook when the deliveries are not filtered", async () => {
    state.webhooks = [OPS, SUPPORT];
    renderAt("/dashboard/gateway/webhooks/delivery");
    await userEvent.click(
      await screen.findByRole("button", { name: "Send a test" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Send a test" });
    expect(
      within(dialog).getByRole("combobox", { name: /^Webhook/ }),
    ).toHaveTextContent("ops-events");
  });

  it("closes with its X without sending", async () => {
    renderAt("/dashboard/gateway/webhooks/delivery");
    await userEvent.click(
      await screen.findByRole("button", { name: "Send a test" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Send a test" });
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Close" }),
    );
    await vi.waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Send a test" })).toBeNull(),
    );
    expect(state.test).not.toHaveBeenCalled();
  });
});
