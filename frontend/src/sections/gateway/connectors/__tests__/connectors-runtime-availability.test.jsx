import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, within } from "src/utils/test-utils";

import IntegrationsGrid from "../components/IntegrationsGrid";
import AppDetailDrawer from "../components/AppDetailDrawer";
import { CONNECTORS_RUNTIME_DOCS_URL } from "../catalog-model";
import { catalogReadiness } from "../readiness-cutover";

const { api, org, gateway } = vi.hoisted(() => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
  org: { level: 8 },
  gateway: { enabled: true },
}));

vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: { enabled: gateway.enabled } },
      isError: false,
      isPending: false,
    }),
  }),
);

vi.mock("src/utils/axios", () => ({
  default: api,
  endpoints: {
    gateway: {
      connectorAdd: (id) => `/agentcc/connectors/apps/${id}/add/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
    },
  },
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "viewer-test" },
  }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-runtime-ui",
    orgLevel: org.level,
  }),
}));

vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("@mui/material/useMediaQuery", () => ({ default: () => true }));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const RUNTIME_UNCONFIGURED_COPY =
  "This app requires the deployment's connectors runtime, which is not configured yet.";

function heldRestApp(id = "okta", name = "Okta", authKind = "api_key") {
  return {
    id,
    name,
    description: `${name} enterprise connector`,
    ee_category: "security",
    status: "coming_soon",
    auth_kind: authKind,
    unavailable_reason: "rest_runtime_not_configured",
    rest_runtime_required: true,
    default_provider: null,
    providers: [],
    servers: [],
  };
}

function localStdioApp() {
  return {
    id: "local-stdio-app",
    name: "Local Stdio Tool",
    description: "Runs on your workstation",
    ee_category: "developer",
    status: "coming_soon",
    auth_kind: null,
    local_only: true,
    transport: "stdio",
    default_provider: null,
    providers: [],
    servers: [],
  };
}

function readyOktaApp() {
  const provider = {
    id: "futureagi-rest",
    kind: "rest",
    tier: "listed",
    credential: {
      mode: "shared",
      kind: "api_key",
      header_name: "Authorization",
      customer_parts: [
        {
          kind: "host_selector",
          name: "X-Okta-Domain-URL",
          label: "Okta domain URL",
          hosts: ["okta.com", "oktapreview.com"],
          host_match: "subdomain",
          placeholder: "https://your-org.okta.com",
        },
      ],
    },
    account_modes: ["agent"],
    tools: [],
  };
  return {
    id: "okta",
    name: "Okta",
    description: "Manage IAM users via Okta",
    ee_category: "security",
    status: "available",
    default_provider: provider.id,
    providers: [provider],
    servers: [],
  };
}

function readyNoKeyRestApp() {
  const provider = {
    id: "futureagi-rest",
    kind: "rest",
    tier: "listed",
    credential: { mode: "none", kind: "none" },
    account_modes: ["agent"],
    tools: [],
  };
  return {
    id: "rest-nokey",
    name: "REST NoKey",
    description: "Keyless REST connector",
    ee_category: "productivity",
    status: "available",
    default_provider: provider.id,
    providers: [provider],
    servers: [],
  };
}

let client;
beforeEach(() => {
  vi.resetAllMocks();
  org.level = 8;
  gateway.enabled = true;
  api.get.mockResolvedValue({ data: { result: [], results: [] } });
  api.post.mockResolvedValue({ data: { result: {} } });
  api.delete.mockResolvedValue({ data: { result: {} } });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

function renderDrawer(app, canManage) {
  return render(
    <QueryClientProvider client={client}>
      <AppDetailDrawer
        app={app}
        readiness={catalogReadiness(app, {
          catalogCurrent: true,
          switchState: "on",
        })}
        catalogRead={{
          data: { apps: [app] },
          isSuccess: true,
          isFetchedAfterMount: true,
          dataUpdatedAt: Date.now(),
        }}
        gatewayId="gw-runtime"
        canManage={canManage}
        canConnect={canManage}
        upstreamOAuth
        oauthSignInReleased
        ownRead={{ isSuccess: true, data: [], dataUpdatedAt: Date.now() }}
        onClose={() => {}}
        onCategory={() => {}}
      />
    </QueryClientProvider>,
  );
}

describe("Connectors runtime card and drawer UX", () => {
  it.each([
    ["owner", true, 8],
    ["member", false, 3],
  ])(
    "renders Requires connectors runtime chip and copy without env var on cards as %s",
    (_role, canConnect, level) => {
      org.level = level;
      const oktaHeld = heldRestApp("okta", "Okta", "api_key");
      const localApp = localStdioApp();

      const { unmount } = render(
        <IntegrationsGrid
          apps={[oktaHeld, localApp]}
          layout="grid"
          canConnect={canConnect}
          switchState="on"
          onOpen={vi.fn()}
        />,
      );
      const desktopOktaCard = within(screen.getByTestId("row-okta"));
      expect(
        desktopOktaCard.getByText("Requires connectors runtime"),
      ).toBeVisible();
      expect(
        desktopOktaCard.getByText(RUNTIME_UNCONFIGURED_COPY),
      ).toBeVisible();
      expect(screen.getByTestId("row-okta").textContent).not.toContain(
        "AGENTCC_CONNECTORS_RUNTIME_URL",
      );
      unmount();

      render(
        <IntegrationsGrid
          apps={[oktaHeld, localApp]}
          layout="list"
          canConnect={canConnect}
          switchState="on"
          onOpen={vi.fn()}
        />,
      );

      const oktaRow = screen.getByTestId("row-okta");
      const oktaCard = within(oktaRow);
      expect(oktaCard.getByText("Requires connectors runtime")).toBeVisible();
      expect(oktaCard.queryByText("Not available in this release")).toBeNull();
      expect(oktaCard.getByText(RUNTIME_UNCONFIGURED_COPY)).toBeVisible();
      expect(oktaRow.textContent).not.toContain(
        "AGENTCC_CONNECTORS_RUNTIME_URL",
      );

      const localCard = within(screen.getByTestId("row-local-stdio-app"));
      expect(
        localCard.getByText("Not available in this release"),
      ).toBeVisible();
      expect(
        localCard.getByText(/local setup on your own machine/i),
      ).toBeVisible();
    },
  );

  it("shows Requires connectors runtime, heldReason before auth_kind fallback, setup copy and docs link for an owner without runtime", () => {
    org.level = 8;
    const jiraHeld = heldRestApp("jira", "Jira", "api_key");
    renderDrawer(jiraHeld, true);

    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Requires connectors runtime"),
    ).toBeVisible();
    expect(
      within(dialog).queryByText("Not available in this release"),
    ).toBeNull();
    expect(within(dialog).getByText(RUNTIME_UNCONFIGURED_COPY)).toBeVisible();
    expect(within(dialog).queryByText(/cannot send the API key/i)).toBeNull();

    const step = within(dialog).getByTestId("held-next-step");
    expect(step.textContent).toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
    const docsLink = within(step).getByRole("link", {
      name: /connectors runtime docs/i,
    });
    expect(docsLink).toHaveAttribute("href", CONNECTORS_RUNTIME_DOCS_URL);
  });

  it("hides env var and docs link from a member in the drawer without runtime and keeps ask whoever runs copy", () => {
    org.level = 3;
    const confluenceHeld = heldRestApp("confluence", "Confluence", null);
    renderDrawer(confluenceHeld, false);

    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Requires connectors runtime"),
    ).toBeVisible();
    expect(within(dialog).getByText(RUNTIME_UNCONFIGURED_COPY)).toBeVisible();
    expect(
      within(dialog).queryByText(/cannot be connected from this catalog/i),
    ).toBeNull();

    const step = within(dialog).getByTestId("held-next-step");
    expect(step.textContent.toLowerCase()).toContain(
      "ask whoever runs this deployment",
    );
    expect(dialog.textContent).not.toContain("AGENTCC_CONNECTORS_RUNTIME_URL");
    expect(
      within(dialog).queryByRole("link", { name: /connectors runtime docs/i }),
    ).toBeNull();
  });

  it("shows tenant URL field when runtime is set and maps 409 connector_kind_not_served to runtime copy", async () => {
    const user = userEvent.setup();
    const okta = readyOktaApp();

    // Card view with runtime shows available connector, not held chip
    const { unmount: unmountGrid } = render(
      <IntegrationsGrid
        apps={[okta]}
        canConnect
        switchState="on"
        onOpen={vi.fn()}
      />,
    );
    expect(screen.queryByText("Requires connectors runtime")).toBeNull();
    expect(screen.getByText("Okta")).toBeVisible();
    unmountGrid();

    // Drawer with runtime exposes tenant URL field and maps 409 connector_kind_not_served
    api.post.mockRejectedValueOnce({
      statusCode: 409,
      code: "connector_kind_not_served",
      message: "kind rest is not served",
    });

    const { unmount: unmountDrawer } = renderDrawer(okta, true);
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).queryByText("Requires connectors runtime"),
    ).toBeNull();

    await user.click(
      await within(dialog).findByRole("button", {
        name: /continue with api key|enter api key/i,
      }),
    );
    const tenantInput = within(dialog).getByLabelText("Okta domain URL");
    await user.type(tenantInput, "https://acme.okta.com");
    await user.type(
      within(dialog).getByLabelText("API key"),
      "ssws-secret-token",
    );
    await user.click(within(dialog).getByRole("button", { name: "Connect" }));

    expect(
      await within(dialog).findByText(RUNTIME_UNCONFIGURED_COPY),
    ).toBeVisible();
    unmountDrawer();

    // Keyless add-flow 409 connector_kind_not_served also maps to the same wording
    api.post.mockRejectedValueOnce({
      statusCode: 409,
      code: "connector_kind_not_served",
      message: "kind rest is not served",
    });
    renderDrawer(readyNoKeyRestApp(), true);
    const noKeyDialog = screen.getByRole("dialog");
    await user.click(
      await within(noKeyDialog).findByRole("button", {
        name: /continue without a key/i,
      }),
    );
    await user.click(
      within(noKeyDialog).getByRole("button", { name: "Connect" }),
    );
    expect(
      await within(noKeyDialog).findByText(RUNTIME_UNCONFIGURED_COPY),
    ).toBeVisible();
  });
});
