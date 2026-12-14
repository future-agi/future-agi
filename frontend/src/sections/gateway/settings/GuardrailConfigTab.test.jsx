import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";

import GuardrailConfigTab from "./GuardrailConfigTab";
import { MASK_ACTION_WARNING } from "./guardrailChecks";

vi.mock("src/utils/logger", () => ({
  logger: {
    warn: vi.fn(),
  },
}));

// The card is a plain Section panel now; the nearest ancestor holding a button
// is its header row. A saved card has two buttons (edit and Reset).
const closestWithButton = (el) => {
  let node = el;
  while (node && within(node).queryAllByRole("button").length === 0)
    node = node.parentElement;
  return node;
};
const cardFor = (label) => closestWithButton(screen.getByText(label));
const editCard = (label) =>
  fireEvent.click(within(cardFor(label)).getAllByRole("button")[0]);
const timeoutInput = () =>
  screen.getByRole("spinbutton", { name: "Timeout (ms)" });

describe("GuardrailConfigTab", () => {
  it("shows keyword input and saves keyword-blocklist words", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    const keywordBlocklistLabel = screen.getByText("Keyword Blocklist");
    const keywordBlocklistCard = closestWithButton(keywordBlocklistLabel);

    expect(keywordBlocklistCard).not.toBeNull();

    const editButton = within(keywordBlocklistCard).getByRole("button");
    fireEvent.click(editButton);

    expect(
      await screen.findByText("Configure: Keyword Blocklist"),
    ).toBeInTheDocument();

    const blockedKeywordsInput = screen.getByPlaceholderText(
      "Enter one keyword or phrase per line",
    );

    expect(blockedKeywordsInput).toBeInTheDocument();

    fireEvent.change(blockedKeywordsInput, {
      target: { value: "alpha\nbeta, gamma\nalpha" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onChange).toHaveBeenCalledWith({
      checks: {
        "keyword-blocklist": {
          enabled: true,
          action: "block",
          confidence_threshold: 0.8,
          config: {
            words: ["alpha", "beta", "gamma"],
          },
        },
      },
    });
  });

  it("normalizes existing checks arrays before saving new checks", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab
        guardrails={{
          checks: [
            {
              name: "pii-detector",
              enabled: true,
              action: "block",
              config: { entities: ["EMAIL_ADDRESS"] },
            },
          ],
        }}
        onChange={onChange}
      />,
    );

    const keywordBlocklistLabel = screen.getByText("Keyword Blocklist");
    const keywordBlocklistCard = closestWithButton(keywordBlocklistLabel);

    expect(keywordBlocklistCard).not.toBeNull();

    const editButton = within(keywordBlocklistCard).getByRole("button");
    fireEvent.click(editButton);

    const blockedKeywordsInput = await screen.findByPlaceholderText(
      "Enter one keyword or phrase per line",
    );
    fireEvent.change(blockedKeywordsInput, {
      target: { value: "browser_guardrail_keyword" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    const saved = onChange.mock.calls.at(-1)[0];
    expect(saved.checks["0"]).toBeUndefined();
    expect(saved.checks["pii-detection"]).toMatchObject({
      name: "pii-detector",
      _originalName: "pii-detector",
      enabled: true,
    });
    expect(saved.checks["keyword-blocklist"].config.words).toEqual([
      "browser_guardrail_keyword",
    ]);
  });
});

describe("GuardrailConfigTab saved Mask rule under an alias key", () => {
  // The backend accepts pii-detector as the same check as pii-detection.
  const savedRule = {
    enabled: true,
    action: "mask",
    confidence_threshold: 0.6,
    config: { remediation: "mask" },
  };
  const guardrails = { checks: { "pii-detector": savedRule } };

  it("shows the rule on its card with the Mask warning", () => {
    render(<GuardrailConfigTab guardrails={guardrails} onChange={vi.fn()} />);

    const card = cardFor("PII Detection");
    expect(within(card).getByRole("checkbox")).toBeChecked();
    expect(within(card).getByText("Custom")).toBeInTheDocument();
    expect(screen.getByText("Action: mask")).toBeInTheDocument();
    expect(screen.getByText(MASK_ACTION_WARNING)).toBeInTheDocument();
  });

  it("opens the saved action and saves one entry under the original key", async () => {
    const onChange = vi.fn();
    render(<GuardrailConfigTab guardrails={guardrails} onChange={onChange} />);

    editCard("PII Detection");
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("combobox", { name: "Action" }),
    ).toHaveTextContent("Mask");
    expect(within(dialog).getByText(MASK_ACTION_WARNING)).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0][0]).toEqual({
      checks: { "pii-detector": savedRule },
    });
  });

  it("switches the rule off under its original key", () => {
    const onChange = vi.fn();
    render(<GuardrailConfigTab guardrails={guardrails} onChange={onChange} />);

    fireEvent.click(within(cardFor("PII Detection")).getByRole("checkbox"));

    expect(onChange).toHaveBeenCalledWith({
      checks: { "pii-detector": { ...savedRule, enabled: false } },
    });
  });

  it("resets the rule under its original key", () => {
    const onChange = vi.fn();
    render(<GuardrailConfigTab guardrails={guardrails} onChange={onChange} />);

    fireEvent.click(
      within(cardFor("PII Detection")).getByRole("button", { name: "Reset" }),
    );

    expect(onChange).toHaveBeenCalledWith({ checks: {} });
  });

  it("shows no Mask warning for a supported action", () => {
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: { "pii-detector": { ...savedRule, action: "log" } },
        }}
        onChange={vi.fn()}
      />,
    );

    expect(screen.getByText("Action: log")).toBeInTheDocument();
    expect(screen.queryByText(MASK_ACTION_WARNING)).toBeNull();
  });
});

