import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import MCPGuardrailsTab from "./MCPGuardrailsTab";

const mockMutate = vi.fn();
let mockMutationState = {};
const mockFirewallPatchMutate = vi.fn();
let mockFirewallPatchState = {};

let mockOrgLevel = 8;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));
vi.mock("./hooks/useMCPConfig", () => ({
  isMCPGuardrailsChanged: (error) => error?.code === "mcp_guardrails_changed",
  useUpdateMCPGuardrails: () => ({
    mutate: mockMutate,
    isPending: false,
    ...mockMutationState,
  }),
}));
vi.mock("./hooks/useMCPFirewallPatch", () => ({
  useMCPFirewallPatch: () => ({
    mutate: mockFirewallPatchMutate,
    isPending: false,
    ...mockFirewallPatchState,
  }),
}));

// A stored config that still holds the key an older build of this tab wrote.
const storedConfig = {
  mcp: {
    guardrails: {
      enabled: true,
      blocked_tools: ["shell"],
      custom_patterns: ["(?i)password"],
    },
  },
};

describe("MCPGuardrailsTab", () => {
  beforeEach(() => {
    mockMutate.mockClear();
    mockFirewallPatchMutate.mockClear();
    mockOrgLevel = 8;
    mockMutationState = {};
    mockFirewallPatchState = {};
  });

  it("shows the reason when the save is rejected", () => {
    mockMutationState = {
      isError: true,
      error: {
        message:
          "The gateway cannot accept this config. mcp.guardrails.custom_patterns: Extra inputs are not permitted",
      },
    };
    render(
      <MCPGuardrailsTab
        config={storedConfig}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
      />,
    );

    expect(
      screen.getByText(/mcp\.guardrails\.custom_patterns: Extra inputs/),
    ).toBeInTheDocument();
  });

  it("saves only the settings the per-org gateway config has", async () => {
    const user = userEvent.setup();
    render(
      <MCPGuardrailsTab
        config={storedConfig}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
      />,
    );

    // The save button is enabled once the form is dirty.
    await user.click(screen.getByLabelText("Validate tool outputs"));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      config: {
        enabled: true,
        blocked_tools: ["shell"],
        allowed_servers: [],
        validate_inputs: false,
        validate_outputs: true,
        tool_rate_limits: {},
      },
      // What the edit was made on, so that the server can refuse a stale save.
      base: storedConfig.mcp.guardrails,
    });
    expect(mockFirewallPatchMutate).not.toHaveBeenCalled();
  });

  it.each([8, 15])("lets level %s save", async (level) => {
    mockOrgLevel = level;
    const user = userEvent.setup();
    render(
      <MCPGuardrailsTab
        config={storedConfig}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
      />,
    );

    await user.click(screen.getByLabelText("Validate tool outputs"));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(mockMutate).toHaveBeenCalledTimes(1);
  });

  it("does not offer custom injection patterns", () => {
    render(
      <MCPGuardrailsTab
        config={storedConfig}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
      />,
    );

    expect(screen.queryByText("Custom Injection Patterns")).toBeNull();
  });

  const renderTab = (props) =>
    render(
      <MCPGuardrailsTab
        config={storedConfig}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        {...props}
      />,
    );

  it("reads the settings again when someone else changed them", async () => {
    const onReload = vi.fn();
    const conflict = { code: "mcp_guardrails_changed", message: "conflict" };
    mockMutationState = { isError: true, error: conflict };
    mockMutate.mockImplementation((_vars, { onError }) => onError(conflict));
    const user = userEvent.setup();
    renderTab({ onReload });
    expect(screen.getByText(/nothing was saved/)).toBeInTheDocument();
    await user.click(screen.getByLabelText("Validate tool outputs"));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it.each([1, 3])(
    "offers level %i no control that would be refused",
    (level) => {
      mockOrgLevel = level;
      renderTab();
      for (const label of [
        "Enable MCP guardrails",
        "Validate tool outputs",
        "Blocked tools",
        "Tool name",
        "Shadow mode",
        "Enable PII detection",
        "Enable secret redaction",
        "Rule ID",
        "Default max result budget (bytes)",
        "Webhook URL",
      ]) {
        expect(screen.getByLabelText(label)).toBeDisabled();
      }
      expect(
        screen.getByRole("button", { name: "Save guardrails" }),
      ).toBeDisabled();
    },
  );

  it("does not save past a limit that was typed and not added", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(screen.getByLabelText("Validate tool outputs"));
    const save = screen.getByRole("button", { name: "Save guardrails" });
    expect(save).toBeEnabled();
    await user.type(screen.getByLabelText("Tool name"), "github__search");
    expect(save).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent(/Add this limit/);
    await user.type(screen.getByLabelText("Max/min"), "10");
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(save).toBeEnabled();
  });

  it("loads persisted MCP Firewall v2 scanning, policy, flow control, shaping, and webhooks", () => {
    const fullConfig = {
      mcp: {
        guardrails: { enabled: true },
        scanning: {
          descriptions: "block",
          arguments: [
            "prompt-injection",
            "pii-detection:redact",
            "secret-detection:redact",
            "webhook:override:https://fw.acme.com/mcp",
          ],
          results: [
            "prompt-injection",
            "pii-detection:redact",
            "secret-detection:redact",
            "webhook:override:https://fw.acme.com/mcp",
          ],
          shadow: false,
        },
        policy: {
          default_tier: {
            read_only: "allow",
            undeclared: "approve",
            destructive: "deny",
            destructive_prod: "deny",
          },
          rules: [
            {
              id: "guard-external-mail",
              match: { tools: ["gmail__send_*"], env: ["prod"] },
              when: '!args.to.endsWith("@acme.com")',
              action: "approve",
              reason: "External recipients need review",
              shadow: true,
            },
          ],
          combos: [
            {
              id: "exfil-combo",
              sequence: ["gmail__read_*", "slack__post_*"],
              within: "run",
              action: "deny",
            },
          ],
        },
        flow_control: {
          mode: "enforce",
          on_egress_after_taint: "deny",
        },
        shaping: {
          per_tool: {
            "*": { budget_bytes: 32768, project: ["/items"] },
            "github/*": { budget_bytes: 8192 },
          },
        },
      },
    };

    renderTab({ config: fullConfig });

    expect(screen.getByTestId("mcp-firewall-summary")).toHaveTextContent(
      "Enforcing live",
    );
    expect(screen.getByLabelText("Shadow mode")).not.toBeChecked();
    expect(
      screen.getByLabelText("Scan tool arguments for prompt injection (pre-call)"),
    ).toBeChecked();
    expect(
      screen.getByLabelText(
        "Scan tool results for indirect prompt injection (post-call)",
      ),
    ).toBeChecked();
    expect(screen.getByLabelText("Enable PII detection")).toBeChecked();
    expect(screen.getByLabelText("Enable secret redaction")).toBeChecked();
    expect(
      screen.getByTestId("policy-rule-row-guard-external-mail"),
    ).toHaveTextContent('when: !args.to.endsWith("@acme.com")');
    expect(
      screen.getByTestId("policy-combo-row-exfil-combo"),
    ).toHaveTextContent("gmail__read_*");
    expect(
      screen.getByLabelText("Default max result budget (bytes)"),
    ).toHaveValue("32768");
    expect(screen.getByTestId("shaping-override-row-github/*")).toHaveTextContent(
      "8192 B",
    );
    expect(screen.getByTestId("firewall-webhook-row")).toHaveTextContent(
      "https://fw.acme.com/mcp",
    );
  });

  it("toggles prompt injection shield, PII action, secret redaction, and shadow mode and saves exact config_mcp.go scanning shape", async () => {
    const user = userEvent.setup();
    renderTab({ config: { mcp: {} } });

    // Switch off shadow mode -> live enforcing.
    await user.click(screen.getByLabelText("Shadow mode"));

    // Set Prompt injection shield mode to Block (enables descriptions=block + args + results).
    const shieldGroup = screen.getByRole("group", {
      name: "Prompt injection shield mode",
    });
    await user.click(within(shieldGroup).getByRole("button", { name: "Block" }));

    // Enable PII detection and switch action to hash.
    await user.click(screen.getByLabelText("Enable PII detection"));
    await user.click(screen.getByLabelText("PII action"));
    await user.click(
      screen.getByRole("option", { name: /Hash — deterministic/i }),
    );

    // Enable Secret redaction.
    await user.click(screen.getByLabelText("Enable secret redaction"));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockMutate).not.toHaveBeenCalled();
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      patch: {
        scanning: {
          descriptions: "block",
          arguments: [
            "prompt-injection",
            "pii-detection:hash",
            "secret-detection:redact",
          ],
          results: [
            "prompt-injection",
            "pii-detection:hash",
            "secret-detection:redact",
          ],
          shadow: false,
        },
      },
    });
  });

  it("adds and removes policy rules, updates default risk tiers, adds combos, and saves exact mcp.policy shape", async () => {
    const user = userEvent.setup();
    renderTab({
      config: { mcp: {} },
      mcpStatus: { servers: [{ id: "gmail" }, { id: "slack" }] },
    });

    // Change destructive default tier to Deny.
    await user.click(screen.getByLabelText("Destructive tools"));
    await user.click(screen.getByRole("option", { name: "Deny" }));

    // Add a policy rule with when condition and shadow flag.
    await user.type(screen.getByLabelText("Rule ID"), "block-external-mail");
    await user.type(screen.getByLabelText("Tool globs"), "gmail__send_*");
    await user.click(screen.getByLabelText("Rule action"));
    await user.click(screen.getByRole("option", { name: "Deny" }));
    await user.type(
      screen.getByLabelText("When condition (optional)"),
      '!args.to.endsWith("@acme.com")',
    );
    await user.type(
      screen.getByLabelText("Rule reason"),
      "Block external email",
    );
    await user.click(screen.getByLabelText("Shadow rule"));
    await user.click(screen.getByRole("button", { name: "Add rule" }));

    expect(
      screen.getByTestId("policy-rule-row-block-external-mail"),
    ).toBeInTheDocument();

    // Add a second rule and remove it.
    await user.type(screen.getByLabelText("Rule ID"), "temp-rule");
    await user.type(screen.getByLabelText("Tool globs"), "slack__*");
    await user.click(screen.getByRole("button", { name: "Add rule" }));
    await user.click(
      screen.getByRole("button", { name: "Remove policy rule temp-rule" }),
    );
    expect(screen.queryByTestId("policy-rule-row-temp-rule")).toBeNull();

    // Add a dangerous 2-tool combo.
    await user.type(screen.getByLabelText("Sequence ID"), "mail-to-slack");
    await user.type(screen.getByLabelText("First tool glob"), "gmail__read_*");
    await user.type(screen.getByLabelText("Second tool glob"), "slack__post_*");
    await user.click(screen.getByRole("button", { name: "Add sequence" }));

    expect(
      screen.getByTestId("policy-combo-row-mail-to-slack"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      patch: {
        policy: {
          default_tier: {
            read_only: "allow",
            undeclared: "approve",
            destructive: "deny",
            destructive_prod: "deny",
          },
          rules: [
            {
              id: "block-external-mail",
              match: { tools: ["gmail__send_*"] },
              when: '!args.to.endsWith("@acme.com")',
              action: "deny",
              reason: "Block external email",
              shadow: true,
            },
          ],
          combos: [
            {
              id: "mail-to-slack",
              sequence: ["gmail__read_*", "slack__post_*"],
              within: "run",
              action: "deny",
            },
          ],
        },
      },
    });
  });

  it("configures flow control taint tracking, result shaping budget, and custom webhooks with validation", async () => {
    const user = userEvent.setup();
    renderTab({ config: { mcp: {} } });

    // Enable Flow Control Enforce + Deny.
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));
    const egressAction = screen.getByRole("group", {
      name: "On egress after taint",
    });
    await user.click(within(egressAction).getByRole("button", { name: "Deny" }));

    // Invalid budget disables save.
    const budgetInput = screen.getByLabelText(
      "Default max result budget (bytes)",
    );
    await user.type(budgetInput, "0");
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeDisabled();
    await user.clear(budgetInput);
    await user.type(budgetInput, "65536");

    // Add per-tool shaping override.
    await user.type(screen.getByLabelText("Shaping tool glob"), "github/*");
    await user.type(screen.getByLabelText("Override budget (bytes)"), "16384");
    await user.type(screen.getByLabelText("JSON pointers (optional)"), "/items");
    await user.click(screen.getByRole("button", { name: "Add shaping rule" }));

    // Reject invalid webhook URL first.
    await user.type(screen.getByLabelText("Webhook URL"), "not-a-valid-url");
    await user.click(screen.getByRole("button", { name: "Add webhook" }));
    expect(screen.getByText(/valid URL/i)).toBeInTheDocument();

    // Add valid pre/post Override webhook.
    await user.clear(screen.getByLabelText("Webhook URL"));
    await user.type(
      screen.getByLabelText("Webhook URL"),
      "https://fw.acme.com/hook",
    );
    await user.click(screen.getByRole("button", { name: "Add webhook" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      patch: {
        scanning: {
          descriptions: "warn",
          arguments: ["webhook:override:https://fw.acme.com/hook"],
          results: ["webhook:override:https://fw.acme.com/hook"],
          shadow: true,
        },
        flow_control: {
          mode: "enforce",
          on_egress_after_taint: "deny",
        },
        shaping: {
          per_tool: {
            "*": { budget_bytes: 65536 },
            "github/*": { budget_bytes: 16384, project: ["/items"] },
          },
        },
      },
    });
  });

  it("saves legacy guardrails before firewall v2 when both are edited together", async () => {
    mockMutate.mockImplementation((_vars, { onSuccess }) => onSuccess());
    const user = userEvent.setup();
    renderTab();

    await user.click(screen.getByLabelText("Validate tool outputs"));
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      patch: {
        flow_control: {
          mode: "enforce",
          on_egress_after_taint: "approve",
        },
      },
    });
  });
});
