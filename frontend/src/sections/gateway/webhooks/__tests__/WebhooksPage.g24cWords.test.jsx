import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import WebhookManagementSection from "../WebhookManagementSection";

vi.mock("../../context/useGatewayContext", () => ({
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
  eventsCalls: [],
  create: null,
  update: null,
  test: null,
  retry: null,
}));

const { guardrailsRead } = vi.hoisted(() => ({
  guardrailsRead: vi.fn(() => false),
}));
vi.mock("../../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: guardrailsRead,
}));

vi.mock("../hooks/useWebhooks", async (importOriginal) => {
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
      return { data: rows, isLoading: false, error: null, refetch: vi.fn() };
    },
    useRetryWebhookEvent: () => ({ mutate: state.retry, isPending: false }),
  };
});

const OPS = {
  id: "wh-ops",
  name: "ops-events",
  url: "https://hooks.example.com/ops",
  events: ["error.occurred", "guardrail.triggered", "budget.exceeded"],
  is_active: true,
  headers: {},
  description: "Errors, guardrail blocks and budget events to the ops sink",
  created_at: "2026-10-20T09:26:39Z",
};

const DELIVERED = {
  id: "ev-1",
  webhook: "wh-ops",
  webhook_name: "ops-events",
  event_type: "error.occurred",
  payload: {
    event: "error.occurred",
    request_id: "01M5CATF3H",
    model: "gpt-4o",
  },
  status: "delivered",
  attempts: 1,
  max_attempts: 5,
  last_attempt_at: "2026-10-20T09:38:31Z",
  last_response_code: 200,
  last_error: "",
  created_at: "2026-10-20T09:38:31Z",
};

function renderAt(path, client = new QueryClient()) {
  window.history.pushState({}, "", path);
  return render(
    <QueryClientProvider client={client}>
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
  grids.renderActions = false;
  state.realDeliveryHooks = false;
  state.realSaveHooks = false;
  http.get.mockReset();
  state.webhooks = [
    OPS,
    { ...OPS, id: "wh-two", name: "paused-sink", is_active: false },
  ];
  state.webhooksLoading = false;
  state.webhooksError = null;
  state.refetch = vi.fn();
  state.events = [DELIVERED];
  state.eventsCalls = [];
  state.create = vi.fn();
  state.update = vi.fn();
  state.test = vi.fn();
  state.retry = vi.fn();
});

describe("Webhooks g24c words", () => {
  it("D4: delete confirm reads 'Delete webhook?', one sentence, Cancel, red 'Delete webhook', X", async () => {
    grids.renderActions = true;
    renderAt("/dashboard/gateway/webhooks");
    await userEvent.click(
      screen.getAllByRole("button", { name: "Delete ops-events" })[0],
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Delete webhook?")).toBeVisible();
    const message = dialog.querySelector(".MuiDialogContent-root");
    const sentences = message.textContent
      .split(/(?<=[.!?])\s+/)
      .filter(Boolean);
    expect(sentences).toHaveLength(1);
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeVisible();
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toBeVisible();
    expect(
      within(dialog).getByRole("button", { name: "Delete webhook" }),
    ).toBeVisible();
  });

  it("clears the latest test panel when switching to Deliveries", async () => {
    grids.renderActions = true;
    state.test = vi.fn((_id, callbacks) =>
      callbacks.onSuccess({ status_code: 200, success: true }),
    );
    renderAt("/dashboard/gateway/webhooks");
    await userEvent.click(
      screen.getAllByRole("button", { name: "Send test to ops-events" })[0],
    );
    expect(
      await screen.findByRole("status", { name: "Latest webhook test" }),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("tab", { name: "Deliveries" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("status", { name: "Latest webhook test" }),
      ).toBeNull(),
    );
  });

  it("create dialog: X closes, and a disabled Create says why", async () => {
    renderAt("/dashboard/gateway/webhooks");
    await userEvent.click(
      screen.getByRole("button", { name: "Create webhook" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("button", { name: "Create" }),
    ).toBeDisabled();
    expect(within(dialog).getByText("Enter a name to continue")).toBeVisible();
    expect(
      within(dialog).getByText("Letters, digits, _ and -, like prod-alerts"),
    ).toBeVisible();
    await userEvent.type(within(dialog).getByLabelText(/^Name/), "prod-alerts");
    expect(within(dialog).getByText("Enter a URL to continue")).toBeVisible();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Close" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});
