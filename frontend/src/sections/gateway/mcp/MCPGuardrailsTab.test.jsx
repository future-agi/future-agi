import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import MCPGuardrailsTab from "./MCPGuardrailsTab";

const mockMutate = vi.fn();
const mockReset = vi.fn();
let mockMutationState = {};
const mockFirewallPatchMutate = vi.fn();
const mockFirewallPatchReset = vi.fn();
let mockFirewallPatchState = {};

let mockOrgLevel = 8;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));
vi.mock("./hooks/useMCPConfig", () => ({
  isMCPGuardrailsChanged: (error) => error?.code === "mcp_guardrails_changed",
  useUpdateMCPGuardrails: () => ({
    mutate: mockMutate,
    reset: mockReset,
    isPending: false,
    ...mockMutationState,
  }),
}));
vi.mock("./hooks/useMCPFirewallPatch", () => ({
  isMCPFirewallConflict: (error) =>
    (error?.response?.status ?? error?.statusCode ?? error?.status) === 409 ||
    error?.code === "mcp_firewall_conflict" ||
    error?.response?.data?.code === "active_version_conflict",
  useMCPFirewallPatch: () => ({
    mutate: mockFirewallPatchMutate,
    reset: mockFirewallPatchReset,
    isPending: false,
    ...mockFirewallPatchState,
  }),
}));

