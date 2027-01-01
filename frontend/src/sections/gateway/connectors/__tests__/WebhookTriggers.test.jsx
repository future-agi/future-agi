import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor, within } from "src/utils/test-utils";

import AppDetailDrawer from "../components/AppDetailDrawer";
import { declaresWebhooks } from "../catalog-model";
import { catalogReadiness } from "../readiness-cutover";

// The webhook setup in a connected app's drawer: the address of each event, and
// its signing secret, ours or the vendor's. Gmail (fetched, not sent) and apps
// without events keep their drawer and ask the API nothing.
const { api, org } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  org: { level: 8 },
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
  default: api,
  endpoints: {
    gateway: {
      connectorAdd: (id) => `/agentcc/connectors/apps/${id}/add/`,
      connectorWebhooks: (id) => `/agentcc/connectors/servers/${id}/webhooks/`,
      mcpCredentials: "/agentcc/mcp/credentials/",
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-hooks",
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
        connector_oauth_callback_v2: true,
      },
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const WEBHOOKS = "/agentcc/connectors/servers/stripe/webhooks/";
const ADDRESS = "https://gateway.example.com/v1/connectors/triggers/";
// Sixty-four characters, as the gateway generates them.
const SECRET = "ab12".repeat(16);
const CHECKOUT = "checkout.session.completed";

function app({ delivery = "webhook", connected = true } = {}) {
  return {
    id: "stripe",
    name: "Stripe",
    description: "Payments.",
    default_provider: "agent-key",
    connected,
    has_triggers: Boolean(delivery),
    providers: [
      {
        id: "agent-key",
        catalog_ref: "stripe/agent-key@1.0.0",
        url_template: "https://mcp.stripe.example/mcp",
        tier: "verified",
        credential: {
          mode: "shared",
          kind: "api_key",
          header_name: "Authorization",
        },
        account_modes: ["agent"],
        tools: [],
        ...(delivery
          ? { triggers: { events: [{ event: CHECKOUT, delivery }] } }
          : {}),
      },
    ],
    servers: connected
      ? [
          {
            server_id: "stripe",
            provider: "agent-key",
            catalog_ref: "stripe/agent-key@1.0.0",
            credential_mode: "shared",
            enabled: true,
            connected: true,
            virtual_server: null,
          },
        ]
      : [],
  };
}

const row = (event, extra = {}) => ({
  event,
  description: `Sent for ${event}.`,
  webhook_url: `${ADDRESS}${event}`,
  secret_mode: "generated",
  has_vendor_secret: false,
  vendor_secret_set_at: null,
  vendor_issued: false,
  health: {
    triggers: 0,
    last_received_at: null,
    last_fired_at: null,
    last_status: null,
  },
  ...extra,
});
const setup = (events, extra = {}) => ({
  data: {
    status: true,
    result: {
      server_id: "stripe",
      personal: false,
      can_manage: true,
      events,
      ...extra,
    },
  },
});

let client;
function show(shown) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const readiness = catalogReadiness(shown, {
    released: true,
    viewer: { orgId: "org-hooks", userId: "viewer" },
  });
  return render(
    <QueryClientProvider client={client}>
      <AppDetailDrawer
        app={shown}
        gatewayId="gw"
        canManage={org.level >= 8}
        canConnect={org.level >= 8}
        upstreamOAuth
        readiness={readiness}
        signInViewerId="viewer"
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
}
const webhookReads = () =>
  api.get.mock.calls.filter(([url]) => String(url).includes("/webhooks/"));
const cached = () =>
  JSON.stringify([
    client
      .getQueryCache()
      .getAll()
      .map((query) => query.state.data),
    client
      .getMutationCache()
      .getAll()
      .map((mutation) => mutation.state),
  ]);

let answer;
let copied;
beforeEach(() => {
  org.level = 8;
  answer = setup([row("push"), row(CHECKOUT, { vendor_issued: true })]);
  api.get.mockImplementation(async (url) => {
    if (url !== WEBHOOKS) return { data: { result: [], results: [] } };
    if (answer instanceof Error) throw answer;
    return answer;
  });
  copied = vi.fn(async () => {});
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function openEvent(event) {
  const user = userEvent.setup();
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: copied },
  });
  await user.click(
    await screen.findByRole("button", { name: `Set up ${event}` }),
  );
  return user;
}

