import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import WebhookManagementSection from "../WebhookManagementSection";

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
  http.get.mockReset();
  state.webhooks = [OPS];
  state.webhooksLoading = false;
  state.webhooksError = null;
  state.refetch = vi.fn();
  state.events = [];
  state.eventsCalls = [];
  state.create = vi.fn();
  state.update = vi.fn();
  state.test = vi.fn();
  state.retry = vi.fn();
});

const DELIVERY = {
  id: "ev-1",
  webhook: "wh-ops",
  event_type: "request.completed",
  status: "delivered",
  created_at: "2026-10-21T06:41:00Z",
  last_attempt_at: "2026-10-22T06:41:00Z",
};

describe("Webhooks round 5 group 2", () => {
  it("error tile says Try again and the header hides Create webhook", () => {
    state.webhooksError = new Error("Network Error");
    renderAt("/dashboard/gateway/webhooks");
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Create webhook" }),
    ).not.toBeInTheDocument();
  });

  it("names the tab Webhooks, not Endpoints", () => {
    renderAt("/dashboard/gateway/webhooks");
    expect(
      screen.getByRole("tab", { name: "Webhooks (1)" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: /Endpoints/ }),
    ).not.toBeInTheDocument();
  });

  it("card meta shows event labels, not slugs, and the delivery time in a <time>", () => {
    phone(true);
    state.events = [DELIVERY];
    renderAt("/dashboard/gateway/webhooks");
    const card = screen.getByTestId("stacked-row-card");
    expect(card).toHaveTextContent("Error occurred, Guardrail triggered");
    expect(card.textContent).not.toMatch(/error\.occurred/);
    // The address is on the card, inside a session replay block.
    expect(
      screen
        .getByText(/^https:\/\/hooks\.example\.com\//)
        .closest("[data-sentry-block].ph-no-capture"),
    ).not.toBeNull();
    const time = card.querySelector("time");
    expect(time).not.toBeNull();
    expect(time).toHaveAttribute("title");
  });

  it("opens the card menu from its trigger, not from the whole card", async () => {
    phone(true);
    const seen = new Set();
    const original = Element.prototype.getBoundingClientRect;
    Element.prototype.getBoundingClientRect = function () {
      seen.add(this);
      return original.call(this);
    };
    try {
      renderAt("/dashboard/gateway/webhooks");
      const card = screen.getByTestId("stacked-row-card");
      const trigger = screen.getByRole("button", {
        name: "Actions for ops-events",
      });
      await userEvent.click(trigger);
      await screen.findByRole("menuitem", { name: "Edit" });
      expect(seen.has(trigger)).toBe(true);
      expect(seen.has(card)).toBe(false);
    } finally {
      Element.prototype.getBoundingClientRect = original;
    }
  });

  it("row icon buttons use the DS small size", () => {
    phone(false);
    grids.renderActions = true;
    try {
      renderAt("/dashboard/gateway/webhooks");
      for (const name of [
        "Deliveries of ops-events",
        "Edit ops-events",
        "Delete ops-events",
      ]) {
        expect(screen.getByRole("button", { name })).toHaveClass(
          "MuiIconButton-sizeSmall",
        );
      }
    } finally {
      grids.renderActions = false;
    }
  });

  it("sorts Last delivery by the time the cell shows", () => {
    phone(false);
    renderAt("/dashboard/gateway/webhooks");
    const col = grids.list
      .at(-1)
      .columnDefs.find((c) => c.field === "lastDelivery");
    const early = {
      created_at: "2026-10-01T00:00:00Z",
      last_attempt_at: "2026-10-30T00:00:00Z",
    };
    const late = { created_at: "2026-10-10T00:00:00Z" };
    expect(col.comparator(early, late)).toBeGreaterThan(0);
  });

  it("the Events column chips show labels", () => {
    phone(false);
    renderAt("/dashboard/gateway/webhooks");
    const col = grids.list.at(-1).columnDefs.find((c) => c.field === "events");
    const Cell = col.cellRenderer;
    render(<Cell value={["error.occurred"]} column={null} />);
    expect(screen.getByText("Error occurred")).toBeInTheDocument();
    expect(screen.queryByText("error.occurred")).not.toBeInTheDocument();
  });
});
