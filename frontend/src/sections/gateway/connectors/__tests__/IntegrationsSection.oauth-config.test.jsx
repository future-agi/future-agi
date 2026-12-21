import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import {
  catalogWith,
  slateApp,
  slateProvider,
  slateServer,
  SLATE,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

const { api, org } = vi.hoisted(() => ({ api: {}, org: { level: 8 } }));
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
  default: {
    get: (...args) => api.get(...args),
    post: (...args) => api.post(...args),
  },
  endpoints: { gateway: { connectorCatalog: "/agentcc/connectors/catalog/" } },
}));
vi.mock("src/sections/gateway/context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
// Configuring a discovered MCP OAuth app is upstream OAuth: these are the
// switch-ON cases; subfeature-flags.test.js pins the default-OFF deployment.
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: {
      enabled: true,
      features: {
        catalog: true,
        credential_vault: true,
        virtual_servers: true,
        upstream_oauth: true,
        connector_oauth_callback_v2: true,
        client_oauth: false,
        k2_apps: false,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    currentOrganizationId: "org-a",
    selectedOrganization: { id: "org-a" },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const URL = "https://mcp.slate-mail.example.com/mcp";
const SECRET = "synthetic-client-secret-for-unit-tests";
let client;

beforeEach(() => {
  org.level = 8;
  api.config = {
    configured: false,
    mode: "per_user",
    registration: "dcr",
    has_secret: false,
    redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
    discovery_url: URL,
  };
  const provider = slateProvider({ connect: { configure_oauth: true } });
  provider.account_modes = ["user", "agent"];
  api.catalog = catalogWith(slateApp({ providers: [provider] }));
  api.get = vi.fn(async (url) => ({
    data: url === ROOT ? { result: api.config } : api.catalog,
  }));
  api.post = vi.fn(async (url) => ({
    data: {
      result: url.endsWith("discovery/")
        ? {
            issuer: "https://auth.example.test",
            dcr_supported: true,
            registration_host: "auth.example.test",
            pkce_s256: true,
            redirect_uri: api.config.redirect_uri,
          }
        : { ...api.config, configured: true },
    },
  }));
});

async function open({ advanced = true } = {}) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  if (!api.config.configured)
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
  await screen.findByRole("heading", {
    name: api.config.configured ? "Sign-in setup" : "Set up sign-in",
  });
  // Discovery waits under Advanced, collapsed at first: open it.
  if (!advanced) return;
  const toggle = await screen.findByRole("button", { name: "Advanced" });
  if (toggle.getAttribute("aria-expanded") === "false")
    await userEvent.click(toggle);
  if (api.config.configured) {
    expect(await screen.findByLabelText("Redirect URI")).toHaveValue(
      api.config.redirect_uri,
    );
  }
}

it("defaults to the organization's own OAuth app and explains the incomplete save", async () => {
  await open({ advanced: false });
  const drawer = within(await screen.findByRole("dialog"));
  const manual = await drawer.findByRole("radio", {
    name: "Use your organization's own OAuth app",
  });
  const automatic = drawer.getByRole("radio", {
    name: "Register Future AGI with Slate Labs automatically",
  });
  expect(manual).toBeChecked();
  expect(automatic).not.toBeChecked();
  expect(drawer.getByLabelText("Redirect URI")).toBeVisible();
  expect(drawer.getByLabelText("Client secret")).toBeVisible();
  const save = drawer.getByRole("button", { name: "Save OAuth app" });
  expect(save).toBeDisabled();
  expect(save).toHaveAccessibleDescription("Enter the Client ID to save.");
  expect(drawer.getByText("Enter the Client ID to save.")).toBeVisible();
  await userEvent.type(drawer.getByLabelText("Client ID"), "example-client");
  expect(save).toBeDisabled();
  expect(save).toHaveAccessibleDescription("Enter the client secret to save.");
  await userEvent.type(drawer.getByLabelText("Client secret"), SECRET);
  expect(save).toBeEnabled();
  expect(api.post).not.toHaveBeenCalled();

  await userEvent.click(automatic);
  expect(
    drawer.getByText(
      /Check whether Slate Labs supports automatic registration/,
    ),
  ).toBeVisible();
  expect(
    drawer.getByRole("button", { name: "Review registration" }),
  ).toBeEnabled();
  expect(
    drawer.getByRole("button", { name: "Review registration" }),
  ).not.toHaveAccessibleDescription();
  for (const field of ["Redirect URI", "Client ID", "Client secret"]) {
    expect(drawer.queryByLabelText(field)).toBeNull();
  }
  expect(api.post).not.toHaveBeenCalled();
});

it("shows the manual client fields when selected, with discovery folded under Advanced", async () => {
  await open({ advanced: false });
  const advanced = await screen.findByRole("button", { name: "Advanced" });
  expect(advanced).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  );
  expect(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  ).toBeChecked();
  expect(
    screen.getByRole("radio", {
      name: /Register Future AGI with .* automatically/,
    }),
  ).not.toBeChecked();
  // What a person needs stays in view.
  expect(await screen.findByLabelText("Redirect URI")).toHaveValue(
    api.config.redirect_uri,
  );
  expect(screen.getByLabelText("Client ID")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Save OAuth app" })).toBeTruthy();
  expect(screen.getByRole("radio", { name: "Shared account" })).toBeTruthy();
  // Folded away, it leaves a short hint and hides the discovery details.
  expect(screen.queryByLabelText("Discovery URL")).toBeNull();
  expect(screen.queryByRole("button", { name: "Test discovery" })).toBeNull();
  expect(screen.getByText("Discovery URL and Test discovery")).toBeTruthy();
  await userEvent.click(advanced);
  expect(advanced).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByLabelText("Discovery URL")).toHaveValue(URL);
  expect(screen.getByRole("button", { name: "Test discovery" })).toBeTruthy();
});

it("tests discovery without saving and registers DCR in shared mode", async () => {
  await open();
  expect(screen.getByLabelText("Discovery URL")).toHaveValue(URL);
  await userEvent.click(screen.getByRole("button", { name: "Test discovery" }));
  await screen.findByText(/We found the sign-in settings/);
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post.mock.calls[0][0]).toBe(ROOT + "discovery/");
  await userEvent.click(screen.getByLabelText("Shared account"));
  await userEvent.click(
    screen.getByRole("radio", {
      name: /Register Future AGI with .* automatically/,
    }),
  );
  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );
  // Registering asks first, naming the vendor and the registration host.
  const dialog = await screen.findByRole("dialog", {
    name: "Review automatic registration",
  });
  expect(within(dialog).getByText("auth.example.test")).toBeTruthy();
  expect(api.post).toHaveBeenCalledTimes(2);
  await userEvent.click(
    within(dialog).getByRole("button", {
      name: /^Register( and turn on connectors)?$/,
    }),
  );
  await waitFor(() =>
    expect(api.post).toHaveBeenCalledWith(
      ROOT,
      expect.objectContaining({
        mode: "shared",
        registration: "dcr",
        confirm_registration: true,
        registration_host: "auth.example.test",
        discovery_url: URL,
      }),
      expect.anything(),
    ),
  );
  expect(api.post.mock.calls[2][1]).not.toHaveProperty("client_secret");
});

