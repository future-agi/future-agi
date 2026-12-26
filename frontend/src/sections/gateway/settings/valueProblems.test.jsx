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
import { badCheckTimeout, valueProblem } from "./valueProblems";

// The real editor, with only the HTTP calls mocked.

const { post, get, stub } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  stub: () => ({ default: () => null }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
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
  useAvailableModels: () => ["gpt-5.2"],
}));
vi.mock("./GatewayLogStorage", stub);
vi.mock("../budgets/admission/AdmissionCapEditor", stub);
vi.mock("./ProviderConfigTab", stub);

const HOOK = "https://hooks.example/a";
const MASK = "__encrypted__0123456789abcdef";
const LOG = { name: "dock", type: "log" };
const CONFIG = {
  organization: "org-a",
  version: 1,
  alerting: { enabled: true, channels: [LOG] },
  cost_tracking: {
    enabled: true,
    custom_pricing: { mine: { input_per_mtok: 3, output_per_mtok: 9 } },
  },
  model_database: { overrides: { mine: { pricing: {} } } },
  guardrails: { checks: {} },
  routing: { retry: { enabled: true } },
};
const button = (name) => screen.getByRole("button", { name });
const save = () => button("Save and activate");
const type = (label, value) =>
  fireEvent.change(screen.getAllByLabelText(label)[0], { target: { value } });
const sent = () => post.mock.lastCall[1];

function open(defaultTab, config = CONFIG) {
  const onClose = vi.fn();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const editor = (isOpen) => (
    <QueryClientProvider client={client}>
      <OrgConfigEditor
        open={isOpen}
        onClose={onClose}
        initialConfig={config}
        defaultTab={defaultTab}
      />
    </QueryClientProvider>
  );
  const view = render(editor(true));
  return { onClose, show: (isOpen) => view.rerender(editor(isOpen)) };
}

beforeEach(() => {
  vi.resetAllMocks();
  get.mockResolvedValue({ data: { result: {} } });
  post.mockResolvedValue({
    data: { result: { version: 2, gateway_synced: true } },
  });
});

describe("a value that can only be a mistake", () => {
  it("holds up the save of an alert channel without a URL", async () => {
    const { onClose } = open("alerting");
    type("Channel name", "ops");
    fireEvent.click(button("Add channel"));
    const sentence =
      'Give the alert channel "ops" in Alerting a URL, or remove it.';
    expect(screen.getByText(sentence)).toBeInTheDocument();
    expect(save()).toBeDisabled();
    type("URL", HOOK);
    expect(screen.queryByText(sentence)).toBeNull();
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent().alerting.channels).toEqual([
      LOG,
      { name: "ops", type: "webhook", url: HOOK },
    ]);
  });

  it("does not add an alert channel under a used name", () => {
    open("alerting");
    type("Channel name", " dock ");
    expect(
      screen.getByText("This name is used by another channel."),
    ).toBeInTheDocument();
    fireEvent.click(button("Add channel"));
    fireEvent.keyDown(screen.getByLabelText("Channel name"), { key: "Enter" });
    expect(
      screen.getAllByRole("button", { name: /Remove alert channel/ }),
    ).toHaveLength(1);
  });

  it.each([
    [
      "model_database",
      "Input per token",
      () => fireEvent.click(button(/^mine/)),
      'A price of "mine" in Model database is below zero.',
      "0.000002",
    ],
    [
      "budgets",
      "Input $/MTok",
      () => {},
      'A price of "mine" in Budgets > Custom pricing is below zero.',
      "2",
    ],
    [
      "guardrails",
      "Timeout (ms)",
      () => {},
      "Give the timeout of the checks in Guardrails 100 to 60000 ms, or clear it.",
      "800",
    ],
  ])(
    "holds up the save of a number below zero: %s",
    async (tab, label, start, sentence, good) => {
      const { onClose } = open(tab);
      start();
      type(label, "-0.5");
      expect(screen.getByText(sentence)).toBeInTheDocument();
      expect(screen.getAllByLabelText(label)[0]).toBeInvalid();
      expect(save()).toBeDisabled();
      type(label, good);
      expect(screen.queryByText(sentence)).toBeNull();
      fireEvent.click(save());
      await waitFor(() => expect(onClose).toHaveBeenCalled());
    },
  );
});

