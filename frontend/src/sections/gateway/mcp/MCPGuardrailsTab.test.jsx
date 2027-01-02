import { act } from "@testing-library/react";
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
        "Enable default risk tiers",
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

  it("shows Not configured when firewall sections are unset, enables defaults, and includes enforcing policy in posture (P2-C)", async () => {
    const user = userEvent.setup();
    renderTab({ config: { version: 2, mcp: {} } });

    const summary = screen.getByTestId("mcp-firewall-summary");
    expect(summary).toHaveTextContent("Not configured");
    expect(summary).not.toHaveTextContent("Shadow mode");

    // Enabling default risk tiers turns posture live-enforcing and persists all 4 defaults (P1-1).
    await user.click(screen.getByLabelText("Enable default risk tiers"));
    expect(summary).toHaveTextContent("Enforcing live");

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 2,
      patch: {
        policy: {
          default_tier: {
            read_only: "allow",
            undeclared: "approve",
            destructive: "approve",
            destructive_prod: "deny",
          },
          rules: [],
          combos: [],
        },
      },
    });
  });

  it("reads guardrails.rules via normalizeGuardrails, refuses unknown checks, warns on stored missing checks, and warns on disabled org built-ins (P1-2, P2-G)", async () => {
    const user = userEvent.setup();
    renderTab({
      config: {
        version: 5,
        guardrails: {
          rules: [
            {
              name: "acme-rule-webhook",
              enabled: true,
              config: { type: "webhook", url: "https://fw.acme.com/hook" },
            },
            {
              name: "pii-detector",
              enabled: false,
              action: "block",
            },
          ],
        },
        mcp: {
          scanning: {
            descriptions: "warn",
            arguments: ["pii-detection", "deleted-stale-check", "pii-detector"],
            results: [],
            shadow: true,
          },
        },
      },
    });

    // P2-2 / P2-G: warns ONLY when an active scanner token ("pii-detection")
    // exactly matches the disabled org check's canonical name.
    expect(
      screen.getByText(/Organization guardrail check "pii-detection" is disabled/i),
    ).toBeInTheDocument();

    // P2-1: stored legacy alias "pii-detector" is not a canonical org check name -> flagged missing.
    const aliasRow = screen.getByTestId("firewall-check-row-pii-detector");
    expect(aliasRow).toHaveTextContent(
      /Not found in org checks — blocks every call when enforcing/i,
    );

    // P1-2: already-stored missing check shows error chip and can be removed.
    const staleRow = screen.getByTestId("firewall-check-row-deleted-stale-check");
    expect(staleRow).toHaveTextContent(
      "Not found in org checks — blocks every call when enforcing",
    );
    await user.click(
      screen.getByRole("button", {
        name: "Remove attached check deleted-stale-check",
      }),
    );

    // P1-2: refuses attaching an unknown check name.
    const checkInput = screen.getByLabelText("Guardrail check name");
    await user.type(checkInput, "unknown-typo-check");
    await user.click(screen.getByRole("button", { name: "Attach check" }));
    expect(
      screen.getByText(/not found in this organization's Guardrails/i),
    ).toBeInTheDocument();

    // P1-2: allows attaching a check discovered from guardrails.rules.
    await user.clear(checkInput);
    await user.type(checkInput, "acme-rule-webhook");
    await user.click(screen.getByRole("button", { name: "Attach check" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 5,
      patch: {
        scanning: {
          descriptions: "warn",
          arguments: ["pii-detection", "pii-detector", "acme-rule-webhook"],
          results: ["acme-rule-webhook"],
          shadow: true,
        },
      },
    });
  });

  it("preserves token order & duplicates on Shadow toggle and keeps stored default_tier intact on rule edit (P1-1, P2-B, P2-H)", async () => {
    const user = userEvent.setup();
    renderTab({
      config: {
        version: 4,
        mcp: {
          scanning: {
            descriptions: "warn",
            arguments: ["my-hook", "pii:mask", "pii:block"],
            results: ["pii:redact"],
            shadow: true,
          },
          policy: {
            default_tier: {
              read_only: "allow",
              undeclared: "approve",
              destructive: "approve",
              destructive_prod: "deny",
            },
            rules: [
              {
                id: "rule-1",
                match: { tools: ["gmail__send_*"] },
                action: "approve",
                reason: "Initial",
              },
              {
                id: "rule-2",
                match: { tools: ["github__delete_*"] },
                action: "deny",
                reason: "Block deletes",
              },
            ],
            combos: [],
          },
        },
      },
    });

    // Toggle Shadow mode -> exact arguments order & duplicates preserved!
    await user.click(screen.getByLabelText("Shadow mode"));

    // P2-H: open Edit on rule-2, reorder rule-2 up while editing, then update rule-2 by ID!
    await user.click(screen.getByRole("button", { name: "Edit policy rule rule-2" }));
    await user.click(
      screen.getByRole("button", { name: "Move policy rule rule-2 up" }),
    );
    const reasonInput = screen.getByLabelText("Rule reason");
    await user.clear(reasonInput);
    await user.type(reasonInput, "Updated delete guard");
    await user.click(screen.getByRole("button", { name: "Update rule" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 4,
      patch: {
        scanning: {
          descriptions: "warn",
          arguments: ["my-hook", "pii:mask", "pii:block"],
          results: ["pii:redact"],
          shadow: false,
        },
        policy: {
          default_tier: {
            read_only: "allow",
            undeclared: "approve",
            destructive: "approve",
            destructive_prod: "deny",
          },
          rules: [
            {
              id: "rule-2",
              match: { tools: ["github__delete_*"] },
              action: "deny",
              reason: "Updated delete guard",
            },
            {
              id: "rule-1",
              match: { tools: ["gmail__send_*"] },
              action: "approve",
              reason: "Initial",
            },
          ],
          combos: [],
        },
      },
    });
  });

  it("preserves dirty firewall edits & original expected_version on remote refetch and disables inputs while saving (P2-A)", async () => {
    const user = userEvent.setup();
    const onReload = vi.fn();

    const { rerender } = renderTab({
      config: {
        version: 10,
        mcp: {
          flow_control: { mode: "shadow", on_egress_after_taint: "approve" },
        },
      },
      onReload,
    });

    // Make firewall dirty (Enforce).
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));

    // Simulate background refetch bringing version 11 with a different remote flow_control.
    rerender(
      <MCPGuardrailsTab
        config={{
          version: 11,
          mcp: {
            flow_control: { mode: "off", on_egress_after_taint: "deny" },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        onReload={onReload}
      />,
    );

    // Dirty edits are NOT wiped, remote-changed banner appears, and save still sends original expectedVersion=10!
    expect(screen.getByText(/Settings changed remotely/i)).toBeInTheDocument();
    expect(
      within(screen.getByRole("group", { name: "Flow control mode" })).getByRole(
        "button",
        { name: "Enforce" },
      ),
    ).toHaveAttribute("aria-pressed", "true");

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0].expectedVersion).toBe(10);

    // While isSaving is true, form inputs are disabled.
    mockFirewallPatchState = { isPending: true };
    rerender(
      <MCPGuardrailsTab
        config={{
          version: 11,
          mcp: {
            flow_control: { mode: "off", on_egress_after_taint: "deny" },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        onReload={onReload}
      />,
    );
    expect(screen.getByLabelText("Shadow mode")).toBeDisabled();
    expect(screen.getByLabelText("Enable MCP guardrails")).toBeDisabled();
  });

  it("sends ONE atomic patch on combined edit and handles 409 + gateway_synced:false (P1-1, P1-2, P1-6)", async () => {
    const user = userEvent.setup();
    const onReload = vi.fn();

    mockFirewallPatchMutate.mockImplementationOnce(() => {});
    renderTab({ onReload });

    await user.click(screen.getByLabelText("Validate tool outputs"));
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));

    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockReset).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchReset).toHaveBeenCalledTimes(1);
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

    // Simulate gateway_synced:false -> shows pending sync notice and clears dirty state.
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

  it("advances baselines on save even when config refetches before onSuccess, enabling immediate undo and default_tier toggle-off (R3 P1)", async () => {
    const user = userEvent.setup();

    let currentConfig = {
      version: 5,
      mcp: {
        flow_control: { mode: "enforce", on_egress_after_taint: "approve" },
        policy: { rules: [], combos: [] },
      },
    };
    const rendered = renderTab({ config: currentConfig });
    let pendingSave = null;

    mockFirewallPatchMutate.mockImplementation(({ patch }, { onSuccess }) => {
      pendingSave = { patch, onSuccess };
    });

    const flushSaveWithRefetchBeforeOnSuccess = async () => {
      const { patch, onSuccess } = pendingSave;
      pendingSave = null;
      const nextMcp = {
        ...currentConfig.mcp,
        ...(patch.flow_control ? { flow_control: patch.flow_control } : {}),
        ...(patch.policy
          ? {
              policy: {
                ...patch.policy,
                ...(patch.policy.default_tier === null
                  ? {}
                  : patch.policy.default_tier
                    ? { default_tier: patch.policy.default_tier }
                    : {}),
              },
            }
          : {}),
      };
      if (patch.policy && patch.policy.default_tier === null) {
        delete nextMcp.policy.default_tier;
      }
      currentConfig = {
        version: currentConfig.version + 1,
        mcp: nextMcp,
      };
      // 1. Config refetches and renders while save is still resolving.
      rendered.rerender(
        <MCPGuardrailsTab
          config={currentConfig}
          mcpStatus={{ servers: [] }}
          gatewayId="default"
        />,
      );
      // 2. Caller onSuccess resolves afterwards.
      await act(async () => {
        onSuccess({ version: currentConfig.version, gateway_synced: true });
      });
    };

    // 1. Switch Enforce -> Shadow and save (refetch renders BEFORE onSuccess).
    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Shadow" }));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    await flushSaveWithRefetchBeforeOnSuccess();

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(1);
    expect(mockFirewallPatchMutate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 5,
      patch: {
        flow_control: { mode: "shadow", on_egress_after_taint: "approve" },
      },
    });
    expect(
      screen.queryByText(/Settings changed remotely/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeDisabled();

    // 2. Immediately undo Shadow -> Enforce: Save MUST be enabled and send Enforce!
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));
    const saveBtn = screen.getByRole("button", { name: "Save guardrails" });
    expect(saveBtn).toBeEnabled();
    await user.click(saveBtn);
    await flushSaveWithRefetchBeforeOnSuccess();

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(2);
    expect(mockFirewallPatchMutate.mock.calls[1][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 6,
      patch: {
        flow_control: { mode: "enforce", on_egress_after_taint: "approve" },
      },
    });

    // 3. Turn default_tier ON -> Save (refetch before onSuccess) -> immediately turn OFF -> Save sends default_tier: null!
    await user.click(screen.getByLabelText("Enable default risk tiers"));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    await flushSaveWithRefetchBeforeOnSuccess();

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(3);
    expect(mockFirewallPatchMutate.mock.calls[2][0].patch.policy.default_tier).toEqual({
      read_only: "allow",
      undeclared: "approve",
      destructive: "approve",
      destructive_prod: "deny",
    });

    await user.click(screen.getByLabelText("Enable default risk tiers"));
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    await flushSaveWithRefetchBeforeOnSuccess();

    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(4);
    expect(mockFirewallPatchMutate.mock.calls[3][0]).toEqual({
      gatewayId: "default",
      expectedVersion: 8,
      patch: {
        policy: {
          default_tier: null,
          rules: [],
          combos: [],
        },
      },
    });
  });

  it("does not falsely claim saved version is shown on guardrails 409 until refreshed config syncs (R3 P2-3)", async () => {
    const user = userEvent.setup();
    const onReload = vi.fn();
    const conflict = { code: "mcp_guardrails_changed", message: "conflict" };

    mockMutate.mockImplementationOnce((_vars, { onError }) => {
      mockMutationState = { isError: true, error: conflict };
      onError(conflict);
    });

    const { rerender } = renderTab({ onReload });

    await user.click(screen.getByLabelText("Validate tool outputs"));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(onReload).toHaveBeenCalledTimes(1);

    // Rerender with the error active BEFORE the refreshed config has arrived.
    rerender(
      <MCPGuardrailsTab
        config={storedConfig}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        onReload={onReload}
      />,
    );
    expect(
      screen.getByText(/Reload the latest version and make your change again/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/The saved version is shown now/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Reload latest settings" }),
    ).toBeInTheDocument();

    // Once the refreshed config arrives, form syncs to saved values and copy updates honestly.
    rerender(
      <MCPGuardrailsTab
        config={{
          ...storedConfig,
          version: 8,
          mcp: {
            guardrails: {
              ...storedConfig.mcp.guardrails,
              validate_inputs: true,
              validate_outputs: false,
            },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        onReload={onReload}
      />,
    );
    expect(
      screen.getByText(/The saved version is shown now/i),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Validate tool outputs")).not.toBeChecked();

    // R4 P2-3: once synced, starting to redo the edit clears the resolved 409 banner
    // (never flipping back to "Reload the latest version").
    mockReset.mockImplementationOnce(() => {
      mockMutationState = {};
    });
    await user.click(screen.getByLabelText("Validate tool outputs"));
    expect(mockReset).toHaveBeenCalled();
    rerender(
      <MCPGuardrailsTab
        config={{
          ...storedConfig,
          version: 8,
          mcp: {
            guardrails: {
              ...storedConfig.mcp.guardrails,
              validate_inputs: true,
              validate_outputs: false,
            },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
        onReload={onReload}
      />,
    );
    expect(
      screen.queryByText(/Reload the latest version/i),
    ).not.toBeInTheDocument();
    expect(screen.getByLabelText("Validate tool outputs")).toBeChecked();
  });

  it("replaces legacy mcp.guardrails baseline wholesale when removing a tool_rate_limits key (R4 P1)", async () => {
    const user = userEvent.setup();
    const initialConfig = {
      version: 5,
      mcp: {
        guardrails: {
          enabled: true,
          blocked_tools: [],
          allowed_servers: [],
          validate_inputs: false,
          validate_outputs: false,
          tool_rate_limits: { shell: 5, email: 10 },
        },
      },
    };
    mockMutate.mockImplementation((_vars, { onSuccess }) => onSuccess());

    renderTab({ config: initialConfig });

    // Remove "shell" rate limit and save.
    await user.click(
      screen.getByRole("button", { name: "Remove rate limit for shell" }),
    );
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(mockMutate.mock.calls[0][0].config.tool_rate_limits).toEqual({
      email: 10,
    });
    // Form MUST immediately become clean (removed key not stuck in baseline).
    expect(
      screen.getByRole("button", { name: "Save guardrails" }),
    ).toBeDisabled();
    expect(
      screen.queryByText(/You have unsaved changes/i),
    ).not.toBeInTheDocument();

    // Edit "email" rate limit and save again -> base MUST NOT include removed "shell".
    await user.type(screen.getByLabelText("Tool name"), "email");
    await user.type(screen.getByLabelText("Max/min"), "20");
    await user.click(screen.getByRole("button", { name: "Add" }));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    expect(mockMutate).toHaveBeenCalledTimes(2);
    expect(mockMutate.mock.calls[1][0].base.tool_rate_limits).toEqual({
      email: 10,
    });
    expect(mockMutate.mock.calls[1][0].config.tool_rate_limits).toEqual({
      email: 20,
    });
  });

  it("keeps reload banner visible and retains savedVersion if a newer remote version arrives before onSuccess (R4 P2-2)", async () => {
    const user = userEvent.setup();
    const initialConfig = {
      version: 5,
      mcp: {
        flow_control: { mode: "shadow", on_egress_after_taint: "approve" },
      },
    };
    const rendered = renderTab({ config: initialConfig });
    let resolveSave = null;

    mockFirewallPatchMutate.mockImplementationOnce((_vars, { onSuccess }) => {
      resolveSave = onSuccess;
    });

    const flowMode = screen.getByRole("group", { name: "Flow control mode" });
    await user.click(within(flowMode).getByRole("button", { name: "Enforce" }));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));

    // Another admin lands version 7 while our save (writing v6) is awaiting invalidation.
    rendered.rerender(
      <MCPGuardrailsTab
        config={{
          version: 7,
          mcp: {
            flow_control: { mode: "off", on_egress_after_taint: "deny" },
          },
        }}
        mcpStatus={{ servers: [] }}
        gatewayId="default"
      />,
    );

    // Our save resolves with savedVersion=6 (< latest v7).
    await act(async () => {
      resolveSave({ version: 6, gateway_synced: true });
    });

    // Reload banner stays visible so the concurrent v7 edit is not hidden,
    // and our saved state ("Enforce") is not silently replaced.
    expect(screen.getByText(/Settings changed remotely/i)).toBeInTheDocument();
    expect(
      within(screen.getByRole("group", { name: "Flow control mode" })).getByRole(
        "button",
        { name: "Enforce" },
      ),
    ).toHaveAttribute("aria-pressed", "true");

    // A subsequent save without reloading still sends savedVersion=6 (triggering 409, not overwriting v7).
    mockFirewallPatchMutate.mockImplementationOnce(() => {});
    await user.click(within(flowMode).getByRole("button", { name: "Shadow" }));
    await user.click(screen.getByRole("button", { name: "Save guardrails" }));
    expect(mockFirewallPatchMutate).toHaveBeenCalledTimes(2);
    expect(mockFirewallPatchMutate.mock.calls[1][0].expectedVersion).toBe(6);
  });
});
