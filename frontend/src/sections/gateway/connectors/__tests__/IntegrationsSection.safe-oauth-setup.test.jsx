import React from "react";
import { createTheme, getContrastRatio } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  act,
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
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";
import MCPOAuthApp from "../components/MCPOAuthApp";

// Setting up an app's OAuth sign-in opens on the organization's own client.
// Dynamic registration registers Future AGI as an app at the vendor, so it is
// never the default, never sent without a confirmation that names the vendor
// and the registration host, and never offered where the vendor signs in only
// with the organization's own app.
const { api, org } = vi.hoisted(() => ({
  api: {},
  org: { level: 8, id: "org-a" },
}));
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
    currentOrganizationId: org.id,
    selectedOrganization: { id: org.id },
  }),
}));
vi.mock("ag-grid-react", () => import("./ag-grid-mock"));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ROOT = `/agentcc/connectors/apps/${SLATE}/oauth/`;
const URL = "https://mcp.slate-mail.example.com/mcp";
const VENDOR = "Slate Labs";
const HOST = "register.slate-auth.example.test";
const CONFIRM =
  "Future AGI will register as an OAuth app with this vendor and save the setup for your organization.";
const SECRET = "synthetic-client-secret-for-unit-tests";
let client;

// `registration` is what the API reads for an app with no client yet: "manual"
// where the vendor signs in only with the organization's own app, "dcr" where
// dynamic registration is possible.
function setup({ registration = "dcr", configured = false } = {}) {
  org.level = 8;
  org.id = "org-a";
  api.config = {
    configured,
    mode: "per_user",
    registration,
    has_secret: false,
    redirect_uri: "https://api.example.test/agentcc/mcp/connect/callback/",
    discovery_url: URL,
  };
  const provider = slateProvider({ connect: { configure_oauth: true } });
  provider.account_modes = ["user", "agent"];
  api.catalog = catalogWith(
    slateApp({
      providers: [provider],
      servers: configured
        ? [slateServer({ start_url: `/agentcc/mcp/connect/${SLATE}/start/` })]
        : [],
    }),
  );
  api.get = vi.fn(async (url) => ({
    data: url === ROOT ? { result: api.config } : api.catalog,
  }));
  api.post = vi.fn(async (url) => ({
    data: {
      result: url.endsWith("discovery/")
        ? {
            issuer: "https://auth.example.test",
            dcr_supported: registration === "dcr",
            registration_host: registration === "dcr" ? HOST : null,
            pkce_s256: true,
            redirect_uri: api.config.redirect_uri,
          }
        : { ...api.config, configured: true },
    },
  }));
}

async function open({ edit = true } = {}) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <IntegrationsSection />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  await userEvent.click(await screen.findByTestId(`row-${SLATE}`));
  if (edit && !api.config.configured) {
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
    await screen.findByRole("heading", { name: "Set up sign-in" });
  }
  return screen.findByRole("dialog");
}

const posts = () => api.post.mock.calls.filter(([url]) => url === ROOT);

describe("an app that signs in only with the organization's own OAuth app", () => {
  beforeEach(() => setup({ registration: "manual" }));

  it("opens on the manual client with the redirect URI to copy, and offers no dynamic registration", async () => {
    const drawer = await open();
    expect(await within(drawer).findByLabelText("Client ID")).toBeVisible();
    expect(within(drawer).getByLabelText("Client secret")).toBeVisible();
    expect(within(drawer).getByLabelText("Redirect URI")).toHaveValue(
      api.config.redirect_uri,
    );
    expect(
      within(drawer).queryByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    ).toBeNull();
    expect(within(drawer).queryByText(/Dynamic registration/)).toBeNull();
    expect(
      within(drawer).getByLabelText("Redirect URI"),
    ).toHaveAccessibleDescription(
      `Add this exact redirect URI to your OAuth app at ${VENDOR}.`,
    );
  });

  it("saves the client without any confirmation", async () => {
    const drawer = await open();
    await userEvent.type(
      await within(drawer).findByLabelText("Client ID"),
      "synthetic-client",
    );
    await userEvent.type(
      within(drawer).getByLabelText("Client secret"),
      SECRET,
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Save OAuth app" }),
    );
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0][1]).toMatchObject({ registration: "manual" });
    expect(posts()[0][1]).not.toHaveProperty("confirm_registration");
    const receipt = await within(drawer).findByRole("heading", {
      name: "Organization setup: OAuth app configured",
    });
    expect(receipt).toHaveFocus();
    expect(
      within(drawer).getByText("Your sign-in: Sign-in not checked"),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("button", { name: /^Sign in/ }),
    ).toBeNull();
    expect(within(drawer).queryByText("Connected")).toBeNull();
  });
});

