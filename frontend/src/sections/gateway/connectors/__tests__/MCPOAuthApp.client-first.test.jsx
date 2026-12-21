import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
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

// An admin setting up an app's OAuth sign-in can keep automatic registration
// or choose "Manual client" (the organization's own OAuth app). The manual client's
// Client ID, secret and Redirect URI (with a copy action) sit under that
// choice; discovery waits under a collapsed Advanced. Saving with automatic
// registration is described the same way before and after: "Saving registers
// Future AGI as an app with <vendor>", then "Future AGI is registered with
// <vendor>".
const { api, org } = vi.hoisted(() => ({ api: {}, org: { level: 8 } }));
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
const REDIRECT = "https://api.example.test/agentcc/mcp/connect/callback/";
const VENDOR = "Slate Labs";
const HOST = "register.slate-auth.example.test";
const DCR = `Register Future AGI with ${VENDOR} automatically`;
const SAVING = `Check whether ${VENDOR} supports automatic registration. Nothing is registered until you confirm.`;
const OTHER_NAMES = [/\bDCR\b/, /Dynamic/i, /Connecting registers/];
const writeText = vi.fn(async () => {});

beforeEach(() => {
  org.level = 8;
  // The host an admin confirms is kept for the browser tab; each test is a
  // tab of its own.
  window.sessionStorage.clear();
  api.config = {
    configured: false,
    mode: "per_user",
    registration: "dcr",
    has_secret: false,
    redirect_uri: REDIRECT,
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
            registration_host: HOST,
            pkce_s256: true,
            redirect_uri: REDIRECT,
          }
        : { ...api.config, configured: true },
    },
  }));
  writeText.mockClear();
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});

afterEach(() => {
  delete navigator.clipboard;
});

async function open() {
  const configured = api.config.configured;
  if (configured) {
    api.catalog.results.find((app) => app.id === SLATE).servers = [
      slateServer({ start_url: `/agentcc/mcp/connect/${SLATE}/start/` }),
    ];
  }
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
  if (!configured) {
    await userEvent.click(
      await screen.findByRole("button", { name: "Set up sign-in" }),
    );
    await screen.findByRole("heading", { name: "Set up sign-in" });
  }
  return screen.findByRole("dialog");
}

// True when `a` comes before `b` in the document.
const before = (a, b) =>
  Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

it("puts the client choice first, with the Redirect URI, Client ID and secret under Manual client", async () => {
  const drawer = await open();
  const manual = await within(drawer).findByRole("radio", {
    name: "Use your organization's own OAuth app",
  });
  await userEvent.click(manual);
  expect(manual).toBeChecked();
  const redirect = within(drawer).getByLabelText("Redirect URI");
  expect(redirect).toHaveValue(REDIRECT);
  const clientId = within(drawer).getByLabelText("Client ID");
  const secret = within(drawer).getByLabelText("Client secret");
  const mode = within(drawer).getByRole("radio", { name: "Per-user accounts" });
  expect(before(manual, redirect)).toBe(true);
  expect(before(redirect, clientId)).toBe(true);
  expect(before(clientId, secret)).toBe(true);
  // The client choice comes ahead of the account mode too.
  expect(before(manual, mode)).toBe(true);
});

it("copies the Redirect URI", async () => {
  const drawer = await open();
  await userEvent.click(
    await within(drawer).findByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  );
  await userEvent.click(
    await within(drawer).findByRole("button", { name: "Copy redirect URI" }),
  );
  expect(writeText).toHaveBeenCalledWith(REDIRECT);
  expect(within(drawer).getByText("Copied")).toBeVisible();
});