it("masks the manual secret and clears it without retaining it in query caches", async () => {
  await open();
  await userEvent.click(
    screen.getByLabelText("Use your organization's own OAuth app"),
  );
  await userEvent.type(screen.getByLabelText("Client ID"), "synthetic-client");
  const field = screen.getByLabelText("Client secret");
  expect(field).toHaveAttribute("type", "password");
  await userEvent.type(field, SECRET);
  await userEvent.click(screen.getByRole("button", { name: "Save OAuth app" }));
  await waitFor(() =>
    expect(api.post).toHaveBeenCalledWith(
      ROOT,
      expect.objectContaining({
        client_secret: SECRET,
        client_id: "synthetic-client",
        registration: "manual",
        mode: "per_user",
      }),
      expect.anything(),
    ),
  );
  expect(screen.queryByDisplayValue(SECRET)).toBeNull();
  expect(JSON.stringify(client.getMutationCache().getAll())).not.toContain(
    SECRET,
  );
  expect(
    JSON.stringify(
      client
        .getQueryCache()
        .getAll()
        .map((q) => q.state),
    ),
  ).not.toContain(SECRET);
});

it("never echoes a failed save's request or response containing the secret", async () => {
  api.post = vi.fn(async () => {
    throw new Error(SECRET);
  });
  await open();
  await userEvent.click(
    screen.getByLabelText("Use your organization's own OAuth app"),
  );
  await userEvent.type(screen.getByLabelText("Client ID"), "synthetic-client");
  await userEvent.type(screen.getByLabelText("Client secret"), SECRET);
  await userEvent.click(screen.getByRole("button", { name: "Save OAuth app" }));
  await screen.findByText(
    "We couldn't confirm whether the OAuth app was saved. Check again before saving.",
  );
  expect(screen.queryByDisplayValue(SECRET)).toBeNull();
  expect(document.body.textContent).not.toContain(SECRET);
});