describe("an app that can register dynamically", () => {
  beforeEach(() => setup({ registration: "dcr" }));

  it("AT-L-138 selects only the organization's own app on first open", async () => {
    const drawer = await open();
    expect(await within(drawer).findByLabelText("Client ID")).toBeVisible();
    expect(
      within(drawer).getByRole("radio", {
        name: "Use your organization's own OAuth app",
      }),
    ).toBeChecked();
    expect(
      within(drawer).getByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    ).not.toBeChecked();
    expect(posts()).toHaveLength(0);
    expect(api.post).not.toHaveBeenCalled();
  });

  it("asks before registering, naming the vendor and the registration host, and sends nothing until Confirm", async () => {
    const drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    // Discovery runs first (read-only) to learn the host.
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    expect(within(confirm).getByText(CONFIRM)).toBeVisible();
    const vendorRow = within(confirm).getByText("Vendor").parentElement;
    const hostRow =
      within(confirm).getByText("Registration host").parentElement;
    expect(vendorRow.querySelector("dd")).toHaveTextContent(VENDOR);
    expect(hostRow.querySelector("dd")).toHaveTextContent(HOST);
    expect(vendorRow).not.toBe(hostRow);
    expect(api.post.mock.calls.map(([url]) => url)).toEqual([
      ROOT + "discovery/",
    ]);
    expect(posts()).toHaveLength(0);
  });

  it("does not offer confirmation when discovery omits the registration host", async () => {
    api.post.mockResolvedValueOnce({
      data: { result: { dcr_supported: true, registration_host: null } },
    });
    const drawer = within(await open());
    await userEvent.click(
      await drawer.findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    await userEvent.click(
      drawer.getByRole("button", { name: "Review registration" }),
    );
    expect(
      await drawer.findByText(
        "The vendor didn't report a registration address. Check again or use your organization's own OAuth app.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("dialog", { name: "Review automatic registration" }),
    ).toBeNull();
    expect(posts()).toHaveLength(0);
  });

  it("sends nothing when the confirmation is cancelled", async () => {
    const drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.click(
      within(confirm).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Review automatic registration" }),
      ).toBeNull(),
    );
    expect(api.post.mock.calls.map(([url]) => url)).toEqual([
      ROOT + "discovery/",
    ]);
    expect(posts()).toHaveLength(0);
  });

  it("sends the save with an explicit confirmation field only after Confirm", async () => {
    const drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.click(
      within(confirm).getByRole("button", {
        name: /^Register( and turn on connectors)?$/,
      }),
    );
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0][1]).toMatchObject({
      registration: "dcr",
      confirm_registration: true,
      registration_host: HOST,
      discovery_url: URL,
    });
  });

  it("says the registration address changed and asks for a fresh check when the vendor moved it", async () => {
    const real = api.post;
    api.post = vi.fn(async (url, ...rest) => {
      if (url === ROOT)
        throw {
          code: "registration_host_changed",
          message: "server text the console does not show",
        };
      return real(url, ...rest);
    });
    const drawer = await open();
    await userEvent.click(
      within(drawer).getByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.click(
      within(confirm).getByRole("button", {
        name: /^Register( and turn on connectors)?$/,
      }),
    );
    expect(
      await screen.findByText(
        "The vendor's registration address changed. Review the new address before registering.",
      ),
    ).toBeTruthy();
    // The confirmation has closed: the drawer is the page again.
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Review automatic registration" }),
      ).toBeNull(),
    );
    await userEvent.click(
      await within(drawer).findByRole("button", {
        name: "Review registration",
      }),
    );
    // The next Save checks discovery again before asking.
    await waitFor(() =>
      expect(
        api.post.mock.calls.filter(([url]) => url.endsWith("discovery/")),
      ).toHaveLength(2),
    );
  });

  it("sends one registration however many times Register is clicked", async () => {
    const real = api.post;
    let releaseSave;
    const savePending = new Promise((resolve) => {
      releaseSave = resolve;
    });
    api.post = vi.fn(async (url, ...rest) => {
      if (url === ROOT) await savePending;
      const reply = await real(url, ...rest);
      if (url === ROOT) api.config = reply.data.result;
      return reply;
    });
    const drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("radio", {
        name: /Register Future AGI with .* automatically/,
      }),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Review registration" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Review automatic registration",
    });
    await userEvent.dblClick(
      within(confirm).getByRole("button", {
        name: /^Register( and turn on connectors)?$/,
      }),
    );
    expect(posts()).toHaveLength(1);
    await act(async () => releaseSave());
    expect(
      await within(drawer).findByText("OAuth app configured"),
    ).toBeVisible();
    expect(posts()).toHaveLength(1);
  });

  it("says that testing discovery only reads and registers nothing", async () => {
    const drawer = await open();
    // Discovery waits under Advanced, collapsed at first.
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Advanced" }),
    );
    expect(
      await within(drawer).findByText(
        /This checks the sign-in settings. It doesn't register anything or save changes./,
      ),
    ).toBeVisible();
  });
});