it("keeps discovery under an Advanced section that starts collapsed", async () => {
  const drawer = await open();
  await userEvent.click(
    await within(drawer).findByRole("radio", {
      name: "Use your organization's own OAuth app",
    }),
  );
  const advanced = await within(drawer).findByRole("button", {
    name: "Advanced",
  });
  expect(advanced).toHaveAttribute("aria-expanded", "false");
  expect(within(drawer).queryByLabelText("Discovery URL")).toBeNull();
  expect(
    within(drawer).queryByRole("button", { name: "Test discovery" }),
  ).toBeNull();
  expect(
    within(drawer).getByText("Discovery URL and Test discovery"),
  ).toBeVisible();
  // Everything needed to save stays in view while it is collapsed.
  expect(within(drawer).getByLabelText("Client ID")).toBeVisible();
  expect(
    within(drawer).getByRole("button", { name: "Save OAuth app" }),
  ).toBeVisible();

  await userEvent.click(advanced);
  expect(advanced).toHaveAttribute("aria-expanded", "true");
  expect(within(drawer).getByLabelText("Discovery URL")).toHaveValue(URL);
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Test discovery" }),
  );
  expect(
    await within(drawer).findByText(
      "We found the sign-in settings. Automatic registration is available.",
    ),
  ).toBeVisible();
});

it("opens Advanced and focuses the notice when review discovery fails", async () => {
  api.post = vi.fn(async (url) => {
    if (url.endsWith("discovery/")) throw new Error("discovery unavailable");
    return { data: { result: { ...api.config, configured: true } } };
  });
  const drawer = await open();
  const advanced = await within(drawer).findByRole("button", {
    name: "Advanced",
  });
  expect(advanced).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(within(drawer).getByRole("radio", { name: DCR }));
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Review registration" }),
  );
  expect(
    await within(drawer).findByText(/^We couldn't find the sign-in settings/),
  ).toHaveFocus();
  expect(within(drawer).queryByText(/OAuth app not saved/)).toBeNull();
  expect(advanced).toHaveAttribute("aria-expanded", "true");
  expect(within(drawer).getByLabelText("Discovery URL")).toHaveValue(URL);
});

it("explains that automatic registration is a possibility and asks first", async () => {
  const drawer = await open();
  await userEvent.click(
    await within(drawer).findByRole("radio", { name: DCR }),
  );
  expect(within(drawer).getByText(SAVING)).toBeVisible();
  // Automatic registration needs no client of the organization's own.
  expect(within(drawer).queryByLabelText("Client ID")).toBeNull();
  expect(within(drawer).queryByLabelText("Redirect URI")).toBeNull();
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Advanced" }),
  );
  for (const name of OTHER_NAMES) expect(drawer.textContent).not.toMatch(name);
});

it("says after saving that Future AGI is registered with the vendor at the host the admin confirmed", async () => {
  const drawer = await open();
  await userEvent.click(
    await within(drawer).findByRole("radio", { name: DCR }),
  );
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Review registration" }),
  );
  const confirm = await screen.findByRole("dialog", {
    name: "Review automatic registration",
  });
  expect(within(confirm).getByText(VENDOR)).toBeVisible();
  expect(within(confirm).getByText(HOST)).toBeVisible();
  await userEvent.click(
    within(confirm).getByRole("button", {
      name: /^Register( and turn on connectors)?$/,
    }),
  );
  await userEvent.click(
    await within(drawer).findByRole("button", { name: "Advanced" }),
  );
  expect(
    await within(drawer).findByText(
      `Registered Future AGI with ${VENDOR} at ${HOST}.`,
    ),
  ).toBeVisible();
  for (const name of OTHER_NAMES) expect(drawer.textContent).not.toMatch(name);
});

it("says a configured app with automatic registration has Future AGI registered with the vendor", async () => {
  api.config = { ...api.config, configured: true };
  const drawer = await open();
  await userEvent.click(
    await within(drawer).findByRole("button", { name: "Advanced" }),
  );
  expect(
    await within(drawer).findByText(`Registered Future AGI with ${VENDOR}.`),
  ).toBeVisible();
  for (const name of OTHER_NAMES) expect(drawer.textContent).not.toMatch(name);
});

it("names the manual client in a configured app's state", async () => {
  api.config = {
    ...api.config,
    configured: true,
    registration: "manual",
    has_secret: true,
  };
  const drawer = await open();
  await userEvent.click(
    await within(drawer).findByRole("button", { name: "Advanced" }),
  );
  expect(
    await within(drawer).findByText(
      `Set up with your organization's own ${VENDOR} OAuth app.`,
    ),
  ).toBeVisible();
  await waitFor(() =>
    expect(drawer.textContent).not.toMatch(/registered with/),
  );
});