describe("GuardrailConfigTab timeout", () => {
  it.each([
    ["no timeout", {}],
    ["a cleared timeout_ms", { timeout_ms: 0 }],
    ["an empty timeout_ms", { timeout_ms: "" }],
    ["a null timeout_ms", { timeout_ms: null }],
    ["a cleared timeoutMs", { timeoutMs: 0 }],
    ["an empty timeoutMs", { timeoutMs: "" }],
  ])("shows the gateway default for %s", (_, settings) => {
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {}, ...settings }}
        onChange={vi.fn()}
      />,
    );

    expect(timeoutInput().value).toBe("");
    expect(screen.getByText("Gateway default")).toBeInTheDocument();
  });

  it.each([
    ["timeout_ms", { timeout_ms: 2500 }],
    ["timeoutMs", { timeoutMs: 2500 }],
  ])("shows a saved %s override", (_, settings) => {
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {}, ...settings }}
        onChange={vi.fn()}
      />,
    );

    expect(timeoutInput().value).toBe("2500");
    expect(screen.queryByText("Gateway default")).toBeNull();
  });

  it("writes a timeout only when the field is edited", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.change(timeoutInput(), { target: { value: "1500" } });

    expect(onChange).toHaveBeenCalledWith({ checks: {}, timeout_ms: 1500 });
  });

  it.each([
    ["emptied", ""],
    ["set to 0", "0"],
  ])("unsets a timeout when the field is %s", (_, value) => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {}, timeoutMs: 2500 }}
        onChange={onChange}
      />,
    );

    fireEvent.change(timeoutInput(), { target: { value } });

    expect(onChange).toHaveBeenCalledWith({ checks: {} });
  });

  it("sends a camelCase timeout as the field shows it after another change", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {}, timeoutMs: 1500 }}
        onChange={onChange}
      />,
    );

    fireEvent.click(screen.getByRole("checkbox", { name: "Fail Open" }));

    expect(onChange).toHaveBeenCalledWith({
      checks: {},
      timeout_ms: 1500,
      fail_open: true,
    });
  });

  it("keeps a list entry's threshold when only the timeout changes", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: [
            {
              name: "pii-detector",
              enabled: true,
              action: "block",
              threshold: 0.3,
            },
          ],
        }}
        onChange={onChange}
      />,
    );
    expect(screen.getByText("Threshold: 0.30")).toBeInTheDocument();

    fireEvent.change(timeoutInput(), { target: { value: "1200" } });

    const saved = onChange.mock.calls.at(-1)[0];
    expect(saved.timeout_ms).toBe(1200);
    expect(saved.checks["pii-detection"]).toMatchObject({
      _originalName: "pii-detector",
      confidence_threshold: 0.3,
    });
    expect(saved.checks["pii-detection"]).not.toHaveProperty("threshold");
  });
});