// A stored config that still holds the key an older build of this tab wrote.
const storedConfig = {
  version: 7,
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
    mockMutate.mockReset();
    mockReset.mockReset();
    mockFirewallPatchMutate.mockReset();
    mockFirewallPatchReset.mockReset();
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
        "Enable PII detection (arguments)",
        "Enable secret redaction (results)",
        "Rule ID",
        "Default max result budget (bytes)",
        "Guardrail check name",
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

  it("loads persisted MCP Firewall config and distinguishes Mixed vs Enforcing posture badges (P2-8)", () => {
    const mixedConfig = {
      version: 12,
      guardrails: {
        checks: {
          "acme-mcp-webhook": {
            enabled: true,
            config: { type: "webhook", url: "https://fw.acme.com/mcp" },
          },
        },
      },
      mcp: {
        guardrails: { enabled: true },
        scanning: {
          descriptions: "block",
          arguments: ["prompt-injection", "pii:block", "acme-mcp-webhook"],
          results: ["prompt-injection", "pii:mask", "secrets:redact", "acme-mcp-webhook"],
          shadow: true,
        },
        policy: {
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
            "*": { budget_bytes: 32768, project: ["", "/items"] },
            "github__get_*": { budget_bytes: 8192 },
          },
        },
      },
    };

    const { rerender } = renderTab({ config: mixedConfig });

    // Scanning is shadow=true while flow_control is enforce -> Mixed badge, NEVER "Enforcing live".
    expect(screen.getByTestId("mcp-firewall-summary")).toHaveTextContent(
      "Mixed (Shadow + Enforcing)",
    );
    expect(screen.getByTestId("mcp-firewall-summary")).not.toHaveTextContent(
      "Enforcing live",
    );
    expect(
      screen.getByTestId("firewall-check-row-acme-mcp-webhook"),
    ).toHaveTextContent("Webhook (Continue / Block / Override)");
    expect(
      screen.getByTestId("policy-rule-row-guard-external-mail"),
    ).toHaveTextContent('when: !args.to.endsWith("@acme.com")');
    expect(
      screen.getByTestId("shaping-override-row-github__get_*"),
    ).toHaveTextContent("8192 B");

    // Once scanning.shadow is false too, both subsystems enforce -> "Enforcing live".
    rerender(
      <MCPGuardrailsTab
        config={{
          ...mixedConfig,
          mcp: {
            ...mixedConfig.mcp,
            scanning: { ...mixedConfig.mcp.scanning, shadow: false },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
      />,
    );
    expect(screen.getByTestId("mcp-firewall-summary")).toHaveTextContent(
      "Enforcing live",
    );
  });

  it("saves canonical PR #18902 per-stage scanner tokens and preserves untouched stage actions (P1-3, P1-4)", async () => {
    const user = userEvent.setup();
    renderTab({
      config: {
        version: 4,
        mcp: {
          scanning: {
            descriptions: "warn",
            arguments: ["pii:block"],
            results: ["pii:mask"],
            shadow: true,
          },
        },
      },
    });

    // Toggle ONLY shadow mode -> must NOT weaken arguments pii:block to pii:mask!
    await user.click(screen.getByLabelText("Shadow mode"));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 4,
      patch: {
        scanning: {
          descriptions: "warn",
          arguments: ["pii:block"],
          results: ["pii:mask"],
          shadow: false,
        },
      },
    });
  });

  it("commits unsubmitted Server input on Add rule, validates when expr, supports edit & reorder, and omits default_tier (P2-1, P2-2, P2-3, P2-6)", async () => {
    const user = userEvent.setup();
    renderTab({
      config: { version: 3, mcp: {} },
      mcpStatus: { servers: [{ id: "gmail" }, { id: "slack" }] },
    });

    // Invalid when expression blocks adding the rule and displays syntax error.
    await user.type(screen.getByLabelText("Rule ID"), "rule-a");
    await user.type(screen.getByLabelText("Tool globs"), "gmail__send_*");
    await user.type(
      screen.getByLabelText("When condition (optional)"),
      'args.to = "bad"',
    );
    expect(screen.getByText(/Expected "=="/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add rule" })).toBeDisabled();

    // Fix when expression, type server WITHOUT pressing Enter (P2-1), click Add rule.
    const whenInput = screen.getByLabelText("When condition (optional)");
    await user.clear(whenInput);
    await user.type(whenInput, '!args.to.endsWith("@acme.com")');
    await user.type(screen.getByLabelText("Servers (optional)"), "gmail");
    await user.click(screen.getByRole("button", { name: "Add rule" }));

    expect(screen.getByTestId("policy-rule-row-rule-a")).toHaveTextContent(
      "server:gmail",
    );

    // Add a second rule, edit rule-a in place, then move rule-b above rule-a (P2-2).
    await user.type(screen.getByLabelText("Rule ID"), "rule-b");
    await user.type(screen.getByLabelText("Tool globs"), "github__delete_*");
    await user.click(screen.getByRole("button", { name: "Add rule" }));

    await user.click(screen.getByRole("button", { name: "Edit policy rule rule-a" }));
    await user.type(screen.getByLabelText("Rule reason"), "External email");
    await user.click(screen.getByRole("button", { name: "Update rule" }));

    await user.click(
      screen.getByRole("button", { name: "Move policy rule rule-b up" }),
    );

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    const call = mockFirewallPatchMutate.mock.calls[0][0];
    expect(call.expectedVersion).toBe(3);
    // P2-6: default_tier is omitted because risk tiers were not modified.
    expect(call.patch.policy.default_tier).toBeUndefined();
    expect(call.patch.policy.rules.map((r) => r.id)).toEqual(["rule-b", "rule-a"]);
    expect(call.patch.policy.rules[1]).toEqual({
      id: "rule-a",
      match: { tools: ["gmail__send_*"], servers: ["gmail"] },
      when: '!args.to.endsWith("@acme.com")',
      action: "approve",
      reason: "External email",
    });
  });

  it("attaches named org guardrail checks (rejecting raw URLs) and enforces budget upper bound (P1-5, P2-5)", async () => {
    const user = userEvent.setup();
    renderTab({
      config: {
        version: 5,
        guardrails: {
          checks: {
            "acme-mcp-webhook": {
              enabled: true,
              config: { type: "webhook", url: "https://fw.acme.com/hook" },
            },
          },
        },
        mcp: {},
      },
    });

    // Reject budget above 10 MiB.
    const budgetInput = screen.getByLabelText(
      "Default max result budget (bytes)",
    );
    await user.type(budgetInput, "20000000");
    expect(screen.getByText(/must not exceed/i)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeDisabled();
    await user.clear(budgetInput);
    await user.type(budgetInput, "65536");

    // Reject raw URL in Guardrail check name (P1-5).
    const checkInput = screen.getByLabelText("Guardrail check name");
    await user.type(checkInput, "https://raw.example.com/hook");
    await user.click(screen.getByRole("button", { name: "Attach check" }));
    expect(screen.getByText(/not a URL/i)).toBeInTheDocument();

    // Attach named org check cleanly.
    await user.clear(checkInput);
    await user.type(checkInput, "acme-mcp-webhook");
    await user.click(screen.getByRole("button", { name: "Attach check" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 5,
      patch: {
        scanning: {
          descriptions: "warn",
          arguments: ["acme-mcp-webhook"],
          results: ["acme-mcp-webhook"],
          shadow: true,
        },
        shaping: {
          per_tool: {
            "*": { budget_bytes: 65536 },
          },
        },
      },
    });
  });

  it("sends ONE atomic update-config patch on combined edit, preserves unsaved edits on failure, and handles 409 + gateway_synced:false (P1-1, P1-2, P1-6)", async () => {
    const user = userEvent.setup();
    const onReload = vi.fn();

    // Simulate failed combined save first -> unsaved edits must stay intact!
    mockFirewallPatchMutate.mockImplementationOnce(() => {});
    renderTab({ onReload });

    await user.click(screen.getByLabelText("Validate tool outputs"));
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    // P1-6: both mutation error states reset before saving.
    expect(mockReset).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchReset).toHaveBeenCalledTimes(1);

    // P1-1: ONE atomic patch via firewallPatchMutation, NEVER two sequential calls.
    expect(mockMutate).not.toHaveBeenCalled();
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 7,
      patch: {
        flow_control: {
          mode: "enforce",
          on_egress_after_taint: "approve",
        },
        guardrails: {
          custom_patterns: null,
          enabled: true,
          blocked_tools: ["shell"],
          allowed_servers: [],
          validate_inputs: false,
          validate_outputs: true,
          tool_rate_limits: {},
        },
      },
    });

    // Unsaved edits remain intact because onSuccess did not fire.
    expect(screen.getByLabelText("Validate tool outputs")).toBeChecked();
    expect(screen.getByRole("button", { name: "Save guardrails" })).toBeEnabled();

    // Now simulate gateway_synced:false -> shows pending sync notice & clears dirty state.
    mockFirewallPatchMutate.mockImplementationOnce((_vars, { onSuccess }) =>
      onSuccess({
        version: 8,
        gateway_synced: false,
        gateway_warning: "gateway offline",
      }),
    );
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(
      screen.getByText(/Saved to organization config; gateway sync is pending/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeDisabled();
  });

  it("surfaces HTTP 409 conflict with Reload latest settings action (P1-2) and never wipes dirty firewall edits on legacy refetch (P1-1)", async () => {
    const onReload = vi.fn();
    mockFirewallPatchState = {
      isError: true,
      error: { response: { status: 409 }, message: "conflict" },
    };
    const user = userEvent.setup();
    const { rerender } = renderTab({ onReload });

    expect(
      screen.getByText(/Reload the latest version and make your change again/i),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Reload latest settings" }),
    );
    expect(onReload).toHaveBeenCalledTimes(1);

    // Edit flow control -> then simulate server updating ONLY mcp.guardrails.
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));
    rerender(
      <MCPGuardrailsTab
        config={{
          ...storedConfig,
          mcp: {
            ...storedConfig.mcp,
            guardrails: { ...storedConfig.mcp.guardrails, validate_inputs: true },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        onReload={onReload}
      />,
    );

    // Dirty firewall edit (Enforce) is still preserved!
    expect(
      within(screen.getByRole("group", { name: "Flow control mode" })).getByRole(
        "button",
        { name: "Enforce" },
      ),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeEnabled();
  });
});
