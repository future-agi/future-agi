import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";

const { post, get, org, stub } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  org: { level: 8 },
  stub: (label) => () => ({ default: () => `${label} body` }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post, get },
  endpoints: {
    gateway: {
      config: (id) => `/agentcc/gateways/${id}/config/`,
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-one" }),
}));
vi.mock("./ProviderConfigTab", stub("Providers"));
vi.mock("./GuardrailConfigTab", stub("Guardrails"));
vi.mock("./RoutingConfigTab", stub("Routing"));
vi.mock("./RateLimitingConfigTab", stub("Rate limiting"));
vi.mock("./BudgetsConfigTab", stub("Budgets"));
vi.mock("./SecurityConfigTab", stub("Security"));
vi.mock("./AlertingConfigTab", stub("Alerting"));
vi.mock("./ModelDatabaseConfigTab", stub("Model database"));
vi.mock("./ModelMapConfigTab", stub("Model map"));

const originalMatchMedia = window.matchMedia;

function setPhone(phone) {
  window.matchMedia = vi.fn((query) => ({
    matches: phone && /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
}

function renderEditor() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onClose = vi.fn();
  render(
    <QueryClientProvider client={client}>
      <OrgConfigEditor open onClose={onClose} initialConfig={{}} />
    </QueryClientProvider>,
  );
  return { onClose };
}

beforeEach(() => {
  vi.clearAllMocks();
  org.level = 8;
  get.mockResolvedValue({ data: { result: {} } });
  post.mockResolvedValue({ data: { result: { gateway_synced: true } } });
});

afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("Org config editor chrome", () => {
  it("titles the dialog at 16px/600, larger than its 14px section headings", () => {
    setPhone(false);
    renderEditor();
    const dialog = screen.getByRole("dialog", {
      name: "Edit organization config",
    });
    const title = within(dialog).getByText("Edit organization config");
    const style = window.getComputedStyle(title);
    expect(style.fontSize).toBe("16px");
    expect(String(style.fontWeight)).toBe("600");
  });

  it("has an X that closes the editor", async () => {
    setPhone(false);
    const { onClose } = renderEditor();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });

  it("fills the screen on a phone instead of a clipped floating dialog", () => {
    setPhone(true);
    renderEditor();
    const dialog = screen.getByRole("dialog", {
      name: "Edit organization config",
    });
    expect(dialog).toHaveClass("MuiDialog-paperFullScreen");
  });
});