describe("GuardrailConfigTab contract-clean check payloads", () => {
  it("omits top-level provider when toggling or configuring model/partner/tool checks", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "lakera-guard": {
              enabled: false,
              action: "block",
              confidence_threshold: 0.8,
              provider: "lakera",
              config: { api_key: "existing-key" },
            },
          },
        }}
        onChange={onChange}
      />,
    );

    // Toggle Tool Permissions on -> no top-level provider field
    fireEvent.click(within(cardFor("Tool Permissions")).getByRole("checkbox"));
    const afterToggle = onChange.mock.calls.at(-1)[0];
    expect(afterToggle.checks["tool-permissions"]).toEqual({
      action: "block",
      confidence_threshold: 0.8,
      enabled: true,
    });
    expect(afterToggle.checks["tool-permissions"]).not.toHaveProperty("provider");

    // Toggle legacy Lakera check -> strips legacy top-level provider
    fireEvent.click(within(cardFor("Lakera Guard")).getByRole("checkbox"));
    const afterLakeraToggle = onChange.mock.calls.at(-1)[0];
    expect(afterLakeraToggle.checks["lakera-guard"]).not.toHaveProperty(
      "provider",
    );
    expect(afterLakeraToggle.checks["lakera-guard"].enabled).toBe(true);

    // Configure Tool Permissions via modal -> no top-level provider field
    editCard("Tool Permissions");
    const dialog = await screen.findByRole("dialog");
    const toolsInput = within(dialog).getByLabelText(/Tool Patterns/i);
    fireEvent.change(toolsInput, { target: { value: "file_*, db_write" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    const afterModalSave = onChange.mock.calls.at(-1)[0];
    expect(afterModalSave.checks["tool-permissions"]).toEqual({
      enabled: true,
      action: "block",
      confidence_threshold: 0.8,
      config: {
        mode: "denylist",
        tools: "file_*, db_write",
        apply_to: "both",
      },
    });
    expect(afterModalSave.checks["tool-permissions"]).not.toHaveProperty(
      "provider",
    );
  });

  it("shows provider summary for saved config.provider without top-level provider", () => {
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "tool-permissions": {
              enabled: true,
              action: "block",
              confidence_threshold: 0.8,
              config: { mode: "denylist", tools: "file_*" },
            },
          },
        }}
        onChange={vi.fn()}
      />,
    );

    expect(within(cardFor("Tool Permissions").parentElement).getByText("tool_permission")).toBeInTheDocument();
  });
});

// OME-2646: the gateway contract refuses a top-level `provider` on a check
// ("Extra inputs are not permitted"), so nothing the tab builds may carry one.
describe("GuardrailConfigTab checks carry no top-level provider", () => {
  const lastChecks = (onChange) => onChange.mock.lastCall[0].checks;

  it.each(["Tool Permissions", "MCP Security", "Lakera Guard"])(
    "turns %s on without a provider key",
    (label) => {
      const onChange = vi.fn();
      render(
        <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
      );

      fireEvent.click(within(cardFor(label)).getByRole("checkbox"));

      const [check] = Object.values(lastChecks(onChange));
      expect(check).toEqual({
        action: "block",
        confidence_threshold: 0.8,
        enabled: true,
      });
    },
  );

  it("saves a configured partner check without a provider key", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    editCard("Lakera Guard");
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/API Key/), {
      target: { value: "test-key" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    const check = lastChecks(onChange)["lakera-guard"];
    expect(check).not.toHaveProperty("provider");
    expect(check.enabled).toBe(true);
    expect(check.config.api_key).toBe("test-key");
  });

  it("drops a provider key an older draft saved when the check is toggled", () => {
    const onChange = vi.fn();
    const stored = {
      enabled: true,
      action: "warn",
      confidence_threshold: 0.7,
      provider: "mcp_security",
    };
    render(
      <GuardrailConfigTab
        guardrails={{ checks: { "mcp-security": stored } }}
        onChange={onChange}
      />,
    );

    fireEvent.click(within(cardFor("MCP Security")).getByRole("checkbox"));

    expect(lastChecks(onChange)["mcp-security"]).toEqual({
      enabled: false,
      action: "warn",
      confidence_threshold: 0.7,
    });
  });
});