// A member reads one callout, never the admin's OAuth setup: only a saved
// per-person sign-in, which the member may use, shows the OAuth app panel.
async function openOverview() {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  return screen.findByRole("dialog");
}

it.each([1, 3])(
  "role %s reads one callout, with no OAuth setup or write controls",
  async (level) => {
    org.level = level;
    const drawer = await openOverview();
    expect(
      await within(drawer).findByText("An admin needs to connect this app"),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(within(drawer).queryByLabelText("Redirect URI")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save OAuth app" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Test discovery" })).toBeNull();
    expect(screen.queryByLabelText("Client secret")).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  },
);

it.each([
  [1, false],
  [3, true],
])(
  "role %s reads a saved per_user configuration with sign-in=%s",
  async (level, allowed) => {
    org.level = level;
    api.config = { ...api.config, configured: true, mode: "per_user" };
    api.catalog = catalogWith(
      slateApp({
        providers: [slateProvider({ connect: { configure_oauth: true } })],
        servers: [
          slateServer(
            allowed
              ? { start_url: `/agentcc/mcp/connect/${SLATE}/start/` }
              : {},
          ),
        ],
      }),
    );
    const drawer = await openOverview();
    expect(
      await within(drawer).findByText(/OAuth app configured/),
    ).toBeInTheDocument();
    const button = screen.queryByRole("button", {
      name: "Sign in to Slate Mail",
    });
    if (allowed) {
      expect(button).toBeEnabled();
      // The Sign in button says what comes next; no line repeats it.
      expect(within(drawer).queryByText(/Next: sign in/)).toBeNull();
    } else {
      expect(button).toBeNull();
      expect(
        within(drawer).getByRole("heading", { name: "Organization setup" }),
      ).toBeVisible();
    }
    expect(
      within(drawer).queryByText("An admin needs to connect this app"),
    ).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  },
);

