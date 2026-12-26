import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";
import { orgConfigSections } from "./orgConfigSections";

// An entry typed into a list of the editor and not added: it is saved with the
// rest, or the save stops with a sentence. It never goes without a word.
// The editor sends what differs from the stored config.

const { post, get, stub } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  stub: () => ({ default: () => null }),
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
vi.mock("@iconify/react", () => ({ Icon: () => null, addIcon: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", orgLevel: 8 }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("./GatewayLogStorage", stub);
vi.mock("../budgets/admission/AdmissionCapEditor", stub);
vi.mock("./ProviderConfigTab", stub);
vi.mock("./GuardrailConfigTab", stub);

const CONFIG = {
  organization: "org-a",
  version: 1,
  ip_acl: { enabled: true, allow: [], deny: [] },
  tool_policy: { enabled: true, allow: ["search"] },
  privacy: { enabled: true, mode: "patterns" },
  routing: { provider_lock: { enabled: true, allowed_providers: ["openai"] } },
};
const save = () => screen.getByRole("button", { name: "Save and activate" });
const type = (label, value, nth = 0) =>
  fireEvent.change(screen.getAllByLabelText(label)[nth], { target: { value } });
const sent = () => {
  const [, body] = post.mock.lastCall;
  return body;
};

function open(defaultTab = "security", config = CONFIG) {
  const onClose = vi.fn();
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <OrgConfigEditor
        open
        onClose={onClose}
        initialConfig={config}
        defaultTab={defaultTab}
      />
    </QueryClientProvider>,
  );
  return onClose;
}

beforeEach(() => {
  vi.resetAllMocks();
  get.mockResolvedValue({ data: { result: {} } });
  post.mockResolvedValue({
    data: { result: { version: 2, gateway_synced: true } },
  });
});

describe("an entry that was typed and not added", () => {
  it.each([
    [
      "an allowed address",
      "IP or CIDR",
      0,
      "203.0.113.7",
      "ip_acl",
      { allow: ["203.0.113.7"] },
    ],
    [
      "a denied address",
      "IP or CIDR",
      1,
      " 203.0.113.0/24 ",
      "ip_acl",
      { deny: ["203.0.113.0/24"] },
    ],
    [
      "an allowed tool",
      "Tool or function name",
      0,
      "lookup",
      "tool_policy",
      { allow: ["search", "lookup"] },
    ],
    [
      "a denied tool",
      "Tool or function name",
      1,
      "shell",
      "tool_policy",
      { deny: ["shell"] },
    ],
  ])("is saved: %s", async (_name, label, nth, value, section, stored) => {
    const onClose = open();
    type(label, value, nth);
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(post).toHaveBeenCalledTimes(1);
    expect(sent()[section]).toEqual(stored);
  });

  it("is saved with a whole redaction pattern, and stops the save with half of one", async () => {
    const onClose = open();
    type("Pattern name", "order number");
    expect(save()).toBeDisabled();
    expect(
      screen.getByText(
        /Give the redaction pattern in Security a name and a regex/,
      ),
    ).toBeInTheDocument();
    type("Regex pattern", "ORD-[0-9]+");
    expect(screen.queryByText(/Give the redaction pattern/)).toBeNull();
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().privacy.redact_patterns).toEqual([
      { name: "order number", pattern: "ORD-[0-9]+" },
    ]);
  });

  it.each([
    [0, { allowed_providers: ["openai", "anthropic"] }],
    [1, { deny_providers: ["anthropic"] }],
  ])("is saved in the provider lock, field %i", async (nth, lists) => {
    const onClose = open("routing");
    type("Provider name", "anthropic", nth);
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().routing.provider_lock).toEqual(lists);
  });

  it("outlives another tab", async () => {
    const onClose = open();
    type("IP or CIDR", "203.0.113.7");
    fireEvent.click(screen.getByRole("tab", { name: "Routing" }));
    expect(screen.queryByLabelText("IP or CIDR")).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Security" }));
    expect(screen.getAllByLabelText("IP or CIDR")[0]).toHaveValue(
      "203.0.113.7",
    );
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().ip_acl.allow).toEqual(["203.0.113.7"]);
  });

  it("is not added to a rule that was turned off", async () => {
    open();
    type("IP or CIDR", "203.0.113.7");
    fireEvent.click(screen.getByLabelText("Enable IP ACL"));
    fireEvent.click(save());
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(sent().ip_acl).toEqual({ enabled: false });
  });

  it("is in its list when the server refuses it, and not sent twice", async () => {
    post.mockRejectedValueOnce(
      Object.assign(new Error("bad"), { response: { status: 400, data: {} } }),
    );
    open();
    type("IP or CIDR", "203.0.113");
    fireEvent.click(save());
    const chip = await screen.findByRole("button", { name: "203.0.113" });
    expect(chip).toBeInTheDocument();
    expect(screen.getAllByLabelText("IP or CIDR")[0]).toHaveValue("");
    await waitFor(() => expect(save()).toBeEnabled());
    fireEvent.click(save());
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(sent().ip_acl.allow).toEqual(["203.0.113"]);
  });
});

describe("an address rule without an address", () => {
  const NOTE =
    "On, but no address is listed, so everybody with a key may call.";
  it("is called open in the editor until an address is typed", () => {
    open();
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    type("IP or CIDR", "203.0.113.7");
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it.each([
    [{ enabled: true, allow: [], deny: [] }, "On, no address listed", true],
    [{ enabled: true }, "On, no address listed", true],
    [{ enabled: true, allow: ["203.0.113.7"] }, "On", false],
    [{ enabled: true, allow: [], deny: ["203.0.113.7"] }, "On", false],
    [{ enabled: false, allow: [] }, "Off", false],
    [{}, "Not set", false],
  ])("is called open in the list of sections: %j", (ip_acl, saved, open) => {
    const row = orgConfigSections({ ip_acl }, {}).find(
      ({ id }) => id === "ip_acl",
    );
    expect(row.saved).toBe(saved);
    expect(row.reasons.includes(NOTE)).toBe(open);
  });
});
