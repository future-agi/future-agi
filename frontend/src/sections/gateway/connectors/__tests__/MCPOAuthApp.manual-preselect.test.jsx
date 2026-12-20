import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  catalogWith,
  slateApp,
  slateProvider,
  slateServer,
  SLATE,
  SLATE_NAME,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// Slack, HubSpot, Asana, Zoom, GitHub remote and BigQuery sign in through MCP
// OAuth discovery but offer no dynamic client registration: the Configure
// OAuth panel must steer the admin to a manual client and link the vendor's
// setup docs.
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
const DOCS = "https://docs.example.test/setup";
const DOCS_LINK = `Open ${SLATE_NAME} docs`;
const APP_SETUP = "https://developer.example.test/apps/new";
// The vendor the slateApp fixture lists (vendor.name).
const VENDOR = "Slate Labs";
const APP_LINK = `Create your ${VENDOR} OAuth app`;
const REASON = `${VENDOR} doesn't offer automatic registration for this connector. Use your organization's own OAuth app.`;
const CLIENT_ID_HELP = `Paste the Client ID from your ${VENDOR} OAuth app.`;
const DISCOVERY_NO_DCR =
  "We found the sign-in settings. This app uses your organization's own OAuth app.";

// credential.help_url is where the admin registers the vendor app (the
// catalog's auth.appRegistration.url); "" until the catalog provides one.
function catalogApp(docsUrl, helpUrl = "") {
  const provider = slateProvider({ connect: { configure_oauth: true } });
  provider.account_modes = ["user", "agent"];
  provider.credential.help_url = helpUrl;
  const app = slateApp({ providers: [provider] });
  app.docs_url = docsUrl;
  return catalogWith(app);
}

function discoveryReturns(dcrSupported) {
  api.post = vi.fn(async (url) => ({
    data: {
      result: url.endsWith("discovery/")
        ? {
            issuer: "https://auth.example.test",
            dcr_supported: dcrSupported,
            registration_host: dcrSupported ? "auth.example.test" : null,
            pkce_s256: true,
            redirect_uri: api.config.redirect_uri,
          }
        : { ...api.config, configured: true },
    },
  }));
}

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
  api.catalog = catalogApp(DOCS);
  api.get = vi.fn(async (url) => ({
    data: url === ROOT ? { result: api.config } : api.catalog,
  }));
  discoveryReturns(true);
});

async function open({ edit = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  if (!edit) return screen.findByRole("dialog");
  if (!api.config.configured)
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
  const panel = await screen.findByRole("region", { name: "OAuth app setup" });
  // Discovery waits under Advanced, collapsed at first: open it.
  const advanced = await screen.findByRole("button", { name: "Advanced" });
  if (advanced.getAttribute("aria-expanded") === "false")
    await userEvent.click(advanced);
  if (api.config.configured) {
    expect(await screen.findByLabelText("Redirect URI")).toHaveValue(
      api.config.redirect_uri,
    );
  }
  return within(panel);
}

async function chooseDcr() {
  await userEvent.click(
    screen.getByRole("radio", {
      name: /Register Future AGI with .* automatically/,
    }),
  );
}

async function confirmRegistration() {
  await userEvent.click(
    await screen.findByRole("button", {
      name: /^Register( and turn on connectors)?$/,
    }),
  );
}

it("keeps a selected manual client and disables DCR when discovery finds no dynamic registration", async () => {
  discoveryReturns(false);
  await open();
  await userEvent.click(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  );
  expect(await screen.findByLabelText("Redirect URI")).toHaveValue(
    api.config.redirect_uri,
  );
  const dcr = screen.getByRole("radio", {
    name: /Register Future AGI with .* automatically/,
  });
  expect(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  ).toBeChecked();
  expect(dcr).not.toBeChecked();
  expect(screen.getByLabelText("Client ID")).toBeInTheDocument();

  await userEvent.click(screen.getByRole("button", { name: "Test discovery" }));
  await screen.findByText(REASON);

  expect(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  ).toBeChecked();
  expect(
    screen.getByRole("radio", {
      name: /Register Future AGI with .* automatically/,
    }),
  ).toBeDisabled();
  expect(screen.getByLabelText("Client ID")).toBeInTheDocument();
  expect(screen.getByLabelText("Client secret")).toBeInTheDocument();
});

it("keeps DCR selected and enabled when discovery finds dynamic registration", async () => {
  await open();
  await chooseDcr();
  await userEvent.click(screen.getByRole("button", { name: "Test discovery" }));
  await screen.findByText(/Automatic registration is available/);

  const dcr = screen.getByRole("radio", {
    name: /Register Future AGI with .* automatically/,
  });
  expect(dcr).toBeChecked();
  expect(dcr).toBeEnabled();
  expect(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  ).not.toBeChecked();
  expect(screen.queryByLabelText("Client ID")).toBeNull();
});

it.each([
  ["an https", DOCS, true],
  ["an http", "http://docs.example.test/setup", false],
  ["no", undefined, false],
])(
  "with %s docs URL, shows the vendor docs link: %s",
  async (_label, docsUrl, shown) => {
    api.catalog = catalogApp(docsUrl);
    const panel = await open();
    const link = panel.queryByRole("link", { name: DOCS_LINK });
    if (!shown) {
      expect(link).toBeNull();
      return;
    }
    expect(link).toHaveAttribute("href", DOCS);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  },
);

it.each([
  [false, true],
  [true, false],
])(
  "after a discovery with dcr_supported %s, shows why to use a manual client: %s",
  async (dcrSupported, shown) => {
    discoveryReturns(dcrSupported);
    await open();
    expect(screen.queryByText(REASON)).toBeNull();

    await userEvent.click(
      screen.getByRole("button", { name: "Test discovery" }),
    );
    await screen.findByText(/We found the sign-in settings/);

    if (shown) expect(screen.getByText(REASON)).toBeInTheDocument();
    else expect(screen.queryByText(REASON)).toBeNull();
  },
);

it("Save with DCR and no discovery runs discovery first and steers to a manual client when there is no dynamic registration", async () => {
  discoveryReturns(false);
  await open();
  await chooseDcr();
  expect(
    screen.getByRole("radio", {
      name: /Register Future AGI with .* automatically/,
    }),
  ).toBeChecked();

  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );
  await screen.findByText(REASON);

  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post.mock.calls[0][0]).toBe(ROOT + "discovery/");
  expect(api.post).not.toHaveBeenCalledWith(
    ROOT,
    expect.anything(),
    expect.anything(),
  );
  expect(
    screen.getByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  ).toBeChecked();
  await waitFor(() => expect(screen.getByLabelText("Client ID")).toHaveFocus());
});

