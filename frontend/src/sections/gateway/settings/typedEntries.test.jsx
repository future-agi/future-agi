import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";
import { orgConfigSections } from "./orgConfigSections";
import { budgetField, unfinishedEntry, withTypedEntries } from "./typedEntries";

// An entry typed into a list of the editor and not added: it is saved with the
// rest, or the save stops with a sentence. It never goes without a word.
// The editor sends what differs from the stored config.

const { post, get, stub, models } = vi.hoisted(() => ({
  models: { offered: [] },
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
      providers: (id) => `/agentcc/gateways/${id}/providers/`,
      apiKeys: "/agentcc/api-keys/",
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
  useAvailableModels: () => models.offered,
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

const press = (name) => fireEvent.click(screen.getByRole("button", { name }));
const choose = async (label, option) => {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: label }));
  fireEvent.click(await screen.findByRole("option", { name: option }));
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
  models.offered = ["gpt-5-mini", "gpt-5.2"];
  get.mockImplementation(async (url) => ({
    data: {
      result: url.endsWith("/providers/")
        ? { providers: [{ id: "openai", pushed: true, models: ["gpt-5.2"] }] }
        : {},
    },
  }));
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

describe("a typed entry of the other tabs that was not added", () => {
  const ROUTING = {
    organization: "org-a",
    version: 1,
    routing: {
      circuit_breaker: { enabled: true, on_status_codes: [500] },
      retry: { enabled: true },
    },
  };

  it.each([
    [0, "429", "circuit_breaker", [500, 429], "circuit breaker"],
    [1, " 503 ", "retry", [503], "retry"],
  ])(
    "is saved as a status code, field %i, and a wrong one stops the save",
    async (nth, code, section, stored, title) => {
      const onClose = open("routing", ROUTING);
      type("Status code", "4o9", nth);
      const sentence = `Give the ${title} status code in Routing a number from 400 to 599, or clear it.`;
      expect(screen.getByText(sentence)).toBeInTheDocument();
      expect(screen.getByText("Use error status codes from 400 to 599.")).toBeInTheDocument();
      expect(save()).toBeDisabled();
      type("Status code", "200", nth);
      expect(screen.getByText(sentence)).toBeInTheDocument();
      expect(save()).toBeDisabled();
      expect(post).not.toHaveBeenCalled();
      type("Status code", code, nth);
      expect(screen.queryByText(sentence)).toBeNull();
      fireEvent.click(save());
      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(sent().routing[section]).toEqual({ on_status_codes: stored });
    },
  );

  it("is saved as a model timeout, once it has a model and a time", async () => {
    const onClose = open("routing", { ...CONFIG, routing: {} });
    type("Timeout", "soon");
    expect(screen.getByText(/a time such as 60s or 2m/)).toBeInTheDocument();
    type("Timeout", "90s");
    expect(
      screen.getByText(/Choose a model for the model timeout/),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();
    press(/^Model timeouts/);
    await choose("Model", "gpt-5.2");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().routing.model_timeouts).toEqual({ "gpt-5.2": "90s" });
  });

  it("is saved as a model mapping, once it has a provider", async () => {
    const onClose = open("model_map");
    type("Model name", "fast");
    expect(
      screen.getByText(
        'Choose a provider for "fast" in Model map, or clear the name.',
      ),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();
    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Configured provider" }),
      ).not.toHaveAttribute("aria-disabled"),
    );
    await choose("Configured provider", /openai/);
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().model_map).toEqual({ fast: "openai" });
  });

  it("stops the save as a model override until it is added and filled in", async () => {
    const onClose = open("model_database");
    type("Add model override", "my-model");
    const sentence =
      '"my-model" in Model database has no value yet. Add it and fill it in, or clear the field.';
    expect(screen.getByText(sentence)).toBeInTheDocument();
    expect(save()).toBeDisabled();
    expect(save()).toHaveAccessibleDescription(sentence);
    fireEvent.click(screen.getByRole("tab", { name: "Security" }));
    type("IP or CIDR", "203.0.113.7");
    fireEvent.click(screen.getByRole("tab", { name: "Model database" }));
    expect(screen.getByLabelText("Add model override")).toHaveValue("my-model");
    press("Add override");
    expect(screen.queryByText(sentence)).toBeNull();
    type("Max output tokens", "4096");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().model_database.overrides).toEqual({
      "my-model": { max_output_tokens: 4096 },
    });
    expect(sent().ip_acl).toEqual({ allow: ["203.0.113.7"] });
  });

  it("stops the save as a custom price until it is added and filled in", async () => {
    const onClose = open("budgets", {
      ...CONFIG,
      cost_tracking: {
        enabled: true,
        custom_pricing: { listed: { input_per_mtok: 3, output_per_mtok: 9 } },
      },
    });
    type("Model", "listed");
    press("Add");
    expect(screen.getByLabelText("Input $/MTok")).toHaveValue(3);
    type("Model", "my-model");
    const sentence = /"my-model" in Budgets > Custom pricing has no price yet/;
    expect(screen.getByText(sentence)).toBeInTheDocument();
    expect(save()).toBeDisabled();
    press("Add");
    expect(screen.queryByText(sentence)).toBeNull();
    type("Input $/MTok", "2", 1);
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().cost_tracking.custom_pricing).toEqual({
      "my-model": { input_per_mtok: 2, output_per_mtok: 0 },
    });
  });

  it("stops the save as an alert channel and as a name with a budget", () => {
    open("alerting", {
      ...CONFIG,
      alerting: { enabled: true, channels: [] },
      budgets: { enabled: true, teams: { alpha: { limit: 5 } } },
    });
    type("Channel name", "ops");
    expect(
      screen.getByText(/"ops" in Alerting > .* has no address yet/),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();
    type("Channel name", "");
    fireEvent.click(screen.getByRole("tab", { name: "Budgets" }));
    type("Team name", "beta");
    expect(
      screen.getByText(/"beta" in Budgets > Team budgets has no limit/),
    ).toBeInTheDocument();
    type("Team name", "");
    press("Team budgets");
    press("Add model limit");
    type("Model", "gpt-5.2");
    expect(
      screen.getByText(/"gpt-5.2" in Budgets > .* > alpha has no limit/),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();
    type("Model", "");
    expect(save()).toBeEnabled();
  });
});

