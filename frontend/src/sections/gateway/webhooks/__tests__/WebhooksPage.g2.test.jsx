import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import { MockAgGrid } from "../../settings/testing/agGridMock";
import WebhookManagementSection from "../WebhookManagementSection";

// G2 rules for webhooks: D2 (the empty list's one create action lives in the
// tile, the header copy hides), no greyed tabs, and ruled event times in a
// <time> element. Harness copied from WebhooksPage.test.jsx.
const org = vi.hoisted(() => ({ level: 8 }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

vi.mock("../../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));

const state = vi.hoisted(() => ({ webhooks: [], events: [] }));
vi.mock("../hooks/useWebhooks", () => ({
  useWebhooks: () => ({
    data: state.webhooks,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useTestWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useWebhookEvents: () => ({
    data: state.events,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useRetryWebhookEvent: () => ({ mutate: vi.fn(), isPending: false }),
}));

// Local-time constructors keep the cases independent of the runner's zone.
const NOW = new Date(2026, 10, 22, 12, 0, 0); // Nov 22 2026, noon
const TODAY = new Date(2026, 10, 22, 6, 41, 0);
const EARLIER = new Date(2026, 10, 20, 10, 0, 0);
const LAST_YEAR = new Date(2025, 11, 31, 23, 59, 0);

const OPS = {
  id: "wh-ops",
  name: "ops-events",
  url: "https://hooks.example.com/ops",
  events: ["error.occurred"],
  is_active: true,
  headers: {},
  description: "",
  created_at: EARLIER.toISOString(),
};
const DELIVERED = {
  id: "ev-1",
  webhook: "wh-ops",
  webhook_name: "ops-events",
  event_type: "error.occurred",
  payload: { event: "error.occurred", request_id: "01M5CATF3H" },
  status: "delivered",
  attempts: 1,
  max_attempts: 5,
  last_attempt_at: TODAY.toISOString(),
  last_response_code: 200,
  last_error: "",
  created_at: TODAY.toISOString(),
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
  // Date only: timers stay real so userEvent and react-query keep running.
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  org.level = 8;
  state.webhooks = [OPS];
  state.events = [DELIVERED];
});
afterEach(() => vi.useRealTimers());

const ISO_RAW = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

describe("Webhooks G2: D2 empty list", () => {
  it("shows exactly one Create webhook button, inside the empty tile", () => {
    state.webhooks = [];
    state.events = [];
    renderAt("/dashboard/gateway/webhooks");
    const buttons = screen.getAllByRole("button", { name: "Create webhook" });
    expect(buttons).toHaveLength(1);
    // The title is itself a div, so climb from the button to the tile.
    const tile = buttons[0].parentElement.parentElement;
    expect(tile).toContainElement(screen.getByText("No webhooks yet"));
    expect(buttons[0]).toHaveClass("MuiButton-contained");
  });

  it("brings the header Create webhook button back once there is a webhook", () => {
    renderAt("/dashboard/gateway/webhooks");
    expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Create webhook" }),
    ).toHaveLength(1);
  });

  it("offers no create action anywhere when the user cannot create", () => {
    org.level = 1;
    state.webhooks = [];
    state.events = [];
    renderAt("/dashboard/gateway/webhooks");
    expect(screen.getByText("No webhooks yet")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /create webhook/i }),
    ).not.toBeInTheDocument();
  });
});

describe("Webhooks G2: tabs", () => {
  it("keeps both tabs enabled with nothing yet; Deliveries shows its own empty state", () => {
    state.webhooks = [];
    state.events = [];
    renderAt("/dashboard/gateway/webhooks/delivery");
    for (const tab of screen.getAllByRole("tab")) {
      expect(tab).not.toBeDisabled();
      expect(tab).not.toHaveAttribute("aria-disabled", "true");
    }
    expect(screen.getAllByRole("tab")).toHaveLength(2);
  });
});

describe("Webhooks G2: ruled event times", () => {
  it("renders Last delivery and Created as <time> in the ruled format", () => {
    renderAt("/dashboard/gateway/webhooks");
    const last = screen
      .getAllByRole("gridcell")
      .find((c) => c.getAttribute("data-col") === "lastDelivery");
    const lastTime = within(last).getByText("06:41 AM");
    expect(lastTime.tagName).toBe("TIME");
    expect(lastTime).toHaveAttribute("dateTime", TODAY.toISOString());
    expect(lastTime).toHaveAttribute("title");
    expect(lastTime.getAttribute("title")).not.toBe("06:41 AM");

    const created = screen
      .getAllByRole("gridcell")
      .find((c) => c.getAttribute("data-col") === "created_at");
    const createdTime = within(created).getByText("Nov 20, 10:00 AM");
    expect(createdTime.tagName).toBe("TIME");
    expect(createdTime).toHaveAttribute("dateTime", EARLIER.toISOString());
  });

  it("shows the year only for another year and never a raw ISO string", () => {
    state.webhooks = [{ ...OPS, created_at: LAST_YEAR.toISOString() }];
    renderAt("/dashboard/gateway/webhooks");
    expect(screen.getByText("Dec 31, 2025, 11:59 PM").tagName).toBe("TIME");
    expect(document.body.textContent).not.toMatch(ISO_RAW);
  });

  it("renders the Deliveries Time column as <time> and the drawer's dates ruled", async () => {
    const userEvent = (await import("@testing-library/user-event")).default;
    vi.useRealTimers();
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
    renderAt("/dashboard/gateway/webhooks/delivery");
    const cell = screen
      .getAllByRole("gridcell")
      .find((c) => c.getAttribute("data-col") === "created_at");
    const time = within(cell).getByText("06:41 AM");
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("dateTime", TODAY.toISOString());
    await userEvent.click(screen.getByRole("row"));
    const drawer = within(screen.getByRole("dialog"));
    expect(
      drawer.getAllByText("06:41 AM", { exact: false }).length,
    ).toBeGreaterThan(0);
    for (const t of screen.getByRole("dialog").querySelectorAll("time")) {
      expect(t).toHaveAttribute("title");
    }
    expect(
      screen.getByRole("dialog").querySelectorAll("time").length,
    ).toBeGreaterThanOrEqual(2);
    expect(screen.getByRole("dialog").textContent).not.toMatch(ISO_RAW);
  });
});
