import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";

const { get, post, layout, stub } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  layout: { phone: false },
  stub: () => ({ default: () => null }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    gateway: {
      orgConfig: {
        active: "/agentcc/org-configs/active/",
        create: "/agentcc/org-configs/",
      },
      apiKeys: "/agentcc/api-keys/",
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("@iconify/react", () => ({ Icon: () => null, addIcon: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
// The gateway reports that it does not run the Budgets plugin.
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: { org_sections_enforced: ["routing"] } }),
  refreshGatewayConfig: vi.fn(async () => {}),
  asRequestError: (error) => error,
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("../components/useCardLayout", () => ({
  default: () => layout.phone,
  CARD_QUERY: "(max-width:639.95px)",
}));
// The admission panel failed to read its policy and shows its own error.
vi.mock("../budgets/admission/AdmissionCapEditor", () => ({
  default: () => (
    <div data-testid="admission-panel">
      <div role="alert">Couldn&apos;t load the admission policy.</div>
    </div>
  ),
}));
vi.mock("./ProviderConfigTab", stub);
vi.mock("./GuardrailConfigTab", stub);
vi.mock("./RoutingConfigTab", stub);
vi.mock("./CacheConfigTab", stub);
vi.mock("./RateLimitingConfigTab", stub);
vi.mock("./SecurityConfigTab", stub);
vi.mock("./AlertingConfigTab", stub);
vi.mock("./ModelDatabaseConfigTab", stub);
vi.mock("./ModelMapConfigTab", stub);

const CONFIG = {
  organization: "org-a",
  version: 7,
  budgets: {
    enabled: true,
    org_limit: {
      limit: 500,
      period: "monthly",
      action: "block",
      alert_threshold: 80,
      saved_at: "2026-11-24T01:50:12.000Z",
    },
  },
  routing: {},
};

function renderEditor() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <OrgConfigEditor
        open
        onClose={vi.fn()}
        initialConfig={CONFIG}
        defaultTab="budgets"
      />
    </QueryClientProvider>,
  );
}

const precedes = (a, b) =>
  Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

beforeEach(() => {
  vi.clearAllMocks();
  layout.phone = false;
  get.mockResolvedValue({ data: { result: CONFIG } });
  post.mockResolvedValue({ data: { result: {} } });
});

describe("Org config editor, Budgets tab", () => {
  it("shows at most one callout before the budgets switch", () => {
    renderEditor();
    const toggle = screen.getByRole("checkbox", {
      name: "Enable per-org budgets",
    });
    const before = screen
      .getAllByRole("alert")
      .filter((callout) => precedes(callout, toggle));
    expect(before).toHaveLength(1);
    expect(before[0]).toHaveTextContent(/not enforced on this gateway/i);
  });

  it("puts the admission cap panel after the budgets switch", () => {
    renderEditor();
    const toggle = screen.getByRole("checkbox", {
      name: "Enable per-org budgets",
    });
    expect(precedes(toggle, screen.getByTestId("admission-panel"))).toBe(true);
  });

  it("shows a stored alert level of 80 as 80%", () => {
    renderEditor();
    expect(screen.getByText(/alert at 80%/)).toBeInTheDocument();
  });
});

describe("Org config editor tab strip on a phone", () => {
  it("wraps every tab onto the screen instead of scrolling sideways", () => {
    layout.phone = true;
    renderEditor();
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(12);
    const tablist = screen.getByRole("tablist");
    expect(tablist).toHaveStyle({ flexWrap: "wrap" });
    expect(document.querySelector(".MuiTabs-scrollButtons")).toBeNull();
    expect(document.querySelector(".MuiTabs-scrollableX")).toBeNull();
  });

  it("keeps the scrolling strip on wide screens", () => {
    renderEditor();
    expect(screen.getAllByRole("tab")).toHaveLength(12);
    expect(document.querySelector(".MuiTabs-scrollableX")).not.toBeNull();
  });
});
