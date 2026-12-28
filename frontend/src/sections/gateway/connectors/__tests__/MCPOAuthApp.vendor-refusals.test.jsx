import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import {
  catalogWith,
  slateApp,
  slateProvider,
  SLATE,
} from "../__fixtures__/sign-in";
import IntegrationsSection from "../IntegrationsSection";

// What an admin reads when the vendor, not our API, stands in the way of a
// sign-in: it admits approved apps only, it refuses to register Future AGI, it
// doesn't send people back to this address, or it is busy.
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

function catalogOf(auth) {
  const provider = slateProvider({ connect: { configure_oauth: true } });
  provider.account_modes = ["user", "agent"];
  if (auth) provider.auth = auth;
  return catalogWith(slateApp({ providers: [provider] }));
}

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
  api.catalog = catalogOf();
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
});

async function open() {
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
  await userEvent.click(
    await screen.findByRole("button", { name: "Set up sign-in" }),
  );
  await screen.findByRole("heading", { name: "Set up sign-in" });
  return screen.findByRole("dialog");
}

const REGISTRATION_OFF =
  "Some vendors can register Future AGI by themselves. That is off on this deployment; your operator can turn it on.";
const PROGRAM = "https://slate-mail.example.com/clients";
const APPROVED_ONLY =
  /lets people sign in only through apps that it has approved/;

// Discovery answers; the save, or discovery itself, is refused with `code`.
function refuse(code, at = "save") {
  const answers = api.post;
  api.post = vi.fn(async (url) => {
    if (url.endsWith("discovery/") === (at === "discovery"))
      throw Object.assign(new Error("The API's own words"), {
        code,
        statusCode: 502,
      });
    return answers(url);
  });
}

async function register(drawer) {
  await userEvent.click(within(drawer).getByRole("radio", { name: DCR }));
  await userEvent.click(
    within(drawer).getByRole("button", { name: "Review registration" }),
  );
}

it("says before the setup that the vendor admits approved apps only, and where it approves them", async () => {
  api.catalog = catalogOf({
    kind: "oauth2",
    clientApproval: { required: true, url: PROGRAM },
  });
  const drawer = await open();
  const note = await within(drawer).findByText(APPROVED_ONLY);
  expect(note).toHaveTextContent(
    `${VENDOR} lets people sign in only through apps that it has approved. Setting up sign-in here doesn't ask for that approval.`,
  );
  expect(
    within(drawer).getByRole("link", { name: `How ${VENDOR} approves apps` }),
  ).toHaveAttribute("href", PROGRAM);
});

it.each([
  ["asks for no approval", { kind: "oauth2" }],
  [
    "has approved Future AGI",
    {
      kind: "oauth2",
      clientApproval: {
        required: true,
        approvedAt: "2026-12-01",
        url: PROGRAM,
      },
    },
  ],
])("says nothing of approval for a vendor that %s", async (_label, auth) => {
  api.catalog = catalogOf(auth);
  const drawer = await open();
  await within(drawer).findByLabelText("Client ID");
  expect(within(drawer).queryByText(APPROVED_ONLY)).toBeNull();
});

it("links no approval page whose address is not https", async () => {
  api.catalog = catalogOf({
    kind: "oauth2",
    clientApproval: {
      required: true,
      url: "http://slate-mail.example.com/clients",
    },
  });
  const drawer = await open();
  await within(drawer).findByText(APPROVED_ONLY);
  expect(
    within(drawer).queryByRole("link", { name: `How ${VENDOR} approves apps` }),
  ).toBeNull();
});

it("offers the own app only, and says why, where vendors may not register us by themselves", async () => {
  api.config = {
    ...api.config,
    registration: "manual",
    app_registration_off: true,
  };
  const drawer = await open();
  expect(await within(drawer).findByLabelText("Client ID")).toBeVisible();
  expect(within(drawer).queryByRole("radio", { name: DCR })).toBeNull();
  expect(within(drawer).getByText(REGISTRATION_OFF)).toBeVisible();
});

it.each([
  ["lets vendors register us by themselves", { registration: "dcr" }],
  ["has an app that takes the own OAuth app only", { registration: "manual" }],
])("says nothing of that where the deployment %s", async (_label, config) => {
  api.config = { ...api.config, ...config, app_registration_off: false };
  const drawer = await open();
  await within(drawer).findByLabelText("Client ID");
  expect(within(drawer).queryByText(REGISTRATION_OFF)).toBeNull();
});

it.each([
  ["app_registration_off", REGISTRATION_OFF],
  [
    "oauth_client_unavailable",
    `${VENDOR} didn't register Future AGI. It may admit only apps that it has approved. Use your organization's own OAuth app.`,
  ],
  [
    "redirect_not_accepted",
    `${VENDOR} doesn't send people back to this deployment's address, so nobody could finish signing in. Vendors often accept public https addresses only. Ask whoever runs this deployment to give it one.`,
  ],
  [
    "vendor_busy",
    `${VENDOR} isn't answering right now. Try again in a few minutes.`,
  ],
])(
  "says that nothing was saved, and why, when the registration ends in %s",
  async (code, words) => {
    refuse(code);
    const drawer = await open();
    await register(drawer);
    await userEvent.click(
      await screen.findByRole("button", {
        name: /^Register( and turn on connectors)?$/,
      }),
    );
    const said = await within(drawer).findByText(words);
    expect(said).toHaveFocus();
    expect(within(drawer).getByText("OAuth app not saved.")).toBeVisible();
    expect(
      within(drawer).queryByText(/couldn't confirm whether the OAuth app/),
    ).toBeNull();
    expect(within(drawer).queryByText(/The API's own words/)).toBeNull();
  },
);

it("asks to try again later, not to check the address, when a busy vendor does not describe its sign-in", async () => {
  refuse("vendor_busy", "discovery");
  const drawer = await open();
  await register(drawer);
  const said = await within(drawer).findByText(
    `${VENDOR} isn't answering right now. Try again in a few minutes.`,
  );
  expect(said).toHaveFocus();
  expect(within(drawer).queryByText(/Check the server address/)).toBeNull();
  expect(api.post.mock.calls.map(([url]) => url)).toEqual([
    `${ROOT}discovery/`,
  ]);
});