it.each([1, 3])(
  "role %s reads configured shared setup without an admin start action",
  async (level) => {
    org.level = level;
    api.config = { ...api.config, configured: true, mode: "shared" };
    const drawer = within(await openOverview());
    expect(await drawer.findByText("OAuth app configured")).toBeVisible();
    expect(
      drawer.getByText("An admin can check the organization's shared sign-in."),
    ).toBeVisible();
    expect(
      drawer.getAllByRole("button", { name: "Copy link for an admin" }),
    ).toHaveLength(1);
    expect(
      drawer.queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(
      drawer.queryByRole("button", { name: "Sign in to Slate Mail" }),
    ).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  },
);

it("shows saved registration without pretending an account is connected", async () => {
  api.config = {
    ...api.config,
    configured: true,
    has_secret: true,
    registration: "manual",
  };
  const drawer = within(await openOverview());
  expect(await drawer.findByText("OAuth app configured")).toBeVisible();
  expect(
    drawer.queryByRole("button", {
      name: /^(Sign in|Set up sign-in|Save OAuth app)/,
    }),
  ).toBeNull();
  expect(drawer.queryByLabelText("Client secret")).toBeNull();
  expect(drawer.queryByLabelText("Redirect URI")).toBeNull();
  await userEvent.click(
    drawer.getByRole("button", { name: "Advanced details" }),
  );
  expect(drawer.getByLabelText("Redirect URI")).toHaveValue(
    api.config.redirect_uri,
  );
  expect(
    drawer.getByRole("button", { name: "Copy redirect URI" }),
  ).toBeVisible();
  expect(api.post).not.toHaveBeenCalled();
});

// Datadog, GitLab, monday.com and Neon list a key provider, their default,
// next to an MCP OAuth provider. The add endpoint refuses an MCP OAuth
// provider (oauth_configuration_required), so picking it must open its OAuth
// app configuration, and picking the key provider again must bring the key
// form back.
describe("an app with a key provider and an MCP OAuth provider", () => {
  const KEY_PROVIDER = "slate-api-key";
  const KEY_LABEL = "Slate API key";
  // The drawer names every key "API key", whatever the catalog calls it.
  const KEY_FIELD = "API key";

  beforeEach(() => {
    const oauthProvider = slateProvider({ connect: { configure_oauth: true } });
    oauthProvider.account_modes = ["user", "agent"];
    const keyProvider = {
      ...slateProvider({ served: false }),
      id: KEY_PROVIDER,
      catalog_ref: `${SLATE}/${KEY_PROVIDER}@1.0.0`,
      account_modes: ["agent"],
      credential: {
        header_name: "X-Slate-Key",
        help: "",
        help_url: "",
        in: "header",
        kind: "api_key",
        label: KEY_LABEL,
        mode: "shared",
        name: "X-Slate-Key",
      },
    };
    const app = slateApp({ providers: [keyProvider, oauthProvider] });
    app.default_provider = KEY_PROVIDER;
    api.catalog = catalogWith(app);
  });

  // Opens the drawer on the default key provider and returns the drawer.
  async function openMixed() {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <HelmetProvider>
        <QueryClientProvider client={client}>
          <IntegrationsSection />
        </QueryClientProvider>
      </HelmetProvider>,
    );
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    const drawer = await screen.findByRole("dialog");
    expect(
      within(drawer).getByRole("button", { name: "Continue with API key" }),
    ).toBeVisible();
    expect(within(drawer).queryByLabelText(KEY_FIELD)).toBeNull();
    expect(
      within(drawer).queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    return drawer;
  }

  function pick(drawer, name) {
    const choice = within(drawer).getByRole("radiogroup", {
      name: "Connect with",
    });
    return userEvent.click(within(choice).getByRole("radio", { name }));
  }

  it("picking Sign in only previews until the separate setup action opens the form", async () => {
    const drawer = await openMixed();

    const before = window.location.href;
    await pick(drawer, /^Sign in · /);
    expect(window.location.href).toBe(before);
    expect(within(drawer).queryByLabelText("Client ID")).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Set up sign-in" }),
    );
    await within(drawer).findByRole("heading", { name: "Set up sign-in" });
    const toggle = await within(drawer).findByRole("button", {
      name: "Advanced",
    });
    if (toggle.getAttribute("aria-expanded") === "false")
      await userEvent.click(toggle);
    expect(
      within(drawer).getByRole("radio", {
        name: "Register Future AGI with Slate Labs automatically",
      }),
    ).not.toBeChecked();
    expect(
      within(drawer).getByRole("radio", {
        name: "Use your organization's own OAuth app",
      }),
    ).toBeChecked();
    expect(await within(drawer).findByLabelText("Redirect URI")).toHaveValue(
      api.config.redirect_uri,
    );
    // With a manual client selected, Save waits for the client fields.
    await userEvent.type(
      within(drawer).getByLabelText("Client ID"),
      "synthetic-client",
    );
    await userEvent.type(
      within(drawer).getByLabelText("Client secret"),
      SECRET,
    );
    expect(
      within(drawer).getByRole("button", { name: "Save OAuth app" }),
    ).toBeEnabled();
    expect(
      within(drawer).queryByRole("button", { name: "Connect" }),
    ).toBeNull();
    expect(within(drawer).queryByLabelText(KEY_FIELD)).toBeNull();
    expect(api.get).toHaveBeenCalledWith(ROOT, expect.anything());
    expect(api.post).not.toHaveBeenCalled();
  });

  it("identifies the selected method beside its account and tool details", async () => {
    const drawer = await openMixed();
    const access = within(drawer).getByRole("region", {
      name: "Access control",
    });
    const method = within(access).getByText(
      "Selected connection method",
    ).parentElement;
    expect(method).toHaveTextContent("API key");
    expect(
      within(drawer).getByText(
        "With an API key, agents use one shared account.",
      ),
    ).toBeVisible();

    await pick(drawer, /^Sign in · /);

    expect(method).toHaveTextContent("Sign in");
    expect(
      within(drawer).getByText(
        "With personal sign-in, agents use your account.",
      ),
    ).toBeVisible();
  });

  it("picking the key provider again brings its key form back", async () => {
    const drawer = await openMixed();
    await pick(drawer, /^Sign in · /);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Set up sign-in" }),
    );
    await within(drawer).findByRole("heading", { name: "Set up sign-in" });
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Back to overview" }),
    );
    await pick(drawer, /^API key · /);
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: /^(Continue with API key|Enter API key|Continue without a key|Set up sign-in)$/,
      }),
    );

    const field = await within(drawer).findByLabelText(KEY_FIELD);
    const connect = within(drawer).getByRole("button", { name: "Connect" });
    expect(connect).toBeDisabled();
    await userEvent.type(field, "example-key");
    expect(connect).toBeEnabled();
    expect(
      within(drawer).queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  });
});