describe("a configured app signed in with dynamic registration", () => {
  it("says that saving registered Future AGI with the vendor, never that connecting does", async () => {
    setup({ registration: "dcr", configured: true });
    const drawer = await open({ edit: false });
    expect(
      await within(drawer).findByText(/OAuth app configured/),
    ).toBeVisible();
    // With Sign in showing, what registering did waits under Advanced.
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Advanced" }),
    );
    expect(
      within(drawer).getByText(`Registered Future AGI with ${VENDOR}.`),
    ).toBeVisible();
    // The setup-era intro is gone once the app is registered.
    expect(within(drawer).queryByText(/Register the app first/)).toBeNull();
    expect(within(drawer).queryByText(/Connecting registers/)).toBeNull();
  });

  it("says nothing of registration when the client is the organization's own", async () => {
    setup({ registration: "manual", configured: true });
    const drawer = await open();
    expect(
      await within(drawer).findByText("OAuth app configured"),
    ).toBeVisible();
    expect(within(drawer).queryByText(/registers|registered with/)).toBeNull();
  });
});

describe("a member opening an app whose sign-in is not set up", () => {
  it("is asked to get an admin, with no admin form", async () => {
    setup({ registration: "dcr" });
    org.level = 3;
    client = new QueryClient({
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
    const drawer = await screen.findByRole("dialog");
    expect(
      await within(drawer).findByText("An admin needs to connect this app"),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("heading", { name: "Set up sign-in" }),
    ).toBeNull();
    expect(within(drawer).queryByLabelText("Client ID")).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: "Review registration" }),
    ).toBeNull();
  });
});

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function clientForSetup() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function form({ theme } = {}) {
  client = clientForSetup();
  const provider = {
    ...slateProvider({ connect: { configure_oauth: true } }),
    account_modes: ["user", "agent"],
    url_template: "https://mcp.example.test/{Tenant}",
    url_variables: [{ name: "Tenant", default: "original", pattern: "[a-z]+" }],
  };
  const props = {
    app: slateApp({ providers: [provider] }),
    provider,
    canManage: true,
    mcp: { state: "on" },
  };
  const content = (overrides) => (
    <QueryClientProvider client={client}>
      <MCPOAuthApp {...props} {...overrides} />
    </QueryClientProvider>
  );
  const view = render(content(), { theme });
  return {
    ...props,
    close: () => view.rerender(null),
    update: (overrides) => view.rerender(content(overrides)),
  };
}

const reviewAction = () =>
  screen.findByRole("button", { name: "Review registration" });
const review = () =>
  screen.findByRole("dialog", { name: "Review automatic registration" });
const discoveryResult = (host = HOST) => ({
  data: { result: { dcr_supported: true, registration_host: host } },
});
const setupResult = (fields) => ({
  data: { result: { ...api.config, ...fields } },
});
const useAutomatic = async (user) => {
  await user.click(
    await screen.findByRole("radio", {
      name: /Register Future AGI.*automatically/,
    }),
  );
};
async function enterClient(user) {
  await user.type(await screen.findByLabelText("Client ID"), "example-client");
  await user.type(screen.getByLabelText("Client secret"), SECRET);
}