it("Save with DCR and no discovery runs discovery first, then saves DCR once the admin confirms the registration", async () => {
  await open();
  await chooseDcr();

  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );
  expect(
    await screen.findByText("Review automatic registration"),
  ).toBeInTheDocument();
  expect(screen.getByText("auth.example.test")).toBeInTheDocument();
  expect(api.post).toHaveBeenCalledTimes(1);
  await confirmRegistration();

  await waitFor(() =>
    expect(api.post).toHaveBeenCalledWith(
      ROOT,
      expect.objectContaining({
        registration: "dcr",
        discovery_url: URL,
        confirm_registration: true,
        registration_host: "auth.example.test",
      }),
      expect.anything(),
    ),
  );
  expect(api.post).toHaveBeenCalledTimes(2);
  expect(api.post.mock.calls[0][0]).toBe(ROOT + "discovery/");
  expect(api.post.mock.calls[1][1]).not.toHaveProperty("client_secret");
  expect(screen.queryByText(REASON)).toBeNull();
});

it("Save with DCR and no discovery does not save when discovery fails", async () => {
  api.post = vi.fn(async (url) => {
    if (url.endsWith("discovery/")) throw new Error("discovery unavailable");
    return { data: { result: { ...api.config, configured: true } } };
  });
  await open();
  await chooseDcr();

  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );
  await screen.findByText(/^We couldn't find the sign-in settings/);

  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post.mock.calls[0][0]).toBe(ROOT + "discovery/");
  expect(
    screen.getByRole("radio", {
      name: /Register Future AGI with .* automatically/,
    }),
  ).toBeChecked();
  expect(screen.queryByText(REASON)).toBeNull();
});

// Only someone who can register the app sees it, and only until it is
// configured; so does the setup's docs link. A member reads no OAuth setup.
it.each([1, 3])(
  "at role %s, shows no OAuth setup and no create-app link",
  async (level) => {
    org.level = level;
    api.catalog = catalogApp(DOCS, APP_SETUP);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <HelmetProvider>
        <QueryClientProvider client={client}>
          <IntegrationsSection />
        </QueryClientProvider>
      </HelmetProvider>,
    );
    await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
    expect(
      await screen.findByText("An admin needs to connect this app"),
    ).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(screen.queryByRole("link", { name: APP_LINK })).toBeNull();
    expect(screen.getByRole("link", { name: DOCS_LINK })).toHaveAttribute(
      "href",
      DOCS,
    );
  },
);

