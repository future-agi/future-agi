import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { render, screen } from "src/utils/test-utils";

import EmailAlertsCard from "./EmailAlertsCard";
import ConfigHistoryDrawer from "./ConfigHistoryDrawer";
import GeneralTab from "./GeneralTab";
import OrgConfigSection from "./OrgConfigSection";

// G2b: every event time on Settings is absolute, in a <time> with the full
// timestamp as its title; nothing reads "ago" or "just now".
const grid = vi.hoisted(() => ({ props: null }));
const history = vi.hoisted(() => ({ data: [] }));
const orgConfig = vi.hoisted(() => ({ data: null }));

vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function MockGrid() {
      return <div data-testid="ag-grid" />;
    }),
  };
});
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8, currentOrganizationId: "org-1" }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Owner" },
    role: "Owner",
  }),
}));
vi.mock("../components/frame", async () => {
  const actual = await vi.importActual("../components/frame");
  return {
    ...actual,
    GatewayGrid: (props) => {
      grid.props = props;
      return <div data-testid="gateway-grid" />;
    },
  };
});
vi.mock("./EmailAlertDialog", () => ({ default: () => null }));
vi.mock("./hooks/useEmailAlerts", () => ({
  useEmailAlerts: () => ({
    data: [{ id: "a1", name: "Errors", recipients: [], events: [] }],
    isLoading: false,
  }),
  useUpdateEmailAlert: () => ({ mutate: vi.fn() }),
  useDeleteEmailAlert: () => ({ mutate: vi.fn() }),
  useTestEmailAlert: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfigHistory: () => ({ data: history.data, isLoading: false }),
  useActivateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
  useOrgConfig: () => ({ data: orgConfig.data, isLoading: false, error: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({ data: { providers: [] } }),
  useGatewayConfig: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1" }),
}));
vi.mock("./OrgConfigEditor", () => ({ default: () => null }));

const NOW = new Date(2026, 10, 24, 12, 0, 0);
const AT = new Date(2026, 10, 20, 10, 0, 12);
const TEXT = "Nov 20, 10:00 AM";
const TITLE = /Nov 20, 2026, 10:00:12 AM/;
const LATER = new Date(2026, 10, 24, 6, 41, 9);

const client = new QueryClient();
const renderWithQuery = (ui) =>
  render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
const times = (root) => [...root.querySelectorAll("time")];
const ruled = (t, text = TEXT, title = TITLE) => {
  expect(t).toBeTruthy();
  expect(t).toHaveTextContent(text);
  expect(t.getAttribute("title")).toMatch(title);
  expect(t.getAttribute("datetime")).toMatch(/^\d{4}-\d{2}-\d{2}T/);
};
const noRelative = (root) =>
  expect(root.textContent).not.toMatch(/\bago\b|just now/i);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

describe("Settings event times (G2b)", () => {
  it("EmailAlertsCard: Last sent and Last delivery failed use <time>", () => {
    renderWithQuery(<EmailAlertsCard />);
    const Name = grid.props.columnDefs.find(
      (c) => c.headerName === "Name",
    ).cellRenderer;
    const { container } = render(
      <Name
        data={{
          name: "Errors",
          last_triggered_at: AT.toISOString(),
          last_error: "SMTP 535",
          last_error_at: LATER.toISOString(),
        }}
      />,
    );
    const [sent, failed] = times(container);
    ruled(sent);
    ruled(failed, "06:41 AM", /Nov 24, 2026, 06:41:09 AM/);
    expect(container).toHaveTextContent(/Last sent/);
    expect(container).toHaveTextContent(/Last delivery failed .*: SMTP 535/);
    noRelative(container);
  });

  it("ConfigHistoryDrawer: a version's created_at is a <time>", () => {
    history.data = [
      {
        id: "cfg-1",
        version: 3,
        is_active: false,
        created_at: AT.toISOString(),
        change_description: "x",
        guardrails: {},
        routing: {},
        cache: {},
      },
    ];
    renderWithQuery(<ConfigHistoryDrawer open onClose={vi.fn()} />);
    ruled(times(document.body)[0]);
    noRelative(document.body);
  });

  it("GeneralTab: Last health check is a <time> with its outcome", () => {
    render(
      <HelmetProvider>
        <GeneralTab
          gateway={{
            name: "gw",
            status: "healthy",
            baseUrl: "https://x.test/v1",
          }}
          config={{
            last_health_check: AT.toISOString(),
            last_health_check_status: "healthy",
          }}
          health={null}
        />
      </HelmetProvider>,
    );
    const dd = screen.getByText("Last health check", {
      selector: "dt, p",
    }).nextElementSibling;
    ruled(dd.querySelector("time"));
    expect(dd).toHaveTextContent(`${TEXT} (healthy)`);
  });

  it("GeneralTab: the health line's 'checked at' is a <time>", () => {
    render(
      <HelmetProvider>
        <GeneralTab
          gateway={{
            name: "gw",
            status: "healthy",
            baseUrl: "https://x.test/v1",
          }}
          config={{}}
          health={{ ok: true, at: LATER, result: { status: "healthy" } }}
        />
      </HelmetProvider>,
    );
    const line = screen.getByText(/Gateway answered/);
    ruled(line.querySelector("time"), "06:41 AM", /Nov 24, 2026, 06:41:09 AM/);
    expect(line).toHaveTextContent(/checked at 06:41 AM/);
  });

  it("OrgConfigSection: Last updated is a <time>", () => {
    orgConfig.data = { created_at: AT.toISOString(), version: 2 };
    renderWithQuery(<OrgConfigSection />);
    const para = screen.getByText(/Last updated:/);
    ruled(para.querySelector("time"));
    noRelative(para);
  });
});