describe("a value that is saved already", () => {
  const saved = {
    guardrails: { timeout_ms: -5 },
    alerting: {
      enabled: true,
      channels: [LOG, { ...LOG }, { name: "x", type: "webhook", url: "" }],
    },
    model_database: { overrides: { m: { pricing: { input_per_token: -1 } } } },
    cost_tracking: { customPricing: { m: { input_per_mtok: -1 } } },
  };
  const change = (section, value) =>
    valueProblem({ ...saved, [section]: value }, saved);

  it("holds nothing up until it is changed", () => {
    expect(valueProblem(saved, saved)).toBeNull();
    expect(valueProblem({ ...saved, privacy: {} }, saved)).toBeNull();
    expect(
      change("model_database", {
        overrides: {
          m: { pricing: { input_per_token: -1, output_per_token: 1 } },
        },
      }),
    ).toBeNull();
    expect(
      change("model_database", {
        overrides: { m: { pricing: { input_per_token: -2 } } },
      }),
    ).toMatch(/below zero/);
    expect(
      change("alerting", {
        ...saved.alerting,
        channels: [...saved.alerting.channels, { ...LOG }],
      }),
    ).toMatch(/have the name "dock"/);
  });

  it("is an address that a blank keeps", () => {
    const hook = { name: "ops", type: "slack", url: MASK };
    const before = { alerting: { enabled: true, channels: { ops: hook } } };
    const blank = {
      alerting: { enabled: true, channels: [{ ...hook, url: "" }] },
    };
    expect(valueProblem(blank, before)).toBeNull();
    expect(valueProblem(blank, {})).toMatch(/"ops" in Alerting a URL/);
    expect(
      valueProblem({ alerting: { ...blank.alerting, enabled: false } }, {}),
    ).toBeNull();
  });

  it.each([
    ["", false],
    [undefined, false],
    [100, false],
    [60000, false],
    [99, true],
    [60001, true],
    [0, true],
    [150.5, true],
  ])("a timeout of the checks of %s", (timeout_ms, bad) => {
    expect(badCheckTimeout({ timeout_ms }, { timeout_ms: 800 })).toBe(bad);
  });
});

describe("the retry settings", () => {
  it("show what the gateway takes where nothing is saved", () => {
    open("routing");
    expect(screen.getByLabelText("Max retries")).toHaveValue(2);
    expect(screen.getByLabelText("Max delay")).toHaveValue("10s");
  });
});

describe("closing the window", () => {
  const question = () =>
    screen.findByRole("dialog", { name: "Discard your changes?" });

  it("asks before it throws edits away", async () => {
    const user = userEvent.setup();
    const { onClose } = open("budgets");
    type("Input $/MTok", "4");
    await user.click(button("Cancel"));
    expect(onClose).not.toHaveBeenCalled();
    await user.click(
      within(await question()).getByRole("button", { name: "Keep editing" }),
    );
    await screen.findByRole("button", { name: "Save and activate" });
    expect(screen.getAllByLabelText("Input $/MTok")[0]).toHaveValue(4);
    await user.keyboard("{Escape}");
    await user.click(
      within(await question()).getByRole("button", { name: "Discard changes" }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(post).not.toHaveBeenCalled();
  });

  it("asks also for a half-typed entry", async () => {
    const { onClose } = open("alerting");
    type("Channel name", "ops");
    fireEvent.click(button("Cancel"));
    expect(await question()).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("does not ask without an edit", () => {
    const { onClose } = open("alerting");
    type("Change note", "only a note");
    fireEvent.click(button("Cancel"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("starts the next change without the note of the last one", async () => {
    const { onClose, show } = open("budgets");
    type("Input $/MTok", "4");
    type("Change note", "Market day");
    fireEvent.click(save());
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(JSON.stringify(sent())).toContain("Market day");
    show(false);
    show(true);
    expect(screen.getByLabelText("Change note")).toHaveValue("");
  });

  it("empties the note when a saved change was not applied and it stays open", async () => {
    post.mockResolvedValue({
      data: { result: { version: 2, gateway_synced: false } },
    });
    const { onClose } = open("budgets");
    type("Input $/MTok", "4");
    type("Change note", "Market day");
    fireEvent.click(save());
    await waitFor(() =>
      expect(screen.getByLabelText("Change note")).toHaveValue(""),
    );
    expect(onClose).not.toHaveBeenCalled();
  });
});