const remove = async (user, name) => {
  await user.click(screen.getByRole("button", { name }));
  await user.click(
    within(await screen.findByRole("dialog", { name: /Remove/ })).getByRole(
      "button",
      { name: /Remove/ },
    ),
  );
  // The window is out of reach until the question has closed.
  await screen.findByRole("button", { name: "Save and activate" });
  expect(screen.queryByRole("button", { name })).toBeNull();
};

// Chrome sends one Enter to the text field and to the list of suggestions.
describe("a model that was added with Enter and removed again", () => {
  const COSTS = { ...CONFIG, cost_tracking: { enabled: true } };
  const TEAM = {
    ...CONFIG,
    budgets: { enabled: true, teams: { alpha: { limit: 5 } } },
  };

  it.each([
    ["model_map", CONFIG, "Model name", "Remove model mapping fast"],
    [
      "model_database",
      CONFIG,
      "Add model override",
      "Remove model override fast",
    ],
    ["budgets", COSTS, "Model", "Remove custom pricing fast"],
    ["budgets", TEAM, "Model", "Remove model limit fast"],
  ])("stays removed: %s, %#", async (tab, config, label, removal) => {
    const user = userEvent.setup();
    const onClose = open(tab, config);
    if (tab === "model_map") {
      await waitFor(() =>
        expect(
          screen.getByRole("combobox", { name: "Configured provider" }),
        ).not.toHaveAttribute("aria-disabled"),
      );
      await choose("Configured provider", /openai/);
    }
    if (config === TEAM) {
      press("Team budgets");
      press("Add model limit");
    }
    await user.type(screen.getByLabelText(label), "fast{Enter}");
    await remove(user, removal);
    if (config !== TEAM) expect(screen.getByLabelText(label)).toHaveValue("");
    expect(save()).toBeEnabled();
    await user.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(JSON.stringify(post.mock.calls)).not.toContain("fast");
  });

  it("takes the marked suggestion with Enter, not the half-typed text", async () => {
    const user = userEvent.setup();
    open("budgets", COSTS);
    const field = screen.getByLabelText("Model");
    await user.type(field, "gpt-5{ArrowDown}{Enter}");
    expect(field).toHaveValue("gpt-5-mini");
    expect(screen.queryByRole("button", { name: /Remove custom/ })).toBeNull();
    await user.type(field, "{Enter}");
    expect(
      screen.getByRole("button", { name: "Remove custom pricing gpt-5-mini" }),
    ).toBeInTheDocument();
    expect(field).toHaveValue("");
  });
});