it("G-169 blocks own-app setup without a redirect and recovers with one read or automatic review", async () => {
  setup();
  api.config.redirect_uri = undefined;
  const user = userEvent.setup();
  form();
  expect(
    await screen.findByText(
      "We don't have a redirect URI to show. Check again before creating the OAuth app.",
    ),
  ).toBeVisible();
  expect(
    screen.queryByRole("button", { name: "Copy redirect URI" }),
  ).toBeNull();
  expect(screen.queryByRole("button", { name: "Save OAuth app" })).toBeNull();
  await user.keyboard("{Enter}");
  await useAutomatic(user);
  await user.click(await reviewAction());
  await user.click(
    within(await review()).getByRole("button", { name: "Cancel" }),
  );
  expect(posts()).toHaveLength(0);
  await user.click(
    await screen.findByRole("radio", {
      name: /Use your organization's own OAuth app/,
    }),
  );
  api.get.mockClear();
  api.config.redirect_uri = "http://localhost:8080/callback/";
  await user.click(await screen.findByRole("button", { name: "Check again" }));
  expect(await screen.findByLabelText("Redirect URI")).toHaveValue(
    api.config.redirect_uri,
  );
  expect(await screen.findByText(/local testing/i)).toBeVisible();
  expect(api.get.mock.calls.map(([url]) => url)).toEqual([ROOT]);
  expect(posts()).toHaveLength(0);
});

it.each(["provider", "variable", "mode", "switch", "org", "app"])(
  "G-171 invalidates both pending and open review when the %s changes",
  async (change) => {
    setup();
    const user = userEvent.setup();
    const { update, app, provider } = form();
    let alternate = false;
    const changeTarget = async () => {
      alternate = !alternate;
      switch (change) {
        case "provider":
          update({
            provider: {
              ...provider,
              id: alternate ? "alternate-oauth" : provider.id,
            },
          });
          break;
        case "variable":
          fireEvent.change(screen.getByRole("textbox", { name: "Tenant" }), {
            target: { value: alternate ? "other" : "original" },
          });
          break;
        case "mode":
          await user.click(
            screen.getByRole("radio", {
              name: alternate ? "Shared account" : "Per-user accounts",
            }),
          );
          break;
        case "switch":
          update({ mcp: { state: alternate ? "off" : "on" } });
          break;
        case "org":
          org.id = alternate ? "org-b" : "org-a";
          update({});
          break;
        default:
          update({ app: { ...app, id: alternate ? "alternate-app" : app.id } });
      }
    };
    api.get.mockImplementation(async () => setupResult());
    const old = deferred();
    api.post.mockReturnValueOnce(old.promise);
    await useAutomatic(user);
    await user.click(await reviewAction());
    await changeTarget();
    await act(() => old.resolve(discoveryResult("stale.example.test")));
    expect(
      screen.queryByRole("dialog", { name: "Review automatic registration" }),
    ).toBeNull();
    await useAutomatic(user);
    const nextReview = await reviewAction();
    expect(nextReview).toBeEnabled();
    fireEvent.click(nextReview);
    const oldRegister = within(await review()).getByRole("button", {
      name: /^Register/,
    });
    // Field changes while the modal is up simulate a changed target supplied by the parent.
    if (change === "variable" || change === "mode") {
      const formRegion = screen.getByRole("region", {
        name: "OAuth app setup",
        hidden: true,
      });
      if (change === "variable") {
        fireEvent.change(within(formRegion).getByLabelText("Tenant"), {
          target: { value: "third" },
        });
      } else {
        fireEvent.click(within(formRegion).getByLabelText("Per-user accounts"));
      }
    } else {
      await changeTarget();
    }
    fireEvent.keyDown(oldRegister, { key: "Enter" });
    fireEvent.click(oldRegister);
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Review automatic registration" }),
      ).toBeNull(),
    );
    expect(
      api.post.mock.calls.every(([url]) => url.endsWith("/discovery/")),
    ).toBe(true);
    expect(screen.queryByText("OAuth app configured")).toBeNull();
    api.post.mockResolvedValueOnce(discoveryResult("current.example.test"));
    await useAutomatic(user);
    await user.click(await reviewAction());
    expect(
      within(await review()).getByText("current.example.test"),
    ).toBeVisible();
  },
);

const unknown =
  "We couldn't confirm whether the OAuth app was saved. Check again before saving.";