it.each([
  ["an https", 8, false, true, APP_SETUP],
  ["an https", 8, true, false, APP_SETUP],
  ["an http", 8, false, false, "http://developer.example.test/apps/new"],
  ["an empty", 8, false, false, ""],
])(
  "with %s app registration URL at role %s, configured %s, shows the create-app link: %s",
  async (_label, level, configured, shown, helpUrl) => {
    org.level = level;
    api.config = { ...api.config, configured };
    api.catalog = catalogApp(DOCS, helpUrl);
    if (configured) {
      const overview = within(await open({ edit: false }));
      expect(await overview.findByText("OAuth app configured")).toBeVisible();
      expect(overview.getAllByRole("link", { name: DOCS_LINK })).toHaveLength(
        1,
      );
      expect(overview.queryByRole("link", { name: APP_LINK })).toBeNull();
      expect(
        overview.queryByRole("button", { name: "Set up sign-in" }),
      ).toBeNull();
      return;
    }
    const panel = await open();
    const docsLink = panel.getByRole("link", { name: DOCS_LINK });
    expect(docsLink).toBeVisible();
    const link = panel.queryByRole("link", { name: APP_LINK });
    if (!shown) {
      expect(link).toBeNull();
      return;
    }
    expect(link).toHaveAttribute("href", APP_SETUP);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(docsLink).toHaveAttribute("href", DOCS);
    expect(link).not.toBe(docsLink);
  },
);

it("names the app in the create-app link when the catalog lists no vendor", async () => {
  api.catalog = catalogApp(DOCS, APP_SETUP);
  delete api.catalog.results.find((app) => app.id === SLATE).vendor;
  await open();
  expect(
    screen.getByRole("link", { name: `Create your ${SLATE_NAME} OAuth app` }),
  ).toHaveAttribute("href", APP_SETUP);
  expect(screen.queryByRole("link", { name: APP_LINK })).toBeNull();
});

it("after a discovery without dynamic registration, says what to do once, under the registration choice", async () => {
  discoveryReturns(false);
  await open();
  await userEvent.click(screen.getByRole("button", { name: "Test discovery" }));

  expect(await screen.findByText(DISCOVERY_NO_DCR)).toBeInTheDocument();
  expect(screen.queryByText(/Automatic registration unavailable/)).toBeNull();
  expect(screen.getByText(REASON)).toBeInTheDocument();
  expect(screen.getAllByText(REASON)).toHaveLength(1);
});

it("points the Client ID field at the vendor OAuth app and the Redirect URI", async () => {
  await open();
  await chooseDcr();
  expect(screen.queryByText(CLIENT_ID_HELP)).toBeNull();

  await userEvent.click(
    screen.getByLabelText("Use your organization's own OAuth app"),
  );

  const helper = screen.getByText(CLIENT_ID_HELP);
  expect(
    screen.getByLabelText("Client ID").getAttribute("aria-describedby"),
  ).toBe(helper.id);
});

it("describes the registration group with the reason when automatic registration is unavailable", async () => {
  discoveryReturns(false);
  await open();
  await userEvent.click(screen.getByRole("button", { name: "Test discovery" }));

  const reason = await screen.findByText(REASON);
  expect(
    screen.getByRole("radiogroup", { name: "Client registration" }),
  ).toHaveAccessibleDescription(reason.textContent);
  expect(screen.getByLabelText("Client ID")).toHaveAccessibleDescription(
    CLIENT_ID_HELP,
  );
});

it("Save with DCR and no discovery moves focus to the discovery-failed alert when discovery fails", async () => {
  api.post = vi.fn(async (url) => {
    if (url.endsWith("discovery/")) throw new Error("discovery unavailable");
    return { data: { result: { ...api.config, configured: true } } };
  });
  await open();
  await chooseDcr();

  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );

  const failed = await screen.findByText(
    /^We couldn't find the sign-in settings/,
  );
  const alert = failed.closest('[role="alert"]');
  expect(alert).not.toBeNull();
  await waitFor(() => expect(alert).toContainElement(document.activeElement));
});

// Every failure the panel reports moves focus to its notice, so the admin
// sees and hears it wherever they were in the panel.
const DISCOVERY_FAILED =
  "We couldn't find the sign-in settings. Check the server address and try again. If someone else manages this deployment, ask them to check certificate trust.";
const SAVE_FAILED =
  "Check the OAuth app details and enter the client secret again.";
const NOT_SYNCED =
  "We're waiting for the gateway to confirm this setup before you can sign in.";
const SIGN_IN_FAILED = "Sign-in couldn't start. Try again.";

function discoveryFails() {
  api.post = vi.fn(async (url) => {
    if (url.endsWith("discovery/")) throw new Error("discovery unavailable");
    return { data: { result: { ...api.config, configured: true } } };
  });
}

// The notice with exactly this text, once its alert has focus.
async function focusedNotice(text) {
  const message = await screen.findByText(text);
  const alert = message.closest('[role="alert"]');
  expect(alert).not.toBeNull();
  await waitFor(() => expect(alert).toContainElement(document.activeElement));
  return alert;
}