describe("a fallback that was chosen and not added", () => {
  it("is saved at the end of its chain, and can be taken back", async () => {
    const onClose = open("routing", {
      ...CONFIG,
      routing: { model_fallbacks: { a: ["b"], c: ["d"] } },
    });
    await choose("New fallback for a", "gpt-5.2");
    await choose("New fallback for c", "gpt-5-mini");
    await choose("New fallback for c", "None");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().routing.model_fallbacks).toEqual({ a: ["b", "gpt-5.2"] });
  });
});

// The list of models can change while the window is open.
describe("a chosen model that is no longer offered", () => {
  const offer = (offered) => {
    models.offered = offered;
    type("Change note", `${offered.length} models`);
  };
  const CHAINS = {
    ...CONFIG,
    routing: { model_fallbacks: { a: ["b"] } },
  };

  it.each([
    ["New fallback for a", () => {}],
    ["Model", () => press(/^Model timeouts/)],
  ])("is emptied, and not saved unseen: %s", async (label, start) => {
    const onClose = open("routing", CHAINS);
    start();
    await choose(label, "gpt-5.2");
    if (label === "Model") type("Timeout", "90s");
    const field = () => screen.getByRole("combobox", { name: label });
    expect(field()).toHaveTextContent("gpt-5.2");
    offer(["gpt-5-mini"]);
    await waitFor(() => expect(field()).not.toHaveTextContent("gpt-5.2"));
    if (label === "Model") {
      expect(save()).toBeDisabled();
      type("Timeout", "");
    }
    offer(["gpt-5-mini", "gpt-5.2"]);
    expect(field()).not.toHaveTextContent("gpt-5.2");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(JSON.stringify(post.mock.calls)).not.toContain("gpt-5.2");
  });

  it("stays and shows while there is no list of models", async () => {
    const onClose = open("routing", CHAINS);
    await choose("New fallback for a", "gpt-5.2");
    offer([]);
    expect(
      screen.getByRole("combobox", { name: "New fallback for a" }),
    ).toHaveTextContent("gpt-5.2");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().routing.model_fallbacks).toEqual({ a: ["b", "gpt-5.2"] });
  });
});

describe("what was typed for an entry that is removed", () => {
  it("goes with a fallback chain", async () => {
    const user = userEvent.setup();
    const onClose = open("routing", {
      ...CONFIG,
      routing: { model_fallbacks: { "gpt-5-mini": ["b"] } },
    });
    await choose("New fallback for gpt-5-mini", "gpt-5.2");
    await remove(user, "Remove fallback chain gpt-5-mini");
    press("Add fallback chain");
    expect(
      screen.getByRole("combobox", { name: "New fallback for gpt-5-mini" }),
    ).not.toHaveTextContent("gpt-5.2");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(JSON.stringify(post.mock.calls)).not.toContain("gpt-5.2");
  });

  it("goes with a budget entry", async () => {
    const user = userEvent.setup();
    open("budgets", {
      ...CONFIG,
      budgets: { enabled: true, teams: { alpha: { limit: 5 } } },
    });
    press("Team budgets");
    press("Add model limit");
    type("Model", "half-model");
    expect(save()).toBeDisabled();
    await remove(user, "Remove team budget alpha");
    type("Team name", "alpha");
    press("Add");
    expect(screen.queryByLabelText("Model")).toBeNull();
    expect(save()).toBeEnabled();
  });
});