it.each([
  [false, false],
  [false, true],
  [true, false],
  [true, true],
])(
  "G-172 checks lost write outcomes without replay (automatic %s, persisted %s)",
  async (automatic, persisted) => {
    setup();
    const user = userEvent.setup();
    const { update, close } = form();
    const lost = deferred();
    if (automatic) {
      await useAutomatic(user);
      await user.click(await reviewAction());
      api.post.mockReturnValueOnce(lost.promise);
      await user.click(
        within(await review()).getByRole("button", { name: "Register" }),
      );
    } else {
      await enterClient(user);
      api.post.mockReturnValueOnce(lost.promise);
      await user.click(screen.getByRole("button", { name: "Save OAuth app" }));
    }
    await act(() => lost.reject(new Error("synthetic lost response")));
    expect(await screen.findByText(unknown)).toHaveFocus();
    expect(screen.queryByText("OAuth app configured")).toBeNull();
    expect(screen.queryByText("OAuth app not saved.")).toBeNull();
    const held = deferred();
    api.get.mockClear();
    api.get.mockReturnValueOnce(held.promise);
    await user.click(
      await screen.findByRole("button", { name: "Check again" }),
    );
    await user.keyboard("{Enter}");
    expect(api.get.mock.calls.map(([url]) => url)).toEqual([ROOT]);
    expect(posts()).toHaveLength(1);
    await act(() => held.reject(new Error("synthetic read refusal")));
    expect(await screen.findByText(unknown)).toBeVisible();
    close();
    update({});
    expect(await screen.findByText(unknown)).toBeVisible();
    api.get.mockResolvedValueOnce(setupResult({ configured: persisted }));
    await user.click(
      await screen.findByRole("button", { name: "Check again" }),
    );
    await waitFor(() => expect(screen.queryByText(unknown)).toBeNull());
    if (persisted)
      expect(await screen.findByText("OAuth app configured")).toBeVisible();
    else
      expect(
        await screen.findByRole("button", { name: "Save OAuth app" }),
      ).toBeDisabled();
    expect(posts()).toHaveLength(1);
  },
);

it.each([8, 3])(
  "G-179 loads and retries only the selected setup (viewer level %s)",
  async (level) => {
    setup();
    org.level = level;
    client = clientForSetup();
    client.setQueryData(
      ["gateway-mcp-oauth-app", org.id, SLATE, "other-provider"],
      {
        configured: true,
      },
    );
    const firstRead = deferred();
    const nextRead = deferred();
    const read = api.get.getMockImplementation();
    let reads = 0;
    api.get.mockImplementation((url) =>
      url === ROOT
        ? ++reads === 1
          ? firstRead.promise
          : nextRead.promise
        : read(url),
    );
    const user = userEvent.setup();
    render(
      <HelmetProvider>
        <QueryClientProvider client={client}>
          <IntegrationsSection />
        </QueryClientProvider>
      </HelmetProvider>,
    );
    await user.click(await screen.findByTestId(`row-${SLATE}`));
    expect(await screen.findByText("Checking sign-in setup…")).toBeVisible();
    expect(screen.getByRole("button", { name: "Close" })).toBeVisible();
    expect(screen.queryByLabelText("Client secret")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Sign in to/ })).toBeNull();
    await act(() => firstRead.reject(new Error("synthetic setup refusal")));
    expect(
      await screen.findByText("Sign-in setup could not be checked."),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Checking sign-in setup…")).toBeVisible();
    expect(reads).toBe(2);
    await act(() => nextRead.resolve(setupResult()));
    if (level === 8) {
      expect(screen.queryByLabelText("Client secret")).toBeNull();
      await user.click(
        await screen.findByRole("button", { name: "Set up sign-in" }),
      );
      expect(await screen.findByLabelText("Client secret")).toBeVisible();
    } else {
      expect(
        await screen.findByText("An admin needs to connect this app"),
      ).toBeVisible();
    }
    expect(api.post).not.toHaveBeenCalled();
  },
);

it.each([undefined, ""])(
  "G-189 refuses review without a reported host (%s) and allows explicit retry",
  async (host) => {
    setup();
    const user = userEvent.setup();
    form();
    api.post.mockResolvedValueOnce(discoveryResult(host ?? null));
    await useAutomatic(user);
    await user.click(await reviewAction());
    expect(
      await screen.findByText(
        "The vendor didn't report a registration address. Check again or use your organization's own OAuth app.",
      ),
    ).toHaveFocus();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("mcp.example.test")).toBeNull();
    expect(posts()).toHaveLength(0);
    await user.click(await reviewAction());
    expect(within(await review()).getByText(HOST)).toBeVisible();
    expect(posts()).toHaveLength(0);
  },
);

