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

function phone(narrow) {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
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

describe("Webhooks below 640px (G-4 stacked cards)", () => {
  it("renders one stacked card per webhook and no grid", () => {
    phone(true);
    renderAt("/dashboard/gateway/webhooks");
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText("ops-events")).toBeVisible();
    expect(within(cards[0]).getByText("Active")).toBeVisible();
    expect(within(cards[1]).getByText("Paused")).toBeVisible();
    expect(
      within(cards[0]).getByRole("button", { name: "Actions for ops-events" }),
    ).toBeVisible();
  });

  it("offers the row actions from the card menu", async () => {
    phone(true);
    renderAt("/dashboard/gateway/webhooks");
    await userEvent.click(
      screen.getByRole("button", { name: "Actions for ops-events" }),
    );
    for (const name of ["Send test", "Deliveries", "Edit", "Delete"]) {
      expect(await screen.findByRole("menuitem", { name })).toBeVisible();
    }
  });

  it("opens the deliveries of a webhook when its card is clicked", async () => {
    phone(true);
    renderAt("/dashboard/gateway/webhooks");
    await userEvent.click(screen.getByText("paused-sink"));
    await waitFor(() =>
      expect(window.location.pathname).toBe(
        "/dashboard/gateway/webhooks/delivery",
      ),
    );
    expect(window.location.search).toContain("webhook=wh-two");
  });

  it("keeps the grid at 640px and up", () => {
    phone(false);
    renderAt("/dashboard/gateway/webhooks");
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).not.toBeInTheDocument();
  });

  it("opens the card menu right under its trigger, not under the whole card", async () => {
    phone(true);
    renderAt("/dashboard/gateway/webhooks");
    const rect = (top, bottom) => ({
      top,
      bottom,
      left: 297,
      right: 370,
      width: 73,
      height: bottom - top,
      x: 297,
      y: top,
      toJSON: () => ({}),
    });
    const spy = vi
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockImplementation(function measure() {
        if (this.getAttribute?.("aria-label") === "Actions for ops-events")
          return rect(288, 320);
        if (this.getAttribute?.("data-testid") === "stacked-row-card")
          return rect(276, 411);
        return rect(0, 0);
      });
    try {
      await userEvent.click(
        screen.getByRole("button", { name: "Actions for ops-events" }),
      );
      const menu = await screen.findByRole("menu");
      const paper = menu.closest(".MuiPaper-root");
      expect(paper.style.top).toBe("320px");
    } finally {
      spy.mockRestore();
    }
  });
});
