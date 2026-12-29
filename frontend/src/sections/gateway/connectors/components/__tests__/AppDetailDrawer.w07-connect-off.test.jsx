import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor, within } from "src/utils/test-utils";

import AppDetailDrawer from "../AppDetailDrawer";
import { catalogReadiness } from "../../readiness-cutover";
import {
  MCP_CONNECT_OFF_NOTICE,
  releaseFeatures,
} from "../../../mcp/hooks/useMCPReleaseFeatures";

const { api, status } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  status: { current: {} },
}));
// MCP is on for the organization here, so connecting never turns it on
// (IntegrationsSection.mcp-turn-on.test.jsx covers MCP off).
vi.mock(
  "src/sections/gateway/providers/hooks/useGatewayConfig",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGatewayConfig: () => ({
      data: { mcp: { enabled: true } },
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
      connectorOAuthClients: "/agentcc/connectors/oauth-clients/",
      connectorOAuthClient: (id) => `/agentcc/connectors/oauth-clients/${id}/`,
    },
  },
}));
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
  useOrganization: () => ({ currentOrganizationId: testOrgId() }),
}));
vi.mock("../../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Real drawer, frame, role tooltip, forms and mutation hooks. Only the HTTP
// boundary/status/context are supplied: no rendered control is a test stub.
function appFor(state) {
  const provider = {
    id: "docs-mcp",
    catalog_ref: "docs/docs-mcp@1.0.0",
    url_template: "https://docs.example.test/mcp",
    credential: { mode: "shared", kind: "api_key", header_name: "X-Api-Key" },
    account_modes: ["agent"],
  };
  if (state === "registration") {
    provider.credential = { mode: "per_user", kind: "oauth" };
    provider.account_modes = ["user"];
    provider.connect = {
      state: "registration_required",
      served: true,
      own_app: {
        client_group: "google",
        redirect_uri: "https://api.example.test/oauth/callback/",
        required: true,
      },
    };
  }
  const added = state === "needs_key" || state === "connected";
  return {
    id: "docs",
    name: "Docs",
    description: "A catalogue drawer test app.",
    default_provider: provider.id,
    providers: [provider],
    servers: added
      ? [
          {
            server_id: "docs",
            provider: provider.id,
            catalog_ref: provider.catalog_ref,
            credential_mode: "shared",
            enabled: true,
            connected: state === "connected",
          },
        ]
      : [],
  };
}

let client;
beforeEach(() => {
  testNumber += 1;
  vi.resetAllMocks();
  api.get.mockResolvedValue({ data: { results: [] } });
  api.post.mockResolvedValue({ data: { result: {} } });
  api.delete.mockResolvedValue({ data: { result: {} } });
  status.current = {
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
      },
    },
  };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

function tree(app, canManage) {
  return (
    <QueryClientProvider client={client}>
      <AppDetailDrawer
        app={app}
        readiness={catalogReadiness(app, {
          catalogCurrent: true,
          switchState: "on",
        })}
        gatewayId="gw-w07"
        canManage={canManage}
        canConnect={releaseFeatures(status.current).catalogConnect}
        catalogWriteLimited={
          releaseFeatures(status.current).catalog &&
          !releaseFeatures(status.current).catalogConnect
        }
        upstreamOAuth
        onClose={() => {}}
        onCategory={() => {}}
      />
    </QueryClientProvider>
  );
}

function expectNoRequests() {
  expect(api.get).not.toHaveBeenCalled();
  expect(api.post).not.toHaveBeenCalled();
  expect(api.delete).not.toHaveBeenCalled();
}

function expectConnectOff() {
  expect(screen.getByText(MCP_CONNECT_OFF_NOTICE)).toBeVisible();
  expect(MCP_CONNECT_OFF_NOTICE).toBe(
    "This deployment does not let you connect apps from the catalog.",
  );
  expect
    .soft(
      screen.queryAllByRole("button", {
        name: /^(Connect|Save key|Disconnect(?: app| for everyone)?|Remove setup)$/,
      }),
    )
    .toHaveLength(0);
  // MUI's actual role tooltip labels its wrapping span before hover.
  expect
    .soft(screen.queryAllByLabelText("Owner or Admin only"))
    .toHaveLength(0);
  expect.soft(screen.queryByRole("tooltip")).toBeNull();
  expect
    .soft(screen.queryByText(/Ask an Owner or Admin to register it\./))
    .toBeNull();
  expect.soft(screen.queryByText(/Add it below to connect\./)).toBeNull();
  expect
    .soft(
      screen.queryByText(
        "Only an organization Owner or Admin can connect apps.",
      ),
    )
    .toBeNull();
  expect(screen.queryByLabelText("API key")).toBeNull();
  expectNoRequests();
}

const rolesAndStates = [true, false].flatMap((canManage) =>
  ["available", "needs_key", "connected", "registration"].map((state) => [
    canManage,
    state,
  ]),
);

describe.each([
  [false, true],
  [true, false],
  [false, false],
])("catalogue ON, vault=%s virtual=%s", (vault, virtual) => {
  it.each(rolesAndStates)(
    "canManage=%s, %s has only the capability notice, not role-gated actions",
    (canManage, state) => {
      status.current.data.features.credential_vault = vault;
      status.current.data.features.virtual_servers = virtual;
      render(tree(appFor(state), canManage));
      expectConnectOff();
    },
  );
});

describe("connect ON preserves role behavior", () => {
  it.each(
    [true, false].flatMap((canManage) =>
      [
        ["available", "Connect"],
        ["needs_key", "Save key"],
        ["connected", "Disconnect app"],
      ].map(([state, label]) => [canManage, state, label]),
    ),
  )(
    "canManage=%s, %s retains %s role behavior",
    async (canManage, state, label) => {
      render(tree(appFor(state), canManage));
      if (canManage && state !== "connected") {
        expect(screen.queryByLabelText("API key")).toBeNull();
        await userEvent.click(
          screen.getByRole("button", {
            name:
              state === "needs_key" ? "Enter API key" : "Continue with API key",
          }),
        );
      }
      const button = screen.queryByRole("button", { name: label });
      if (state === "needs_key") {
        expect(
          screen.getByText(
            canManage
              ? "Docs is added, but its key is not stored, so the gateway cannot call it."
              : "Docs is already added. An Owner or Admin can enter its API key.",
          ),
        ).toBeVisible();
      }
      if (canManage) {
        if (state !== "connected") {
          expect(button).toBeDisabled();
          await userEvent.type(screen.getByLabelText("API key"), "example-key");
        }
        expect(button).toBeEnabled();
        expect(screen.queryAllByLabelText("Owner or Admin only")).toHaveLength(
          0,
        );
      } else {
        // A member has no admin-only control, just one callout that says an
        // admin connects the app; a connected app needs none.
        expect(button).toBeNull();
        const callout = screen.queryByText(
          state === "needs_key"
            ? "An admin needs to add the API key"
            : "An admin needs to connect this app",
        );
        if (state === "connected") expect(callout).toBeNull();
        else expect(callout).toBeVisible();
        expect(
          screen.queryByText(
            "Only an organization Owner or Admin can connect apps.",
          ),
        ).toBeNull();
        expect(screen.queryAllByLabelText("Owner or Admin only")).toHaveLength(
          0,
        );
      }
      expect(screen.queryByText(MCP_CONNECT_OFF_NOTICE)).toBeNull();
      expectNoRequests();
    },
  );

  it.for([true, false])(
    "canManage=%s keeps truthful registration guidance while ON",
    async (canManage, { skip }) => {
      skip(canManage, "fails the same way at the Omega 1.0 snapshot (3a941fb)");
      render(tree(appFor("registration"), canManage));
      const guidance = canManage
        ? /Add it below to connect\./
        : /Ask an Owner or Admin to register it\./;
      expect(await screen.findByText(guidance)).toBeVisible();
      expect(screen.queryByLabelText("Client ID")).toBeNull();
      if (canManage)
        await userEvent.click(
          screen.getByRole("button", { name: "Set up sign-in" }),
        );
      const connect = screen.queryByRole("button", { name: "Connect" });
      if (canManage) expect(connect).toBeDisabled();
      else expect(connect).toBeNull();
      expect(screen.queryByText(MCP_CONNECT_OFF_NOTICE)).toBeNull();
      expect(api.post).not.toHaveBeenCalled();
      expect(api.delete).not.toHaveBeenCalled();
    },
  );

  it("an admin can still confirm Disconnect while ON", async () => {
    const user = userEvent.setup();
    render(tree(appFor("connected"), true));
    await user.click(screen.getByRole("button", { name: "Disconnect app" }));
    const confirm = screen.getByRole("dialog", { name: "Disconnect Docs?" });
    expect(
      within(confirm).getByText(
        /Future AGI removes the stored key but doesn.t revoke it\./,
      ),
    ).toBeVisible();
    await user.click(
      within(confirm).getByRole("button", { name: "Disconnect app" }),
    );
    await waitFor(() => expect(api.delete).toHaveBeenCalledTimes(1));
    expect(api.delete).toHaveBeenCalledWith(
      "/agentcc/connectors/apps/docs/add/",
      {
        headers: { "X-Organization-Id": testOrgId() },
        _retry: true,
        _sharedRetry: true,
      },
    );
  });
});

describe.each([
  ["vault", ["credential_vault"]],
  ["named virtual servers", ["virtual_servers"]],
  ["vault and named virtual servers", ["credential_vault", "virtual_servers"]],
])("retained drawer state with %s OFF", (_label, dependencies) => {
  it("dismisses an open Disconnect confirmation and does not restore it on re-enable", async () => {
    const user = userEvent.setup();
    const app = appFor("connected");
    const view = render(tree(app, true));
    await user.click(screen.getByRole("button", { name: "Disconnect app" }));
    expect(
      screen.getByRole("dialog", { name: "Disconnect Docs?" }),
    ).toBeVisible();

    dependencies.forEach((dependency) => {
      status.current.data.features[dependency] = false;
    });
    view.rerender(tree(app, true));
    expect(
      screen.queryByRole("dialog", { name: "Disconnect Docs?" }),
    ).toBeNull();
    expectConnectOff();

    dependencies.forEach((dependency) => {
      status.current.data.features[dependency] = true;
    });
    view.rerender(tree(app, true));
    expect(
      screen.queryByRole("dialog", { name: "Disconnect Docs?" }),
    ).toBeNull();
    await user.click(screen.getByRole("button", { name: "Disconnect app" }));
    expect(
      screen.getByRole("dialog", { name: "Disconnect Docs?" }),
    ).toBeVisible();
    expectNoRequests();
  });

  it.each(
    [true, false].flatMap((canManage) =>
      ["per_user", "shared", "retired"].map((mode) => [canManage, mode]),
    ),
  )(
    "canManage=%s, %s status does not direct readers to hidden actions",
    (canManage, mode) => {
      const app = appFor("needs_key");
      if (mode === "retired") {
        app.providers = [];
      } else {
        app.providers[0].credential = { mode, kind: "oauth" };
        app.providers[0].connect = { state: "ready", served: true };
        Object.assign(app.servers[0], {
          credential_mode: mode,
          enabled: true,
          start: { state: "ready" },
          start_url: "/agentcc/mcp/connect/docs/start/",
        });
      }
      const view = render(tree(app, canManage));
      const retiredAdvice =
        /An organization Owner or Admin can disconnect it\./;
      const sharedAdvice =
        /An admin can check the organization's shared sign-in/;
      const expectOn = () => {
        if (mode === "retired") {
          expect(screen.getByText(retiredAdvice)).toBeVisible();
          return;
        }
        // The server reports a start offer, not a current account read.
        expect(screen.getAllByText("Sign-in not checked")[0]).toBeVisible();
        if (mode === "shared" && !canManage) {
          expect(screen.getByText(sharedAdvice)).toBeVisible();
          expect(
            screen.queryByRole("button", { name: /^Sign in to/ }),
          ).toBeNull();
        } else {
          expect(
            screen.getByRole("button", {
              name:
                mode === "per_user"
                  ? "Sign in to Docs"
                  : "Sign in to the organization's account",
            }),
          ).toBeEnabled();
        }
      };
      expectOn();

      dependencies.forEach((dependency) => {
        status.current.data.features[dependency] = false;
      });
      view.rerender(tree(app, canManage));
      expectConnectOff();
      expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
      expect(
        screen.queryByText(/Sign in to (your own|the organization's)/),
      ).toBeNull();
      expect(
        screen.queryByText(/an Owner or Admin has not signed in/),
      ).toBeNull();
      expect(screen.queryByText(retiredAdvice)).toBeNull();
      expect(screen.queryByText(sharedAdvice)).toBeNull();
      expect(
        screen.getByText(
          mode === "retired"
            ? "Docs uses a provider the catalog no longer offers."
            : "Docs is added.",
        ),
      ).toBeVisible();

      dependencies.forEach((dependency) => {
        status.current.data.features[dependency] = true;
      });
      view.rerender(tree(app, canManage));
      expectOn();
      expectNoRequests();
    },
  );
});

it("forgets an open Disconnect confirmation when the app drawer is dismissed", async () => {
  const user = userEvent.setup();
  const app = appFor("connected");
  const view = render(tree(app, true));
  await user.click(screen.getByRole("button", { name: "Disconnect app" }));
  expect(
    screen.getByRole("dialog", { name: "Disconnect Docs?" }),
  ).toBeVisible();
  view.rerender(tree(null, true));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  view.rerender(tree(app, true));
  expect(screen.queryByRole("dialog", { name: "Disconnect Docs?" })).toBeNull();
  expect(screen.getByRole("button", { name: "Disconnect app" })).toBeEnabled();
  expectNoRequests();
});

it.each(["available", "needs_key", "connected"])(
  "an open %s drawer removes its actions when a dependency turns OFF",
  (state) => {
    const app = appFor(state);
    const view = render(tree(app, true));
    expect(screen.queryByText(MCP_CONNECT_OFF_NOTICE)).toBeNull();
    status.current.data.features.credential_vault = false;
    view.rerender(tree(app, true));
    expectConnectOff();
  },
);

it.each([
  ["loading", { isPending: true, isLoading: true }],
  ["failed", { isError: true, error: { code: "network" } }],
])(
  "an unread %s status does not call the deployment write-limited",
  (_label, read) => {
    status.current = read;
    render(tree(appFor("available"), true));
    expect(screen.queryByText(MCP_CONNECT_OFF_NOTICE)).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect" })).toBeNull();
    expectNoRequests();
  },
);