it("G-191 focuses a typed changed-host refusal and requires a fresh review", async () => {
  setup();
  const user = userEvent.setup();
  form();
  await useAutomatic(user);
  await user.click(await reviewAction());
  expect(within(await review()).getByText(HOST)).toBeVisible();
  api.post.mockRejectedValueOnce({ code: "registration_host_changed" });
  await user.click(
    within(await review()).getByRole("button", { name: "Register" }),
  );
  expect(
    await screen.findByText(
      "The vendor's registration address changed. Review the new address before registering.",
    ),
  ).toHaveFocus();
  expect(api.post).toHaveBeenCalledTimes(2);
  api.post.mockResolvedValueOnce(discoveryResult("moved.example.test"));
  await user.click(await reviewAction());
  expect(within(await review()).getByText("moved.example.test")).toBeVisible();
  expect(posts()).toHaveLength(1);
});

it.each([
  [false, false],
  [false, undefined],
  [true, false],
  [true, undefined],
])(
  "G-193 a write without configured=true cannot claim setup or enable start (automatic %s, configured %s)",
  async (automatic, configured) => {
    setup();
    const user = userEvent.setup();
    form();
    if (automatic) {
      await useAutomatic(user);
      await user.click(await reviewAction());
      api.post.mockResolvedValueOnce(
        setupResult({
          configured,
          gateway_synced: true,
          registration_host: HOST,
        }),
      );
      await user.click(
        within(await review()).getByRole("button", { name: "Register" }),
      );
    } else {
      await enterClient(user);
      api.post.mockResolvedValueOnce(
        setupResult({ configured, gateway_synced: true }),
      );
      await user.click(screen.getByRole("button", { name: "Save OAuth app" }));
    }
    expect(await screen.findByText(unknown)).toHaveFocus();
    expect(
      screen.queryByText(
        /OAuth app configured|Registered Future AGI|Account saved|Connected/,
      ),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: /^(Sign in|Try signing in)/ }),
    ).toBeNull();
    expect(posts()).toHaveLength(1);
  },
);

