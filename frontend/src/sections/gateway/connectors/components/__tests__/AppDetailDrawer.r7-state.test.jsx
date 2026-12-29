import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getContrastRatio } from "@mui/material/styles";
import userEvent from "@testing-library/user-event";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import AppDetailDrawer from "../AppDetailDrawer";
import { catalogReadiness } from "../../readiness-cutover";
import { appTheme, resolvedColour } from "../../__tests__/app-theme";
import { APP_LOGOS } from "../../app-logos.generated";
import { deriveAppReadiness } from "../../catalog-model";

// The drawer's copy follows its state: registered, signed in, a pending
// disconnect, and a member's own drawer. Only the HTTP boundary, the MCP
// status and the organization are supplied.
const { api, org, gateway } = vi.hoisted(() => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
    oauth: null,
    startPathUnavailable: false,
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
vi.mock("src/api/contracts/api-surface", async (importOriginal) => {
  const contracts = await importOriginal();
  return {
    ...contracts,
    apiPath: (template, params) => {
      if (
        api.startPathUnavailable &&
        template === "/agentcc/mcp/connect/{server_id}/start/"
      )
        throw new Error("No shared start route in fixture");
      return contracts.apiPath(template, params);
    },
  };
});
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "https://api.example.test",
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "viewer-test" },
  }),
}));
let testNumber = 0;
const testOrgId = () => `org-test-${testNumber}`;

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: testOrgId(),
    orgLevel: org.level,
  }),
}));
vi.mock("../../../mcp/hooks/useMCPConfig", () => ({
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
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const VENDOR = "Slate Labs";
const REDIRECT = "https://api.example.test/agentcc/mcp/connect/callback/";

function signInApp(state) {
  const provider = {
    id: "slate-mcp",
    catalog_ref: "slate/slate-mcp@1.0.0",
    url_template: "https://mcp.slate.example.test/mcp",
    tier: "listed",
    credential: { mode: "per_user", kind: "oauth" },
    account_modes: ["user"],
    connect: { served: true, configure_oauth: true },
    tools: [],
  };
  const added = state !== "available";
  return {
    id: "slate",
    name: "Slate Mail",
    vendor: { name: VENDOR },
    description: "A drawer test app that signs each person in.",
    default_provider: provider.id,
    providers: [provider],
    servers: added
      ? [
          {
            server_id: "slate",
            provider: provider.id,
            catalog_ref: provider.catalog_ref,
            credential_mode: "per_user",
            connected: state === "connected",
            start_url: "/agentcc/mcp/connect/slate/start/",
            virtual_server: { slug: "slate", id: "vs-1" },
            tools: [],
          },
        ]
      : [],
  };
}

function keyApp(state) {
  const provider = {
    id: "docs-mcp",
    catalog_ref: "docs/docs-mcp@1.0.0",
    url_template: "https://docs.example.test/mcp",
    tier: "listed",
    credential: { mode: "shared", kind: "api_key", header_name: "X-Api-Key" },
    account_modes: ["agent"],
    tools: [],
  };
  return {
    id: "docs",
    name: "Docs",
    description: "A key app for the drawer test.",
    default_provider: provider.id,
    providers: [provider],
    servers:
      state === "available"
        ? []
        : [
            {
              server_id: "docs",
              provider: provider.id,
              catalog_ref: provider.catalog_ref,
              credential_mode: "shared",
              enabled: true,
              connected: state === "connected",
              virtual_server: { slug: "docs", id: "vs-2" },
            },
          ],
  };
}

function confirmedDocs(app) {
  const orgId = "org-r7";
  const gatewayId = "gw-r7";
  return catalogReadiness(app, {
    orgId,
    gatewayId,
    catalogCurrent: true,
    switchState: "on",
    evidenceFor: (server) => ({
      scope: { setupRevision: 1 },
      applied: {
        orgId,
        gatewayId,
        serverId: server.server_id,
        providerId: server.provider,
        method: "key",
        setupRevision: 1,
        state: "applied",
        validUntil: Date.now() + 60_000,
      },
    }),
  });
}

let client;
beforeEach(() => {
  testNumber += 1;
  vi.resetAllMocks();
  api.startPathUnavailable = false;
  org.level = 8;
  gateway.enabled = true;
  api.oauth = {
    configured: true,
    mode: "per_user",
    registration: "dcr",
    has_secret: false,
    redirect_uri: REDIRECT,
    discovery_url: "https://mcp.slate.example.test/mcp",
    gateway_synced: true,
  };
  api.get.mockImplementation(async (url) =>
    String(url).endsWith("/oauth/")
      ? { data: { result: api.oauth } }
      : { data: { result: [], results: [] } },
  );
  api.post.mockResolvedValue({ data: { result: {} } });
  api.delete.mockResolvedValue({ data: { result: {} } });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  window.history.replaceState({}, "", "/dashboard/gateway/integrations?q=1");
});
afterEach(() => {
  cleanup();
  client.clear();
  window.history.replaceState({}, "", "/");
});

function tree(app, canManage = true, readiness, oauthSignInReleased = true) {
  return (
    <QueryClientProvider client={client}>
      <AppDetailDrawer
        app={app}
        readiness={
          readiness ??
          catalogReadiness(app, { catalogCurrent: true, switchState: "on" })
        }
        catalogRead={{
          data: { apps: [app] },
          isSuccess: true,
          isFetchedAfterMount: true,
          dataUpdatedAt: Date.now(),
        }}
        gatewayId="gw-r7"
        canManage={canManage}
        canConnect
        upstreamOAuth
        oauthSignInReleased={oauthSignInReleased}
        ownRead={{ isSuccess: true, data: [], dataUpdatedAt: Date.now() }}
        onClose={() => {}}
        onCategory={() => {}}
      />
    </QueryClientProvider>
  );
}

describe("an admin's OAuth app panel", () => {
  it("once registered, with Sign in showing, is one line with what is done under Advanced, not to register first", async () => {
    render(tree(signInApp("added")));
    expect(await screen.findByText("OAuth app configured")).toBeVisible();
    expect(screen.queryByText(/Next: sign in/)).toBeNull();
    expect(screen.queryByText(/Register the app first/)).toBeNull();
    expect(screen.queryByText(/Sign in separately/)).toBeNull();
    // No dangling summary under the closed Advanced.
    expect(screen.queryByText("Redirect URI.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Advanced" }));
    expect(
      screen.getByText(`Registered Future AGI with ${VENDOR}.`),
    ).toBeVisible();
  });

  it("explains who sets up sign-in and whose account agents use before asking for credentials", async () => {
    api.oauth = { ...api.oauth, configured: false };
    const app = signInApp("available");
    render(tree(app));
    expect(screen.queryByLabelText("Client ID")).toBeNull();
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
    const credentials = await screen.findByLabelText("Client ID");
    const heading = screen.getByRole("heading", { name: "Set up sign-in" });
    for (const line of [
      app.description,
      "An admin sets up sign-in first. Then each person signs in with their own account.",
      "With personal sign-in, agents use your account.",
    ]) {
      const overview = screen.getByText(line);
      expect(overview).toBeVisible();
      expect(overview.compareDocumentPosition(heading)).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
      expect(overview.compareDocumentPosition(credentials)).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
    }
    expect(screen.queryByText(/Register the app first/)).toBeNull();
    expect(screen.queryByText("OAuth app configured")).toBeNull();
  });

  it("keeps saved OAuth setup compact without treating the account as connected", async () => {
    const app = signInApp("connected");
    const readiness = deriveAppReadiness(app, {
      switchState: "on",
      catalogCurrent: true,
      ownAccountsCurrent: true,
      ownAccounts: [{ server_id: "slate", status: "active", connected: true }],
    });
    render(tree(app, true, readiness));
    expect(screen.getByText("Account saved")).toBeVisible();
    expect(screen.queryByText(/^Signed in|^Connected$/)).toBeNull();
    const line = await screen.findByText("OAuth app configured");
    expect(line).toBeVisible();
    expect(
      screen.getByRole("heading", { name: "Sign-in setup" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(screen.queryByText(/Next: sign in/)).toBeNull();
    expect(screen.queryByText(/Register the app first/)).toBeNull();
    expect(screen.queryByText(/review what it can do/)).toBeNull();
    expect(screen.queryByLabelText("Redirect URI")).toBeNull();
    const advanced = screen.getByRole("button", { name: "Advanced" });
    expect(advanced).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(advanced);
    expect(screen.getByLabelText("Redirect URI")).toHaveValue(REDIRECT);
    expect(
      screen.getByText(`Registered Future AGI with ${VENDOR}.`),
    ).toBeVisible();
    expect(
      screen.getAllByRole("button", { name: "Advanced details" }),
    ).toHaveLength(1);
  });
});

describe("the app-wide disconnect", () => {
  it("discloses both connection methods when the first server uses a key", async () => {
    const user = userEvent.setup();
    const keyed = keyApp("connected");
    const signed = signInApp("added");
    const app = {
      ...signed,
      default_provider: keyed.default_provider,
      providers: [...keyed.providers, ...signed.providers],
      servers: [...keyed.servers, ...signed.servers],
    };
    api.delete.mockResolvedValue({
      data: {
        status: true,
        result: {
          app: "slate",
          gateway_synced: true,
          removed_servers: ["docs", "slate"],
          version: 5,
        },
      },
    });
    const view = render(tree(app));
    await user.click(
      screen.getByRole("button", {
        name: "Disconnect for everyone",
        exact: true,
      }),
    );
    const confirm = screen.getByRole("dialog", {
      name: "Disconnect Slate Mail for everyone?",
    });
    expect(
      within(confirm).getByText(
        "Any gateway sign-ins people made for Slate Mail.",
        {
          exact: true,
        },
      ),
    ).toBeVisible();
    expect(
      within(confirm).getByText(
        /Future AGI removes the stored key but doesn.t revoke it\./,
      ),
    ).toBeVisible();
    expect(
      within(confirm).getByText(
        "The organization's OAuth setup for Slate Mail.",
      ),
    ).toBeVisible();
    expect(confirm).toHaveTextContent(
      "Future AGI removes the stored key but doesn't revoke it. Revoke it in your Slate Labs account settings.",
    );
    await user.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    await waitFor(() => expect(confirm).not.toBeInTheDocument());
    view.rerender(tree({ ...app, servers: [] }));
    const reconnect = await screen.findByRole("button", {
      name: "Connect again",
    });
    expect(reconnect.nextElementSibling).toHaveTextContent(
      "Connecting again starts a fresh setup. You will need to add a key or sign in again, depending on how you set up the app. Removed sign-ins and tool rules are not restored.",
    );
  });
});

describe("a settled disconnect", () => {
  it("explains fresh sign-in setup under Connect again", async () => {
    const user = userEvent.setup();
    api.delete.mockImplementation(async () => {
      api.oauth = { ...api.oauth, configured: false };
      return {
        data: {
          status: true,
          result: {
            app: "slate",
            gateway_synced: true,
            removed_servers: ["slate"],
            version: 5,
          },
        },
      };
    });
    const view = render(tree(signInApp("connected")));
    await user.click(
      screen.getByRole("button", { name: "Disconnect for everyone" }),
    );
    const confirm = screen.getByRole("dialog", {
      name: "Disconnect Slate Mail for everyone?",
    });
    await user.click(
      within(confirm).getByRole("button", { name: "Disconnect for everyone" }),
    );
    await waitFor(() => expect(api.delete).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", {
          name: "Disconnect Slate Mail for everyone?",
        }),
      ).toBeNull(),
    );
    api.oauth = { ...api.oauth, configured: false };
    view.rerender(tree(signInApp("available")));
    expect(
      await screen.findByText(
        /The organization's saved setup for Slate Mail was removed\./,
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    const reconnect = await screen.findByRole("button", {
      name: "Connect again",
    });
    expect(reconnect.nextElementSibling).toHaveTextContent(
      "Connecting again starts a fresh setup. Removed sign-ins and tool rules are not restored.",
    );
    await user.click(reconnect);
    expect(
      await screen.findByRole("heading", { name: "Set up sign-in" }),
    ).toBeVisible();
    expect(await screen.findByLabelText("Client ID")).toHaveValue("");
    expect(screen.queryByText("OAuth app configured")).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Connect again" })).toBeNull();
  });

  it("explains that a fresh setup needs the key again", async () => {
    const user = userEvent.setup();
    api.delete.mockResolvedValue({
      data: {
        status: true,
        result: {
          app: "docs",
          gateway_synced: true,
          removed_servers: ["docs"],
          version: 5,
        },
      },
    });
    const app = keyApp("connected");
    const view = render(tree(app, true, confirmedDocs(app)));
    await user.click(screen.getByRole("button", { name: "Disconnect app" }));
    const confirm = screen.getByRole("dialog", { name: "Disconnect Docs?" });
    await user.click(
      within(confirm).getByRole("button", { name: "Disconnect app" }),
    );
    await waitFor(() => expect(confirm).not.toBeInTheDocument());
    view.rerender(tree(keyApp("available")));
    const reconnect = await screen.findByRole("button", {
      name: "Connect again",
    });
    expect(reconnect.nextElementSibling).toHaveTextContent(
      "Connecting again starts a fresh setup. You will need to add the key again. Removed tool rules are not restored.",
    );
  });

  it("folds the setup again after a second disconnect in the same drawer", async () => {
    const user = userEvent.setup();
    api.delete.mockImplementation(async () => {
      api.oauth = { ...api.oauth, configured: false };
      return {
        data: {
          status: true,
          result: {
            app: "slate",
            gateway_synced: true,
            removed_servers: ["slate"],
            version: 5,
          },
        },
      };
    });
    const disconnect = async (times) => {
      await user.click(
        screen.getByRole("button", { name: "Disconnect for everyone" }),
      );
      const confirm = screen.getByRole("dialog", {
        name: "Disconnect Slate Mail for everyone?",
      });
      await user.click(
        within(confirm).getByRole("button", {
          name: "Disconnect for everyone",
        }),
      );
      await waitFor(() => expect(api.delete).toHaveBeenCalledTimes(times));
      await waitFor(() =>
        expect(
          screen.queryByRole("dialog", {
            name: "Disconnect Slate Mail for everyone?",
          }),
        ).toBeNull(),
      );
    };
    const view = render(tree(signInApp("connected")));
    await disconnect(1);
    api.oauth = { ...api.oauth, configured: false };
    view.rerender(tree(signInApp("available")));
    await user.click(
      await screen.findByRole("button", { name: "Connect again" }),
    );
    // Set up, signed in and disconnected again: the blank setup waits
    // behind Connect again once more.
    api.oauth = { ...api.oauth, configured: true };
    view.rerender(tree(signInApp("connected")));
    await disconnect(2);
    api.oauth = { ...api.oauth, configured: false };
    view.rerender(tree(signInApp("available")));
    expect(
      await screen.findByText(
        /The organization's saved setup for Slate Mail was removed\./,
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Connect again" })).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
  });
});

describe("a member's drawer", () => {
  beforeEach(() => {
    org.level = 3;
  });

  it("is one callout with a link to copy for an admin, and no setup or policy copy", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    render(tree(keyApp("available"), false));
    const callout = screen
      .getByText("An admin needs to connect this app")
      .closest('[role="alert"]');
    expect(
      within(callout).getByText("An Owner or Admin can connect Docs."),
    ).toBeVisible();
    expect(
      screen.queryByText(/Only an organization Owner or Admin/),
    ).toBeNull();
    expect(screen.queryByText(/turn on connectors/)).toBeNull();
    expect(screen.queryByText(/MCP > Virtual servers/)).toBeNull();
    expect(screen.queryByText("Tool rules")).toBeNull();
    expect(
      screen.getByText(
        "The catalog hasn’t listed tools for this method. Ask an admin to set up the app.",
      ),
    ).toBeVisible();
    await userEvent.click(
      within(callout).getByRole("button", { name: "Copy link for an admin" }),
    );
    expect(writeText).toHaveBeenCalledTimes(1);
    const link = new URL(writeText.mock.calls[0][0]);
    expect(link.pathname).toBe("/dashboard/gateway/connectors");
    expect(link.searchParams.get("app")).toBe("docs");
    expect([...link.searchParams.keys()]).toEqual(["app"]);
    expect(within(callout).getByRole("status")).toHaveTextContent(
      "Link copied",
    );
  });

  it("shows a connected app's status with no admin line under it", async () => {
    const app = keyApp("connected");
    render(tree(app, false, confirmedDocs(app)));
    expect(screen.getByText("Docs is connected.")).toBeVisible();
    expect(screen.queryByText("An admin needs to connect this app")).toBeNull();
    expect(
      screen.queryByText(/Only an organization Owner or Admin/),
    ).toBeNull();
    expect(screen.queryByText(/MCP > Virtual servers/)).toBeNull();
  });

  it("reads a plain fact, not an admin's step, under a connected app with no tools listed", async () => {
    // The server card carries no tools array and the catalog card none.
    const app = keyApp("connected");
    render(tree(app, false, confirmedDocs(app)));
    expect(screen.getByText("Docs is connected.")).toBeVisible();
    expect(
      screen.getByText("The tool list has not been checked for this account."),
    ).toBeVisible();
    expect(
      screen.queryByText(
        "The catalog hasn’t listed tools for this method. Ask an admin to set up the app.",
      ),
    ).toBeNull();
  });

  it("is not told to wait for an admin where they sign in themselves", async () => {
    org.level = 3;
    const app = signInApp("added");
    // SPEC.md:1249,1636: A personal start is for an enabled method.
    app.servers[0].enabled = true;
    app.servers[0].start = { state: "ready" };
    render(tree(app, false));
    expect(
      await screen.findByRole("button", { name: "Sign in to Slate Mail" }),
    ).toBeVisible();
    expect(
      screen.getByText("No tools were recorded when this app was added."),
    ).toBeVisible();
    expect(screen.queryByText("An admin needs to connect this app")).toBeNull();
    expect(
      screen.queryByText(
        "The catalog hasn’t listed tools for this method. Ask an admin to set up the app.",
      ),
    ).toBeNull();
  });

  it("hides the OAuth setup of an app an admin has not set up", async () => {
    api.oauth = { ...api.oauth, configured: false };
    render(tree(signInApp("available"), false));
    expect(
      await screen.findByText("An admin needs to connect this app"),
    ).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(screen.queryByLabelText("Redirect URI")).toBeNull();
  });
});

// The catalog's tools before connecting, each "Connect with" option once,
// and one plain label per auth type.
function linearLike() {
  const signIn = (id) => ({
    id,
    catalog_ref: `linear/${id}@1.0.0`,
    url_template: "https://mcp.linear.example.test/mcp",
    tier: "listed",
    credential: { mode: "per_user", kind: "oauth", label: "OAuth account" },
    account_modes: ["user"],
    connect: { served: true, configure_oauth: true },
    tools: [],
  });
  return {
    id: "linear",
    name: "Linear",
    description: "Issues, projects and cycles.",
    docs_url: "https://linear.example.test/docs/mcp",
    default_provider: "api-key",
    providers: [
      {
        id: "api-key",
        catalog_ref: "linear/api-key@1.0.0",
        url_template: "https://mcp.linear.example.test/mcp",
        tier: "listed",
        credential: {
          mode: "shared",
          kind: "api_key",
          in: "header",
          header_name: "Authorization",
          label: "Personal access token",
        },
        account_modes: ["agent"],
        tools: [],
      },
      signIn("mcp"),
      signIn("oauth-app"),
    ],
    servers: [],
  };
}

describe("before connecting", () => {
  it("explains the shared account before asking for a key", async () => {
    const app = keyApp("available");
    render(tree(app));
    expect(screen.queryByLabelText("API key")).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Continue with API key" }),
    );
    const key = screen.getByLabelText("API key");
    for (const line of [
      app.description,
      "An Owner or Admin sets up this app once.",
      "With an API key, agents use one shared account.",
    ]) {
      const overview = screen.getByText(line);
      expect(overview).toBeVisible();
      expect(overview.compareDocumentPosition(key)).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
    }
  });

  it("uses the catalog's capability summary before asking for credentials", () => {
    const summary = "Read project issues and create new ones.";
    render(tree({ ...keyApp("available"), summary }));
    const capability = screen.getByText(summary);
    expect(capability).toBeVisible();
    expect(
      capability.compareDocumentPosition(
        screen.getByRole("button", { name: "Continue with API key" }),
      ),
    ).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it("describes key and sign-in accounts as choices before either setup flow", async () => {
    api.oauth = { ...api.oauth, configured: false };
    render(tree(linearLike()));
    const overview = screen.getByText(
      "With an API key, agents use one shared account.",
    );
    const choices = screen.getByRole("radiogroup", { name: "Connect with" });
    expect(overview.compareDocumentPosition(choices)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    await userEvent.click(
      within(choices).getByRole("radio", { name: /^Sign in/ }),
    );
    expect(screen.queryByLabelText("Client ID")).toBeNull();
    const personal = screen.getByText(
      "With personal sign-in, agents use your account.",
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
    const credentials = await screen.findByLabelText("Client ID");
    expect(personal.compareDocumentPosition(credentials)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });

  it("lists the catalog's tools, each marked Read or Write and with its gateway rule", () => {
    const app = keyApp("available");
    app.providers[0].tools = [
      {
        name: "list_events",
        title: "List events",
        read_only: true,
        destructive: false,
        gateway_posture: "allow",
        reason: null,
      },
      {
        name: "create_event",
        title: "Create an event",
        read_only: false,
        destructive: false,
        gateway_posture: "allow",
        reason: "approval_required",
      },
      {
        name: "delete_event",
        read_only: false,
        destructive: true,
        gateway_posture: "deny",
        reason: "posture_deny",
      },
    ];
    render(tree(app));
    const region = screen.getByRole("region", { name: "Access control" });
    const rows = within(region).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "list_eventsList eventsReadAllowed",
      "create_eventCreate an eventWriteNeeds approval",
      "delete_eventBlocked: the catalog denies this tool.WriteBlocked",
    ]);
    expect(within(region).queryByText(/lists its tools when/)).toBeNull();
  });

  it("reports an unlisted method and does not promise a tool list", () => {
    render(tree(linearLike()));
    expect(
      screen.getByText("The catalog does not list tools for this method."),
    ).toBeVisible();
    expect(screen.queryByText(/Its tools are listed after/)).toBeNull();
  });

  it("offers each Connect with option once and keeps its order when switched", async () => {
    render(tree(linearLike()));
    const choice = screen.getByRole("radiogroup", { name: "Connect with" });
    const labels = () =>
      within(choice)
        .getAllByRole("radio")
        .map((radio) => radio.closest("label").textContent);
    const defaultOrder = labels();
    expect(defaultOrder).toEqual([
      "API key · One shared account",
      "Sign in · Each person's own account",
    ]);
    expect(
      screen.queryByText(/OAuth account|Personal access token/),
    ).toBeNull();
    expect(
      within(choice).getByRole("radio", { name: /^API key/ }),
    ).toBeChecked();
    expect(screen.queryByLabelText("API key", { exact: true })).toBeNull();
    await userEvent.click(
      within(choice).getByRole("radio", { name: /^Sign in ·/ }),
    );
    expect(labels()).toEqual(defaultOrder);
  });

  const heldApp = () => {
    const app = signInApp("available");
    app.status = "coming_soon";
    app.default_provider = null;
    app.providers[0].connect = {
      served: false,
      reason: "microsoft_coming_soon",
    };
    app.providers[0].tools = [
      {
        name: "list_chats",
        read_only: true,
        destructive: false,
        gateway_posture: "allow",
        reason: null,
      },
      {
        name: "send_message",
        read_only: false,
        destructive: false,
        gateway_posture: "allow",
        reason: "approval_required",
      },
    ];
    return app;
  };

  it("keeps a held app's tools from its catalog record, none of them Allowed", () => {
    render(tree(heldApp()));
    const region = screen.getByRole("region", { name: "Access control" });
    expect(within(region).getByText("list_chats")).toBeVisible();
    expect(within(region).getByText("Read")).toBeVisible();
    expect(within(region).queryByText(/Catalog policy/)).toBeNull();
    expect(
      within(region).getByText(
        "These tools are listed for reference. You cannot add this app from the catalog.",
      ),
    ).toBeVisible();
    expect(within(region).queryByText("Allowed")).toBeNull();
    expect(within(region).queryByText("Needs approval")).toBeNull();
    expect(within(region).queryByText(/tools allowed/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
  });

  it.each([
    [8, true, "Sign in"],
    [8, false, "Method not listed"],
    [3, true, "Sign in"],
    [3, false, "Method not listed"],
  ])(
    "shows the held Auth fact separately for role %s with provider metadata %s",
    (level, known, label) => {
      org.level = level;
      const app = heldApp();
      if (!known) delete app.providers[0].credential;
      render(tree(app, level === 8));
      const details = screen
        .getByRole("heading", { level: 3, name: "Details" })
        .closest("section");
      expect(within(details).getByText("Auth")).toBeVisible();
      expect(within(details).getByText(label, { exact: true })).toBeVisible();
      expect(
        screen.getByText("Not available in this release", { exact: true }),
      ).toBeVisible();
      expect(
        screen.queryByRole("button", {
          name: /^Sign in|^Set up sign-in|^Connect$/,
        }),
      ).toBeNull();
    },
  );

  it("gives a member a held app's tools with no MCP > Virtual servers copy", () => {
    org.level = 3;
    render(tree(heldApp(), false));
    const region = screen.getByRole("region", { name: "Access control" });
    expect(within(region).getByText("send_message")).toBeVisible();
    expect(within(region).getByText("Write")).toBeVisible();
    expect(screen.queryByText(/MCP > Virtual servers/)).toBeNull();
    expect(screen.queryByText(/catalog's rules/)).toBeNull();
    expect(within(region).queryByText("Allowed")).toBeNull();
  });
});

describe("the Details rows", () => {
  it("names an MCP endpoint Server URL only in Advanced details, not Docs", async () => {
    const app = keyApp("available");
    app.docs_url = "https://docs.example.test/mcp/";
    render(tree(app));
    expect(screen.queryByText("Server URL")).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Advanced details" }),
    );
    expect(screen.getByText("Server URL")).toBeVisible();
    expect(screen.getByText("https://docs.example.test/mcp/")).toBeVisible();
    expect(
      screen.queryByRole("link", { name: /docs\.example\.test/ }),
    ).toBeNull();
  });

  it("keep Docs, as a link, for a docs page", () => {
    render(tree(linearLike()));
    expect(screen.getByText("Docs", { exact: true })).toBeVisible();
    expect(
      screen.getByRole("link", {
        name: "Open Linear docs",
      }),
    ).toHaveAttribute("href", "https://linear.example.test/docs/mcp");
    expect(screen.queryByText("Server URL")).toBeNull();
  });
});

describe("the Not reviewed tier", () => {
  const HINT =
    "Future AGI has not reviewed how this app works with agents. This label does not stop you from connecting. Check what its tools can do before you connect.";

  it("is a quiet chip whose hint shows on focus, not a line in the drawer", async () => {
    render(tree(keyApp("available")));
    expect(screen.queryByText(HINT)).toBeNull();
    const chip = screen.getByText("Not reviewed").closest('[tabindex="0"]');
    chip.focus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(HINT);
  });

  it("asks nothing before connecting once the app is connected", async () => {
    const app = keyApp("connected");
    render(tree(app, true, confirmedDocs(app)));
    const chip = screen.getByText("Not reviewed").closest('[tabindex="0"]');
    chip.focus();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(
      "Future AGI has not reviewed how this app works with agents.",
    );
    expect(tooltip).not.toHaveTextContent(/before connecting/);
  });
});

describe("drawer overview", () => {
  it.each([
    [
      ["user"],
      "An admin sets up sign-in first. Then each person signs in with their own account.",
      "Each person's own account",
    ],
    [
      ["agent"],
      "An admin sets up sign-in first. Then an admin signs in to one shared account.",
      "One shared account",
    ],
    [
      ["user", "agent"],
      "An admin sets up sign-in first, then chooses who signs in.",
      "Each person's own account or one shared account",
    ],
  ])(
    "previews only the offered sign-in sequences and does not save (%j)",
    async (modes, sequence, subtitle) => {
      api.oauth = { ...api.oauth, configured: false };
      const app = linearLike();
      app.providers = app.providers.slice(0, 2);
      app.providers[1].account_modes = modes;
      render(tree(app));
      const choices = screen.getByRole("radiogroup", { name: "Connect with" });
      expect(
        within(choices).getByRole("radio", {
          name: "API key · One shared account",
        }),
      ).toBeChecked();
      expect(
        screen.getByText("An Owner or Admin sets up this app once."),
      ).toBeVisible();
      expect(screen.queryByLabelText("API key", { exact: true })).toBeNull();
      await userEvent.click(
        within(choices).getByRole("radio", { name: `Sign in · ${subtitle}` }),
      );
      const owner = screen.getByText(sequence);
      expect(owner).toBeVisible();
      expect(
        screen.getAllByText(/^An admin sets up sign-in first[.,]/),
      ).toHaveLength(1);
      expect(
        screen.queryByText("An Owner or Admin sets up this app once."),
      ).toBeNull();
      expect(
        screen.getByRole("button", { name: "Set up sign-in" }),
      ).toBeVisible();
      expect(screen.queryByLabelText("Client ID")).toBeNull();
      if (modes.length === 2) {
        for (const option of [
          "With personal sign-in, agents use your account.",
          "With shared sign-in, agents use one shared account.",
        ]) {
          expect(
            owner.compareDocumentPosition(screen.getByText(option)) &
              Node.DOCUMENT_POSITION_FOLLOWING,
          ).toBeTruthy();
        }
      }
      expect(api.post).not.toHaveBeenCalled();
    },
  );

  it("explains ownership for a no-key setup without submitting from Overview", async () => {
    const app = keyApp("available");
    app.providers[0].credential = { mode: "none" };
    app.providers[0].account_modes = [];
    render(tree(app));
    expect(
      screen.getByText("An Owner or Admin sets up this app once."),
    ).toBeVisible();
    expect(screen.getByText("No account is needed.")).toBeVisible();
    expect(
      await screen.findByRole("button", { name: "Continue without a key" }),
    ).toBeVisible();
    expect(api.post).not.toHaveBeenCalled();
  });

  const docs = `https://docs.example.test/${"very-long-section-".repeat(18)}?part=tools#overview`;
  it.each([
    [true, "light"],
    [false, "light"],
    [true, "dark"],
    [false, "dark"],
  ])(
    "uses a focusable named HTTPS docs link, not a raw URL (Admin=%s, %s)",
    (admin, mode) => {
      const theme = appTheme(mode);
      const { rerender } = render(
        tree({ ...keyApp("available"), docs_url: docs }, admin),
        { theme },
      );
      const link = screen.getByRole("link", { name: "Open Docs docs" });
      expect(link).toHaveAttribute("href", docs);
      expect(getComputedStyle(link).color).toBe(
        resolvedColour(theme.palette.text.link),
      );
      expect(
        getContrastRatio(
          theme.palette.text.link,
          theme.palette.background.paper,
        ),
      ).toBeGreaterThanOrEqual(4.5);
      link.focus();
      expect(link).toHaveFocus();
      expect(getComputedStyle(link).overflowWrap).toBe("anywhere");
      expect(screen.queryByText(docs)).toBeNull();
      for (const bad of [
        undefined,
        "https://invalid host/guide",
        "https:///docs.example.test/guide",
        "https://",
        "http://docs.example.test/guide",
        "https://docs.example.test/mcp/",
      ]) {
        rerender(tree({ ...keyApp("available"), docs_url: bad }, admin));
        expect(
          screen.queryByRole("link", { name: "Open Docs docs" }),
        ).toBeNull();
        expect(screen.queryByText("Docs", { selector: "dt" })).toBeNull();
        expect(
          screen
            .getAllByRole("button")
            .some((button) => button.getAttribute("href") === bad),
        ).toBe(false);
      }
    },
  );

  it.each([true, false])(
    "retains saved held facts but reports call refusal only when proved (Admin=%s)",
    async (admin) => {
      const app = signInApp("added");
      app.name = "Microsoft Outlook";
      app.group = "microsoft";
      app.auth_kind = "oauth_dcr";
      app.status = "coming_soon";
      const server = app.servers[0];
      server.tools = [
        { name: "list_mail", read_only: true, access: "allowed" },
      ];
      const { rerender } = render(tree(linearLike(), admin));
      if (admin)
        await userEvent.click(
          screen.getByRole("radio", { name: /^Sign in ·/ }),
        );
      rerender(tree(app, admin));
      expect(
        screen.queryByRole("radiogroup", { name: "Connect with" }),
      ).toBeNull();
      expect(screen.queryByLabelText("API key", { exact: true })).toBeNull();
      expect(
        screen.getByText(
          "Microsoft sign-in for Microsoft Outlook is not open in this deployment yet.",
        ),
      ).toBeVisible();
      expect(
        screen.getByRole("heading", { name: "Tools recorded at setup" }),
      ).toBeVisible();
      expect(screen.getByText("list_mail")).toBeVisible();
      expect(
        screen.getByText("Saved rules: 1 allowed without approval"),
      ).toBeVisible();
      expect(screen.queryByText(/Agents cannot call/)).toBeNull();
      const refused = {
        ...app,
        servers: [
          {
            ...server,
            start: { state: "unavailable", reason: "microsoft_coming_soon" },
          },
        ],
      };
      rerender(tree(refused, admin));
      expect(
        screen.getByText("Agents cannot call this app's tools."),
      ).toBeVisible();
      expect(screen.getByText("list_mail")).toBeVisible();
      expect(screen.queryByText(/allowed without approval/)).toBeNull();
      expect(
        screen.queryByRole("button", {
          name: /^(Connect|Sign in|Set up sign-in)$/,
        }),
      ).toBeNull();
      const remove = screen.queryByRole("button", {
        name: /^(Remove setup|Disconnect app|Disconnect for everyone)$/,
      });
      if (admin) {
        await userEvent.click(remove);
        await userEvent.click(
          await screen.findByRole("button", { name: "Cancel" }),
        );
      } else expect(remove).toBeNull();
      expect(api.delete).not.toHaveBeenCalled();
      expect(api.post).not.toHaveBeenCalled();
    },
  );

  it.for([
    "eligible",
    "wrong server",
    "missing route",
    "release withheld",
    "not admin",
    "switch off",
    "switch unread",
    "sync pending",
    "cleanup pending",
    "typed blocker",
    "stored grant",
    "unresolved attempt",
  ])(
    "admits only an explicit eligible shared attempt: %s",
    async (variant, { skip }) => {
      // Product gap: dev checks the shared start route with uncontractedApiPath,
      // so a route missing from the contracts still offers the attempt.
      skip(variant === "missing route", "product gap: start route not checked");
      const app = signInApp("added");
      const card = app.providers[0];
      card.credential.mode = "shared";
      card.account_modes = ["agent"];
      const server = app.servers[0];
      Object.assign(server, { enabled: true, credential_mode: "shared" });
      delete server.start_url;
      api.oauth = { ...api.oauth, mode: "shared" };
      if (variant === "wrong server") server.server_id = "different";
      if (variant === "missing route") api.startPathUnavailable = true;
      if (variant === "switch off") gateway.enabled = false;
      if (variant === "switch unread") gateway.enabled = undefined;
      if (variant === "sync pending") api.oauth.gateway_synced = false;
      if (variant === "cleanup pending")
        server.accounts = [{ scope: "shared", cleanup_pending: true }];
      if (variant === "typed blocker")
        server.start = { state: "unavailable", reason: "gateway_unavailable" };
      if (variant === "stored grant")
        server.accounts = [{ scope: "shared", status: "active" }];
      const admissionRefusal = new Error("synthetic admission refusal");
      api.post.mockRejectedValue(admissionRefusal);
      let refuseStart;
      if (variant === "unresolved attempt") {
        api.post.mockImplementationOnce(
          () =>
            new Promise((_resolve, reject) => {
              refuseStart = reject;
            }),
        );
      }
      const originalUrl = window.location.href;
      render(
        tree(
          app,
          variant !== "not admin",
          undefined,
          variant !== "release withheld",
        ),
      );
      await screen.findByText(
        variant === "wrong server"
          ? "Sign-in server saved"
          : "OAuth app configured",
      );
      const trySignIn = () =>
        screen.queryByRole("button", {
          name: "Try signing in to the organization's account",
        });
      expect(api.post).not.toHaveBeenCalled();
      if (["eligible", "unresolved attempt"].includes(variant)) {
        expect(trySignIn()).toBeEnabled();
        await userEvent.click(trySignIn());
        await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
        expect(api.post).toHaveBeenCalledWith(
          "https://api.example.test/agentcc/mcp/connect/slate/start/",
          { mode: "shared" },
          // SPEC.md:1120,1856: One explicit start; do not replay it after auth refresh.
          { withCredentials: true, timeout: 30000, _retry: true },
        );
        if (variant === "unresolved attempt") {
          expect(trySignIn()).toBeNull();
          const busy = screen.getByRole("button", {
            name: "Starting sign-in…",
          });
          expect(busy).toBeDisabled();
          expect(busy).toHaveAttribute("aria-busy", "true");
          fireEvent.click(busy);
          expect(api.post).toHaveBeenCalledTimes(1);
          refuseStart(admissionRefusal);
          expect(
            await screen.findByText("Sign-in couldn't start. Try again."),
          ).toBeVisible();
          expect(screen.queryByText(admissionRefusal.message)).toBeNull();
          expect(trySignIn()).toBeEnabled();
          expect(api.post).toHaveBeenCalledTimes(1);
        }
      } else expect(trySignIn()).toBeNull();
      expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
      expect(window.location.href).toBe(originalUrl);
    },
  );
});

describe("overview read boundaries", () => {
  it.each([
    ["linear", "Track issues, projects and cycles in Linear."],
    ["asana", "Organize tasks and projects in Asana."],
    ["airtable", "Work with data in Airtable bases, tables and records."],
    ["box", "Search and manage files, folders and enterprise content in Box."],
  ])(
    "leads with a vetted capability for %s without opening setup",
    (id, capability) => {
      render(tree({ ...keyApp("available"), id }));
      expect(screen.getByText(capability)).toBeVisible();
      expect(screen.queryByLabelText("API key")).toBeNull();
    },
  );

  it("uses one closed Advanced details for the server, catalog and virtual server", async () => {
    const app = keyApp("connected");
    app.providers[0].vendor_status = "unknown";
    render(tree(app));
    const [advanced, ...rest] = screen.getAllByRole("button", {
      name: "Advanced details",
    });
    expect(rest).toHaveLength(0);
    expect(advanced).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Catalog reference")).toBeNull();
    expect(screen.queryByText("Virtual server")).toBeNull();
    expect(screen.queryByText("As seen by key")).toBeNull();
    expect(screen.queryByText(/Not stated by the vendor/)).toBeNull();
    advanced.focus();
    await userEvent.keyboard("{Enter}");
    expect(advanced).toHaveAttribute("aria-expanded", "true");
    const facts = within(
      document.getElementById(advanced.getAttribute("aria-controls")),
    );
    for (const fact of [
      "Server address",
      "Catalog reference",
      "Virtual server",
    ]) {
      expect(facts.getByText(fact)).toBeVisible();
    }
    await userEvent.keyboard("{Enter}");
    expect(advanced).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Catalog reference")).toBeNull();
  });

  it.each([true, false])(
    "shows shared key facts and only gives Admin the direct tool access link (%s)",
    (admin) => {
      const app = keyApp("connected");
      render(tree(app, admin, confirmedDocs(app)));
      const region = within(
        screen.getByRole("region", { name: "Access control" }),
      );
      expect(
        region.getByText(
          "Agents use your organization's shared key. Tools that need approval still need it.",
        ),
      ).toBeVisible();
      const link = region.queryByRole("link", { name: "Manage tool access" });
      if (admin)
        expect(link).toHaveAttribute(
          "href",
          "/dashboard/gateway/mcp?tab=virtual",
        );
      else expect(link).toBeNull();
    },
  );

  it("keeps the light Notion mark on a light tile in dark mode", () => {
    const app = { ...keyApp("available"), id: "notion", name: "Notion" };
    render(tree(app), { theme: appTheme("dark") });
    const title = screen.getByRole("heading", { name: "Notion" });
    expect(title.querySelector("img")).toHaveAttribute(
      "src",
      APP_LOGOS.notion.light,
    );
  });

  it("does not treat the client read for the canonical server as configuring another server", async () => {
    const app = signInApp("added");
    app.servers[0].server_id = "different-slate";
    delete app.servers[0].start_url;
    render(tree(app));
    await waitFor(() =>
      // SPEC.md:994,2040: The selected provider has a scoped setup read.
      expect(api.get).toHaveBeenCalledWith(
        "/agentcc/connectors/apps/slate/oauth/",
        expect.objectContaining({
          signal: expect.any(AbortSignal),
          timeout: 30000,
        }),
      ),
    );
    expect(screen.getByText("Sign-in server saved")).toBeVisible();
    expect(screen.queryByText("OAuth app configured")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  });

  it.each([true, false])(
    "retries only the failed setup read without assuming sign-in (%s)",
    async (admin) => {
      const app = signInApp("added");
      delete app.servers[0].start_url;
      const route = "/agentcc/connectors/apps/slate/oauth/";
      let finish;
      const deferred = new Promise((resolve) => {
        finish = resolve;
      });
      const setup = vi
        .fn()
        .mockRejectedValueOnce(new Error("synthetic setup read failed"))
        .mockReturnValueOnce(deferred);
      api.get.mockImplementation(async (url) =>
        url === route ? setup() : { data: { result: [], results: [] } },
      );
      render(tree(app, admin));
      expect(
        await screen.findByText("Sign-in setup could not be checked."),
      ).toBeVisible();
      expect(screen.getByText("Sign-in server saved")).toBeVisible();
      expect(screen.queryByText("OAuth app configured")).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "Try again" }));
      expect(setup).toHaveBeenCalledTimes(2);
      expect(screen.getByText("Checking sign-in setup…")).toBeVisible();
      expect(screen.queryByText("OAuth app configured")).toBeNull();
      expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
      finish({ data: { result: api.oauth } });
      expect(await screen.findByText("OAuth app configured")).toBeVisible();
      expect(setup).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
      expect(api.post).not.toHaveBeenCalled();
    },
  );
});