it("a failed Test discovery moves focus to the discovery-failed alert, which does not say Not saved", async () => {
  discoveryFails();
  await open();

  await userEvent.click(screen.getByRole("button", { name: "Test discovery" }));

  await focusedNotice(DISCOVERY_FAILED);
  expect(screen.queryByText(/Not saved\./)).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post.mock.calls[0][0]).toBe(ROOT + "discovery/");
});

it("a review discovery failure focuses the notice without describing a save", async () => {
  discoveryFails();
  await open();
  await chooseDcr();

  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );

  await focusedNotice(DISCOVERY_FAILED);
  expect(screen.queryByText("OAuth app not saved.")).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(1);
});

it("a failed Save still clears the secret and moves focus to the notice that says to re-enter it", async () => {
  api.post = vi.fn(async () => {
    throw { code: "oauth_configuration_refused", statusCode: 400 };
  });
  await open();
  await userEvent.click(
    screen.getByLabelText("Use your organization's own OAuth app"),
  );
  fireEvent.change(screen.getByLabelText("Client ID"), {
    target: { value: "synthetic-client" },
  });
  fireEvent.change(screen.getByLabelText("Client secret"), {
    target: { value: "synthetic-client-secret-for-unit-tests" },
  });

  await userEvent.click(screen.getByRole("button", { name: "Save OAuth app" }));

  await focusedNotice(SAVE_FAILED);
  expect(screen.getByText("OAuth app not saved.")).toBeVisible();
  expect(screen.getByLabelText("Client secret")).toHaveValue("");
  expect(screen.getByRole("button", { name: "Save OAuth app" })).toBeDisabled();
  expect(api.post).toHaveBeenCalledTimes(1);
});

it("a save the gateway has not picked up yet moves focus to its warning", async () => {
  api.post = vi.fn(async (url) => ({
    data: {
      result: url.endsWith("discovery/")
        ? {
            dcr_supported: true,
            pkce_s256: true,
            registration_host: "auth.example.test",
          }
        : { ...api.config, configured: true, gateway_synced: false },
    },
  }));
  await open();
  await chooseDcr();

  await userEvent.click(
    screen.getByRole("button", { name: "Review registration" }),
  );
  await confirmRegistration();

  await focusedNotice(NOT_SYNCED);
  expect(api.post).toHaveBeenCalledTimes(2);
  api.config = { ...api.config, configured: true, mode: "shared" };
  api.get.mockClear();
  await userEvent.click(
    await screen.findByRole("button", { name: "Check again" }),
  );
  await focusedNotice(
    "The gateway didn't confirm the last save. We can't tell whether it has confirmed the current setup.",
  );
  expect(
    await screen.findByText("Gateway confirmation is not available here."),
  ).toBeVisible();
  expect(
    screen.queryByRole("button", { name: /^(Try signing in|Sign in to)/ }),
  ).toBeNull();
  expect(api.get.mock.calls.filter(([url]) => url === ROOT)).toHaveLength(1);
  expect(api.post).toHaveBeenCalledTimes(2);
});

function reportConfiguredStart() {
  api.config = { ...api.config, configured: true };
  api.catalog.results.find((app) => app.id === SLATE).servers = [
    slateServer({ start_url: `/agentcc/mcp/connect/${SLATE}/start/` }),
  ];
}

it("a sign-in that could not start moves focus to its alert", async () => {
  reportConfiguredStart();
  api.post = vi.fn(async () => {
    throw new Error("start refused");
  });
  await open({ edit: false });

  await userEvent.click(
    await screen.findByRole("button", { name: `Sign in to ${SLATE_NAME}` }),
  );

  await focusedNotice(SIGN_IN_FAILED);
});

// A refusal's code reaches the admin as words that say what to do, not the
// generic line.
it.each(["oauth_client_refused", "registration_host_changed"])(
  "a sign-in refused with %s asks an admin to set up the vendor's sign-in again",
  async (code) => {
    reportConfiguredStart();
    api.post = vi.fn(async () => {
      throw Object.assign(new Error("start refused"), { code });
    });
    await open({ edit: false });

    await userEvent.click(
      await screen.findByRole("button", { name: `Sign in to ${SLATE_NAME}` }),
    );

    await focusedNotice(
      code === "registration_host_changed"
        ? `Ask an admin to set up ${SLATE_NAME} sign-in again`
        : `${SLATE_NAME} is not accepting this sign-in right now. Try again in a few minutes; if it keeps happening, ask an admin to check ${SLATE_NAME} in OAuth app setup.`,
    );
    expect(screen.queryByText(SIGN_IN_FAILED)).toBeNull();
  },
);