describe("the sentence that says why Save is off", () => {
  it("comes into a part of the page that screen readers follow", () => {
    open("budgets", { ...CONFIG, budgets: { enabled: true } });
    const status = within(save().parentElement).getByRole("status");
    expect(status).toBeEmptyDOMElement();
    press("Team budgets");
    type("Team name", "beta");
    expect(status).toHaveTextContent(/"beta" in Budgets > Team budgets/);
    type("Team name", "");
    expect(status).toBeEmptyDOMElement();
  });

  it("names a model limit whose section is open again after another tab", () => {
    open("budgets", {
      ...CONFIG,
      budgets: { enabled: true, teams: { alpha: { limit: 5 } } },
    });
    const section = () => screen.getByRole("button", { name: "Team budgets" });
    expect(section()).toHaveAttribute("aria-expanded", "false");
    press("Team budgets");
    press("Add model limit");
    type("Model", "half-model");
    fireEvent.click(screen.getByRole("tab", { name: "Security" }));
    fireEvent.click(screen.getByRole("tab", { name: "Budgets" }));
    expect(section()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Model")).toHaveValue("half-model");
  });
});

describe("alert channels as other writers store them", () => {
  it.each([
    [{ ops: { type: "webhook", url: "https://hooks.example/a" } }],
    [[null, { name: "ops", type: "webhook", url: "https://hooks.example/a" }]],
  ])("open the editor: %j", async (channels) => {
    open("routing", { ...CONFIG, alerting: { enabled: true, channels } });
    expect(save()).toBeEnabled();
    fireEvent.click(screen.getByRole("tab", { name: "Alerting" }));
    expect(
      screen.getByRole("button", { name: "Remove alert channel ops" }),
    ).toBeInTheDocument();
    type("Channel name", "ops");
    expect(save()).toBeEnabled();
    type("Channel name", "night");
    expect(save()).toBeDisabled();
  });
});

describe("what a typed entry still needs", () => {
  const DRAFT = {
    routing: { model_timeouts: { "gpt-5.2": "60s" } },
    model_map: { fast: "openai" },
    budgets: { enabled: false, teams: { alpha: {} } },
    cost_tracking: { enabled: false },
    model_database: { overrides: { mine: {} } },
  };

  it.each([
    [{}, null],
    [{ timeoutModel: "gpt-5.2" }, /Give "gpt-5.2" .* a time such as 60s or 2m/],
    [{ mapProvider: "openai" }, /Type a model name for the mapping/],
    [
      { mapModel: "fast", mapProvider: "azure" },
      /"fast" has a provider in Model map already/,
    ],
  ])("is said: %j", (typed, sentence) => {
    const said = unfinishedEntry(DRAFT, typed);
    if (sentence) expect(said).toMatch(sentence);
    else expect(said).toBeNull();
    expect(withTypedEntries(DRAFT, typed)).toBe(DRAFT);
  });

  it("is nothing for a name that is listed, or a field that is not shown", () => {
    const typed = {
      breakerCode: "abc",
      mapModel: "fast",
      override: "mine",
      pricedModel: "my-model",
      channel: "ops",
      [budgetField("teams")]: "beta",
      [budgetField("teams", "removed")]: "gpt-5.2",
    };
    expect(unfinishedEntry(DRAFT, typed)).toBeNull();
    expect(withTypedEntries(DRAFT, typed)).toBe(DRAFT);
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
