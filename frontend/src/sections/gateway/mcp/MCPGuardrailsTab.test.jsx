import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import MCPGuardrailsTab from "./MCPGuardrailsTab";

const mockMutate = vi.fn();
let mockMutationState = {};

// The reader's level in the organization: Owner 15, Admin 8, Member 3,
// Viewer 1 (tfc/constants/levels.py). The server takes this save from 8 up.
const { org } = vi.hoisted(() => ({ org: { level: 15 } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

vi.mock("./hooks/useMCPConfig", () => ({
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
    mockMutationState = {};
    org.level = 15;
  });

  it.each([1, 3])(
    "shows the stored settings and changes nothing at level %s",
    (level) => {
      org.level = level;
      render(
        <MCPGuardrailsTab
          config={storedConfig}
          mcpStatus={{ servers: [] }}
          gatewayId="default"
        />,
      );

      expect(screen.getByLabelText("Enable MCP guardrails")).toBeChecked();
      expect(screen.getByText("shell")).toBeInTheDocument();
      for (const name of [
        "Enable MCP guardrails",
        "Validate tool outputs",
        "Tool name",
      ])
        expect(screen.getByLabelText(name)).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Save guardrails" }),
      ).toBeDisabled();
      expect(screen.getByLabelText("Owner or Admin only")).toBeInTheDocument();
    },
  );

  it.each([8, 15])("lets level %s save", async (level) => {
    org.level = level;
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
    expect(screen.queryByLabelText("Owner or Admin only")).toBeNull();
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
    });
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
});
