import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import GuardrailsTab from "./GuardrailsTab";

vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { servers: [] } }),
  useUpdateMCPGuardrails: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const { org, config } = vi.hoisted(() => ({
  org: { level: 8 },
  config: { current: { mcp: {} } },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: config.current, isLoading: false }),
}));

afterEach(() => {
  org.level = 8;
  config.current = { mcp: {} };
});

// Counts how many times a sentence about where saved settings live appears.
const storageSentences = () =>
  (
    document.body.textContent.match(
      /Saved MCP guardrail settings are stored/g,
    ) || []
  ).length;

describe("MCP > Guardrails, nothing saved", () => {
  it("is one tile saying what it is, with one primary action in it and no jargon", async () => {
    const user = userEvent.setup();
    render(<GuardrailsTab gatewayId="default" />);
    expect(
      screen.getByText("No MCP guardrail settings saved"),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/displayable/);
    expect(
      screen.queryByRole("button", { name: /stored settings/ }),
    ).toBeNull();
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveTextContent("Add guardrail settings");
    expect(buttons[0].className).toMatch(/MuiButton-contained/);
    expect(storageSentences()).toBe(1);
    await user.click(buttons[0]);
    expect(
      screen.getByRole("dialog", { name: "Stored MCP guardrail settings" }),
    ).toBeInTheDocument();
  });

  it("keeps the action disabled for a member", () => {
    org.level = 3;
    render(<GuardrailsTab gatewayId="default" />);
    expect(
      screen.getByRole("button", { name: "Add guardrail settings" }),
    ).toBeDisabled();
  });
});

describe("MCP > Guardrails, settings saved", () => {
  it("says once where the saved settings live, not above and again inside the card", () => {
    config.current = {
      mcp: { guardrails: { enabled: false, blocked_tools: ["shell"] } },
    };
    render(<GuardrailsTab gatewayId="default" />);
    const card = screen.getByTestId("mcp-guardrails-recorded-only");
    expect(
      within(card).getByText("Saved, not enforced on this gateway"),
    ).toBeVisible();
    expect(
      document.body.textContent.match(/not enforced on this gateway/gi),
    ).toHaveLength(1);
    expect(
      screen.getByRole("button", { name: "Edit stored settings" }),
    ).toBeEnabled();
  });
});
