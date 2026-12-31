import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import MCPGuardrailsTab from "./MCPGuardrailsTab";

const mockMutate = vi.fn();
let mockMutationState = {};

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
    mockOrgLevel = 8;
    mockMutationState = {};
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
});