describe("webhook triggers in the drawer", () => {
  it("lists the events and copies the address of one", async () => {
    show(app());
    const user = await openEvent("push");
    expect(screen.getByText("Webhook triggers")).toBeInTheDocument();
    expect(screen.getByText(CHECKOUT, { selector: "p" })).toBeInTheDocument();
    expect(screen.getByLabelText("Webhook endpoint URL")).toHaveValue(
      `${ADDRESS}push`,
    );
    await user.click(screen.getByRole("button", { name: "Copy webhook URL" }));
    expect(copied).toHaveBeenCalledWith(`${ADDRESS}push`);
    expect(screen.getByText("No event received yet.")).toBeInTheDocument();
  });

  it("asks for the generated secret only on a click, and keeps it nowhere", async () => {
    api.post.mockResolvedValue({
      data: { result: { event: "push", secret: SECRET } },
    });
    show(app());
    const user = await openEvent("push");
    expect(api.post).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: "Reveal signing secret" }),
    );
    expect(
      await screen.findByLabelText("Signing secret", { selector: "input" }),
    ).toHaveValue(SECRET);
    expect(api.post).toHaveBeenCalledWith(`${WEBHOOKS}reveal/`, {
      event: "push",
    });
    await user.click(
      screen.getByRole("button", { name: "Copy signing secret" }),
    );
    expect(copied).toHaveBeenCalledWith(SECRET);
    expect(cached()).not.toContain(SECRET);
    expect(
      JSON.stringify({ ...localStorage, ...sessionStorage }),
    ).not.toContain(SECRET);
    await user.click(screen.getByRole("button", { name: "Hide" }));
    expect(screen.queryByDisplayValue(SECRET)).toBeNull();
  });

  it("rotates only after a confirmation", async () => {
    api.post.mockResolvedValue({
      data: { result: { event: "push", secret: SECRET } },
    });
    show(app());
    const user = await openEvent("push");
    await user.click(screen.getByRole("button", { name: "Rotate" }));
    expect(api.post).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("dialog", {
      name: "Rotate this signing secret?",
    });
    await user.click(within(dialog).getByRole("button", { name: "Rotate" }));
    expect(await screen.findByDisplayValue(SECRET)).toBeInTheDocument();
    expect(api.post).toHaveBeenCalledWith(`${WEBHOOKS}rotate/`, {
      event: "push",
    });
  });

  it("saves the vendor's secret, says so, and clears it", async () => {
    const typed = "whsec_test_12345";
    api.put.mockResolvedValue(
      setup([
        row(CHECKOUT, {
          vendor_issued: true,
          secret_mode: "vendor",
          has_vendor_secret: true,
          vendor_secret_set_at: "2026-12-31T10:00:00Z",
        }),
      ]),
    );
    api.delete.mockResolvedValue(
      setup([row(CHECKOUT, { vendor_issued: true })]),
    );
    show(app());
    // Stripe issues its own secret, so this is what it opens with.
    const user = await openEvent(CHECKOUT);
    const field = screen.getByLabelText("Signing secret", {
      selector: "input",
    });
    const save = screen.getByRole("button", { name: "Save" });
    expect(field).toHaveAttribute("type", "password");
    expect(save).toBeDisabled();
    await user.type(field, "short");
    expect(save).toBeDisabled();
    await user.clear(field);
    await user.type(field, typed);
    await user.click(save);
    expect(api.put).toHaveBeenCalledWith(`${WEBHOOKS}vendor-secret/`, {
      event: CHECKOUT,
      secret: typed,
    });
    expect(await screen.findByText("Configured")).toBeInTheDocument();
    expect(screen.queryByDisplayValue(typed)).toBeNull();
    expect(cached()).not.toContain(typed);

    // Beside it, ours is not offered.
    await user.click(screen.getByRole("button", { name: "Future AGI secret" }));
    expect(
      screen.queryByRole("button", { name: "Reveal signing secret" }),
    ).toBeNull();
    await user.click(screen.getByRole("button", { name: "Vendor secret" }));

    await user.click(screen.getByRole("button", { name: "Clear" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Clear this signing secret?",
    });
    await user.click(within(dialog).getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(screen.queryByText("Configured")).toBeNull());
    expect(api.delete).toHaveBeenCalledWith(`${WEBHOOKS}vendor-secret/`, {
      params: { event: CHECKOUT },
    });
  });

  it("shows a refusal without repeating what was typed", async () => {
    const typed = "whsec_refused_1";
    api.put.mockRejectedValue(new Error(`Not accepted: ${typed}`));
    show(app());
    const user = await openEvent(CHECKOUT);
    await user.type(
      screen.getByLabelText("Signing secret", { selector: "input" }),
      typed,
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("The server refused the request."),
    ).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(typed);
  });

  it("gives a member the address and no secret", async () => {
    org.level = 3;
    answer = setup([row("push")], { can_manage: false });
    show(app());
    await openEvent("push");
    expect(screen.getByLabelText("Webhook endpoint URL")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Only an Owner or Admin can see or change the signing secret.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Reveal signing secret" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("says when the deployment has no address the vendor can sign", async () => {
    answer = setup([row("delivered", { webhook_url: null })]);
    show(app());
    await openEvent("delivered");
    expect(
      screen.getByText(/has not set its public gateway address/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Copy webhook URL" }),
    ).toBeNull();
  });

  it("offers another try when the setup cannot be read", async () => {
    answer = new Error("down");
    show(app());
    expect(
      await screen.findByText("Webhook setup could not be loaded."),
    ).toBeInTheDocument();
    answer = setup([row("push")]);
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByText("push", { selector: "p" }),
    ).toBeInTheDocument();
  });

  it("draws nothing while the account is not connected", async () => {
    answer = Object.assign(new Error("Connect this app"), {
      code: "connector_not_connected",
    });
    show(app());
    await waitFor(() => expect(webhookReads()).toHaveLength(1));
    await waitFor(() =>
      expect(screen.queryByText("Webhook triggers")).toBeNull(),
    );
  });

  it.each([
    ["an app whose events are fetched", app({ delivery: "poll" })],
    ["an app without events", app({ delivery: null })],
    ["an app that is not added", app({ connected: false })],
  ])("leaves the drawer of %s as it was", async (_name, shown) => {
    show(shown);
    expect(await screen.findByText("Details")).toBeInTheDocument();
    expect(screen.queryByText("Webhook triggers")).toBeNull();
    expect(webhookReads()).toHaveLength(0);
  });
});

it("reads the catalogue's own shape of trigger declarations", () => {
  expect(declaresWebhooks(app().providers[0])).toBe(true);
  expect(declaresWebhooks(app({ delivery: "poll" }).providers[0])).toBe(false);
  expect(declaresWebhooks(app({ delivery: null }).providers[0])).toBe(false);
  expect(declaresWebhooks(null)).toBe(false);
});