it("G-205 keeps the submitted secret out of state, refusals and subsequent requests", async () => {
  setup();
  const user = userEvent.setup();
  form();
  const write = deferred();
  const storage = vi.spyOn(Storage.prototype, "setItem");
  const history = [
    vi.spyOn(window.history, "replaceState"),
    vi.spyOn(window.history, "pushState"),
  ];
  const clipboard = vi.spyOn(navigator.clipboard, "writeText");
  const logs = [
    vi.spyOn(console, "error"),
    vi.spyOn(console, "warn"),
    vi.spyOn(console, "debug"),
  ];
  const visibleState = () =>
    JSON.stringify({
      queries: client
        .getQueryCache()
        .getAll()
        .map(({ queryKey, state }) => [queryKey, state]),
      mutations: client
        .getMutationCache()
        .getAll()
        .map(({ state }) => state),
      text: document.body.textContent,
      url: window.location.href,
      history: history.map((spy) => spy.mock.calls),
      logs: logs.map((spy) => spy.mock.calls),
      storage: storage.mock.calls,
      clipboard: clipboard.mock.calls,
    });
  try {
    await enterClient(user);
    expect(screen.getByLabelText("Client secret")).toHaveAttribute(
      "type",
      "password",
    );
    api.post.mockReturnValueOnce(write.promise);
    await user.click(screen.getByRole("button", { name: "Save OAuth app" }));
    expect(screen.getByLabelText("Client secret")).toHaveValue("");
    expect(visibleState()).not.toContain(SECRET);
    await act(() =>
      write.reject({
        statusCode: 400,
        code: "oauth_configuration_refused",
        error: SECRET,
        config: { data: SECRET },
      }),
    );
    expect(await screen.findByText("OAuth app not saved.")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    await user.click(screen.getByRole("button", { name: "Test discovery" }));
    expect(visibleState()).not.toContain(SECRET);
    expect(
      api.post.mock.calls.filter((call) =>
        JSON.stringify(call).includes(SECRET),
      ),
    ).toEqual(posts());
    expect(posts()).toHaveLength(1);
  } finally {
    [storage, ...history, clipboard, ...logs].forEach((spy) =>
      spy.mockRestore(),
    );
  }
});

it("G-207 treats discovery failure as an address and trust check rather than a diagnosis", async () => {
  setup();
  const user = userEvent.setup();
  form();
  await useAutomatic(user);
  api.post.mockRejectedValueOnce({
    statusCode: 502,
    error: "synthetic TLS refusal",
  });
  await user.click(await reviewAction());
  expect(
    await screen.findByText(
      "We couldn't find the sign-in settings. Check the server address and try again. If someone else manages this deployment, ask them to check certificate trust.",
    ),
  ).toHaveFocus();
  expect(
    screen.queryByText(
      /synthetic TLS refusal|couldn't verify|OAuth app not saved/i,
    ),
  ).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(posts()).toHaveLength(0);
});

it("AT-L-161 focuses the same discovery refusal with a definite save heading only after a write", async () => {
  setup();
  const user = userEvent.setup();
  form();
  const refusal = {
    code: "discovery_failed",
    statusCode: 502,
    error: "synthetic vendor error",
  };
  api.post.mockRejectedValueOnce(refusal);
  await user.click(await screen.findByRole("button", { name: "Advanced" }));
  expect(screen.getByLabelText("Discovery URL")).toHaveAccessibleDescription(
    "We check this server address to find where you sign in and whether automatic registration is available.",
  );
  await user.click(screen.getByRole("button", { name: "Test discovery" }));
  const message = /^We couldn't find the sign-in settings/;
  expect(await screen.findByText(message)).toHaveFocus();
  expect(screen.queryByText("OAuth app not saved.")).toBeNull();
  expect(posts()).toHaveLength(0);

  fireEvent.change(screen.getByLabelText("Client ID"), {
    target: { value: "example-client" },
  });
  fireEvent.change(screen.getByLabelText("Client secret"), {
    target: { value: SECRET },
  });
  api.post.mockRejectedValueOnce(refusal);
  await user.click(screen.getByRole("button", { name: "Save OAuth app" }));
  expect(await screen.findByText("OAuth app not saved.")).toBeVisible();
  expect(screen.getByText(message)).toHaveFocus();
  expect(screen.queryByText(refusal.error)).toBeNull();
  expect(posts()).toHaveLength(1);
});

// A CSS rgba border must be composited before measuring. Comparing its
// unblended RGB channels would pass the default translucent field outline.
function composite(color, fill) {
  if (!color.startsWith("rgba(")) return color;
  const [red, green, blue, opacity] = color.match(/[\d.]+/g).map(Number);
  const background = fill
    .slice(1)
    .match(/../g)
    .map((channel) => Number.parseInt(channel, 16));
  const rgb = [red, green, blue].map((channel, index) =>
    Math.round(opacity * channel + (1 - opacity) * background[index]),
  );
  return `rgb(${rgb.join(", ")})`;
}

it.each(["light", "dark"])(
  "G-407 gives the own-app credential outlines contrast on paper and overlay in %s",
  async (mode) => {
    setup();
    const colors = palette(mode);
    form({ theme: createTheme({ palette: colors }) });
    for (const name of ["Client ID", "Client secret"]) {
      const input = await screen.findByLabelText(name);
      const boundary = input.parentElement.querySelector("fieldset");
      // jsdom cannot apply a pointer pseudo-class, and its computed style
      // ignores selector specificity. Read the matching emitted rules in
      // specificity and source order to exercise both outline states.
      const rules = Array.from(document.styleSheets).flatMap((sheet) =>
        Array.from(sheet.cssRules),
      );
      const strokeFor = (hover) =>
        rules
          .filter((rule) => {
            const selector = rule.selectorText;
            return (
              selector?.includes("MuiOutlinedInput-notchedOutline") &&
              (hover || !selector.includes(":hover")) &&
              rule.style.getPropertyValue("border-color") &&
              boundary.matches(selector.replaceAll(":hover", ""))
            );
          })
          .sort((left, right) => {
            const specificity = (rule) =>
              (rule.selectorText.replaceAll(":not(", "(").match(/[.:]/g) || [])
                .length;
            return specificity(left) - specificity(right);
          })
          .at(-1)
          ?.style.getPropertyValue("border-color");
      const stroke =
        strokeFor(false) || getComputedStyle(boundary).borderTopColor;
      const hoverStroke = strokeFor(true);
      expect(stroke).not.toBe("");
      expect(hoverStroke).toBeTruthy();
      for (const fill of [colors.background.paper, colors.background.overlay]) {
        for (const boundaryColor of [stroke, hoverStroke]) {
          expect(
            getContrastRatio(composite(boundaryColor, fill), fill),
          ).toBeGreaterThanOrEqual(3);
        }
      }
    }
  },
);
