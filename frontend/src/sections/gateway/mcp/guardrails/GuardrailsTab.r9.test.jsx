import React from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import GuardrailsTab from "./GuardrailsTab";

const mockMutate = vi.fn();

vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { servers: [] } }),
  useUpdateMCPGuardrails: () => ({ mutate: mockMutate, isPending: false }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
// Turning stored MCP guardrails off writes the org's gateway config: Owner
// or Admin only (useGatewayAdmin). These cases act as a Member unless they
// set another level.
const { org } = vi.hoisted(() => ({ org: { level: 3 } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () =>
    query.current ?? { data: config.current, isLoading: false },
}));

const { config, query } = vi.hoisted(() => ({
  query: { current: null },
  config: {
    current: {
      mcp: {
        guardrails: {
          enabled: true,
          blocked_tools: ["shell"],
          allowed_servers: ["github"],
          validate_inputs: true,
          validate_outputs: false,
          tool_rate_limits: { github__search: 10 },
          // A key an older build of this tab wrote.
          custom_patterns: ["(?i)password"],
        },
      },
    },
  },
}));

afterEach(() => {
  query.current = null;
  org.level = 3;
});

// Settings saved: one plain state line, no "(stored only)", and both actions
// on one row with the second named for what it turns off.
describe("MCP > Guardrails, settings saved", () => {
  it("says in one line that the saved settings are on but not enforced", () => {
    render(<GuardrailsTab gatewayId="default" />);
    const card = screen.getByTestId("mcp-guardrails-recorded-only");
    const state = within(card).getByTestId("enforcement-mcp.guardrails");
    expect(state).toHaveTextContent("Saved, not enforced on this gateway");
    expect(state).toHaveTextContent("Guardrails are on in these settings.");
    // The on/off state is in that line, not a row beneath it.
    expect(within(card).queryByText("MCP guardrails")).toBeNull();
  });

  it("drops the (stored only) jargon from the rows", () => {
    render(<GuardrailsTab gatewayId="default" />);
    const card = screen.getByTestId("mcp-guardrails-recorded-only");
    expect(card).toHaveTextContent("Custom injection patterns");
    expect(card).not.toHaveTextContent(/stored only/i);
  });

  it("puts Edit and Turn off guardrails on one row", () => {
    org.level = 8;
    render(<GuardrailsTab gatewayId="default" />);
    const edit = screen.getByRole("button", { name: "Edit stored settings" });
    const off = screen.getByRole("button", { name: "Turn off guardrails" });
    expect(screen.queryByRole("button", { name: "Turn off" })).toBeNull();
    const row = screen.getByTestId("mcp-guardrails-actions");
    expect(row).toContainElement(edit);
    expect(row).toContainElement(off);
  });
});
